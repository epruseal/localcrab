"""#1367. SQLite 원문 색인과 질문에서만 U+318D를 공백으로 읽는다."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from opencrab import locking
from opencrab.cli import main
from opencrab.config import get_settings
from opencrab.ontology import article_refs
from opencrab.ontology.query import HybridQuery, _source_provenance
from opencrab.ontology.reranker import Reranker
from opencrab.ontology.text_cues import SURE_NAMES, question_words
from opencrab.pack.audit_prune import PAUSE
from opencrab.stores import _fts_rowid_guard as guard
from opencrab.stores import _source_change_log as changes
from opencrab.stores import _source_fts_rank as rank
from opencrab.stores import _source_fts_sqlite as sfts
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.test_factory_single_file import _close_all, _make_four
from tests.test_factory_single_file import (
    _fresh_single_registry as _isolate_single_registry,  # noqa: F401
)
from tests.test_issue955_source_change_log import single as single

DOT = "\u318d"
TEXT = f"시장{DOT}군수는 온실의 보급{DOT}촉진 계획을 세운다."
INDEXED = "시장 군수는 온실의 보급 촉진 계획을 세운다."
QUESTIONS = ("촉진", "보급\u00b7촉진", "군수의 의무", f"보급{DOT}촉진")


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    monkeypatch.setenv("SINGLE_SQLITE_FILE", "")
    get_settings.cache_clear()
    with closing(LocalSQLDocStore(str(tmp_path / "doc_store.db"))) as docs:
        assert docs.supports_keyword
        yield docs


def _cli(*, apply=False, code=0):
    args = ["packs", "source-fts-refresh"] + (["--apply"] if apply else [])
    result = CliRunner().invoke(main, args)
    assert result.exit_code == code, (result.output, result.exception)
    assert result.exception is None or isinstance(result.exception, SystemExit)
    return json.loads(result.stdout)


def _indexed(conn, sid="law"):
    [row] = conn.execute("SELECT text FROM doc_sources_fts WHERE source_id=?", (sid,))
    return row[0]


def _old(conn, sid="law"):
    conn.execute("UPDATE doc_sources_fts SET text=? WHERE source_id=?", (TEXT, sid))
    conn.commit()


@pytest.mark.parametrize("separator", [DOT, "\u00b7"])
@pytest.mark.parametrize("query", QUESTIONS)
def test_search_finds_each_spelling(store, separator, query):
    text = TEXT.replace(DOT, separator)
    store.upsert_source("law", text, {"pack_id": "p"})
    for i in range(80):
        store.upsert_source(str(i), f"구름 {i}", {"pack_id": "p"})
    [hit] = store.keyword_search(query, pack_ids=["p"], limit=10)
    assert (hit["source_id"], hit["text"]) == ("law", text)


def test_hybrid_keeps_the_question_and_source_proof(store, tmp_path):
    """원문 낱말 검색만 답을 내고 나머지 단계는 처음 질문을 받는다."""
    class EmptyVector:
        available = True

        def query(self, query_text, **kwargs):
            self.question = query_text
            return []

    question = QUESTIONS[-1]
    store.upsert_source("law", TEXT, {"pack_id": "p"})
    vector = EmptyVector()
    with closing(LocalGraphStore(str(tmp_path / "graph.db"))) as graph:
        search = HybridQuery(vector, graph, doc_store=store)
        try:
            with (
                patch.object(search, "_bm25_search_with_warnings", wraps=search._bm25_search_with_warnings) as bm,
                patch.object(Reranker, "rerank", autospec=True, side_effect=Reranker.rerank) as rerank,
                patch.object(article_refs, "missing", wraps=article_refs.missing) as missing,
            ):
                [hit] = search.query(question, pack_ids=["p"], limit=10)
            assert hit.text == TEXT and hit.provenance["source_id"] == "law"
            assert vector.question == bm.call_args.args[0] == question
            assert rerank.call_args.args[1] == missing.call_args.args[0] == question
        finally:
            search.shutdown_bm25()


def test_names_joined_by_the_letter_are_read_as_two_names(store):
    """찾는 낱말, 없는 이름, 흔한 이름, 뒤에 더하는 드문 이름이 모두 같은 질문을 읽는다."""
    words = "창고 이송 벨트가 때문에 멈추면 담당자는 점검표에 기록하고 전원과 안전문을 순서대로 다시".split()
    rows = {f"f{i}": f"구름 사료 {i}번 봉투를 햇볕에 말린다" for i in range(150)}
    rows |= {f"near{i}": " ".join(words[(i + k * 5) % 12] for k in range(5)) + f" 안내 {i}" for i in range(80)}
    rows["right"] = "KT4417 표시는 장력이 풀린 것이다. 나사를 두 바퀴 조인다."

    def add(rows):
        for sid, text in rows.items():
            store.upsert_source(sid, text, {"pack_id": "p"})

    def ask(separator):
        hits = store.keyword_search(f"KT4417{separator}KT4418 " + " ".join(words), pack_ids=["p"], limit=10)
        return list(hits), list(hits.more), hits.absent_names, hits.common_names

    add(rows)
    hits, more, absent, common = ask(" ")
    assert len(hits) == 10 and [(h["source_id"], h[SURE_NAMES]) for h in more] == [("right", ("kt4417",))]
    assert (absent, common) == ({"kt4418"}, frozenset())
    assert ask(DOT) == (hits, more, absent, common)
    add({f"common{i}": f"KT4417 안내 {i}" for i in range(11)})
    assert ask(DOT) == ask(" ") and ask(DOT)[3] == {"kt4417"}


def test_only_the_letter_is_split(store):
    text = "한\u119e글, 보급\u00b7촉진  가_나"
    assert (sfts.index_text(TEXT), sfts.index_text(text)) == (INDEXED, text)
    assert question_words(TEXT)[0].token == f"시장{DOT}군수는"
    store.upsert_source("law", text, {"pack_id": "p"})
    assert _indexed(store._conn) == text
    before = store.keyword_search("촉진", pack_ids=["p"])
    assert before and _cli(apply=True)["refreshed"] == 0
    assert store.keyword_search("촉진", pack_ids=["p"]) == before


def test_write_metadata_and_first_index_agree(store):
    text = TEXT + DOT * 2 + "\u119e"
    expected = INDEXED + "  \u119e"
    store.upsert_source("law", text, {"pack_id": "p"})
    assert _indexed(store._conn) == expected
    store.rewrite_source_metadata("law", {"pack_id": "q"}, store.read_source_state_exact("law"))
    assert _indexed(store._conn) == expected
    store._conn.execute("DELETE FROM doc_sources_fts")
    store._conn.commit()
    with closing(LocalSQLDocStore(store._db_path)) as reopened:
        assert _indexed(reopened._conn) == expected
        assert reopened.read_source_state_exact("law").text == text


def _evidence(docs, pack):
    from opencrab.mcp import tools

    proof, metadata = _source_provenance(docs, "law", TEXT, permitted_packs=[pack])
    with patch.object(tools, "_get_context", return_value={"docs": docs}), \
            patch.object(tools, "_current_read_scope", return_value={pack}):
        part = tools.ontology_get_source_range({"version": "1", **proof}, 0, len(TEXT.encode()))
    assert part["text"] == TEXT
    return proof, metadata, part, docs.read_source_state_exact("law")


def _refresh(docs, pack):
    conn = docs._conn
    _old(conn)
    before = _evidence(docs, pack)
    seq = changes.position(conn).seq
    assert not docs.keyword_search("촉진", pack_ids=[pack])
    counts = docs._fts_scope_cache.counts
    builds, repairs = counts["builds"], counts["repairs"]
    with patch.object(locking, "write_lock", side_effect=AssertionError):
        plan = _cli()
    assert plan["dry_run"] and plan["pending"] == 1
    assert _indexed(conn) == TEXT and changes.position(conn).seq == seq
    out = _cli(apply=True)
    assert not out["dry_run"] and (out["refreshed"], out["pending"]) == (1, 0)
    assert _indexed(conn) == INDEXED
    assert [r[0] for r in conn.execute("SELECT source_id FROM doc_source_changes WHERE seq>?", (seq,))] == ["law"]
    with patch.object(rank, "_all_rows", side_effect=AssertionError):
        [hit] = docs.keyword_search("촉진", pack_ids=[pack])
    assert hit["text"] == TEXT and _evidence(docs, pack) == before
    assert (counts["builds"], counts["repairs"]) == (builds, repairs + 1)
    assert _cli(apply=True)["refreshed"] == 0
    assert changes.position(conn).seq == seq + 1


def test_refresh_repairs_the_cached_map(store):
    store.upsert_source("law", TEXT, {"pack_id": "p", "source_ref": "garden"})
    store.upsert_source("other", "다른 글", {"pack_id": "p"})
    store._conn.execute("CREATE TRIGGER no_update BEFORE UPDATE ON doc_sources "
                        "BEGIN SELECT RAISE(ABORT, 'unexpected source update'); END")
    _refresh(store, "p")


def test_unlogged_token_change_forces_a_full_map(store):
    """다른 원문만 기록에 남으면 토큰 합으로 빠진 변경을 알아낸다."""
    store.upsert_source("law", TEXT, {"pack_id": "p"})
    assert store.keyword_search("촉진", pack_ids=["p"])
    counts = store._fts_scope_cache.counts
    builds = counts["builds"]
    _old(store._conn)
    store.upsert_source("other", "다른 글", {"pack_id": "p"})
    assert not store.keyword_search("촉진", pack_ids=["p"])
    assert counts["builds"] == builds + 1


def test_single_protected_writes_and_refresh(single):
    built, settings = single
    stores = _make_four(settings)
    graph, docs, vec, _ = stores
    try:
        shared = docs.shared_file
        pack = built.pack_id
        with shared.unit_of_work():
            shared.require_write_layout(node_indexes=True, docs=docs, graph=graph, vec=vec)
            shared.validate_pack_writes({pack: shared.pack_incarnation(pack)})
            docs.upsert_source("law", TEXT, {"pack_id": pack})
            assert _indexed(docs._conn) == INDEXED
            docs.rewrite_source_metadata("law", {"pack_id": pack, "source_ref": "garden"},
                                         docs.read_source_state_exact("law"))
            assert _indexed(docs._conn) == INDEXED
        vectors = vec.export_pack_vectors(pack)
        with patch.object(sfts, "delete_protected", wraps=sfts.delete_protected) as delete, \
                patch.object(sfts, "insert_protected", wraps=sfts.insert_protected) as insert:
            _refresh(docs, pack)
        assert delete.call_count == insert.call_count == 1
        assert guard.load(docs._conn, sfts.FTS) is not None
        assert vectors and vec.export_pack_vectors(pack) == vectors
        _old(docs._conn)
        with patch.object(sfts, "insert_protected", side_effect=RuntimeError("중단")):
            assert _cli(apply=True, code=1) == {"dry_run": False, "refreshed": 0, "error": "중단"}
        assert _indexed(docs._conn) == TEXT
        docs._conn.execute("INSERT INTO doc_sources_fts VALUES ('law', ?)", (INDEXED,))
        docs._conn.commit()
        out = _cli(apply=True, code=3)
        assert out["refreshed"] == out["after"]["duplicate_source_ids"] == 1
    finally:
        _close_all(stores)


def test_refresh_skips_orphans_and_missing_log(store):
    store.upsert_source("law", "최신 원문", {"pack_id": "p"})
    conn = store._conn
    _old(conn)
    for name in changes.TRIGGERS:
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("DROP TABLE doc_source_changes")
    conn.execute("INSERT INTO doc_sources_fts VALUES ('gone', ?)", (TEXT,))
    conn.commit()
    assert _cli()["pending"] == 1
    out = _cli(apply=True, code=3)
    assert (out["refreshed"], out["pending"]) == (1, 0)
    assert _indexed(conn) == "최신 원문" and _indexed(conn, "gone") == TEXT
    assert not conn.execute("PRAGMA table_info(doc_source_changes)").fetchall()


def test_refresh_leaves_a_clean_duplicate_alone(store):
    store.upsert_source("law", TEXT, {"pack_id": "p"})
    conn = store._conn
    conn.execute("INSERT INTO doc_sources_fts VALUES ('law', ?)", (TEXT,))
    conn.commit()
    assert _cli()["pending"] == 1
    out = _cli(apply=True, code=3)
    assert (out["pending"], out["refreshed"], out["after"]["duplicate_source_ids"]) == (0, 1, 1)
    assert [r[0] for r in conn.execute("SELECT text FROM doc_sources_fts")] == [INDEXED, INDEXED]


def test_refresh_reports_a_failed_final_check(store):
    store.upsert_source("law", TEXT, {"pack_id": "p"})
    _old(store._conn)
    with patch.object(sfts, "report", side_effect=RuntimeError("검사 실패")):
        assert _cli(apply=True, code=3)["refreshed"] == 1
    assert _indexed(store._conn) == INDEXED
    store._conn.execute("DROP TABLE doc_sources_fts")
    assert "error" in _cli(apply=True, code=3)


def test_refresh_does_not_create_a_missing_lookup_index(store):
    store.upsert_source("law", TEXT, {"pack_id": "p"})
    _old(store._conn)
    store._conn.execute(f"DROP INDEX {sfts.INDEX}")
    assert _cli()["pending"] == 1
    assert "error" in _cli(apply=True, code=3)
    assert _indexed(store._conn) == TEXT
    assert not sfts.report(store._conn)["index_present"]


def _before_the_lock(*actions):
    """새 명령이 묶음마다 쓰기 잠금을 기다리는 동안 ``actions``를 차례로 하나씩 한다."""
    real, waiting = locking.write_lock, [*actions]

    @contextmanager
    def lock(*args, **kwargs):
        if kwargs.get("purpose") == "packs source-fts-refresh" and waiting:
            waiting.pop(0)()
        with real(*args, **kwargs):
            yield

    return patch.object(locking, "write_lock", lock)


def test_refresh_leaves_a_row_that_was_written_during_the_wait(store):
    """마지막 행을 다시 쓰면 같은 rowid를 다시 쓴다. id만 보면 이미 고친 행을 또 고쳤다고 센다."""
    store.upsert_source("law", TEXT, {"pack_id": "p"})
    _old(store._conn)
    [(rowid,)] = store._conn.execute("SELECT rowid FROM doc_sources_fts")
    seq = changes.position(store._conn).seq
    with _before_the_lock(lambda: store.upsert_source("law", TEXT, {"pack_id": "p"})):
        out = _cli(apply=True)
    assert (out["refreshed"], out["pending"]) == (0, 0) and _indexed(store._conn) == INDEXED
    assert [r[0] for r in store._conn.execute("SELECT rowid FROM doc_sources_fts")] == [rowid]
    assert changes.position(store._conn).seq == seq + 1


def test_refresh_stops_when_the_folder_becomes_a_single_root(store, tmp_path, monkeypatch):
    """첫 묶음 뒤에는 저장소가 이미 열려 있으므로 묶음마다 폴더를 다시 본다."""
    monkeypatch.setattr(sfts, "REFRESH_BATCH", 1)
    for sid in ("a", "b"):
        store.upsert_source(sid, TEXT, {"pack_id": "p"})
        _old(store._conn, sid)
    with _before_the_lock(lambda: None, (tmp_path / "ledger.json").touch):
        assert _cli(apply=True, code=1)["refreshed"] == 1
    assert [_indexed(store._conn, sid) for sid in "ab"] == [INDEXED, TEXT]


@pytest.mark.parametrize("rows,rests", [(4, 2), (5, 2), (1, 0)])
def test_other_writers_get_the_lock_between_the_batches(store, monkeypatch, rows, rests):
    """기다리는 쓰기는 0.1초마다 다시 시도한다. 그보다 오래, 잠금 밖에서 쉬어야 차례가 온다."""
    monkeypatch.setattr(sfts, "REFRESH_BATCH", 2)
    for i in range(rows):
        store.upsert_source(f"r{i}", TEXT, {"pack_id": "p"})
        _old(store._conn, f"r{i}")
    rested = []
    with patch.object(sfts.time, "sleep", lambda seconds: rested.append((seconds, locking.held_write_lock_dir()))):
        assert _cli(apply=True)["refreshed"] == rows
    assert [row for row in rested if row[0] == PAUSE] == [(PAUSE, None)] * rests
    assert PAUSE > locking.LOCK_POLL_SECONDS


def test_opening_without_create_does_not_make_a_file(tmp_path):
    with pytest.raises(ValueError, match="existing SQLite file"):
        LocalSQLDocStore(str(tmp_path / "none.db"), create=False)
    assert not any(tmp_path.iterdir())


@pytest.mark.parametrize("error", [sqlite3.OperationalError("중단"), KeyboardInterrupt()])
def test_refresh_commits_batches_and_rechecks_after_lock(store, monkeypatch, error):
    """첫 묶음은 남는다. 사이에 다른 쓰기가 고친 행은 다시 쓰지 않는다."""
    monkeypatch.setattr(sfts, "REFRESH_BATCH", 1)
    for sid in ("a", "b", "c"):
        store.upsert_source(sid, TEXT, {"pack_id": "p"})
        _old(store._conn, sid)
    seq = changes.position(store._conn).seq
    real_lock = locking.write_lock
    calls = 0

    @contextmanager
    def between(*args, **kwargs):
        nonlocal calls
        if kwargs.get("purpose") == "packs source-fts-refresh":
            assert locking.held_write_lock_dir() is None
            calls += 1
            if calls == 2:
                assert _indexed(store._conn, "a") == INDEXED
                with real_lock():
                    store.upsert_source("b", "다시 쓴 글", {"pack_id": "p"})
        with real_lock(*args, **kwargs):
            yield

    def fail(conn, ids, **kwargs):
        assert conn.in_transaction and locking.held_write_lock_dir()
        n = original(conn, ids, **kwargs)
        if calls > 1 and n:
            raise error
        return n

    original = sfts.refresh_batch
    with patch.object(locking, "write_lock", between), patch.object(sfts, "refresh_batch", fail):
        out = _cli(apply=True, code=1)
    assert out == {"dry_run": False, "refreshed": 1, "error": str(error) or "KeyboardInterrupt"}
    assert [_indexed(store._conn, sid) for sid in "abc"] == [INDEXED, "다시 쓴 글", TEXT]
    assert changes.position(store._conn).seq == seq + 2
    assert _cli()["pending"] == _cli(apply=True)["refreshed"] == 1
    assert _indexed(store._conn, "c") == INDEXED
    assert _cli(apply=True)["refreshed"] == 0
