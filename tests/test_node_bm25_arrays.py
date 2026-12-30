"""#1427: the SQLite node BM25 search adds the scores of each term in arrays.

Design: docs/issue-1427-bm25-arrays.md. The answer must be the one of ``bm25_reference``, which
counts each document with ``bm25_score``, and the one of the memory index.
"""

from __future__ import annotations

import json
import random
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from opencrab.ontology import bm25 as bm25_mod
from opencrab.ontology.bm25 import BM25Index
from opencrab.stores import _node_bm25_arrays as arrays
from opencrab.stores import _node_bm25_cache as cmod
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests import bm25_reference
from tests._document_indexes import drop_document_indexes

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 43, 0),
    reason="FTS5 contentless_delete needs SQLite 3.43 or newer",
)


def _store(tmp_path, name="doc.db") -> LocalSQLDocStore:
    store = LocalSQLDocStore(str(tmp_path / name))
    assert store.supports_node_bm25
    return store


def _search(store, q, packs, spaces=None, limit=10, **kwargs):
    result = store.node_bm25_search(q, pack_ids=packs, spaces=spaces, limit=limit, **kwargs)
    assert result is not None
    return result


def _full(store, *a, **k):
    with bm25_reference.in_use():
        return _search(store, *a, **k)


def _oracle(store, q, packs, spaces=None, limit=10):
    nodes = store.list_nodes(limit=10**9)
    index = BM25Index.build(nodes, max_text_chars=bm25_mod.max_text_chars_setting())
    return index.search(q, spaces=spaces, limit=limit, pack_ids=packs)


def _shape(hits):
    return [(h["node_id"], h["space"], h["node_type"], h["score"], h["pack_id"], h["text"],
             h["properties"]) for h in hits]


_KO = ["건축", "설계", "변경이유", "적용불가", "구조물", "안전관리", "검토의견", "콘크리트"]
_EN = ["beam", "column", "load", "reason", "steel", "frame", "joint", "safety"]
_RARE = ["qxalpha", "qxbravo", "qxcharlie"]


def _zipf_corpus(store, rng: random.Random, n: int = 220) -> None:
    words = _KO + _EN
    weights = [1.0 / (r + 1) ** 1.1 for r in range(len(words))]
    packs = ["pa", "pb", "pc"]
    for i in range(n):
        body = rng.choices(words, weights, k=rng.randint(1, 30))
        if i % 9 == 0:
            body += [rng.choice(_RARE)] * rng.randint(1, 3)
        props = {"text": " ".join(body), "title": rng.choice(_EN), "pack_id": rng.choice(packs)}
        if i % 37 == 0:
            props["pack_id"] = ""
        if i % 41 == 0:
            props["pack_id"] = 7
        if i % 43 == 0:
            props["text"] += " " + "건축물 " * 3000
        store.upsert_node_doc("evidence" if i % 5 else "concept", "Note", f"n{i:04d}", props)
    for j in range(6):  # identical bodies so the k-th place has ties
        store.upsert_node_doc("evidence", "Note", f"dup{j}", {"text": "steel beam qxalpha",
                                                              "pack_id": "pa"})
    drop_document_indexes(store._conn)
    with store._tx() as conn:
        conn.execute(
            "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
            "VALUES ('evidence', 'broken', 'Note', '{not json', '2026-01-01T00:00:00+00:00')"
        )
    assert store.node_bm25_sync_pending() == 0


_QUESTIONS = ["qxalpha steel beam", "건축 설계 load", "steel", "qxbravo 콘크리트 구조물 frame",
              "load load frame joint safety", "변경 이유 적용", "7", "zzz-none",
              "qxcharlie beam beam column 건축"]


