"""#781: BM25 statistics come from the packs that one search call requests.

Design: docs/issue-781-bm25-scope-stats.md. A pack outside the call's
``pack_ids`` (for example another user's private pack) must not change the
results, the order, the scores or the pending warning of that call.
"""

from __future__ import annotations

import json
import random
import sqlite3
import time

import pytest

from opencrab.ontology import bm25 as bm25_mod
from opencrab.ontology.bm25 import BM25Index
from opencrab.ontology.query import HybridQuery
from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests._document_indexes import drop_document_indexes

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 43, 0),
    reason="FTS5 contentless_delete needs SQLite 3.43 or newer",
)

_WORDS = ["beam", "column", "load", "steel", "frame", "joint", "건축", "설계", "구조물", "안전"]
_RARE = ["qxalpha", "qxbravo"]
_QUESTIONS = ["qxalpha steel beam", "load frame joint", "steel", "건축 설계 qxbravo",
              "beam beam column 안전", "zzz-none"]
_SCOPES = [["pa"], ["pa", "pb"], ["pb"]]
_SECRET = "secret"


@pytest.fixture(autouse=True)
def _no_latency_warning(monkeypatch):
    """Keep wall-clock time out of the warning comparisons."""
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 1e9)


def _rows(rng: random.Random, packs: list[str], n: int, prefix: str) -> list[tuple]:
    weights = [1.0 / (r + 1) ** 1.1 for r in range(len(_WORDS))]
    out = []
    for i in range(n):
        body = rng.choices(_WORDS, weights, k=rng.randint(1, 25))
        if i % 7 == 0:
            body += [rng.choice(_RARE)] * rng.randint(1, 3)
        props = {"text": " ".join(body), "pack_id": packs[i % len(packs)]}
        space = "concept" if i % 5 == 0 else "evidence"
        out.append((space, f"{prefix}{i:04d}", "Note", json.dumps(props),
                    f"2026-01-01T00:{i // 60 % 60:02d}:{i % 60:02d}+00:00"))
    return out


def _secret_rows(rng: random.Random, n: int) -> list[tuple]:
    """Out-of-scope documents that hold the query terms many times."""
    out = []
    for i in range(n):
        body = rng.choices(_WORDS + _RARE, k=rng.randint(30, 80))
        props = {"text": " ".join(body), "pack_id": _SECRET}
        out.append(("evidence", f"s{i:04d}", "Note", json.dumps(props),
                    f"2026-02-01T00:00:{i % 60:02d}+00:00"))
    return out


def _write(store: LocalSQLDocStore, rows: list[tuple]) -> None:
    with store._tx() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
            "VALUES (?, ?, ?, ?, ?)", rows)
    assert store.node_bm25_sync_pending() == 0


def _twins(tmp_path, seed: int, n_secret: int = 120):
    """The same in-scope corpus with and without a large out-of-scope pack."""
    base = _rows(random.Random(seed), ["pa", "pb"], 160, "n")
    secret = _secret_rows(random.Random(seed + 100), n_secret)
    with_secret = LocalSQLDocStore(str(tmp_path / "with.db"))
    without = LocalSQLDocStore(str(tmp_path / "without.db"))
    assert with_secret.supports_node_bm25 and without.supports_node_bm25
    _write(with_secret, base + secret)
    _write(without, base)
    return with_secret, without


def _shape(hits):
    return [(h["node_id"], h["space"], h["score"], h["pack_id"]) for h in hits]


def _per_shape(per):
    return {p: _shape(h) for p, h in per.items()}


def _db(store, q, packs, spaces=None, limit=10, per_pack=False):
    result = store.node_bm25_search(q, pack_ids=packs, spaces=spaces, limit=limit,
                                    per_pack=per_pack)
    assert result is not None
    return result


def _nodes(store):
    return store.list_nodes(limit=10**9)


def _memory(store):
    return BM25Index.build(_nodes(store), max_text_chars=bm25_mod.max_text_chars_setting())


# ---------------------------------------------------------------------------
# DB path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("prune_mode", ["forced", "off", "default"])
@pytest.mark.parametrize("seed", [1, 2])
def test_db_search_ignores_an_out_of_scope_pack(tmp_path, monkeypatch, seed, prune_mode):
    if prune_mode == "forced":
        monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
    elif prune_mode == "off":
        monkeypatch.setenv("OPENCRAB_BM25_PRUNE", "0")
    with_secret, without = _twins(tmp_path, seed)
    compared = 0
    for q in _QUESTIONS:
        for scope in _SCOPES:
            for spaces in (None, ["concept"]):
                for limit in (1, 3, 10):
                    got, got_w = _db(with_secret, q, scope, spaces, limit)
                    want, want_w = _db(without, q, scope, spaces, limit)
                    assert _shape(got) == _shape(want), (q, scope, spaces, limit)
                    assert got_w == want_w == []
                    compared += len(got)
            for limit in (1, 3, 50):
                per, per_w = _db(with_secret, q, scope, None, limit, per_pack=True)
                per_want, per_want_w = _db(without, q, scope, None, limit, per_pack=True)
                assert _per_shape(per) == _per_shape(per_want), (q, scope, limit)
                assert per_w == per_want_w == []
    assert compared > 0, "no hit; the comparison would be vacuous"


