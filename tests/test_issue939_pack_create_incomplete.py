"""#939, #928: an unfinished or partly stored ``pack_create`` never reads as a finished pack.

#939: ``pack_create`` and ``pack_ingest(create_if_missing=true)`` made the
registry row ``ready`` before they wrote the content. A process that died
during the content load left a ``ready`` pack with only the first items. Now the
row stays ``creating`` until the content load ends, and the same request
continues that pack.

#928: a ``pack_create`` whose content was only partly stored had no top-level
``error``, so ``tools/call`` sent it as a success.

The tests use the real tools, the real builder and real local stores, in the
five-file layout and in the single SQLite file layout.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from opencrab.auth import Principal, principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack.ownership import (
    _insert_pack,
    anchor_node_id,
    begin_pack_creation,
    get_pack,
    list_incomplete_packs,
    readable_pack_ids,
)
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.stores.sql_store import SQLStore
from tests._pack_fixtures import ensure_test_user

ALICE = Principal(user_id="alice-939", is_local=False, disabled=False)
BOB = Principal(user_id="bob-939", is_local=False, disabled=False)
LAYOUTS = ["five", "single"]
ERAS = ["legacy", "modern"]
MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}


def _node(i: int) -> dict:
    return {"space": "concept", "node_type": "Entity", "node_id": f"e939-{i}",
            "properties": {"name": f"n{i}", "entity_type": "other"}}


NODES = [_node(i) for i in range(4)]
# The first edge names the pack's own anchor. It needs the anchor before the content.
CONTENT = {
    "nodes": NODES,
    "edges": [
        {"from_space": "resource", "from_id": "dataset:p939", "relation": "mentions",
         "to_space": "concept", "to_id": "e939-0"},
        {"from_space": "concept", "from_id": "e939-0", "relation": "related_to",
         "to_space": "concept", "to_id": "e939-1"},
    ],
    "text": "body 939",
}
CREATE = {"title": "Pack 939", "pack_id": "p939", **CONTENT}
INGEST = {"pack_id": "p939", "create_if_missing": True, **CONTENT}
TOOLS = [("pack_create", CREATE), ("pack_ingest", INGEST)]


class ProcessDied(BaseException):
    """Stands for the end of the process: no ``except Exception`` handles it."""


class Env:
    """One process over the stores in ``root``. ``reopen`` stands for a restart."""

    def __init__(self, root: Path, layout: str):
        self.root, self.layout = Path(root), layout
        self._open()

    def _open(self) -> None:
        kwargs = {}
        paths = {k: str(self.root / f"{k}.db") for k in ("graph", "docs", "sql")}
        if self.layout == "single":
            paths = dict.fromkeys(paths, str(self.root / "single.db"))
            kwargs = {"shared": SharedSqliteFile(paths["sql"])}
        self.graph = LocalGraphStore(paths["graph"], **kwargs)
        self.docs = LocalSQLDocStore(paths["docs"], **kwargs)
        self.sql = SQLStore(f"sqlite:///{paths['sql']}", **kwargs)
        for who in (ALICE, BOB):
            ensure_test_user(self.sql, who.user_id)
        self.builder = OntologyBuilder(self.graph, self.docs, self.sql)
        billing = MagicMock()
        billing.on_ingest.return_value = {"ok": True}
        # write_source refuses a hybrid that has other stores than the context.
        hybrid = MagicMock(_vector=None, _doc_store=self.docs)
        hybrid.ingest.return_value = {"stores": {"vector": "ok"}, "vector_id": "v"}
        self.ctx = {"graph": self.graph, "docs": self.docs, "sql": self.sql, "vector": None,
                    "builder": self.builder, "hybrid": hybrid, "billing": billing}

    def close(self) -> None:
        for store in (self.graph, self.docs, self.sql):
            store.close()

    def reopen(self) -> None:
        self.close()
        self._open()

    def call(self, tool: str, arguments: dict, who: Principal = ALICE) -> dict:
        import opencrab.mcp.tools as tools

        with patch("opencrab.mcp.tools._get_context", return_value=self.ctx), principal_scope(who):
            return getattr(tools, tool)(**arguments)

    def die_during(self, tool: str, arguments: dict, node_id: str) -> None:
        """Run the call. The process ends when the builder gets ``node_id``."""
        real = self.builder.add_node

        def add_node(*args, **kwargs):
            if kwargs.get("node_id") == node_id:
                raise ProcessDied
            return real(*args, **kwargs)

        with patch.object(self.builder, "add_node", add_node), pytest.raises(ProcessDied):
            self.call(tool, arguments)
        self.reopen()

    def rows(self) -> list[tuple[str, str]]:
        with self.sql._engine.connect() as conn:
            from sqlalchemy import text

            return sorted(tuple(r) for r in conn.execute(
                text("SELECT pack_id, status FROM packs WHERE is_default IS NOT TRUE")).fetchall())

    def stored_nodes(self) -> dict[str, str]:
        found = {}
        for i in range(len(NODES)):
            for row in self.graph.get_nodes_by_id(f"e939-{i}"):
                found[f"e939-{i}"] = row["pack_id"]
        return found


@pytest.fixture(params=LAYOUTS)
def env(request, tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    built = Env(tmp_path, request.param)
    yield built
    built.close()


def _assert_not_continued(tool: str, result: dict) -> None:
    """The outcome of a request that must leave the pack ``p939`` alone.

    A check that only looks for "no success" is too weak: the write gate and the
    single file also refuse these writes, but then the caller gets an error that
    repeats for each new request.
    """
    if tool == "pack_ingest":
        assert result == {"error": "pack not found; use pack_create first", "pack_id": "p939"}
    else:
        assert result["pack_id"].startswith("p939-"), result
        assert "resumed" not in result and "registry_status" not in result, result
        assert result["status"] == "ok", result


def _assert_new_pack_beside_the_unfinished_one(tool: str, result: dict) -> None:
    """The retry where no request continues a pack. ``p939`` keeps e939-0 and e939-1."""
    if tool == "pack_ingest":
        assert result == {"error": "pack not found; use pack_create first", "pack_id": "p939"}
    else:
        assert result["pack_id"].startswith("p939-") and "resumed" not in result, result
        assert "error" in result, result
        assert sorted(e[:6] for e in result["node_errors"]) == ["e939-0", "e939-1"], result


def _assert_not_readable(env: Env, pack_id: str) -> None:
    assert pack_id not in readable_pack_ids(env.sql, ALICE)
    listed = env.call("content_pack_list", {})
    assert pack_id not in [p["pack_id"] for p in listed["packs"]]
    plain = env.call("pack_ingest", {"pack_id": pack_id, "nodes": [_node(9)]})
    assert plain == {"error": "pack not found; use pack_create first", "pack_id": pack_id}


# ---------------------------------------------------------------------------
# Normal: a finished creation is the same as before.
# ---------------------------------------------------------------------------


class TestFinishedCreationIsUnchanged:
    def test_pack_create(self, env):
        result = env.call("pack_create", CREATE)
        assert set(result) == {
            "status", "pack_id", "title", "anchor_node", "added_nodes", "added_edges",
            "node_errors", "edge_errors", "stores", "text_ingested", "evidence_node",
        }
        assert result["status"] == "ok", result
        assert (result["added_nodes"], result["added_edges"]) == (5, 2)
        assert env.rows() == [("p939", "ready")]
        assert "p939" in readable_pack_ids(env.sql, ALICE)

    def test_create_if_missing(self, env):
        result = env.call("pack_ingest", INGEST)
        assert set(result) == {
            "status", "pack_id", "added_nodes", "added_edges", "node_errors", "edge_errors",
            "stores", "text_ingested", "evidence_node", "created",
        }
        assert result["status"] == "ok" and result["created"] is True, result
        assert env.rows() == [("p939", "ready")]

    @pytest.mark.parametrize("text_as_node", [True, False])
    def test_text_paths_can_write_before_the_pack_is_ready(self, env, text_as_node):
        result = env.call("pack_create", {"title": "Pack 939", "text": "body 939",
                                          "text_as_node": text_as_node})
        assert result["text_ingested"] is True, result
        assert result["node_errors"] == []
        assert env.graph.get_nodes_by_id(result["evidence_node"])

    def test_title_only(self, env):
        result = env.call("pack_create", {"title": "Pack 939", "pack_id": "p939"})
        assert result["status"] == "ok" and "error" not in result
        assert env.rows() == [("p939", "ready")]


# ---------------------------------------------------------------------------
# #939: the process ends during the content load.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("tool", "arguments"), TOOLS)
class TestProcessEndsDuringTheContentLoad:
    def test_the_unfinished_pack_does_not_read_as_a_finished_pack(self, env, tool, arguments):
        env.die_during(tool, arguments, "e939-2")
        assert env.stored_nodes() == {"e939-0": "p939", "e939-1": "p939"}
        assert env.rows() == [("p939", "creating")]
        _assert_not_readable(env, "p939")

    def test_the_same_request_finishes_the_same_pack(self, env, tool, arguments):
        env.die_during(tool, arguments, "e939-2")
        result = env.call(tool, arguments)
        assert result["status"] == "ok", result
        assert "error" not in result
        assert (result["pack_id"], result["resumed"]) == ("p939", True)
        assert env.rows() == [("p939", "ready")]
        assert set(env.stored_nodes()) == {n["node_id"] for n in NODES}
        assert set(env.stored_nodes().values()) == {"p939"}

    def test_a_second_interruption_stays_unfinished_and_can_continue(self, env, tool, arguments):
        env.die_during(tool, arguments, "e939-1")
        env.die_during(tool, arguments, "e939-3")
        assert env.rows() == [("p939", "creating")]
        assert env.call(tool, arguments)["status"] == "ok"
        assert env.rows() == [("p939", "ready")]

    def test_the_repair_pass_never_makes_it_ready(self, env, tool, arguments):
        from opencrab.pack.lifecycle import repair_incomplete_packs

        env.die_during(tool, arguments, "e939-2")
        assert env.graph.get_nodes_by_id(anchor_node_id("p939")), "the anchor is there"
        for apply in (False, True):
            report = repair_incomplete_packs(
                env.sql, env.graph, env.docs, None, older_than_seconds=0, apply=apply,
                data_dir=str(env.root),
            )
            assert [r["action"] for r in report["rows"]] == ["demote"]
        assert env.rows() == [("p939", "partial")]
        _assert_not_readable(env, "p939")

    def test_one_repair_command_does_not_demote_and_promote_it(self, env, tool, arguments):
        """The dry run rejects this promotion, so ``--apply`` must reject it too."""
        from opencrab.pack.lifecycle import repair_incomplete_packs

        env.die_during(tool, arguments, "e939-2")

        def repair(apply):
            return repair_incomplete_packs(
                env.sql, env.graph, env.docs, None, older_than_seconds=0, apply=apply,
                promote="p939", data_dir=str(env.root),
            )["promote_result"]

        assert repair(False)["action"].startswith("rejected")
        assert repair(True)["action"].startswith("rejected")
        assert env.rows() == [("p939", "partial")]
        # A second command is the decision of the operator.
        decided = repair(True)
        assert decided["action"] == "promote" and "does not prove" in decided["note"]
        assert env.rows() == [("p939", "ready")]

    def test_an_unknown_ready_outcome_does_not_ask_for_a_new_request_first(
        self, env, tool, arguments
    ):
        """The commit can have landed. A second ``pack_create`` would then make another pack."""
        from opencrab.pack import ownership

        real_ready, real_get = ownership.mark_pack_ready, ownership.get_pack
        landed = []

        def ready(*args):
            landed.append(real_ready(*args))
            raise RuntimeError("secret-939")

        def get(*args):
            if landed:
                raise RuntimeError("secret-939")
            return real_get(*args)

        with patch.object(ownership, "mark_pack_ready", ready), patch.object(ownership, "get_pack", get):
            result = env.call(tool, arguments)
        assert landed == [True]
        assert "content_pack_list first" in result["error"] and result["pack_id"] == "p939"
        assert "secret-939" not in json.dumps(result)
        assert env.rows() == [("p939", "ready")]

    def test_a_raised_error_names_the_pack_and_the_same_request_finishes_it(
        self, env, tool, arguments
    ):
        with patch("opencrab.mcp.tools.pack._ingest_into_pack", side_effect=RuntimeError("secret-939")):
            result = env.call(tool, arguments)
        assert (result["pack_id"], result["registry_status"]) == ("p939", "creating")
        assert "error" in result and "secret-939" not in json.dumps(result)
        assert env.call(tool, arguments)["status"] == "ok"
        assert env.rows() == [("p939", "ready")]

    def test_a_failed_ready_update_names_the_pack_and_the_same_request_finishes_it(
        self, env, tool, arguments
    ):
        with patch("opencrab.pack.ownership.mark_pack_ready", side_effect=RuntimeError("locked")):
            result = env.call(tool, arguments)
        assert (result["pack_id"], result["registry_status"]) == ("p939", "creating")
        assert "error" in result
        assert env.call(tool, arguments)["resumed"] is True
        assert env.rows() == [("p939", "ready")]

    def test_a_demoted_pack_is_not_said_to_continue(self, env, tool, arguments):
        """On a shared PostgreSQL another host can demote the row during the load."""
        from opencrab.pack.ownership import mark_pack_partial

        def load(pack_id, **_):
            assert mark_pack_partial(env.sql, pack_id, ALICE.user_id)
            raise RuntimeError("secret-939")

        with patch("opencrab.mcp.tools.pack._ingest_into_pack", side_effect=load):
            result = env.call(tool, arguments)
        assert (result["pack_id"], result["registry_status"]) == ("p939", "partial")
        assert "same request" not in result["error"], result


@pytest.mark.parametrize("bad", [{"nodes": [_node(0), "bad"]}, {"edges": ["bad"]}, {"nodes": "bad"}])
def test_an_item_that_is_no_object_is_refused_before_the_reservation(env, bad):
    """The load would stop at it, and so would each retry of the same request."""
    result = env.call("pack_create", {"title": "Pack 939", "pack_id": "p939", **bad})
    assert set(result) == {"error", "edge_errors" if "edges" in bad else "node_errors"}
    assert result["error"].startswith("no pack was created and nothing was written")
    assert env.rows() == [] and env.stored_nodes() == {}


_CHILD = """\
import os, signal, sys
from tests.test_issue939_pack_create_incomplete import CREATE, INGEST, Env

