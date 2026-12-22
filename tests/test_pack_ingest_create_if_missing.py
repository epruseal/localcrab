"""pack_ingest create_if_missing: create a missing pack and ingest in one call (#584).

The main cases run on a real local store stack (graph, docs, vector, SQL
registry, builder), the same stack tests/test_issue74_ingest_graph_parity.py
builds. Anchor failure branches use a MagicMock builder over a real SQLite
registry, the convention of tests/test_pack_create_lifecycle.py.
"""

from __future__ import annotations

import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text as _sql_text

from opencrab.auth import Principal, principal_scope
from opencrab.config import Settings
from opencrab.pack.ownership import (
    PACK_STATUS_CREATING,
    PACK_STATUS_PARTIAL,
    PACK_STATUS_READY,
    _insert_pack,
    anchor_node_id,
    create_pack,
    get_pack,
)

ALICE = Principal(user_id="user_alice_584", is_local=False, disabled=False)
BOB = Principal(user_id="user_bob_584", is_local=False, disabled=False)

NODE = {"space": "concept", "node_type": "Entity", "node_id": "e-584-1",
        "properties": {"name": "one", "entity_type": "other"}}


@pytest.fixture
def stack(tmp_path, monkeypatch):
    """Real local store stack in ``tmp_path``. ``LOCAL_DATA_DIR`` points the
    MCP write lock at the same folder."""
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.ontology.query import HybridQuery
    from opencrab.stores.factory import (
        make_doc_store,
        make_graph_store,
        make_sql_store,
        make_vector_store,
    )

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    settings = Settings(
        STORAGE_MODE="local", LOCAL_DATA_DIR=str(tmp_path), EMBEDDING_BACKEND="local",
    )
    graph = make_graph_store(settings)
    docs = make_doc_store(settings)
    vector = make_vector_store(settings)
    sql = make_sql_store(settings)
    builder = OntologyBuilder(graph, docs, sql, vec=vector)
    hybrid = HybridQuery(vector, graph)
    hybrid._doc_store = docs
    with sql._engine.begin() as conn:
        for p in (ALICE, BOB):
            conn.execute(
                _sql_text(
                    "INSERT INTO users (user_id, display_name, is_local) VALUES (:u, :u, 0)"
                ),
                {"u": p.user_id},
            )
    billing = MagicMock()
    billing.on_ingest.return_value = {"ok": True}
    ctx = {
        "sql": sql, "neo4j": graph, "mongo": docs, "chroma": vector,
        "builder": builder, "hybrid": hybrid, "billing": billing,
        "rebac": MagicMock(), "impact": MagicMock(),
    }
    try:
        yield ctx
    finally:
        worker = hybrid._bm25_worker
        hybrid.shutdown_bm25()
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.0)
        vector.close()
        graph.close()
        docs.close()
        sql._engine.dispose()


def _ingest(ctx, principal=ALICE, **kwargs) -> dict[str, Any]:
    from opencrab.mcp.tools import pack_ingest

    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        with principal_scope(principal):
            return pack_ingest(**kwargs)


def _reserve(*args) -> bool:
    from opencrab.pack.ownership import ContentStores, reserve_exact_pack_id

    empty = MagicMock()
    empty.has_pack_rows.return_value = False
    return reserve_exact_pack_id(*args, stores=ContentStores(empty, empty, empty))


def _pack_rows(sql, prefix: str) -> list[tuple[str, str, str]]:
    with sql._engine.connect() as conn:
        rows = conn.execute(
            _sql_text("SELECT pack_id, owner_id, status FROM packs WHERE pack_id LIKE :p"),
            {"p": prefix + "%"},
        ).fetchall()
    return sorted((r[0], r[1], r[2]) for r in rows)


def _graph_node(ctx, node_id: str):
    rows = ctx["neo4j"].get_nodes_by_id(node_id)
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Acceptance 1: one call creates and ingests; a repeat keeps one pack.
# ---------------------------------------------------------------------------


