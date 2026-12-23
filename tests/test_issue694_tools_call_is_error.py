"""#694: both tools/call eras mark a tool failure with ``isError: true``.

The legacy path (``_handle_tools_call``) used to set ``isError`` only for a
partial ``pack_ingest``. A tool exception and a top-level ``{"error": ...}``
return went out as a success envelope. Both eras now use one judgment
function, ``opencrab.mcp.server._tool_result_is_error``.

The legacy envelope of a successful result stays byte-compatible (#136): it
has no ``isError`` key. The modern envelope always carries the key.

Cases, on both eras: normal, tool exception (generic and ``LookupError``
subclass), returned error dict (including the curated argument errors), and
partial ``pack_ingest``. Controls: a ``status: "partial"`` result of another
tool and non-dict results are not failures.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from opencrab.auth import bootstrap_local_user
from opencrab.common.json_transport import serialize_jsonrpc_response
from opencrab.mcp.http_app import create_app
from opencrab.mcp.tools._registry import ForbiddenArgumentError, ToolArgumentError
from opencrab.stores.sql_store import SQLStore

MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}

ERAS = ["legacy", "modern"]


@pytest.fixture
def server():
    """Dual-era server (default configuration)."""
    from opencrab.mcp.server import MCPServer

    with patch("opencrab.mcp.server.get_settings") as mock_cfg:
        mock_cfg.return_value = MagicMock(
            mcp_server_name="opencrab-test",
            mcp_server_version="0.0.1",
            mcp_protocol_versions=None,
        )
        return MCPServer()


def _call(server, era, name="t1", arguments=None):
    params = {"name": name, "arguments": arguments if arguments is not None else {}}
    if era == "modern":
        params["_meta"] = MODERN_META
    response = server.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    )
    assert "error" not in response, response
    return response["result"]


def _body(result):
    return json.loads(result["content"][0]["text"])


def _assert_failure(result, era):
    assert result["isError"] is True
    if era == "legacy":
        # Only the one field is added; no modern envelope field leaks in.
        assert set(result) == {"content", "isError"}


def _assert_success(result, era):
    if era == "legacy":
        assert set(result) == {"content"}
    else:
        assert result["isError"] is False


# ---------------------------------------------------------------------------
# Normal
# ---------------------------------------------------------------------------


class TestSuccess:
    @pytest.mark.parametrize("era", ERAS)
    def test_normal_result_is_not_an_error(self, server, era):
        with patch("opencrab.mcp.server.dispatch_tool", return_value={"ok": True}):
            result = _call(server, era)
        _assert_success(result, era)
        assert _body(result) == {"ok": True}

    @pytest.mark.parametrize("era", ERAS)
    def test_partial_pack_ingest_keeps_retry_acknowledgement(self, server, era):
        receipt = {"status": "partial", "node_errors": ["failed"], "retryable": True}
        with patch("opencrab.mcp.server.dispatch_tool", return_value=receipt):
            result = _call(server, era, name="pack_ingest")
        _assert_failure(result, era)
        assert _body(result) == receipt


# ---------------------------------------------------------------------------
# Error
# ---------------------------------------------------------------------------


class TestFailure:
    @pytest.mark.parametrize("era", ERAS)
    def test_tool_exception_sets_is_error(self, server, era):
        with patch("opencrab.mcp.server.dispatch_tool", side_effect=ValueError("backend-694")):
            result = _call(server, era)
        _assert_failure(result, era)
        # safe_tool_error body is unchanged: tool name and type name only.
        assert _body(result) == {"error": "t1 failed (ValueError)"}
        assert "backend-694" not in result["content"][0]["text"]

    @pytest.mark.parametrize("era", ERAS)
    def test_lookup_error_subclass_from_tool_sets_is_error(self, server, era):
        with patch("opencrab.mcp.server.dispatch_tool", side_effect=KeyError("k694")):
            result = _call(server, era)
        _assert_failure(result, era)
        assert _body(result) == {"error": "t1 failed (KeyError)"}

    @pytest.mark.parametrize("era", ERAS)
    def test_returned_error_dict_sets_is_error(self, server, era):
        payload = {"error": "denied", "pack_id": "p694"}
        with patch("opencrab.mcp.server.dispatch_tool", return_value=payload):
            result = _call(server, era)
        _assert_failure(result, era)
        assert _body(result) == payload

    @pytest.mark.parametrize("era", ERAS)
    @pytest.mark.parametrize("value", ["", None])
    def test_empty_error_value_is_still_a_failure(self, server, era, value):
        """The judgment reads the presence of the key, not the truth of its value."""
        with patch("opencrab.mcp.server.dispatch_tool", return_value={"error": value}):
            result = _call(server, era)
        _assert_failure(result, era)
        assert _body(result) == {"error": value}

    @pytest.mark.parametrize("era", ERAS)
    @pytest.mark.parametrize("exc_type", [ToolArgumentError, ForbiddenArgumentError])
    def test_curated_argument_error_sets_is_error(self, server, era, exc_type):
        with patch("opencrab.mcp.server.dispatch_tool", side_effect=exc_type("bad argument x694")):
            result = _call(server, era)
        _assert_failure(result, era)
        assert _body(result) == {"error": "bad argument x694"}

    def test_both_eras_return_the_same_failure_content(self, server):
        with patch("opencrab.mcp.server.dispatch_tool", side_effect=RuntimeError("r694")):
            legacy = _call(server, "legacy")
            modern = _call(server, "modern")
        assert legacy["content"] == modern["content"]
        assert legacy["isError"] is modern["isError"] is True


# ---------------------------------------------------------------------------
# Edge
# ---------------------------------------------------------------------------


class TestEdge:
    @pytest.mark.parametrize("era", ERAS)
    def test_partial_status_of_other_tool_without_error_is_not_an_error(self, server, era):
        with patch("opencrab.mcp.server.dispatch_tool", return_value={"status": "partial"}):
            result = _call(server, era, name="pack_create")
        _assert_success(result, era)

    @pytest.mark.parametrize("era", ERAS)
    def test_partial_status_with_top_level_error_is_an_error(self, server, era):
        """``pack_fork`` returns ``status: "partial"`` together with a
        top-level ``error`` (opencrab/pack/fork.py). The ``error`` key makes
        it a failure on both eras."""
        payload = {"status": "partial", "pack_id": "p694", "error": "alias conflict"}
        with patch("opencrab.mcp.server.dispatch_tool", return_value=payload):
            result = _call(server, era, name="pack_fork")
        _assert_failure(result, era)
        assert _body(result) == payload

    def test_legacy_success_envelope_is_byte_identical(self, server):
        """#136 byte-compat pin for a successful legacy result: the whole
        JSON-RPC response serialises to exactly the pre-#694 text."""
        with patch("opencrab.mcp.server.dispatch_tool", return_value={"ok": True, "n": 1}):
            response = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "t1", "arguments": {}},
                }
            )
        expected = (
            '{"jsonrpc": "2.0", "id": 9, "result": {"content": '
            '[{"type": "text", "text": "{\\"ok\\": true, \\"n\\": 1}"}]}}'
        )
        assert serialize_jsonrpc_response(response) == expected

    @pytest.mark.parametrize("era", ERAS)
    @pytest.mark.parametrize("value", [["error"], "error", None, {"errors": ["x"]}])
    def test_non_error_shapes_are_not_errors(self, server, era, value):
        """Only a dict with a top-level ``error`` key is a failure. A nested
        or plural key, a list, a string and None are ordinary results."""
        with patch("opencrab.mcp.server.dispatch_tool", return_value=value):
            result = _call(server, era)
        _assert_success(result, era)

    @pytest.mark.parametrize("era", ERAS)
    def test_both_eras_call_the_shared_judgment(self, server, era):
        """Both call sites ask the one function. Forcing it to True on a
        normal result must flip both envelopes."""
        with patch("opencrab.mcp.server.dispatch_tool", return_value={"ok": True}), patch(
            "opencrab.mcp.server._tool_result_is_error", return_value=True
        ) as judge:
            result = _call(server, era, name="pack_create")
        judge.assert_called_once_with("pack_create", {"ok": True})
        _assert_failure(result, era)


