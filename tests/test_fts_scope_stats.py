"""#814: the SQLite FTS rank uses the statistics of the requested packs.

Design: docs/issue-814-fts-scope-stats.md. A source outside the call's
``pack_ids`` (for example another user's private pack) must not change the
results, the order or the scores of the FTS leg (``keyword_search``,
``keyword_search_per_pack``) or of the auto pack content probe.

The oracle tokenizes the corpus in Python. The corpus uses only lower-case
ASCII words, words joined by ``_`` and Hangul words, so a split on every
character that is not a letter or a digit gives the FTS5 ``unicode61``
tokens.
"""

from __future__ import annotations

import dataclasses
import math
import random
import re
import sqlite3

import pytest

from opencrab.ontology.pack_registry import PackInfo, _choose_by_content_with_warnings
from opencrab.ontology.query import HybridQuery
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.test_pack_move import _apply as _apply_move
from tests.test_pack_move import _plan as _plan_move
from tests.test_pack_move import env  # noqa: F401  (fixture)

K1, B = 1.2, 0.75
_WORDS = ["alpha", "beta", "gamma", "delta", "steel", "beam", "건축", "설계", "foo", "bar"]
_QUESTIONS = ["alpha beta", "steel beam beam", "foo_bar 건축", "gamma", "설계 delta alpha",
              "Alpha BETA", "_ zzznone", "zzznone"]
_SCOPES = [["pa"], ["pa", "pb"], ["pb"], ["pb", "pa", "pa", ""]]
_SECRET = "secret"
_STORE_LOGGER = "opencrab.stores.local_sql_doc_store"


@pytest.fixture(autouse=True)
def _no_recompute(request, caplog):
    """Lead ruling: the one recompute is for a defect. No normal path may reach it.
    Only the tests that force a mismatch may log it.

    ``caplog.records`` in the teardown holds the teardown records only, so the
    check reads the records of the setup and the call phases."""
    caplog.set_level("WARNING", logger=_STORE_LOGGER)
    yield
    if "_mismatch" in request.node.name:
        return
    logged = caplog.get_records("setup") + caplog.get_records("call")
    assert not [r for r in logged if "recompute" in r.getMessage()]


def _store(path) -> LocalSQLDocStore:
    store = LocalSQLDocStore(str(path))
    assert store.available
    if not store.supports_keyword:
        pytest.skip("FTS5 unavailable in this SQLite build")
    return store


def _corpus(seed: int, n: int = 120) -> list[tuple[str, str, dict]]:
    rng = random.Random(seed)
    weights = [1.0 / (r + 1) ** 1.1 for r in range(len(_WORDS))]
    out = []
    for i in range(n):
        body = rng.choices(_WORDS, weights, k=rng.randint(1, 40))
        if i % 6 == 0:
            body.insert(rng.randint(0, len(body)), "foo_bar")
        meta = {"pack_id": ["pa", "pb"][i % 2], "space": ["s1", "s2"][i % 3 == 0],
                "node_id": f"n{i:04d}"}
        out.append((f"src{i:04d}", " ".join(body), meta))
    return out


def _secret(seed: int, n: int = 80) -> list[tuple[str, str, dict]]:
    """Out-of-scope sources that hold the query terms many times."""
    rng = random.Random(seed)
    out = []
    for i in range(n):
        body = rng.choices(_WORDS[:5] + ["foo_bar"], k=rng.randint(50, 200))
        out.append((f"sec{i:04d}", " ".join(body), {"pack_id": _SECRET, "space": "s1"}))
    return out


def _fill(store, rows) -> None:
    for sid, text, meta in rows:
        store.upsert_source(sid, text, dict(meta))


@pytest.fixture()
def twins(tmp_path):
    """The same in-scope corpus with and without a large out-of-scope pack.

    The secret sources go in first, so every in-scope rowid moves by the same
    amount and the in-scope rowid order stays the same.
    """
    base = _corpus(1)
    with_secret = _store(tmp_path / "with.db")
    _fill(with_secret, _secret(2))
    _fill(with_secret, base)
    without = _store(tmp_path / "without.db")
    _fill(without, base)
    return with_secret, without, base


def _shape(hits):
    return [(h["source_id"], h["node_id"], h["score"], h["text"], h["metadata"]) for h in hits]


def _per_shape(per):
    return {pid: _shape(hits) for pid, hits in per.items()}


# ---------------------------------------------------------------------------
# Oracle
# ---------------------------------------------------------------------------


def _tokens(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.lower())


def _count(doc: list[str], phrase: list[str]) -> int:
    if not phrase:
        return 0
    k = len(phrase)
    return sum(1 for i in range(len(doc) - k + 1) if doc[i:i + k] == phrase)


def _idf(n_all: int, n_hit: int) -> float:
    value = math.log((n_all - n_hit + 0.5) / (n_hit + 0.5))
    return value if value > 0.0 else 1e-6


def _oracle(rows, question, pack_ids, spaces=None):
    """FTS5 bm25 with the statistics of the rows whose pack is requested."""
    packs = {p for p in pack_ids if p}
    scope = [(sid, _tokens(text), meta) for sid, text, meta in rows if meta.get("pack_id") in packs]
    phrases = [_tokens(t) for t in re.findall(r"\w+", question)]
    if not scope:
        return []
    n_all = len(scope)
    avgdl = float(sum(len(t) for _sid, t, _m in scope)) / float(n_all)
    idf = [_idf(n_all, sum(1 for _sid, t, _m in scope if _count(t, p))) for p in phrases]
    out = []
    for order, (sid, toks, meta) in enumerate(scope):
        freqs = [float(_count(toks, p)) for p in phrases]
        if not any(freqs):
            continue
        if spaces and meta.get("space") not in spaces:
            continue
        d = float(len(toks))
        score = 0.0
        for w, f in zip(idf, freqs, strict=True):
            score += w * ((f * (K1 + 1.0)) / (f + K1 * (1 - B + B * d / avgdl)))
        out.append((-score, order, sid, score))
    out.sort()
    return [(sid, score) for _neg, _order, sid, score in out]


