"""도구는 틀린 인자 값을 말없이 받지 않는다(#1148).

틀린 값은 실행하기 전에 까닭을 적은 오류로 거부하고, 오류로 볼 수 없는 것은 응답의 경고로 알린다.
"""

from __future__ import annotations

import dataclasses
import json
import math
from unittest import mock

import pytest
from click.testing import CliRunner

from opencrab.auth import principal_scope
from opencrab.grammar.manifest import SPACES
from opencrab.mcp import tools
from opencrab.mcp.server import MCPServer
from opencrab.mcp.tools import _registry
from opencrab.ontology import impact as impact_mod
from opencrab.ontology import query as query_mod
from opencrab.ontology.impact import ImpactEngine
from opencrab.pack.ownership import VISIBILITIES
from opencrab.stores._source_integrity import source_range_from_record, strict_utf8_digest
from opencrab.versions import read_args
from tests._version_env import PACK
from tests._write_entry_env import Deployment
from tests.test_issue1092_provenance import _pack, _World

QUESTION = "나사 점검 습기 부품"


@pytest.fixture
def dep(tmp_path, monkeypatch):
    deployment = Deployment(tmp_path / "store", monkeypatch, "single")
    try:
        _World(deployment, tmp_path).load(_pack(tmp_path))
        deployment.context["impact"] = ImpactEngine(deployment.graph)
        yield deployment
    finally:
        deployment.close()


def call(dep, name, **arguments):
    """``tools/call`` 요청 하나를 보내고 도구 결과를 읽는다."""
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    with mock.patch.object(tools, "_get_context", lambda: dep.context), principal_scope(dep.principal):
        result = MCPServer().handle_request(request)["result"]
    return json.loads(result["content"][0]["text"])


# 도구, 인자, 오류 문장에 있어야 하는 글
REFUSED = [
    ("ontology_query", {"question": QUESTION, "spaces": ["Evidence"]}, "'spaces' item 0 must be one of ['subject'"),
    ("ontology_query", {"question": QUESTION, "spaces": "evidence"}, "'spaces' must be array"),
    ("ontology_query", {"question": QUESTION, "pack_ids": PACK}, "'pack_ids' must be array"),
    ("ontology_query", {"question": QUESTION, "use_fts": "false"}, "'use_fts' must be boolean"),
    ("ontology_query", {"question": QUESTION, "offset": -1}, "'offset' must be at least 0"),
    ("ontology_query", {"question": QUESTION, "offset": "1"}, "'offset' must be integer"),
    ("ontology_query", {"question": " \n\t"}, "question must have text"),
    ("ontology_list_nodes", {"space": "Evidence"}, "'space' must be one of ['subject'"),
    ("ontology_impact", {"node_id": "ev-full", "change_type": "remove"}, "'change_type' must be one of ['create'"),
    ("ontology_lever_simulate", {"lever_id": "l", "direction": "raises", "magnitude": -0.5}, "must be at least 0"),
    ("ontology_lever_simulate", {"lever_id": "l", "direction": "raises", "magnitude": 1.5}, "must be at most 1"),
    ("ontology_lever_simulate", {"lever_id": "l", "direction": "up", "magnitude": 1}, "'direction' must be one of"),
    ("tool_search", {"access": "owner"}, "'access' must be one of ['read', 'write', 'admin']"),
    ("tool_search", {"limit": 0}, "'limit' must be at least 1"),
    ("content_pack_list", {"min_nodes": "3"}, "'min_nodes' must be integer"),
]


@pytest.mark.parametrize(("name", "arguments", "text"), REFUSED)
def test_a_wrong_value_gets_an_error_that_tells_the_rule(dep, name, arguments, text):
    answer = call(dep, name, **arguments)
    assert text in answer["error"] and len(answer) == 1


def test_a_page_after_the_window_tells_why_it_is_empty(dep):
    ask = {"question": QUESTION, "pack_ids": [PACK], "limit": 2}
    last = call(dep, "ontology_query", offset=1, **ask)
    assert last["total"] == 1 and "offset" not in json.dumps(last.get("warnings"))
    answer = call(dep, "ontology_query", offset=2, **ask)
    assert answer["results"] == [] and answer["spaces_filter_warnings"] == answer["warnings"]
    assert "offset 2 is not less than limit 2" in answer["warnings"][-1]


def _small_cap(monkeypatch, cap):
    whole = query_mod._profile_for_query
    monkeypatch.setattr(query_mod, "_profile_for_query",
                        lambda *args: dataclasses.replace(whole(*args), rerank_limit=cap))


