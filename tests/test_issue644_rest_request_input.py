"""#644, #678: REST 요청 본문의 모르는 필드와 고립 서러게이트는 이유가 있는 422다.

요청 모델은 모르는 필드를 조용히 버렸다. 그래서 `pack_ids`를 `packs`로 잘못 적은 질의가 200으로
끝나고 호출자는 필터가 적용되지 않았다는 것을 알 수 없었다.

고립 서러게이트는 두 자리에서 500을 냈다. 모델이 거부한 값을 FastAPI의 기본 422 응답이 `input`에
되돌려 쓰다 실패했고, 모델이 보지 않는 자리(`metadata`의 키와 중첩 값)의 값은 저장된 뒤 그 행이
결과에 드는 모든 질의를 실패하게 했다.

시험은 실제 앱에 원래 바이트를 보내고, 거부한 요청이 어느 SQLite 행도 바꾸지 않는지 비교한다.
"""
from __future__ import annotations

import inspect
import json
import sys
import typing

import pytest
from fastapi.params import Depends as DependsParam

from tests.test_issue661_rejected_ingest_rows import (  # noqa: F401 -- 픽스처를 다시 쓴다
    _all_rows,
    _changed,
    _packs_of,
    _user,
    data_dir,
    rest,
)

# JSON 원문에 쓰는 이스케이프다. 파이썬 문자열로 만들면 요청을 만들 때 인코딩이 실패한다.
LONE = "\\ud800"
LONE_DETAIL = "Value error, request body must not contain lone surrogate code points"
TOKEN = "caller-token-644"

INGEST = {"text": "본문 644", "source_id": "src-644"}
QUERY = {"question": "본문 644"}
IMPACT = {"node_id": "n-644"}
NODE = {"space": "resource", "node_type": "Document", "node_id": "n-644", "properties": {"title": "t"}}
EDGE = {"from_space": "resource", "from_id": "a-644", "relation": "cites",
        "to_space": "resource", "to_id": "b-644"}
VISIBILITY = {"visibility": "private"}


@pytest.fixture
def api(rest, data_dir):  # noqa: F811
    client, ctx = rest
    user_id, headers = _user(ctx.sql, "caller")
    [pack_id] = _packs_of(ctx.sql, user_id)
    json_headers = {**headers, "Content-Type": "application/json"}

    class Api:
        def __init__(self):
            self.client, self.ctx, self.pack_id, self.headers = client, ctx, pack_id, headers

        def post(self, path, body, *, headers=json_headers):
            raw = body if isinstance(body, str) else json.dumps(body)
            return client.post(path.replace("PACK", pack_id), content=raw.encode("utf-8"), headers=headers)

        def refused(self, path, body):
            """422로 거부된 요청의 오류 목록. 행이 바뀌면 실패한다."""
            before = _all_rows(data_dir)
            response = self.post(path, body)
            assert response.status_code == 422, (response.status_code, response.text)
            assert _changed(before, _all_rows(data_dir)) == []
            errors = response.json()["detail"]
            assert isinstance(errors, list), errors
            assert all("input" not in error for error in errors)
            return errors

    return Api()


BODIES = [
    ("/api/ingest", INGEST),
    ("/api/query", QUERY),
    ("/api/impact", IMPACT),
    ("/api/nodes", NODE),
    ("/api/edges", EDGE),
    ("/api/packs/PACK/visibility", VISIBILITY),
]
BODY_IDS = ["ingest", "query", "impact", "nodes", "edges", "visibility"]


# ---------------------------------------------------------------------------
# #644: 모르는 필드
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path, body", BODIES, ids=BODY_IDS)
def test_unknown_field_is_refused_by_name(api, path, body):
    errors = api.refused(path, {**body, "packs": [TOKEN]})
    assert errors == [{
        "type": "extra_forbidden", "loc": ["body", "packs"], "msg": "Extra inputs are not permitted",
    }]


def test_every_unknown_and_missing_field_is_named_and_no_value_returns(api):
    """웹 적재 화면이 지금 보내는 모양(#217). 옛 응답은 본문 전체를 되돌려 주어 토큰이 실렸다."""
    body = {"source_type": "github", "access_token": TOKEN, "query": "q", "max_items": 25}
    response = api.post("/api/ingest", body)
    assert response.status_code == 422
    assert TOKEN not in response.text
    assert {(e["type"], e["loc"][-1]) for e in response.json()["detail"]} == {
        ("missing", "text"), ("extra_forbidden", "source_type"), ("extra_forbidden", "access_token"),
        ("extra_forbidden", "query"), ("extra_forbidden", "max_items"),
    }


