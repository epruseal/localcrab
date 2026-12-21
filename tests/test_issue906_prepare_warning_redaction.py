"""#906: 임베딩 준비 실패와 저장소 초기화 실패의 경고가 예외 문장과 추적을 싣지 않는다.

각 자리에 표지 문장을 담은 예외를 넣는다. 원인 연쇄의 예외에도 표지를 둔다. 기록의 포맷된 출력(문장과 추적)과
``exc_info``에 표지가 없고 예외 형 이름은 남는지 본다. 실패 뒤의 반환값과 롤백은 종전과 같은지도 본다.

네트워크 호출은 하지 않는다. GGUF 다운로드는 가짜 ``huggingface_hub`` 모듈로 바꾼다.
"""

from __future__ import annotations

import logging
import sqlite3
import sys
import types

import pytest

from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.stores.sql_store import SQLStore
from opencrab.stores.sqlite_vec_store import SqliteVecStore

MARK = "LEAK906MARK"
DIM = 4


def _embed(texts):
    return [[float(len(t) % 5), 1.0, 0.0, 0.5] for t in texts]


def _marked_error(outer: type[BaseException] = RuntimeError) -> BaseException:
    """바깥과 원인 모두 표지 문장을 담은 예외. 원인은 ``__cause__``로 잇는다."""
    try:
        try:
            raise OSError(f"{MARK} cause /private/path")
        except OSError as cause:
            raise outer(f"{MARK} outer host-and-path") from cause
    except BaseException as exc:  # noqa: BLE001 - returned to the caller
        return exc


def _raise_marked(*_args, **_kwargs):
    raise _marked_error()


def _assert_clean(caplog: pytest.LogCaptureFixture, logger: str, expected: str) -> None:
    """``logger``의 기록에 표지가 없고 ``expected`` 문구가 있다. 추적도 싣지 않는다."""
    records = [r for r in caplog.records if r.name == logger]
    assert records, f"no record from {logger}"
    formatter = logging.Formatter("%(levelname)s %(name)s %(message)s")
    rendered = "\n".join(formatter.format(r) for r in records)
    assert MARK not in rendered
    assert MARK not in caplog.text
    assert all(r.exc_info is None and not r.exc_text for r in records)
    assert expected in rendered, rendered