class TestOneCallCreateAndIngest:
    def test_missing_pack_is_created_and_ingested_in_one_call(self, stack):
        result = _ingest(stack, pack_id="proj-584", nodes=[NODE], create_if_missing=True)

        assert result["status"] == "ok"
        assert result["pack_id"] == "proj-584"
        assert result["created"] is True
        assert result["added_nodes"] == 1
        assert _pack_rows(stack["sql"], "proj-584") == [
            ("proj-584", ALICE.user_id, PACK_STATUS_READY)
        ]
        assert _graph_node(stack, anchor_node_id("proj-584")) is not None
        node = _graph_node(stack, "e-584-1")
        assert node is not None and node.get("pack_id") == "proj-584"
        assert stack["billing"].on_ingest.call_count == 1

    def test_repeating_the_call_keeps_one_pack_and_does_not_recreate(self, stack):
        first = _ingest(stack, pack_id="proj-584", nodes=[NODE], create_if_missing=True)
        second = _ingest(stack, pack_id="proj-584", nodes=[NODE], create_if_missing=True)

        assert first["created"] is True
        assert second["status"] == "ok"
        assert second["pack_id"] == "proj-584"
        assert second["created"] is False
        assert _pack_rows(stack["sql"], "proj-584") == [
            ("proj-584", ALICE.user_id, PACK_STATUS_READY)
        ]
        assert stack["billing"].on_ingest.call_count == 2

    def test_text_only_call_creates_and_stores_the_text(self, stack):
        result = _ingest(stack, pack_id="proj-584-t", text="본문 하나", create_if_missing=True)

        assert result["status"] == "ok"
        assert result["created"] is True
        assert result["text_ingested"] is True
        assert result["evidence_node"].startswith("proj-584-t:doc:")

    def test_create_title_becomes_the_pack_title_and_defaults_to_the_id(self, stack):
        _ingest(stack, pack_id="titled-584", nodes=[NODE], create_if_missing=True,
                create_title="Project title", title="doc title")
        _ingest(stack, pack_id="untitled-584", nodes=[dict(NODE, node_id="e-584-2")],
                create_if_missing=True)

        assert get_pack(stack["sql"], "titled-584")["title"] == "Project title"
        assert get_pack(stack["sql"], "untitled-584")["title"] == "untitled-584"
        assert get_pack(stack["sql"], "titled-584")["visibility"] == "private"
        # The anchor takes the pack title, never the document title.
        assert _graph_node(stack, anchor_node_id("titled-584")).get("title") == "Project title"


# ---------------------------------------------------------------------------
# Acceptance 2: concurrent requests make one pack and all get the same id.
# ---------------------------------------------------------------------------


class TestConcurrentRequests:
    def test_concurrent_dispatch_calls_converge_on_one_pack(self, stack):
        from opencrab.mcp.tools import dispatch_tool

        workers = 4
        barrier = threading.Barrier(workers)
        results: list[Any] = [None] * workers

        def run(i: int) -> None:
            with principal_scope(ALICE):
                barrier.wait()
                try:
                    results[i] = dispatch_tool(
                        "pack_ingest",
                        {"pack_id": "race-584",
                         "nodes": [dict(NODE, node_id=f"race-node-{i}")],
                         "create_if_missing": True},
                    )
                except Exception as exc:  # noqa: BLE001 -- recorded for the assert
                    results[i] = exc

        # One patch in this thread for the whole run. A patch per worker
        # thread is not thread-safe: the workers can restore each other's
        # mocks out of order and leave one installed after the test.
        with patch("opencrab.mcp.tools._get_context", return_value=stack):
            threads = [threading.Thread(target=run, args=(i,)) for i in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=120)

        assert all(isinstance(r, dict) for r in results), results
        assert {r["pack_id"] for r in results} == {"race-584"}
        assert all(r["status"] == "ok" for r in results), results
        assert sum(1 for r in results if r["created"] is True) == 1
        assert _pack_rows(stack["sql"], "race-584") == [
            ("race-584", ALICE.user_id, PACK_STATUS_READY)
        ]

    def test_exact_reservation_never_negotiates_a_suffix(self, stack):
        sql = stack["sql"]
        assert _reserve(sql, ALICE.user_id, "exact-584", "t", "") is True
        assert _reserve(sql, ALICE.user_id, "exact-584", "t", "") is False
        assert _reserve(sql, BOB.user_id, "exact-584", "t", "") is False
        assert _pack_rows(sql, "exact-584") == [
            ("exact-584", ALICE.user_id, PACK_STATUS_CREATING)
        ]

    def test_exact_reservation_skips_the_insert_when_a_row_is_present(self, stack):
        # A row under deletion keeps its packs row, and _insert_pack's
        # pending-deletion check would raise before the PK check. Seeing the
        # row first must stop the call before that INSERT.
        sql = stack["sql"]
        _foreign_row(sql, "held-584", PACK_STATUS_READY)
        with patch("opencrab.pack.ownership._insert_pack",
                   side_effect=AssertionError("INSERT attempted")):
            assert _reserve(sql, ALICE.user_id, "held-584", "t", "") is False

    def test_exact_reservation_reads_a_failed_lookup_as_occupied(self, stack):
        sql = stack["sql"]
        with (
            patch("opencrab.pack.ownership.get_pack", side_effect=RuntimeError("down")),
            patch("opencrab.pack.ownership._insert_pack",
                  side_effect=AssertionError("INSERT attempted")),
        ):
            assert _reserve(sql, ALICE.user_id, "unread-584", "t", "") is False


