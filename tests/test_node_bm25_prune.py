"""#567: exact top-k pruning of the SQLite node BM25 search.

Design: docs/issue-567-bm25-prune.md (section 10 lists these tests). Small
corpora take the full scan by the cost rule, so each test forces the pruned
path with ``FULL_SCAN_CF_MAX = -1``.
"""

from __future__ import annotations

import logging
import random
import sqlite3

import numpy as np
import pytest

from opencrab.ontology import bm25 as bm25_mod
from opencrab.ontology.bm25 import BM25Index
from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores import _node_bm25_scope as scope_mod
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests._document_indexes import drop_document_indexes

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 43, 0),
    reason="FTS5 contentless_delete needs SQLite 3.43 or newer",
)

FALLBACK = "pruned search fell back"


@pytest.fixture
def forced(monkeypatch):
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1)
    monkeypatch.delenv("OPENCRAB_BM25_PRUNE", raising=False)
    # #667: the counts below assume every posting read goes to SQLite. The cache has its own
    # tests (tests/test_node_bm25_cache.py).
    monkeypatch.setenv("OPENCRAB_BM25_CACHE", "0")
    calls = {"select": 0, "postings": 0, "retok": 0, "stats": {}}
    real_select, real_postings, real_terms = prune.select, prune._postings, nbm.node_terms

    def select(*a, **k):
        calls["select"] += 1
        calls["stats"] = k["stats"] = {}
        return real_select(*a, **k)

    def postings(*a, **k):
        calls["postings"] += 1
        return real_postings(*a, **k)

    def terms(*a, **k):
        calls["retok"] += 1
        return real_terms(*a, **k)

    monkeypatch.setattr(prune, "select", select)
    monkeypatch.setattr(prune, "_postings", postings)
    monkeypatch.setattr(nbm, "node_terms", terms)
    return calls


def _store(tmp_path, name="doc.db") -> LocalSQLDocStore:
    store = LocalSQLDocStore(str(tmp_path / name))
    assert store.supports_node_bm25
    return store


def _search(store, q, packs, spaces=None, limit=10):
    result = store.node_bm25_search(q, pack_ids=packs, spaces=spaces, limit=limit)
    assert result is not None
    return result


def _full(store, monkeypatch, *a, **k):
    with monkeypatch.context() as m:
        m.setenv("OPENCRAB_BM25_PRUNE", "0")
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


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_pruned_path_equals_full_scan_and_memory_oracle(tmp_path, monkeypatch, forced, caplog,
                                                        seed):
    monkeypatch.setenv("OPENCRAB_BM25_MAX_NODE_CHARS", "4000")
    store = _store(tmp_path)
    _zipf_corpus(store, random.Random(seed))
    caplog.set_level(logging.WARNING)
    scopes = [["pa"], ["pb", "pc"], ["pa", "pb", "pc", "7"], ["missing"]]
    for q in _QUESTIONS:
        for scope in scopes:
            for spaces in (None, ["concept"]):
                for limit in (1, 3, 10, 40):
                    got, warnings = _search(store, q, scope, spaces, limit)
                    full, _ = _full(store, monkeypatch, q, scope, spaces, limit)
                    want = _oracle(store, q, scope, spaces, limit)
                    assert _shape(got) == _shape(full) == _shape(want), (q, scope, spaces, limit)
                    assert warnings == []
    assert forced["select"] > 0
    assert FALLBACK not in caplog.text


def test_db_oracle_of_541_with_the_pruned_path(tmp_path, monkeypatch, forced, caplog):
    """The #541 oracle comparison, forced through the pruned path."""
    from tests.test_node_bm25_index import _corpus

    monkeypatch.setenv("OPENCRAB_BM25_MAX_NODE_CHARS", "4000")
    store = _store(tmp_path)
    _corpus(store, random.Random(1))
    caplog.set_level(logging.WARNING)
    questions = ["건축 설계", "steel beam", "변경 이유 적용", "load load frame", "안전", "7",
                 "joint 콘크리트 구조물", "zzz-none"]
    for q in questions:
        for scope in (["pa"], ["pb", "pc"], ["pa", "pb", "pc", "7"], ["7"], ["missing"]):
            for spaces in (None, ["concept"], ["evidence", "concept"]):
                for limit in (1, 3, 10):
                    got, _ = _search(store, q, scope, spaces, limit)
                    assert _shape(got) == _shape(_oracle(store, q, scope, spaces, limit))
    assert FALLBACK not in caplog.text