def test_a_limit_over_the_reranking_cap_tells_the_cap(dep, monkeypatch):
    assert query_mod._profile_for_query(QUESTION, 200, 1).rerank_limit == 80
    ask = {"question": QUESTION, "pack_ids": [PACK]}
    found = len(call(dep, "ontology_query", **ask)["results"])
    assert found > 2
    _small_cap(monkeypatch, found + 1)  # 결과가 상한에 닿지 않으면 말하지 않는다.
    assert "warnings" not in call(dep, "ontology_query", limit=found + 2, **ask)
    _small_cap(monkeypatch, found)  # 단계가 같은 수에서 멈췄을 수 있어 꼭 찬 목록도 알린다.
    assert [line for line in call(dep, "ontology_query", limit=found + 1, **ask)["warnings"] if "at most" in line]
    _small_cap(monkeypatch, 2)
    answer = call(dep, "ontology_query", limit=found, **ask)
    assert answer["total"] == 2
    assert [line for line in answer["warnings"] if "at most 2 results" in line]
    assert not [line for line in call(dep, "ontology_query", limit=2, **ask).get("warnings", []) if "at most" in line]


@pytest.mark.parametrize("name", ["ontology_list_nodes", "ontology_list_edges"])
def test_a_list_of_an_unavailable_pack_has_the_warning(dep, name):
    [absent] = call(dep, name, pack_id="no-such-pack")["warnings"]
    dep.recreate_pack(owner="other")
    answer = call(dep, name, pack_id=PACK)
    assert answer["total"] == 0 and answer["warnings"] == [absent]
    assert "pack_family_filter" not in answer


@pytest.mark.parametrize("name", ["ontology_list_nodes", "ontology_list_edges"])
def test_a_list_of_a_readable_pack_has_no_warning(dep, name):
    assert "warnings" not in call(dep, name, pack_id=PACK) and "warnings" not in call(dep, name)


TEXT = "가나 a다"  # 바이트 경계: 0, 3, 6, 7, 8, 11


@pytest.mark.parametrize(("asked", "nearest"), [
    ((0, 4), (0, 3)),  # 끝이 글자 안
    ((0, 1), (0, 3)),  # 첫 글자보다 짧음
    ((1, 5), (0, 6)),  # 시작이 글자 안
    ((4, 1), (3, 3)),
    ((8, 1), (8, 3)),  # 마지막 글자 안에서 끝남
    ((11, 5), (8, 3)),  # 끝을 넘은 시작
    ((99, 5), (8, 3)),
])
def test_a_wrong_range_gives_the_nearest_range(asked, nearest):
    record, locator = _source(TEXT)
    wrong = source_range_from_record(record, locator, [PACK], *asked)
    assert wrong["error"] == "invalid_source_range" and wrong["total_bytes"] == 11 and wrong["message"]
    assert (wrong["offset_bytes"], wrong["length_bytes"]) == nearest
    assert "error" not in source_range_from_record(record, locator, [PACK], *nearest)


def test_an_empty_source_has_no_nearest_range():
    record, locator = _source("")
    assert source_range_from_record(record, locator, [PACK], 0, 1) == {
        "error": "invalid_source_range", "total_bytes": 0, "message": "the source text is empty"}


def _source(text):
    digest = strict_utf8_digest(text)
    record = {
        "source_id": "s", "text": text, "metadata": {"pack_id": PACK},
        "_source_classification": {"source_id": "s", "text": text, "pack_id": PACK, "text_digest": digest,
                                   "complete": True, "state_kind": "complete"},
    }
    return record, {"version": "1", "source_id": "s", "pack_id": PACK, "source_digest": digest}


def test_the_range_tool_returns_the_nearest_range(dep):
    row = dep.docs.get_source_scoped_exact("ev-full", [PACK])
    locator = {"version": "1", "source_id": "ev-full", "pack_id": PACK, "source_digest": strict_utf8_digest(row["text"])}
    wrong = call(dep, "ontology_get_source_range", source_locator=locator, offset_bytes=0, length_bytes=1)
    assert wrong["error"] == "invalid_source_range" and wrong["message"]
    right = call(dep, "ontology_get_source_range", source_locator=locator,
                 offset_bytes=wrong["offset_bytes"], length_bytes=wrong["length_bytes"])
    assert right["text"] == row["text"][0]


# --- 등록된 도구 전부 --------------------------------------------------------------------

_SAMPLES = {"string": "글", "boolean": True, "integer": 3, "number": 0.5, "array": [], "object": {}, "null": None}
_FITS = {"integer": {"integer"}, "number": {"number", "integer"}}