def test_out_of_scope_documents_did_change_the_scores_before(tmp_path):
    """Control: the twins differ in the index-wide statistics the old code used."""
    with_secret, without = _twins(tmp_path, 1)
    assert with_secret.node_bm25_status()["doc_count"] > without.node_bm25_status()["doc_count"]
    # The secret pack itself does hold the terms, so its owner sees hits.
    hits, _ = _db(with_secret, "qxalpha steel", [_SECRET], limit=5)
    assert hits


def test_db_scores_follow_the_requested_scope(tmp_path):
    """The statistics are the scope's: a wider readable scope gives other scores."""
    with_secret, _without = _twins(tmp_path, 3)
    narrow, _ = _db(with_secret, "qxalpha steel", ["pa"], limit=1000)
    wide, _ = _db(with_secret, "qxalpha steel", ["pa", "pb"], limit=1000)
    narrow_scores = {h["node_id"]: h["score"] for h in narrow}
    wide_scores = {h["node_id"]: h["score"] for h in wide if h["pack_id"] == "pa"}
    assert set(narrow_scores) == set(wide_scores)
    assert narrow_scores != wide_scores


@pytest.mark.parametrize("seed", [1, 2])
def test_db_search_equals_the_memory_oracle_with_scope_statistics(tmp_path, monkeypatch, seed):
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
    with_secret, _without = _twins(tmp_path, seed)
    index = _memory(with_secret)
    for q in _QUESTIONS:
        for scope in _SCOPES + [["pa", "pb", _SECRET], [_SECRET]]:
            for spaces in (None, ["concept"]):
                for limit in (1, 3, 10):
                    got, _ = _db(with_secret, q, scope, spaces, limit)
                    want = index.search(q, spaces=spaces, limit=limit, pack_ids=scope)
                    assert _shape(got) == _shape(want), (q, scope, spaces, limit)
            for limit in (1, 3, 50):
                per, _ = _db(with_secret, q, scope, None, limit, per_pack=True)
                want_per = index.search_per_pack(q, limit=limit, pack_ids=scope)
                assert _per_shape(per) == _per_shape(want_per), (q, scope, limit)


def test_scope_without_documents_returns_nothing(tmp_path):
    with_secret, _without = _twins(tmp_path, 1)
    assert _db(with_secret, "steel", ["missing"]) == ([], [])
    assert _db(with_secret, "steel", ["missing"], per_pack=True) == ({}, [])


def test_a_term_found_only_outside_the_scope_adds_nothing(tmp_path):
    with_secret, without = _twins(tmp_path, 1)
    for store in (with_secret, without):
        _write(store, [("evidence", "only-secret", "Note",
                        json.dumps({"text": "qxsecretonly", "pack_id": _SECRET}),
                        "2026-03-01T00:00:00+00:00")])
    got, _ = _db(with_secret, "qxsecretonly steel", ["pa"], limit=10)
    want, _ = _db(without, "qxsecretonly steel", ["pa"], limit=10)
    plain, _ = _db(without, "steel", ["pa"], limit=10)
    assert _shape(got) == _shape(want) == _shape(plain)


def test_a_scope_that_holds_every_document_reads_no_scope_frequency(tmp_path, monkeypatch):
    store = LocalSQLDocStore(str(tmp_path / "all.db"))
    _write(store, _rows(random.Random(5), ["pa", "pb"], 80, "n"))

    def fail(*a, **k):
        raise AssertionError("the scope df query ran for a scope that holds every document")

    monkeypatch.setattr(nbm, "_scope_frequencies", fail)
    got, _ = _db(store, "qxalpha steel", ["pa", "pb"], limit=10)
    want = _memory(store).search("qxalpha steel", limit=10, pack_ids=["pa", "pb"])
    assert got and _shape(got) == _shape(want)


def test_cached_scope_statistics_follow_a_new_generation(tmp_path):
    store = LocalSQLDocStore(str(tmp_path / "cache.db"))
    assert store._bm25_cache is not None
    _write(store, _rows(random.Random(6), ["pa", "pb"], 80, "n")
           + _secret_rows(random.Random(7), 40))
    q = "qxalpha steel"
    first, _ = _db(store, q, ["pa"], limit=10)
    second, _ = _db(store, q, ["pa"], limit=10)
    assert _shape(first) == _shape(second)
    assert store._bm25_cache.counts["scope_hits"] > 0
    _write(store, [("evidence", "new-pa", "Note",
                    json.dumps({"text": "qxalpha qxalpha steel", "pack_id": "pa"}),
                    "2026-03-01T00:00:00+00:00")])
    after, _ = _db(store, q, ["pa"], limit=10)
    want = _memory(store).search(q, limit=10, pack_ids=["pa"])
    assert "new-pa" in [h["node_id"] for h in after]
    assert _shape(after) == _shape(want)


