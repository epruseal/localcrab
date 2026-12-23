"""#827: the latency warning does not depend on packs outside the search scope.

Design: docs/issue-827-bm25-latency-warning-scope.md. The budgets are forced to end,
so every search is over its budget. The same caller's same query must get the same
results, scores, order and warnings whether or not another user's private pack
exists.

The private pack holds out-of-scope data for two separate causes:

- ``HIDDEN`` occurs only in the private pack. ``BASE`` is common with and without
  the private pack. Before #827 the warning for ``BASE HIDDEN`` counted ``HIDDEN``
  as an indexed query term: only the denominator differed ("1 of 2" against
  "1 of 1").
- Many documents with ``LOCAL`` make that term common in the whole index while it
  is rare in the scope. Before #827 this added a latency warning that the store
  without the private pack did not give.

Each comparison runs twice. The first one drops an elapsed time from the text, so
on the old text it fails for the scope reason only. The second one compares the
text as it is: the elapsed time changed the response size that the response
budget cuts. The new text has no elapsed time, so the first step does not touch it.
"""

from __future__ import annotations

import re
import sqlite3

import pytest

from opencrab.stores import _node_bm25_sqlite as nbm
from tests.test_bm25_scope_stats import _hybrid
from tests.test_node_bm25_prune import _shape, _store

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 43, 0),
    reason="FTS5 contentless_delete needs SQLite 3.43 or newer",
)

BASE = "zqbase"  # in every document: common with and without the private pack
LOCAL = "zqlocal"  # in one of six in-scope documents and in 20 of 21 private documents
HIDDEN = "zqhidden"  # in the private pack only
IN_SCOPE = ["pa", "pb"]
SECRET = "secret-x"
QUESTIONS = [f"{BASE} {HIDDEN}", LOCAL, f"{LOCAL} {HIDDEN}", HIDDEN, BASE]
SCOPES = [IN_SCOPE, ["pa"]]
SLOW = "BM25 latency over budget: the search took longer than -1 ms"
_ELAPSED = re.compile(r"^(BM25 latency over budget: )-?\d+( ms)")


@pytest.fixture(autouse=True)
def _over_budget(monkeypatch):
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", -1.0)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", -1.0)


def _texts(*, secret: bool) -> list[tuple[str, str, str]]:
    """``(pack_id, node_id, text)`` rows; the in-scope rows are the same in both stores."""
    rows = [(IN_SCOPE[i % 2], f"n{i}", " ".join([BASE, *([LOCAL] if i == 0 else []), f"fill{i}"]))
            for i in range(6)]
    if secret:
        rows += [(SECRET, f"s{i}", f"{BASE} {LOCAL} other{i}") for i in range(20)]
        rows.append((SECRET, "s-hidden", f"{BASE} {HIDDEN} other"))
    return rows


def _fill(store, *, secret: bool) -> None:
    for pack_id, node_id, text in _texts(secret=secret):
        store.upsert_node_doc("evidence", "Note", node_id, {"text": text, "pack_id": pack_id})
    assert store.node_bm25_sync_pending() == 0


def _without_elapsed(warnings: list[str]) -> list[str]:
    return [_ELAPSED.sub(r"\1N\2", w) for w in warnings]


def _same_warnings(got: list[str], want: list[str], case) -> None:
    assert _without_elapsed(got) == _without_elapsed(want), case
    assert got == want, case


def _latency(warnings: list[str]) -> list[str]:
    return [w for w in warnings if w.startswith("BM25 latency over budget")]


@pytest.fixture
def twins(tmp_path):
    with_secret, without = _store(tmp_path, "with.db"), _store(tmp_path, "without.db")
    _fill(with_secret, secret=True)
    _fill(without, secret=False)
    return with_secret, without


@pytest.mark.parametrize("q", QUESTIONS)
def test_the_db_search_warning_ignores_an_out_of_scope_pack(twins, q):
    with_secret, without = twins
    for scope in SCOPES:
        for per_pack in (False, True):
            got, got_w = with_secret.node_bm25_search(
                q, pack_ids=scope, spaces=None, limit=10, per_pack=per_pack)
            want, want_w = without.node_bm25_search(
                q, pack_ids=scope, spaces=None, limit=10, per_pack=per_pack)
            case = (q, scope, per_pack)
            if per_pack:
                assert {p: _shape(h) for p, h in got.items()} == \
                    {p: _shape(h) for p, h in want.items()}, case
            else:
                assert _shape(got) == _shape(want), case
            _same_warnings(got_w, want_w, case)
            # Every search is over the forced budget, so each one warns once.
            assert got_w == [SLOW], case


