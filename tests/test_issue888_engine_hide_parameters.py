"""제품 엔진의 예외 문장과 로그에 바인드 매개변수가 실리지 않는다(#888).

SQLAlchemy는 ``hide_parameters`` 없이 만든 엔진의 예외 문장에 ``[parameters: ...]``를 붙인다. #909 정제기는
예외 문장을 통째로 뺀다. 엔진 INFO 기록은 매개변수 숨김 설정이 보호한다. 이 파일은 이슈의 재현 조건(대상 표 트리거로 일반 fork를 실패시킨다)을 PostgreSQL과 SQLite 양쪽에서
고정한다. 값은 시험마다 만든 무작위 문자열이고, 시험은 그 문자열이 응답과 로그에 있는지만 본다.
"""

from __future__ import annotations

import ast
import contextlib
import logging
import sqlite3
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from opencrab.auth import Principal, principal_scope
from opencrab.config import Settings
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack import fork
from opencrab.pack.ownership import anchor_node_id, begin_pack_creation, mark_pack_ready
from opencrab.pack.source_writer import write_source
from tests._version_pg_env import PG_URL, admin_engine, embed, scoped_url

ROOT = Path(__file__).resolve().parent.parent
# SQLAlchemy가 숨긴 매개변수 자리에 넣는 고정 문구.
HIDDEN = "[SQL parameters hidden due to hide_parameters=True]"
pg_only = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")


# ---------------------------------------------------------------------------
# 공통: 일반 팩 하나를 만들고 fork를 부른 뒤 응답과 로그를 돌려준다.
# ---------------------------------------------------------------------------


class Secrets:
    """시험마다 새로 만드는 합성 본문. 노드 속성, 원문, 호출자가 준 설명 셋이다."""

    def __init__(self) -> None:
        self.node = f"node888{uuid.uuid4().hex}"
        self.text = f"text888{uuid.uuid4().hex}"
        self.desc = f"desc888{uuid.uuid4().hex}"

    def found_in(self, blob: str) -> list[str]:
        return [name for name in ("node", "text", "desc") if getattr(self, name) in blob]


def _log_text(caplog: pytest.LogCaptureFixture, *, min_level: int = logging.NOTSET) -> str:
    """운영 처리기가 쓸 서식 그대로. 메시지와 ``exc_info`` 추적 문장을 모두 담는다."""
    fmt = logging.Formatter("%(levelname)s %(name)s %(message)s")
    return "\n".join(fmt.format(r) for r in caplog.records if r.levelno >= min_level)


def _seed(sql: Any, graph: Any, docs: Any, vec: Any, hybrid: Any, user_id: str, secrets: Secrets) -> str:
    principal = Principal(user_id=user_id, is_local=False, disabled=False)
    builder = OntologyBuilder(graph, docs, sql, vec=vec)
    with principal_scope(principal):
        pack = begin_pack_creation(sql, user_id, "src888")
        builder.add_node(space="resource", node_type="Dataset", node_id=anchor_node_id(pack),
                         properties={"title": "t", "description": "d", "created_by": "test"},
                         pack_id=pack, pack_anchor=True)
        mark_pack_ready(sql, pack, user_id)
        builder.add_node(space="resource", node_type="Document", node_id="n888",
                         properties={"title": secrets.node}, pack_id=pack)
        write_source(sql, hybrid, docs, vec, graph=graph, text=secrets.text, source_id="s888", pack_id=pack)
    return pack


def _fork(stack: dict[str, Any], pack: str, secrets: Secrets,
          caplog: pytest.LogCaptureFixture) -> tuple[dict[str, Any], str, str]:
    """fork를 부르고 (응답, 전체 기록, WARNING 이상 기록)을 돌려준다.

    ``sqlalchemy.engine``을 INFO로 켠다. 엔진의 문장 기록(echo)도 매개변수를 싣는 경로라 함께 본다.
    """
    principal = Principal(user_id=stack["user"], is_local=False, disabled=False)
    builder = OntologyBuilder(stack["graph"], stack["docs"], stack["sql"], vec=stack["vec"])
    caplog.clear()
    with (caplog.at_level(logging.DEBUG), caplog.at_level(logging.INFO, logger="sqlalchemy.engine"),
          principal_scope(principal)):
        out = fork.fork_pack(stack["sql"], stack["graph"], stack["docs"], stack["vec"], stack["hybrid"], builder,
                             principal=principal, src_pack_id=pack, new_pack_id="copy888",
                             description=secrets.desc)
    return out, _log_text(caplog), _log_text(caplog, min_level=logging.WARNING)