# ---------------------------------------------------------------------------
# Real tool through the HTTP transport (no dispatch patch)
# ---------------------------------------------------------------------------


@pytest.fixture
def bootstrapped(tmp_path):
    sql = SQLStore(f"sqlite:///{tmp_path}/opencrab.db")
    user_id, secret = bootstrap_local_user(sql)
    return sql, user_id, secret


@pytest.fixture
def client_dual(bootstrapped, tmp_path, monkeypatch):
    """Fixture pattern duplicated from tests/test_mcp_legacy_call_shape.py
    by the same policy: each file owns its axis independently."""
    from opencrab.config import get_settings
    from opencrab.mcp import tools as tools_pkg

    sql, _user_id, _secret = bootstrapped
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    monkeypatch.delenv("MCP_PROTOCOL_VERSIONS", raising=False)
    get_settings.cache_clear()
    context = MagicMock(side_effect=AssertionError("context must not be built"))
    monkeypatch.setattr(tools_pkg, "_get_context", context)
    yield TestClient(create_app())
    get_settings.cache_clear()


class TestLegacyOverHttp:
    def test_real_tool_error_dict_is_marked_on_legacy_http(self, client_dual, bootstrapped):
        """``ontology_query`` rejects a null ``limit`` with a returned error
        dict before it builds a context. A legacy client over HTTP now sees
        ``isError: true``."""
        _, _, secret = bootstrapped
        body = {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "ontology_query", "arguments": {"question": "q", "limit": None}},
        }
        resp = client_dual.post("/mcp", json=body, headers={"Authorization": f"Bearer {secret}"})
        assert resp.status_code == 200
        payload = resp.json()
        assert "error" not in payload
        result = payload["result"]
        assert set(result) == {"content", "isError"}
        assert result["isError"] is True
        assert _body(result) == {"error": "limit must be an integer >= 1"}