# ---------------------------------------------------------------------------
# keyword_search and keyword_search_per_pack
# ---------------------------------------------------------------------------


def test_keyword_search_matches_the_scoped_oracle(twins):
    with_secret, _without, base = twins
    compared = 0
    for q in _QUESTIONS:
        for scope in _SCOPES:
            for spaces in (None, ["s1"]):
                want = _oracle(base, q, scope, spaces)
                got = with_secret.keyword_search(q, pack_ids=scope, limit=500, spaces=spaces)
                assert [h["source_id"] for h in got] == [sid for sid, _s in want], (q, scope)
                assert [h["score"] for h in got] == pytest.approx(
                    [s for _sid, s in want], rel=1e-12), (q, scope)
                compared += len(got)
    assert compared > 0


def test_keyword_search_ignores_an_out_of_scope_pack(twins):
    with_secret, without, _base = twins
    compared = 0
    for q in _QUESTIONS:
        for scope in _SCOPES:
            for spaces in (None, ["s1"], ["s2"]):
                for limit in (1, 3, 500):
                    got = with_secret.keyword_search(q, pack_ids=scope, limit=limit, spaces=spaces)
                    want = without.keyword_search(q, pack_ids=scope, limit=limit, spaces=spaces)
                    assert _shape(got) == _shape(want), (q, scope, spaces, limit)
                    compared += len(got)
    assert compared > 0


def test_per_pack_ignores_an_out_of_scope_pack(twins):
    with_secret, without, _base = twins
    for q in _QUESTIONS:
        for scope in _SCOPES:
            for spaces in (None, ["s2"]):
                for limit in (1, 4, 500):
                    got = with_secret.keyword_search_per_pack(
                        q, pack_ids=scope, per_pack_limit=limit, spaces=spaces)
                    want = without.keyword_search_per_pack(
                        q, pack_ids=scope, per_pack_limit=limit, spaces=spaces)
                    assert _per_shape(got) == _per_shape(want), (q, scope, spaces, limit)


def test_per_pack_uses_the_statistics_of_the_whole_call(twins):
    """#781 rule: one statistic for every pack of the call, cut per pack."""
    with_secret, _without, _base = twins
    for q in _QUESTIONS:
        per = with_secret.keyword_search_per_pack(q, pack_ids=["pa", "pb"], per_pack_limit=5)
        joint = with_secret.keyword_search(q, pack_ids=["pa", "pb"], limit=500)
        want = {}
        for pid in ("pa", "pb"):
            hits = [h for h in joint if h["metadata"]["pack_id"] == pid][:5]
            if hits:
                want[pid] = hits
        assert _per_shape(per) == _per_shape(want), q
        assert list(per) == sorted(per), q


def test_spaces_filter_results_but_not_statistics(twins):
    with_secret, _without, _base = twins
    for q in _QUESTIONS:
        both = with_secret.keyword_search(q, pack_ids=["pa", "pb"], limit=500)
        only = with_secret.keyword_search(q, pack_ids=["pa", "pb"], limit=500, spaces=["s1"])
        assert _shape(only) == _shape([h for h in both if h["metadata"]["space"] == "s1"]), q


def test_whole_scope_scores_match_builtin_bm25(tmp_path):
    """When the request covers every FTS row, the score is the FTS5 bm25 value."""
    store = _store(tmp_path / "doc.db")
    rows = _corpus(5)
    _fill(store, rows)
    con = sqlite3.connect(str(tmp_path / "doc.db"))
    try:
        for q in _QUESTIONS:
            match = " OR ".join(f'"{t}"' for t in re.findall(r"\w+", q))
            if not match:
                continue
            builtin = con.execute(
                "SELECT f.source_id, -bm25(doc_sources_fts) FROM doc_sources_fts f "
                "WHERE doc_sources_fts MATCH ? ORDER BY bm25(doc_sources_fts)", (match,)
            ).fetchall()
            got = store.keyword_search(q, pack_ids=["pa", "pb"], limit=500)
            assert sorted(h["source_id"] for h in got) == sorted(r[0] for r in builtin), q
            by_id = dict(builtin)
            for h in got:
                assert h["score"] == pytest.approx(by_id[h["source_id"]], rel=1e-12), q
    finally:
        con.close()


def test_equal_scores_keep_rowid_order_with_and_without_an_out_of_scope_row(tmp_path):
    """Design verdict case: (length, hits) = (7, 5), (2, 2), (3, 0) for ``alpha``.

    The first two scores are equal in exact arithmetic. One out-of-scope row
    must not break the tie in a different way.
    """
    rows = [
        ("t0", "alpha alpha alpha alpha alpha beta beta", {"pack_id": "pa"}),
        ("t1", "alpha alpha", {"pack_id": "pb"}),
        ("t2", "beta beta beta", {"pack_id": "pa"}),
    ]
    plain = _store(tmp_path / "plain.db")
    _fill(plain, rows)
    extra = _store(tmp_path / "extra.db")
    _fill(extra, rows)
    extra.upsert_source("x0", "gamma", {"pack_id": _SECRET})
    for limit in (1, 2, 5):
        got = extra.keyword_search("alpha", pack_ids=["pa", "pb"], limit=limit)
        want = plain.keyword_search("alpha", pack_ids=["pa", "pb"], limit=limit)
        assert _shape(got) == _shape(want), limit
    assert [h["source_id"] for h in plain.keyword_search("alpha", pack_ids=["pa", "pb"])] == \
        ["t0", "t1"]
    per_got = extra.keyword_search_per_pack("alpha", pack_ids=["pa", "pb"], per_pack_limit=1)
    per_want = plain.keyword_search_per_pack("alpha", pack_ids=["pa", "pb"], per_pack_limit=1)
    assert _per_shape(per_got) == _per_shape(per_want)