def test_cached_scope_statistics_keep_scopes_apart(tmp_path, monkeypatch):
    """One generation, no write: every scope reads its own cached values."""
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1)  # every term is heavy, so df is cached
    store = LocalSQLDocStore(str(tmp_path / "cache.db"))
    assert store._bm25_cache is not None
    _write(store, _rows(random.Random(8), ["pa", "pb"], 120, "n")
           + _secret_rows(random.Random(9), 60))
    index = _memory(store)
    q = "qxalpha steel beam"
    scopes = [["pa"], ["pa", "pb"], ["pb"], ["pa"], [_SECRET, "pa"], ["pa", "pb"]]
    for _round in range(2):
        for scope in scopes:
            for spaces in (None, ["concept"]):
                got, _ = _db(store, q, scope, spaces, limit=10)
                want = index.search(q, spaces=spaces, limit=10, pack_ids=scope)
                assert _shape(got) == _shape(want), (scope, spaces)
    assert store._bm25_cache.counts["scope_hits"] > 0
    # Order, repeats and empty ids name the same scope.
    plain, _ = _db(store, q, ["pa", "pb"], limit=10)
    messy, _ = _db(store, q, ["pb", "pa", "pa", ""], limit=10)
    assert _shape(messy) == _shape(plain)
    # A term of no document in the scope: cached as 0, adds nothing.
    only, _ = _db(store, "qxsecretnever steel", ["pa"], limit=10)
    steel, _ = _db(store, "steel", ["pa"], limit=10)
    assert _shape(only) == _shape(steel)


def test_scope_df_recounts_from_the_vocabulary_when_the_match_count_differs(tmp_path, caplog):
    """A MATCH set that is not the posting set falls back to the instance vocabulary."""
    store = LocalSQLDocStore(str(tmp_path / "fallback.db"))
    _write(store, _rows(random.Random(10), ["pa", "pb"], 80, "n")
           + _secret_rows(random.Random(11), 40))
    with store._tx() as conn:
        df, cf = conn.execute(f"SELECT doc, cnt FROM {nbm.VROW} WHERE term='steel'").fetchone()
        assert df > 0
        caplog.clear()
        right = nbm._scope_frequencies(conn, None, ("pa",), {"steel": df}, {"steel": cf})
        assert "vocabulary table" not in caplog.text
        wrong = nbm._scope_frequencies(conn, None, ("pa",), {"steel": df + 1}, {"steel": cf})
        assert "vocabulary table" in caplog.text
        want = conn.execute(
            f"SELECT count(*) FROM {nbm.DOCS} d WHERE d.pack_id='pa' AND d.doc_key IN "
            f"(SELECT doc FROM {nbm.VINST} WHERE term='steel')"
        ).fetchone()[0]
        # A MATCH statement whose whole and scope counts are both wrong: the value must come
        # from the vocabulary recount, not from the scope count of the MATCH statement.
        caplog.clear()
        broken = nbm._scope_frequencies(_WrongMatchCounts(conn), None, ("pa",),
                                        {"steel": df}, {"steel": cf})
        assert "vocabulary table" in caplog.text
    assert right == wrong == broken == {"steel": want}
    assert 0 < want < df


class _WrongMatchCounts:
    """A connection whose MATCH count statement returns a wrong whole and scope count."""

    def __init__(self, conn) -> None:
        self._conn = conn

    def execute(self, sql, params=()):
        if "MATCH ?1), count(*)" in sql:
            return _Rows([(10**6, 10**6 - 1)])
        return self._conn.execute(sql, params)


class _Rows:
    def __init__(self, rows) -> None:
        self._rows = rows

    def fetchone(self):
        return self._rows[0]

    def fetchall(self):
        return list(self._rows)


# ---------------------------------------------------------------------------
# pending warning
# ---------------------------------------------------------------------------


def _hold_pending(store, monkeypatch):
    monkeypatch.setattr(store, "_node_bm25_try_drain", lambda *a, **k: None)


def _update(store, node_id, text, pack_id, space="evidence"):
    with store._tx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
            "VALUES (?, ?, 'Note', ?, '2026-04-01T00:00:00+00:00')",
            (space, node_id, json.dumps({"text": text, "pack_id": pack_id})))


def _pending_warning(n):
    return nbm.PENDING_WARNING.format(n=n)


def test_out_of_scope_pending_rows_give_no_warning(tmp_path, monkeypatch):
    with_secret, without = _twins(tmp_path, 1)
    _hold_pending(with_secret, monkeypatch)
    _update(with_secret, "s0001", "qxalpha changed", _SECRET)
    _update(with_secret, "s9999", "brand new secret", _SECRET)
    assert with_secret.node_bm25_status()["pending"] == 2
    for per_pack in (False, True):
        got, got_w = _db(with_secret, "qxalpha steel", ["pa", "pb"], limit=10, per_pack=per_pack)
        want, want_w = _db(without, "qxalpha steel", ["pa", "pb"], limit=10, per_pack=per_pack)
        assert got_w == want_w == []
        assert (_per_shape(got) if per_pack else _shape(got)) == \
            (_per_shape(want) if per_pack else _shape(want))


