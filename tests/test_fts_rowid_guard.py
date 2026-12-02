"""#777: 보호 rowid 판정의 정결 인증이 종전 판정과 같은 결과를 내고 어휘 전체 읽기를 줄인다."""

from __future__ import annotations

import contextlib
import re
import sqlite3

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


@pytest.fixture
def immediate(monkeypatch):
    monkeypatch.setattr(guard, "OPEN_AFTER", 0)
    monkeypatch.setattr(guard, "MATCH_BUILD_TIME", False)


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


def test_valid_certificate_skips_vocab_scan(store, immediate):
    docs, shared, conn = store
    _warm(docs, shared)
    with _trace(conn) as statements:
        with _unit(shared):
            _node(docs, "created", "fresh node")
            _node(docs, "warm", "updated node")
            docs.upsert_source("created-source", "fresh source", {"pack_id": "p"})
            docs.upsert_source("warm-source", "updated source", {"pack_id": "p"})
    assert _vocab_reads(statements) == []
    assert conn.execute("SELECT count(*) FROM doc_nodes").fetchone()[0] == 2
    assert conn.execute(f"SELECT count(*) FROM {sfts.CONTENT}").fetchone()[0] == 2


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


def test_certificate_matches_exact_check(tmp_path, monkeypatch):
    runs = {}
    for name, open_after in (("certificate", 0), ("exact", 10**9)):
        monkeypatch.setattr(guard, "OPEN_AFTER", open_after)
        monkeypatch.setattr(guard, "MATCH_BUILD_TIME", False)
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
        runs[f"{name}_builds"] = [sql for sql in statements if "GROUP BY doc" in sql]
        docs.close()
    assert runs["certificate"] == runs["exact"]
    outcomes = {step: outcome for step, outcome, _ in runs["exact"]}
    assert outcomes["unit_create_many"] == outcomes["unit_rowid_reuse"] == "ok"
    assert outcomes["unit_source_create"] == outcomes["unit_source_update"] == "ok"
    assert outcomes["unit_update_b"] == outcomes["unit_node_create"] == "DerivedRowProtectionError"
    assert runs["certificate_builds"] and not runs["exact_builds"]


def _unguarded_overlap(docs, shared, conn):
    """판정 없는 제품 재색인이 docsize가 남은 rowid에 다른 단어를 다시 넣는다."""
    key = conn.execute(f"SELECT max(doc_key) + 1 FROM {nbm.DOCS}").fetchone()[0]
    conn.execute(
        "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
        "VALUES ('s', 'late', 'Document', '{\"pack_id\": \"p\", \"text\": \"gamma\"}', 'now')"
    )
    nbm.reindex_key(conn, docs._row_to_node, "s", "late")
    assert conn.execute(f"SELECT doc_key FROM {nbm.DOCS} WHERE node_id='late'").fetchone()[0] == key


