"""도구 목록에는 짧은 글만 싣고 긴 글은 ``tool_search``로 조회한다 (#531).

- 목록의 글은 도구, 인자, 전체 크기의 상한을 넘지 않는다.
- 긴 글은 ``include_schema=true``인 조회에만 나온다. 응답의 키는 늘지 않는다.
- 긴 글만 바꿔도 카탈로그의 판이 바뀐다. 숨긴 도구의 긴 글은 드러나지 않는다.
"""

from __future__ import annotations

import copy
import dataclasses
import json
from unittest.mock import MagicMock, patch

import pytest

from opencrab.auth import Principal, principal_scope
from opencrab.mcp import tools
from opencrab.mcp.tools._registry import _REGISTRY, AccessTier, get_tool_catalog, tool
from tests.test_issue74_ingest_graph_parity import ALICE, mcp_ctx_from, stack  # noqa: F401 - 픽스처
from tests.test_mcp_protocol_2026 import MODERN_META

LOCAL = Principal(user_id="local-1", is_local=True, disabled=False)
REMOTE = Principal(user_id="remote-1", is_local=False, disabled=False)

# 연결마다 모델의 컨텍스트에 실리는 크기다. 넘으면 긴 내용을 ``@tool``의 ``details``나 ``argument_details``로 옮긴다.
TOOL_CHARS = 300
ARGUMENT_CHARS = 120
LIST_CHARS = 22_000

NAMES = [spec.name for spec in sorted(_REGISTRY.values(), key=lambda s: s.order)]
DETAILED = [name for name in NAMES if _REGISTRY[name].details or _REGISTRY[name].argument_details]


def _descriptions(schema, path=""):
    """스키마 안의 모든 인자 설명. ``description``이라는 이름의 인자와 섞이지 않게 속성만 따라간다."""
    for name, sub in schema.get("properties", {}).items():
        here = f"{path}.{name}" if path else name
        if "description" in sub:
            yield here, sub["description"]
        yield from _descriptions(sub, here)
        if isinstance(sub.get("items"), dict):
            yield from _descriptions(sub["items"], here + "[]")


def _request(principal, method, **params):
    with patch("opencrab.mcp.server.get_settings") as cfg:
        cfg.return_value = MagicMock(mcp_server_name="t", mcp_server_version="0", mcp_protocol_versions=None)
        from opencrab.mcp.server import MCPServer

        server = MCPServer()
    with principal_scope(principal):
        return server.handle_request({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})["result"]


def _call(principal, name, **arguments):
    return json.loads(_request(principal, "tools/call", name=name, arguments=arguments)["content"][0]["text"])


def _lists():
    """두 규약과 두 신분의 ``tools/list``."""
    for principal in (LOCAL, REMOTE):
        yield _request(principal, "tools/list")["tools"]
        yield _request(principal, "tools/list", _meta=MODERN_META)["tools"]


def _look_up(principal, name):
    """짧은 글과 서버 안내가 알려 주는 조회."""
    found = _call(principal, "tool_search", query=name, include_schema=True, limit=1)["tools"]
    return found[0] if found else None


# ───────────────────── 목록 ─────────────────────


def test_the_tool_list_stays_small():
    listed = _request(LOCAL, "tools/list")["tools"]
    assert [t["name"] for t in listed] == NAMES
    long = [t["name"] for t in listed if len(t["description"]) > TOOL_CHARS]
    long += [f"{t['name']}.{path}" for t in listed
             for path, text in _descriptions(t["inputSchema"]) if len(text) > ARGUMENT_CHARS]
    assert not long, "긴 글은 @tool의 details나 argument_details로 옮긴다"
    assert len(json.dumps(listed, ensure_ascii=False)) <= LIST_CHARS


def test_a_tool_with_details_names_the_way_to_read_them():
    for name in NAMES:
        short = _REGISTRY[name].schema["description"]
        assert short.endswith(" Details: tool_search.") == (name in DETAILED), name
    assert "include_schema=true" in _REGISTRY["tool_search"].schema["description"]
    for method, meta in (("initialize", {"protocolVersion": "2025-06-18"}), ("server/discover", {"_meta": MODERN_META})):
        assert "tool_search with query=<tool name>, include_schema=true and limit=1" in _request(
            LOCAL, method, **meta)["instructions"]


def test_the_list_never_carries_a_full_text():
    before = list(_lists())
    for name in NAMES:
        _look_up(LOCAL, name)
    assert list(_lists()) == before
    for listed in before:
        for entry in listed:
            spec = _REGISTRY[entry["name"]]
            texts = [entry["description"], *(text for _, text in _descriptions(entry["inputSchema"]))]
            assert not set(texts) & {spec.details, *spec.argument_details.values()}, entry["name"]
            assert set(entry) == {"name", "description", "inputSchema"}


