"""#777, #918: 저장된 정결 인증이 정확 조회와 같은 결과를 내고 쓰기마다 어휘 전체를 읽지 않는다."""

from __future__ import annotations

import contextlib
import re
import sqlite3
import threading

import pytest

from opencrab.stores import _fts_rowid_guard as guard
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores import _source_fts_sqlite as sfts
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

_VOCAB_READ = re.compile(
    rf"FROM\s+(?:main\.|temp\.)?(?:{nbm.VINST}|{sfts._PROTECTED_VOCAB}\w*)\b", re.IGNORECASE
)
_LONG_TEXT = " ".join(f"w{index}" for index in range(140))


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    shared = SharedSqliteFile(str(tmp_path / "guard.db"))
    docs = LocalSQLDocStore(shared.db_path, shared=shared)
    conn = shared.connection()
    conn.execute("CREATE TABLE packs (pack_id TEXT PRIMARY KEY, incarnation TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE pack_delete_operations (operation_id TEXT, pack_id TEXT, incarnation TEXT, state TEXT)"
    )
    conn.execute("INSERT INTO packs VALUES ('p', 'first')")
    conn.commit()
    assert docs.supports_keyword and docs.supports_node_bm25
    yield docs, shared, conn
    docs.close()


@contextlib.contextmanager
def _unit(shared):
    with shared.unit_of_work() as conn:
        shared.validate_pack_writes({"p": "first"})
        shared._uow.requested_pack = "p"
        yield conn


@contextlib.contextmanager
def _trace(conn):
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        yield statements
    finally:
        conn.set_trace_callback(None)


def _vocab_reads(statements):
    return [sql for sql in statements if _VOCAB_READ.search(sql)]


def _node(docs, node_id, text):
    docs.upsert_node_doc("s", "Document", node_id, {"pack_id": "p", "text": text})


def _drain(docs, shared):
    """판정 없는 경로로 대기 키를 모두 색인한다."""
    with _unit(shared) as conn:
        while nbm.drain(conn, docs._row_to_node, 100):
            pass
        assert nbm.pending_count(conn) == 0


def _scan(conn, fts):
    if fts == nbm.FTS:
        return guard.scan_rowids(conn, f"main.{nbm.VINST}", f"main.{nbm.FTS}_docsize")
    vocab = sfts.require_protection_vocab(conn, create=True)
    return guard.scan_rowids(conn, vocab, f"main.{sfts.FTS}_docsize", f"main.{sfts.CONTENT}")


def _assert_certificates_hold(conn):
    """유효한 인증은 색인을 다시 읽은 결과를 덮는다. 유효한 인증의 색인 이름을 돌려준다."""
    valid = []
    for fts in (nbm.FTS, sfts.FTS):
        certificate = guard.load(conn, fts)
        if certificate is None:
            continue
        dirty, high = _scan(conn, fts)
        assert dirty <= certificate.dirty and high <= certificate.high, fts
        valid.append(fts)
    return valid


def _fts_state(conn):
    vocab = sfts.require_protection_vocab(conn, create=True)
    queries = {
        "docs": f"SELECT doc_key, space, node_id, pack_id, dl FROM main.{nbm.DOCS}",
        "stats": f"SELECT doc_count, total_len FROM main.{nbm.STATS}",
        "node_docsize": f"SELECT id, sz FROM main.{nbm.FTS}_docsize",
        "node_vocab": f"SELECT term, doc, col, offset FROM main.{nbm.VINST}",
        "nodes": "SELECT space, node_id FROM main.doc_nodes",
        "sources": "SELECT source_id, text FROM main.doc_sources",
        "source_content": f"SELECT id, c0, c1 FROM main.{sfts.CONTENT}",
        "source_docsize": f"SELECT id, sz FROM main.{sfts.FTS}_docsize",
        "source_vocab": f"SELECT term, doc, col, offset FROM {vocab}",
    }
    return {name: sorted(tuple(row) for row in conn.execute(sql)) for name, sql in queries.items()}


def _warm(docs, shared):
    with _unit(shared):
        _node(docs, "warm", "warm node")
        docs.upsert_source("warm-source", "warm source", {"pack_id": "p"})