def _whole(answer):
    """Everything that a search returns: the hits, what it says about the names, and the warnings."""
    hits, warnings = answer
    return list(hits), vars(hits), warnings


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_the_answer_is_that_of_the_reference_and_the_memory_index(tmp_path, monkeypatch, seed):
    monkeypatch.setenv("OPENCRAB_BM25_MAX_NODE_CHARS", "4000")
    store = _store(tmp_path)
    _zipf_corpus(store, random.Random(seed))
    scopes = [["pa"], ["pb", "pc"], ["pa", "pb", "pc", "7"], ["missing"]]
    for q in _QUESTIONS:
        for scope in scopes:
            for spaces in (None, ["concept"]):
                for limit in (1, 3, 10, 40, 0, -2):
                    got = _search(store, q, scope, spaces, limit)
                    assert _whole(got) == _whole(_full(store, q, scope, spaces, limit)), (q, scope, spaces, limit)
                    if limit > 0:
                        assert _shape(got[0]) == _shape(_oracle(store, q, scope, spaces, limit)), (q, scope, spaces, limit)
                    assert got[1] == []


def test_db_oracle_of_541(tmp_path, monkeypatch):
    """The #541 oracle comparison."""
    from tests.test_node_bm25_index import _corpus

    monkeypatch.setenv("OPENCRAB_BM25_MAX_NODE_CHARS", "4000")
    store = _store(tmp_path)
    _corpus(store, random.Random(1))
    questions = ["건축 설계", "steel beam", "변경 이유 적용", "load load frame", "안전", "7",
                 "joint 콘크리트 구조물", "zzz-none"]
    for q in questions:
        for scope in (["pa"], ["pb", "pc"], ["pa", "pb", "pc", "7"], ["7"], ["missing"]):
            for spaces in (None, ["concept"], ["evidence", "concept"]):
                for limit in (1, 3, 10):
                    got, _ = _search(store, q, scope, spaces, limit)
                    assert _shape(got) == _shape(_oracle(store, q, scope, spaces, limit))


def _skewed(store, n_rare: int = 60, n_common: int = 400) -> None:
    for i in range(n_common):
        store.upsert_node_doc("evidence", "Note", f"c{i:04d}",
                              {"text": "alpha beta gamma " * (1 + i % 3), "pack_id": "pa"})
    for i in range(n_rare):
        store.upsert_node_doc("evidence", "Note", f"r{i:04d}",
                              {"text": "qxrare " * (1 + i % 4) + "alpha " * (1 + i % 7),
                               "pack_id": "pa"})
    assert store.node_bm25_sync_pending() == 0


def test_only_the_first_documents_are_scored_again(tmp_path, monkeypatch):
    """The arrays choose them, and ``bm25_score`` gives their scores."""
    store = _store(tmp_path)
    _skewed(store)
    q, scored = "qxrare alpha beta gamma", []
    real = arrays.bm25_score
    monkeypatch.setattr(arrays, "bm25_score", lambda *a: scored.append(1) or real(*a))
    got, _ = _search(store, q, ["pa"], limit=10)
    assert 10 <= len(scored) < 60  # 460 documents hold a term.
    assert _shape(got) == _shape(_full(store, q, ["pa"], limit=10)[0]) == _shape(_oracle(store, q, ["pa"], limit=10))


def test_average_length_below_one(tmp_path):
    """Verifier counterexample: 225 documents, total length 45."""
    store = _store(tmp_path)
    for i in range(223):  # no token: punctuation id, no type, no properties
        store.upsert_node_doc("evidence", "", "-" * (i + 1), {})
    store.upsert_node_doc("evidence", "", "+", {"text": "x", "pack_id": "pa"})
    store.upsert_node_doc("evidence", "", "*", {"text": "x " * 10 + "f " * 28, "pack_id": "pa"})
    assert store.node_bm25_sync_pending() == 0
    st = store.node_bm25_status()
    assert (st["doc_count"], st["total_len"]) == (225, 45)
    for limit in (1, 2):
        got, _ = _search(store, "x", ["pa"], limit=limit)
        full, _ = _full(store, "x", ["pa"], limit=limit)
        assert _shape(got) == _shape(full)


def test_long_repeated_query(tmp_path):
    store = _store(tmp_path)
    _zipf_corpus(store, random.Random(7))
    for q in ("steel " * 1000, "qxalpha " * 500 + "건축 설계 beam " * 200):
        got, _ = _search(store, q, ["pa", "pb"], limit=10)
        full, _ = _full(store, q, ["pa", "pb"], limit=10)
        assert _shape(got) == _shape(full)


