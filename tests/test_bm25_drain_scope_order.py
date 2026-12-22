"""#913: the search-time drain must not let out-of-scope pending keys change a search.

Design: docs/issue-781-bm25-scope-stats.md 3.2. When the time budget ends after the first
scope batch, the whole-table batch that follows took pending keys in key order. So whether
it took the remaining keys of the search's scope depended on how many keys of other packs
sorted before them. The tests force the budget to end and compare the same search on stores
that differ only in out-of-scope pending keys.
"""

from __future__ import annotations

import json
import random
import sqlite3
import time

import pytest

from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores import local_sql_doc_store as lsds
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 43, 0),
    reason="FTS5 contentless_delete needs SQLite 3.43 or newer",
)

_BATCH = 4
_SECRET = "secret"
_WORDS = ["beam", "column", "load", "steel", "frame", "joint"]
_WHEN = "2026-05-01T00:00:00+00:00"


@pytest.fixture(autouse=True)
def _no_latency_warning(monkeypatch):
    """Keep wall-clock time out of the warning comparisons."""
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 1e9)


class _NoBudgetClock:
    """``time`` for the store module: the drain deadline has passed at every check."""

    def __init__(self) -> None:
        self.calls = 0

    def monotonic(self) -> float:
        self.calls += 1
        return 0.0 if self.calls == 1 else 1e9

    def __getattr__(self, name):
        return getattr(time, name)


def _base_rows(packs: list[str], n: int) -> list[tuple]:
    rng = random.Random(10)
    out = []
    for i in range(n):
        body = rng.choices(_WORDS, k=rng.randint(2, 12))
        if i % 3 == 0:
            body.append("qxalpha")
        props = {"text": " ".join(body), "pack_id": packs[i % len(packs)]}
        out.append(("evidence", f"n{i:04d}", "Note", json.dumps(props),
                    f"2026-01-01T00:00:{i % 60:02d}+00:00"))
    return out


def _row(node_id: str, text: str, pack_id: str | None) -> tuple:
    props: dict = {"text": text}
    if pack_id is not None:
        props["pack_id"] = pack_id
    return ("evidence", node_id, "Note", json.dumps(props), _WHEN)


def _insert(store: LocalSQLDocStore, rows: list[tuple]) -> None:
    with store._tx() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
            "VALUES (?, ?, ?, ?, ?)", rows)


def _scope_pending_rows() -> list[tuple]:
    """Six in-scope pending keys: more than one batch. Two update indexed rows."""
    rows = [_row(f"m-new{i}", "qxalpha " * (i + 1) + "steel", "pa") for i in range(4)]
    rows += [_row("n0000", "qxalpha qxalpha changed", "pa"),
             _row("n0003", "steel changed", "pa")]
    return rows


def _secret_rows(prefix: str, n: int) -> list[tuple]:
    return [_row(f"{prefix}{i:02d}", "qxalpha steel", _SECRET) for i in range(n)]


def _store(tmp_path, name: str, out_of_scope: list[tuple]) -> LocalSQLDocStore:
    """The same indexed corpus and in-scope pending keys, plus ``out_of_scope`` pending rows."""
    store = LocalSQLDocStore(str(tmp_path / f"{name}.db"))
    assert store.supports_node_bm25
    _insert(store, _base_rows(["pa", "pb"], 24) + _secret_rows("x-old", 6))
    assert store.node_bm25_sync_pending() == 0
    _insert(store, _scope_pending_rows() + out_of_scope)
    return store


# Out-of-scope pending keys that sort before the in-scope keys ("a-" < "m-" < "n"), after
# them ("z-"), and none. The key order decided the whole-table batch before #913.
_VARIANTS = {
    "none": [],
    "before": _secret_rows("a-secret", 2 * _BATCH),
    "after": _secret_rows("z-secret", 2 * _BATCH),
    "few_before": _secret_rows("a-secret", 1),
}


def _forced_search(monkeypatch, store, q, packs, per_pack):
    monkeypatch.setattr(store, "_NODE_BM25_DRAIN_BATCH", _BATCH)
    monkeypatch.setattr(lsds, "time", _NoBudgetClock())
    result = store.node_bm25_search(q, pack_ids=packs, spaces=None, limit=20, per_pack=per_pack)
    assert result is not None
    hits, warnings = result
    if per_pack:
        shape = {p: [(h["node_id"], h["score"]) for h in hs] for p, hs in hits.items()}
    else:
        shape = [(h["node_id"], h["score"]) for h in hits]
    return shape, warnings