# ---------------------------------------------------------------------------
# PostgreSQL: 제품의 공유 엔진(factory._get_pg_engine)으로 연 네 저장소.
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _pg_stack(*, hide: bool) -> Iterator[dict[str, Any]]:
    """고유 스키마 위의 네 저장소. ``hide=False``는 검출력 대조군이며 매개변수를 숨기지 않는 엔진을 쓴다."""
    from sqlalchemy import create_engine

    from opencrab.auth import create_user
    from opencrab.stores import factory
    from opencrab.stores._pg_url import normalize_pg_url, pg_connect_args
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore
    from opencrab.stores.pg_vector_store import PgVectorStore
    from opencrab.stores.sql_store import SQLStore

    schema = f"t888_{uuid.uuid4().hex[:10]}"
    admin = admin_engine()
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    url = scoped_url(schema)
    if hide:
        engine = factory._get_pg_engine(url)
    else:
        engine = create_engine(normalize_pg_url(url), connect_args=pg_connect_args(url))
    stores: list[Any] = []
    try:
        sql = SQLStore(url, engine=engine)
        stores.append(sql)
        graph = PGGraphStore(engine, schema=schema)
        stores.append(graph)
        docs = PgDocStore(engine, schema=schema)
        stores.append(docs)
        vec = PgVectorStore(engine, embed, dim=3, collection_name="vecs888")
        stores.append(vec)
        user = create_user(sql, "owner888")
        yield {"sql": sql, "graph": graph, "docs": docs, "vec": vec, "hybrid": None, "user": user,
               "engine": engine}
    finally:
        for store in reversed(stores):
            with contextlib.suppress(Exception):
                store.close()
        engine.dispose()
        if hide:
            factory._get_pg_engine.cache_clear()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


_PG_BLOCK_FN = "CREATE FUNCTION t888_block() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN RAISE EXCEPTION 'blocked'; END$$"


def _pg_block(stack: dict[str, Any], table: str) -> None:
    with stack["engine"].begin() as conn:
        conn.execute(text(_PG_BLOCK_FN))
        conn.execute(text(f"CREATE TRIGGER t888 BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION t888_block()"))


@pg_only
def test_pg_fork_source_failure_keeps_content_out_of_log(caplog):
    """이슈 재현: 원문 복사가 트리거로 실패하면 응답은 partial이고 응답과 로그에 본문이 없다."""
    secrets = Secrets()
    with _pg_stack(hide=True) as stack:
        assert stack["engine"].hide_parameters is True
        pack = _seed(stack["sql"], stack["graph"], stack["docs"], stack["vec"], None, stack["user"], secrets)
        _pg_block(stack, "doc_sources")
        out, log, warned = _fork(stack, pack, secrets, caplog)
    assert out.get("status") == "partial", out
    assert "write failed" in out.get("error", ""), out
    assert secrets.found_in(repr(out)) == []
    # 처리기는 DB 예외를 실제로 기록했다. #892 정제기가 서버 문장을 빼고 형 이름과 SQLSTATE만 남긴다.
    assert "upsert_source failed" in warned and "RaiseException [P0001]" in warned
    assert "blocked" not in warned
    # 엔진 문장 기록(INFO)도 실제로 남았고 매개변수 자리는 숨겨졌다.
    assert "INFO sqlalchemy.engine" in log and HIDDEN in log
    assert secrets.found_in(log) == []