@pytest.fixture
def shared_stores(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    path = str(tmp_path / "single.db")
    shared = SharedSqliteFile(path)
    graph = LocalGraphStore(path, shared=shared)
    docs = LocalSQLDocStore(path, shared=shared)
    vec = SqliteVecStore(path, embedding_function=_embed, dim=DIM, shared=shared)
    sql = SQLStore(f"sqlite:///{path}", shared=shared)
    yield path, sql, graph, docs, vec
    sql.close()
    for store in (graph, docs, vec):
        store.close()


@pytest.fixture
def separate_stores(tmp_path, monkeypatch):
    """공유 단위를 쓰지 않는 저장소. 임베딩은 벡터 쓰기 안에서 일어난다."""
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    graph = LocalGraphStore(str(tmp_path / "graph.db"))
    docs = LocalSQLDocStore(str(tmp_path / "docs.db"))
    vec = SqliteVecStore(str(tmp_path / "vec.db"), embedding_function=_embed, dim=DIM)
    sql = SQLStore(f"sqlite:///{tmp_path / 'sql.db'}")
    yield sql, graph, docs, vec
    sql.close()
    for store in (graph, docs, vec):
        store.close()


def _owner_scope(sql):
    from opencrab.auth import Principal, create_user, principal_scope
    from opencrab.pack.ownership import create_pack

    owner = create_user(sql, "owner", is_local=True)
    create_pack(sql, owner, "p")
    return principal_scope(Principal(user_id=owner, is_local=True, disabled=False))


def _count(path: str, sql_text: str) -> int:
    with sqlite3.connect(path) as conn:
        return conn.execute(sql_text).fetchone()[0]


# ---------------------------------------------------------------------------
# 임베딩 준비 실패 (공유 단위 경로)
# ---------------------------------------------------------------------------


def test_builder_embedding_preparation_warning_has_no_text(shared_stores, caplog):
    from opencrab.ontology.builder import OntologyBuilder

    path, sql, graph, docs, vec = shared_stores
    vec._ef = _raise_marked
    with _owner_scope(sql), caplog.at_level(logging.DEBUG):
        receipt = OntologyBuilder(graph, docs, sql, vec=vec).add_node(
            "resource", "Document", "n1", {"title": "t"}, pack_id="p")
    _assert_clean(caplog, "opencrab.ontology.builder",
                  "Node embedding preparation failed: RuntimeError <- OSError")
    assert receipt["stores"] == {
        "graph": "error: rolled back", "docs": "error: rolled back",
        "sql": "error: rolled back", "audit": "error: rolled back",
        "vector": "error: RuntimeError",
    }
    assert _count(path, "SELECT count(*) FROM graph_nodes WHERE node_id='n1'") == 0


def test_source_embedding_preparation_warning_has_no_text(shared_stores, caplog):
    from opencrab.ontology.query import HybridQuery
    from opencrab.pack.source_writer import write_source

    path, sql, graph, docs, vec = shared_stores
    vec._ef = _raise_marked
    hybrid = HybridQuery(vec, graph, doc_store=docs)
    try:
        with _owner_scope(sql), caplog.at_level(logging.DEBUG):
            receipt = write_source(sql, hybrid, docs, vec, graph=graph, text="text",
                                   source_id="s1", metadata={}, pack_id="p")
    finally:
        hybrid.shutdown_bm25()
    _assert_clean(caplog, "opencrab.pack.source_writer",
                  "Source embedding preparation failed: RuntimeError <- OSError")
    assert receipt["stores"] == {
        "graph": "error: rolled back", "docs": "error: rolled back",
        "sql": "error: rolled back", "documents": "error: rolled back",
        "chromadb": "error: RuntimeError",
    }
    assert _count(path, "SELECT count(*) FROM graph_nodes WHERE node_id='s1'") == 0
    assert _count(path, "SELECT count(*) FROM doc_sources WHERE source_id='s1'") == 0


# ---------------------------------------------------------------------------
# 같은 임베딩 실패의 형제 경로 (공유 단위 없음: 벡터 쓰기 안에서 임베딩)
# ---------------------------------------------------------------------------


def test_builder_separate_vector_write_warning_has_no_text(separate_stores, caplog):
    from opencrab.ontology.builder import OntologyBuilder

    sql, graph, docs, vec = separate_stores
    vec._ef = _raise_marked
    with _owner_scope(sql), caplog.at_level(logging.DEBUG):
        receipt = OntologyBuilder(graph, docs, sql, vec=vec).add_node(
            "resource", "Document", "n1", {"title": "t"}, pack_id="p")
    _assert_clean(caplog, "opencrab.ontology.builder", "RuntimeError <- OSError")
    assert receipt["stores"]["vector"] == "error: RuntimeError"
    assert receipt["stores"]["graph"] == "ok"


def test_source_separate_embedding_failure_warning_has_no_text(separate_stores, caplog):
    """실제 ``HybridQuery.ingest``가 벡터 쓰기 안의 임베딩 실패를 잡아 경고한다(설계 판정 지적)."""
    from opencrab.ontology.query import HybridQuery
    from opencrab.pack.source_writer import write_source

    sql, graph, docs, vec = separate_stores
    vec._ef = _raise_marked
    hybrid = HybridQuery(vec, graph, doc_store=docs)
    try:
        with _owner_scope(sql), caplog.at_level(logging.DEBUG):
            receipt = write_source(sql, hybrid, docs, vec, graph=graph, text="text",
                                   source_id="s1", metadata={}, pack_id="p")
    finally:
        hybrid.shutdown_bm25()
    _assert_clean(caplog, "opencrab.ontology.query", "Ingest to ChromaDB failed: RuntimeError <- OSError")
    assert receipt["stores"]["chromadb"] == "error: RuntimeError"
    assert receipt["stores"]["documents"].startswith("ok")


def test_source_separate_vector_ingest_warning_has_no_text(separate_stores, caplog, monkeypatch):
    """``ingest``가 예외를 올리는 갈래는 source_writer가 경고한다."""
    from opencrab.ontology.query import HybridQuery
    from opencrab.pack.source_writer import write_source

    sql, graph, docs, vec = separate_stores
    hybrid = HybridQuery(vec, graph, doc_store=docs)
    monkeypatch.setattr(hybrid, "ingest", _raise_marked)
    try:
        with _owner_scope(sql), caplog.at_level(logging.DEBUG):
            receipt = write_source(sql, hybrid, docs, vec, graph=graph, text="text",
                                   source_id="s1", metadata={}, pack_id="p")
    finally:
        hybrid.shutdown_bm25()
    _assert_clean(caplog, "opencrab.pack.source_writer", "RuntimeError <- OSError")
    assert receipt["stores"]["chromadb"] == "error: RuntimeError"
    assert receipt["stores"]["documents"].startswith("ok")


# ---------------------------------------------------------------------------
# 로컬 GGUF
# ---------------------------------------------------------------------------


def test_gguf_download_error_does_not_copy_cause_text(tmp_path, monkeypatch):
    from opencrab.stores import llamacpp_embedding

    cause = OSError(f"{MARK} download url and path")
    fake = types.ModuleType("huggingface_hub")

    def hf_hub_download(**_kwargs):
        raise cause

    fake.hf_hub_download = hf_hub_download
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake)
    monkeypatch.setattr(llamacpp_embedding, "_default_gguf_dir", lambda: str(tmp_path))
    with pytest.raises(RuntimeError) as info:
        llamacpp_embedding._ensure_local_gguf(str(tmp_path / "missing.gguf"))
    text = str(info.value)
    assert MARK not in text
    assert "OSError" in text
    assert "huggingface-cli download" in text
    assert "LOCAL_GGUF_PATH" in text
    assert info.value.__cause__ is cause