def _skewed(store, n_rare: int = 60, n_common: int = 400) -> None:
    for i in range(n_common):
        store.upsert_node_doc("evidence", "Note", f"c{i:04d}",
                              {"text": "alpha beta gamma " * (1 + i % 3), "pack_id": "pa"})
    for i in range(n_rare):
        store.upsert_node_doc("evidence", "Note", f"r{i:04d}",
                              {"text": "qxrare " * (1 + i % 4) + "alpha " * (1 + i % 7),
                               "pack_id": "pa"})
    assert store.node_bm25_sync_pending() == 0


def test_pruning_takes_only_the_rare_term_documents(tmp_path, monkeypatch, forced, caplog):
    store = _store(tmp_path)
    _skewed(store)
    caplog.set_level(logging.WARNING)
    q = "qxrare alpha beta gamma"
    got, _ = _search(store, q, ["pa"], limit=10)
    stats = forced["stats"]
    full, _ = _full(store, monkeypatch, q, ["pa"], limit=10)
    assert _shape(got) == _shape(full) == _shape(_oracle(store, q, ["pa"], limit=10))
    assert forced["select"] == 1
    # The group closes after the rare term: the 400 common documents never enter.
    assert stats["admitted"] == 60, stats
    assert stats["chosen"] < 60, stats
    assert FALLBACK not in caplog.text


def test_a_pruned_document_is_not_admitted_again_by_a_later_term(tmp_path, monkeypatch, forced, caplog):
    """A document dropped as too weak stays out when a later term matches it again. The
    result does not show a second admission, so the check reads the `admitted` count."""
    # Taking every term through the match join and a full re-read makes each candidate
    # exact, so the weak ones drop while terms are still pending.
    monkeypatch.setattr(prune, "SCAN_US", 1e9)
    store = _store(tmp_path)
    for i in range(300):
        store.upsert_node_doc("evidence", "Note", f"f{i:03d}", {"text": "filler", "pack_id": "pa"})
    for i in range(10):
        store.upsert_node_doc("evidence", "Note", f"z{i:02d}",
                              {"text": "zrare " + "pad " * 40, "pack_id": "pa"})
    for i in range(2):
        store.upsert_node_doc("evidence", "Note", f"s{i:02d}",
                              {"text": "xrare xrare xrare", "pack_id": "pa"})
    for i in range(20):
        store.upsert_node_doc("evidence", "Note", f"w{i:02d}",
                              {"text": "xrare yrare " + "pad " * 40, "pack_id": "pa"})
    for i in range(10):
        store.upsert_node_doc("evidence", "Note", f"y{i:02d}", {"text": "yrare", "pack_id": "pa"})
    assert store.node_bm25_sync_pending() == 0
    caplog.set_level(logging.WARNING)
    q = "zrare xrare yrare"
    got, _ = _search(store, q, ["pa"], limit=2)
    full, _ = _full(store, monkeypatch, q, ["pa"], limit=2)
    assert _shape(got) == _shape(full) == _shape(_oracle(store, q, ["pa"], limit=2))
    stats = forced["stats"]
    # 10 z documents, 22 x documents and 10 y-only documents. The 20 documents that hold x
    # and y dropped after the x step and do not count a second time at the y step.
    assert stats["admitted"] == 10 + 22 + 10, stats
    assert FALLBACK not in caplog.text


def test_each_finish_path_matches_the_full_scan(tmp_path, monkeypatch, forced, caplog):
    store = _store(tmp_path)
    _skewed(store)
    caplog.set_level(logging.WARNING)
    q = "qxrare alpha beta gamma"
    full, _ = _full(store, monkeypatch, q, ["pa"], limit=10)
    # Posting scans only: re-tokenising never looks cheaper.
    with monkeypatch.context() as m:
        m.setattr(prune, "RETOK_BASE_US", 1e12)
        before = dict(forced)
        got, _ = _search(store, q, ["pa"], limit=10)
        assert _shape(got) == _shape(full)
        assert forced["retok"] == before["retok"]
        assert forced["postings"] - before["postings"] == 4
    # Re-tokenising everything: posting scans never look cheaper.
    with monkeypatch.context() as m:
        m.setattr(prune, "SCAN_US", 1e12)
        before = dict(forced)
        got, _ = _search(store, q, ["pa"], limit=10)
        assert _shape(got) == _shape(full)
        assert forced["postings"] == before["postings"]
        assert forced["retok"] > before["retok"]
    assert FALLBACK not in caplog.text