# ───────────────────── 조회 ─────────────────────


@pytest.mark.parametrize("name", NAMES)
def test_the_lookup_returns_the_full_contract_of_that_tool(name):
    spec = _REGISTRY[name]
    found = _look_up(LOCAL, name)
    assert set(found) == {"name", "description", "access", "requires_write_lock", "inputSchema"}
    assert found["name"] == name
    assert found["description"] == (spec.details or spec.schema["description"])
    want = copy.deepcopy(spec.schema["inputSchema"])
    for argument, text in spec.argument_details.items():
        want["properties"][argument]["description"] = text
    assert found["inputSchema"] == want


def test_a_search_without_schemas_returns_short_texts():
    for found in _call(LOCAL, "tool_search")["tools"]:
        assert set(found) == {"name", "description", "access", "requires_write_lock"}
        assert found["description"] == _REGISTRY[found["name"]].schema["description"]


def test_a_search_matches_the_full_text_and_not_the_pointer():
    def names(query):
        return [t["name"] for t in _call(LOCAL, "tool_search", query=query)["tools"]]

    assert names("version_fork_unresolved_reference") == ["pack_fork"]
    assert names("tool_search") == ["tool_search"]


@pytest.mark.parametrize("change", [{"details": "zz full text"}, {"argument_details": {"pack_id": "zz full text"}}])
@pytest.mark.parametrize(("name", "hidden"), [("pack_publish", False), ("harness_promotion_apply", True)])
def test_a_full_text_moves_the_catalog_version_only_for_those_who_see_the_tool(monkeypatch, change, name, hidden):
    before = {p.user_id: get_tool_catalog(p)["fingerprint"] for p in (LOCAL, REMOTE)}
    monkeypatch.setitem(_REGISTRY, name, dataclasses.replace(_REGISTRY[name], **change))
    after = {p.user_id: get_tool_catalog(p)["fingerprint"] for p in (LOCAL, REMOTE)}
    assert after["local-1"] != before["local-1"]
    assert (after["remote-1"] == before["remote-1"]) is hidden
    if hidden:
        assert _look_up(REMOTE, name) is None
        assert _call(REMOTE, "tool_search", query="zz full")["total_matched"] == 0


@pytest.mark.parametrize("name", DETAILED)
def test_a_short_text_moves_the_catalog_version(monkeypatch, name):
    """배포로 목록이 바뀐 것을 ``catalog_version``으로 확인한다. 전체 글이 가리는 짧은 글도 센다."""
    spec, before = _REGISTRY[name], get_tool_catalog(LOCAL)["fingerprint"]
    changed = []
    for argument in (None, *spec.argument_details):
        schema = copy.deepcopy(spec.schema)
        (schema if argument is None else schema["inputSchema"]["properties"][argument])["description"] = "zz short"
        monkeypatch.setitem(_REGISTRY, name, dataclasses.replace(spec, schema=schema))
        changed.append(get_tool_catalog(LOCAL)["fingerprint"])
    assert before not in changed and len(set(changed)) == len(changed)


def test_a_full_text_for_an_argument_that_does_not_exist_fails_at_registration():
    schema = {"description": "x", "inputSchema": {"type": "object", "properties": {"a": {"type": "string"}}}}
    with pytest.raises(ValueError, match=r"unknown argument\(s\) \['b'\]"):
        tool("probe_531", schema, access=AccessTier.READ, order=9531, argument_details={"b": "x"})
    assert "probe_531" not in _REGISTRY


def test_a_client_with_the_short_list_can_look_up_and_call(stack):  # noqa: F811
    """목록에서 도구를 고르고, 상세를 조회하고, 그 스키마로 새 팩에 적재한다."""
    with patch.object(tools, "_get_context", return_value=mcp_ctx_from(stack)):
        listed = {t["name"]: t for t in _request(ALICE, "tools/list")["tools"]}
        assert "create_if_missing" in listed["pack_ingest"]["description"]
        full = _look_up(ALICE, "pack_ingest")
        assert "returns created=false" in full["description"]
        arguments = {"pack_id": "pack-531", "create_if_missing": True,
                     "nodes": [{"space": "concept", "node_type": "Entity", "node_id": "n1",
                                "properties": {"name": "N1", "entity_type": "other"}}]}
        assert set(arguments) <= set(full["inputSchema"]["properties"])
        assert set(full["inputSchema"]["required"]) <= set(arguments)
        done = _call(ALICE, "pack_ingest", **arguments)
        assert (done["created"], done["added_nodes"]) == (True, 1)
        assert "pack-531" in [p["pack_id"] for p in _call(ALICE, "content_pack_list")["packs"]]