# ---------------------------------------------------------------------------
# Acceptance 3: another owner's private pack gets today's response, no writes.
# ---------------------------------------------------------------------------


def _foreign_row(sql, pack_id: str, status: str, visibility: str = "private") -> None:
    assert _insert_pack(sql, pack_id, BOB.user_id, "t", "", None, status=status)
    if visibility != "private":
        with sql._engine.begin() as conn:
            conn.execute(
                _sql_text("UPDATE packs SET visibility = :v WHERE pack_id = :p"),
                {"v": visibility, "p": pack_id},
            )


class TestExistenceNonDisclosure:
    @pytest.mark.parametrize(
        "status", [PACK_STATUS_READY, PACK_STATUS_CREATING, PACK_STATUS_PARTIAL]
    )
    def test_foreign_private_pack_gets_todays_not_found_and_nothing_is_written(
        self, stack, status
    ):
        _foreign_row(stack["sql"], "bob-584", status)
        before = _pack_rows(stack["sql"], "bob-584")

        flagged = _ingest(stack, pack_id="bob-584", nodes=[NODE], create_if_missing=True)
        plain = _ingest(stack, pack_id="bob-584", nodes=[NODE])
        absent = _ingest(stack, pack_id="nobody-584", nodes=[NODE])

        assert flagged == plain
        assert flagged == {"error": "pack not found; use pack_create first", "pack_id": "bob-584"}
        assert set(absent) == set(flagged)
        assert absent["error"] == flagged["error"]
        assert _pack_rows(stack["sql"], "bob-584") == before
        assert _graph_node(stack, "e-584-1") is None
        stack["billing"].on_ingest.assert_not_called()

    @pytest.mark.parametrize("kwargs", [{}, {"nodes": [NODE]}])
    def test_occupied_malformed_or_empty_requests_get_todays_response(self, stack, kwargs):
        # A Hangul id fails validate_pack_id_format; an earlier auto-slugged
        # pack_create can still have registered it. An empty request is the
        # other check that must not change the answer for an occupied id.
        _foreign_row(stack["sql"], "한글팩", PACK_STATUS_READY)
        _foreign_row(stack["sql"], "bob-empty-584", PACK_STATUS_READY)

        for pack_id in ("한글팩", "bob-empty-584"):
            flagged = _ingest(stack, pack_id=pack_id, create_if_missing=True, **kwargs)
            plain = _ingest(stack, pack_id=pack_id, **kwargs)
            assert flagged == plain
            assert flagged["error"] == "pack not found; use pack_create first"
        stack["billing"].on_ingest.assert_not_called()

    def test_foreign_public_pack_gets_todays_not_writable_response(self, stack):
        _foreign_row(stack["sql"], "bobpub-584", PACK_STATUS_READY, visibility="public-read")

        flagged = _ingest(stack, pack_id="bobpub-584", nodes=[NODE], create_if_missing=True)
        plain = _ingest(stack, pack_id="bobpub-584", nodes=[NODE])

        assert flagged == plain
        assert flagged["error"] == "PACK_NOT_WRITABLE: not the pack owner"
        assert _graph_node(stack, "e-584-1") is None


# ---------------------------------------------------------------------------
# Acceptance 4: calls without the flag behave as before.
# ---------------------------------------------------------------------------