def test_average_length_below_one_keeps_the_full_scan_order(tmp_path, monkeypatch, forced):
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
        full, _ = _full(store, monkeypatch, "x", ["pa"], limit=limit)
        assert _shape(got) == _shape(full)
    assert forced["select"] == 2


def test_long_repeated_query_matches_the_full_scan(tmp_path, monkeypatch, forced, caplog):
    store = _store(tmp_path)
    _zipf_corpus(store, random.Random(7))
    caplog.set_level(logging.WARNING)
    for q in ("steel " * 1000, "qxalpha " * 500 + "건축 설계 beam " * 200):
        got, _ = _search(store, q, ["pa", "pb"], limit=10)
        full, _ = _full(store, monkeypatch, q, ["pa", "pb"], limit=10)
        assert _shape(got) == _shape(full)
    assert FALLBACK not in caplog.text


def test_entry_conditions_use_the_full_scan(tmp_path, monkeypatch, forced):
    store = _store(tmp_path)
    _skewed(store, n_rare=5, n_common=20)
    q = "qxrare alpha"
    for limit in (0, -2):
        _search(store, q, ["pa"], limit=limit)
    _full(store, monkeypatch, q, ["pa"], limit=5)
    assert forced["select"] == 0
    # A pending row in the snapshot takes the full scan (it excludes the key).
    with sqlite3.connect(store._db_path) as raw:
        raw.execute("UPDATE doc_nodes SET properties=json_set(properties, '$.text', 'qxrare') "
                    "WHERE node_id='c0000'")
    with monkeypatch.context() as m:
        m.setattr(store, "_node_bm25_try_drain", lambda *a, **k: None)
        _hits, warnings = _search(store, q, ["pa"], limit=5)
    assert forced["select"] == 0
    assert warnings and warnings[0].startswith("BM25 coverage pending changes")


def test_old_property_cut_keeps_the_stored_ranking(tmp_path, monkeypatch, forced, caplog):
    """옛 게시물과 새 게시물이 섞여도 순위와 점수는 전체 훑기 결과와 같다."""
    monkeypatch.delenv("OPENCRAB_BM25_MAX_NODE_CHARS", raising=False)
    monkeypatch.setattr(prune, "SCAN_US", 1e12)
    store = _store(tmp_path)
    with monkeypatch.context() as old:
        old.setattr(bm25_mod, "_MAX_PROPERTY_TEXT", 1200)
        store.upsert_node_doc("claim", "Claim", "old", {"pack_id": "pa", "statement": "valve " * 199 + "sundial"})
        assert store.node_bm25_sync_pending() == 0
    store.upsert_node_doc("claim", "Claim", "new", {"pack_id": "pa", "statement": "valve"})
    assert store.node_bm25_sync_pending() == 0
    full, _ = _full(store, monkeypatch, "valve", ["pa"])
    got, warnings = _search(store, "valve", ["pa"])
    assert not warnings and forced["select"] == 2  # The second pass reads no text (#1480).
    assert FALLBACK not in caplog.text and "the text of 1 candidates differs" in caplog.text
    assert [hit["node_id"] for hit in got] == ["old", "new"]
    assert _shape(got) == _shape(full)


def test_inconsistencies_fall_back_to_the_full_scan(tmp_path, monkeypatch, forced, caplog):
    store = _store(tmp_path)
    _skewed(store)
    caplog.set_level(logging.WARNING)
    q = "qxrare alpha beta gamma"
    full, _ = _full(store, monkeypatch, q, ["pa"], limit=10)
    real_postings = prune._postings

    def short_postings(conn, vinst, term):
        keys, tf = real_postings(conn, vinst, term)
        return keys[1:], tf[1:]

    with monkeypatch.context() as m:
        m.setattr(prune, "_postings", short_postings)
        m.setattr(prune, "RETOK_BASE_US", 1e12)
        got, _ = _search(store, q, ["pa"], limit=10)
    assert _shape(got) == _shape(full)
    assert FALLBACK in caplog.text and "match outside postings" in caplog.text
    caplog.clear()

    real_terms = nbm.node_terms

    def short_terms(node, max_chars):
        return real_terms(node, max_chars)[1:]

    with monkeypatch.context() as m:
        m.setattr(nbm, "node_terms", short_terms)
        m.setattr(prune, "SCAN_US", 1e12)
        got, _ = _search(store, q, ["pa"], limit=10)
    assert _shape(got) == _shape(full)
    assert FALLBACK not in caplog.text and "uses the index only" in caplog.text  # #1480