def test_scope_without_rows_and_empty_tables(tmp_path):
    store = _store(tmp_path / "doc.db")
    # A new table: the FTS5 averages record is empty.
    assert store.keyword_search("alpha", pack_ids=["pa"]) == []
    assert store.keyword_search_per_pack("alpha", pack_ids=["pa"], per_pack_limit=3) == {}
    _fill(store, [("a", "alpha beta", {"pack_id": "pa"})])
    assert store.keyword_search("alpha", pack_ids=["nothing"]) == []
    assert store.keyword_search_per_pack("alpha", pack_ids=["nothing"], per_pack_limit=3) == {}
    # Every row deleted: the averages record holds zeros.
    assert store.delete_sources_with_state(["a"]) == 1
    assert store.keyword_search("alpha", pack_ids=["pa"]) == []
    assert store.keyword_search_per_pack("alpha", pack_ids=["pa"], per_pack_limit=3) == {}


def test_terms_only_outside_the_scope_add_nothing(tmp_path):
    rows = [("a", "alpha beta", {"pack_id": "pa"}), ("b", "beta gamma", {"pack_id": "pa"})]
    plain = _store(tmp_path / "plain.db")
    _fill(plain, rows)
    extra = _store(tmp_path / "extra.db")
    _fill(extra, rows)
    extra.upsert_source("s", "qxonly qxonly alpha", {"pack_id": _SECRET})
    for q in ("qxonly", "qxonly alpha", "beta qxonly"):
        assert _shape(extra.keyword_search(q, pack_ids=["pa"])) == \
            _shape(plain.keyword_search(q, pack_ids=["pa"])), q
    assert extra.keyword_search("qxonly", pack_ids=["pa"]) == []


def test_orphan_and_duplicate_fts_rows(tmp_path):
    """An orphan FTS row counts only in the global statistics. A duplicate FTS
    row of an in-scope source counts as one more in-scope row."""
    rows = [("a", "alpha beta", {"pack_id": "pa"}), ("b", "alpha alpha gamma", {"pack_id": "pa"}),
            ("c", "beta", {"pack_id": "pa"})]
    plain = _store(tmp_path / "plain.db")
    _fill(plain, rows)
    orphan = _store(tmp_path / "orphan.db")
    _fill(orphan, rows)
    with orphan._tx() as conn:
        conn.execute("INSERT INTO doc_sources_fts(source_id, text) VALUES ('ghost', "
                     "'alpha alpha alpha alpha')")
    assert _shape(orphan.keyword_search("alpha", pack_ids=["pa"])) == \
        _shape(plain.keyword_search("alpha", pack_ids=["pa"]))

    dup = _store(tmp_path / "dup.db")
    _fill(dup, rows)
    with dup._tx() as conn:
        conn.execute("INSERT INTO doc_sources_fts(source_id, text) VALUES ('c', 'alpha')")
    got = dup.keyword_search("alpha", pack_ids=["pa"], limit=10)
    dup_rows = rows[:2] + [("c", "beta", {"pack_id": "pa"}), ("c", "alpha", {"pack_id": "pa"})]
    want = _oracle(dup_rows, "alpha", ["pa"])
    assert [h["source_id"] for h in got] == [sid for sid, _s in want]
    assert [h["score"] for h in got] == pytest.approx([s for _sid, s in want], rel=1e-12)


def test_missing_docsize_row_is_an_error(tmp_path):
    store = _store(tmp_path / "doc.db")
    _fill(store, [("a", "alpha beta", {"pack_id": "pa"}), ("b", "beta", {"pack_id": "pa"})])
    with store._tx() as conn:
        rowid = conn.execute("SELECT id FROM doc_sources_fts_content WHERE c0 = 'a'").fetchone()[0]
        conn.execute("DELETE FROM doc_sources_fts_docsize WHERE id = ?", (rowid,))
    with pytest.raises(RuntimeError, match="docsize"):
        store.keyword_search("beta", pack_ids=["pa"])
    with pytest.raises(RuntimeError, match="docsize"):
        store.keyword_search_per_pack("beta", pack_ids=["pa"], per_pack_limit=3)


def test_missing_docsize_rows_inside_a_caller_transaction_are_an_error(tmp_path):
    """With every docsize row gone, the search raises; it does not see an empty table."""
    store = _store(tmp_path / "doc.db")
    _fill(store, [("a", "alpha beta", {"pack_id": "pa"}), ("b", "beta", {"pack_id": "pa"})])
    conn = store._conn
    conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM doc_sources_fts_docsize")
        with pytest.raises(RuntimeError, match="docsize"):
            store.keyword_search("beta", pack_ids=["pa"])
    finally:
        conn.rollback()


def test_pack_id_that_is_not_utf8_outside_the_scope(tmp_path):
    """A pack id with a lone surrogate (not valid UTF-8 in the database) does not stop
    a search of other packs, and its source stays out of the result."""
    rows = [("a", "alpha beta", {"pack_id": "pa"}), ("b", "alpha", {"pack_id": "pb"})]
    store = _store(tmp_path / "doc.db")
    _fill(store, rows)
    try:
        store.upsert_source("bad", "alpha alpha", {"pack_id": "\ud800"})
    except (UnicodeError, ValueError, sqlite3.Error):
        pytest.skip("the store refuses a lone surrogate in the pack id")
    plain = _store(tmp_path / "plain.db")
    _fill(plain, rows)
    for scope in (["pa"], ["pa", "pb"]):
        assert _shape(store.keyword_search("alpha", pack_ids=scope, limit=50)) == \
            _shape(plain.keyword_search("alpha", pack_ids=scope, limit=50)), scope
        assert _per_shape(store.keyword_search_per_pack("alpha", pack_ids=scope, per_pack_limit=5)) \
            == _per_shape(plain.keyword_search_per_pack("alpha", pack_ids=scope, per_pack_limit=5))