@pytest.mark.parametrize(
    "event", ["same_connection", "other_connection", "unguarded_write", "node_vocab_drop", "source_vocab_drop"]
)
def test_certificate_invalidation_events(store, immediate, event):
    docs, shared, conn = store
    _warm(docs, shared)
    if event == "unguarded_write":
        # docsize와 게시물이 맞는 rowid를 미리 만들어 인증이 그 rowid를 깨끗하다고 보게 한다.
        key = conn.execute(f"SELECT max(doc_key) + 2 FROM {nbm.DOCS}").fetchone()[0]
        conn.execute(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES ({key}, 'alpha beta')")
        conn.commit()
        with pytest.raises(sfts.DerivedRowProtectionError):
            with _unit(shared):
                _node(docs, "second", "builds the certificate")
                _unguarded_overlap(docs, shared, conn)
                _node(docs, "late", "late update")
        return
    if event in ("same_connection", "other_connection"):
        key = conn.execute(f"SELECT max(doc_key) + 1 FROM {nbm.DOCS}").fetchone()[0]
        writer = conn if event == "same_connection" else sqlite3.connect(shared.db_path)
        writer.execute(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES ({key}, 'orphanword')")
        writer.execute(f"DELETE FROM {nbm.FTS}_docsize WHERE id={key}")
        writer.commit()
        if writer is not conn:
            writer.close()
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


def _fail_once(monkeypatch, target, name):
    original = getattr(target, name)
    state = {"left": 1}

    def failing(*args, **kwargs):
        if state["left"]:
            state["left"] -= 1
            raise ValueError("one failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, failing)


@pytest.mark.parametrize("rollback", ["unit", "node_bm25_savepoint", "tx_join"])
def test_rollback_drops_certificate(store, immediate, monkeypatch, rollback):
    docs, shared, conn = store
    _warm(docs, shared)
    if rollback == "unit":
        with pytest.raises(ValueError):
            with _unit(shared):
                _node(docs, "lost", "rolled back")
                raise ValueError("body failure")
        with _trace(conn) as statements:
            with _unit(shared):
                _node(docs, "created", "fresh node")
    else:
        with _trace(conn) as statements:
            with _unit(shared):
                _node(docs, "created", "builds the certificate")
                before = len(_vocab_reads(statements))
                if rollback == "node_bm25_savepoint":
                    _fail_once(monkeypatch, nbm, "node_terms")
                    _node(docs, "indexless", "savepoint rolls back")
                else:
                    with pytest.raises(ValueError):
                        with shared.joined_tx():
                            raise ValueError("joined failure")
                del statements[:before]
                _node(docs, "after", "after the rollback")
    assert _vocab_reads(statements), "the next check must not use the old certificate"


@pytest.mark.parametrize("where", ["outside_unit", "transaction_gone"])
def test_certificate_unused_without_unit_transaction(store, immediate, where):
    docs, shared, conn = store
    _warm(docs, shared)
    key = conn.execute(f"SELECT max(doc_key) + 1 FROM {nbm.DOCS}").fetchone()[0]
    if where == "outside_unit":
        conn.execute(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES ({key}, 'orphanword')")
        conn.execute(f"DELETE FROM {nbm.FTS}_docsize WHERE id={key}")
        assert conn.in_transaction
        with pytest.raises(sfts.DerivedRowProtectionError):
            nbm._require_empty_rowid(conn, key)
        conn.rollback()
        return
    with _unit(shared):
        _node(docs, "builds", "the certificate")
        key += 1
        conn.execute(f"INSERT INTO {nbm.FTS}(rowid, tokens) VALUES ({key}, 'orphanword')")
        conn.execute(f"DELETE FROM {nbm.FTS}_docsize WHERE id={key}")
        # 단위 안에서 트랜잭션이 사라진 상태(자동 롤백과 같은 꼴)를 만든다.
        conn.commit()
        assert not conn.in_transaction
        with pytest.raises(sfts.DerivedRowProtectionError):
            nbm._require_empty_rowid(conn, key)


def test_token_source_unregisters_closed_connection(store):
    from opencrab.stores._node_bm25_cache import TokenSource

    _, shared, _ = store
    token = TokenSource(shared.db_path, shared.new_conn)
    conn = token._conn
    assert conn is not None and guard.lookup(conn) is None
    token.close()
    assert guard.lookup(conn) is None


def test_unregister_is_idempotent_and_forces_exact_fallback(store, immediate):
    docs, shared, conn = store
    _warm(docs, shared)
    guard.unregister(conn)
    guard.unregister(conn)
    assert guard.lookup(conn) is None
    with _unit(shared):
        with _trace(conn) as statements:
            nbm._require_empty_rowid(conn, 999)
        assert _vocab_reads(statements)
        assert not any("GROUP BY doc" in sql for sql in statements)


def test_shared_close_unregisters_connections(tmp_path):
    shared = SharedSqliteFile(str(tmp_path / "closed.db"))
    conn = shared.connection()
    assert guard.lookup(conn) is not None
    shared.close()
    assert guard.lookup(conn) is None
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
    guard.unregister(conn)


def test_certificate_waits_for_open_after(store):
    docs, shared, conn = store
    with _trace(conn) as statements:
        for index in range(guard.OPEN_AFTER + 2):
            with _unit(shared):
                _node(docs, f"n{index}", "node text")
            conn.execute("UPDATE packs SET incarnation='first' WHERE pack_id='p'")
            conn.commit()
    assert not [sql for sql in statements if "GROUP BY doc" in sql]
    with _trace(conn) as statements:
        with _unit(shared):
            for index in range(guard.OPEN_AFTER + 2):
                _node(docs, f"m{index}", "node text")
    builds = [index for index, sql in enumerate(statements) if "GROUP BY doc" in sql]
    probes = [index for index, sql in enumerate(statements) if "WHERE doc=" in sql]
    assert len(builds) == 1
    assert len(probes) == guard.OPEN_AFTER and max(probes) < builds[0]


@pytest.mark.parametrize("blob, total", [
    (b"", 0), (b"\x00\x05", 5), (b"\x81\x02", 130), (b"\x7f\x81\x00", 255),
    (b"\xff" * 8 + b"\x01", (1 << 64) - 255),
])
def test_docsize_varint_total(blob, total):
    assert guard.size_total(blob) == total