def test_old_property_cut_keeps_the_stored_ranking(tmp_path, monkeypatch):
    """옛 게시물과 새 게시물이 섞여도 순위와 점수는 색인에 있는 길이와 수로 센다."""
    monkeypatch.delenv("OPENCRAB_BM25_MAX_NODE_CHARS", raising=False)
    store = _store(tmp_path)
    with monkeypatch.context() as old:
        old.setattr(bm25_mod, "_MAX_PROPERTY_TEXT", 1200)
        store.upsert_node_doc("claim", "Claim", "old", {"pack_id": "pa", "statement": "valve " * 199 + "sundial"})
        assert store.node_bm25_sync_pending() == 0
    store.upsert_node_doc("claim", "Claim", "new", {"pack_id": "pa", "statement": "valve"})
    assert store.node_bm25_sync_pending() == 0
    full, _ = _full(store, "valve", ["pa"])
    got, warnings = _search(store, "valve", ["pa"])
    assert not warnings
    assert [hit["node_id"] for hit in got] == ["old", "new"]
    assert _shape(got) == _shape(full)


def _drop_triggers(store) -> sqlite3.Connection:
    raw = sqlite3.connect(store._db_path)
    for name in nbm.TRIGGERS:
        raw.execute(f'DROP TRIGGER "{name}"')
    return raw


def _remove_behind_the_triggers(raw: sqlite3.Connection, node_id: str) -> None:
    """Delete a row behind the triggers and add an unrelated one, so the row count stays.

    #554: a row count that differs from the stats with no pending key fails the serving
    check before the search starts. Keeping the count reaches the row check of #567.
    """
    raw.execute("DELETE FROM doc_nodes WHERE node_id=?", (node_id,))
    raw.execute("INSERT INTO doc_nodes VALUES "
                "('evidence','filler-' || ?,'Note','{\"text\":\"zzfiller\",\"pack_id\":\"pz\"}','2026-01-01')", (node_id,))


def test_a_row_removed_behind_the_triggers_alone_reports_unavailable(tmp_path):
    """#554 behavior change: a row removed as in ``test_a_dropped_document_gives_its_place_to_the_next``, without the filler row.

    The row count then differs from the stats with no pending key. Before #554 the row
    check of #567 answered; now the serving check reports the index as unavailable.
    """
    from tests.test_node_bm25_index import _hybrid

    store = _store(tmp_path)
    _skewed(store)
    q = "qxrare alpha"
    top = _full(store, q, ["pa"], limit=5)[0][0]["node_id"]
    with _drop_triggers(store) as raw:
        raw.execute("DELETE FROM doc_nodes WHERE node_id=?", (top,))
    assert store.node_bm25_ready()
    hq = _hybrid(store)
    assert hq._bm25_search_with_warnings(q, None, 5, pack_ids=["pa"]) == ([], [nbm.UNAVAILABLE_WARNING])
    hq.shutdown_bm25()


@pytest.mark.parametrize("change", ["delete", "move", "pending"])
@pytest.mark.parametrize("dropped", [1, 9])
def test_a_dropped_document_gives_its_place_to_the_next(tmp_path, monkeypatch, change, dropped):
    """The check of the current rows drops the best documents, so the answer needs later ones."""
    store = _store(tmp_path)
    _skewed(store)
    q = "qxrare alpha"
    top = [h["node_id"] for h in _search(store, q, ["pa"], limit=dropped)[0]]
    monkeypatch.setattr(store, "_node_bm25_try_drain", lambda *a, **k: None)
    if change == "pending":
        with store._tx() as conn:
            conn.executemany("UPDATE doc_nodes SET properties=json_set(properties, '$.text', 'x') WHERE node_id=?", [(n,) for n in top])
    else:
        with _drop_triggers(store) as raw:
            for n in top:
                if change == "delete":
                    _remove_behind_the_triggers(raw, n)
                else:
                    raw.execute("UPDATE doc_nodes SET properties=json_set(properties, '$.pack_id', 'pz') WHERE node_id=?", (n,))
    asked, real = [], arrays.Ranking.first
    monkeypatch.setattr(arrays.Ranking, "first", lambda self, k: asked.append(k) or real(self, k))
    got = _search(store, q, ["pa"], limit=2)
    assert _whole(got) == _whole(_full(store, q, ["pa"], limit=2))
    assert len(got[0]) == 2 and not set(top) & {h["node_id"] for h in got[0]}
    assert asked == ([2, 8] if dropped == 1 else [2, 8, 32])
    assert got[1] == ([nbm.PENDING_WARNING.format(n=dropped)] if change == "pending" else [])