def test_in_scope_pending_rows_are_counted(tmp_path, monkeypatch):
    with_secret, _without = _twins(tmp_path, 1)
    _hold_pending(with_secret, monkeypatch)
    _update(with_secret, "s0001", "secret change", _SECRET)
    _update(with_secret, "n0001", "qxalpha in scope change", "pb")  # indexed in pb
    _update(with_secret, "n9999", "brand new in scope", "pa")       # not indexed yet
    _update(with_secret, "s0002", "moved into scope", "pa")         # indexed in secret
    with with_secret._tx() as conn:                                  # indexed in pa, deleted
        conn.execute("DELETE FROM doc_nodes WHERE node_id = 'n0000'")
    _, warnings = _db(with_secret, "steel", ["pa"], limit=10)
    assert warnings == [_pending_warning(3)]
    _, warnings = _db(with_secret, "steel", ["pb"], limit=10)
    assert warnings == [_pending_warning(1)]
    _, warnings = _db(with_secret, "steel", ["pa", "pb"], limit=10, per_pack=True)
    assert warnings == [_pending_warning(4)]
    _, warnings = _db(with_secret, "steel", [_SECRET], limit=10)
    assert warnings == [_pending_warning(2)]


def test_a_pending_row_with_broken_properties_counts_only_by_its_indexed_pack(
        tmp_path, monkeypatch):
    with_secret, _without = _twins(tmp_path, 1)
    _hold_pending(with_secret, monkeypatch)
    drop_document_indexes(with_secret._conn)
    with with_secret._tx() as conn:
        conn.execute("UPDATE doc_nodes SET properties = '{not json' "
                     "WHERE node_id IN ('n0001', 's0001')")
    _, warnings = _db(with_secret, "steel", ["pa", "pb"], limit=10)
    assert warnings == [_pending_warning(1)]


class _OneRoundClock:
    """``time`` for the store module: the drain deadline allows exactly one batch."""

    def __init__(self) -> None:
        self.calls = 0

    def monotonic(self) -> float:
        self.calls += 1
        return 0.0 if self.calls <= 2 else 1e9

    def __getattr__(self, name):
        return getattr(time, name)


def test_search_time_drain_takes_the_keys_of_the_search_first(tmp_path, monkeypatch):
    from opencrab.stores import local_sql_doc_store as lsds

    store = LocalSQLDocStore(str(tmp_path / "drain.db"))
    _write(store, _rows(random.Random(10), ["pa"], 20, "n"))
    monkeypatch.setattr(store, "_NODE_BM25_DRAIN_BATCH", 4)
    # Out-of-scope pending keys sort before the in-scope key.
    rows = [("evidence", f"a-secret{i:02d}", "Note",
             json.dumps({"text": "qxalpha", "pack_id": _SECRET}), "2026-05-01T00:00:00+00:00")
            for i in range(12)]
    rows.append(("evidence", "z-new", "Note",
                 json.dumps({"text": "qxalpha qxalpha qxalpha", "pack_id": "pa"}),
                 "2026-05-01T00:00:00+00:00"))
    with store._tx() as conn:
        conn.executemany(
            "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
            "VALUES (?, ?, ?, ?, ?)", rows)
    assert store.node_bm25_status()["pending"] == 13
    monkeypatch.setattr(lsds, "time", _OneRoundClock())
    hits, warnings = _db(store, "qxalpha", ["pa"], limit=5)
    assert hits and hits[0]["node_id"] == "z-new"
    assert warnings == []
    # The scope batch took the search's key. The whole-table drain then took one batch of
    # other keys; the rest wait for the next drain.
    assert store.node_bm25_status()["pending"] == 12 - 4


class _NoBudgetClock:
    """``time`` for the store module: the drain deadline has passed at every check."""

    def __init__(self) -> None:
        self.calls = 0

    def monotonic(self) -> float:
        self.calls += 1
        return 0.0 if self.calls == 1 else 1e9

    def __getattr__(self, name):
        return getattr(time, name)


def test_whole_table_drain_takes_one_batch_when_the_scope_step_used_the_budget(
        tmp_path, monkeypatch):
    """Pending keys of other packs, or of no pack, still drain when searches use the budget."""
    from opencrab.stores import local_sql_doc_store as lsds

    store = LocalSQLDocStore(str(tmp_path / "starve.db"))
    _write(store, _rows(random.Random(10), ["pa"], 20, "n"))
    monkeypatch.setattr(store, "_NODE_BM25_DRAIN_BATCH", 4)
    rows = [("evidence", f"a-secret{i:02d}", "Note",
             json.dumps({"text": "qxalpha", "pack_id": _SECRET}), "2026-05-01T00:00:00+00:00")
            for i in range(10)]
    rows.append(("evidence", "z-new", "Note", json.dumps({"text": "qxalpha", "pack_id": "pa"}),
                 "2026-05-01T00:00:00+00:00"))
    with store._tx() as conn:
        conn.executemany(
            "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
            "VALUES (?, ?, ?, ?, ?)", rows)
    assert store.node_bm25_status()["pending"] == 11
    monkeypatch.setattr(lsds, "time", _NoBudgetClock())
    hits, warnings = _db(store, "qxalpha", ["pa"], limit=5)
    # The first scope batch always runs, then one whole-table batch (secret keys first).
    assert "z-new" in [h["node_id"] for h in hits]
    assert warnings == []
    assert store.node_bm25_status()["pending"] == 11 - 1 - 4