def _write_all(docs, shared, tag):
    """새 노드와 청크, 기존 노드와 청크 갱신을 한 단위씩 쓴다."""
    with _unit(shared):
        _node(docs, f"created-{tag}", "fresh node")
        docs.upsert_source(f"created-source-{tag}", "fresh source", {"pack_id": "p"})
    with _unit(shared):
        _node(docs, "warm", f"updated node {tag}")
        docs.upsert_source("warm-source", f"updated source {tag}", {"pack_id": "p"})


def _other_thread(work):
    errors = []

    def run():
        try:
            work()
        except BaseException as exc:  # noqa: BLE001 -- 스레드 오류를 본문에서 올린다.
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    if errors:
        raise errors[0]


@pytest.mark.parametrize("before", [
    "same_connection", "other_thread", "unrelated_commit", "unit_rollback", "index_savepoint_rollback",
    "joined_rollback", "drain", "tracked_source_delete",
])
def test_certificate_is_reused_without_a_vocab_scan(store, monkeypatch, before):
    docs, shared, conn = store
    _warm(docs, shared)
    if before == "unrelated_commit":
        other = sqlite3.connect(shared.db_path)
        other.execute("UPDATE packs SET incarnation='first'")
        other.commit()
        other.close()
    elif before == "unit_rollback":
        with pytest.raises(ValueError):
            with _unit(shared):
                _node(docs, "lost", "rolled back")
                docs.upsert_source("lost-source", "rolled back", {"pack_id": "p"})
                raise ValueError("body failure")
    elif before == "index_savepoint_rollback":
        with _unit(shared):
            _fail_once(monkeypatch, nbm, "node_terms")
            _node(docs, "indexless", "savepoint rolls back")
    elif before == "joined_rollback":
        with _unit(shared):
            with pytest.raises(ValueError):
                with shared.joined_tx():
                    _node(docs, "lost", "rolled back")
                    raise ValueError("joined failure")
    elif before == "drain":
        conn.execute(
            "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
            "VALUES ('s', 'late', 'Document', '{\"pack_id\": \"p\", \"text\": \"gamma\"}', 'now')"
        )
        conn.commit()
        _drain(docs, shared)
    elif before == "tracked_source_delete":
        sfts.delete_tracked(conn, "warm-source")
        conn.execute("DELETE FROM doc_sources WHERE source_id='warm-source'")
        conn.execute("DELETE FROM doc_source_integrity WHERE source_id='warm-source'")
        conn.commit()

    seen = []

    def work():
        current = shared.connection()
        with _trace(current) as statements:
            _write_all(docs, shared, "x")
        seen.extend(_vocab_reads(statements))

    if before == "other_thread":
        _other_thread(work)
    else:
        work()
    assert seen == []
    assert _assert_certificates_hold(conn) == [nbm.FTS, sfts.FTS]
    assert conn.execute(f"SELECT count(*) FROM {sfts.CONTENT} WHERE c0 LIKE '%source%'").fetchone()[0] == 2


@pytest.mark.parametrize("copied", [False, True], ids=["reopen", "backup_copy"])
def test_certificate_after_reopen_or_backup_copy(store, tmp_path, copied):
    docs, shared, conn = store
    _warm(docs, shared)
    path = shared.db_path
    if copied:
        path = str(tmp_path / "copy.db")
        with contextlib.closing(sqlite3.connect(path)) as target:
            conn.backup(target)
    docs.close()
    again = SharedSqliteFile(path)
    reopened = LocalSQLDocStore(path, shared=again)
    try:
        with _trace(again.connection()) as statements:
            _write_all(reopened, again, "x")
        if not copied:
            assert _vocab_reads(statements) == []
        assert _assert_certificates_hold(again.connection()) == [nbm.FTS, sfts.FTS]
    finally:
        reopened.close()