def _wrong_values(schema):
    """이 스키마의 형이 아닌 값들. ``null``은 따로 본다."""
    types = [schema["type"]] if isinstance(schema["type"], str) else schema["type"]
    right = set().union(*(_FITS.get(name, {name}) for name in types))
    wrong = [value for name, value in _SAMPLES.items() if name not in right | {"null"}]
    if "array" in types and "type" in schema.get("items", {}):
        wrong += [[value] for value in _wrong_values(schema["items"])]
    return wrong


def _fits(schema):
    kind = schema["type"] if isinstance(schema["type"], str) else schema["type"][0]
    if "enum" in schema:
        return schema["enum"][0]
    return max(1, schema.get("minimum", 1)) if kind in ("integer", "number") else _SAMPLES[kind]


ARGUMENTS = [(name, key) for name, spec in sorted(_registry._REGISTRY.items())
             for key in spec.schema["inputSchema"].get("properties", {})]


@pytest.fixture
def calls(bind_test_principal, monkeypatch):
    """도구를 부르면 함수 대신 인자를 적는다. 권한과 write.lock은 이 시험의 대상이 아니다."""
    seen = []

    def send(name, /, **changed):
        spec = _registry._REGISTRY[name]
        fake = dataclasses.replace(spec, fn=lambda **kwargs: seen.append(kwargs) or {}, writes=False,
                                   access=_registry.AccessTier.READ, plan=None)
        schema = spec.schema["inputSchema"]
        arguments = {key: _fits(schema["properties"][key]) for key in schema.get("required", [])} | changed
        seen.clear()
        with monkeypatch.context() as patch:
            patch.setitem(_registry._REGISTRY, name, fake)
            try:
                _registry.dispatch_tool(name, arguments)
            except _registry.ToolArgumentError as exc:
                return seen[:], str(exc)
        return seen[:], None

    return send


@pytest.mark.parametrize(("name", "key"), ARGUMENTS)
def test_no_tool_runs_with_a_value_of_another_type(calls, name, key):
    schema = _registry._REGISTRY[name].schema["inputSchema"]
    ran, error = calls(name, **{key: _fits(schema["properties"][key])})
    assert error is None and ran  # 맞는 값은 도구에 닿는다.
    wrong = _wrong_values(schema["properties"][key])
    assert wrong
    for value in wrong:
        ran, error = calls(name, **{key: value})
        assert ran == [] and repr(key) in error, value
    ran, error = calls(name, **{key: None})
    if key in schema.get("required", []):
        assert ran == [] and repr(key) in error
    else:
        assert error is None and ran == calls(name)[0]  # null은 생략이다(#1177). 함수가 받는 것이 같다.


def test_a_whole_number_reaches_the_tool_as_an_integer(calls):
    [arguments], _ = calls("ontology_query", limit=5.0)
    assert arguments["limit"] == 5 and isinstance(arguments["limit"], int)
    [arguments], _ = calls("ontology_lever_simulate", magnitude=1.0)
    assert isinstance(arguments["magnitude"], float)
    assert calls("ontology_query", limit=5.5)[0] == []
    [arguments], _ = calls("tool_search", limit=2.0)  # The type is a list with null.
    assert isinstance(arguments["limit"], int)


@pytest.mark.parametrize("value", [math.nan, math.inf])
def test_a_number_must_be_finite(calls, value):
    assert calls("ontology_lever_simulate", magnitude=value)[0] == []


def test_an_empty_optional_name_means_what_it_meant(dep, calls):
    assert call(dep, "ontology_list_nodes", space="", pack_id=PACK)["total"] > 0
    assert call(dep, "tool_search", access="")["error"].startswith("access must be 'read'")
    assert "direction" in call(dep, "ontology_list_nodes", direction="")["error"]
    assert call(dep, "ontology_versions", mode="")["error"] == "invalid_mode"
    assert calls("ontology_lever_simulate", direction="")[0] == []  # 필수 인자의 빈 글자는 거부한다.


@pytest.mark.parametrize("value", [None, ""])
def test_a_change_type_that_says_nothing_is_the_default(dep, value):
    default = call(dep, "ontology_impact", node_id="ev-full")
    assert default["found"] and call(dep, "ontology_impact", node_id="ev-full", change_type=value) == default


