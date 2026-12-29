"""
OpenCrab MCP Server — stdio JSON-RPC implementation.

Implements the Model Context Protocol (MCP) over stdin/stdout so that
any MCP-compatible host (Claude Code, n8n, etc.) can use OpenCrab tools.

Protocol:
  - Transport: newline-delimited JSON over stdio
  - Methods handled: initialize, tools/list, tools/call
  - Each request:  {"jsonrpc":"2.0","id":N,"method":"...","params":{...}}
  - Each response: {"jsonrpc":"2.0","id":N,"result":{...}}
                or {"jsonrpc":"2.0","id":N,"error":{"code":-32XXX,"message":"..."}}

Reference: https://modelcontextprotocol.io/specification
"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

from opencrab.auth import current_principal
from opencrab.common.json_transport import serialize_jsonrpc_response, serialize_tool_result
from opencrab.config import get_settings
from opencrab.mcp import protocol
from opencrab.mcp.protocol import ProtocolValidationError
from opencrab.mcp.tools import (
    CONTEXT_CLOSE_SECONDS,
    ForbiddenArgumentError,
    ToolArgumentError,
    UnknownToolError,
    close_context,
    dispatch_tool,
    safe_tool_error,
    tools_for_principal,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# JSON-RPC error codes
# ---------------------------------------------------------------------------
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

# Shared between the legacy initialize response and the modern server/discover
# result (#136) -- the text is a static constant, not per-deployment state, so
# carrying it in both eras contradicts nothing.
INSTRUCTIONS = (
    "OpenCrab exposes the MetaOntology OS grammar. "
    "Use ontology_manifest to explore the full grammar, "
    "then add nodes/edges and query the ontology. "
    "Packs can hold texts in more than one language, and a question finds the texts "
    "in its own language best. When the answer can be in another language, "
    "ask again in that language. "
    "The tool descriptions are short. For the full contract of a tool, call "
    "tool_search with query=<tool name>, include_schema=true and limit=1."
)


def _is_partial_pack_ingest(name: str, result: Any) -> bool:
    """Return whether a pack ingest result needs retry acknowledgement."""
    return name == "pack_ingest" and isinstance(result, dict) and result.get("status") == "partial"


def _tool_result_is_error(name: str, result: Any) -> bool:
    """Return whether a tools/call result must carry ``isError: true``.

    Both protocol eras use this one judgment (#694). It covers both error
    channels the handlers use: a raised exception, which the call site turns
    into a top-level ``{"error": ...}`` dict, and a top-level
    ``{"error": ...}`` dict that a handler returns without raising (#136
    design 4.2.7). A partial pack_ingest also needs a retry acknowledgement
    (#446). The result stays in the content, so this is a tool result and
    not a JSON-RPC protocol error.
    """
    return (isinstance(result, dict) and "error" in result) or _is_partial_pack_ingest(
        name, result
    )


class MCPServer:
    """
    Minimal stdio MCP server compatible with Claude Code's MCP protocol.

    Usage:
        server = MCPServer()
        server.run()   # blocks forever, reading from stdin
    """

    def __init__(self) -> None:
        cfg = get_settings()
        self._name = cfg.mcp_server_name
        self._version = cfg.mcp_server_version
        # #136: dual-era version gates. ValueError -> RuntimeError here so
        # every entry point (stdio main(), `opencrab serve`, mcp_router()/
        # create_app, the apps/api import) refuses startup the same way
        # refuse_stale_shared_secret_env does. getattr keeps MagicMock-based
        # test settings (which predate the field) on the all-enabled default.
        try:
            self._enabled_modern, self._enabled_legacy = protocol.parse_enabled_versions(
                getattr(cfg, "mcp_protocol_versions", None)
            )
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    def run(self) -> None:
        """
        Main event loop: read JSON-RPC requests from stdin, write responses
        to stdout. Runs until EOF or interrupt. Then it closes the tool
        context (#590).
        """
        logger.info("OpenCrab MCP server starting (name=%s, version=%s)", self._name, self._version)
        try:
            self._read_loop()
        finally:
            close_context(CONTEXT_CLOSE_SECONDS)

    def _read_loop(self) -> None:
        for raw_line in sys.stdin:
            raw_line = raw_line.strip()
            if not raw_line:
                continue

            response = self._handle_raw(raw_line)
            if response is not None:
                text = serialize_jsonrpc_response(response) + "\n"
                stdout_buffer = getattr(sys.stdout, "buffer", None)
                if stdout_buffer is None:
                    sys.stdout.write(text)
                    sys.stdout.flush()
                else:
                    stdout_buffer.write(text.encode("utf-8"))
                    stdout_buffer.flush()

        logger.info("OpenCrab MCP server shutting down (EOF).")

    # ------------------------------------------------------------------
    # Request handling
    # ------------------------------------------------------------------

    def _handle_raw(self, raw: str) -> dict[str, Any] | None:
        """Parse a raw JSON line and return a JSON-RPC response dict."""
        if not raw or not raw.strip():
            return None

        try:
            request = json.loads(raw)
        except ValueError as exc:  # JSONDecodeError, or an integer with too many digits
            logger.error("Parse error: %s", exc)
            return self._error_response(None, PARSE_ERROR, f"Parse error: {exc}")
        except RecursionError:
            # #1010: the decoder recurses. One such line must not end the server.
            logger.error("Parse error: the request is nested too deep")
            return self._error_response(None, PARSE_ERROR, "Parse error: nested too deep")

        return self.handle_request(request)

    def handle_request(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """
        Transport-agnostic JSON-RPC handler.

        Accepts an already-parsed request dict and returns a response dict,
        or None for notifications (which must NOT be answered). Shared by the
        stdio loop (``_handle_raw``) and the HTTP transport (``http_app``).
        """
        # #1051: valid JSON can be a scalar or an array. An array gets here from stdio,
        # which has no batches, or as an item of an HTTP batch.
        if not isinstance(request, dict):
            return self._error_response(None, INVALID_REQUEST, "Invalid Request: the request must be a JSON object")

        # JSON-RPC notifications have no "id" field — must NOT be responded to
        is_notification = "id" not in request
        req_id = request.get("id")
        method = request.get("method")

        if not isinstance(method, str):
            if is_notification:
                return None
            return self._error_response(req_id, INVALID_REQUEST, "Missing or invalid 'method'.")

        params = request.get("params") or {}

        # ── modern era (2026-07-28): per-request _meta (#136) ─────────────
        if protocol.is_modern_request(method, params):
            return self._handle_modern(req_id, method, params, is_notification)

        # ── legacy era (initialize handshake; no modern version marker) ──
        if not self._enabled_legacy:
            # Legacy support switched off via MCP_PROTOCOL_VERSIONS. The
            # errors name the modern versions: legacy clients have no
            # fall-forward mechanism, so this message is the only diagnostic
            # they can surface (spec basic/versioning SHOULD).
            if is_notification:
                return None
            supported = ", ".join(self._enabled_modern) or "none"
            if method == "initialize":
                return self._error_response(
                    req_id,
                    INVALID_PARAMS,
                    "The initialize handshake is disabled on this server; send "
                    f"per-request _meta with a supported protocol version: {supported}",
                )
            return self._error_response(
                req_id,
                INVALID_PARAMS,
                "Protocol version metadata is required "
                f"('{protocol.META_PROTOCOL_VERSION}' in params._meta); "
                f"supported: {supported}",
            )

        try:
            result = self._dispatch(method, params)
        except KeyError as exc:
            if is_notification:
                logger.debug("Ignoring notification for unknown method '%s'", method)
                return None
            return self._error_response(req_id, METHOD_NOT_FOUND, str(exc))
        except ProtocolValidationError as exc:
            if is_notification:
                return None
            return self._error_response(req_id, INVALID_PARAMS, f"Invalid params: {exc}")
        except LookupError as exc:
            # #168: an unbound principal (no anonymous fallback, #143) must
            # produce the SAME error shape here as it does in
            # `_handle_tools_call` -- a fixed source token ("mcp", not the
            # per-request method name) so both tools/list and tools/call
            # yield byte-for-byte identical caller-facing text, never the
            # bare ContextVar repr `str(exc)` would otherwise expose.
            logger.exception("Unbound principal handling method '%s'", method)
            if is_notification:
                return None
            return self._error_response(req_id, INTERNAL_ERROR, safe_tool_error("mcp", exc))
        except Exception as exc:
            logger.exception("Internal error handling method '%s': %s", method, exc)
            if is_notification:
                return None
            return self._error_response(req_id, INTERNAL_ERROR, safe_tool_error(method, exc))

        # Notifications never get a response, even on success
        if is_notification:
            return None

        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        """Route a method to its handler."""
        if method == "initialize":
            return self._handle_initialize(params)
        elif method == "tools/list":
            return self._handle_tools_list(params)
        elif method == "tools/call":
            return self._handle_tools_call(params)
        elif method == "ping":
            return {"status": "ok", "server": self._name}
        elif method.startswith("notifications/"):
            # MCP notifications: silently acknowledge, no response needed
            logger.debug("Received notification: %s", method)
            return None
        else:
            raise KeyError(f"Method not found: '{method}'")

    # ------------------------------------------------------------------
    # Modern era (2026-07-28) -- #136
    # ------------------------------------------------------------------

    def _handle_modern(
        self, req_id: Any, method: str, params: Any, is_notification: bool
    ) -> dict[str, Any] | None:
        """Serve one modern-era request (per-request ``_meta``; stateless).

        Body-side validation only: the HTTP transport runs its header
        validation BEFORE handle_request is reached (issue #136 design
        §4.3.1), and stdio has no header layer, so a metadata-less
        ``server/discover`` reports -32602 here (stdio) but -32020 at the
        HTTP layer. Notifications are never answered, whatever the outcome.
        """
        fault = protocol.validate_modern(params, self._enabled_modern)
        if fault is not None:
            if is_notification:
                return None
            return self._error_response(req_id, fault.code, fault.message, fault.data)

        if method.startswith("notifications/"):
            logger.debug("Received modern notification: %s", method)
            return None

        try:
            result = self._dispatch_modern(method, params)
        except UnknownToolError as exc:
            # Modern contract (spec server/tools "Error Handling"): an
            # unknown tool is Invalid Params (-32602). The legacy era keeps
            # its historical -32601 mapping; #150's hidden-vs-removed
            # indistinguishability holds in both (same code either way).
            if is_notification:
                return None
            return self._error_response(req_id, INVALID_PARAMS, str(exc))
        except KeyError as exc:
            if is_notification:
                return None
            return self._error_response(req_id, METHOD_NOT_FOUND, str(exc))
        except ProtocolValidationError as exc:
            if is_notification:
                return None
            return self._error_response(req_id, INVALID_PARAMS, f"Invalid params: {exc}")
        except LookupError as exc:
            # #168: same fixed-source shape as `handle_request`'s LookupError
            # branch, so an unbound principal answers identically whichever
            # era or method (tools/list vs tools/call) hit it.
            logger.exception("Unbound principal handling modern method '%s'", method)
            if is_notification:
                return None
            return self._error_response(req_id, INTERNAL_ERROR, safe_tool_error("mcp", exc))
        except Exception as exc:
            logger.exception("Internal error handling modern method '%s': %s", method, exc)
            if is_notification:
                return None
            return self._error_response(req_id, INTERNAL_ERROR, safe_tool_error(method, exc))

        if is_notification:
            return None
        # Per-response identity (spec basic/index: servers SHOULD include
        # serverInfo in every result's _meta -- results only, never errors).
        result.setdefault("_meta", {})[protocol.META_SERVER_INFO] = {
            "name": self._name,
            "version": self._version,
        }
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _dispatch_modern(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "server/discover":
            return self._handle_discover()
        if method == "tools/list":
            return self._modern_tools_list(params)
        if method == "tools/call":
            return self._modern_tools_call(params)
        # initialize/ping were removed in 2026-07-28 -- they fall through
        # here and surface as METHOD_NOT_FOUND on the modern era.
        raise KeyError(f"Method not found: '{method}'")

    def _handle_discover(self) -> dict[str, Any]:
        """``server/discover`` (2026-07-28: servers MUST implement).

        ``supportedVersions`` lists MODERN versions only: it is the set a
        client may put into per-request ``_meta``, and a legacy version
        there would be the exact contradiction validate_modern rejects.
        Legacy support is discoverable through the initialize path itself.
        The response is identical for every caller (no user data), so
        cacheScope is "public".
        """
        return {
            "resultType": "complete",
            "supportedVersions": list(self._enabled_modern),
            # No listChanged: the tool registry is import-time-static, so
            # advertising change notifications would be untrue (#136 scope).
            "capabilities": {"tools": {}},
            "instructions": INSTRUCTIONS,
            "ttlMs": protocol.DISCOVER_TTL_MS,
            "cacheScope": "public",
        }

    def _modern_tools_list(self, params: dict[str, Any]) -> dict[str, Any]:
        """tools/list with the 2026-07-28 CacheableResult contract.

        cacheScope MUST stay "private": #150 scopes the list per principal,
        and a "public" hint would let a shared cache serve the local
        principal's admin tools to remote callers. Single page (the registry
        is small) with no ``nextCursor``; this server never mints a cursor,
        so any presented cursor is invalid (-32602 via TypeError).
        """
        if params.get("cursor") is not None:
            raise ProtocolValidationError(
                "unknown cursor: this server returns the complete tool list in a single page"
            )
        return {
            "resultType": "complete",
            "tools": tools_for_principal(current_principal()),
            "ttlMs": protocol.TOOLS_LIST_TTL_MS,
            "cacheScope": "private",
        }

    def _modern_tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        # PR reviews R2/R4/R5: malformed call shape (non-string/empty name,
        # present non-object arguments -- explicit JSON null included) is a
        # protocol error (-32602), raised BEFORE dispatch_tool so no tool
        # ever runs on it. The checks live in
        # protocol.validate_tools_call_params, shared with the HTTP
        # notification pre-check; TypeError keeps the historical -32602
        # mapping and exact message. #251 pointed the legacy path at this
        # same validator (it used to run a bare truthiness check on `name`);
        # the eras now differ only in legacy's falsy-`arguments` carve-out,
        # which lives in _handle_tools_call, never in the validator.
        fault = protocol.validate_tools_call_params(params)
        if fault is not None:
            raise ProtocolValidationError(fault.message)
        name = params["name"]
        arguments = params.get("arguments") or {}
        try:
            result = dispatch_tool(name, arguments)
        except UnknownToolError:
            raise
        except (ForbiddenArgumentError, ToolArgumentError) as exc:
            # #168: a narrow catch of dispatch_tool's own curated exception
            # type (see its docstring) -- its message names only the
            # CLIENT'S OWN rejected argument (e.g. "subject_id"), never a
            # backend value, a path, or an internal repr. Kept unchanged
            # per design's principle that a narrow catch of a specific,
            # already-reviewed exception type may keep its own message.
            # #627: ToolArgumentError는 인자 이름이 inputSchema와 맞지 않을 때
            # dispatch_tool이 도구 함수를 부르기 전에 던진다. 메시지는 도구
            # 이름, 거부된 인자 이름, 스키마 밖 이름이 있으면 그 도구가 받는
            # 인자 이름을 담는다. TypeError 전체를 받지 않으므로 도구 본문이
            # 던진 TypeError는 아래 일반 처리로 간다.
            result = {"error": str(exc)}
        except LookupError as exc:
            if type(exc) is LookupError:
                # #168: an unbound principal (a BARE LookupError, from
                # current_principal()'s ContextVar.get()) must produce the
                # SAME error shape (and the SAME JSON-RPC error envelope) as
                # tools/list -- never the 200-success `{"error": ...}` shape
                # below. Re-raise so `_handle_modern`'s dedicated
                # `except LookupError` branch (fixed source token "mcp")
                # handles it, instead of this call site's own
                # `except Exception` wrapping it into a false-success result.
                raise
            # A LookupError SUBCLASS (e.g. KeyError) raised by a tool's own
            # logic is a tool bug, not an unbound principal -- it belongs in
            # the generic tool-error envelope below, same as
            # `_handle_tools_call`'s equivalent branch.
            logger.warning("Tool '%s' raised: %s", name, exc)
            result = {"error": safe_tool_error(name, exc)}
        except Exception as exc:
            logger.warning("Tool '%s' raised: %s", name, exc)
            result = {"error": safe_tool_error(name, exc)}
        # The legacy path uses the same judgment (#694).
        content_text = serialize_tool_result(result)
        return {
            "resultType": "complete",
            "content": [{"type": "text", "text": content_text}],
            "isError": _tool_result_is_error(name, result),
        }

    # ------------------------------------------------------------------
    # Method handlers
    # ------------------------------------------------------------------

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        """
        Respond to the MCP initialize handshake.

        Returns server capabilities and protocol version.
        """
        requested = params.get("protocolVersion")
        if requested in self._enabled_legacy:
            # A supported legacy version is honoured verbatim -- the
            # 2024-11-05 (stdio) and 2025-03-26 (Streamable HTTP) handshakes
            # keep working unchanged.
            negotiated = requested
        elif requested is None and "2024-11-05" in self._enabled_legacy:
            # Pre-#136 fallback kept for version-less clients.
            negotiated = "2024-11-05"
        else:
            # Unknown (or modern-only) version: never echo blindly (#136
            # principle 1). Offer the newest legacy version this server
            # actually serves; per the legacy negotiation rule the client
            # decides whether to proceed or disconnect.
            negotiated = self._enabled_legacy[0]
        return {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {"listChanged": False},
            },
            "serverInfo": {
                "name": self._name,
                "version": self._version,
            },
            "instructions": INSTRUCTIONS,
        }

    def _handle_tools_list(self, params: dict[str, Any]) -> dict[str, Any]:
        """Return the MCP tools visible to the caller (#150).

        Scoped by the caller's ``current_principal()`` -- bound upstream by
        the transport (``opencrab/mcp/http_app.py``'s per-request token
        verification, or ``opencrab/mcp/server.py``'s/``opencrab/cli.py``'s
        stdio local-user binding) before ``handle_request`` is ever called.
        Fail-closed like ``dispatch_tool``: with no principal bound,
        ``current_principal()`` raises ``LookupError`` rather than falling
        back to "show everything" -- there is no anonymous fallback (#143).

        This is the list-side half of #150's tool exposure control; the
        call-side half is ``dispatch_tool``'s own independent access-tier
        check (see ``opencrab.mcp.tools._registry.dispatch_tool``) -- hiding
        a tool here does not, by itself, stop ``tools/call`` from reaching
        it, so that check exists and is NOT skipped just because this
        method already filtered the list.
        """
        return {"tools": tools_for_principal(current_principal())}

    def _handle_tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        """
        Execute a tool and return the result.

        Expected params: {"name": "tool_name", "arguments": {...}}

        #251: the call shape goes through the SAME
        ``protocol.validate_tools_call_params`` the modern era uses, with
        exactly one carve-out (below). Before this, the only check was a
        bare ``if not name``, so a non-string name and a non-object
        ``arguments`` travelled into ``dispatch_tool`` and died there --
        an unhashable registry key, or ``**`` on a non-mapping -- and the
        generic ``except Exception`` below wrapped that internal TypeError
        into a JSON-RPC *success* envelope. The safety rule this alignment
        obeys: no input that currently makes a tool RUN changes behaviour.
        The rejected shapes never reached a tool body.
        """
        # The carve-out: a present but FALSY non-object ``arguments``
        # (null/[]/0/0.0/false/"") is normalised to {} and the tool runs
        # today, so a client serialising an absent optional as JSON null
        # keeps working. Aligning that would break a call that works, so
        # legacy keeps it (#251: the legacy path stays). Normalising here (on
        # a copy -- the caller's dict is never mutated) rather than
        # flagging the shared validator keeps opencrab/mcp/protocol.py the
        # single strict source for the modern era.
        if not isinstance(params, dict):
            raise ProtocolValidationError("params must be an object in tools/call.")
        if (
            "arguments" in params
            and not isinstance(params["arguments"], dict)
            and not params["arguments"]
        ):
            params = {**params, "arguments": {}}
        fault = protocol.validate_tools_call_params(params)
        if fault is not None:
            # ProtocolValidationError keeps handle_request's historical
            # -32602 mapping and its single "Invalid params: " prefix, same
            # as _modern_tools_call.
            raise ProtocolValidationError(fault.message)

        name = params["name"]
        arguments = params.get("arguments") or {}

        try:
            result = dispatch_tool(name, arguments)
        except UnknownToolError:
            # Genuinely unregistered tool name — surface as JSON-RPC
            # METHOD_NOT_FOUND. Any OTHER exception (including a KeyError
            # raised incidentally by a tool's own logic) falls through to
            # the generic envelope below instead of being misreported as
            # "method not found".
            raise
        except (ForbiddenArgumentError, ToolArgumentError) as exc:
            # #168: same rationale as `_modern_tools_call`'s equivalent
            # catch -- a narrow catch of dispatch_tool's own curated
            # exception type, whose message names only the client's own
            # rejected argument. Kept unchanged. #627: ToolArgumentError도
            # 같은 이유로 여기서 받는다(`_modern_tools_call`의 같은 catch 참고).
            result = {"error": str(exc)}
        except LookupError as exc:
            if type(exc) is LookupError:
                # #168: same rationale as `_modern_tools_call` -- let an
                # unbound principal (a BARE LookupError, from
                # current_principal()'s ContextVar.get()) reach
                # `handle_request`'s dedicated `except LookupError` branch
                # (fixed source token "mcp") instead of this call site's own
                # `except Exception` turning it into a false JSON-RPC
                # *success* envelope with the raw ContextVar repr inside.
                raise
            # A LookupError SUBCLASS (e.g. KeyError) raised by a tool's own
            # logic is a different problem: a tool bug, not an unbound
            # principal. Re-raising it would let it fall through
            # `_dispatch`'s outer `except KeyError` and be misreported as
            # JSON-RPC METHOD_NOT_FOUND. It belongs in the same generic
            # tool-error envelope as any other tool exception.
            logger.warning("Tool '%s' raised: %s", name, exc)
            result = {"error": safe_tool_error(name, exc)}
        except Exception as exc:
            logger.warning("Tool '%s' raised: %s", name, exc)
            result = {"error": safe_tool_error(name, exc)}

        # MCP content format: wrap result in a content list.
        # #694: a tool failure and a partial pack_ingest add `isError: true`,
        # with the same judgment as `_modern_tools_call`. Every enabled legacy
        # version defines the optional `isError` field. A successful result
        # keeps the #136 byte-compatible envelope: no `isError` key, which
        # the specification reads as false.
        content_text = serialize_tool_result(result)
        response = {
            "content": [
                {
                    "type": "text",
                    "text": content_text,
                }
            ]
        }
        if _tool_result_is_error(name, result):
            response["isError"] = True
        return response

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _error_response(
        req_id: Any, code: int, message: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": error,
        }


# ---------------------------------------------------------------------------
# Standalone entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Start the stdio MCP server.

    Reachable two ways -- ``opencrab serve --transport stdio`` and
    ``python -m opencrab.mcp.server`` -- so the auth boundary has to live
    here, not only in cli.py. Both go through the same two guards in
    ``opencrab.auth`` (#145): refuse leftover shared-secret env vars, and
    bind the local user as the principal for the process's whole lifetime.
    stdio has no per-request identity; its trust boundary is the OS process.
    """
    import io
    import logging

    # Force UTF-8 on Windows stdio — prevents Korean/CJK from becoming surrogates
    if hasattr(sys.stdin, "buffer"):
        sys.stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(
            sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True
        )

    logging.basicConfig(
        level=logging.WARNING,  # keep stderr quiet while serving MCP on stdio
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )

    from opencrab.auth import (
        maybe_bootstrap_on_empty,
        principal_scope,
        refuse_stale_shared_secret_env,
        require_local_principal,
    )

    try:
        refuse_stale_shared_secret_env()
        # #245: opt-in auto-bootstrap (OPENCRAB_BOOTSTRAP_ON_EMPTY=1) runs
        # first and returns a Principal directly when it finds or creates
        # one; off (the default) or a delegate case returns None, falling
        # through to the unchanged require_local_principal() diagnostic.
        principal = maybe_bootstrap_on_empty() or require_local_principal()
    except RuntimeError as exc:
        # stdout is the JSON-RPC channel -- diagnostics go to stderr only.
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc

    # #147 §3.11: refuse to start when the graph holds pack_ids the `packs`
    # registry has never heard of -- read scoping resolves against the
    # registry, so an unregistered pack_id would be silently invisible to
    # every caller, including its own owner. Built directly via the store
    # factory (not opencrab.mcp.tools._get_context) so this standalone
    # entry point does not pay for the vector/doc/billing stores tool
    # dispatch doesn't need yet, and closed again immediately after -- the
    # first tools/call still builds its own long-lived stores lazily.
    from opencrab.config import get_settings
    from opencrab.pack.read_scope import assert_registry_covers_graph
    from opencrab.stores.factory import (
        embedding_fallback_off,
        make_graph_store,
        make_sql_store,
        refuse_unready_folder,
        refuse_unready_local_model,
        warn_storage,
    )

    cfg = get_settings()
    if off := embedding_fallback_off(cfg):
        print(off, file=sys.stderr)
    # Build both stores inside the try (#578). A constructor raises when
    # write.lock stays busy. The finally block then closes the store that
    # already exists.
    startup_sql = startup_graph = None
    try:
        refuse_unready_folder(cfg)  # 거부할 폴더에 SQL 파일을 만들지 않는다(#773, #1006).
        refuse_unready_local_model(cfg)
        startup_sql = make_sql_store(cfg)
        startup_graph = make_graph_store(cfg)
        assert_registry_covers_graph(startup_sql, startup_graph)
        warn_storage(cfg, startup_graph)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc
    finally:
        for store in (startup_sql, startup_graph):
            close = getattr(store, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    with principal_scope(principal):
        MCPServer().run()


if __name__ == "__main__":
    main()