def test_row_map_matches_the_sql_join():
    """The row map has the text rows of the SQL join: NULL does not match NULL and
    duplicate FTS rows count per row. A non-text id matches nothing (product writes
    bind text). An older schema allows a NULL source id, so the table has no NOT NULL.
    The other FTS rows are orphans with pack index -1 (#955)."""
    from opencrab.stores import _source_fts_rank as frank
    from opencrab.stores._source_fts_sqlite import FTS_DDL
    from opencrab.stores._sql_dialect import SQLITE

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE doc_sources(source_id TEXT PRIMARY KEY, text TEXT, metadata TEXT)")
    conn.execute(FTS_DDL)
    meta = '{"pack_id": "pa"}'
    for sid in (None, "a", "7", b"x"):
        conn.execute("INSERT INTO doc_sources VALUES (?, 'alpha', ?)", (sid, meta))
    for sid in (None, "a", "a", 7, b"x", b"a", "orphan"):
        conn.execute("INSERT INTO doc_sources_fts(source_id, text) VALUES (?, 'alpha')", (sid,))
    pack_expr = SQLITE.json_truthy_text("s.metadata", "pack_id")
    want = [r[0] for r in conn.execute(
        "SELECT c.id FROM doc_sources_fts_content c JOIN doc_sources s ON s.source_id = c.c0 "
        "WHERE typeof(c.c0) = 'text' AND typeof(s.source_id) = 'text' ORDER BY c.id")]
    got = frank._all_rows(conn, pack_expr)
    assert got.rowids.tolist() == list(range(1, 8))
    assert got.rowids[got.pack_index >= 0].tolist() == want == [2, 3]


def _ranked_ids(hits):
    return [(h["source_id"], h["score"]) for h in hits]


def _recomputes(caplog):
    return [r for r in caplog.records if "recompute" in r.getMessage()]


def _reuse_rowid(path, writer):
    writer.delete_sources_with_state(["last"])
    writer.upsert_source("other", "alpha alpha", {"pack_id": "pb"})


def _insert(path, writer):
    writer.upsert_source("new", "alpha alpha alpha", {"pack_id": "pa"})


def _retag(path, writer):
    """The write of ``MoveNodes._write``: one metadata UPDATE and no FTS write."""
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("UPDATE doc_sources SET metadata = ? WHERE source_id = 'last'",
                     ('{"pack_id": "pb"}',))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("write, after", [
    (_reuse_rowid, [("other", "alpha alpha", {"pack_id": "pb"})]),
    (_insert, [("last", "alpha alpha", {"pack_id": "pa"}),
               ("new", "alpha alpha alpha", {"pack_id": "pa"})]),
    (_retag, [("last", "alpha alpha", {"pack_id": "pb"})]),
], ids=["rowid-reuse", "insert", "metadata-only"])
def test_an_open_cursor_does_not_pin_the_search_snapshot(tmp_path, caplog, write, after):
    """An open cursor keeps an old snapshot on the store connection while another
    connection commits. The search must see the committed state, during the cursor and
    after it, with and without a warm cache, and without the recompute path."""
    rows = [("a", "alpha beta", {"pack_id": "pa"}), ("b", "beta", {"pack_id": "pa"}),
            ("c", "gamma", {"pack_id": "pa"})]
    path = tmp_path / "doc.db"
    store = _store(path)
    _fill(store, rows + [("last", "alpha alpha", {"pack_id": "pa"})])
    if store._fts_scope_cache is None:
        pytest.skip("no data_version token source")
    for scope in (["pa"], ["pb"], ["pa", "pb"]):
        store.keyword_search("alpha", pack_ids=scope, limit=50)
    cursor = store._conn.execute("SELECT name FROM main.sqlite_master")
    assert cursor.fetchone() is not None
    writer = _store(path)
    write(path, writer)
    fresh = _store(tmp_path / "fresh.db")
    _fill(fresh, rows + after)
    with caplog.at_level("WARNING", logger="opencrab.stores.local_sql_doc_store"):
        for _ in ("during the cursor", "after the cursor"):
            for scope in (["pa"], ["pb"], ["pa", "pb"]):
                got = store.keyword_search("alpha", pack_ids=scope, limit=50)
                want = fresh.keyword_search("alpha", pack_ids=scope, limit=50)
                assert _ranked_ids(got) == _ranked_ids(want), scope
                per = store.keyword_search_per_pack("alpha", pack_ids=scope, per_pack_limit=50)
                want_per = fresh.keyword_search_per_pack("alpha", pack_ids=scope,
                                                         per_pack_limit=50)
                assert {p: _ranked_ids(h) for p, h in per.items()} == \
                    {p: _ranked_ids(h) for p, h in want_per.items()}, scope
            cursor.close()
    assert _recomputes(caplog) == []
    writer.close()


def test_a_pack_move_under_an_open_cursor_moves_the_fts_hit(env, caplog):  # noqa: F811
    """The real ``MoveNodes`` path. Another owner of the same file keeps an old snapshot
    open on its store connection while the move commits."""
    from opencrab.stores._single_file import SharedSqliteFile

    with env.shared.unit_of_work():
        env.shared.validate_pack_writes({"alpha": env.shared.pack_incarnation("alpha")})
        env.docs.upsert_source("a", "searchable source", {"pack_id": "alpha", "node_id": "a"})
    path = env.shared.db_path
    reader = LocalSQLDocStore(str(path), shared=SharedSqliteFile(str(path)))
    try:
        assert reader.available and reader.supports_keyword
        assert [h["source_id"] for h in reader.keyword_search(
            "searchable", pack_ids=["alpha"])] == ["a"]
        cursor = reader._conn.execute("SELECT name FROM main.sqlite_master")
        assert cursor.fetchone() is not None
        assert _apply_move(env, _plan_move(env))["verified"]
        with caplog.at_level("WARNING", logger="opencrab.stores.local_sql_doc_store"):
            for _ in ("during the cursor", "after the cursor"):
                assert [h["source_id"] for h in reader.keyword_search(
                    "searchable", pack_ids=["destination-long"])] == ["a"]
                assert reader.keyword_search("searchable", pack_ids=["alpha"]) == []
                cursor.close()
        assert _recomputes(caplog) == []
    finally:
        reader.close()