def test_a_scope_pass_longer_than_the_budget_still_drains_the_scope_keys(tmp_path, monkeypatch):
    """Real clock: the pass over a large backlog must not use the budget of the scope batch."""
    store = LocalSQLDocStore(str(tmp_path / "slowpass.db"))
    _write(store, _rows(random.Random(10), ["pa"], 20, "n"))
    monkeypatch.setattr(store, "_NODE_BM25_DRAIN_BATCH", 4)
    rows = [("evidence", f"a-secret{i:02d}", "Note",
             json.dumps({"text": "qxalpha", "pack_id": _SECRET}), "2026-05-01T00:00:00+00:00")
            for i in range(10)]
    # Six scope keys with batch 4: the second scope batch needs the budget after the pass.
    rows += [("evidence", f"z-new{i}", "Note", json.dumps({"text": "qxalpha", "pack_id": "pa"}),
              "2026-05-01T00:00:00+00:00") for i in range(6)]
    with store._tx() as conn:
        conn.executemany(
            "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
            "VALUES (?, ?, ?, ?, ?)", rows)
    real = nbm.scope_pending_keys

    def slow(conn, row_to_node, pack_set):
        time.sleep(store._NODE_BM25_DRAIN_SECONDS * 2)
        return real(conn, row_to_node, pack_set)

    monkeypatch.setattr(nbm, "scope_pending_keys", slow)
    hits, warnings = _db(store, "qxalpha", ["pa"], limit=10)
    assert {f"z-new{i}" for i in range(6)} <= {h["node_id"] for h in hits}
    assert warnings == []


def test_drain_keys_skips_a_key_that_another_drain_took(tmp_path, monkeypatch):
    store = LocalSQLDocStore(str(tmp_path / "taken.db"))
    _write(store, _rows(random.Random(10), ["pa"], 20, "n"))
    _hold_pending(store, monkeypatch)
    _update(store, "n0001", "qxalpha changed", "pa")
    conn = store._conn
    keys = nbm.scope_pending_keys(conn, store._row_to_node, ["pa"])
    assert keys == [("evidence", "n0001")]
    with store._tx(immediate=True) as c:
        assert nbm.drain_keys(c, store._row_to_node, keys) == 1
    assert store.node_bm25_status()["pending"] == 0
    before = conn.execute(f"SELECT doc_key FROM {nbm.DOCS} WHERE node_id = 'n0001'").fetchone()
    changes = conn.total_changes
    with store._tx(immediate=True) as c:
        assert nbm.drain_keys(c, store._row_to_node, keys) == 0
    assert conn.total_changes == changes
    after = conn.execute(f"SELECT doc_key FROM {nbm.DOCS} WHERE node_id = 'n0001'").fetchone()
    assert after == before


class _InterruptAt:
    """Progress handler that interrupts the k-th callback once."""

    def __init__(self, k: int) -> None:
        self.k, self.calls, self.fired = k, 0, False

    def __call__(self) -> int:
        self.calls += 1
        if not self.fired and self.calls == self.k:
            self.fired = True
            return 1
        return 0


def test_an_interrupted_drain_or_search_leaves_no_transaction(tmp_path):
    """A cancel at any opcode, BEGIN included, must not leave the connection in a transaction."""
    store = LocalSQLDocStore(str(tmp_path / "cancel.db"))
    _write(store, _rows(random.Random(10), ["pa", "pb"], 30, "n"))
    conn = store._conn
    for k in range(1, 40):
        handler = _InterruptAt(k)
        conn.set_progress_handler(handler, 1)
        try:
            store._node_bm25_drain_tx(conn, lambda c: 0)
        except sqlite3.OperationalError:
            pass
        finally:
            conn.set_progress_handler(None, 0)
        assert not conn.in_transaction, k
    # No pending key: the drain returns after its check, so the early opcodes include the
    # BEGIN of the search.
    assert store.node_bm25_status()["pending"] == 0
    # #851: the search reads on the read connection of the thread.
    read_conn = store._fts_read_conn()
    interrupted = 0
    for k in range(1, 40):
        handler = _InterruptAt(k)
        read_conn.set_progress_handler(handler, 1)
        try:
            store.node_bm25_search("steel", pack_ids=["pa"], limit=5)
        except sqlite3.OperationalError:
            interrupted += 1
        finally:
            read_conn.set_progress_handler(None, 0)
        assert not read_conn.in_transaction and not conn.in_transaction, k
    assert interrupted > 0