@pytest.mark.parametrize("q", QUESTIONS)
def test_hybrid_query_warnings_ignore_an_out_of_scope_pack(twins, monkeypatch, q):
    monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", "1")
    hq_with, hq_without = (_hybrid(s) for s in twins)
    try:
        for scope in SCOPES:
            for rerank in (True, False):
                got = hq_with.query(q, pack_ids=scope, limit=8, use_fts=False,
                                    use_rerank=rerank)
                want = hq_without.query(q, pack_ids=scope, limit=8, use_fts=False,
                                        use_rerank=rerank)
                case = (q, scope, rerank)
                assert [r.to_dict() for r in got.results] == \
                    [r.to_dict() for r in want.results], case
                _same_warnings(got.warnings, want.warnings, case)
                assert _latency(got.warnings) == [SLOW], case
            per, per_w = hq_with._bm25_search_per_pack_with_warnings(
                q, None, 5, pack_ids=scope)
            per_want, per_want_w = hq_without._bm25_search_per_pack_with_warnings(
                q, None, 5, pack_ids=scope)
            assert {p: _shape(h) for p, h in per.items()} == \
                {p: _shape(h) for p, h in per_want.items()}, (q, scope)
            _same_warnings(per_w, per_want_w, (q, scope))
            assert _latency(per_w) == [SLOW], (q, scope)
    finally:
        hq_with.shutdown_bm25()
        hq_without.shutdown_bm25()


# ---------------------------------------------------------------------------
# MCP ontology_query: the response that leaves the server
# ---------------------------------------------------------------------------


def _world(tmp_path, *, secret: bool) -> dict:
    from opencrab.auth import Principal, create_user
    from opencrab.pack.ownership import create_pack
    from opencrab.stores.local_graph_store import LocalGraphStore
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
    from opencrab.stores.sql_store import SQLStore
    from tests._vec_helpers import build_vector_store
    from tests.test_pack_family_585 import _node

    tmp_path.mkdir(parents=True, exist_ok=True)
    world = {
        "vec": build_vector_store("sqlite-vec", tmp_path),
        "graph": LocalGraphStore(str(tmp_path / "graph.db")),
        "docs": LocalSQLDocStore(str(tmp_path / "doc.db")),
        "sql": SQLStore(f"sqlite:///{tmp_path / 'registry.db'}"),
    }
    sql = world["sql"]
    alice = Principal(user_id=create_user(sql, "Alice"), is_local=False, disabled=False)
    bob = Principal(user_id=create_user(sql, "Bob"), is_local=False, disabled=False)
    world.update(alice=alice, bob=bob)
    for pack_id in IN_SCOPE:
        create_pack(sql, alice.user_id, pack_id, title=f"pack {pack_id}")
    if secret:
        create_pack(sql, bob.user_id, SECRET, title="private")
    for pack_id, node_id, text in _texts(secret=secret):
        _node(world, pack_id, node_id, text)
    assert world["docs"].node_bm25_sync_pending() == 0
    return world


@pytest.fixture
def worlds(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from tests.test_pack_family_585 import _close

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENCRAB_BM25_DEBOUNCE", "0")
    monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", "1")
    made = []
    try:
        made.append(_world(tmp_path / "with", secret=True))
        made.append(_world(tmp_path / "without", secret=False))
        yield made
    finally:
        for w in made:
            _close(w)


def _pack_filter(resp: dict) -> dict:
    """``pack_filter`` without each world's own default pack id (a random name per user)."""
    out = dict(resp["pack_filter"])
    if out["pack_ids"] is not None:  # the size of the whole scope is in pack_count (#1068)
        out["pack_ids"] = [p for p in out["pack_ids"] if not p.startswith("default-")]
    return out


def test_mcp_query_warnings_ignore_an_out_of_scope_pack(worlds, monkeypatch):
    from opencrab.services import pack_selection as ps
    from tests.test_pack_family_585 import _mcp_ask, _mcp_ctx

    with_world, without_world = worlds
    with_ctx = _mcp_ctx(with_world, monkeypatch)
    without_ctx = _mcp_ctx(without_world, monkeypatch)
    slow_code = ps.mcp_warning_text(ps.PackWarning(ps.AUTO_PACK_PROBE_SLOW))
    probed = 0
    failures = []
    for q in QUESTIONS:
        for kwargs in ({"pack_ids": IN_SCOPE}, {"pack_ids": ["pa"]}, {"auto_pack": True}, {}):
            got = _mcp_ask(with_ctx, with_world["alice"], q, limit=10, **kwargs)
            want = _mcp_ask(without_ctx, without_world["alice"], q, limit=10, **kwargs)
            case = (q, kwargs)
            try:
                assert got["results"] == want["results"], case
                _same_warnings(got.get("warnings") or [], want.get("warnings") or [], case)
                assert _latency(got.get("warnings") or []) == [SLOW], case
                assert _pack_filter(got) == _pack_filter(want), case
            except AssertionError as exc:
                failures.append(str(exc).splitlines()[0])
            if slow_code in (got["pack_filter"].get("warnings") or []):
                probed += 1
    # Every differing case is listed, so a run on the old code shows each cause.
    assert failures == []
    # The content probe ran over its forced budget, so the selection code was part
    # of the comparison.
    assert probed