def test_the_read_connection_closes_with_the_store(tmp_path, env):  # noqa: F811
    """The rank reads on a per-thread connection of the store. ``close`` closes it, also
    when the store shares its file with other stores that stay open."""
    store = _store(tmp_path / "doc.db")
    _fill(store, [("a", "alpha", {"pack_id": "pa"})])
    assert store.keyword_search("alpha", pack_ids=["pa"])
    read_conns = list(store._fts_read_conns)
    assert read_conns and all(c is not store._conn for c in read_conns)
    store.close()
    for conn in read_conns:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    with env.shared.unit_of_work():
        env.shared.validate_pack_writes({"alpha": env.shared.pack_incarnation("alpha")})
        env.docs.upsert_source("s", "alpha", {"pack_id": "alpha"})
    other = LocalSQLDocStore(env.shared.db_path, shared=env.shared)
    assert other.keyword_search("alpha", pack_ids=["alpha"])
    read_conns = list(other._fts_read_conns)
    assert read_conns
    other.close()
    for conn in read_conns:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        assert conn not in env.shared.all_conns
    assert env.docs.keyword_search("alpha", pack_ids=["alpha"])


def test_the_read_connection_of_an_ended_thread_closes(tmp_path):
    """A thread that searched and ended leaves no open read connection."""
    import gc
    import threading

    store = _store(tmp_path / "doc.db")
    _fill(store, [("a", "alpha", {"pack_id": "pa"})])
    seen = []

    def search():
        assert store.keyword_search("alpha", pack_ids=["pa"])
        seen.append(store._fts_read.holder.conn)

    for _ in range(3):
        worker = threading.Thread(target=search)
        worker.start()
        worker.join()
    gc.collect()
    assert len(seen) == 3 and len({id(c) for c in seen}) == 3
    assert store._fts_read_conns == []
    for conn in seen:
        assert conn not in store._all_conns
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
    assert store.keyword_search("alpha", pack_ids=["pa"])
    assert len(store._fts_read_conns) == 1
    store.close()


@pytest.mark.parametrize("logged", [False, True], ids=["token", "change-log"])
def test_a_commit_between_the_token_read_and_the_snapshot(tmp_path, monkeypatch, logged):
    """The #667 rule: the store reads the token before BEGIN and confirms it after the
    first read. A commit in between gives a snapshot newer than the token. The search
    must not store that row map under the old token, because another search that holds
    the old snapshot could then read it. With the source change log (#955) the key is
    the position of the snapshot itself, so the search stores the map."""
    if not logged:
        monkeypatch.setattr(LocalSQLDocStore, "_ensure_source_change_log", lambda self, conn: None)
    path = tmp_path / "doc.db"
    store = _store(path)
    _fill(store, [("a", "alpha beta", {"pack_id": "pa"})])
    if store._fts_scope_cache is None:
        pytest.skip("no data_version token source")
    writer = _store(path)
    token_source = store._bm25_token
    real_read = token_source.read
    calls = []

    def read_then_commit():
        got = real_read()
        calls.append(got)
        if len(calls) == 1:
            writer.upsert_source("b", "alpha alpha", {"pack_id": "pa"})
        return got

    with monkeypatch.context() as patched:
        patched.setattr(token_source, "read", read_then_commit)
        got = store.keyword_search("alpha", pack_ids=["pa"])
    assert sorted(h["source_id"] for h in got) == ["a", "b"]
    if not logged:
        assert len(calls) >= 2 and calls[0][0] != calls[-1][0]
    assert store._fts_scope_cache.counts["stores"] == store._fts_scope_cache.counts["builds"] == int(logged)
    assert sorted(h["source_id"] for h in store.keyword_search("alpha", pack_ids=["pa"])) == \
        ["a", "b"]
    assert store._fts_scope_cache.counts["stores"] > 0
    writer.close()
    store.close()


def test_the_read_connection_holds_no_snapshot_or_lock_between_searches(tmp_path):
    """After a search, also one that raised, the read connection has no open read
    transaction: a TRUNCATE checkpoint and a writer from another connection go through."""
    path = tmp_path / "doc.db"
    store = _store(path)
    _fill(store, _corpus(5, 40))
    assert store.keyword_search("alpha", pack_ids=["pa"])
    store.keyword_search_per_pack("alpha", pack_ids=["pa", "pb"], per_pack_limit=3)
    read_conn = store._fts_read.holder.conn

    def assert_free():
        assert not read_conn.in_transaction
        other = sqlite3.connect(str(path))
        try:
            busy, _log, _done = other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            assert busy == 0
            other.execute("BEGIN IMMEDIATE")
            other.execute("UPDATE doc_sources SET metadata = metadata WHERE source_id = 'src0000'")
            other.commit()
        finally:
            other.close()

    assert_free()
    # The first row fails, so the row map scan stops with rows left. The check
    # holds the exception, whose frames keep the scan cursor alive unless the
    # store closes it.
    with store._tx() as conn:
        conn.execute("DELETE FROM doc_sources_fts_docsize WHERE id = "
                     "(SELECT min(id) FROM doc_sources_fts_docsize)")
    if store._fts_scope_cache is not None:
        store._fts_scope_cache.clear()  # Only a full build scans the rows (#955).
    with pytest.raises(RuntimeError, match="docsize") as excinfo:
        store.keyword_search("alpha", pack_ids=["pa"])
    assert excinfo.value.__traceback__ is not None
    assert_free()
    store.close()


def _swap_cached_packs(cache) -> int:
    """Reverse the pack names of every cached row map. The rank then gives each
    hit the pack of another source: the state of a stale cache entry."""
    swapped = 0
    for key, value in list(cache._entries.items()):
        if len(value.packs) > 1:
            cache._entries[key] = dataclasses.replace(value, packs=tuple(reversed(value.packs)))
            swapped += 1
    return swapped