_VERSION = SimpleNamespace(  # The shape of a version condition: some nodes are not in the version.
    present=True, check_epoch=lambda _conn: None,
    row_sql=lambda expr, _kind: f"(substr({expr}, -1) NOT IN ('3', '7') OR {expr} = ':nid')")


@pytest.mark.parametrize("cache", ["1", "0"])
@pytest.mark.parametrize("spaces", [None, ["concept"], ["nowhere"]])
def test_the_version_condition_comes_before_the_cut(tmp_path, monkeypatch, spaces, cache):
    monkeypatch.setenv(cmod.SWITCH, cache)
    store = _store(tmp_path)
    _zipf_corpus(store, random.Random(4))
    asked, real = [], arrays.Ranking.first
    monkeypatch.setattr(arrays.Ranking, "first", lambda self, k: asked.append(k) or real(self, k))
    for q in _QUESTIONS:
        for limit in (1, 5, 40, 0):
            asked.clear()
            got = _search(store, q, ["pa", "pb"], spaces, limit, version=_VERSION)
            assert _whole(got) == _whole(_full(store, q, ["pa", "pb"], spaces, limit, version=_VERSION)), (q, limit)
            assert not any(h["node_id"][-1] in "37" for h in got[0])
            assert len(asked) <= 1  # The check of the rows drops nothing, so no search asks again.


@pytest.mark.parametrize("max_bytes", [500, 4000, 9000, cmod.MAX_BYTES])
def test_threads_that_share_one_cache_get_their_own_answers(tmp_path, max_bytes):
    """At the small limits the arrays of the documents or of a term leave while another search uses them."""
    store = _store(tmp_path)
    _zipf_corpus(store, random.Random(5))
    asks = [(q, packs, spaces, limit) for q in _QUESTIONS for packs in (["pa"], ["pb", "pc"], ["pa", "pb", "pc"])
            for spaces in (None, ["concept"]) for limit in (1, 10)]
    want = [_whole(_full(store, *ask)) for ask in asks]
    cache = store._bm25_cache = cmod.PostingCache(max_bytes=max_bytes)
    with ThreadPoolExecutor(6) as pool:
        got = list(pool.map(lambda ask: _whole(_search(store, *ask)), asks * 4))
    assert got == want * 4
    assert cache.counts["hits"] and cache._gen.bytes <= max_bytes


def _write(store, texts, pack="pa"):
    with store._tx() as conn:
        conn.executemany("INSERT INTO doc_nodes VALUES ('claim', ?, 'Note', ?, '2026-01-01')",
                         [(node_id, json.dumps({"text": text, "pack_id": pack})) for node_id, text in texts.items()])
    assert store.node_bm25_sync_pending() == 0


@pytest.mark.parametrize("seed", [1, 2])
def test_equal_scores_that_differ_in_the_last_bit_of_the_sum(tmp_path, seed):
    """Words with equal counts give equal scores, but the arrays add them in another sequence.

    Without the margin, each of the eight questions gives another answer for one or more of the limits.
    """
    store, rng = _store(tmp_path), random.Random(seed)
    words = [f"w{chr(97 + i)}x" for i in range(24)]
    picks = [sorted(rng.sample(range(24), 9)) for _ in range(60)]
    _write(store, {f"n{i:03d}": " ".join(words[place] for place in pick)
                   for i, pick in enumerate(both for each in picks for both in (each, [23 - place for place in each]))})
    for _ in range(4):
        question = " ".join(rng.sample(words, 24))
        for limit in range(1, 30, 2):
            assert _whole(_search(store, question, ["pa"], limit=limit)) == _whole(_full(store, question, ["pa"], limit=limit))