def test_known_fields_still_answer_as_before(api):
    """대조군: 모델에 있는 필드를 모두 보낸 요청은 그대로 받는다."""
    ingest = api.post("/api/ingest", {**INGEST, "metadata": {"title": "제목", "k": ["v", {"n": 1}]}})
    assert ingest.status_code == 200, ingest.text
    assert set(ingest.json()) == {"source_id", "stores", "vector_id", "tier", "usage"}

    query = api.post("/api/query", {
        **QUERY, "spaces": ["evidence"], "limit": 5, "offset": 0, "graph_depth": 1,
        "pack_ids": [api.pack_id], "pack_family": None, "auto_pack": False, "include_unpackaged": False,
        "valid_at": None, "known_at": None, "known_seq": None, "epoch": None, "valid_window": None,
    })
    assert query.status_code == 200, query.text
    assert query.json()["pack_filter"]["pack_ids"] == [api.pack_id]

    for node_id in ("a-644", "b-644"):
        node = api.post("/api/nodes", {**NODE, "node_id": node_id, "pack_id": api.pack_id})
        assert node.status_code == 200, node.text
    edge = api.post("/api/edges", {**EDGE, "properties": {}, "pack_id": api.pack_id})
    assert edge.status_code == 200, edge.text
    impact = api.post("/api/impact", {"node_id": "a-644", "change_type": "update", "depth": 2})
    assert impact.status_code == 200, impact.text
    visibility = api.post("/api/packs/PACK/visibility", VISIBILITY)
    assert visibility.status_code == 200, visibility.text


# ---------------------------------------------------------------------------
# #678: 고립 서러게이트
# ---------------------------------------------------------------------------


def _with(body, field, raw_value):
    """``body``에 ``field``를 JSON 원문 값으로 넣은 본문 원문."""
    others = [f"{json.dumps(k)}: {json.dumps(v)}" for k, v in body.items() if k != field]
    return "{" + ", ".join([*others, f'"{field}": {raw_value}']) + "}"


@pytest.mark.parametrize(
    "path, body, field",
    [
        ("/api/ingest", INGEST, "text"),
        ("/api/ingest", INGEST, "source_id"),
        ("/api/query", QUERY, "question"),
        ("/api/query", QUERY, "pack_family"),
        ("/api/impact", IMPACT, "node_id"),
        ("/api/impact", IMPACT, "change_type"),
        ("/api/nodes", NODE, "node_id"),
        ("/api/nodes", NODE, "node_type"),
        ("/api/nodes", NODE, "pack_id"),
        ("/api/edges", EDGE, "from_id"),
        ("/api/edges", EDGE, "relation"),
        ("/api/packs/PACK/visibility", VISIBILITY, "visibility"),
    ],
)
def test_lone_surrogate_in_a_text_field_is_refused_at_that_field(api, path, body, field):
    [error] = api.refused(path, _with(body, field, f'"x{LONE}"'))
    # 필드 규칙이 잡으면 그 자리를, 필드 규칙이 지나치면 본문 검사가 본문을 가리킨다.
    assert error["loc"] == ["body", field] or (error["loc"], error["msg"]) == (["body"], LONE_DETAIL)


@pytest.mark.parametrize(
    "path, raw",
    [
        ("/api/ingest", _with(INGEST, "metadata", f'{{"{LONE}": 1}}')),
        ("/api/ingest", _with(INGEST, "metadata", f'{{"k": ["{LONE}"]}}')),
        ("/api/ingest", _with(INGEST, "metadata", f'{{"k": {{"n": "{LONE}"}}}}')),
        ("/api/ingest", _with(INGEST, "metadata", f'{{"title": "{LONE}"}}')),
        ("/api/query", _with(QUERY, "pack_ids", f'["{LONE}"]')),
        ("/api/query", _with(QUERY, "spaces", f'["{LONE}"]')),
        ("/api/query", _with(QUERY, "epoch", f'"{LONE}", "known_seq": 1')),
        ("/api/query", _with(QUERY, "valid_window", f'{{"{LONE}": 1}}')),
        ("/api/nodes", _with(NODE, "properties", f'{{"title": "t", "format": "{LONE}"}}')),
        ("/api/nodes", _with(NODE, "properties", f'{{"title": "t", "{LONE}": 1}}')),
        ("/api/edges", _with(EDGE, "properties", f'{{"k": "{LONE}"}}')),
        ("/api/versions", f'{{"{LONE}": 1}}'),
        ("/api/versions", f'{{"pack_id": "p", "items": [{{"kind": "{LONE}"}}]}}'),
        ("/api/versions", f'"{LONE}"'),
    ],
)
def test_lone_surrogate_anywhere_else_in_the_body_is_refused(api, path, raw):
    [error] = api.refused(path, raw)
    assert (error["type"], error["loc"][0]) in {("value_error", "body"), ("string_unicode", "body")}
    if error["type"] == "value_error":
        assert (error["loc"], error["msg"]) == (["body"], LONE_DETAIL)


@pytest.mark.parametrize("raw", [f'["{LONE}"]', f'"{LONE}"'])
@pytest.mark.parametrize("path, _body", BODIES, ids=BODY_IDS)
def test_a_body_that_is_not_an_object_is_refused(api, path, _body, raw):
    [error] = api.refused(path, raw)
    assert error["loc"] == ["body"]