def test_pack_mismatch_recomputes_once_without_the_cache(tmp_path, caplog):
    """Lead ruling: when the text read finds another pack than the rank, the store
    drops the cache and ranks once more without it in the same snapshot. A correct
    recompute gives the normal result."""
    store = _store(tmp_path / "doc.db")
    _fill(store, _corpus(3, 60))
    if store._fts_scope_cache is None:
        pytest.skip("no data_version token source")
    scope = ["pa", "pb"]
    want = _shape(store.keyword_search("alpha beta", pack_ids=scope, limit=20))
    want_per = _per_shape(store.keyword_search_per_pack("alpha beta", pack_ids=scope,
                                                        per_pack_limit=5))
    assert want and _swap_cached_packs(store._fts_scope_cache) > 0
    with caplog.at_level("WARNING", logger="opencrab.stores.local_sql_doc_store"):
        got = _shape(store.keyword_search("alpha beta", pack_ids=scope, limit=20))
    assert got == want
    assert any("recompute" in r.getMessage() for r in caplog.records)
    assert _swap_cached_packs(store._fts_scope_cache) == 0
    assert store._fts_scope_cache._map is None
    store.keyword_search("alpha beta", pack_ids=scope, limit=20)
    assert _swap_cached_packs(store._fts_scope_cache) > 0
    got_per = _per_shape(store.keyword_search_per_pack("alpha beta", pack_ids=scope,
                                                       per_pack_limit=5))
    assert got_per == want_per


def test_pack_mismatch_after_the_recompute_is_an_error(tmp_path, monkeypatch):
    """A mismatch that the recompute without the cache does not remove is a defect.
    The store raises after exactly one recompute and returns no text."""
    import opencrab.stores._source_fts_rank as frank

    store = _store(tmp_path / "doc.db")
    _fill(store, _corpus(4, 60))
    real_rank = frank.rank
    calls = []

    def wrong_pack(conn, query, scope, *, committed, open_cache=None):
        calls.append(open_cache is not None)
        ranked = real_rank(conn, query, scope, committed=committed, open_cache=open_cache)
        return dataclasses.replace(ranked, packs=tuple(reversed(ranked.packs)))

    monkeypatch.setattr(frank, "rank", wrong_pack)
    with pytest.raises(RuntimeError, match="does not match the snapshot"):
        store.keyword_search("alpha beta", pack_ids=["pa", "pb"], limit=20)
    assert len(calls) == 2
    assert calls[1] is False
    conn = store._conn
    conn.execute("BEGIN")
    try:
        calls.clear()
        with pytest.raises(RuntimeError, match="does not match the snapshot"):
            store.keyword_search_per_pack("alpha beta", pack_ids=["pa", "pb"], per_pack_limit=5)
        assert calls == [False, False]
    finally:
        conn.rollback()


def test_length_mismatch_recomputes_once_without_the_cache(tmp_path, caplog, monkeypatch):
    """#955: lengths of a stale row map make the inversion fail. The store then heals in
    that search. An error that the recompute does not remove stays an error."""
    from opencrab.stores import _source_fts_rank as frank

    store = _store(tmp_path / "doc.db")
    _fill(store, _corpus(3, 60))
    cache = store._fts_scope_cache
    if cache is None:
        pytest.skip("no data_version token source")
    want = _shape(store.keyword_search("alpha beta", pack_ids=["pa"], limit=20))
    stale = dataclasses.replace(cache._map.rows, lengths=cache._map.rows.lengths + 7)
    cache._entries.clear()
    cache._map = dataclasses.replace(cache._map, rows=stale)
    assert _shape(store.keyword_search("alpha beta", pack_ids=["pa"], limit=20)) == want
    assert len(_recomputes(caplog)) == 1
    assert _shape(store.keyword_search("alpha beta", pack_ids=["pa"], limit=20)) == want
    assert len(_recomputes(caplog)) == 1
    monkeypatch.setattr(frank, "_all_rows", lambda *args: stale)
    cache.clear()
    with pytest.raises(RuntimeError, match="inversion"):
        store.keyword_search("alpha beta", pack_ids=["pa"], limit=20)
    assert len(_recomputes(caplog)) == 2


def test_search_inside_a_caller_transaction_sees_uncommitted_rows(tmp_path):
    """The FTS5 averages record keeps the old totals until commit. A search inside
    the caller's transaction must use the rows that the transaction sees."""
    def add_z(conn):
        conn.execute("INSERT INTO doc_sources(source_id, text, metadata, ingested_at) "
                     "VALUES ('z', ?, '{\"pack_id\": \"pa\"}', '2026-01-01T00:00:00+00:00')",
                     ("alpha " * 30,))
        conn.execute("INSERT INTO doc_sources_fts(source_id, text) VALUES ('z', ?)",
                     ("alpha " * 30,))

    committed = _store(tmp_path / "committed.db")
    rows = _corpus(9, 40)
    _fill(committed, rows)
    with committed._tx() as conn:
        add_z(conn)
    pending = _store(tmp_path / "pending.db")
    _fill(pending, rows + [("gone", "alpha beta " * 20, {"pack_id": "pa"})])
    conn = pending._conn
    conn.execute("BEGIN")
    try:
        add_z(conn)
        conn.execute("DELETE FROM doc_sources_fts WHERE rowid IN "
                     "(SELECT id FROM doc_sources_fts_content WHERE c0 = 'gone')")
        conn.execute("DELETE FROM doc_sources WHERE source_id = 'gone'")
        got = pending.keyword_search("alpha beta", pack_ids=["pa", "pb"], limit=500)
        per = pending.keyword_search_per_pack("alpha beta", pack_ids=["pa", "pb"],
                                              per_pack_limit=500)
        assert conn.in_transaction
    finally:
        conn.rollback()
    want = committed.keyword_search("alpha beta", pack_ids=["pa", "pb"], limit=500)
    assert _shape(got) == _shape(want)
    assert _per_shape(per) == _per_shape(
        committed.keyword_search_per_pack("alpha beta", pack_ids=["pa", "pb"],
                                          per_pack_limit=500))


def test_search_leaves_no_transaction_open(tmp_path):
    store = _store(tmp_path / "doc.db")
    _fill(store, _corpus(3, 20))
    store.keyword_search("alpha", pack_ids=["pa"])
    store.keyword_search_per_pack("alpha", pack_ids=["pa"], per_pack_limit=2)
    assert not store._conn.in_transaction


