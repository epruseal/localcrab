"""#613, #612: a promotion apply reports every item that is not stored.

``OntologyBuilder.add_node`` and ``add_edge`` report a failed store as a status
string and do not raise. ``harness_promotion_apply`` and its CLI twin
``apply_promotion_package`` counted every returned receipt as written, so a
promotion with an edge that the graph refused was a success.

Both now count only what the graph confirmed and put every other item in
``errors`` with its identity and its reason. An incomplete apply is a tool
failure over MCP and exit code 1 from ``crabharness promotion-apply``. The CLI
dry run checks the edge grammar too (#612).

The tests use the real builder and real local stores. Only the failing store
call is replaced.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from opencrab.stores._single_file import SharedSqliteFile
from tests.test_issue925_graph_write_is_error import (
    ERAS,
    NOT_CONFIRMED,
    SECRET,
    _body,
    _build_env,
    _close,
    _raise,
    lose_transaction,
)

# Literal on purpose: this text is the response contract.
INCOMPLETE = (
    "one or more nodes or edges of this promotion package are not confirmed as stored; see errors for each "
    "item and its reason. Correct the failed items and apply a package that contains only them"
)
IDENTITY_REASON = "pack_id is set by the server and cannot be supplied with a different value"
RESPONSE_KEYS = {
    "package_id", "mission_id", "run_id", "dry_run", "node_receipts", "edge_receipts", "errors",
    "summary",
}


def _node(node_id, **overrides):
    return {
        "space": "resource", "node_type": "Document", "node_id": node_id,
        "properties": {"title": node_id}, **overrides,
    }


def _edge(from_id, to_id, **overrides):
    return {
        "from_space": "resource", "from_id": from_id, "relation": "cites",
        "to_space": "resource", "to_id": to_id, **overrides,
    }


def _package(nodes=(), edges=()):
    return {
        "package_id": "pkg-613", "mission_id": "mis-613", "run_id": "run-613",
        "nodes": list(nodes), "edges": list(edges),
    }


FULL = _package([_node("a613"), _node("b613")], [_edge("a613", "b613")])
# "b613" is never written, so the graph refuses the edge.
MISSING_ENDPOINT = _package([_node("a613")], [_edge("a613", "b613")])
MISSING_STATUS = "no match (missing node: resource/b613)"


@pytest.fixture(autouse=True)
def _crabharness_from_this_checkout(monkeypatch):
    """Load the standalone package from this checkout, not an installed copy."""
    for name in [n for n in sys.modules if n == "crabharness" or n.startswith("crabharness.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.parent / "crabharness"))


# ---------------------------------------------------------------------------
# MCP: harness_promotion_apply
# ---------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path, monkeypatch, bind_test_principal):
    built = _build_env(monkeypatch, tmp_path)
    built.ctx["billing"].on_harness_apply.return_value = {"ok": True}
    yield built
    _close(built)


@pytest.fixture
def single_env(tmp_path, monkeypatch, bind_test_principal):
    """Single SQLite file: the stores share one transaction."""
    shared = SharedSqliteFile(str(tmp_path / "single.db"))
    built = _build_env(monkeypatch, tmp_path, shared=shared)
    built.ctx["billing"].on_harness_apply.return_value = {"ok": True}
    yield built
    _close(built)


def _apply(env, era, package, **arguments):
    return env.call(era, "harness_promotion_apply", {"package": package, **arguments})


def _failed(result):
    """The body of a failed apply. The store exception text never gets out."""
    assert result.get("isError") is True, result
    assert "secret-925" not in result["content"][0]["text"]
    body = _body(result)
    assert body["error"] == INCOMPLETE
    assert set(body) == RESPONSE_KEYS | {"error"}
    assert body["summary"]["errors"] == len(body["errors"]) > 0
    return body


def _succeeded(result, era):
    if era == "legacy":
        assert set(result) == {"content"}
    else:
        assert result["isError"] is False
    body = _body(result)
    assert "error" not in body
    return body


def _billed(env):
    return [call.args[3] for call in env.ctx["billing"].on_harness_apply.call_args_list]


@pytest.mark.parametrize("era", ERAS)
class TestMcpApply:
    def test_fully_stored_package_is_unchanged(self, env, era):
        body = _succeeded(_apply(env, era, FULL), era)
        assert set(body) == RESPONSE_KEYS
        assert body["errors"] == []
        assert body["summary"] == {"nodes_written": 2, "edges_written": 1, "errors": 0}
        assert [r["node_id"] for r in body["node_receipts"]] == ["a613", "b613"]
        assert set(body["node_receipts"][0]) == {"node_id", "receipt_id", "receipt_ts", "stores"}
        assert set(body["edge_receipts"][0]) == {
            "from_id", "relation", "to_id", "receipt_id", "receipt_ts", "stores",
        }
        assert _billed(env) == [2]

    def test_edge_with_a_missing_endpoint(self, env, era):
        body = _failed(_apply(env, era, MISSING_ENDPOINT))
        assert body["summary"] == {"nodes_written": 1, "edges_written": 0, "errors": 1}
        [error] = body["errors"]
        assert set(error) == {"edge", "index", "error", "stores"}
        assert (error["edge"], error["index"]) == ("a613-[cites]->b613", 0)
        assert error["error"] == NOT_CONFIRMED
        assert error["stores"]["graph"] == MISSING_STATUS
        # The receipt is the record of the call, so it stays.
        assert [r["stores"]["graph"] for r in body["edge_receipts"]] == [MISSING_STATUS]
        assert env.graph.get_edge("Document", "a613", "cites", "Document", "b613") is None
        assert _billed(env) == [1]

    def test_only_the_item_the_graph_refused_is_reported(self, env, era, monkeypatch):
        real = env.graph.upsert_node

        def fail_one(node_type, node_id, *args, **kwargs):
            if node_id == "b613":
                raise RuntimeError(SECRET)
            return real(node_type, node_id, *args, **kwargs)

        monkeypatch.setattr(env.graph, "upsert_node", fail_one)
        package = _package([_node("a613"), _node("b613"), _node("c613")], [_edge("a613", "c613")])
        body = _failed(_apply(env, era, package))
        assert body["summary"] == {"nodes_written": 2, "edges_written": 1, "errors": 1}
        [error] = body["errors"]
        assert (error["node_id"], error["index"], error["error"]) == ("b613", 1, NOT_CONFIRMED)
        assert error["stores"]["graph"] == "error: RuntimeError"
        assert len(body["node_receipts"]) == 3
        assert _billed(env) == [2]

    def test_nothing_stored(self, env, era, monkeypatch):
        """Every node fails, so every edge misses its endpoints."""
        monkeypatch.setattr(env.graph, "upsert_node", _raise)
        body = _failed(_apply(env, era, FULL))
        assert body["summary"] == {"nodes_written": 0, "edges_written": 0, "errors": 3}
        assert [e.get("node_id") or e["edge"] for e in body["errors"]] == [
            "a613", "b613", "a613-[cites]->b613",
        ]
        assert _billed(env) == []

    def test_edge_when_the_graph_raises(self, env, era, monkeypatch):
        monkeypatch.setattr(env.graph, "upsert_edge", _raise)
        body = _failed(_apply(env, era, FULL))
        assert body["summary"] == {"nodes_written": 2, "edges_written": 0, "errors": 1}
        assert body["errors"][0]["stores"]["graph"] == "error: RuntimeError"

    def test_graph_unavailable(self, env, era):
        graph = MagicMock(wraps=env.graph)
        graph.available = False
        env.builder._graph = graph
        body = _failed(_apply(env, era, _package([_node("a613")])))
        assert body["summary"]["nodes_written"] == 0
        assert body["errors"][0]["stores"]["graph"] == "unavailable"

    def test_commit_then_raise_keeps_its_receipt_and_marks_the_index_stale(
        self, env, era, monkeypatch
    ):
        """The graph holds the row but did not confirm it (#495). It is not
        counted, and the index is still invalidated because the row exists."""
        real = env.graph.upsert_node

        def commit_then_raise(*args, **kwargs):
            real(*args, **kwargs)
            raise sqlite3.OperationalError(SECRET)

        monkeypatch.setattr(env.graph, "upsert_node", commit_then_raise)
        body = _failed(_apply(env, era, _package([_node("a613")])))
        assert body["summary"]["nodes_written"] == 0
        assert body["node_receipts"][0]["receipt_id"]
        assert env.graph.get_node("Document", "a613") is not None
        env.ctx["hybrid"].invalidate_bm25_cache.assert_called_once_with()

    def test_optional_store_failure_alone_is_a_stored_item(self, env, era, monkeypatch):
        monkeypatch.setattr(env.docs, "upsert_node_doc", _raise)
        monkeypatch.setattr(env.docs, "log_event", _raise)
        body = _succeeded(_apply(env, era, FULL), era)
        assert body["summary"] == {"nodes_written": 2, "edges_written": 1, "errors": 0}
        assert body["node_receipts"][0]["stores"]["docs"] == "error: RuntimeError"
        assert body["edge_receipts"][0]["stores"]["docs"] == "error: RuntimeError"

    def test_refused_items_state_their_reason(self, env, era):
        """The builder raises for these. Each entry names the rule, as the
        single-write tools do, and not only an exception type."""
        _succeeded(_apply(env, era, _package(
            [_node("a613"), _node("b613")], [_edge("a613", "b613", properties={"w": 1})]
        )), era)
        body = _failed(_apply(env, era, _package(
            [_node("x613", node_type="NoSuchType"), _node("a613", properties={"title": "other"})],
            [_edge("a613", "b613", relation="no_such_relation"),
             _edge("a613", "b613", properties={"w": 2})],
        )))
        assert body["summary"] == {"nodes_written": 0, "edges_written": 0, "errors": 4}
        bad_type, node_conflict, bad_relation, edge_conflict = body["errors"]
        assert bad_type["node_id"] == "x613" and "NoSuchType" in bad_type["error"]
        assert node_conflict == {
            "node_id": "a613", "index": 1,
            "error": "a613: this pack already has this node; these properties differ: 'title'; this item was not written. "
                     "Use ontology_update_node to change editable properties.",
        }
        assert "no_such_relation" in bad_relation["error"]
        assert edge_conflict == {
            "edge": "a613-[cites]->b613", "index": 1,
            "error": "edge identity conflict: (a613, cites, b613)",
        }

    def test_repeated_identity_is_told_apart_by_its_index(self, env, era):
        nodes = [_node("a613"), _node("a613", properties={"title": "other"}), _node("b613")]
        edges = [_edge("a613", "b613", properties={"w": 1}),
                 _edge("a613", "b613", properties={"w": 2}),
                 _edge("a613", "b613", properties={"w": 1})]
        body = _failed(_apply(env, era, _package(nodes, edges)))
        assert body["summary"] == {"nodes_written": 2, "edges_written": 2, "errors": 2}
        assert [e["index"] for e in body["errors"]] == [1, 1]

    @pytest.mark.parametrize(("properties", "reason"), [
        ({"title": "t", "format": SECRET}, "property 'format' does not match the node type schema: "
                                           "expected enum, got str"),
        ({"title": {"k": SECRET}}, "property 'title' does not match the node type schema: "
                                   "expected string, got dict"),
        ({"title": "t", "pack": SECRET}, "properties.pack is a retired alias of pack_id and cannot "
                                         "disagree with it; drop it and set pack_id alone"),
        ({"title": "t", "pack_id": SECRET}, IDENTITY_REASON),
    ])
    def test_refusal_text_has_no_property_value(self, env, era, properties, reason):
        """The pack is the default pack of the caller. Its id is not in the text either."""
        from opencrab.auth import current_principal
        from opencrab.pack.ownership import resolve_write_pack

        default_pack = resolve_write_pack(env.ctx["sql"], current_principal(), None)
        env.pack_id = default_pack
        result = _apply(env, era, _package([_node("a613", properties=properties)]))
        body = _failed(result)
        assert body["errors"] == [{"node_id": "a613", "index": 0, "error": reason}]
        assert default_pack not in result["content"][0]["text"]

    def test_edge_refusal_text_has_no_property_value(self, env, era):
        result = _apply(env, era, _package(
            [_node("a613"), _node("b613")], [_edge("a613", "b613", properties={"pack_id": SECRET})]
        ))
        body = _failed(result)
        assert body["errors"] == [
            {"edge": "a613-[cites]->b613", "index": 0, "error": IDENTITY_REASON}
        ]
        assert SECRET not in result["content"][0]["text"]

    def test_single_file_rollback_is_not_written(self, single_env, era, monkeypatch):
        """In one shared transaction an optional store failure rolls the graph
        back, so the same failure that is harmless above loses the item."""
        _succeeded(_apply(single_env, era, _package([_node("a613"), _node("b613")])), era)
        monkeypatch.setattr(single_env.docs, "upsert_node_doc", _raise)
        monkeypatch.setattr(single_env.docs, "log_event", lose_transaction(single_env.ctx["sql"]))
        body = _failed(_apply(single_env, era, _package(
            [_node("c613")], [_edge("a613", "b613")]
        )))
        assert body["summary"] == {"nodes_written": 0, "edges_written": 0, "errors": 2}
        assert [e["stores"]["graph"] for e in body["errors"]] == ["error: rolled back"] * 2
        assert single_env.graph.get_node("Document", "c613") is None
        assert single_env.graph.get_edge("Document", "a613", "cites", "Document", "b613") is None

    @pytest.mark.parametrize("exc", [ValueError(SECRET), RuntimeError(SECRET)])
    def test_exception_from_outside_the_package_is_not_quoted(self, env, era, exc):
        env.ctx["builder"] = MagicMock()
        env.ctx["builder"].add_node.side_effect = exc
        env.ctx["builder"].add_edge.side_effect = exc
        body = _failed(_apply(env, era, FULL))
        text = f"harness_promotion_apply failed ({type(exc).__name__})"
        assert [e["error"] for e in body["errors"]] == [text] * 3

    @pytest.mark.parametrize("receipt", [
        {"receipt_id": "r613", "stores": {"sql": "ok"}},
        {"receipt_id": "r613", "stores": {"graph": None}},
        {"receipt_id": "r613"},
    ])
    def test_receipt_without_a_graph_confirmation_is_not_written(self, env, era, receipt):
        env.ctx["builder"] = MagicMock()
        env.ctx["builder"].add_node.return_value = receipt
        env.ctx["builder"].add_edge.return_value = receipt
        body = _failed(_apply(env, era, FULL))
        assert body["summary"] == {"nodes_written": 0, "edges_written": 0, "errors": 3}
        assert _billed(env) == []

    def test_dry_run_finding_is_an_answer_and_not_a_failure(self, env, era):
        package = _package([_node("a613")], [_edge("a613", "b613", relation="no_such_relation")])
        body = _succeeded(_apply(env, era, package, dry_run=True), era)
        assert [e["edge"] for e in body["errors"]] == ["a613-[no_such_relation]->b613"]

    def test_empty_package_is_not_a_failure(self, env, era):
        body = _succeeded(_apply(env, era, _package()), era)
        assert body["summary"] == {"nodes_written": 0, "edges_written": 0, "errors": 0}


# ---------------------------------------------------------------------------
# CLI: crabharness promotion-apply
# ---------------------------------------------------------------------------


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    """Run the CLI on a bootstrapped local data directory.

    Returns ``(exit code, result, summary line)``.
    """
    from opencrab.auth import bootstrap_local_user
    from opencrab.config import get_settings
    from opencrab.stores.factory import make_sql_store

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("LOCAL_DATA_DIR", str(data))
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    get_settings.cache_clear()
    sql = make_sql_store(get_settings())
    bootstrap_local_user(sql, issue_token=False)
    sql.close()

    def run(package, *flags):
        from crabharness.cli import main

        path = tmp_path / "package.json"
        path.write_text(json.dumps(package), encoding="utf-8")
        monkeypatch.setattr(sys, "argv", ["crabharness", "promotion-apply", str(path), *flags])
        capsys.readouterr()
        with pytest.raises(SystemExit) as stop:
            main()
        out = capsys.readouterr().out
        assert "secret-925" not in out
        payload, line = out.rstrip("\n").rsplit("\n\n", 1)
        return stop.value.code, json.loads(payload), line

    run.data = data
    yield run
    get_settings.cache_clear()


class TestCliApply:
    def test_fully_stored_package(self, cli):
        code, result, line = cli(FULL)
        assert code == 0
        assert result["errors"] == []
        assert result["summary"] == {"nodes_written": 2, "edges_written": 1, "errors": 0}
        assert result["billing"] == {"billed_node_count": 2, "ok": True}
        assert line == "applied: 2 nodes, 1 edges, 0 errors"

    def test_edge_with_a_missing_endpoint(self, cli):
        code, result, line = cli(MISSING_ENDPOINT)
        assert code == 1
        assert result["summary"] == {"nodes_written": 1, "edges_written": 0, "errors": 1}
        [error] = result["errors"]
        assert (error["edge"], error["index"]) == ("a613 -[cites]-> b613", 0)
        assert error["error"] == NOT_CONFIRMED
        assert error["stores"]["graph"] == MISSING_STATUS
        assert len(result["edge_receipts"]) == 1
        assert line == "applied: 1 nodes, 0 edges, 1 errors"

    def test_node_when_the_graph_raises(self, cli, monkeypatch):
        from opencrab.stores.local_graph_store import LocalGraphStore

        monkeypatch.setattr(LocalGraphStore, "upsert_node", _raise)
        code, result, _line = cli(_package([_node("a613")]))
        assert code == 1
        assert result["summary"] == {"nodes_written": 0, "edges_written": 0, "errors": 1}
        [error] = result["errors"]
        assert error["node_id"] == "a613"
        assert error["stores"]["graph"] == "error: RuntimeError"
        assert result["billing"] == {"billed_node_count": 0, "ok": True}

    def test_optional_store_failure_alone_is_a_stored_item(self, cli, monkeypatch):
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        monkeypatch.setattr(LocalSQLDocStore, "upsert_node_doc", _raise)
        code, result, _line = cli(_package([_node("a613")]))
        assert code == 0
        assert result["summary"] == {"nodes_written": 1, "edges_written": 0, "errors": 0}
        assert result["node_receipts"][0]["stores"]["docs"] == "error: RuntimeError"


class TestCliPartlyStored:
    def test_index_tells_the_items_apart(self, cli):
        code, result, _line = cli(_package(
            [_node("a613"), _node("a613", properties={"title": "other"}), _node("b613")],
            [_edge("a613", "b613", properties={"w": 1}), _edge("a613", "b613", properties={"w": 2})],
        ))
        assert code == 1
        assert result["summary"] == {"nodes_written": 2, "edges_written": 1, "errors": 2}
        assert [e["index"] for e in result["errors"]] == [1, 1]

    def test_a_partly_stored_package_bills_the_stored_nodes(self, cli, monkeypatch):
        from opencrab.billing.hooks import BillingHooks
        from opencrab.stores.local_graph_store import LocalGraphStore

        upsert = LocalGraphStore.upsert_node

        def fail_b613(self, node_type, node_id, *args, **kwargs):
            if node_id == "b613":
                raise RuntimeError(SECRET)
            return upsert(self, node_type, node_id, *args, **kwargs)

        billed = []

        def record(self, tenant_id, subject_id, package_id, node_count, edge_count):
            billed.append((node_count, edge_count))
            return {"ok": True}

        monkeypatch.setattr(LocalGraphStore, "upsert_node", fail_b613)
        monkeypatch.setattr(BillingHooks, "on_harness_apply", record)
        code, result, _line = cli(_package([_node("a613"), _node("b613")]))
        assert code == 1
        assert result["summary"] == {"nodes_written": 1, "edges_written": 0, "errors": 1}
        assert len(result["node_receipts"]) == 2
        assert result["billing"] == {"billed_node_count": 1, "ok": True}
        assert billed == [(1, 0)]

    def test_a_refused_item_states_the_rule(self, cli):
        code, result, _line = cli(_package(
            [_node("a613"), _node("b613"), {**_node("c613"), "node_type": "NoSuchType"}],
            [_edge("a613", "b613", relation="no_such_relation")],
        ))
        assert code == 1
        node_error, edge_error = result["errors"]
        assert "'NoSuchType' is not valid in space" in node_error["error"]
        assert "'no_such_relation' is not valid" in edge_error["error"]


# ---------------------------------------------------------------------------
# #115: the billing event keeps the edge count
# ---------------------------------------------------------------------------

EDGE_ONLY = _package(edges=[_edge("b613", "a613")])
# The events of FULL and EDGE_ONLY. A dry run and a promotion that saved nothing leave none.
EVENTS = [
    (2, {"package_id": "pkg-613", "edge_count": 1}),
    (0, {"package_id": "pkg-613", "edge_count": 1}),
]


def _events(path):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("SELECT count, metadata FROM billing_events WHERE event_type = 'harness_apply'")
        return [(count, json.loads(metadata)) for count, metadata in rows]


class TestTheEventKeepsTheEdgeCount:
    @pytest.mark.parametrize("era", ERAS)
    def test_mcp(self, env, era, tmp_path):
        from opencrab.billing.hooks import BillingHooks

        env.ctx["billing"] = hooks = BillingHooks(env.ctx["sql"])
        _succeeded(_apply(env, era, FULL), era)
        _succeeded(_apply(env, era, EDGE_ONLY), era)
        _succeeded(_apply(env, era, EDGE_ONLY, dry_run=True), era)
        _failed(_apply(env, era, _package(edges=[_edge("a613", "gone")])))

        assert _events(tmp_path / "opencrab.db") == EVENTS
        assert hooks.get_usage()["by_type"] == {"harness_apply": 2}

    def test_cli_keeps_the_same_numbers(self, cli):
        assert cli(FULL)[0] == 0
        code, result, _line = cli(EDGE_ONLY)
        assert code == 0 and result["billing"] == {"billed_node_count": 0, "ok": True}
        cli(EDGE_ONLY, "--dry-run")
        assert cli(_package(edges=[_edge("a613", "gone")]))[0] == 1

        assert _events(cli.data / "billing.db") == EVENTS


class TestCliDryRun:
    """#612: the CLI dry run validated the nodes and never read the edges."""

    def test_edge_grammar_is_checked(self, cli):
        # The space pair is directional: claim -> outcome is a defined
        # meta-edge, outcome -> claim is not.
        forward = {"from_space": "claim", "from_id": "c1", "relation": "supports",
                   "to_space": "outcome", "to_id": "o1"}
        backward = {"from_space": "outcome", "from_id": "o1", "relation": "supports",
                    "to_space": "claim", "to_id": "c1"}
        before = sorted(p.name for p in cli.data.iterdir())
        code, result, line = cli(_package(
            [_node("a613")],
            [_edge("a613", "b613"), _edge("a613", "b613", relation="no_such_relation"),
             forward, backward],
        ), "--dry-run")
        assert code == 1
        assert result["edge_receipts"] == [
            {"from_id": "a613", "relation": "cites", "to_id": "b613", "status": "dry_run_valid"},
            {"from_id": "c1", "relation": "supports", "to_id": "o1", "status": "dry_run_valid"},
        ]
        assert [e["edge"] for e in result["errors"]] == [
            "a613 -[no_such_relation]-> b613", "o1 -[supports]-> c1",
        ]
        assert "no_such_relation" in result["errors"][0]["error"]
        assert line == "dry-run: 1 nodes valid, 2 edges valid, 2 errors"
        assert sorted(p.name for p in cli.data.iterdir()) == before

    def test_valid_package(self, cli):
        code, result, line = cli(FULL, "--dry-run")
        assert code == 0
        assert result["errors"] == []
        assert line == "dry-run: 2 nodes valid, 1 edges valid, 0 errors"

    def test_missing_endpoint_is_outside_the_dry_run(self, cli):
        """Grammar only, as in the MCP tool: the live apply reports this edge."""
        code, result, _line = cli(MISSING_ENDPOINT, "--dry-run")
        assert code == 0
        assert len(result["edge_receipts"]) == 1