class TestUnchangedWithoutFlag:
    @pytest.mark.parametrize("flag", [{}, {"create_if_missing": False}, {"create_if_missing": "true"}])
    def test_missing_pack_without_a_true_flag_is_still_not_found(self, stack, flag):
        result = _ingest(stack, pack_id="absent-584", nodes=[NODE], **flag)

        assert result == {"error": "pack not found; use pack_create first", "pack_id": "absent-584"}
        assert _pack_rows(stack["sql"], "absent-584") == []

    def test_own_pack_without_the_flag_has_no_created_key(self, stack):
        create_pack(stack["sql"], ALICE.user_id, "mine-584")
        result = _ingest(stack, pack_id="mine-584", nodes=[NODE])

        assert result["status"] == "ok"
        assert "created" not in result


# ---------------------------------------------------------------------------
# Errors and edges.
# ---------------------------------------------------------------------------


class TestErrorsAndEdges:
    def test_malformed_unoccupied_id_is_not_created(self, stack):
        result = _ingest(stack, pack_id="bad/id", nodes=[NODE], create_if_missing=True)

        assert result == {"error": "pack not found; use pack_create first", "pack_id": "bad/id"}
        assert _pack_rows(stack["sql"], "bad") == []

    def test_over_budget_id_is_not_created(self, stack):
        from opencrab.pack.ownership import PACK_ID_BUDGET

        long_id = "a" * (PACK_ID_BUDGET + 1)
        result = _ingest(stack, pack_id=long_id, nodes=[NODE], create_if_missing=True)

        assert result["error"] == "pack not found; use pack_create first"
        assert _pack_rows(stack["sql"], "aaaa") == []

    def test_empty_content_creates_nothing(self, stack):
        result = _ingest(stack, pack_id="empty-584", create_if_missing=True)

        assert result == {"error": "pack not found; use pack_create first", "pack_id": "empty-584"}
        assert _pack_rows(stack["sql"], "empty-584") == []

    def test_create_title_is_ignored_without_the_flag(self, stack):
        create_pack(stack["sql"], ALICE.user_id, "keep-584", "Original")
        result = _ingest(stack, pack_id="keep-584", nodes=[NODE], create_title="Other")

        assert result["status"] == "ok"
        assert get_pack(stack["sql"], "keep-584")["title"] == "Original"

    def test_graph_unavailable_creates_nothing(self, stack):
        graph = MagicMock()
        graph.available = False
        result = _ingest(dict(stack, neo4j=graph), pack_id="down-584", nodes=[NODE],
                         create_if_missing=True)

        assert result == {"error": "graph store unavailable"}
        assert _pack_rows(stack["sql"], "down-584") == []

    @pytest.mark.parametrize(("status", "forked_from"), [
        (PACK_STATUS_PARTIAL, None), (PACK_STATUS_CREATING, "src-584"),
    ])
    def test_own_incomplete_pack_is_not_found_and_not_recreated(self, stack, status, forked_from):
        """An own ``creating`` row that no fork reserved is continued instead (#939)."""
        assert _insert_pack(stack["sql"], "half-584", ALICE.user_id, "t", "", forked_from,
                            status=status)

        result = _ingest(stack, pack_id="half-584", nodes=[NODE], create_if_missing=True)

        assert result == {"error": "pack not found; use pack_create first", "pack_id": "half-584"}
        assert _pack_rows(stack["sql"], "half-584") == [("half-584", ALICE.user_id, status)]
        assert _graph_node(stack, "e-584-1") is None


# ---------------------------------------------------------------------------
# Failure between creation and first ingest (mocked builder, real registry).
# ---------------------------------------------------------------------------


@pytest.fixture
def sql_only():
    from opencrab.stores.sql_store import SQLStore
    from tests._pack_fixtures import ensure_test_user

    store = SQLStore("sqlite:///:memory:")
    ensure_test_user(store, ALICE.user_id)
    return store


def _mock_ctx(sql, **overrides):
    builder = MagicMock()
    builder.add_node.return_value = {"stores": {"graph": "ok"}}
    ctx = {
        "neo4j": MagicMock(), "chroma": MagicMock(), "mongo": MagicMock(),
        "sql": sql, "builder": builder, "rebac": MagicMock(), "impact": MagicMock(),
        "hybrid": MagicMock(), "billing": MagicMock(),
    }
    ctx["neo4j"].available = True
    for name in ("neo4j", "mongo", "chroma"):
        ctx[name].has_pack_rows.return_value = False
    ctx["neo4j"].get_node.return_value = None
    ctx["neo4j"].get_node_by_id.return_value = None
    ctx["neo4j"].get_nodes_by_id.return_value = []
    ctx["neo4j"].get_edge.return_value = None
    ctx["neo4j"].lookup_node_type.return_value = "Entity"
    ctx["mongo"].get_node_doc.return_value = None
    ctx["mongo"].get_source.return_value = None
    ctx["chroma"].get_by_id.return_value = None
    ctx["billing"].on_ingest.return_value = {"ok": True}
    ctx.update(overrides)
    return ctx