def test_interrupted_search_leaves_no_transaction(tmp_path):
    """An interrupt at any step of the search (progress handler) raises and
    leaves no read transaction open; a later search gives the normal result."""
    store = _store(tmp_path / "doc.db")
    _fill(store, _corpus(6, 30))
    want = _shape(store.keyword_search("alpha beta", pack_ids=["pa"], limit=50))
    # The search reads on the per-thread read connection, so the interrupt goes there.
    conn = store._fts_read.holder.conn
    interrupted = 0
    for steps in range(1, 400, 3):
        conn.set_progress_handler(lambda: 1, steps)
        try:
            store.keyword_search("alpha beta", pack_ids=["pa"], limit=50)
        except sqlite3.OperationalError:
            interrupted += 1
        finally:
            conn.set_progress_handler(None, 0)
        assert not conn.in_transaction, steps
        assert not store._conn.in_transaction, steps
        assert store._fts_read.holder.conn is conn, steps
    assert interrupted > 0
    assert _shape(store.keyword_search("alpha beta", pack_ids=["pa"], limit=50)) == want


def test_cache_follows_writes(tmp_path):
    """A write between two searches gives the statistics of the new rows."""
    store = _store(tmp_path / "doc.db")
    rows = _corpus(4, 30)
    _fill(store, rows)
    for _ in range(2):
        store.keyword_search("alpha", pack_ids=["pa", "pb"])
    if store._fts_scope_cache is not None:
        assert store._fts_scope_cache.counts["stores"] >= 1
        assert store._fts_scope_cache.counts["hits"] >= 1
    store.upsert_source("new", "alpha gamma gamma", {"pack_id": "pa"})
    fresh = _store(tmp_path / "fresh.db")
    _fill(fresh, rows + [("new", "alpha gamma gamma", {"pack_id": "pa"})])
    for q in ("alpha", "gamma alpha"):
        assert _shape(store.keyword_search(q, pack_ids=["pa", "pb"], limit=500)) == \
            _shape(fresh.keyword_search(q, pack_ids=["pa", "pb"], limit=500)), q


@pytest.mark.parametrize("logged", [False, True], ids=["token", "change-log"])
def test_row_map_built_once_per_generation(tmp_path, monkeypatch, logged):
    """Pack sets of one generation share one row map. A write builds a new one when the
    database has no source change log, and repairs the old one otherwise (#955)."""
    from opencrab.stores import _source_fts_rank as frank

    if not logged:
        monkeypatch.setattr(LocalSQLDocStore, "_ensure_source_change_log", lambda self, conn: None)
    store = _store(tmp_path / "doc.db")
    _fill(store, _corpus(4, 30))
    if store._fts_scope_cache is None:
        pytest.skip("no data_version token source")
    real = frank._all_rows
    builds = []

    def counting(conn, pack_expr):
        builds.append(pack_expr)
        return real(conn, pack_expr)

    monkeypatch.setattr(frank, "_all_rows", counting)
    for scope in (["pa"], ["pa", "pb"], ["pb", "pc"], ["pa"]):
        store.keyword_search("alpha", pack_ids=scope)
    assert len(builds) == 1
    store.upsert_source("new", "alpha gamma", {"pack_id": "pa"})
    store.keyword_search("alpha", pack_ids=["pa"])
    assert len(builds) == (1 if logged else 2)


def test_large_frequency_round_trips():
    """The inversion keeps an exact count where the plain bm25 saturates."""
    from opencrab.stores import _source_fts_rank as rank

    w = rank.INVERT_WEIGHT
    for freq in (1, 2, 1000, 70000004, 70000005, 10**9):
        for idf in (1e-6, 0.3, 7.0):
            for k in (0.3, 1.2, 2.1, 50.0):
                a = freq * w
                s = idf * ((a * (K1 + 1.0)) / (a + k))
                assert rank.invert_frequency(s, idf, k) == freq


def test_inversion_rejects_a_value_that_is_not_a_count():
    from opencrab.stores import _source_fts_rank as rank

    with pytest.raises(RuntimeError, match="inversion"):
        rank.invert_frequency(1e-9, 0.5, 1.0)
    with pytest.raises(RuntimeError, match="inversion"):
        rank.invert_frequency(0.0, 0.5, 1.0)


def test_long_document_frequency(tmp_path):
    rows = [("long", "alpha " * 20000 + "beta", {"pack_id": "pa"}),
            ("short", "alpha beta gamma", {"pack_id": "pa"}),
            ("other", "beta gamma", {"pack_id": "pb"})]
    store = _store(tmp_path / "doc.db")
    _fill(store, rows)
    got = store.keyword_search("alpha", pack_ids=["pa"])
    want = _oracle(rows, "alpha", ["pa"])
    assert [h["source_id"] for h in got] == [sid for sid, _s in want]
    assert [h["score"] for h in got] == pytest.approx([s for _sid, s in want], rel=1e-12)


# ---------------------------------------------------------------------------
# HybridQuery and the auto pack content probe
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


def test_hybrid_fts_leg_ignores_an_out_of_scope_pack(twins):
    with_secret, without, _base = twins
    hq_with, hq_without = _hybrid(with_secret), _hybrid(without)
    try:
        for q in _QUESTIONS:
            for scope in _SCOPES[:3]:
                for rerank in (True, False):
                    got = hq_with.query(q, pack_ids=scope, limit=8, use_bm25=False,
                                        use_rerank=rerank)
                    want = hq_without.query(q, pack_ids=scope, limit=8, use_bm25=False,
                                            use_rerank=rerank)
                    assert [r.to_dict() for r in got.results] == \
                        [r.to_dict() for r in want.results], (q, scope, rerank)
    finally:
        hq_with.shutdown_bm25()
        hq_without.shutdown_bm25()