def test_an_unknown_field_keeps_its_name_when_a_surrogate_is_also_present(api):
    errors = api.refused("/api/ingest", _with(INGEST, "packs", f'"{LONE}"'))
    assert [(e["type"], e["loc"]) for e in errors] == [("extra_forbidden", ["body", "packs"])]

    # 이름 자체에 고립 서러게이트가 있으면 그 글자만 ?로 적고, 함께 온 다른 필드의 이름도 남는다.
    raw = _with({**INGEST, "packs": 1}, f"x{LONE}", "1")
    errors = api.refused("/api/ingest", raw)
    assert sorted((e["type"], e["loc"][-1]) for e in errors) == [
        ("extra_forbidden", "packs"), ("extra_forbidden", "x?"),
    ]


def test_a_known_name_with_a_surrogate_is_not_the_known_field(api):
    errors = api.refused("/api/ingest", f'{{"text{LONE}": "a", "source_id": "src-644"}}')
    assert sorted((e["type"], e["loc"][-1]) for e in errors) == [
        ("extra_forbidden", "text?"), ("missing", "text"),
    ]


def test_a_missing_field_is_named_when_a_surrogate_is_elsewhere(api):
    errors = api.refused("/api/ingest", f'{{"metadata": {{"k": "{LONE}"}}}}')
    assert [(e["type"], e["loc"]) for e in errors] == [("missing", ["body", "text"])]


def test_a_surrogate_pair_is_ordinary_text(api, data_dir):  # noqa: F811
    """대조군: 짝이 맞는 이스케이프는 한 글자다. 저장되고, 저장된 뒤의 질의도 답한다."""
    raw = _with(INGEST, "metadata", '{"title": "\\ud83e\\udd80", "k": ["\\ud83e\\udd80"]}')
    response = api.post("/api/ingest", raw)
    assert response.status_code == 200, response.text
    assert "\U0001f980" in repr(_all_rows(data_dir))
    query = api.post("/api/query", QUERY)
    assert query.status_code == 200, query.text


def test_a_value_that_the_json_decoder_drops_never_reaches_the_server(api, data_dir):  # noqa: F811
    """같은 키가 두 번 오면 해석기가 마지막 값만 남긴다. 버린 값은 저장되지도 응답을 깨지도 않는다."""
    raw = f'{{"source_id": "src-644", "text": "{LONE}", "text": "마지막 값"}}'
    response = api.post("/api/ingest", raw)
    assert response.status_code == 200, response.text
    rows = repr(_all_rows(data_dir))
    assert "마지막 값" in rows
    assert "ud800" not in rows
    assert api.post("/api/query", {"question": "마지막 값"}).status_code == 200


# ---------------------------------------------------------------------------
# 입력 오류 응답
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_a_number_that_json_cannot_carry_is_refused_not_a_500(api, value):
    [error] = api.refused("/api/query", _with(QUERY, "limit", value))
    assert error["loc"] == ["body", "limit"]


def test_the_error_keeps_the_rule_and_drops_the_value(api):
    [error] = api.refused("/api/query", {**QUERY, "limit": 26})
    assert error == {
        "type": "less_than_equal", "loc": ["body", "limit"],
        "msg": "Input should be less than or equal to 25", "ctx": {"le": 25},
    }
    [error] = api.refused("/api/query", {**QUERY, "pack_family": "conv-"})
    assert error["loc"] == ["body", "pack_family"]
    assert "conv-" not in json.dumps(error)

    malformed = api.post("/api/query", '{"question": ')
    assert malformed.status_code == 422
    assert malformed.json()["detail"][0]["type"] == "json_invalid"


@pytest.mark.parametrize("path, body", [*BODIES, ("/api/versions", {})], ids=[*BODY_IDS, "versions"])
def test_the_token_check_still_comes_first(api, path, body):
    response = api.post(path, _with(body, "zz", f'"{LONE}"'), headers={"Content-Type": "application/json"})
    assert response.status_code == 401, response.text


def test_every_api_body_passes_the_shared_check(rest):  # noqa: F811
    """새 경로가 공통 기반이나 본문 검사를 빠뜨리면 실패한다. ``/mcp``는 별도 프로토콜이라 보지 않는다."""
    module = sys.modules["api_main_issue661"]
    checked = set()
    for route in module.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/"):
            continue
        hints = typing.get_type_hints(route.endpoint, include_extras=True)
        query = {field.name for field in route.dependant.query_params}
        for name, parameter in inspect.signature(route.endpoint).parameters.items():
            if isinstance(parameter.default, DependsParam) or name in query or f"{{{name}}}" in path:
                continue
            hint = hints[name]
            validators = [getattr(m, "func", None) for m in getattr(hint, "__metadata__", ())]
            assert (
                isinstance(hint, type) and issubclass(hint, module.ApiRequest)
            ) or module._check_body in validators, (path, name)
            checked.add(path)
    assert checked == {
        "/api/ingest", "/api/query", "/api/impact", "/api/nodes", "/api/edges", "/api/versions",
        "/api/claims/status",
        "/api/packs/{pack_id}/visibility",
    }