class TestFailureBetweenCreationAndIngest:
    def test_unconfirmed_anchor_leaves_partial_row_and_ingests_nothing(self, sql_only):
        from opencrab.pack.lifecycle import ANCHOR_ABSENT

        ctx = _mock_ctx(sql_only)
        ctx["builder"].add_node.return_value = {"stores": {"graph": "error: down"}}
        with patch("opencrab.pack.lifecycle.anchor_verdict", return_value=ANCHOR_ABSENT):
            result = _ingest(ctx, pack_id="fail-584", nodes=[NODE], create_if_missing=True)

        assert result["pack_id"] == "fail-584"
        assert result["registry_status"] == PACK_STATUS_PARTIAL
        assert "error" in result
        assert get_pack(sql_only, "fail-584")["status"] == PACK_STATUS_PARTIAL
        # Only the anchor write; no content write and no metering.
        assert ctx["builder"].add_node.call_count == 1
        ctx["billing"].on_ingest.assert_not_called()

        again = _ingest(ctx, pack_id="fail-584", nodes=[NODE], create_if_missing=True)
        assert again == {"error": "pack not found; use pack_create first", "pack_id": "fail-584"}

    def test_item_failure_after_creation_keeps_the_pack_ready_and_a_resend_ingests(
        self, sql_only
    ):
        ctx = _mock_ctx(sql_only)
        anchor_ok = {"stores": {"graph": "ok"}}
        item_fail = {"stores": {"graph": "error: transient"}}
        ctx["builder"].add_node.side_effect = [anchor_ok, item_fail]
        first = _ingest(ctx, pack_id="retry-584", nodes=[NODE], create_if_missing=True)

        assert first["created"] is True
        assert first["status"] == "partial"
        assert first["retryable"] is True
        assert get_pack(sql_only, "retry-584")["status"] == PACK_STATUS_READY

        ctx["builder"].add_node.side_effect = None
        ctx["builder"].add_node.return_value = {"stores": {"graph": "ok"}}
        second = _ingest(ctx, pack_id="retry-584", nodes=[NODE], create_if_missing=True)
        assert second["status"] == "ok"
        assert second["created"] is False
        assert second["pack_id"] == "retry-584"

    def test_anchor_optional_store_failure_is_reported_without_changing_status(
        self, sql_only
    ):
        ctx = _mock_ctx(sql_only)
        ctx["builder"].add_node.side_effect = [
            {"stores": {"graph": "ok", "vector": "error: down"}},
            {"stores": {"graph": "ok"}},
        ]
        result = _ingest(ctx, pack_id="opt-584", nodes=[NODE], create_if_missing=True)

        assert result["status"] == "ok"
        assert result["created"] is True
        assert result["anchor_errors"] and "vector" in result["anchor_errors"][0]


# ---------------------------------------------------------------------------
# Post-implementation round 1: malformed input must not create a pack, and the
# exact reservation's unknown-outcome INSERT is reconciled.
# ---------------------------------------------------------------------------


def _all_pack_ids(sql) -> list[str]:
    with sql._engine.connect() as conn:
        return sorted(r[0] for r in conn.execute(_sql_text("SELECT pack_id FROM packs")))