@pytest.mark.parametrize("seed", range(6))
def test_respelled_texts_and_dropped_documents_together(tmp_path, seed):
    """A document with the score of its current text (#1332) must not come before one that the first k did not have."""
    store, rng = _store(tmp_path), random.Random(seed)
    _write(store, {f"n{i:02d}": rng.choice(["steel " * rng.randint(1, 9), "KT-4417 " + "steel " * rng.randint(0, 6), "beam steel"]) for i in range(40)})
    with store._tx() as conn:
        conn.executemany("UPDATE doc_nodes SET properties=json_set(properties, '$.pack_id', 'pz') WHERE node_id=?", [(f"n{i:02d}",) for i in rng.sample(range(40), 13)])
        conn.execute(f"DELETE FROM {nbm.PENDING}")
    for question in ("KT4417 steel", "steel KT4417 beam"):
        for limit in (1, 2, 3, 5, 8):
            assert _whole(_search(store, question, ["pa"], limit=limit)) == _whole(_full(store, question, ["pa"], limit=limit)), (question, limit)


def test_a_document_without_a_score_above_zero_is_no_hit(tmp_path):
    """The current texts of "a" and "b" add to the count of "kt", so it is more than the number of documents."""
    store = _store(tmp_path)
    _write(store, {"a": "KT-4417 steel", "b": "KT-4417 beam", "d": "KT steel", "e": "KT beam"})
    with store._tx() as conn:
        conn.execute("UPDATE doc_nodes SET properties=json_set(properties, '$.text', 'KT4417') WHERE node_id IN ('a', 'b')")
        conn.execute(f"DELETE FROM {nbm.PENDING}")
    for question in ("KT-4417", "KT-4417 steel"):
        for limit in (1, 3, 9):
            got = _search(store, question, ["pa"], limit=limit)
            assert _whole(got) == _whole(_full(store, question, ["pa"], limit=limit)) and all(h["score"] > 0 for h in got[0])


def test_the_arrays_of_the_documents_can_leave_the_cache(tmp_path):
    store = _store(tmp_path)
    _skewed(store)
    want = _full(store, "qxrare alpha beta gamma", ["pa"])
    _search(store, "qxrare", ["pa"])
    size = store._bm25_cache._gen.bytes
    cache = store._bm25_cache = cmod.PostingCache(max_bytes=size)
    held = []
    for _ in range(3):
        assert _whole(_search(store, "qxrare alpha beta gamma", ["pa"])) == _whole(want)
        held.append(("docs",) in cache._gen.postings)
    assert held == [False] * 3 and cache._gen.postings


@pytest.mark.parametrize("cache", ["1", "0"])
def test_texts_past_the_length_limit_of_sqlite_are_read_as_rows(tmp_path, monkeypatch, cache):
    """#1480: the arrays come as texts, and the limit cuts neither the search nor its answer."""
    monkeypatch.setenv(cmod.SWITCH, cache)
    store = _store(tmp_path)
    _skewed(store)
    want = [_whole(_full(store, "qxrare alpha", packs, limit=5)) for packs in (["pa"], ["pb"])]
    same_score = _whole(_full(store, "alpha beta gamma", ["pa"], limit=1, version=_VERSION))
    conn = store._fts_read_conn()
    before = conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1000)
    try:
        for name, columns in ((nbm.DOCS, "doc_key"), (nbm.VINST, "doc")):
            with pytest.raises(sqlite3.DataError):
                conn.execute(f"SELECT group_concat({columns}, ' ') FROM {name}").fetchone()
        assert [_whole(_search(store, "qxrare alpha", packs, limit=5)) for packs in (["pa"], ["pb"])] == want
        # 133 documents have the same best score, and 460 meet the version condition. Their keys are too long for one text.
        monkeypatch.setattr(arrays, "KEYS_AT_ONCE", 100)
        assert _whole(_search(store, "alpha beta gamma", ["pa"], limit=1, version=_VERSION)) == same_score
    finally:
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, before)