def test_an_interrupted_busy_timeout_restore_gives_the_same_hits_on_a_new_connection(
        tmp_path, monkeypatch):
    """The drain restores ``busy_timeout`` after its batches. An interrupt there closes the
    connection (``_restore_busy_timeout``). The search continues on a new connection, gives
    the same hits, and that connection has the normal timeout and no transaction."""
    store = LocalSQLDocStore(str(tmp_path / "restore.db"))
    _write(store, _rows(random.Random(11), ["pa", "pb"], 40, "n"))
    old = store._conn
    normal = old.execute("PRAGMA busy_timeout").fetchone()[0]
    _update(store, "n0002", "steel beam restored", "pa")
    assert nbm.has_pending(old)
    real_exec = store._exec

    def interrupted(conn, sql):
        if sql.startswith("PRAGMA busy_timeout="):
            raise sqlite3.OperationalError("interrupted")
        return real_exec(conn, sql)

    monkeypatch.setattr(store, "_exec", interrupted)
    hits, warnings = store.node_bm25_search("steel", pack_ids=["pa"], limit=10)
    monkeypatch.undo()
    new = store._conn
    assert new is not old
    with pytest.raises(sqlite3.ProgrammingError):
        old.total_changes  # noqa: B018 -- the store closed the old connection
    assert not new.in_transaction and not store._fts_read_conn().in_transaction
    assert new.execute("PRAGMA busy_timeout").fetchone()[0] == normal
    # The drain committed before the restore, so the search saw no pending key.
    assert warnings == []
    assert store.node_bm25_status()["pending"] == 0
    again, _ = _db(store, "steel", ["pa"])
    assert _shape(hits) == _shape(again)


def test_a_search_inside_a_caller_transaction_keeps_it_and_its_writes(tmp_path):
    """The drain cannot BEGIN inside the caller's transaction and must not roll it back."""
    store = LocalSQLDocStore(str(tmp_path / "outer.db"))
    _write(store, _rows(random.Random(10), ["pa"], 20, "n"))
    conn = store._conn
    conn.execute("BEGIN")
    try:
        conn.execute(
            "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
            "VALUES ('evidence', 'k-uncommitted', 'Note', ?, '2026-05-01T00:00:00+00:00')",
            (json.dumps({"text": "qxalpha", "pack_id": "pa"}),))
        assert nbm.has_pending(conn)
        # #851: the search reads in the caller's transaction, so it sees the uncommitted row.
        _, warnings = _db(store, "steel", ["pa"], limit=5)
        assert warnings == [nbm.PENDING_WARNING.format(n=1)]
        # A row that the transaction indexes is a hit before the commit.
        assert nbm.drain(conn, store._row_to_node, 10) == 1
        hits, warnings = _db(store, "qxalpha", ["pa"], limit=50)
        assert "k-uncommitted" in [h["node_id"] for h in hits] and warnings == []
        assert conn.in_transaction
        row = conn.execute("SELECT 1 FROM doc_nodes WHERE node_id = 'k-uncommitted'").fetchone()
        assert row is not None
    finally:
        conn.rollback()
    assert conn.execute("SELECT 1 FROM doc_nodes WHERE node_id = 'k-uncommitted'").fetchone() is None


_VAR_LIMIT = 40


def _limit_variables(*stores):
    """Lower the limit where the drain writes and where the search reads (#851)."""
    for store in stores:
        for conn in (store._conn, store._fts_read_conn()):
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, _VAR_LIMIT)


def _many_packs(n):
    """``pa``, ``pb`` and fillers up to ``n`` requested packs."""
    return ["pa", "pb"] + [f"pz{i:03d}" for i in range(n - 2)]