@pytest.mark.parametrize("per_pack", [False, True])
@pytest.mark.parametrize("packs", [["pa"], ["pa", "pb"]])
def test_out_of_scope_pending_keys_do_not_change_a_search_whose_budget_ended(
        tmp_path, monkeypatch, per_pack, packs):
    seen = {}
    for name, rows in _VARIANTS.items():
        store = _store(tmp_path, name, rows)
        seen[name] = _forced_search(monkeypatch, store, "qxalpha steel", packs, per_pack)
    want = seen["none"]
    assert want[0], "no result; the comparison would be vacuous"
    for name, got in seen.items():
        assert got == want, name


def test_the_first_scope_batch_runs_and_the_rest_waits_for_the_next_search(
        tmp_path, monkeypatch):
    """With the budget gone, one search takes exactly one scope batch of its keys."""
    store = _store(tmp_path, "before", _VARIANTS["before"])
    scope_keys = 6
    _, warnings = _forced_search(monkeypatch, store, "qxalpha", ["pa"], False)
    assert warnings == [nbm.PENDING_WARNING.format(n=scope_keys - _BATCH)]
    _, warnings = _forced_search(monkeypatch, store, "qxalpha", ["pa"], False)
    assert warnings == []


@pytest.mark.parametrize("max_rows", [0, 1, 2, 10])
def test_drain_takes_keys_in_key_order_outside_the_skip_set(tmp_path, max_rows):
    store = LocalSQLDocStore(str(tmp_path / "skip.db"))
    _insert(store, [_row(name, "steel", "pa") for name in ("k-a", "k-b", "k-c", "k-d")])
    skip = frozenset({("evidence", "k-a"), ("evidence", "k-c")})
    with store._tx(immediate=True) as conn:
        done = nbm.drain(conn, store._row_to_node, max_rows, skip=skip)
    with store._tx() as conn:
        left = {k for (k,) in conn.execute(f"SELECT node_id FROM {nbm.PENDING}")}
    taken = ["k-b", "k-d"][: min(max_rows, 2)]
    assert done == len(taken)
    assert left == {"k-a", "k-b", "k-c", "k-d"} - set(taken)


def test_pending_keys_outside_the_scope_still_drain_through_searches(tmp_path, monkeypatch):
    """Keys of other packs, of no pack and of deleted rows drain while one scope is searched.

    The budget is gone at every check. Each search adds more in-scope keys than a scope batch
    and a whole-table batch take together, so in-scope keys remain after every drain, with
    the old order too. The other keys sort after
    every in-scope key, so a whole-table batch in key order would take in-scope keys only.
    Only a whole-table batch that leaves the scope keys alone can take the other keys.
    """
    store = _store(tmp_path, "starve", _secret_rows("z-secret", 5))
    _insert(store, [_row(f"z-nopack{i}", "steel", None) for i in range(3)])
    with store._tx() as conn:  # indexed in the secret pack, then deleted
        conn.execute("DELETE FROM doc_nodes WHERE node_id IN ('x-old00', 'x-old01')")
    others = {*(f"z-secret{i:02d}" for i in range(5)), *(f"z-nopack{i}" for i in range(3)),
              "x-old00", "x-old01"}

    def pending() -> set[str]:
        with store._tx() as conn:
            return {k for (k,) in conn.execute(f"SELECT node_id FROM {nbm.PENDING}")}

    assert others <= pending()
    for round_ in range(6):
        # More in-scope keys per search than two batches take; all sort before "x".
        _insert(store, [_row(f"m-more{round_:02d}{i}", "qxalpha", "pa")
                        for i in range(2 * _BATCH + 1)])
        _, warnings = _forced_search(monkeypatch, store, "qxalpha", ["pa"], False)
        assert len(warnings) == 1 and warnings[0].startswith("BM25 coverage pending changes")
    left = pending()
    assert not left & others, sorted(left & others)
    assert {k for k in left if k.startswith(("m-", "n"))}, "the scope must stay busy"
