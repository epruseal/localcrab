"""PG 테스트 환경 sanity + tripwire 검증.

OPENCRAB_PG_TEST_URL 이 실제로 연결 가능한 pgvector 인스턴스를 가리키는지,
그리고 실수로 프로덕션/개발 DB(이름이 `_test`로 끝나지 않는)를 겨냥하지
않았는지 확인하는 안전장치. 다른 PG 관련 테스트(tests/test_pg_graph_doc_parity.py)
가 로드되기 전에 이 파일이 먼저 그 위험을 잡아낸다.
"""

from __future__ import annotations

import logging
import os
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.engine import Engine

from opencrab.common.graph_identity import GraphSchemaMigrationRequired
from opencrab.stores.pg_graph_store import PGGraphStore
from opencrab.stores.pg_vector_store import PgVectorStore
from opencrab.stores.sql_store import SQLStore
from opencrab.stores.sqlite_vec_store import VectorTableMismatchError

PG_URL = os.environ.get("OPENCRAB_PG_TEST_URL")
_SAMPLE_URL = "postgresql://sample_user:sample_password@sample.invalid/sample_db"


def _embed(texts):
    return [[float(len(t))] * 4 for t in texts]


def test_pg_connect_failure_hides_url(caplog):
    """네 저장소가 같은 연결 실패를 사용 불가로 처리하고 기록에 주소와 인증 정보를 남기지 않는다."""
    from opencrab.stores.pg_doc_store import PgDocStore

    with patch("psycopg2.connect", side_effect=ConnectionError(_SAMPLE_URL)):
        stores = [
            PGGraphStore(_SAMPLE_URL), PgDocStore(_SAMPLE_URL),
            PgVectorStore(_SAMPLE_URL, _embed, dim=4), SQLStore(_SAMPLE_URL),
        ]
    try:
        assert all(not store.available for store in stores)
        for store in stores:
            records = [r for r in caplog.records if r.name == type(store).__module__]
            assert len(records) == 1
            assert "ConnectionError" in records[0].getMessage()
            assert not records[0].exc_info
        for word in ("sample_user", "sample_password", "sample.invalid", "sample_db"):
            assert word not in caplog.text
    finally:
        for store in stores:
            store.close()


@pytest.mark.parametrize("failure", ["connect", "catalog"])
def test_graph_startup_failure_is_unavailable(caplog, failure):
    """연결이나 조회가 실패하면 접속 정보를 숨긴다. 연결이 돌아와도 초기화가 끝나지 않은 저장소는 쓰지 않는다."""
    from sqlalchemy.exc import OperationalError

    engine = MagicMock(spec=Engine)
    conn = engine.connect.return_value.__enter__.return_value
    operation = engine.connect if failure == "connect" else conn.execute
    operation.side_effect = OperationalError(None, None, ConnectionError(f"connection to server {_SAMPLE_URL}"))
    with caplog.at_level(logging.INFO, logger=PGGraphStore.__module__):
        store = PGGraphStore(engine)
    assert not store.available
    assert store.schema_state == "unavailable"
    assert [r.getMessage() for r in caplog.records if r.name == PGGraphStore.__module__] == [
        "PGGraphStore init failed: ConnectionError"
    ]
    assert not store.ping()
    operation.side_effect = None
    assert store.ping()
    assert str(conn.execute.call_args.args[0]) == "SELECT 1"
    assert not store.available
    engine.connect.reset_mock()
    for call in (
        lambda: store.get_node("Item", "a"),
        lambda: store.upsert_node("Item", "a", {}),
        lambda: store.upsert_nodes_batch([]),
        lambda: store.upsert_edges_batch([]),
    ):
        with pytest.raises(RuntimeError) as caught:
            call()
        assert not isinstance(caught.value, GraphSchemaMigrationRequired)
        assert str(caught.value) == "PGGraphStore is not available."
    engine.connect.assert_not_called()


@pytest.mark.parametrize("states", [("fresh", "partial"), ("fresh", "fresh", "partial")])
def test_graph_bootstrap_refuses_partial_schema(states):
    """잠금을 얻은 뒤나 표를 만든 뒤에 확인한 부분 스키마는 이행이 필요하다."""
    with patch.object(PGGraphStore, "_classify_schema", side_effect=states):
        store = PGGraphStore(MagicMock(spec=Engine))
    assert not store.available
    assert store.schema_state == "partial_or_unknown"