def test_scope_pending_lookup_binds_the_pack_list_once(tmp_path, monkeypatch):
    """A scope of more than a third of the variable limit with an out-of-scope pending key."""
    with_secret, without = _twins(tmp_path, 1)
    _hold_pending(with_secret, monkeypatch)
    _update(with_secret, "s0001", "qxalpha changed", _SECRET)
    assert with_secret.node_bm25_status()["pending"] == 1
    _limit_variables(with_secret, without)
    packs = _many_packs(_VAR_LIMIT // 2)
    for q in ("qxalpha steel", "load frame joint"):
        for per_pack in (False, True):
            got, got_w = _db(with_secret, q, packs, limit=10, per_pack=per_pack)
            want, want_w = _db(without, q, packs, limit=10, per_pack=per_pack)
            assert got_w == want_w == []
            assert (_per_shape(got) if per_pack else _shape(got)) == \
                (_per_shape(want) if per_pack else _shape(want))
    # The search-time drain also binds the list once: without the hold it drains the key.
    monkeypatch.undo()
    _limit_variables(with_secret)
    _db(with_secret, "steel", packs, limit=5)
    assert with_secret.node_bm25_status()["pending"] == 0


@pytest.mark.parametrize("prune_mode", ["forced", "off"])
def test_scope_df_and_pruning_bind_the_match_term_once(tmp_path, monkeypatch, prune_mode):
    """A scope one below the variable limit, with and without out-of-scope indexed documents."""
    if prune_mode == "forced":
        monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
    else:
        monkeypatch.setenv("OPENCRAB_BM25_PRUNE", "0")
    with_secret, without = _twins(tmp_path, 2)
    _limit_variables(with_secret, without)
    packs = _many_packs(_VAR_LIMIT - 1)
    compared = 0
    for q in _QUESTIONS:
        for per_pack in (False, True):
            got, got_w = _db(with_secret, q, packs, limit=10, per_pack=per_pack)
            want, want_w = _db(without, q, packs, limit=10, per_pack=per_pack)
            assert got_w == want_w == [], q
            assert (_per_shape(got) if per_pack else _shape(got)) == \
                (_per_shape(want) if per_pack else _shape(want)), q
            compared += len(got)
    assert compared > 0


def _python_scope_keys(conn, row_to_node, pack_set):
    """Oracle: the #781 scope rule checked in Python for every pending key."""
    from opencrab.ontology.pack_provenance import scope_pack_id

    out = []
    for space, node_id in conn.execute(
            f"SELECT space, node_id FROM {nbm.PENDING} ORDER BY space, node_id").fetchall():
        indexed = conn.execute(f"SELECT pack_id FROM {nbm.DOCS} WHERE space=? AND node_id=?",
                               (space, node_id)).fetchone()
        if indexed is not None and indexed[0] in pack_set:
            out.append((space, node_id))
            continue
        row = conn.execute(f"SELECT {nbm._NODE_COLUMNS} FROM doc_nodes "
                           "WHERE space=? AND node_id=?", (space, node_id)).fetchone()
        if row is not None and scope_pack_id(row_to_node(row)) in pack_set:
            out.append((space, node_id))
    return out


def test_scope_pending_keys_match_the_python_rule_and_skip_out_of_scope_rows_in_sql(
        tmp_path, monkeypatch):
    store = LocalSQLDocStore(str(tmp_path / "keys.db"))
    _write(store, _rows(random.Random(10), ["pa", "pb"], 40, "n")
           + _secret_rows(random.Random(11), 20))
    _hold_pending(store, monkeypatch)
    odd = {
        "x-num": '{"text": "t", "pack_id": 7}',
        "x-true": '{"text": "t", "pack_id": true}',
        "x-empty": '{"text": "t", "pack_id": ""}',
        "x-none": '{"text": "t"}',
        "x-array": '["pa"]',
        "x-broken": '{not json',
        "x-dup-out": '{"pack_id": "secret", "pack_id": "pa"}',
        "x-dup-in": '{"pack_id": "pa", "pack_id": "secret"}',
        "x-nan": '{"text": "t", "pack_id": "pa", "w": NaN}',
        "x-pa": '{"text": "t", "pack_id": "pa"}',
        "x-7": '{"text": "t", "pack_id": "7"}',
        # SQLite JSON functions cut at an escaped NUL: the key reads as pack_id there.
        "x-nul-key": '{"pack_id\\u0000x": "secret", "pack_id": "pa", "text": "t"}',
        "x-nul-val": '{"pack_id": "pa\\u0000", "text": "t"}',
        "x-esc-key": '{"pack\\u005fid": "pa", "text": "t"}',
        "x-ko-esc": '{"pack_id": "\\ud329", "text": "t"}',
        "x-ko-raw": '{"pack_id": "팩", "text": "t"}',
    }
    drop_document_indexes(store._conn)
    with store._tx() as conn:
        for node_id, props in odd.items():
            conn.execute("INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at)"
                         " VALUES ('evidence', ?, 'Note', ?, '2026-05-01T00:00:00+00:00')",
                         (node_id, props))
        conn.executemany(
            "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
            "VALUES ('evidence', ?, 'Note', ?, '2026-05-01T00:00:00+00:00')",
            [(f"y-out{i:03d}", json.dumps({"text": "t", "pack_id": _SECRET})) for i in range(300)])
        conn.execute("DELETE FROM doc_nodes WHERE node_id IN ('n0000', 's0000')")
        conn.execute("UPDATE doc_nodes SET properties = ? WHERE node_id = 's0001'",
                     (json.dumps({"text": "moved", "pack_id": "pa"}),))
        conn.execute("UPDATE doc_nodes SET properties = ? WHERE node_id = 'n0001'",
                     (json.dumps({"text": "moved", "pack_id": _SECRET}),))
    calls = {"n": 0}

    def counted(row):
        calls["n"] += 1
        return store._row_to_node(row)

    conn = store._conn
    for scope in (["pa"], ["pb"], ["pa", "pb"], ["7"], [_SECRET], ["none-such"], ["팩"],
                  ["pa\x00"]):
        want = _python_scope_keys(conn, store._row_to_node, scope)
        calls["n"] = 0
        got = nbm.scope_pending_keys(conn, counted, scope)
        assert got == want, scope
        if scope == ["pa"]:
            # The 300 rows of the other pack never reach Python.
            assert calls["n"] < 20, calls["n"]
    assert ("evidence", "x-7") in _python_scope_keys(conn, store._row_to_node, ["7"])
    assert ("evidence", "x-num") in _python_scope_keys(conn, store._row_to_node, ["7"])
    assert ("evidence", "x-nul-key") in _python_scope_keys(conn, store._row_to_node, ["pa"])
    assert {("evidence", "x-ko-esc"), ("evidence", "x-ko-raw")} <= set(
        _python_scope_keys(conn, store._row_to_node, ["팩"]))


# ---------------------------------------------------------------------------
# memory path
# ---------------------------------------------------------------------------


def _memory_twins(seed):
    rng = random.Random(seed)
    base = [
        {"node_id": f"n{i}", "space": "concept" if i % 5 == 0 else "evidence",
         "node_type": "Note",
         "properties": {"text": " ".join(rng.choices(_WORDS + _RARE, k=rng.randint(1, 20))),
                        "pack_id": ("pa", "pb")[i % 2]}}
        for i in range(120)
    ]
    secret = [
        {"node_id": f"s{i}", "space": "evidence", "node_type": "Note",
         "properties": {"text": " ".join(rng.choices(_WORDS + _RARE, k=60)),
                        "pack_id": _SECRET}}
        for i in range(90)
    ]
    mixed: list[dict] = []
    for i, node in enumerate(base):  # interleave; the in-scope order stays the same
        mixed.append(node)
        if i < len(secret):
            mixed.append(secret[i])
    return BM25Index.build(mixed), BM25Index.build(base)


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_memory_search_ignores_an_out_of_scope_pack(seed):
    with_secret, without = _memory_twins(seed)
    compared = 0
    for q in _QUESTIONS:
        for scope in _SCOPES:
            for spaces in (None, ["concept"]):
                for limit in (1, 3, 10):
                    got = with_secret.search(q, spaces=spaces, limit=limit, pack_ids=scope)
                    want = without.search(q, spaces=spaces, limit=limit, pack_ids=scope)
                    assert _shape(got) == _shape(want), (q, scope, spaces, limit)
                    compared += len(got)
                per = with_secret.search_per_pack(q, spaces=spaces, limit=3, pack_ids=scope)
                per_want = without.search_per_pack(q, spaces=spaces, limit=3, pack_ids=scope)
                assert _per_shape(per) == _per_shape(per_want), (q, scope, spaces)
    assert compared > 0


def test_memory_search_per_pack_uses_the_statistics_of_the_whole_call():
    with_secret, _without = _memory_twins(4)
    per = with_secret.search_per_pack("qxalpha steel", limit=50, pack_ids=["pa", "pb"])
    joint = with_secret.search("qxalpha steel", limit=500, pack_ids=["pa", "pb"])
    for pid in ("pa", "pb"):
        assert _shape(per[pid]) == _shape([h for h in joint if h["pack_id"] == pid][:50])
    assert set(per) <= {"pa", "pb"}
    assert with_secret.search_per_pack("steel", limit=3, pack_ids=[]) == {}


# ---------------------------------------------------------------------------
# HybridQuery: the leg and the per-pack probe
# ---------------------------------------------------------------------------


class _NoGraph:
    available = False


class _NoVector:
    available = False

    def query(self, *args, **kwargs):
        return []


def _hybrid(store) -> HybridQuery:
    hq = HybridQuery(_NoVector(), _NoGraph())
    hq._doc_store = store
    hq._bm25_debounce = 0.05
    return hq


@pytest.mark.parametrize("db_index", ["1", "0"])
def test_hybrid_query_ignores_an_out_of_scope_pack(tmp_path, monkeypatch, db_index):
    monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", db_index)
    with_secret, without = _twins(tmp_path, 2)
    hq_with, hq_without = _hybrid(with_secret), _hybrid(without)
    try:
        for q in _QUESTIONS:
            for scope in _SCOPES:
                for rerank in (True, False):
                    got = hq_with.query(q, pack_ids=scope, limit=8, use_fts=False,
                                                      use_rerank=rerank)
                    want = hq_without.query(q, pack_ids=scope, limit=8,
                                                          use_fts=False, use_rerank=rerank)
                    assert [r.to_dict() for r in got.results] == \
                        [r.to_dict() for r in want.results], (q, scope, rerank)
                    assert got.warnings == want.warnings, (q, scope, rerank)
                per, per_w = hq_with._bm25_search_per_pack_with_warnings(
                    q, None, 5, pack_ids=scope)
                per_want, per_want_w = hq_without._bm25_search_per_pack_with_warnings(
                    q, None, 5, pack_ids=scope)
                assert _per_shape(per) == _per_shape(per_want), (q, scope)
                assert per_w == per_want_w, (q, scope)
    finally:
        hq_with.shutdown_bm25()
        hq_without.shutdown_bm25()


def test_default_db_index_path_has_no_window_that_out_of_scope_rows_can_fill(
    tmp_path, monkeypatch
):
    """The memory window is a residual (#815). The default SQLite path has no window.

    The out-of-scope rows are newer than every in-scope row and outnumber the window.
    The memory path loses the in-scope rows (control). The DB index path does not.
    """
    import opencrab.ontology.query as query_mod

    monkeypatch.setattr(query_mod, "_BM25_NODE_LIMIT", 100)
    with_secret, without = _twins(tmp_path, 3, n_secret=120)
    q, scope = "qxalpha steel beam", ["pa", "pb"]

    def ask(db_index):
        monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", db_index)
        out = []
        for store in (with_secret, without):
            hq = _hybrid(store)
            try:
                res = hq.query(q, pack_ids=scope, limit=8, use_fts=False, use_rerank=False)
                out.append(([r.to_dict() for r in res.results], res.warnings))
            finally:
                hq.shutdown_bm25()
        return out

    (got, got_w), (want, want_w) = ask("1")
    assert want, "no result; the comparison would be vacuous"
    assert got == want and got_w == want_w
    # Control: the windowed memory path does depend on the out-of-scope rows.
    (mem_got, mem_w), (mem_want, _) = ask("0")
    assert mem_got != mem_want
    partial = [w for w in mem_w if "BM25 coverage partial rows" in w]
    # The text names no row count, so it carries no number about other packs.
    assert partial and not any(ch.isdigit() for w in partial for ch in w.replace("BM25", ""))