@pg_only
def test_pg_fork_unhidden_engine_control_shows_content(caplog, monkeypatch):
    """검출력 대조군: 같은 조건에서 매개변수를 숨기지 않는 엔진이면 원문이 로그에 실린다.

    #892 정제기는 예외 문장을 통째로 빼므로 이 대조군은 정제기를 끄고 엔진 설정만 본다. 정제기 자체의 대조군은
    ``tests/test_issue892_db_error_redaction.py``에 있다.
    """
    from opencrab.observability import db_errors

    monkeypatch.setattr(db_errors, "redact_record", lambda record: None)
    secrets = Secrets()
    with _pg_stack(hide=False) as stack:
        pack = _seed(stack["sql"], stack["graph"], stack["docs"], stack["vec"], None, stack["user"], secrets)
        _pg_block(stack, "doc_sources")
        out, log, warned = _fork(stack, pack, secrets, caplog)
    assert out.get("status") == "partial", out
    assert secrets.found_in(repr(out)) == []
    # 같은 처리기의 경고 기록에 원문이 매개변수로 실린다.
    assert "upsert_source failed" in warned and "blocked" in warned
    assert "text" in secrets.found_in(warned)
    assert HIDDEN not in log
    # 엔진 문장 기록(INFO) 자체에도 매개변수로 원문이 실린다. 정제기와 무관한 엔진 설정의 대조다.
    engine_info = [line for line in log.splitlines() if line.startswith("INFO sqlalchemy.engine")]
    engine_info = "\n".join(engine_info)
    assert "text" in secrets.found_in(engine_info)


@pg_only
def test_pg_fork_reservation_failure_keeps_description_out_of_log(caplog):
    """예약 경로: packs 삽입이 실패해도 호출자가 준 설명이 로그에 남지 않는다."""
    secrets = Secrets()
    with _pg_stack(hide=True) as stack:
        pack = _seed(stack["sql"], stack["graph"], stack["docs"], stack["vec"], None, stack["user"], secrets)
        _pg_block(stack, "packs")
        out, log, warned = _fork(stack, pack, secrets, caplog)
    assert out.get("status") is None and out.get("error", "").startswith("pack registration failed ("), out
    assert secrets.found_in(repr(out)) == []
    # #892: 서버 문장과 SQL은 빠지고 형 이름과 SQLSTATE가 남는다.
    assert "InternalError" in warned and "RaiseException [P0001]" in warned
    assert "blocked" not in warned
    assert secrets.found_in(log) == []


# ---------------------------------------------------------------------------
# SQLite 대조: sqlite 모드(파일 여러 개). 단일 모드는 보호 저장소의 트리거를 거부하므로 고장 주입에 쓰지 않는다.
# ---------------------------------------------------------------------------


@pytest.fixture
def local_stack(tmp_path, mock_embedding):
    from opencrab.ontology.query import HybridQuery
    from opencrab.stores.factory import (
        make_doc_store,
        make_graph_store,
        make_sql_store,
        make_vector_store,
    )

    settings = Settings(STORAGE_MODE="sqlite", LOCAL_DATA_DIR=str(tmp_path))
    graph = make_graph_store(settings)
    docs = make_doc_store(settings)
    vec = make_vector_store(settings)
    sql = make_sql_store(settings)
    hybrid = HybridQuery(vec, graph)
    hybrid._doc_store = docs
    with sql._engine.begin() as conn:
        conn.execute(text("INSERT INTO users (user_id, display_name, is_local) VALUES ('u888', 'u888', 0)"))
    try:
        yield {"sql": sql, "graph": graph, "docs": docs, "vec": vec, "hybrid": hybrid, "user": "u888",
               "dir": tmp_path, "sqlite_path": settings.sqlite_url.database}
    finally:
        worker = hybrid._bm25_worker
        hybrid.shutdown_bm25()
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.0)
        vec.close()
        graph.close()
        docs.close()
        sql._engine.dispose()


def _sqlite_block(path: str, table: str) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute(f"CREATE TRIGGER t888 BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'blocked'); END")
        con.commit()
    finally:
        con.close()


def test_sqlite_fork_source_failure_keeps_content_out_of_log(local_stack, caplog):
    s = local_stack
    secrets = Secrets()
    pack = _seed(s["sql"], s["graph"], s["docs"], s["vec"], s["hybrid"], s["user"], secrets)
    _sqlite_block(str(s["dir"] / "doc_store.db"), "doc_sources")
    out, log, warned = _fork(s, pack, secrets, caplog)
    assert out.get("status") == "partial", out
    assert "write failed" in out.get("error", ""), out
    assert "upsert_source failed" in warned and "[SQLITE_CONSTRAINT_TRIGGER]" in warned
    assert "blocked" not in warned
    assert secrets.found_in(repr(out)) == []
    assert secrets.found_in(log) == []