@pytest.fixture
def gguf_function(tmp_path, monkeypatch):
    from opencrab.stores import llamacpp_embedding
    from opencrab.stores.llamacpp_embedding import LlamaCppEmbeddingFunction

    monkeypatch.setattr(llamacpp_embedding, "_trim_heap", lambda: None)
    gguf = tmp_path / "model.gguf"
    gguf.write_bytes(b"not a real gguf")
    return LlamaCppEmbeddingFunction(gguf_path=str(gguf), idle_unload_seconds=120.0, clock=lambda: 1000.0)


def test_gguf_idle_timer_warning_has_no_text(gguf_function, caplog, monkeypatch):
    monkeypatch.setattr(gguf_function, "release_if_idle", _raise_marked)
    with caplog.at_level(logging.DEBUG):
        gguf_function._on_timer(gguf_function._timer_gen)
    _assert_clean(caplog, "opencrab.stores.llamacpp_embedding", "RuntimeError <- OSError")
    assert gguf_function._timer is None


def test_gguf_close_failure_warning_has_no_text(gguf_function, caplog):
    class _Model:
        def close(self):
            raise _marked_error()

    gguf_function._llm = _Model()
    gguf_function._last_used = 0.0
    with caplog.at_level(logging.DEBUG):
        assert gguf_function.release_if_idle() is True
    _assert_clean(caplog, "opencrab.stores.llamacpp_embedding", "RuntimeError <- OSError")
    assert gguf_function.release_error_count == 1
    assert gguf_function.release_count == 0
    assert gguf_function._llm is None


# ---------------------------------------------------------------------------
# 저장소 초기화 실패
# ---------------------------------------------------------------------------


def test_sqlite_vec_init_warning_has_no_text(tmp_path, caplog, monkeypatch):
    def fail(self):
        raise sqlite3.OperationalError(f"{MARK} unable to open /private/path")

    monkeypatch.setattr(SqliteVecStore, "_lock_free_bootstrap", fail)
    with caplog.at_level(logging.DEBUG):
        store = SqliteVecStore(str(tmp_path / "vec.db"), embedding_function=_embed, dim=DIM)
    try:
        assert store.available is False
    finally:
        store.close()
    _assert_clean(caplog, "opencrab.stores.sqlite_vec_store", "SqliteVecStore init failed: OperationalError")


def test_chroma_local_init_warning_has_no_text(tmp_path, caplog, monkeypatch):
    chromadb = pytest.importorskip("chromadb")
    from opencrab.stores.chroma_store import ChromaStore

    monkeypatch.setattr(chromadb, "PersistentClient", _raise_marked)
    with caplog.at_level(logging.DEBUG):
        store = ChromaStore(host="localhost", port=8000, collection_name="c", local_mode=True,
                            local_path=str(tmp_path / "chroma"), embedding_function=None)
    try:
        assert store.available is False
    finally:
        store.close()
    _assert_clean(caplog, "opencrab.stores.chroma_store", "ChromaDB local init failed: RuntimeError")


class _BusyError(sqlite3.OperationalError):
    sqlite_errorcode = sqlite3.SQLITE_BUSY


