"""REST 응답은 저장소 예외 문장을 싣지 않는다(#895).

#168 규칙: 응답에는 고정 문구와 예외 형 이름만 싣는다. 원인은 운영 기록으로 간다. 운영 기록의 PostgreSQL
문장은 #892의 기록 정제기가 뺀다. 이 시험은 HTTP 응답 본문을 직렬화된 그대로 읽는다. 인증과 문맥은 FastAPI
의존성 override로 주입하고 lifespan은 돌리지 않는다.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import exc as sa_exc

from apps.api import main as api
from opencrab.auth import Principal

USER = "u895"


def _secret() -> str:
    return f"v895{uuid.uuid4().hex}"


def _pg_error(secret: str) -> sa_exc.DataError:
    """서버가 돌려준 형 변환 오류와 같은 모양의 예외. 첫 줄과 ``LINE`` 발췌에 값이 있다."""
    orig = psycopg2.errors.InvalidTextRepresentation(
        f'invalid input syntax for type integer: "{secret}"\n'
        f"LINE 1: SELECT CAST('{secret}' AS integer)\n"
    )
    try:
        raise orig
    except psycopg2.Error as caught:
        try:
            raise sa_exc.DataError("SELECT CAST(%(v)s AS integer)", None, caught) from caught
        except sa_exc.DataError as wrapped:
            return wrapped


def _errors() -> list[tuple[str, BaseException, str]]:
    """(이름, 예외, 응답에 나올 형 이름). 각 예외의 문장에 고유 표식이 있다."""
    plain_secret = _secret()
    pg_secret = _secret()
    return [
        (plain_secret, RuntimeError(f"row value {plain_secret} in SELECT * FROM nodes"), "RuntimeError"),
        (pg_secret, _pg_error(pg_secret), "DataError"),
    ]


class _RaisingGraph:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def export_nodes_scoped(self, *_a: Any, **_k: Any) -> Any:
        raise self._exc

    def export_edges_scoped(self, *_a: Any, **_k: Any) -> Any:
        raise self._exc


class _RaisingDocs:
    available = True

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def count_nodes_by_owner(self, _owner_id: str) -> int:
        raise self._exc

    def count_sources_by_user(self, _user_id: str) -> int:
        raise self._exc

    def count_audit_events(self, _subject_id: str, _event_type: str) -> int:
        raise self._exc

    def get_audit_log(self, *_a: Any, **_k: Any) -> Any:
        raise self._exc

    def log_event(self, *_a: Any, **_k: Any) -> None:
        return None


@pytest.fixture
def client(monkeypatch):
    principal = Principal(user_id=USER, is_local=False, disabled=False)
    auth = api.AuthContext(user_id=USER, tier="free", principal=principal)
    holder: dict[str, Any] = {}
    api.app.dependency_overrides[api.require_auth] = lambda: auth
    api.app.dependency_overrides[api.get_context] = lambda: holder["ctx"]
    monkeypatch.setattr(api, "read_scope", lambda _sql, _principal: {"pack-a"})
    # with 문을 쓰지 않으므로 lifespan(저장소 생성)은 돌지 않는다.
    test_client = TestClient(api.app, raise_server_exceptions=False)
    try:
        yield test_client, holder
    finally:
        api.app.dependency_overrides.pop(api.require_auth, None)
        api.app.dependency_overrides.pop(api.get_context, None)


def _ctx(*, graph: Any = None, docs: Any = None) -> Any:
    return SimpleNamespace(graph=graph, docs=docs, sql=object(), vector=None, hybrid=None)


@pytest.mark.parametrize("path, source", [("/api/nodes", "list_nodes"), ("/api/edges", "list_edges")])
def test_graph_view_500_carries_type_name_not_exception_text(client, caplog, path, source):
    test_client, holder = client
    for secret, exc, type_name in _errors():
        holder["ctx"] = _ctx(graph=_RaisingGraph(exc))
        caplog.clear()
        with caplog.at_level(logging.ERROR):
            response = test_client.get(path)
        assert response.status_code == 500
        assert secret not in response.text
        assert "LINE" not in response.text and "SELECT" not in response.text
        assert response.json() == {"detail": f"{source} failed ({type_name})"}
        # 원인은 운영 기록에 남는다. PostgreSQL 문장은 #892 정제기가 뺀다.
        assert f"{source} failed" in caplog.text and type_name in caplog.text
        if isinstance(exc, sa_exc.DataError):
            assert secret not in caplog.text
            assert "InvalidTextRepresentation" in caplog.text
        else:
            assert secret in caplog.text


@pytest.mark.parametrize("path, source", [("/api/nodes", "list_nodes"), ("/api/edges", "list_edges")])
@pytest.mark.parametrize("recheck", [False, True])
def test_graph_view_scope_failure_carries_type_name(client, monkeypatch, path, source, recheck):
    """목록을 읽기 전이나 읽은 뒤에 범위 조회가 실패해도 500 응답에 예외 문장을 싣지 않는다."""
    test_client, holder = client
    graph = Mock()
    graph.export_nodes_scoped.return_value = graph.export_edges_scoped.return_value = []
    holder["ctx"] = _ctx(graph=graph)
    for secret, exc, type_name in _errors():
        monkeypatch.setattr(api, "read_scope", Mock(side_effect=[{"pack-a"}, exc] if recheck else [exc]))
        response = test_client.get(path)
        assert response.status_code == 500
        assert secret not in response.text and "LINE" not in response.text
        assert response.json() == {"detail": f"{source} failed ({type_name})"}


def test_unexpected_fallback_error_still_returns_500(client):
    """대체 검색에서 LegFailedError가 아닌 예외가 나면 경고로 바꾸지 않는다."""
    from opencrab.ontology.query import QueryOutcome

    test_client, holder = client
    ctx = holder["ctx"] = _ctx()
    ctx.hybrid = Mock()
    ctx.hybrid.query.return_value = QueryOutcome([])
    ctx.records = Mock()
    secret = _secret()
    ctx.hybrid.keyword_search.side_effect = [[], RuntimeError(secret)]
    request = {"question": "거름망 점검", "pack_ids": ["pack-a"]}
    assert test_client.post("/api/query", json=request).status_code == 200
    response = test_client.post("/api/query", json=request)
    assert ctx.hybrid.keyword_search.call_count == 2
    assert response.status_code == 500 and secret not in response.text


def test_usage_detail_is_type_name_only(client, caplog):
    test_client, holder = client
    cases = [*_errors()]
    timeout_secret = _secret()
    cases.append((timeout_secret, TimeoutError(f"query timed out on {timeout_secret}"), "TimeoutError"))
    for secret, exc, type_name in cases:
        holder["ctx"] = _ctx(docs=_RaisingDocs(exc))
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="opencrab.api"):
            response = test_client.get("/api/usage")
        assert response.status_code == 200
        assert secret not in response.text and "LINE" not in response.text
        usage = response.json()["usage"]
        expected_status = "timeout" if type_name == "TimeoutError" else "error"
        for key in ("nodes", "vectors", "sources", "queries"):
            assert usage[key] == {"value": 0, "status": expected_status, "detail": type_name}, key
        assert "usage count failed" in caplog.text and type_name in caplog.text
        if isinstance(exc, sa_exc.DataError):
            assert secret not in caplog.text
            assert "InvalidTextRepresentation" in caplog.text
        else:
            assert secret in caplog.text


def test_classify_count_exc_survives_broken_str():
    """형 이름은 ``__str__`` 없이 만든다. 기록 실패가 집계 결과를 바꾸지 않는다."""

    class BrokenStrError(Exception):
        def __str__(self) -> str:
            raise RuntimeError("str failed")

    result = api._classify_count_exc(BrokenStrError())
    assert result.to_dict() == {"value": 0, "status": "error", "detail": "BrokenStrError"}


# ---------------------------------------------------------------------------
# 422와 MCP 좁은 catch: 이 저장소가 작성한 안내만 문장을 싣는다
# ---------------------------------------------------------------------------


class _RaisingConn:
    """레지스트리 연결. ``execute``가 이 시험 파일(저장소 패키지 밖)에서 예외를 올린다.

    드라이버가 저장된 값을 변환하다 ``ValueError``를 올리는 경우와 같은 출처다.
    """

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def __enter__(self) -> _RaisingConn:
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def execute(self, *_a: Any, **_k: Any) -> Any:
        raise self._exc


def _raising_sql(exc: BaseException) -> Any:
    return SimpleNamespace(_engine=SimpleNamespace(connect=lambda: _RaisingConn(exc),
                                                   begin=lambda: _RaisingConn(exc)))


def _stored_value_error() -> tuple[str, ValueError]:
    secret = _secret()
    return secret, ValueError(f"year 10000 is out of range: stored {secret}")


class _AuthorizingBuilder:
    """실제 인가 조회(``assert_writable`` -> ``get_pack``)를 부르는 대역. 빌더의 쓰기 전 인가와 같은 경로다."""

    def __init__(self, graph: Any, docs: Any, sql: Any, vec: Any = None) -> None:
        self._sql = sql

    def _authorize(self, pack_id: str) -> None:
        from opencrab.auth import current_principal
        from opencrab.pack.ownership import assert_writable

        assert_writable(self._sql, current_principal(), pack_id)

    def add_node(self, *_a: Any, pack_id: str, **_k: Any) -> Any:
        self._authorize(pack_id)

    def add_edge(self, *_a: Any, pack_id: str, **_k: Any) -> Any:
        self._authorize(pack_id)


@pytest.fixture
def write_client(client, monkeypatch):
    import opencrab.pack.ownership as ownership

    monkeypatch.setattr(ownership, "resolve_write_pack", lambda *_a, **_k: "pack-a")
    monkeypatch.setattr(api, "OntologyBuilder", _AuthorizingBuilder)
    return client


_NODE = {"space": "concept", "node_type": "Concept", "node_id": "n1", "properties": {}}
_EDGE = {"from_space": "concept", "from_id": "n1", "relation": "related_to",
         "to_space": "concept", "to_id": "n2", "properties": {}}


@pytest.mark.parametrize("path, body, source", [
    ("/api/nodes", _NODE, "add_node"),
    ("/api/edges", _EDGE, "add_edge"),
    ("/api/packs/pack-a/visibility", {"visibility": "public-read"}, "set_pack_visibility"),
])
def test_422_registry_value_error_carries_type_name(write_client, caplog, path, body, source):
    test_client, holder = write_client
    secret, exc = _stored_value_error()
    holder["ctx"] = _ctx(graph=object(), docs=object())
    holder["ctx"].sql = _raising_sql(exc)
    with caplog.at_level(logging.ERROR):
        response = test_client.post(path, json=body)
    assert response.status_code == 422
    assert secret not in response.text and "out of range" not in response.text
    assert response.json() == {"detail": f"{source} failed (ValueError)"}
    assert secret in caplog.text  # 원인은 운영 기록에 남는다


def test_422_ingest_registry_value_error_carries_type_name(write_client, monkeypatch):
    import opencrab.pack.ownership as ownership

    test_client, holder = write_client
    secret, exc = _stored_value_error()
    holder["ctx"] = _ctx(graph=object(), docs=object())
    holder["ctx"].sql = _raising_sql(exc)
    monkeypatch.setattr(ownership, "resolve_write_pack",
                        lambda sql, _principal, _pack_id, **_k: ownership.get_pack(sql, "pack-a"))
    response = test_client.post("/api/ingest", json={"text": "hello", "source_id": "s1"})
    assert response.status_code == 422
    assert secret not in response.text
    assert response.json() == {"detail": "ingest failed (ValueError)"}


def test_422_keeps_guidance_written_by_this_codebase(write_client):
    """대조군: 경계 식별 검사와 허용 값 검사의 안내 문장은 그대로 나간다."""
    test_client, holder = write_client
    holder["ctx"] = _ctx(graph=object(), docs=object())
    response = test_client.post("/api/nodes", json={**_NODE, "properties": {"owner_id": "someone-else"}})
    assert response.status_code == 422
    assert "server-derived identity fields cannot be supplied by the caller: properties.owner_id" in response.text
    response = test_client.post("/api/packs/pack-a/visibility", json={"visibility": "bogus"})
    assert response.status_code == 422
    assert "invalid visibility 'bogus'" in response.text


def test_grammar_guidance_survives():
    """대조군: 빌더가 부르는 문법 검사기의 오류는 이 저장소 프레임에서 오르므로 안내 문장이 그대로다."""
    from opencrab.grammar.validator import validate_node
    from opencrab.mcp.tools import client_error_text

    with pytest.raises(ValueError) as caught:
        validate_node("concept", "NotARealType").raise_node_grammar_error()
    text = client_error_text("add_node", caught.value)
    assert text == str(caught.value) and "NotARealType" in text


class _McpContext:
    def __init__(self, sql: Any) -> None:
        self.ctx = {"sql": sql, "builder": _AuthorizingBuilder(None, None, sql)}


@pytest.mark.parametrize("tool", ["ontology_add_node", "ontology_add_edge", "pack_publish"])
def test_mcp_narrow_catch_registry_value_error_carries_type_name(monkeypatch, tool):
    import opencrab.mcp.tools as tools_pkg
    import opencrab.pack.ownership as ownership
    from opencrab.auth import principal_scope
    from opencrab.mcp.tools import graph as graph_tools
    from opencrab.mcp.tools import pack as pack_tools

    secret, exc = _stored_value_error()
    mcp = _McpContext(_raising_sql(exc))
    monkeypatch.setattr(tools_pkg, "_get_context", lambda: mcp.ctx)
    monkeypatch.setattr(ownership, "resolve_write_pack", lambda *_a, **_k: "pack-a")
    principal = Principal(user_id=USER, is_local=False, disabled=False)
    with principal_scope(principal):
        if tool == "ontology_add_node":
            result = graph_tools.ontology_add_node("concept", "Concept", "n1", {})
        elif tool == "ontology_add_edge":
            result = graph_tools.ontology_add_edge("concept", "n1", "related_to", "concept", "n2", {})
        else:
            result = pack_tools.pack_publish("pack-a", "public-read")
    assert secret not in str(result)
    assert result["error"] == f"{tool} failed (ValueError)"


# ---------------------------------------------------------------------------
# client_error_text 단위
# ---------------------------------------------------------------------------


def test_client_error_text_origin_rule():
    from opencrab.common.graph_identity import NodeIdentityConflict
    from opencrab.mcp.tools import client_error_text
    from opencrab.pack.write_gate import reject_boundary_identity

    # 이 저장소 코드가 올린 예외: 문장을 돌려준다.
    with pytest.raises(ValueError) as caught:
        reject_boundary_identity({"properties": {"owner_id": "x"}})
    assert client_error_text("t", caught.value) == str(caught.value)

    # 이 파일(패키지 밖)에서 올린 예외: 형 이름이다. 이 저장소 형이어도 같다.
    for exc_type in (ValueError, NodeIdentityConflict):
        secret = _secret()
        try:
            raise exc_type(secret)
        except exc_type as outside:
            assert client_error_text("t", outside) == f"t failed ({exc_type.__name__})"

    # 추적이 없는 예외: 형 이름이다.
    assert client_error_text("t", ValueError(_secret())) == "t failed (ValueError)"


def test_client_error_text_survives_broken_str(monkeypatch):
    import opencrab.observability.error_origin as error_origin
    from opencrab.mcp.tools import client_error_text

    class BrokenStrError(ValueError):
        def __str__(self) -> str:
            raise RuntimeError("str failed")

    monkeypatch.setattr(error_origin, "raised_in_package", lambda _exc: True)
    assert client_error_text("t", BrokenStrError()) == "t failed (BrokenStrError)"


# ---------------------------------------------------------------------------
# 끝점 조회 예외 문장에 저장된 node_type 값이 없다
# ---------------------------------------------------------------------------


def test_sql_graph_lookup_node_type_hides_stored_value():
    from opencrab.common.graph_identity import GraphReadCapabilityUnavailable
    from opencrab.stores._sql_graph_base import _SqlGraphStoreBase

    secret = f"bad label {_secret()}"
    fake = SimpleNamespace(_available=True, _table=lambda name: name,
                           _fetch_one=lambda _sql, _params: (secret,))
    with pytest.raises(GraphReadCapabilityUnavailable) as caught:
        _SqlGraphStoreBase.lookup_node_type(fake, "n1")
    assert secret not in str(caught.value)
    assert str(caught.value) == "lookup_node_type: matched node 'n1' has an invalid node_type (str)"


# ---------------------------------------------------------------------------
# 구현 판정 처리: 출처 판정의 경계, 영수증 복사 자리, 시험이 닿지 않던 MCP 자리
# ---------------------------------------------------------------------------


def _raise_in(filename: str, body: str, arg: Any) -> BaseException:
    """``filename``을 파일 이름으로 단 프레임에서 예외를 올린다. 출처 판정의 경계를 시험한다."""
    namespace: dict[str, Any] = {}
    exec(compile(f"def f(e):\n    {body}\n", filename, "exec"), namespace)  # noqa: S102 - test-only code object
    try:
        namespace["f"](arg)
    except BaseException as caught:  # noqa: BLE001
        return caught
    raise AssertionError("no exception")


def test_origin_rule_file_name_boundaries(monkeypatch):
    from opencrab.mcp.tools import client_error_text
    from opencrab.observability.error_origin import _PACKAGE_ROOT

    inside = str(_PACKAGE_ROOT / "pack" / "t895_inside.py")
    assert client_error_text("t", _raise_in(inside, "raise e", ValueError("guidance"))) == "guidance"
    outside_names = [
        str(_PACKAGE_ROOT) + "_sibling/t895.py",
        str(_PACKAGE_ROOT.parent / "apps" / "t895.py"),
        str(_PACKAGE_ROOT / ".." / "apps" / "t895.py"),
        "<string>",
        "pack/t895_relative.py",
    ]
    # 의사 이름과 상대 경로는 작업 폴더로 풀지 않는다. 작업 폴더가 패키지 안이어도 밖으로 본다.
    monkeypatch.chdir(_PACKAGE_ROOT)
    for name in outside_names:
        exc = _raise_in(name, "raise e", ValueError(f"secret {_secret()}"))
        assert client_error_text("t", exc) == "t failed (ValueError)", name
    # 밖에서 올린 예외를 안에서 다시 올려도 출처는 밖이다.
    foreign = _raise_in(outside_names[1], "raise e", ValueError(f"secret {_secret()}"))
    assert client_error_text("t", _raise_in(inside, "raise e", foreign)) == "t failed (ValueError)"


from tests.test_issue74_ingest_graph_parity import ALICE, mcp_ctx_from, stack  # noqa: E402, F401 - fixture


class _ForeignStoreError:
    """이 시험 파일(패키지 밖)에서 저장소 예외를 올리는 대역. 패키지 밖 저장소 구현과 같은 출처다."""

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    def __call__(self, *_a: Any, **_k: Any) -> Any:
        raise self.exc


_RECEIPT_EDGE = {"from_space": "resource", "from_id": "doc1", "relation": "contains",
                 "to_space": "evidence", "to_id": "tu1", "pack_id": "pack-a"}
_INGEST_EDGE = {key: value for key, value in _RECEIPT_EDGE.items() if key != "pack_id"}


@pytest.fixture
def stack_client(stack, client, monkeypatch):  # noqa: F811 - the imported fixture
    import opencrab.mcp.tools as tools_pkg

    test_client, holder = client
    ctx = mcp_ctx_from(stack)
    monkeypatch.setattr(tools_pkg, "_get_context", lambda: ctx)
    holder["ctx"] = SimpleNamespace(**stack)
    auth = api.AuthContext(user_id=ALICE.user_id, tier="pro", principal=ALICE)
    api.app.dependency_overrides[api.require_auth] = lambda: auth
    from opencrab.auth import principal_scope

    with principal_scope(ALICE):
        yield test_client, stack


def test_edge_receipt_has_no_stored_node_type(stack_client):
    """실제 SQLite 그래프 행에 잘못된 node_type을 기록한다. REST와 MCP 엣지 영수증에 그 값이 없다."""
    from opencrab.mcp.tools import graph as graph_tools
    from opencrab.mcp.tools import pack as pack_tools

    test_client, stores = stack_client
    secret = f"Bad Label {_secret()}"
    stores["graph"].upsert_node("Document", "doc1", {"title": "Doc"})
    with stores["graph"]._conn as conn:  # noqa: SLF001 - write the corrupt stored state directly
        conn.execute("UPDATE graph_nodes SET node_type = ? WHERE node_id = ?", (secret, "doc1"))
    response = test_client.post("/api/edges", json=_RECEIPT_EDGE)
    assert response.status_code == 503, response.text  # #927
    assert secret not in response.text
    assert response.json()["detail"]["stores"]["graph"] == (
        "unavailable (endpoint type lookup failed: lookup_node_type: matched node 'doc1' "
        "has an invalid node_type (str))"
    )
    assert secret not in str(graph_tools.ontology_add_edge(**_RECEIPT_EDGE))
    assert secret not in str(pack_tools.pack_ingest("pack-a", edges=[_INGEST_EDGE]))


@pytest.mark.parametrize("route", ["rest", "mcp", "pack_ingest"])
def test_foreign_lookup_failure_receipt_carries_type_name(stack_client, monkeypatch, route):
    from opencrab.common.graph_identity import GraphReadCapabilityUnavailable
    from opencrab.mcp.tools import graph as graph_tools
    from opencrab.mcp.tools import pack as pack_tools

    test_client, stores = stack_client
    secret = _secret()
    monkeypatch.setattr(stores["graph"], "lookup_node_type",
                        _ForeignStoreError(GraphReadCapabilityUnavailable(f"stored {secret}")))
    if route == "rest":
        response = test_client.post("/api/edges", json=_RECEIPT_EDGE)
        assert response.status_code == 503  # #927
        assert secret not in response.text
        text = response.json()["detail"]["stores"]["graph"]
    elif route == "mcp":
        text = graph_tools.ontology_add_edge(**_RECEIPT_EDGE)["stores"]["graph"]
    else:
        text = pack_tools.pack_ingest("pack-a", edges=[_INGEST_EDGE])["edge_errors"][0]
    assert secret not in text and "GraphReadCapabilityUnavailable" in text


@pytest.mark.parametrize("route", ["rest", "pack_ingest"])
def test_foreign_graph_write_failure_receipt_carries_no_store_text(stack_client, monkeypatch, route):
    from opencrab.common.graph_identity import GraphWriteUnavailable
    from opencrab.mcp.tools import pack as pack_tools

    test_client, stores = stack_client
    secret = _secret()
    monkeypatch.setattr(stores["graph"], "upsert_node", _ForeignStoreError(GraphWriteUnavailable(f"stored {secret}")))
    if route == "rest":
        response = test_client.post("/api/ingest", json={"text": "body", "source_id": "src895"})
        assert response.status_code == 503, response.text
        text = response.json()["detail"]["stores"]["graph"]
        assert text == "unavailable (the graph refuses all writes)"
    else:
        result = pack_tools.pack_ingest("pack-a", text="body", source_id="src895", text_as_node=False)
        text = result["stores"]["graph"]
        assert text == "error: GraphWriteUnavailable"
    assert secret not in text


def test_mcp_legacy_write_source_foreign_value_error(stack_client, monkeypatch):
    from opencrab.mcp.tools import pack as pack_tools

    _test_client, _stack = stack_client
    secret = _secret()
    monkeypatch.setattr("opencrab.pack.source_writer.write_source", _ForeignStoreError(ValueError(f"stored {secret}")))
    result = pack_tools.pack_ingest("pack-a", text="body", source_id="src895", text_as_node=False)
    assert secret not in str(result)
    assert "src895 (evidence/TextUnit): _ingest_into_pack failed (ValueError)" in result["node_errors"]


def test_mcp_lever_simulate_foreign_and_authored(monkeypatch):
    from unittest.mock import MagicMock

    import opencrab.mcp.tools as tools_pkg
    from opencrab.mcp.tools import query as query_tools
    from opencrab.ontology.impact import ImpactEngine

    secret = _secret()
    impact = SimpleNamespace(lever_simulate=_ForeignStoreError(ValueError(f"stored {secret}")))
    monkeypatch.setattr(tools_pkg, "_current_read_scope", lambda _ctx: frozenset({"pack-a"}))
    monkeypatch.setattr(tools_pkg, "_get_context", lambda: {"impact": impact})
    assert query_tools.ontology_lever_simulate("lev-1", "raises", 0.5) == {
        "error": "ontology_lever_simulate failed (ValueError)"}
    # 대조군: 이 저장소가 쓴 방향 안내는 그대로다.
    monkeypatch.setattr(tools_pkg, "_get_context", lambda: {"impact": ImpactEngine(MagicMock())})
    assert "Invalid direction 'sideways'" in query_tools.ontology_lever_simulate("lev-1", "sideways", 0.5)["error"]