def test_many_writes_keep_the_certificate_through_automerge(store):
    docs, shared, conn = store
    _warm(docs, shared)
    with _trace(conn) as statements:
        for index in range(120):
            with _unit(shared):
                _node(docs, f"n{index % 40}", f"{_LONG_TEXT} v{index}")
                docs.upsert_source(f"src{index % 40}", f"{_LONG_TEXT} v{index}", {"pack_id": "p"})
    assert _vocab_reads(statements) == []
    assert _assert_certificates_hold(conn) == [nbm.FTS, sfts.FTS]
    # 인증 행이 있어도 FTS5 자신의 검사와 병합 명령이 그대로 동작한다.
    for command in ("integrity-check", "optimize", "integrity-check"):
        for fts in (nbm.FTS, sfts.FTS):
            conn.execute(f"INSERT INTO {fts}({fts}) VALUES (?)", (command,))
    conn.commit()
    with _unit(shared):
        _node(docs, "after", "after optimize")
        docs.upsert_source("after", "after optimize", {"pack_id": "p"})
    assert _assert_certificates_hold(conn) == [nbm.FTS, sfts.FTS]


def test_deleted_place_is_not_given_to_a_new_document(store):
    """덮개 행만 지운 고아는 표식을 바꾸지 않는다. 새 문서는 그 자리를 받지 않는다."""
    docs, shared, conn = store
    _warm(docs, shared)
    with _unit(shared):
        _node(docs, "top", "topword")
        docs.upsert_source("top-source", "topword", {"pack_id": "p"})
    node_key = conn.execute(f"SELECT doc_key FROM {nbm.DOCS} WHERE node_id='top'").fetchone()[0]
    source_id = conn.execute(f"SELECT id FROM {sfts.CONTENT} WHERE c0='top-source'").fetchone()[0]
    other = sqlite3.connect(shared.db_path)
    other.execute(f"DELETE FROM {nbm.DOCS} WHERE doc_key=?", (node_key,))
    other.execute(f"DELETE FROM {nbm.FTS}_docsize WHERE id=?", (node_key,))
    other.execute(f"DELETE FROM {sfts.CONTENT} WHERE id=?", (source_id,))
    other.execute(f"DELETE FROM {sfts.FTS}_docsize WHERE id=?", (source_id,))
    other.commit()
    other.close()
    with _trace(conn) as statements:
        with _unit(shared):
            _node(docs, "created", "fresh node")
            docs.upsert_source("created-source", "fresh source", {"pack_id": "p"})
    assert _vocab_reads(statements) == []
    assert conn.execute(f"SELECT doc_key FROM {nbm.DOCS} WHERE node_id='created'").fetchone()[0] != node_key
    assert conn.execute(f"SELECT id FROM {sfts.CONTENT} WHERE c0='created-source'").fetchone()[0] != source_id
    vocab = sfts.require_protection_vocab(conn, create=True)
    for table, rowid in ((nbm.VINST, node_key), (vocab, source_id)):
        assert [row[0] for row in conn.execute(f"SELECT doc FROM {table} WHERE term='topword'")] == [rowid]