@pytest.mark.parametrize(
    ("error", "reason", "name"),
    [
        (_BusyError(f"{MARK} database is locked"), "store-busy", "_BusyError"),
        (sqlite3.OperationalError(f"{MARK} unable to open"), "store-unavailable", "OperationalError"),
        (sqlite3.DatabaseError(f"{MARK} file is not a database"), "store-unavailable", "DatabaseError"),
        (RuntimeError(f"{MARK} single file not approved"), "store-unavailable", "RuntimeError"),
        (TimeoutError(f"{MARK} lock wait"), "store-busy", "TimeoutError"),
    ],
)
def test_auth_store_open_warning_has_no_text(error, reason, name, caplog, monkeypatch):
    from opencrab.stores import factory
    from opencrab.stores._single_file import SingleFileUnavailableError

    def checks(_settings):
        raise error

    monkeypatch.setattr(factory, "_single_mode_checks", checks)
    settings = types.SimpleNamespace(single_sqlite_file="single.db")
    with caplog.at_level(logging.DEBUG), pytest.raises(SingleFileUnavailableError) as info:
        factory.make_auth_sql_store(settings)
    _assert_clean(caplog, "opencrab.stores.factory",
                  f"single SQLite auth store open failed ({reason}): {name}")
    assert info.value.reason == reason
    assert info.value.__cause__ is error


# ---------------------------------------------------------------------------
# 요약 함수가 예외 속성을 읽다 실패해도 실패 처리는 그대로다 (구현 판정 지적)
# ---------------------------------------------------------------------------


class _BrokenOrigError(RuntimeError):
    """``orig`` 속성 읽기가 예외를 올린다. 요약 함수가 이 속성을 읽는다."""

    @property
    def orig(self):
        raise ValueError(f"{MARK} broken orig")


def _raise_broken(*_args, **_kwargs):
    raise _BrokenOrigError(f"{MARK} backend failure")


def test_summaries_do_not_raise_on_broken_attributes():
    from opencrab.observability.db_errors import redacted_chain_text, safe_error_text

    exc = _BrokenOrigError(f"{MARK} backend failure")
    assert safe_error_text(exc) == "_BrokenOrigError"
    assert redacted_chain_text(exc) == "_BrokenOrigError"


def test_builder_receipt_survives_broken_exception(shared_stores, caplog):
    from opencrab.ontology.builder import OntologyBuilder

    path, sql, graph, docs, vec = shared_stores
    vec._ef = _raise_broken
    with _owner_scope(sql), caplog.at_level(logging.DEBUG):
        receipt = OntologyBuilder(graph, docs, sql, vec=vec).add_node(
            "resource", "Document", "n1", {"title": "t"}, pack_id="p")
    _assert_clean(caplog, "opencrab.ontology.builder", "Node embedding preparation failed: _BrokenOrigError")
    assert receipt["stores"]["vector"] == "error: _BrokenOrigError"
    assert receipt["stores"]["graph"] == "error: rolled back"
    assert _count(path, "SELECT count(*) FROM graph_nodes WHERE node_id='n1'") == 0


def test_source_receipt_survives_broken_exception(shared_stores, caplog):
    from opencrab.ontology.query import HybridQuery
    from opencrab.pack.source_writer import write_source

    path, sql, graph, docs, vec = shared_stores
    vec._ef = _raise_broken
    hybrid = HybridQuery(vec, graph, doc_store=docs)
    try:
        with _owner_scope(sql), caplog.at_level(logging.DEBUG):
            receipt = write_source(sql, hybrid, docs, vec, graph=graph, text="text",
                                   source_id="s1", metadata={}, pack_id="p")
    finally:
        hybrid.shutdown_bm25()
    _assert_clean(caplog, "opencrab.pack.source_writer", "Source embedding preparation failed: _BrokenOrigError")
    assert receipt["stores"]["chromadb"] == "error: _BrokenOrigError"
    assert receipt["stores"]["graph"] == "error: rolled back"
    assert _count(path, "SELECT count(*) FROM doc_sources WHERE source_id='s1'") == 0


def test_auth_store_conversion_survives_broken_exception(caplog, monkeypatch):
    from opencrab.stores import factory
    from opencrab.stores._single_file import SingleFileUnavailableError

    monkeypatch.setattr(factory, "_single_mode_checks", _raise_broken)
    with caplog.at_level(logging.DEBUG), pytest.raises(SingleFileUnavailableError) as info:
        factory.make_auth_sql_store(types.SimpleNamespace(single_sqlite_file="single.db"))
    _assert_clean(caplog, "opencrab.stores.factory",
                  "single SQLite auth store open failed (store-unavailable): _BrokenOrigError")
    assert info.value.reason == "store-unavailable"
    assert isinstance(info.value.__cause__, _BrokenOrigError)


def test_gguf_close_survives_broken_exception(gguf_function, caplog):
    class _Model:
        def close(self):
            _raise_broken()

    gguf_function._llm = _Model()
    gguf_function._last_used = 0.0
    with caplog.at_level(logging.DEBUG):
        assert gguf_function.release_if_idle() is True
    _assert_clean(caplog, "opencrab.stores.llamacpp_embedding", "close() 실패: _BrokenOrigError")
    assert gguf_function.release_error_count == 1