@pytest.mark.parametrize("mark", ["\x1e", "\x1f", "\x1eb\x1f"])
def test_a_pack_name_can_have_a_separator_of_the_texts(tmp_path, mark):
    store = _store(tmp_path)
    names = ["pa", f"pa{mark}evidence", "pb"]
    for i, pack in enumerate(names * 3):
        store.upsert_node_doc("evidence", "Note", f"n{i}", {"text": "steel " * (i + 1), "pack_id": pack})
    assert store.node_bm25_sync_pending() == 0
    for packs in (["pa"], [names[1]], ["evidence"], ["pb", "pa"]):
        got = _search(store, "steel", packs)
        assert _whole(got) == _whole(_full(store, "steel", packs)) and {h["pack_id"] for h in got[0]} == set(packs) - {"evidence"}


@pytest.mark.parametrize("keys", [[], [4], [2, 5, 9], [9, 2, 5]])
def test_the_documents_come_in_the_sequence_of_their_keys(keys):
    """This table has no primary key, so its rows can come in another sequence."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE d(doc_key, dl, pack_id, space)")
    conn.executemany("INSERT INTO d VALUES (?, ?, ?, ?)", [(key, key * 10, f"p{key % 2}", "claim") for key in keys])
    got, dl, group, groups = arrays._documents(conn, "d", None)
    assert got.tolist() == sorted(keys) and dl.tolist() == [key * 10 for key in sorted(keys)]
    assert [tuple(groups[i]) for i in group] == [(f"p{key % 2}", "claim") for key in sorted(keys)]


def test_a_document_that_the_index_table_does_not_have_adds_nothing(tmp_path):
    """The postings can name a key without a row in the document table. The reference joins the two tables."""
    store = _store(tmp_path)
    _skewed(store, n_rare=5, n_common=5)
    with store._tx() as conn:
        conn.execute(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES (100000, 'qxrare qxrare')")
        docs = arrays.PackDocs(conn, nbm.DOCS, nbm.VINST, ["pa"], None)
        assert docs.count == 10 and docs.df("qxrare") == 5


def test_the_counts_of_the_postings():
    """The text gives the counts only when the rows of a document are together. A key can be below zero."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE v(term, doc)")
    conn.executemany("INSERT INTO v VALUES (?, ?)", [("a", 7), ("a", 3), ("a", 7), ("b", 3), ("b", 3), ("b", 9), ("d", -1), ("d", 2)])
    assert [[column.tolist() for column in arrays._postings(conn, "v", term)] for term in "abcd"] == [
        [[3, 7], [1, 2]], [[3, 9], [2, 1]], [[], []], [[-1, 2], [1, 1]]]


def test_the_sum_is_the_score_of_each_document(tmp_path):
    """Each kind of form of a name, in terms that the question repeats, adds what ``bm25_score`` adds."""
    store, rng = _store(tmp_path), random.Random(3)
    words = [f"w{chr(97 + i)}x" for i in range(10)]
    _write(store, {f"n{i:02d}": " ".join(rng.choices(words, k=rng.randint(1, 12))) for i in range(50)})
    slots = {word: (f"name{i % 2}", i // 2) for i, word in enumerate(words[:8])}
    assert {place for _name, place in slots.values()} == {0, 1, 2, 3}
    q_terms = words + words[::2] + words[:4]
    with store._tx() as conn:
        docs = arrays.PackDocs(conn, nbm.DOCS, nbm.VINST, ["pa"], None)
        idf = {word: rng.uniform(0.1, 3) for word in words}
        ranking = arrays.Ranking(docs, q_terms, idf, slots, spaces=None, row_cond=None, without=[])
        counts = [Counter({word: n for word in words for at, n in zip(*docs.holding(word)) if at == place}) for place in range(50)]
    want = [bm25_mod.bm25_score(q_terms, held, idf, dl, docs.avgdl, slots) for held, dl in zip(counts, docs.dl)]
    assert ranking._margin < 1e-4 and ranking._part.tolist() == pytest.approx(want, abs=ranking._margin)