class TestMalformedInputCreatesNothing:
    @pytest.mark.parametrize("raw_id", [None, False, 41])
    def test_non_string_pack_id_gets_todays_response_and_writes_nothing(self, stack, raw_id):
        before = _all_pack_ids(stack["sql"])

        flagged = _ingest(stack, pack_id=raw_id, nodes=[NODE], create_if_missing=True)
        plain = _ingest(stack, pack_id=raw_id, nodes=[NODE])

        assert flagged == plain
        assert flagged["error"] == "pack not found; use pack_create first"
        assert _all_pack_ids(stack["sql"]) == before
        assert _graph_node(stack, "e-584-1") is None
        stack["billing"].on_ingest.assert_not_called()

    def test_non_string_pack_id_through_dispatch_writes_nothing(self, stack):
        from opencrab.mcp.tools import dispatch_tool

        before = _all_pack_ids(stack["sql"])
        with patch("opencrab.mcp.tools._get_context", return_value=stack):
            with principal_scope(ALICE):
                flagged = dispatch_tool(
                    "pack_ingest", {"pack_id": None, "nodes": [NODE], "create_if_missing": True}
                )
                plain = dispatch_tool("pack_ingest", {"pack_id": None, "nodes": [NODE]})

        assert flagged == plain
        assert _all_pack_ids(stack["sql"]) == before
        stack["billing"].on_ingest.assert_not_called()

    def test_integer_id_of_an_own_ready_pack_keeps_the_existing_path(self, stack):
        # The string check runs only where today's call answers not found, so
        # an integer that today's path reads as an existing own pack still
        # ingests there.
        create_pack(stack["sql"], ALICE.user_id, "41")

        result = _ingest(stack, pack_id=41, nodes=[NODE], create_if_missing=True)

        assert result["status"] == "ok"
        assert result["pack_id"] == "41"
        assert result["created"] is False
        assert stack["billing"].on_ingest.call_count == 1

    @pytest.mark.parametrize(
        "content",
        [
            {"text": 41},
            {"nodes": NODE},
            {"nodes": [41]},
            {"text": "본문", "nodes": [41]},
            {"text": "본문", "edges": "not-a-list"},
        ],
        ids=["int-text", "dict-nodes", "int-node", "text-plus-bad-node", "text-plus-bad-edges"],
    )
    def test_malformed_content_gets_not_found_and_writes_nothing(self, stack, content):
        result = _ingest(stack, pack_id="bad-content-584", create_if_missing=True, **content)

        assert result == {
            "error": "pack not found; use pack_create first",
            "pack_id": "bad-content-584",
        }
        assert _pack_rows(stack["sql"], "bad-content-584") == []
        stack["billing"].on_ingest.assert_not_called()

    def test_text_with_an_empty_node_list_is_created(self, stack):
        result = _ingest(stack, pack_id="text-empty-584", text="본문", nodes=[],
                         create_if_missing=True)

        assert result["status"] == "ok"
        assert result["created"] is True
        assert result["text_ingested"] is True
        assert _pack_rows(stack["sql"], "text-empty-584") == [
            ("text-empty-584", ALICE.user_id, PACK_STATUS_READY)
        ]

    def test_non_string_create_title_falls_back_to_the_pack_id(self, stack):
        result = _ingest(stack, pack_id="int-title-584", nodes=[NODE], create_if_missing=True,
                         create_title=41)

        assert result["created"] is True
        assert get_pack(stack["sql"], "int-title-584")["title"] == "int-title-584"

    def test_string_flag_on_an_own_ready_pack_has_no_created_key(self, stack):
        create_pack(stack["sql"], ALICE.user_id, "mine-str-584")

        result = _ingest(stack, pack_id="mine-str-584", nodes=[NODE], create_if_missing="true")

        assert result["status"] == "ok"
        assert "created" not in result


class TestReservationInsertOutcomeUnknown:
    def test_insert_that_lands_then_raises_is_reconciled_as_created(self, stack):
        from opencrab.pack import ownership

        real_insert = ownership._insert_pack

        def landed_then_raised(*args, **kwargs):
            assert real_insert(*args, **kwargs)
            raise RuntimeError("acknowledgement lost")

        with patch("opencrab.pack.ownership._insert_pack", side_effect=landed_then_raised):
            first = _ingest(stack, pack_id="ack-584", nodes=[NODE], create_if_missing=True)

        assert first["status"] == "ok"
        assert first["created"] is True
        assert _pack_rows(stack["sql"], "ack-584") == [
            ("ack-584", ALICE.user_id, PACK_STATUS_READY)
        ]
        assert stack["billing"].on_ingest.call_count == 1

        again = _ingest(stack, pack_id="ack-584", nodes=[NODE], create_if_missing=True)
        assert again["created"] is False

    def test_insert_that_raises_without_landing_reports_registration_failure(self, stack):
        with patch("opencrab.pack.ownership._insert_pack",
                   side_effect=RuntimeError("registry down")):
            result = _ingest(stack, pack_id="down-reg-584", nodes=[NODE], create_if_missing=True)

        assert result == {"error": "pack registration failed (RuntimeError)"}
        assert _pack_rows(stack["sql"], "down-reg-584") == []
        assert _graph_node(stack, "e-584-1") is None
        stack["billing"].on_ingest.assert_not_called()