def test_sqlite_fork_reservation_failure_keeps_description_out_of_log(local_stack, caplog):
    """SQLStore는 SQLite에서도 SQLAlchemy 엔진이다. 매개변수를 숨기지 않으면 설명이 로그에 실렸다."""
    s = local_stack
    assert s["sql"]._engine.hide_parameters is True
    secrets = Secrets()
    pack = _seed(s["sql"], s["graph"], s["docs"], s["vec"], s["hybrid"], s["user"], secrets)
    _sqlite_block(s["sqlite_path"], "packs")
    out, log, warned = _fork(s, pack, secrets, caplog)
    assert out.get("status") is None and out.get("error", "").startswith("pack registration failed ("), out
    assert secrets.found_in(repr(out)) == []
    assert "begin_pack_creation failed" in warned and "[SQLITE_CONSTRAINT_TRIGGER]" in warned
    assert "INSERT INTO packs" not in warned and "blocked" not in warned
    assert HIDDEN in log
    assert secrets.found_in(log) == []


# ---------------------------------------------------------------------------
# 엔진 계약: 제품의 생성 지점마다 만든 엔진이 매개변수를 숨긴다.
# ---------------------------------------------------------------------------


def test_sqlstore_sqlite_engine_hides_parameters(tmp_path):
    from opencrab.stores.sql_store import SQLStore

    store = SQLStore(f"sqlite:///{tmp_path / 'opencrab.db'}")
    try:
        assert store._engine.hide_parameters is True
    finally:
        store._engine.dispose()


def test_sqlstore_single_file_engine_hides_parameters(tmp_path, monkeypatch):
    from tests._version_env import VersionEnv

    env = VersionEnv(tmp_path / "single", monkeypatch, install=False)
    try:
        assert env.sql._engine.hide_parameters is True
    finally:
        env.close()


def test_factory_shared_pg_engine_hides_parameters():
    """공유 엔진 생성은 접속하지 않는다. 그래서 서버 없이 확인한다."""
    from opencrab.stores import factory

    url = "postgresql://u888@127.0.0.1:1/t888_test"
    try:
        assert factory._get_pg_engine(url).hide_parameters is True
    finally:
        factory._get_pg_engine(url).dispose()
        factory._get_pg_engine.cache_clear()


@pg_only
def test_pg_store_dsn_engines_hide_parameters():
    """DSN 문자열을 받은 저장소가 스스로 만든 엔진도 매개변수를 숨긴다."""
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore
    from opencrab.stores.pg_vector_store import PgVectorStore
    from opencrab.stores.sql_store import SQLStore

    schema = f"t888_{uuid.uuid4().hex[:10]}"
    admin = admin_engine()
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    url = scoped_url(schema)
    stores: list[Any] = []
    try:
        stores.append(SQLStore(url))
        stores.append(PGGraphStore(url, schema=schema))
        stores.append(PgDocStore(url, schema=schema))
        stores.append(PgVectorStore(url, embed, dim=3, collection_name="vecs888"))
        assert [type(s).__name__ for s in stores if s._engine.hide_parameters is not True] == []
    finally:
        for store in stores:
            with contextlib.suppress(Exception):
                store.close()
            with contextlib.suppress(Exception):
                store._engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


# ---------------------------------------------------------------------------
# 구조 검사: 새 생성 지점이 규칙을 빠뜨리지 않는다.
# ---------------------------------------------------------------------------


def _engine_calls_without_hide(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    bad: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if name != "create_engine":
            continue
        ok = any(kw.arg == "hide_parameters" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                 for kw in node.keywords)
        if not ok:
            bad.append(node.lineno)
    return bad


def test_every_product_create_engine_hides_parameters():
    files = sorted([*(ROOT / "opencrab").rglob("*.py"), *(ROOT / "scripts").rglob("*.py"),
                    *(ROOT / "apps").rglob("*.py")])
    assert files
    missing = {str(p.relative_to(ROOT)): lines for p in files if (lines := _engine_calls_without_hide(p))}
    assert missing == {}


def test_structure_check_detects_missing_keyword(tmp_path):
    sample = tmp_path / "sample.py"
    sample.write_text("import sqlalchemy as sa\n"
                      "a = sa.create_engine('sqlite://', hide_parameters=True)\n"
                      "b = sa.create_engine('sqlite://')\n"
                      "c = create_engine('sqlite://', hide_parameters=False)\n", encoding="utf-8")
    assert _engine_calls_without_hide(sample) == [3, 4]