@pytest.mark.parametrize("shared", [False, True])
def test_vector_refusal_precedes_indexes_and_hides_url(shared):
    """색인을 만들기 전에 거부한다. 자체 엔진만 닫고 오류에 접속 정보를 싣지 않는다."""
    engine = MagicMock(spec=Engine)
    conn = engine.begin.return_value.__enter__.return_value
    columns = MagicMock()  # 표에 벡터가 한 건 있다.
    columns.__iter__.side_effect = lambda: iter([("node_id", "text", -1, True), ("embedding", "vector", 3, False)])
    conn.execute.return_value = columns
    with patch("sqlalchemy.create_engine", return_value=engine), pytest.raises(VectorTableMismatchError) as caught:
        PgVectorStore(engine if shared else _SAMPLE_URL, _embed, dim=4, collection_name="Samples")
    message = str(caught.value)
    for word in ("Samples", "vector(3)", "EMBED_DIM=4"):
        assert word in message
    for word in ("sample_user", "sample_password", "sample.invalid", "sample_db", "vec0", "VECTOR_DB_FILE"):
        assert word not in message
    assert not any("CREATE INDEX" in str(call.args[0]) for call in conn.execute.call_args_list)
    assert engine.dispose.call_count == (0 if shared else 1)


def test_vector_catalog_error_is_unavailable(caplog):
    """카탈로그 조회 실패를 표 불일치로 오인하지 않는다."""
    engine = MagicMock(spec=Engine)

    def execute(statement, *args):
        if "pg_attribute" in str(statement):
            raise ConnectionError(_SAMPLE_URL)

    engine.begin.return_value.__enter__.return_value.execute.side_effect = execute
    store = PgVectorStore(engine, _embed, dim=4)
    assert not store.available
    assert [r.getMessage() for r in caplog.records if r.name == PgVectorStore.__module__] == [
        "PgVectorStore schema init failed: ConnectionError"
    ]


# ---------------------------------------------------------------------------
# 정상 (Normal)
# ---------------------------------------------------------------------------


class TestPgEnvNormal:
    """OPENCRAB_PG_TEST_URL이 설정된 경우의 정상 동작."""

    @pytest.mark.skipif(
        not PG_URL, reason="OPENCRAB_PG_TEST_URL not set — PG env tests skipped"
    )
    def test_select_1(self):
        from sqlalchemy import create_engine, text

        engine = create_engine(PG_URL, connect_args={"connect_timeout": 5})
        try:
            with engine.connect() as conn:
                assert conn.execute(text("SELECT 1")).scalar() == 1
        finally:
            engine.dispose()

    @pytest.mark.skipif(
        not PG_URL, reason="OPENCRAB_PG_TEST_URL not set — PG env tests skipped"
    )
    def test_vector_extension_available(self):
        from sqlalchemy import create_engine, text

        engine = create_engine(PG_URL, connect_args={"connect_timeout": 5})
        try:
            with engine.begin() as conn:
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                exists = conn.execute(
                    text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
                ).scalar()
            assert exists == 1
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# 오류 (Error)
# ---------------------------------------------------------------------------


class TestPgEnvError:
    """연결 실패는 명확하고 빠르게 드러나야 한다."""

    def test_bogus_port_fails_fast_not_hang(self):
        """존재하지 않는 포트로의 연결은 짧은 타임아웃 내에 실패해야 한다(행 방지)."""
        import time

        from sqlalchemy import create_engine, text
        from sqlalchemy.exc import OperationalError

        # 이슈 #414: 이 시험은 OPENCRAB_PG_TEST_URL 을 거치지 않고 리터럴로
        # create_engine() 을 직접 호출하므로, conftest.py 의 정규화를 받지
        # 않는다. 드라이버를 여기서 직접 명시해야 SQLAlchemy 2.1 에서도
        # ModuleNotFoundError 대신 이 시험이 의도한 접속 실패로 넘어간다.
        bogus_url = (
            "postgresql+psycopg2://opencrab:opencrab@localhost:59999/opencrab_test"
        )
        engine = create_engine(bogus_url, connect_args={"connect_timeout": 2})
        start = time.monotonic()
        try:
            with pytest.raises(OperationalError):
                with engine.connect() as conn:
                    conn.execute(text("SELECT 1"))
        finally:
            engine.dispose()
        elapsed = time.monotonic() - start
        assert elapsed < 10, f"connection to bogus port took too long ({elapsed:.1f}s) — not failing fast"


# ---------------------------------------------------------------------------
# 엣지 (Edge) — tripwire
# ---------------------------------------------------------------------------


class TestPgEnvEdgeTripwire:
    """실제 데이터 손상을 막기 위한 tripwire: 반드시 FAIL(skip 아님)해야 한다."""

    @pytest.mark.skipif(
        not PG_URL, reason="OPENCRAB_PG_TEST_URL not set — PG env tests skipped"
    )
    def test_database_name_must_end_with__test(self):
        db_name = PG_URL.rsplit("/", 1)[-1].split("?", 1)[0]
        assert db_name.endswith("_test"), (
            f"OPENCRAB_PG_TEST_URL points at database {db_name!r}, which does NOT "
            "end with '_test' — refusing to risk running destructive PG tests "
            "against a non-test database. Set OPENCRAB_PG_TEST_URL to a dedicated "
            "*_test database (e.g. opencrab_test)."
        )