def test_a_document_that_comes_after_the_scan_of_its_term_falls_back(tmp_path, monkeypatch, forced, caplog):
    """#1215: the scan of ``qxrare`` did not get n0, so no tf of it may appear when n0 comes with ``alpha``."""
    store = _store(tmp_path)
    for i in range(8):
        store.upsert_node_doc("evidence", "Note", f"n{i}", {"text": "qxrare alpha" if i < 3 else "alpha beta", "pack_id": "pa"})
    caplog.set_level(logging.WARNING)
    full, _ = _full(store, monkeypatch, "qxrare alpha", ["pa"], limit=20)
    monkeypatch.setattr(scope_mod, "WIDE_PART", 10**9)  # The fault is in the joined read (#1215).
    real_match = prune._match_docs

    def without_the_first(conn, fts, docs, term, *a, **k):
        keys, dl = real_match(conn, fts, docs, term, *a, **k)
        if term != "qxrare":
            monkeypatch.setattr(prune, "RETOK_BASE_US", 0.0)
            monkeypatch.setattr(prune, "RETOK_TOKEN_US", 0.0)
            return keys, dl
        return keys[1:], dl[1:]

    monkeypatch.setattr(prune, "RETOK_BASE_US", 1e12)
    monkeypatch.setattr(prune, "_match_docs", without_the_first)
    got, _ = _search(store, "qxrare alpha", ["pa"], limit=20)
    assert _shape(got) == _shape(full)
    assert [r.getMessage() for r in caplog.records if FALLBACK in r.getMessage()] == [f"node BM25 {FALLBACK} to the full scan: tf"]


@pytest.mark.parametrize("largest", [0, 200])
def test_the_largest_document_key_does_not_change_the_search(tmp_path, monkeypatch, forced, largest):
    """#1215: from ``SEEN_KEYS`` on, the search looks up the keys in a list."""
    store = _store(tmp_path)
    _zipf_corpus(store, random.Random(3))
    seen = []
    for q in _QUESTIONS:
        for keys in (10**9, largest):
            monkeypatch.setattr(prune, "SEEN_KEYS", keys)
            hits, _ = _search(store, q, ["pa", "pb"], limit=5)
            seen.append((_shape(hits), forced["stats"]))
    assert seen[::2] == seen[1::2]


@pytest.mark.parametrize("largest", [10**6, 900, 0])
def test_a_key_is_new_once(monkeypatch, largest):
    """At 900 the third call changes from the array to the list, and the keys of the array stay known."""
    monkeypatch.setattr(prune, "SEEN_KEYS", largest)
    seen = prune._Seen()
    keys = [np.array(k, dtype=np.int64) for k in ([2, 5], [], [1, 2, 900], [2, 5, 900, 901])]
    assert [seen.take(k).tolist() for k in keys] == [[True, True], [], [True, False, True], [False, False, False, True]]
    assert (seen.keys is not None) == (largest <= 900)


def test_match_count_mismatch_falls_back(tmp_path, monkeypatch, forced, caplog):
    store = _store(tmp_path)
    _skewed(store)
    caplog.set_level(logging.WARNING)
    q = "qxrare alpha beta gamma"
    full, _ = _full(store, monkeypatch, q, ["pa"], limit=10)
    monkeypatch.setattr(scope_mod, "WIDE_PART", 10**9)  # The fault is in the joined read (#1215).
    real_match = prune._match_docs

    def wrong_df(*a, **k):
        *head, df_term = a
        return real_match(*head, df_term + 1, **k)

    monkeypatch.setattr(prune, "_match_docs", wrong_df)
    got, _ = _search(store, q, ["pa"], limit=10)
    assert _shape(got) == _shape(full)
    assert FALLBACK in caplog.text and "match count" in caplog.text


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
                "('evidence','filler','Note','{\"text\":\"zzfiller\",\"pack_id\":\"pz\"}','2026-01-01')")