@pytest.mark.parametrize(("name", "arguments"), [
    ("ontology_query", {"question": QUESTION}), ("ontology_list_nodes", {}), ("ontology_list_edges", {}),
    ("content_pack_list", {}), ("content_pack_list", {"query": PACK}), ("ontology_impact", {"node_id": "ev-full"}),
])
def test_null_for_each_optional_argument_gives_the_default_answer(dep, name, arguments):
    schema = _registry._REGISTRY[name].schema["inputSchema"]
    nulls = dict.fromkeys(key for key in schema["properties"] if key not in arguments)
    default = call(dep, name, **arguments)
    assert "error" not in default and call(dep, name, **nulls, **arguments) == default


def test_a_null_flag_saves_the_text_as_a_node(dep):
    answer = call(dep, "pack_ingest", pack_id=PACK, text="널 깃발의 글", source_id="null-flag", text_as_node=None)
    assert answer["status"] == "ok" and answer["evidence_node"] == "null-flag"
    assert dep.docs.get_source_scoped_exact("null-flag", [PACK]) is None  # 앞 형식의 원문 행이 아니다.


def test_the_log_has_the_argument_name_and_not_the_value(calls, caplog):
    calls("ontology_query", spaces=["secret-mark"], limit="secret-mark")
    [record] = [r for r in caplog.records if r.name == _registry.__name__]
    assert "'spaces'" in record.getMessage() and "'limit'" in record.getMessage()
    assert "secret-mark" not in record.getMessage()


def test_the_allowed_values_come_from_the_tables():
    def allowed(name, key):
        schema = _registry._REGISTRY[name].schema["inputSchema"]["properties"][key]
        return schema.get("items", schema)["enum"]

    assert allowed("ontology_query", "spaces") == allowed("ontology_list_nodes", "space") == list(SPACES)
    assert allowed("ontology_impact", "change_type") == list(impact_mod._CHANGE_TYPE_IMPACTS)
    assert allowed("ontology_lever_simulate", "direction") == list(impact_mod.LEVER_DIRECTIONS)
    assert allowed("tool_search", "access") == [*_registry.AccessTier, None]
    assert allowed("pack_publish", "visibility") == list(VISIBILITIES)
    assert allowed("ontology_versions", "mode") == list(read_args.MODES)
    assert allowed("ontology_versions", "axis") == list(read_args.AXES)


# --- 엔진, REST, CLI ---------------------------------------------------------------------


def test_the_engine_refuses_the_same_values():
    engine = ImpactEngine(mock.MagicMock(available=False))
    with pytest.raises(ValueError, match="Valid change types: create, update"):
        engine.analyse("n", "remove", pack_ids=[PACK])
    for magnitude in (-0.1, 1.1, math.nan):
        with pytest.raises(ValueError, match="from 0.0 to 1.0"):
            engine.lever_simulate("l", "raises", magnitude, pack_ids=[PACK])


def test_a_prediction_without_a_change_is_not_negative():
    graph = mock.MagicMock(available=True)
    graph.get_node_by_id_scoped.return_value = {"id": "l", "node_type": "Lever", "space": "lever"}
    graph.find_by_relations_scoped.side_effect = [
        [{"properties": {"id": "o"}, "relation_type": "lowers", "node_type": "Outcome"}], []]
    answer = ImpactEngine(graph).lever_simulate("l", "stabilizes", 0.5, pack_ids=[PACK])
    assert json.dumps(answer["predicted_outcome_changes"][0]["predicted_delta"]) == "0.0"


def _rest(dep, monkeypatch, path, body):
    from fastapi.testclient import TestClient

    import apps.api.main as api

    for name, store in (("make_graph_store", dep.graph), ("make_vector_store", dep.vec),
                        ("make_doc_store", dep.docs), ("make_sql_store", dep.sql)):
        monkeypatch.setattr(api, name, lambda _settings, store=store: store)
    monkeypatch.setattr(api, "HybridQuery", dep.make_hybrid)
    ctx = api._build_context()
    auth = api.AuthContext(user_id=dep.user_id, tier="free", principal=dep.principal)
    monkeypatch.setitem(api.app.dependency_overrides, api.get_context, lambda: ctx)
    monkeypatch.setitem(api.app.dependency_overrides, api.require_auth, lambda: auth)
    try:
        response = TestClient(api.app).post(path, json=body)
        return response.status_code, response.json()
    finally:
        ctx.records.close()