def _probe_world(tmp_path, name: str, *, secret: bool) -> LocalSQLDocStore:
    """Two readable packs tie on matched tokens; the FTS score picks the winner.

    ``pa`` holds ``qxalpha`` many times and ``qxbeta`` once; ``pb`` the
    other way round. The secret pack makes ``qxalpha`` common in the whole
    table, which lowers its global idf.
    """
    store = _store(tmp_path / name)
    if secret:
        for i in range(60):
            store.upsert_source(f"sec{i}", "qxalpha filler words here",
                                {"pack_id": _SECRET})
    store.upsert_source("a0", "qxalpha qxalpha qxalpha qxbeta", {"pack_id": "pa"})
    store.upsert_source("a1", "plain words", {"pack_id": "pa"})
    store.upsert_source("b0", "qxbeta qxbeta qxalpha", {"pack_id": "pb"})
    store.upsert_source("b1", "qxbeta words", {"pack_id": "pb"})
    store.upsert_source("c0", "unrelated text", {"pack_id": "pc"})
    return store


def _registry():
    return [PackInfo(pack_id=p, title=f"t {p}", description="") for p in ("pa", "pb", "pc")]


def _capture_scores(monkeypatch):
    from opencrab.ontology import pack_registry

    captured: list[dict] = []
    real = pack_registry._accumulate

    def spy(question, pid, bm25_hits, fts_hits, pack_hits, pack_hit_scores):
        real(question, pid, bm25_hits, fts_hits, pack_hits, pack_hit_scores)
        captured.append(dict(pack_hit_scores))

    monkeypatch.setattr(pack_registry, "_accumulate", spy)
    return captured


def _no_latency_warning(monkeypatch):
    """#827: the node BM25 latency warning follows the wall clock only, so a stalled
    search on one side would differ. The comparisons below keep the clock out."""
    from opencrab.stores import _node_bm25_sqlite as nbm

    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 1e9)


@pytest.mark.parametrize("batch", [True, False])
def test_content_probe_ignores_an_out_of_scope_pack(tmp_path, monkeypatch, batch):
    """The selected pack and the accumulated probe scores do not depend on the
    secret pack. ``batch=False`` forces the per-pack fallback loop."""
    _no_latency_warning(monkeypatch)
    with_secret = _probe_world(tmp_path, "with.db", secret=True)
    without = _probe_world(tmp_path, "without.db", secret=False)
    results = []
    for store in (with_secret, without):
        if not batch:
            def boom(*_a, **_k):
                raise RuntimeError("forced batch failure")
            monkeypatch.setattr(store, "keyword_search_per_pack", boom)
        captured = _capture_scores(monkeypatch)
        hq = _hybrid(store)
        try:
            chosen, truncated, warnings = _choose_by_content_with_warnings(
                "qxalpha qxbeta", _registry(), hq, None)
        finally:
            hq.shutdown_bm25()
        results.append(([p.pack_id for p, _s, _t in chosen], truncated, warnings,
                        captured[-1] if captured else {}))
    assert results[0] == results[1]
    assert results[0][0]


def test_mcp_auto_pack_ignores_a_foreign_private_pack(tmp_path, monkeypatch):
    """MCP ``ontology_query`` with ``auto_pack``: the selected pack, the results
    and the warnings do not depend on another user's private sources, with the
    FTS leg on and off."""
    pytest.importorskip("fastapi")
    _no_latency_warning(monkeypatch)
    from unittest.mock import patch

    from opencrab.auth import Principal, create_user, principal_scope
    from opencrab.mcp import tools
    from opencrab.pack.ownership import create_pack
    from opencrab.stores.local_graph_store import LocalGraphStore
    from opencrab.stores.sql_store import SQLStore
    from tests._vec_helpers import build_vector_store

    monkeypatch.setenv("OPENCRAB_BM25_DEBOUNCE", "0")

    def build(path, secret):
        path.mkdir()
        world = {
            "vec": build_vector_store("sqlite-vec", path),
            "graph": LocalGraphStore(str(path / "graph.db")),
            "docs": LocalSQLDocStore(str(path / "doc.db")),
            "sql": SQLStore(f"sqlite:///{path / 'registry.db'}"),
        }
        sql = world["sql"]
        alice = Principal(user_id=create_user(sql, "Alice"), is_local=False, disabled=False)
        bob = Principal(user_id=create_user(sql, "Bob"), is_local=False, disabled=False)
        world["alice"] = alice
        for pid in ("pa", "pb", "pc"):
            create_pack(sql, alice.user_id, pid, title=f"pack {pid}")
        docs = world["docs"]
        if secret:
            create_pack(sql, bob.user_id, _SECRET, title="secret")
            for i in range(60):
                docs.upsert_source(f"sec{i}", "qxalpha filler words here", {"pack_id": _SECRET})
        for sid, text, pid in (("a0", "qxalpha qxalpha qxalpha qxbeta", "pa"),
                               ("a1", "plain words", "pa"),
                               ("b0", "qxbeta qxbeta qxalpha", "pb"),
                               ("b1", "qxbeta words", "pb"),
                               ("c0", "unrelated text", "pc")):
            docs.upsert_source(sid, text, {"pack_id": pid, "node_id": f"n{sid}"})
        monkeypatch.setattr(tools, "_context", {})
        world["ctx"] = tools._assemble_context(
            world["graph"], world["vec"], world["docs"], sql, sql)
        return world

    def close(world):
        for closer in (world["vec"].close, world["graph"].close, world["docs"].close):
            try:
                closer()
            except Exception:  # noqa: BLE001
                pass
        world["sql"]._engine.dispose()

    with_world = build(tmp_path / "with", True)
    without_world = build(tmp_path / "without", False)
    try:
        for use_fts in (True, False):
            responses = []
            for world in (with_world, without_world):
                with principal_scope(world["alice"]), \
                        patch.object(tools, "_get_context", return_value=world["ctx"]):
                    responses.append(tools.ontology_query(
                        question="qxalpha qxbeta", auto_pack=True, limit=10, use_fts=use_fts))
            got, want = responses
            assert got["pack_filter"] == want["pack_filter"], use_fts
            assert got["results"] == want["results"], use_fts
            assert got.get("warnings") == want.get("warnings"), use_fts
    finally:
        close(with_world)
        close(without_world)