def test_retokeniser_finds_a_row_removed_behind_the_triggers(tmp_path, monkeypatch, forced,
                                                             caplog):
    store = _store(tmp_path)
    _skewed(store)
    caplog.set_level(logging.WARNING)
    q = "qxrare alpha"
    top = _full(store, monkeypatch, q, ["pa"], limit=5)[0][0]["node_id"]
    # Remove a top row behind the triggers: the snapshot has no pending key.
    with _drop_triggers(store) as raw:
        _remove_behind_the_triggers(raw, top)
    full, _ = _full(store, monkeypatch, q, ["pa"], limit=5)
    got, _ = _search(store, q, ["pa"], limit=5)
    assert top not in {h["node_id"] for h in got}
    assert _shape(got) == _shape(full)
    # The seeding re-tokeniser or the row check finds the missing row.
    assert FALLBACK in caplog.text
    assert "node row" in caplog.text or "missing row" in caplog.text


def test_a_row_removed_behind_the_triggers_alone_reports_unavailable(tmp_path, monkeypatch):
    """#554 behavior change: the original set-up of the test above, without the filler row.

    The row count then differs from the stats with no pending key. Before #554 the row
    check of #567 answered; now the serving check reports the index as unavailable.
    """
    from tests.test_node_bm25_index import _hybrid

    store = _store(tmp_path)
    _skewed(store)
    q = "qxrare alpha"
    top = _full(store, monkeypatch, q, ["pa"], limit=5)[0][0]["node_id"]
    with _drop_triggers(store) as raw:
        raw.execute("DELETE FROM doc_nodes WHERE node_id=?", (top,))
    assert store.node_bm25_ready()
    hq = _hybrid(store)
    assert hq._bm25_search_with_warnings(q, None, 5, pack_ids=["pa"]) == ([], [nbm.UNAVAILABLE_WARNING])
    hq.shutdown_bm25()


@pytest.mark.parametrize("change", ["delete", "move"])
def test_row_check_falls_back_without_retokenising(tmp_path, monkeypatch, forced, caplog,
                                                   change):
    store = _store(tmp_path)
    _skewed(store)
    caplog.set_level(logging.WARNING)
    q = "qxrare alpha"
    top = _full(store, monkeypatch, q, ["pa"], limit=5)[0][0]["node_id"]
    with _drop_triggers(store) as raw:
        if change == "delete":
            _remove_behind_the_triggers(raw, top)
        else:
            raw.execute("UPDATE doc_nodes SET properties=json_set(properties, '$.pack_id', 'pz') "
                        "WHERE node_id=?", (top,))
    full, _ = _full(store, monkeypatch, q, ["pa"], limit=5)
    monkeypatch.setattr(prune, "SEED_BUDGET_US", 0.0)
    monkeypatch.setattr(prune, "RETOK_BASE_US", 1e12)
    before = forced["retok"]
    got, _ = _search(store, q, ["pa"], limit=5)
    assert forced["retok"] == before
    assert top not in {h["node_id"] for h in got}
    assert _shape(got) == _shape(full)
    reason = "missing row" if change == "delete" else "pack changed"
    assert FALLBACK in caplog.text and reason in caplog.text


def test_eligibility_rules():
    idf = {"t": 1.0}
    assert prune.eligible(3, prune.FULL_SCAN_CF_MAX + 1, 10, idf)
    assert not prune.eligible(3, prune.FULL_SCAN_CF_MAX, 10, idf)
    assert not prune.eligible(3, 10**9, 0, idf)
    assert not prune.eligible(prune.PRUNE_MAX_TERMS + 1, 10**9, 10, idf)
    # A computed idf of 0 (huge document counts) breaks the strict upper bound.
    assert not prune.eligible(3, 10**9, 10, {"t": 1.0, "u": 0.0})


def test_switch_off_skips_the_pruned_path(tmp_path, monkeypatch, forced):
    store = _store(tmp_path)
    _skewed(store, n_rare=5, n_common=20)
    monkeypatch.setenv("OPENCRAB_BM25_PRUNE", "0")
    _search(store, "qxrare alpha", ["pa"], limit=5)
    assert forced["select"] == 0