def test_node_write_at_the_integer_bound(store):
    """가장 큰 rowid가 이미 쓰였으면 옮길 자리가 없다. 받은 자리를 정확 조회로 확인한다."""
    docs, shared, conn = store
    conn.execute(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES ({guard.MAX_ROWID}, 'boundary')")
    conn.commit()
    with _unit(shared):
        _node(docs, "created", "fresh node")
        _node(docs, "created", "fresh node again")
    assert conn.execute(f"SELECT doc_key FROM {nbm.DOCS}").fetchone()[0] == 1
    assert guard.load(conn, nbm.FTS) is not None
    _assert_certificates_hold(conn)


def _sequence(docs, shared, conn):
    """같은 쓰기 열을 돌리고 단계마다 결과와 색인 상태를 모은다."""

    def raw(*statements):
        for sql in statements:
            conn.execute(sql)
        conn.commit()

    def next_node_key():
        return conn.execute(f"SELECT coalesce(max(doc_key), 0) + 1 FROM {nbm.DOCS}").fetchone()[0]

    def next_source_rowid():
        return max(
            conn.execute(f"SELECT coalesce(max(id), 0) FROM {sfts.CONTENT}").fetchone()[0],
            conn.execute(f"SELECT coalesce(max(id), 0) FROM {sfts.FTS}_docsize").fetchone()[0],
        ) + 1

    def node_key(node_id):
        return conn.execute(f"SELECT doc_key FROM {nbm.DOCS} WHERE node_id=?", (node_id,)).fetchone()[0]

    def unit_create_many():
        with _unit(shared):
            _node(docs, "a", "alpha beta")
            _node(docs, "b", _LONG_TEXT)
            _node(docs, "c", "gamma")
            docs.upsert_source("s1", "first source", {"pack_id": "p"})
            docs.upsert_source("s2", _LONG_TEXT, {"pack_id": "p"})

    def unit_double_update():
        with _unit(shared):
            _node(docs, "a", "alpha two")
            _node(docs, "a", "alpha three " + _LONG_TEXT)
            docs.upsert_source("s1", "first again", {"pack_id": "p"})
            docs.upsert_source("s1", "first third", {"pack_id": "p"})

    def unit_rowid_reuse():
        with _unit(shared):
            assert docs.delete_node_doc("s", "c") is True
            _node(docs, "d", "delta")
            docs.delete_sources_with_state(["s2"])
            docs.upsert_source("s3", "third source", {"pack_id": "p"})

    def node_vocab_residue_at_next():
        key = next_node_key()
        raw(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES ({key}, 'orphanword')",
            f"DELETE FROM {nbm.FTS}_docsize WHERE id={key}")

    def unit_node_create():
        with _unit(shared):
            _node(docs, "e", "epsilon")

    def overlap_same_words():
        raw(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES ({node_key('d')}, 'delta')")

    def overlap_other_words():
        raw(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES ({node_key('b')}, 'other words')")

    def unit_update_d():
        with _unit(shared):
            _node(docs, "d", "delta new")

    def unit_update_b():
        with _unit(shared):
            _node(docs, "b", "beta new")

    def source_vocab_residue_at_next():
        rowid = next_source_rowid()
        raw(f"INSERT INTO {sfts.FTS}(rowid, source_id, text) VALUES ({rowid}, 'foreign', 'foreignword')",
            f"DELETE FROM {sfts.CONTENT} WHERE id={rowid}",
            f"DELETE FROM {sfts.FTS}_docsize WHERE id={rowid}")

    def unit_source_create():
        with _unit(shared):
            docs.upsert_source("s4", "fourth source", {"pack_id": "p"})

    def source_content_without_docsize():
        rowid = conn.execute(f"SELECT id FROM {sfts.CONTENT} WHERE c0='s1'").fetchone()[0]
        raw(f"DELETE FROM {sfts.FTS}_docsize WHERE id={rowid}")

    def unit_source_update():
        with _unit(shared):
            docs.upsert_source("s1", "first fourth", {"pack_id": "p"})

    steps = [
        unit_create_many, unit_double_update, unit_rowid_reuse, overlap_same_words, unit_update_d,
        overlap_other_words, unit_update_b, source_vocab_residue_at_next, unit_source_create,
        source_content_without_docsize, unit_source_update, unit_double_update,
        node_vocab_residue_at_next, unit_node_create,
    ]
    results = []
    for step in steps:
        try:
            step()
            outcome = "ok"
        except Exception as exc:  # noqa: BLE001 -- 두 설정의 결과를 같은 꼴로 비교한다.
            outcome = type(exc).__name__
        results.append((step.__name__, outcome, _fts_state(conn)))
    return results


def _force_exact(monkeypatch):
    """인증의 답을 버리고 모든 확인을 정확 조회로 돌린다."""
    node_check, source_check = nbm._require_empty_rowid, sfts._rowid_occupied
    monkeypatch.setattr(nbm, "_require_empty_rowid",
                        lambda conn, rowid, *, proven: node_check(conn, rowid, proven=False))
    monkeypatch.setattr(sfts, "_rowid_occupied",
                        lambda conn, vocab, rowid, *, proven: source_check(conn, vocab, rowid, proven=False))


def test_certificate_matches_exact_check(tmp_path, monkeypatch):
    runs, reads = {}, {}
    for name in ("certificate", "exact"):
        if name == "exact":
            _force_exact(monkeypatch)
        monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path / name))
        shared = SharedSqliteFile(str(tmp_path / f"{name}.db"))
        docs = LocalSQLDocStore(shared.db_path, shared=shared)
        conn = shared.connection()
        conn.execute("CREATE TABLE packs (pack_id TEXT PRIMARY KEY, incarnation TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE pack_delete_operations (operation_id TEXT, pack_id TEXT, incarnation TEXT, state TEXT)"
        )
        conn.execute("INSERT INTO packs VALUES ('p', 'first')")
        conn.commit()
        with _trace(conn) as statements:
            runs[name] = _sequence(docs, shared, conn)
        reads[name] = len([sql for sql in statements if "WHERE doc=" in sql])
        _assert_certificates_hold(conn)
        docs.close()
    assert runs["certificate"] == runs["exact"]
    outcomes = {step: outcome for step, outcome, _ in runs["exact"]}
    assert outcomes["unit_create_many"] == outcomes["unit_rowid_reuse"] == "ok"
    assert outcomes["unit_source_create"] == outcomes["unit_source_update"] == "ok"
    assert outcomes["unit_update_b"] == outcomes["unit_node_create"] == "DerivedRowProtectionError"
    assert reads["certificate"] < reads["exact"]


@pytest.mark.parametrize("event", ["same_connection", "other_connection", "node_vocab_drop", "source_vocab_drop"])
def test_certificate_invalidation_events(store, event):
    docs, shared, conn = store
    _warm(docs, shared)
    if event in ("same_connection", "other_connection"):
        key = conn.execute(f"SELECT max(doc_key) + 1 FROM {nbm.DOCS}").fetchone()[0]
        writer = conn if event == "same_connection" else sqlite3.connect(shared.db_path)
        writer.execute(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES ({key}, 'orphanword')")
        writer.execute(f"DELETE FROM {nbm.FTS}_docsize WHERE id={key}")
        writer.commit()
        if writer is not conn:
            writer.close()
        assert guard.load(conn, nbm.FTS) is None
        conn.rollback()
        with pytest.raises(sfts.DerivedRowProtectionError):
            with _unit(shared):
                _node(docs, "created", "fresh node")
        return
    if event == "node_vocab_drop":
        conn.execute(f"DROP TABLE {nbm.VINST}")
        with pytest.raises(sfts.DerivedRowProtectionError):
            with _unit(shared):
                _node(docs, "created", "fresh node")
        return
    conn.execute(f"DROP TABLE {sfts.require_protection_vocab(conn)}")
    with _unit(shared):
        docs.upsert_source("created-source", "fresh source", {"pack_id": "p"})
    assert conn.execute(f"SELECT count(*) FROM {sfts.CONTENT}").fetchone()[0] == 2


def test_pending_fts_write_in_the_same_transaction_invalidates(store):
    """flush 전의 직접 FTS 쓰기도 다음 판정 전에 표식에 드러난다."""
    docs, shared, conn = store
    _warm(docs, shared)
    key = conn.execute(f"SELECT max(doc_key) + 1 FROM {nbm.DOCS}").fetchone()[0]
    with pytest.raises(sfts.DerivedRowProtectionError):
        with _unit(shared):
            conn.execute(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES ({key}, 'orphanword')")
            conn.execute(f"DELETE FROM {nbm.FTS}_docsize WHERE id={key}")
            _node(docs, "created", "fresh node")


def _marks(conn, fts):
    return conn.execute(f"SELECT id, block FROM {fts}_data WHERE id IN (1, 10) ORDER BY id").fetchall()


def test_external_delete_all_with_equal_records_drops_the_node_certificate(store):
    """초기화 뒤 같은 구조와 평균 레코드가 나와도 옛 인증을 쓰지 않는다."""
    docs, shared, conn = store
    with _unit(shared):
        _node(docs, "one", "alpha")
    with _unit(shared):
        _node(docs, "two", "alpha")
    assert guard.load(conn, nbm.FTS) is not None
    before = [tuple(row) for row in _marks(conn, nbm.FTS)]
    texts = dict(conn.execute(f"SELECT doc, group_concat(term, ' ') FROM {nbm.VINST} GROUP BY doc"))
    other = sqlite3.connect(shared.db_path)
    other.execute(f"INSERT INTO {nbm.FTS}({nbm.FTS}) VALUES ('delete-all')")
    other.commit()
    # 두 문서를 모두 2번 자리에 넣는다. 1번 문서의 단어가 2번에 겹쳐 남는다.
    for text in (texts[1].replace("one", "0ne"), texts[2]):
        other.execute(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES (2, ?)", (text,))
        other.commit()
    other.close()
    assert [tuple(row) for row in _marks(conn, nbm.FTS)] == before
    assert guard.load(conn, nbm.FTS) is None
    conn.rollback()
    with pytest.raises(sfts.DerivedRowProtectionError):
        with _unit(shared):
            _node(docs, "two", "beta")


def test_external_rebuild_with_equal_records_drops_the_source_certificate(store):
    docs, shared, conn = store
    with _unit(shared):
        docs.upsert_source("s1", "aaa", {"pack_id": "p"})
    assert guard.load(conn, sfts.FTS) is not None
    before = [tuple(row) for row in _marks(conn, sfts.FTS)]
    other = sqlite3.connect(shared.db_path)
    other.execute(f"UPDATE {sfts.CONTENT} SET id=2, c1='bbb' WHERE id=1")
    other.execute(f"INSERT INTO {sfts.FTS}({sfts.FTS}) VALUES ('rebuild')")
    other.commit()
    other.execute(f"DELETE FROM {sfts.CONTENT} WHERE id=2")
    other.execute(f"DELETE FROM {sfts.FTS}_docsize WHERE id=2")
    other.commit()
    other.close()
    assert [tuple(row) for row in _marks(conn, sfts.FTS)] == before
    assert guard.load(conn, sfts.FTS) is None
    conn.rollback()
    with _unit(shared):
        docs.upsert_source("s2", "ccc", {"pack_id": "p"})
    placed = conn.execute(f"SELECT id FROM {sfts.CONTENT} WHERE c0='s2'").fetchone()[0]
    vocab = sfts.require_protection_vocab(conn, create=True)
    assert [row[0] for row in conn.execute(f"SELECT doc FROM {vocab} WHERE term='bbb'")] == [2] != [placed]


@pytest.mark.parametrize("row", ["_MARK_ID", "_DIRTY_ID"])
def test_unreadable_certificate_is_made_again(store, row):
    docs, shared, conn = store
    row_id = getattr(guard, row)
    _warm(docs, shared)
    for fts in (nbm.FTS, sfts.FTS):
        conn.execute(f"UPDATE {fts}_data SET block=x'00ff' WHERE id=?", (row_id,))
    conn.commit()
    assert guard.load(conn, nbm.FTS) is None and guard.load(conn, sfts.FTS) is None
    conn.rollback()
    _write_all(docs, shared, "x")
    assert _assert_certificates_hold(conn) == [nbm.FTS, sfts.FTS]


def test_drain_does_not_overlap_an_unmapped_indexed_rowid(store):
    """매핑 없이 색인에만 있는 정상 행의 자리에 판정 없는 재색인이 문서를 겹쳐 넣지 않는다."""
    docs, shared, conn = store
    _warm(docs, shared)
    key = conn.execute(f"SELECT max(doc_key) + 1 FROM {nbm.DOCS}").fetchone()[0]
    conn.execute(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES ({key}, 'alpha')")
    conn.commit()
    with _unit(shared):
        _node(docs, "warm", "makes the certificate again")
    conn.execute(
        "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
        "VALUES ('s', 'late', 'Document', '{\"pack_id\": \"p\", \"text\": \"gamma\"}', 'now')"
    )
    conn.commit()
    _drain(docs, shared)
    assert nbm.FTS in _assert_certificates_hold(conn)
    assert guard.load(conn, nbm.FTS).dirty == frozenset()
    placed = conn.execute(f"SELECT doc_key FROM {nbm.DOCS} WHERE node_id='late'").fetchone()[0]
    assert placed != key
    assert [row[0] for row in conn.execute(f"SELECT doc FROM {nbm.VINST} WHERE term='gamma'")] == [placed]


def test_drain_onto_a_dirty_rowid_keeps_it_dirty(store):
    docs, shared, conn = store
    _warm(docs, shared)
    key = conn.execute(f"SELECT max(doc_key) + 1 FROM {nbm.DOCS}").fetchone()[0]
    conn.execute(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES ({key}, 'orphanword')")
    conn.execute(f"DELETE FROM {nbm.FTS}_docsize WHERE id={key}")
    conn.commit()
    guard.acquire(conn, nbm.FTS, f"main.{nbm.VINST}")
    conn.execute(
        "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
        "VALUES ('s', 'late', 'Document', '{\"pack_id\": \"p\", \"text\": \"gamma\"}', 'now')"
    )
    conn.commit()
    _drain(docs, shared)
    assert guard.load(conn, nbm.FTS).dirty == {key}
    assert conn.execute(f"SELECT doc_key FROM {nbm.DOCS} WHERE node_id='late'").fetchone()[0] != key
    conn.rollback()
    with pytest.raises(sfts.DerivedRowProtectionError):
        with _unit(shared):
            _node(docs, "late", "late update")


def test_external_replacement_with_equal_token_count_invalidates(store):
    """토큰 수가 같으면 평균 레코드가 그대로다. 구조 레코드가 다른 연결의 교체를 드러낸다."""
    docs, shared, conn = store
    _warm(docs, shared)
    key = conn.execute(f"SELECT doc_key FROM {nbm.DOCS}").fetchone()[0]
    count = conn.execute(f"SELECT count(*) FROM {nbm.VINST} WHERE doc={key}").fetchone()[0]
    before = [tuple(row) for row in _marks(conn, nbm.FTS)]
    other = sqlite3.connect(shared.db_path)
    other.execute(f"DELETE FROM {nbm.FTS} WHERE rowid={key}")
    other.execute(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES ({key}, ?)", (" ".join(["z"] * count),))
    other.commit()
    other.close()
    after = [tuple(row) for row in _marks(conn, nbm.FTS)]
    assert after[0] == before[0] and after[1] != before[1]
    assert guard.load(conn, nbm.FTS) is None


def test_hidden_orphan_does_not_join_a_later_document(store):
    """겹친 자리의 옛 게시물이 병합 뒤 드러나도 갱신한 문서의 단어가 되지 않는다."""
    docs, shared, conn = store
    with _unit(shared):
        for index in range(160):
            _node(docs, f"fill{index}", " ".join(f"f{index}x{word}" for word in range(40)))
        _node(docs, "victim", "vworda vwordb")
    conn.execute(f"INSERT INTO {nbm.FTS}({nbm.FTS}) VALUES ('optimize')")
    key = conn.execute(f"SELECT doc_key FROM {nbm.DOCS} WHERE node_id='victim'").fetchone()[0]
    conn.execute(f"DELETE FROM {nbm.DOCS} WHERE doc_key=?", (key,))
    conn.execute(f"DELETE FROM {nbm.FTS}_docsize WHERE id=?", (key,))
    conn.execute(f"DELETE FROM {nbm.FTS}_data WHERE id=?", (guard._MARK_ID,))
    conn.execute(f"INSERT INTO {nbm.PENDING}(space, node_id) VALUES ('s', 'victim')")
    conn.commit()
    _drain(docs, shared)
    assert conn.execute(f"SELECT doc_key FROM {nbm.DOCS} WHERE node_id='victim'").fetchone()[0] == key
    for index in range(40):
        with _unit(shared):
            _node(docs, "victim", f"tick{index}")
    placed = conn.execute(f"SELECT doc_key FROM {nbm.DOCS} WHERE node_id='victim'").fetchone()[0]
    assert placed != key
    terms = {row[0] for row in conn.execute(f"SELECT term FROM {nbm.VINST} WHERE doc=?", (placed,))}
    assert "tick39" in terms and "vworda" not in terms
    # 전제 확인: 옛 게시물은 병합 뒤 비운 자리에 실제로 다시 드러났다.
    left = {row[0] for row in conn.execute(f"SELECT term FROM {nbm.VINST} WHERE doc=?", (key,))}
    assert "vworda" in left
    assert guard.load(conn, nbm.FTS).high >= placed


def _fail_once(monkeypatch, target, name):
    original = getattr(target, name)
    state = {"left": 1}

    def failing(*args, **kwargs):
        if state["left"]:
            state["left"] -= 1
            raise ValueError("one failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, failing)


@pytest.mark.parametrize("blob, total", [
    (b"", 0), (b"\x00\x05", 5), (b"\x81\x02", 130), (b"\x7f\x81\x00", 255),
    (b"\xff" * 8 + b"\x01", (1 << 64) - 255),
])
def test_docsize_varint_total(blob, total):
    assert guard.size_total(blob) == total
