"""#169: which requests the MCP server answers before it knows the user, and with what.

The table in ``docs/mcp-protocol-compat.md`` is the contract. A method that is not in the
table needs a user. A new method makes the first test fail until the table has it, or the
second test shows that it needs a user.
"""
from __future__ import annotations

import ast
import inspect
import json
import re
import textwrap
from pathlib import Path

import pytest

from opencrab.auth import current_principal
from opencrab.mcp import protocol
from opencrab.mcp import tools as tools_pkg
from opencrab.mcp.server import INSTRUCTIONS, MCPServer

_DOC = Path(__file__).resolve().parent.parent / "docs" / "mcp-protocol-compat.md"
_HEADING = "## 사용자가 정해지기 전에 답하는 요청 (#169)"
_NEEDS_USER = {"tools/list", "tools/call"}


def _listed():
    section = _DOC.read_text(encoding="utf-8").split(_HEADING, 1)[1].split("\n## ", 1)[0]
    return set(re.findall(r"^\| `([^`]+)` \|", section, re.M))


def _served():
    """Every method name that a dispatcher compares with ``method``."""
    names = set()
    for function in (MCPServer._dispatch, MCPServer._dispatch_modern):
        for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(function)))):
            if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == "method":
                names |= {c.value for part in node.comparators for c in ast.walk(part) if isinstance(c, ast.Constant)}
    return names


@pytest.fixture
def server(monkeypatch):
    """A server with no user. It fails the test when a request opens the stores."""
    monkeypatch.setattr(tools_pkg, "_get_context", lambda: pytest.fail("the request opened the stores"))
    with pytest.raises(LookupError):
        current_principal()
    return MCPServer()


def _ask(server, method, *, modern=False, **params):
    if modern:
        params["_meta"] = {
            protocol.META_PROTOCOL_VERSION: "2026-07-28",
            protocol.META_CLIENT_INFO: {"name": "t", "version": "0"},
            protocol.META_CLIENT_CAPABILITIES: {},
        }
    return server._handle_raw(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))


def test_every_served_method_is_in_the_table_or_needs_a_user():
    assert _served() == _listed() | _NEEDS_USER
    assert _listed().isdisjoint(_NEEDS_USER)


def test_only_the_methods_of_the_table_answer(server):
    answered = {
        method
        for method in _served() | {"resources/list", "prompts/list", "logging/setLevel"}
        for modern in (False, True)
        if "result" in _ask(server, method, modern=modern, name="ontology_query", arguments={})
    }
    assert answered == _listed()


def test_an_answer_holds_only_the_constants_of_the_server(server):
    """The name and version of the server, the protocol versions and the fixed instructions."""
    name = {"name": server._name, "version": server._version}
    initialize = _ask(server, "initialize", protocolVersion="2025-03-26")["result"]
    assert initialize == {
        "protocolVersion": "2025-03-26", "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": name, "instructions": INSTRUCTIONS,
    }
    assert _ask(server, "ping")["result"] == {"status": "ok", "server": server._name}
    discover = _ask(server, "server/discover", modern=True)["result"]
    assert discover == {
        "resultType": "complete", "supportedVersions": list(server._enabled_modern),
        "capabilities": {"tools": {}}, "instructions": INSTRUCTIONS, "ttlMs": protocol.DISCOVER_TTL_MS,
        "cacheScope": "public", "_meta": {protocol.META_SERVER_INFO: name},
    }


@pytest.mark.parametrize("modern", [False, True], ids=["legacy", "modern"])
def test_a_tool_that_exists_and_one_that_does_not_get_the_same_answer(server, modern):
    known = _ask(server, "tools/call", modern=modern, name="ontology_query", arguments={"question": "q"})
    unknown = _ask(server, "tools/call", modern=modern, name="no_such_tool", arguments={})
    listed = _ask(server, "tools/list", modern=modern)
    assert known["error"] == unknown["error"] == listed["error"], (known, unknown, listed)
    assert known["error"]["code"] == -32603


@pytest.mark.parametrize("line", [
    "{", "[]", "1", "{}", '{"id": 1}', '{"id": 1, "method": 5}', '{"id": 1, "method": "nope"}',
    '{"id": 1, "method": "tools/call", "params": {}}', '{"id": 1, "method": "tools/call", "params": [1]}',
    '{"id": 1, "method": "tools/list", "params": {"_meta": 5}}', '{"id": 1, "method": "server/discover"}',
])
def test_a_shape_error_names_no_tool(server, line):
    answer = server._handle_raw(line)
    if line == "{}":  # no method and no id: a notification has no answer
        assert answer is None
        return
    assert set(answer) == {"jsonrpc", "id", "error"}
    assert not [name for name in tools_pkg.TOOL_SCHEMAS if name in json.dumps(answer)]


def test_a_notification_has_no_answer(server):
    for method in _served() | {"notifications/initialized", "nope"}:
        for params in ({}, {"_meta": {protocol.META_PROTOCOL_VERSION: "2026-07-28"}}):
            assert server._handle_raw(json.dumps({"jsonrpc": "2.0", "method": method, "params": params})) is None