root, layout, tool = sys.argv[1:]
env = Env(root, layout)
real = env.builder.add_node


def add_node(*args, **kwargs):
    if kwargs.get("node_id") == "e939-2":
        os.kill(os.getpid(), signal.SIGKILL)
    return real(*args, **kwargs)


env.builder.add_node = add_node
env.call(tool, CREATE if tool == "pack_create" else INGEST)
"""


@pytest.mark.parametrize("tool", ["pack_create", "pack_ingest"])
@pytest.mark.parametrize("layout", LAYOUTS)
def test_sigkill_during_the_content_load(tmp_path, monkeypatch, layout, tool):
    """The same state after a real SIGKILL of a separate process."""
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    repo = Path(__file__).resolve().parents[1]
    child = subprocess.run(
        [sys.executable, "-c", _CHILD, str(tmp_path), layout, tool], cwd=repo,
        env={**os.environ, "PYTHONPATH": str(repo)}, capture_output=True, text=True, timeout=300,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr[-2000:]
    env = Env(tmp_path, layout)
    try:
        assert env.stored_nodes() == {"e939-0": "p939", "e939-1": "p939"}
        assert env.rows() == [("p939", "creating")]
        _assert_not_readable(env, "p939")
        assert env.call(tool, dict(TOOLS)[tool])["status"] == "ok"
        assert env.rows() == [("p939", "ready")]
    finally:
        env.close()


class TestWhichPackARetryContinues:
    def test_a_generated_id_is_found_by_title(self, env):
        request = {k: v for k, v in CREATE.items() if k not in ("pack_id", "edges")}
        env.die_during("pack_create", request, "e939-2")
        [(first, _)] = env.rows()
        result = env.call("pack_create", request)
        assert (result["pack_id"], result["status"]) == (first, "ok")
        assert env.rows() == [(first, "ready")]

    def test_an_id_with_a_collision_suffix_is_found(self, env):
        assert env.call("pack_create", {"title": "x", "pack_id": "p939"}, BOB)["status"] == "ok"
        request = {k: v for k, v in CREATE.items() if k != "edges"}
        env.die_during("pack_create", request, "e939-2")
        [first] = [p for p, status in env.rows() if status == "creating"]
        assert first.startswith("p939-")
        assert env.call("pack_create", request)["pack_id"] == first
        assert get_pack(env.sql, "p939")["owner_id"] == BOB.user_id

    def test_create_if_missing_continues_an_interrupted_pack_create(self, env):
        env.die_during("pack_create", {**CREATE, "description": "d939"}, "e939-2")
        result = env.call("pack_ingest", INGEST)
        assert result["status"] == "ok" and result["resumed"] is True, result
        row = get_pack(env.sql, "p939")
        assert (row["title"], row["description"], row["status"]) == ("Pack 939", "d939", "ready")
        [anchor] = env.graph.get_nodes_by_id(anchor_node_id("p939"))
        assert env.graph.get_node("Dataset", anchor_node_id("p939"))["title"] == "Pack 939", anchor

    @pytest.mark.parametrize("change", [{"title": "Other"}, {"description": "other"}])
    def test_a_different_title_or_description_makes_a_new_pack(self, env, change):
        env.die_during("pack_create", CREATE, "e939-2")
        result = env.call("pack_create", {**CREATE, **change})
        assert result["pack_id"] != "p939" and "resumed" not in result
        assert get_pack(env.sql, "p939")["status"] == "creating"

    @pytest.mark.parametrize(("tool", "arguments"), TOOLS)
    def test_another_owner_never_reaches_it(self, env, tool, arguments):
        env.die_during(tool, arguments, "e939-2")
        result = env.call(tool, arguments, BOB)
        assert result["pack_id"] != "p939" or result == {
            "error": "pack not found; use pack_create first", "pack_id": "p939"}
        assert "resumed" not in result
        row = get_pack(env.sql, "p939")
        assert (row["owner_id"], row["status"]) == (ALICE.user_id, "creating")

    @pytest.mark.parametrize("kind", ["partial", "fork"])
    @pytest.mark.parametrize(("tool", "arguments"), TOOLS)
    def test_a_partial_row_and_a_fork_row_are_not_continued(self, env, kind, tool, arguments):
        if kind == "partial":
            assert _insert_pack(env.sql, "p939", ALICE.user_id, "Pack 939", "", None, status="partial")
        else:
            begin_pack_creation(env.sql, ALICE.user_id, "p939", "Pack 939", "", forked_from="src939")
        before = get_pack(env.sql, "p939")
        _assert_not_continued(tool, env.call(tool, {**arguments, "edges": []}))
        assert get_pack(env.sql, "p939") == before

    @pytest.mark.parametrize("change", [
        {"nodes": None, "edges": None, "text": "other 939"},
        {"nodes": NODES[1:], "edges": None},
    ])
    @pytest.mark.parametrize(("tool", "arguments"), TOOLS)
    def test_a_request_without_the_stored_items_does_not_continue(
        self, env, tool, arguments, change
    ):
        """It is a different creation. To continue would publish the first items of the other one."""
        env.die_during(tool, arguments, "e939-2")
        result = env.call(tool, {**arguments, **change})
        assert "resumed" not in result
        assert dict(env.rows())["p939"] == "creating"
        if tool == "pack_ingest":
            assert result == {"error": "pack not found; use pack_create first", "pack_id": "p939"}
            assert env.rows() == [("p939", "creating")]
        else:
            assert result["pack_id"].startswith("p939-")
        # The original request still continues its own pack. It is complete when
        # the other creation took none of its node ids.
        result = env.call(tool, arguments)
        assert (result["pack_id"], result["resumed"]) == ("p939", True)
        if tool == "pack_ingest" or not change["nodes"]:
            assert result["status"] == "ok", result

    @pytest.mark.parametrize("extra", ["edge", "source"])
    def test_a_stored_edge_or_document_that_the_request_lacks_does_not_continue(self, env, extra):
        first = {**CREATE, "text_as_node": False}
        with patch("opencrab.pack.ownership.mark_pack_ready", side_effect=RuntimeError("locked")):
            assert "error" in env.call("pack_create", first)
        assert env.rows() == [("p939", "creating")]
        assert env.graph.count_exported_edges_scoped(["p939"]) == 2
        other = {**first, "edges": first["edges"][:1]} if extra == "edge" else {**first, "text": None}
        if extra == "source":
            # Only the document row is left of the text, so the node check cannot see it.
            [source] = env.docs.list_sources_scoped(["p939"], 10)
            other["nodes"] = [*NODES, {"space": "evidence", "node_type": "TextUnit",
                                       "node_id": source["source_id"], "properties": {"text": "x"}}]
        result = env.call("pack_create", other)
        assert result["pack_id"] != "p939" and "resumed" not in result
        assert get_pack(env.sql, "p939")["status"] == "creating"

    @pytest.mark.parametrize("text_as_node", [True, False])
    @pytest.mark.parametrize("tool", ["pack_create", "pack_ingest"])
    def test_a_load_that_ended_before_ready_continues_with_its_text(self, env, tool, text_as_node):
        arguments = {**dict(TOOLS)[tool], "text_as_node": text_as_node}
        with patch("opencrab.pack.ownership.mark_pack_ready", side_effect=RuntimeError("locked")):
            assert "error" in env.call(tool, arguments)
        result = env.call(tool, arguments)
        assert (result["status"], result["resumed"]) == ("ok", True), result
        assert env.rows() == [("p939", "ready")]

    @pytest.mark.parametrize("stored", ["entity at the derived id", "other text"])
    @pytest.mark.parametrize("text_as_node", [True, False])
    def test_other_content_at_an_id_of_the_text_does_not_continue(self, env, text_as_node, stored):
        """The new request would write its text elsewhere and publish the stored item with no error."""
        first = {"pack_id": "p939", "create_if_missing": True, "source_id": "s939"}
        if stored == "other text":
            with patch("opencrab.pack.ownership.mark_pack_ready", side_effect=RuntimeError("locked")):
                assert "error" in env.call("pack_ingest", {**first, "text": "other 939"})
        else:
            entity = {**_node(0), "node_id": "s939#text"}
            entity["properties"] = {**entity["properties"], "text": "body 939"}
            nodes = [entity, _node(1)]
            env.die_during("pack_ingest", {**first, "nodes": nodes}, "e939-1")
        assert env.graph.count_exported_nodes_scoped(["p939"]) == 2
        result = env.call("pack_ingest", {**first, "text": "body 939", "text_as_node": text_as_node})
        assert result == {"error": "pack not found; use pack_create first", "pack_id": "p939"}
        assert env.rows() == [("p939", "creating")]
        assert env.graph.count_exported_nodes_scoped(["p939"]) == 2

    @pytest.mark.parametrize("place", ["source id", "derived id"])
    @pytest.mark.parametrize("text_as_node", [True, False])
    def test_an_entity_with_the_same_text_is_not_the_text_of_the_request(self, env, text_as_node, place):
        """Only the node type tells the stored item from the text that this request writes."""
        log = [{"space": "evidence", "node_type": "LogEntry", "node_id": "s939",
                "properties": {"session_id": "x"}}] if place == "derived id" else []
        entity = {**_node(0), "node_id": "s939#text" if log else "s939"}
        entity["properties"] = {**entity["properties"], "text": "body 939"}
        first = {"pack_id": "p939", "create_if_missing": True, "source_id": "s939"}
        env.die_during("pack_ingest", {**first, "nodes": [*log, entity, _node(1)]}, "e939-1")
        stored = env.graph.count_exported_nodes_scoped(["p939"])
        assert stored == len(log) + 2
        result = env.call("pack_ingest", {**first, "nodes": log, "text": "body 939",
                                          "text_as_node": text_as_node})
        assert result == {"error": "pack not found; use pack_create first", "pack_id": "p939"}
        assert env.rows() == [("p939", "creating")]
        assert env.graph.count_exported_nodes_scoped(["p939"]) == stored

    @pytest.mark.parametrize("slot", [1, 2])
    def test_the_derived_text_of_the_same_request_continues(self, env, slot):
        nodes = [{"space": "evidence", "node_type": "LogEntry", "node_id": "s939",
                  "properties": {"session_id": "x"}}]
        if slot == 2:
            nodes.append({"space": "evidence", "node_type": "TextUnit", "node_id": "s939#text",
                          "properties": {"text": "other 939"}})
        request = {"pack_id": "p939", "create_if_missing": True, "source_id": "s939",
                   "nodes": nodes, "text": "body 939"}
        with patch("opencrab.pack.ownership.mark_pack_ready", side_effect=RuntimeError("locked")):
            assert "error" in env.call("pack_ingest", request)
        assert env.graph.count_exported_nodes_scoped(["p939"]) == len(nodes) + 2
        result = env.call("pack_ingest", request)
        assert (result["status"], result["resumed"]) == ("ok", True), result
        assert result["evidence_node"].startswith("s939#text")
        assert (result["evidence_node"] == "s939#text") is (slot == 1)
        assert env.graph.count_exported_nodes_scoped(["p939"]) == len(nodes) + 2

    @pytest.mark.parametrize(("tool", "arguments"), TOOLS)
    def test_a_changed_property_is_reported_and_the_stored_value_stays(self, env, tool, arguments):
        env.die_during(tool, arguments, "e939-2")
        changed = {**_node(0), "properties": {"name": "changed", "entity_type": "other"}}
        result = env.call(tool, {**arguments, "nodes": [changed, *NODES[1:]]})
        assert (result["pack_id"], result["status"], result["resumed"]) == ("p939", "partial", True)
        assert [e for e in result["node_errors"] if e.startswith("e939-0")], result
        assert env.graph.get_node("Entity", "e939-0")["name"] == "n0"

    @pytest.mark.parametrize(("tool", "arguments"), TOOLS)
    def test_a_store_that_cannot_be_read_continues_nothing(self, env, tool, arguments):
        env.die_during(tool, arguments, "e939-2")
        with patch.object(env.docs, "list_sources_scoped", side_effect=RuntimeError("down")):
            result = env.call(tool, arguments)
        assert "resumed" not in result
        assert dict(env.rows())["p939"] == "creating"

    @pytest.mark.parametrize(("tool", "arguments"), TOOLS)
    def test_a_pack_whose_deletion_started_is_not_continued(self, env, tool, arguments):
        """``delete_pack(resume=True)`` would later delete the new content too."""
        from opencrab.pack.delete_journal import journal_path

        env.die_during(tool, arguments, "e939-2")
        journal = journal_path(env.root, "p939")
        journal.parent.mkdir(parents=True)
        journal.write_text("{}", encoding="utf-8")
        result = env.call(tool, arguments)
        assert "resumed" not in result and "journal" not in json.dumps(result)
        assert dict(env.rows())["p939"] == "creating"
        journal.unlink()
        assert env.call(tool, arguments)["pack_id"] == "p939"

    @pytest.mark.parametrize("env", ["five"], indirect=True)
    @pytest.mark.parametrize(("tool", "arguments"), TOOLS)
    def test_the_row_that_a_five_file_delete_leaves_is_used_again(self, env, tool, arguments):
        from opencrab.pack import load as pack_load
        from tests._vec_helpers import build_vector_store

        env.die_during(tool, arguments, "e939-2")
        vec = build_vector_store("sqlite-vec", env.root, dim=32)
        with principal_scope(ALICE):
            pack_load.delete_pack("p939", env.graph, env.docs, vec, sql=env.sql)
        vec.close()
        assert env.stored_nodes() == {}
        assert env.rows() == [("p939", "creating")]
        result = env.call(tool, arguments)
        assert (result["pack_id"], result["status"]) == ("p939", "ok"), result
        assert env.rows() == [("p939", "ready")]

    def test_an_anchor_conflict_on_a_continued_pack_deletes_nothing(self, env):
        """The first attempt can have written content, so the row must stay."""
        env.die_during("pack_create", CREATE, "e939-2")
        with patch("opencrab.mcp.tools.pack._node_probe_conflict", return_value="unverifiable"):
            result = env.call("pack_create", CREATE)
        assert "error" in result and result["pack_id"] == "p939"
        assert env.rows() == [("p939", "creating")]


@pytest.mark.parametrize(("tool", "arguments"), TOOLS)
class TestARegistryThatOtherDataDirectoriesCanShare:
    """PostgreSQL. The write lock does not prove that the first creation ended (#947).

    These tests only imitate the registry kind. The tests at the end of this file
    use a real PostgreSQL.
    """

    @pytest.fixture(autouse=True)
    def _shared_registry(self, env):
        # Only ``continues_creations`` sees this. SQLStore itself keeps its SQLite SQL.
        class Shared:
            _is_sqlite = False

        from opencrab.pack import ownership

        real = ownership.continues_creations
        assert real(env.sql) is True and real(Shared) is False
        with patch.object(ownership, "continues_creations", lambda _sql: real(Shared)):
            yield

    def test_an_unfinished_pack_is_not_continued(self, env, tool, arguments):
        env.die_during(tool, arguments, "e939-2")
        result = env.call(tool, {**arguments, "edges": []})
        _assert_new_pack_beside_the_unfinished_one(tool, result)
        assert dict(env.rows())["p939"] == "creating"
        _assert_not_readable(env, "p939")

    @pytest.mark.parametrize("stopped", ["load", "ready"])
    def test_the_error_tells_the_way_out(self, env, tool, arguments, stopped):
        target = {"load": "opencrab.mcp.tools.pack._ingest_into_pack",
                  "ready": "opencrab.pack.ownership.mark_pack_ready"}[stopped]
        with patch(target, side_effect=RuntimeError("secret-939")):
            result = env.call(tool, arguments)
        assert (result["pack_id"], result["registry_status"]) == ("p939", "creating")
        assert "delete_pack" in result["error"] and "same request" not in result["error"], result

    @pytest.mark.parametrize("env", ["five"], indirect=True)
    def test_after_the_delete_pack_create_stores_all_content(self, env, tool, arguments):
        from opencrab.pack import load as pack_load
        from tests._vec_helpers import build_vector_store

        env.die_during(tool, arguments, "e939-2")
        vec = build_vector_store("sqlite-vec", env.root, dim=32)
        with principal_scope(ALICE):
            pack_load.delete_pack("p939", env.graph, env.docs, vec, sql=env.sql)
        vec.close()
        # The row stays, so the new pack gets another id.
        result = env.call("pack_create", {**CREATE, "edges": []})
        assert result["status"] == "ok" and result["pack_id"].startswith("p939-"), result


def _while_loading(env: Env, tool: str, arguments: dict, other) -> tuple[dict, object]:
    """Run ``other`` in a second thread while the first call loads its content.

    ``other`` must wait for the write lock that the first call holds.
    """
    from opencrab.mcp.tools import dispatch_tool

    inside, go = threading.Event(), threading.Event()
    results: dict = {}
    real = env.builder.add_node

    def add_node(*args, **kwargs):
        if kwargs.get("node_id") == "e939-2":
            inside.set()
            assert go.wait(60)
        return real(*args, **kwargs)

    def run(name, call):
        with principal_scope(ALICE):
            try:
                results[name] = call()
            except BaseException as exc:  # noqa: BLE001 -- recorded for the assert
                results[name] = exc

    first = threading.Thread(target=run, args=("first", lambda: dispatch_tool(tool, arguments)))
    second = threading.Thread(target=run, args=("second", other))
    with patch("opencrab.mcp.tools._get_context", return_value=env.ctx), \
         patch.object(env.builder, "add_node", add_node):
        first.start()
        assert inside.wait(60), results
        assert env.rows() == [("p939", "creating")]
        second.start()
        second.join(0.5)
        waited = second.is_alive()
        go.set()
        first.join(60)
        second.join(60)
    assert waited, results
    assert isinstance(results.get("first"), dict), results
    return results["first"], results.get("second")


@pytest.mark.parametrize(("tool", "arguments"), TOOLS)
class TestWhileTheFirstCallStillRuns:
    def test_the_same_request_waits_and_does_not_join_the_load(self, env, tool, arguments):
        from opencrab.mcp.tools import dispatch_tool

        first, second = _while_loading(env, tool, arguments, lambda: dispatch_tool(tool, arguments))
        assert first["status"] == "ok" and "resumed" not in first, first
        assert isinstance(second, dict) and "resumed" not in second, second
        assert set(env.stored_nodes().values()) == {"p939"}
        if tool == "pack_ingest":
            assert (second["status"], second["created"]) == ("ok", False), second
            assert env.rows() == [("p939", "ready")]
        else:
            # The documented reason to wait before a new ``pack_create``.
            assert second["pack_id"].startswith("p939-")
            assert "error" in second and len(second["node_errors"]) == len(NODES), second

    def test_the_repair_pass_waits_and_leaves_it(self, env, tool, arguments):
        from opencrab.pack.lifecycle import repair_incomplete_packs

        first, report = _while_loading(env, tool, arguments, lambda: repair_incomplete_packs(
            env.sql, env.graph, env.docs, None, older_than_seconds=0, apply=True,
            data_dir=str(env.root)))
        assert first["status"] == "ok", first
        assert isinstance(report, dict), report
        assert [r["action"] for r in report["rows"]] == ["skipped (row moved before the lock)"]
        assert env.rows() == [("p939", "ready")]


# ---------------------------------------------------------------------------
# The write gate: only the creation call writes into a ``creating`` pack.
# ---------------------------------------------------------------------------


class TestGate:
    def test_other_write_tools_stay_closed(self, env):
        env.die_during("pack_create", CREATE, "e939-2")
        result = env.call("ontology_add_node", {**_node(7), "pack_id": "p939"})
        assert "error" in result
        assert env.graph.get_nodes_by_id("e939-7") == []

    @pytest.mark.parametrize("status", ["ready", "partial", "fork", "missing"])
    def test_the_opening_is_only_for_an_unforked_creating_row(self, env, status):
        if status == "fork":
            begin_pack_creation(env.sql, ALICE.user_id, "p939", "t", forked_from="src939")
        elif status != "missing":
            assert _insert_pack(env.sql, "p939", ALICE.user_id, "t", "", None, status=status)
        with principal_scope(ALICE), pytest.raises(Exception, match="p939|pack_create"):
            env.builder.add_node("concept", "Entity", "e939-0", _node(0)["properties"],
                                 pack_id="p939", create_load=True)
        assert env.stored_nodes() == {}

    def test_a_non_owner_is_refused(self, env):
        from opencrab.pack.ownership import PackNotFoundError

        begin_pack_creation(env.sql, ALICE.user_id, "p939", "t")
        with principal_scope(BOB), pytest.raises(PackNotFoundError):
            env.builder.add_node("concept", "Entity", "e939-0", _node(0)["properties"],
                                 pack_id="p939", create_load=True)

    def test_an_edge_replay_is_not_a_creation_load(self, env):
        with principal_scope(ALICE), pytest.raises(ValueError, match="replace_own"):
            env.builder.add_edge("concept", "e939-0", "related_to", "concept", "e939-1", {},
                                 pack_id="p939", origin="server", replace_own=True, create_load=True)

    @pytest.mark.parametrize("other", ["pack_anchor", "fork_copy"])
    def test_the_openings_are_mutually_exclusive(self, env, other):
        with principal_scope(ALICE), pytest.raises(ValueError, match="mutually exclusive"):
            env.builder.add_node("resource", "Dataset", "dataset:p939", {}, pack_id="p939",
                                 create_load=True, **{other: True})


# ---------------------------------------------------------------------------
# #928: content that was not stored is a tool failure on both eras.
# ---------------------------------------------------------------------------


class TestPartialContentIsAToolFailure:
    BAD_EDGE = {"from_space": "concept", "from_id": "e939-0", "relation": "related_to",
                "to_space": "concept", "to_id": "missing-939"}

    def _rpc(self, env, era, arguments) -> dict:
        from opencrab.mcp.server import MCPServer

        params = {"name": "pack_create", "arguments": arguments}
        if era == "modern":
            params["_meta"] = MODERN_META
        with patch("opencrab.mcp.server.get_settings") as cfg:
            cfg.return_value = MagicMock(
                mcp_server_name="t", mcp_server_version="0", mcp_protocol_versions=None)
            server = MCPServer()
        with patch("opencrab.mcp.tools._get_context", return_value=env.ctx), principal_scope(ALICE):
            return server.handle_request(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})["result"]

    @pytest.mark.parametrize("era", ERAS)
    @pytest.mark.parametrize("bad", ["edge", "node", "text"])
    def test_unsaved_content(self, env, era, bad):
        arguments = {**CREATE, "text": None}
        real = env.builder.add_node
        if bad == "edge":
            arguments["edges"] = [*CONTENT["edges"], self.BAD_EDGE]
        elif bad == "node":
            arguments["nodes"] = [*NODES, {**_node(5), "node_type": "NoSuchType"}]
        else:
            arguments["text"] = "body 939"

        def add_node(*args, **kwargs):
            if kwargs.get("node_type") == "TextUnit":
                raise RuntimeError("secret-939")
            return real(*args, **kwargs)

        with patch.object(env.builder, "add_node", add_node):
            result = self._rpc(env, era, arguments)
        assert result["isError"] is True
        body = json.loads(result["content"][0]["text"])
        assert "secret-939" not in result["content"][0]["text"]
        assert (body["status"], body["pack_id"]) == ("partial", "p939")
        assert body["registry_status"] == "ready"
        assert "pack_ingest" in body["error"]
        assert body["edge_errors"] if bad == "edge" else body["node_errors"]
        assert body["added_nodes"] == 4
        # The pack exists. The caller sends the missing items to pack_ingest.
        assert env.rows() == [("p939", "ready")]
        assert "error" not in env.call("pack_ingest", {"pack_id": "p939", "nodes": [_node(6)]})

    @pytest.mark.parametrize("era", ERAS)
    @pytest.mark.parametrize("lost", ["a store failed", "no store has the text"])
    def test_unsaved_raw_text(self, env, era, lost, monkeypatch):
        """``text_as_node=false`` writes the text through ``write_source``."""
        arguments = {"title": "Pack 939", "text": "body 939", "text_as_node": False}
        if lost == "a store failed":
            status = "error: RuntimeError"
        else:
            # The source id is too long for a graph node, and no other store is available.
            # The document store fails after the check for leftover content: a store that
            # is down before the check stops the creation without a registry row (#920).
            arguments["pack_id"] = "p" * 227
            status = "unavailable"

            def last_answer(pack_id):
                env.docs._available = False
                return False

            monkeypatch.setattr(env.docs, "has_pack_rows", last_answer)
        env.ctx["hybrid"].ingest.return_value = {"stores": {"vector": status}, "vector_id": None}
        result = self._rpc(env, era, arguments)
        body = json.loads(result["content"][0]["text"])
        assert result["isError"] is True, body
        if lost == "no store has the text" and env.layout == "single":
            # The anchor needs the document store too, so the creation fails before the content.
            assert set(body) == {"error", "pack_id", "registry_status"}
            assert body["registry_status"] == "partial"
            assert "None of the content was stored" in body["error"]
            assert env.rows() == [(body["pack_id"], "partial")]
            return
        assert body["status"] == "partial" and "pack_ingest" in body["error"]
        if lost == "no store has the text":
            assert body["node_errors"] and body["text_ingested"] is False
        assert env.rows() == [(body["pack_id"], "ready")]

    @pytest.mark.parametrize("era", ERAS)
    def test_a_complete_creation_is_a_success(self, env, era):
        result = self._rpc(env, era, CREATE)
        assert result.get("isError") in (None, False)
        body = json.loads(result["content"][0]["text"])
        assert body["status"] == "ok"
        assert not {"error", "registry_status", "resumed"} & set(body)

    @pytest.mark.parametrize("env", ["single"], indirect=True)
    @pytest.mark.parametrize("era", ERAS)
    def test_a_failed_anchor_store_in_a_single_file(self, env, era):
        """One transaction holds all stores, so no store can fail alone. The creation
        fails before the content, and no read shows the pack."""
        with patch.object(env.docs, "upsert_node_doc", side_effect=RuntimeError("secret-939")):
            result = self._rpc(env, era, CREATE)
        assert result["isError"] is True and "secret-939" not in json.dumps(result)
        body = json.loads(result["content"][0]["text"])
        assert (body["pack_id"], body["registry_status"]) == ("p939", "partial"), body
        assert env.graph.count_exported_nodes_scoped(["p939"]) == 0
        _assert_not_readable(env, "p939")
        # The error says what works: another pack_create gets another id.
        assert "pack_create" in body["error"]
        again = env.call("pack_create", {**CREATE, "edges": []})
        assert again["status"] == "ok" and again["pack_id"].startswith("p939-"), again

    @pytest.mark.parametrize("promoted", [True, False])
    @pytest.mark.parametrize("env", ["five"], indirect=True)
    def test_content_and_an_optional_anchor_store_failed(self, env, promoted):
        real = env.builder.add_node

        def add_node(*args, **kwargs):
            receipt = real(*args, **kwargs)
            if kwargs.get("pack_anchor"):
                receipt["stores"]["docs"] = "error: RuntimeError"
            return receipt

        with patch.object(env.builder, "add_node", add_node):
            if promoted:
                result = self._rpc(env, "modern", {**CREATE, "edges": [self.BAD_EDGE]})
            else:
                with patch("opencrab.pack.ownership.mark_pack_ready", side_effect=RuntimeError("locked")):
                    result = self._rpc(env, "modern", {**CREATE, "edges": [self.BAD_EDGE]})
        body = json.loads(result["content"][0]["text"])
        assert result["isError"] is True and body["edge_errors"]
        assert body["anchor_errors"] == ["docs: error: RuntimeError"]
        assert body["registry_status"] == ("ready" if promoted else "creating")

    @pytest.mark.parametrize("env", ["five"], indirect=True)
    @pytest.mark.parametrize("era", ERAS)
    def test_only_an_optional_anchor_store_failed(self, env, era):
        """All requested content is stored, so this stays a success (#584, #925).

        A single file rolls the whole anchor back, so this case is for five files.
        See ``test_a_failed_anchor_store_in_a_single_file``.
        """
        real = env.builder.add_node

        def add_node(*args, **kwargs):
            receipt = real(*args, **kwargs)
            if kwargs.get("pack_anchor"):
                receipt["stores"]["docs"] = "error: RuntimeError"
            return receipt

        with patch.object(env.builder, "add_node", add_node):
            result = self._rpc(env, era, CREATE)
        assert result.get("isError") in (None, False)
        body = json.loads(result["content"][0]["text"])
        assert body["status"] == "partial" and body["anchor_errors"] == ["docs: error: RuntimeError"]
        assert "error" not in body
        assert list_incomplete_packs(env.sql) == []


# ---------------------------------------------------------------------------
# The supported single SQLite file, through the dispatcher and its write lock.
# ---------------------------------------------------------------------------


@pytest.fixture
def supported(tmp_path, monkeypatch):
    from tests._version_env import VersionEnv

    built = VersionEnv(tmp_path / "store", monkeypatch)
    yield built
    built.close()


def _dispatch(env, tool: str, arguments: dict, die_at: str | None = None) -> dict:
    from opencrab.mcp import tools

    builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
    real = builder.add_node

    def add_node(*args, **kwargs):
        if die_at is not None and kwargs.get("node_id") == die_at:
            raise ProcessDied
        return real(*args, **kwargs)

    builder.add_node = add_node
    billing = MagicMock()
    billing.on_ingest.return_value = {"ok": True}
    ctx = {"graph": env.graph, "docs": env.docs, "sql": env.sql, "vector": env.vec,
           "builder": builder, "hybrid": MagicMock(), "billing": billing}
    with patch("opencrab.mcp.tools._get_context", return_value=ctx), principal_scope(env.principal):
        return tools.dispatch_tool(tool, arguments)


@pytest.mark.parametrize(("tool", "arguments"), TOOLS)
class TestSupportedSingleFile:
    def _interrupt(self, env, tool, arguments) -> None:
        with pytest.raises(ProcessDied):
            _dispatch(env, tool, arguments, die_at="e939-2")
        env.reopen()
        assert get_pack(env.sql, "p939")["status"] == "creating"
        assert "p939" not in readable_pack_ids(env.sql, env.principal)

    def test_an_old_interrupted_pack_continues(self, supported, tool, arguments):
        env = supported
        self._interrupt(env, tool, arguments)
        env.conn.execute("UPDATE packs SET created_at='2026-01-01 00:00:00', "
                         "updated_at='2026-01-01 00:00:00' WHERE pack_id='p939'")
        env.conn.commit()
        before = env.scalar("SELECT incarnation FROM packs WHERE pack_id='p939'")
        result = _dispatch(env, tool, arguments)
        assert (result["status"], result["pack_id"], result["resumed"]) == ("ok", "p939", True), result
        assert get_pack(env.sql, "p939")["status"] == "ready"
        assert env.scalar("SELECT incarnation FROM packs WHERE pack_id='p939'") == before
        assert env.graph.count_exported_nodes_scoped(["p939"]) == len(NODES) + 2

    def test_a_pending_deletion_is_not_continued(self, supported, tool, arguments):
        """A delete record can stay pending without a journal file. The single file
        refuses each write into that pack, so to continue it could never succeed."""
        env = supported
        # Interrupted before the first item: the request can then complete in a new pack.
        with pytest.raises(ProcessDied):
            _dispatch(env, tool, arguments, die_at="e939-0")
        env.reopen()
        assert get_pack(env.sql, "p939")["status"] == "creating"
        env.conn.execute(
            "INSERT INTO pack_delete_operations (operation_id, pack_id, incarnation, state) "
            "SELECT 'op939', pack_id, incarnation, 'pending' FROM packs WHERE pack_id='p939'")
        env.conn.commit()
        _assert_not_continued(tool, _dispatch(env, tool, {**arguments, "edges": []}))
        assert get_pack(env.sql, "p939")["status"] == "creating"

    def test_the_owner_side_delete_removes_it(self, supported, tool, arguments):
        from opencrab.pack import load as pack_load

        env = supported
        self._interrupt(env, tool, arguments)
        with principal_scope(env.principal):
            pack_load.delete_pack("p939", env.graph, env.docs, env.vec, sql=env.sql)
        assert get_pack(env.sql, "p939") is None
        assert env.graph.count_exported_nodes_scoped(["p939"]) == 0
        result = _dispatch(env, tool, arguments)
        assert result["status"] == "ok" and "resumed" not in result


@pytest.fixture
def postgres(tmp_path, monkeypatch):
    from tests._version_pg_env import PG_URL, PgVersionEnv

    if not PG_URL:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    from opencrab.auth import create_user

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    built = PgVersionEnv(prefix="t939")
    try:
        built.principal = Principal(
            user_id=create_user(built.sql, "owner939"), is_local=False, disabled=False)
        yield built
    finally:
        built.close()


@pytest.mark.parametrize(("tool", "arguments"), TOOLS)
def test_postgresql_keeps_an_interrupted_pack_unread_and_does_not_continue_it(postgres, tool, arguments):
    env = postgres
    with pytest.raises(ProcessDied):
        _dispatch(env, tool, arguments, die_at="e939-2")
    assert get_pack(env.sql, "p939")["status"] == "creating"
    assert "p939" not in readable_pack_ids(env.sql, env.principal)
    assert env.graph.count_exported_nodes_scoped(["p939"]) == 3

    result = _dispatch(env, tool, {**arguments, "edges": []})
    _assert_new_pack_beside_the_unfinished_one(tool, result)
    assert get_pack(env.sql, "p939")["status"] == "creating"
    assert "p939" not in readable_pack_ids(env.sql, env.principal)
    assert env.graph.count_exported_nodes_scoped(["p939"]) == 3


def test_postgresql_creates_the_content_again_after_the_delete(postgres):
    """The way that the documents and the tool text give for PostgreSQL."""
    from opencrab.pack import load as pack_load

    env = postgres
    with pytest.raises(ProcessDied):
        _dispatch(env, "pack_create", CREATE, die_at="e939-2")
    with principal_scope(env.principal):
        pack_load.delete_pack("p939", env.graph, env.docs, env.vec, sql=env.sql)
    assert env.graph.count_exported_nodes_scoped(["p939"]) == 0
    result = _dispatch(env, "pack_create", {**CREATE, "edges": []})
    assert result["status"] == "ok" and "resumed" not in result, result
    assert get_pack(env.sql, result["pack_id"])["status"] == "ready"


@pytest.mark.parametrize(("tool", "arguments"), TOOLS)
def test_postgresql_reports_a_failed_ready_update_with_the_way_out(postgres, tool, arguments):
    env = postgres
    with patch("opencrab.pack.ownership.mark_pack_ready", side_effect=RuntimeError("locked")):
        result = _dispatch(env, tool, arguments)
    assert (result["pack_id"], result["registry_status"]) == ("p939", "creating"), result
    assert "delete_pack" in result["error"] and "same request" not in result["error"], result