def test_rest_gives_the_same_answers(dep, monkeypatch):
    def ask(**body):
        return _rest(dep, monkeypatch, "/api/query", {"question": QUESTION, "pack_ids": [PACK], **body})

    assert ask(question=" \n")[0] == 422
    code, answer = ask(limit=2, offset=2)
    assert code == 200 and answer["results"] == [] and "offset 2 is not less than limit 2" in answer["warnings"][-1]
    code, answer = ask(spaces=["Evidence"])
    assert code == 200 and "no space has the name 'Evidence'" in answer["warnings"][0]
    assert "warnings" not in ask(spaces=["evidence"])[1]  # #1191
    code, answer = ask(spaces=["Evidence"], pack_ids=None, pack_family="missing")  # 찾을 팩이 없어도 말한다.
    assert code == 200 and "no space has the name 'Evidence'" in answer["warnings"][0]
    code, answer = _rest(dep, monkeypatch, "/api/impact", {"node_id": "ev-full", "change_type": "remove"})
    assert code == 422 and "Valid change types: create" in json.dumps(answer)
    assert _rest(dep, monkeypatch, "/api/impact", {"node_id": "ev-full", "change_type": "delete"})[0] == 200


def test_the_command_line_gives_the_same_answers(dep, monkeypatch):
    from types import SimpleNamespace

    import opencrab.auth as auth_mod
    import opencrab.cli as cli_mod

    stores = SimpleNamespace(vector=dep.vec, graph=dep.graph, doc=dep.docs, sql=dep.sql)
    monkeypatch.setattr(cli_mod, "_make_stores", lambda _cfg, **_kwargs: stores)
    monkeypatch.setattr(auth_mod, "require_local_principal", lambda: dep.principal)
    monkeypatch.setattr("opencrab.ontology.query.HybridQuery", dep.make_hybrid)

    def run(question, *options):
        return CliRunner().invoke(cli_mod.main, ["query", question, "--pack-id", PACK, "--json-output", *options])

    blank = run(" ")
    assert blank.exit_code == 2 and "it must have text" in blank.stderr
    late = run(QUESTION, "--limit", "2", "--offset", "2")
    assert json.loads(late.stdout) == [] and "warning: offset 2 is not less than limit 2" in late.stderr
    assert "no space has the name 'Evidence'" in run(QUESTION, "--spaces", "Evidence").stderr
    assert "warning: offset" not in run(QUESTION).stderr


def test_a_small_prediction_keeps_its_direction(dep):
    """#1464: 0은 영향이 없다는 뜻이다. 네 자리로 나오던 값은 그대로다."""
    for space, key in (("lever", "price"), ("outcome", "sales")):
        dep.mcp("ontology_add_node", pack_id=PACK, space=space, node_type=space.title(), node_id=key, properties={"name": key})
    dep.mcp("ontology_add_edge", pack_id=PACK, from_space="lever", from_id="price", relation="raises", to_space="outcome",
            to_id="sales")
    for magnitude, expected in ((0.0001, -0.0001), (0.00001, -0.00001), (0.012346, -0.0123), (0.0, 0.0)):
        got = dep.mcp("ontology_lever_simulate", lever_id="price", direction="lowers", magnitude=magnitude)
        assert [item["predicted_delta"] for item in got["predicted_outcome_changes"]] == [expected]


def test_a_prediction_is_zero_only_without_a_change():
    for action in impact_mod.LEVER_DIRECTIONS:
        for relation in impact_mod.LEVER_DIRECTIONS:
            still = "stabilizes" in (action, relation)
            for magnitude in (0.0, math.ulp(0.0), 1e-12, 1e-5):
                value = impact_mod._predict_delta(action, relation, magnitude)
                if still or not magnitude:
                    assert repr(value) == "0.0"
                else:
                    assert value and (value < 0) == ((action, relation).count("lowers") == 1)
    assert [impact_mod._predict_delta("optimizes", "raises", m) for m in (0.1, 1e-5, 3e-5)] == [0.08, 8e-06, 2.4e-05]


def test_the_details_of_ontology_versions_tell_what_a_call_needs(dep):
    """#1464: 설명의 조건과 실제 검사가 같다."""
    [tool] = dep.mcp("tool_search", query="ontology_versions", include_schema=True, limit=1)["tools"]
    assert "The first call needs mode, and mode=timeline needs axis." in tool["description"]
    assert f"limit is from 1 to {read_args.MAX_LIMIT} (default {read_args.DEFAULT_LIMIT})." in tool["description"]
    for arguments, error in (({}, "mode_required"), ({"mode": "timeline"}, "axis_required"),
                             ({"mode": "history", "limit": read_args.MAX_LIMIT + 1}, "invalid_limit")):
        assert dep.mcp("ontology_versions", **arguments)["error"] == error
    for mode in read_args.MODES:
        needed = {"axis": "recorded"} if mode == "timeline" else {}
        assert "error" not in dep.mcp("ontology_versions", mode=mode, limit=read_args.MAX_LIMIT, **needed)
