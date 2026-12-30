"""
OpenCrab MCP Server — Streamable HTTP (2025-03-26) transport.

Exposes the same MCP grammar as the stdio server over HTTP, reusing
``MCPServer.handle_request`` as the single JSON-RPC dispatch source. The
implementation is intentionally stateless: each POST is an independent
request/response exchange (no Mcp-Session-Id, no server→client SSE stream),
which is sufficient because every tool is request/response and the server
never pushes events.

Two surfaces share ``mcp_router``:
  - ``opencrab serve --transport http`` builds a lightweight app via ``create_app``.
  - ``apps/api`` includes the same router so there is one HTTP MCP implementation.

Authentication (#145): every ``/mcp`` request must present a valid per-user
bearer token, verified server-side via ``opencrab.auth.verify_token`` against
the ``users``/``api_tokens`` tables. There is no unauthenticated fallback --
the pre-#145 shared-secret model (a single ``auth_token`` that, when unset,
left the instance open) is deleted outright (#143 invariant 1). The verified
``Principal`` is bound via ``principal_scope()`` for the duration of the
request so ``dispatch_tool`` and the handlers it calls can read it via
``current_principal()``.

CREDENTIAL SOURCES. ``Authorization: Bearer`` is the default and the only one
enabled out of the box. ``?token=`` is available but **off unless explicitly
enabled** (``allow_query_token``), because a URL-borne credential leaks into
access logs, proxy logs, browser history and Referer headers. This server masks
``token`` in its own uvicorn logs (#427). The other copies remain. It exists
because some clients cannot set custom headers at all -- claude.ai's web UI
is the concrete case -- and deleting it would cut them off. See
``docs/mcp-client-auth.md`` for which client needs which, and read that table
before changing any of this.

Header wins when both are present, and a header that is present but invalid
gets a 401 rather than falling back to the query parameter: without that
rule, attaching a junk ``Authorization`` header would bypass the
``allow_query_token`` restriction entirely.

THREADING (#577). The event loop must not run tool code. A write tool that
embeds on the CPU fallback takes tens of seconds. While it ran on the loop
thread, ``/healthz`` and every other request of the process stopped answering.
``mcp_post`` uses three pools for ``tools/call``. They are ``mcp-write`` (one thread),
``mcp-search`` (four) and ``mcp-read`` (two). A legacy JSON-RPC batch that contains
a ``tools/call`` runs as one unit on one of these pools. A ``ping`` in that
batch runs there too. The token lookup of every ``/mcp`` route runs on a separate
worker, ``mcp-auth`` (one thread, a bounded queue, #580). Single ``initialize``, ``tools/list`` and
``ping`` requests, and batches without a ``tools/call``, stay on the loop. An
error for a ``tools/call`` (for example an unknown tool name) is produced by
``handle_request`` on the pool thread that call was sent to. See ``mcp_router``
for the routing rules and the lock reasoning. The ``mcp-warm`` thread of
``create_app`` loads the search caches at the start (#959, ``_start_warm``) and then
keeps the row map of the source search near the sources (#1253, ``_follow_sources``).

AUTH AVAILABILITY (#580). A token lookup that cannot finish because the token
store is busy or unreachable is not an invalid token. It answers 503 with
``Retry-After`` and no ``WWW-Authenticate`` (a 401 sends clients into an OAuth
flow this server does not offer). The same 503 answers a lookup that waits
longer than ``_AUTH_DEADLINE_SECONDS`` and a full auth queue
(``_AUTH_QUEUE_LIMIT``). Requests that need no lookup (no credential, a non-Bearer
header, a blank token) stay 401 and never enter the queue. See
``docs/issue-580-auth-unavailable.md``.

SHUTDOWN (#932, #590). A stop signal ends every wait for a busy write.lock and
refuses tool calls that have not started. A request body that does not arrive soon
after the signal gets a 503 (#1282). A running call gets until
``MCP_HTTP_SHUTDOWN_TIMEOUT``. Then ``mcp_shutdown_scope`` stops the BM25 worker
and closes the stores. See ``docs/issue-932-http-shutdown.md``.

Run with a single uvicorn worker. Each worker would hold its own in-memory BM25
index and embedding function.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import queue
import random
import re
import signal
import threading
import time
from collections.abc import AsyncIterator, Callable, Hashable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import unquote

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.middleware import Middleware

from opencrab.auth import (
    TOKEN_STORE_RETRY_AFTER,
    Principal,
    principal_scope,
    refuse_stale_shared_secret_env,
    token_store_unavailable_reason,
    verify_token,
)
from opencrab.common.json_transport import serialize_jsonrpc_response
from opencrab.locking import cancel_write_lock_waits
from opencrab.mcp import protocol
from opencrab.mcp import tools as tools_pkg
from opencrab.mcp.server import INTERNAL_ERROR, MCPServer
from opencrab.mcp.tools import tool_pool_kind
from opencrab.observability import db_errors
from opencrab.observability.auth_log import AuthLog, credential_fault
from opencrab.request_context import RequestContextApp
from opencrab.stores.resilient_embedding import PROCESS_USAGE

logger = logging.getLogger(__name__)

# Re-exported: refuse_stale_shared_secret_env lives in opencrab.auth (a neutral
# module) because mcp/server.py's standalone entry point needs it too and
# importing this module from there would be circular. Kept in __all__ so the
# existing `from opencrab.mcp.http_app import refuse_stale_shared_secret_env`
# call sites and tests keep working.
__all__ = [
    "create_app",
    "AccessLogTokenRedactor",
    "install_access_log_redaction",
    "install_mcp_no_store",
    "install_mcp_origin_guard",
    "mcp_router",
    "mcp_shutdown_scope",
    "refuse_stale_shared_secret_env",
]

# #427: the ?token= credential travels in the URL when allow_query_token is on,
# and uvicorn logs the URL. Three uvicorn loggers carry the query string: the
# access log (request line), the TRACE-level ASGI message logger (scope dump)
# and uvicorn.error (WebSocket handshake lines). ``opencrab serve`` also sets
# ws="none", so no handshake line exists there. #608: a client can send
# ?token= to any process that mounts ``mcp_router``, even one that rejects the
# query credential, and the request line is logged before the 401. So
# ``mcp_router`` installs the filter and it covers the handshake lines too.
# The mask is total (no prefix): a token prefix still shrinks the search space.
_TOKEN_PARAM = "token"
_TOKEN_MASK = "***"
_REDACTED_LOGGERS = ("uvicorn.access", "uvicorn.asgi", "uvicorn.error")
# A separator, the name of a parameter, and ``=``. Each can be percent-encoded.
_PARAMETER = re.compile(r"(?:[?&]|%3F|%26)((?:(?!%3F|%26|%3D)[^?&=])+)(?:=|%3D)", re.IGNORECASE)


def _mask_token(text: str) -> str:
    """Mask a ``token`` parameter and all that follows it in ``text``.

    ``text`` is a path, or one parameter of a query with its ``&``. A client can encode
    the ``?``, ``&`` or ``=`` of its URL (#1290, #1310). The end of the value is
    unknown then.

    This function decodes the name before it compares, because Starlette
    decodes the name before lookup. ``?%74oken=`` authenticates like
    ``?token=``. Starlette decodes ``+`` to a space, so ``to+ken`` is not an alias.
    """
    for parameter in _PARAMETER.finditer(text):
        if unquote(parameter[1]) == _TOKEN_PARAM:
            return text[: parameter.end()] + _TOKEN_MASK
    return text


def _redact_query(query: str) -> str:
    """Mask the value of every ``token`` parameter in a raw query string."""
    return "&".join(_mask_token(f"&{part}")[1:] for part in query.split("&"))


def _redact_target(target: str) -> str:
    path, sep, query = target.partition("?")
    return f"{_mask_token(path)}{sep}{_redact_query(query)}"


def _scrub_log_arg(arg: Any) -> Any:
    if isinstance(arg, str):
        return _redact_target(arg)
    if isinstance(arg, dict) and isinstance(arg.get("query_string"), bytes):
        # uvicorn.asgi logs a copy of the ASGI scope; copy again so the live
        # scope the app reads is never touched.
        scrubbed = dict(arg)
        scrubbed["query_string"] = _redact_query(arg["query_string"].decode("latin-1")).encode("latin-1")
        scrubbed["path"] = _mask_token(arg["path"])
        if arg.get("raw_path") is not None:  # optional in ASGI
            scrubbed["raw_path"] = _mask_token(arg["raw_path"].decode("latin-1")).encode("latin-1")
        return scrubbed
    return arg


class AccessLogTokenRedactor(logging.Filter):
    """Mask ``token`` query values in uvicorn access, TRACE and WebSocket log records.

    The filter never drops a record and never raises. A record with an
    unexpected args shape passes through unchanged.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.args, tuple):
                record.args = tuple(_scrub_log_arg(a) for a in record.args)
        except Exception:  # noqa: BLE001 - a logging filter must not break requests
            pass
        return True


def install_access_log_redaction() -> None:
    """Attach the redactor to the uvicorn loggers once (idempotent).

    Logger filters survive the ``dictConfig`` call in ``uvicorn.run()``, but
    handlers do not. So the install can run before or after uvicorn sets up
    its logging. ``mcp_router()`` is the only caller (#608): ``create_app()``
    and ``apps.api.main`` both build their ``/mcp`` routes with it.
    """
    for name in _REDACTED_LOGGERS:
        target = logging.getLogger(name)
        if not any(isinstance(f, AccessLogTokenRedactor) for f in target.filters):
            target.addFilter(AccessLogTokenRedactor())


# Every /mcp response carries this. Not just the successful ones: when the
# credential travels in the URL (allow_query_token), the 401/405/202/parse-error
# responses are just as cacheable by an intermediary, and their URLs carry the
# same secret.
_NO_STORE = {"Cache-Control": "no-store"}


def _jsonrpc_response(content: Any, **kwargs: Any) -> Response:
    """Return a JSON-RPC response with valid UTF-8 JSON bytes."""
    return Response(
        content=serialize_jsonrpc_response(content, allow_nan=False),
        media_type="application/json",
        **kwargs,
    )


# #136: HTTP status for JSON-RPC error codes on MODERN single requests
# (legacy responses keep the pre-#136 blanket 200). #250: when the legacy era
# is disabled outright (MCP_PROTOCOL_VERSIONS selects no legacy version), the
# server is modern-only and this mapping applies to EVERY single request --
# a legacy-shaped request's rejection is a modern transport error there, and
# answering it 200 contradicted the documented modern mapping. Spec MUSTs:
# unknown RPC method -> 404; version/header/meta faults -> 400. -32603 stays
# 200 -- the spec leaves it unspecified, so the deviation is kept minimal.
_MODERN_ERROR_STATUS = {
    -32700: 400,
    -32600: 400,
    -32602: 400,
    protocol.HEADER_MISMATCH: 400,
    protocol.MISSING_REQUIRED_CLIENT_CAPABILITY: 400,
    protocol.UNSUPPORTED_PROTOCOL_VERSION: 400,
    -32601: 404,
}


def _modern_header_fault(request: Request, body: dict[str, Any]) -> str | None:
    """Standard-header validation for one modern single request (#136).

    Runs BEFORE the body's own _meta validation (design §4.3.1): a
    metadata-less ``server/discover`` over HTTP therefore reports the
    missing MCP-Protocol-Version header (-32020), while the same body over
    stdio (no header layer) reports -32602 from handle_request.
    """
    headers = request.headers
    params = body.get("params")
    if not isinstance(params, dict):
        params = {}
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        meta = {}
    header_version = headers.get("mcp-protocol-version")
    if header_version is None:
        return "missing required MCP-Protocol-Version header"
    if header_version != meta.get(protocol.META_PROTOCOL_VERSION):
        return (
            "MCP-Protocol-Version header does not match the request body's "
            f"'{protocol.META_PROTOCOL_VERSION}'"
        )
    mcp_method = headers.get("mcp-method")
    if mcp_method is None:
        return "missing required Mcp-Method header"
    if mcp_method != body.get("method"):
        return "Mcp-Method header does not match the request body's method"
    if body.get("method") == "tools/call":
        mcp_name = headers.get("mcp-name")
        if mcp_name is None:
            return "missing required Mcp-Name header for tools/call"
        if protocol.decode_mcp_name(mcp_name) != params.get("name"):
            return "Mcp-Name header does not match the request body's params.name"
    return None


def _batch_is_modern(request: Request, body: list[Any]) -> bool:
    """#136: JSON-RPC batch arrays are a legacy-only LocalCrab extension
    (2026-07-28 Streamable HTTP allows exactly one request or notification
    per POST body). Per-item processing would bypass header validation and
    the modern status mapping, so a modern version header on the request, a
    modern-flagged element (modern _meta or server/discover), or an element
    whose ``_meta`` is present but not a dict all reject the whole array.
    Measured legacy consumers (the reingest hook's lc_call, the loader plan)
    send no ``_meta`` at all, so none of this touches them."""
    if request.headers.get("mcp-protocol-version") in protocol.MODERN_VERSIONS:
        return True
    for item in body:
        if not isinstance(item, dict):
            continue
        if item.get("method") == "server/discover":
            return True
        params = item.get("params")
        if isinstance(params, dict) and "_meta" in params:
            meta = params["_meta"]
            if not isinstance(meta, dict) or protocol.META_PROTOCOL_VERSION in meta:
                return True
    return False


# #577: worker pools for tool calls and the token check. Their sizes are
# fixed, so the number of threads and of SQLite connections is fixed. A store
# keeps one connection per thread, and the document store one more per thread
# that searched (#814). They close when the thread ends (#1450). One write
# thread runs the MCP write calls one after another. Searches wait for the
# embedding server, so they have their own threads (#1451). The auth
# worker (below, #580) is one thread too and lives in the same table.
#
# The pools belong to the PROCESS, not to a router. The gateway builds one app
# and apps/api mounts one router, so the thread count is the same either way,
# and a test session that builds many apps does not keep a set of idle
# threads per app (each thread reserves stack address space, and the gate runs
# under an address-space limit). They are created lazily, under a lock,
# because several event loops (test clients, each on its own thread) can ask
# at the same time.
_WORKERS = {"write": 1, "search": 4, "read": 2}
_POOLS: dict[str, Any] = {}
_POOLS_LOCK = threading.Lock()


def _tool_unavailable(detail: str) -> HTTPException:
    return HTTPException(
        status_code=503, detail=detail,
        headers={"Retry-After": TOKEN_STORE_RETRY_AFTER, **_NO_STORE},
    )


def _pool(name: str) -> ThreadPoolExecutor:
    with _POOLS_LOCK:
        pool = _POOLS.get(name)
        if pool is None:
            pool = ThreadPoolExecutor(
                max_workers=_WORKERS[name], thread_name_prefix=f"mcp-{name}"
            )
            # ``submit`` queues a call before it starts a thread. If the start fails, the caller gets
            # an error, and a later thread still runs the call (#1452). So start every thread first.
            started = threading.Event()
            try:
                for _ in range(_WORKERS[name]):
                    pool.submit(started.wait)
            except (RuntimeError, MemoryError):
                pool.shutdown(wait=False)
                raise _tool_unavailable("Server cannot start a worker thread; this call was not run") from None
            finally:
                started.set()
            _POOLS[name] = pool
        return pool


# #932: shutdown state of this process. A signal handler sets `_stopping`, so
# it is a plain attribute (an Event takes a lock in `set()`). `_running` maps
# each tool call that a pool thread runs to its label and its start time. In the
# REST app it also maps each request outside mcp_router to its ASGI scope (#933): the
# router writes the route into the scope after the request starts. `_cut` holds
# the entries of the requests that ended by the cancellation of a stopping server.
_stopping = False
_stopping_since = 0.0  # ``time.monotonic()`` of the first stop signal
_running: dict[object, tuple[str | dict[str, Any], float]] = {}
_cut: list[tuple[str | dict[str, Any], float]] = []
_RUNNING_LOCK = threading.Lock()
# How long the server waits for the cleanup after the last request. It covers
# the BM25 worker wait (2 seconds plus tools.CONTEXT_CLOSE_SECONDS) and the
# store closes. In the REST app it covers the cleanup of both contexts (#933).
_CLEANUP_SECONDS = 10.0
# #1282: how long a request body can still arrive after a stop signal. A short graceful
# timeout shortens it. `_body_reads` holds the reads that wait for a part of a body. The
# signal handler puts the callback of each one on its loop, and that sets the time limit.
_BODY_GRACE_SECONDS = 1.0
_body_reads: dict[asyncio.Timeout, tuple[asyncio.AbstractEventLoop, Callable[[], None]]] = {}
# #1285: the largest request body of both apps, REST and MCP.
MAX_BODY_BYTES = 32 * 1024 * 1024


class _ServerStoppingError(Exception):
    """The server stops, so this call was not run."""


def _begin_shutdown() -> None:
    """Refuse calls that have not started, end write.lock waits and limit body reads.

    A signal handler calls this. It takes no lock: it sets flags and wakes the loop.
    A second signal does not give the body reads more time.
    """
    global _stopping, _stopping_since
    if not _stopping:
        _stopping_since = time.monotonic()
    _stopping = True
    cancel_write_lock_waits()
    for loop, end_after_grace in list(_body_reads.values()):
        loop.call_soon_threadsafe(end_after_grace)


def _grace_left(grace: float) -> float:
    return max(0.0, _stopping_since + grace - time.monotonic())


def _run_call(label: str, fn: Callable[..., Any], *args: Any) -> Any:
    """Run one call on a pool thread and keep it in ``_running`` meanwhile."""
    key = object()
    with _RUNNING_LOCK:
        if _stopping:
            raise _ServerStoppingError
        _running[key] = (label, time.monotonic())
    try:
        return fn(*args)
    finally:
        with _RUNNING_LOCK:
            del _running[key]


class RunningRequests:
    """ASGI middleware that keeps each request outside ``mcp_router`` in ``_running`` (#933).

    The handlers and the dependencies of such a request run on threads, and a
    cancellation does not stop a thread. The ``http`` middlewares of the app keep the
    cancelled request alive until its thread ends, so the entry stays that long. A
    request that ends under the cancellation of a stopping server outlived the
    graceful timeout. Its entry goes to ``_cut``, so that the log names it.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or _on_mcp_router(Request(scope)):
            await self.app(scope, receive, send)
            return
        key, cut = object(), False
        with _RUNNING_LOCK:
            _running[key] = (scope, time.monotonic())
        try:
            await self.app(scope, receive, send)
        except asyncio.CancelledError:
            cut = _stopping
            raise
        finally:
            with _RUNNING_LOCK:
                entry = _running.pop(key)
                if cut:
                    _cut.append(entry)


class EndBodyReadAtStop:
    """ASGI middleware that does not let a request body in transit delay a stop (#1282).

    A client can send a part of a body and then nothing. Most uvicorn versions wait
    for the rest until the graceful timeout. ``_BODY_GRACE_SECONDS`` after a stop
    signal the read ends as if the client had left. ``BodyReadRules`` then
    answers. A request whose body is complete runs as before.

    It must be the outermost middleware. The ``receive()`` of the server returns a part
    that it already has without a pause, so a late limit cannot cancel that read. The
    ``receive()`` of an ``http`` middleware pauses after it has the part.
    """

    def __init__(self, app: Any) -> None:
        from opencrab.config import get_settings

        self.app = app
        # The 503 must leave before the server cancels the request.
        self.grace = min(_BODY_GRACE_SECONDS, get_settings().mcp_http_shutdown_timeout / 4)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        complete = False

        async def read() -> Any:
            nonlocal complete
            if complete:
                return await receive()
            loop = asyncio.get_running_loop()

            def end_after_grace() -> None:
                if limit in _body_reads and not limit.expired():
                    limit.reschedule(loop.time() + _grace_left(self.grace))

            try:
                async with asyncio.timeout(None) as limit:
                    _body_reads[limit] = (loop, end_after_grace)
                    if _stopping:  # A part that the server already has is read even with no time left.
                        end_after_grace()
                    try:
                        got = await receive()
                    finally:
                        del _body_reads[limit]
            except TimeoutError:
                if not limit.expired():
                    raise
                got = {"type": "http.disconnect"}
            complete = _ends_body(got)
            return got

        await self.app(scope, read, send)


class BodyReadRules:
    """ASGI middleware that answers 413 to a large body (#1285) and 503 to a cut one (#1282).

    Both apps check the token before they read the body, so a request without a valid
    token gets 401 for a body of any size. The body is large when its ``Content-Length``
    or the bytes that came so far are over ``MAX_BODY_BYTES``. The read then raises, and
    FastAPI answers. The server drops the rest of the body.

    A stop can cut the body. The app answers a cut body with 400, but the client did
    nothing wrong. No REST handler and no tool ran yet: both need the whole body. So the
    client can send the request again.

    It must be the innermost middleware, so that the others see the 503.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        complete = cut = started = False
        # A server refuses a length that is not a number.
        length = dict(scope["headers"]).get(b"content-length", b"")
        size = int(length) if length.isdigit() else 0
        came = 0

        async def read() -> Any:
            nonlocal complete, cut, came
            if size > MAX_BODY_BYTES:
                raise _body_too_large()
            got = await receive()
            if not complete:
                came += len(got.get("body", b""))
                if came > MAX_BODY_BYTES:
                    raise _body_too_large()
                complete = _ends_body(got)
                # uvicorn 0.43 and 0.44 end the read themselves at a stop.
                cut = _stopping and got["type"] == "http.disconnect"
            return got

        async def answer(message: Any) -> None:
            nonlocal started
            if not cut or started:
                started = True
                await send(message)

        await self.app(scope, read, answer)
        if cut and not started:
            stopping = JSONResponse(
                {"detail": "Server is stopping; this request was not run"},
                status_code=503,
                headers={"Retry-After": TOKEN_STORE_RETRY_AFTER, **_NO_STORE},
            )
            await stopping(scope, receive, send)


def _body_too_large() -> HTTPException:
    return HTTPException(status_code=413, detail=f"Request body is larger than {MAX_BODY_BYTES} bytes")


def _ends_body(message: Any) -> bool:
    return message["type"] == "http.request" and not message.get("more_body", False)


def install_body_read_rules(app: FastAPI) -> None:
    """Add the two body middlewares of #1282 and #1285, one inside and one outside all others.

    Call it on both apps that mount ``mcp_router``, after every other install.
    """
    app.user_middleware.append(Middleware(BodyReadRules))
    app.add_middleware(EndBodyReadAtStop)


def _running_label(call: str | dict[str, Any]) -> str:
    """The tool label, or the method and the path template of a REST request."""
    if isinstance(call, str):
        return call
    template = getattr(call.get("route"), "path", None)
    return f"{call['method']} {template}" if template else "unrouted request"


def _close_mcp_stores(*, app_closed: bool = True) -> None:
    """Stop the BM25 worker and close the tool stores.

    The log line means that every ``close()`` returned without an error. A store
    that handles its own close error does not show it here.

    The token stores of the auth worker stay open: that worker only reads, and a
    lookup can still run on it.
    """
    started = time.monotonic()
    if tools_pkg.close_context(tools_pkg.CONTEXT_CLOSE_SECONDS) and app_closed:
        logger.info(
            "MCP shutdown: BM25 worker stopped and stores closed in %.1fs",
            time.monotonic() - started,
        )


@asynccontextmanager
async def mcp_shutdown_scope(close_app: Callable[[], bool | None] | None = None) -> AsyncIterator[None]:
    """Lifespan part that stops the MCP side of an app in order (#932, #590).

    Both apps that mount ``mcp_router`` use it, whatever starts them. On entry
    it puts ``_begin_shutdown`` in front of the stop signal handlers of the
    server. uvicorn sends the lifespan shutdown only after the last request ends
    or its graceful timeout passes, so the lifespan alone is too late to end a
    write.lock wait. The startup steps of an app can wait for write.lock too, so
    the scope goes around them. On exit it closes the stores, unless a call
    still runs. ``close_app`` closes the stores that the app itself opened. It
    runs under the same condition and the same limit (#933). It returns False when a
    store did not close, and then the scope does not log that all stores closed (#1452).
    """
    global _stopping
    _stopping = False
    cancel_write_lock_waits(False)
    with _RUNNING_LOCK:
        _cut.clear()  # the requests of an earlier server in this process
    previous: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            handler = signal.getsignal(sig)
            if callable(handler):
                previous[sig] = handler

        def on_stop(sig: int, frame: Any) -> None:
            _begin_shutdown()
            previous[sig](sig, frame)

        for sig in previous:
            signal.signal(sig, on_stop)
        # A signal that came before this point reached only the uvicorn server
        # (its ``handle_exit`` is the previous handler). No other signal follows.
        if any(getattr(getattr(h, "__self__", None), "should_exit", False) for h in previous.values()):
            _begin_shutdown()
    try:
        yield
    finally:
        signalled = _stopping
        # A server can stop without a signal. No call may start under the cleanup.
        _begin_shutdown()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        await _close_after_last_call(close_app)
        if not signalled:  # the host process goes on
            _stopping = False
            cancel_write_lock_waits(False)


async def _close_after_last_call(close_app: Callable[[], bool | None] | None = None) -> None:
    now = time.monotonic()
    with _RUNNING_LOCK:
        running = [f"{_running_label(call)} ({now - since:.1f}s)" for call, since in [*_running.values(), *_cut]]
    if running:
        # A thread cannot be stopped. Closing a store under it is not safe. The
        # end of the process releases the stores, and SQLite rolls an open
        # transaction back.
        logger.warning(
            "MCP shutdown: %d call(s) still running after the graceful timeout: %s; "
            "stores stay open", len(running), ", ".join(running),
        )
        return

    expired = False

    def close() -> None:
        try:
            app_closed = close_app is None or close_app() is not False
            if not expired:  # A later server can use the tool context after the limit.
                _close_mcp_stores(app_closed=app_closed)
        except Exception as exc:
            logger.warning("MCP shutdown: store cleanup failed", exc_info=exc)

    # A close can block, so it runs on a daemon thread with a limit.
    closer = threading.Thread(target=close, name="mcp-close", daemon=True)
    closer.start()
    while closer.is_alive() and time.monotonic() - now < _CLEANUP_SECONDS:
        await asyncio.sleep(0.02)
    if closer.is_alive():
        expired = True
        logger.warning("MCP shutdown: store cleanup still running after %.0fs", _CLEANUP_SECONDS)


def _start_warm() -> Callable[[], None]:
    """Load the search caches on a background thread (#959). The result cancels the work.

    The first query of a process otherwise waits for them. The entry in ``_running`` keeps
    the stores open under the thread, as for a call. A stop does not wait for it: the thread
    ends before its next store, and the end of the process ends a store that it still reads.
    The thread then goes on with ``_follow_sources``.
    """
    from opencrab.config import get_settings

    cancelled = threading.Event()

    def stopped() -> bool:
        # ``_stopping`` is for a signal, ``cancelled`` for the end of this app. A later
        # app in the same process clears only the first one.
        return _stopping or cancelled.is_set()

    cfg = get_settings()
    # PostgreSQL stores keep no such cache, so nothing opens before the first call.
    if not cfg.warm_start or (cfg.storage_mode == "pg" and cfg.vector_backend_resolved == "pgvector"):
        return cancelled.set
    key = object()

    def run() -> None:
        try:
            _warm_stores(stopped)
        finally:
            with _RUNNING_LOCK:
                del _running[key]
        if cfg.is_local:  # The source store of PostgreSQL has no row map.
            _follow_sources(cancelled.wait, stopped)

    with _RUNNING_LOCK:
        _running[key] = ("warm start", time.monotonic())
    try:
        threading.Thread(target=run, name="mcp-warm", daemon=True).start()
    except RuntimeError as exc:  # no thread: the first query builds the caches
        with _RUNNING_LOCK:
            del _running[key]
        logger.warning("MCP warm start: no thread (%s)", type(exc).__name__)
    return cancelled.set


def _warm_stores(stopped: Callable[[], bool]) -> bool:
    """Open the tool stores and call ``warm()`` of each search store. Never raises. False when no store opened."""
    started = time.monotonic()
    steps: list[str] = []

    def step(name: str, work: Callable[[], Any]) -> Any:
        begun, result, outcome = time.monotonic(), None, "failed"
        try:
            result = work()
            outcome = "skipped" if result is False else "ok"
        except Exception as exc:  # noqa: BLE001 -- the first call does the same work and reports it
            logger.warning("MCP warm start: %s failed: %s", name, db_errors.safe_error_text(exc))
        steps.append(f"{name}={outcome}:{time.monotonic() - begun:.1f}s")
        return result

    if stopped():
        return False
    ctx = step("open", lambda: tools_pkg._get_context(early=True))
    for name, store in (("sources", "docs"), ("vectors", "vector")):
        if ctx is None or stopped():
            break
        warm = getattr(ctx[store], "warm", None)
        if callable(warm):
            step(name, warm)
    logger.info("MCP warm start %s in %.1fs: %s", "stopped" if stopped() else "finished",
                time.monotonic() - started, " ".join(steps))
    return ctx is not None


# #1253: the least pause between two looks at the sources. Two looks that see the same
# position mean that the writes rest.
WARM_CHECK_SECONDS = 30.0
# Under writes that do not rest, one build in this time. Also the least pause after a failure.
WARM_BUSY_SECONDS = 300.0


class _BuildTimes:
    """When the warm thread builds the row map again (#1253).

    A build holds one read snapshot, so a WAL checkpoint waits for it. After a build the next
    one needs two more looks, or ``WARM_BUSY_SECONDS`` of writes.
    """

    def __init__(self) -> None:
        self._position: Hashable | None = None
        self._since = 0.0

    def due(self, position: Hashable | None, now: float) -> str:
        """Why to build at ``now``, or "". ``position`` is the answer of ``row_map_behind``."""
        if self._position is None:
            self._since = now
        why = ""
        if position is not None:
            if position == self._position:
                why = "quiet"
            elif now - self._since >= WARM_BUSY_SECONDS:
                why = "busy"
        self._position = None if why else position
        return why


def _follow_sources(pause: Callable[[float], bool], stopped: Callable[[], bool]) -> None:
    """Build the row map of the source search again after many sources changed (#1253). Never raises.

    The next query otherwise builds it and the caller waits. When the warm start could not
    open the stores and no call did, this tries the warm start again. ``pause`` waits some
    seconds and returns True at the end of the app. The thread is in ``_running`` only while
    it reads, so a stop closes the stores under a thread that pauses.
    """
    times, seconds = _BuildTimes(), WARM_CHECK_SECONDS
    # The random part keeps two servers of one database from building at the same time each time.
    while not pause(seconds * random.uniform(1.0, 1.5)):
        key = object()
        with _RUNNING_LOCK:
            if stopped():  # From here on the stores can close.
                return
            _running[key] = ("warm start", time.monotonic())
        seconds = WARM_CHECK_SECONDS
        try:
            ctx = tools_pkg._context
            if not ctx:
                if not _warm_stores(stopped):
                    seconds = WARM_BUSY_SECONDS
                continue
            docs, started = ctx["docs"], time.monotonic()
            why = times.due(docs.row_map_behind(), started)
            # A query can build the map first. ``warm`` then waits for it and finds it.
            if why and not stopped() and docs.warm():
                logger.info("MCP warm start: sources up to date in %.1fs (%s)", time.monotonic() - started, why)
        except Exception as exc:  # noqa: BLE001 -- the next query does the same work and reports it
            logger.warning("MCP warm start: sources failed: %s", db_errors.safe_error_text(exc))
            seconds = WARM_BUSY_SECONDS
        finally:
            with _RUNNING_LOCK:
                del _running[key]


# #580: the token lookup runs on its own worker instead of a pool, so that the
# bound on waiting work is the queue itself. `ThreadPoolExecutor.submit` puts the
# item on its queue and then starts a thread, and a failure between the two
# leaves the caller unable to tell whether the item is queued. `put_nowait`
# either queues the item or raises `queue.Full`.
#
# The deadline is longer than the SQLite busy timeout that `SQLStore` sets
# (`connect_args["timeout"]`, 5 seconds): a lookup that starts at once and meets
# a lock fails by itself at the busy timeout and is classified, instead of being
# cut off by the deadline. A request that waited behind that lookup may reach
# the deadline first. Both answer 503.
_AUTH_DEADLINE_SECONDS = 8.0
_AUTH_QUEUE_LIMIT = 16
_AUTH_LOG = AuthLog(logger, "MCP")
_STOP = object()


def _unavailable(reason: str) -> HTTPException:
    """503 for a token check that could not finish. No ``WWW-Authenticate``: a
    401 challenge starts an OAuth flow this server does not offer."""
    _AUTH_LOG.unavailable(reason)
    return HTTPException(
        status_code=503,
        detail="Authentication temporarily unavailable",
        headers={"Retry-After": TOKEN_STORE_RETRY_AFTER, **_NO_STORE},
    )


class _AuthJob:
    """One token lookup handed to the auth worker.

    The request that waits for it may give up (deadline, cancellation). It then
    calls ``abandon()``. The job stays on the queue and the worker skips it when
    it reaches it, so the queue size stays the bound.
    """

    def __init__(
        self,
        fn: Callable[[str], Any],
        arg: str,
        loop: asyncio.AbstractEventLoop,
        future: asyncio.Future,
    ) -> None:
        self._fn = fn
        self._arg = arg
        self._loop = loop
        self._future = future
        self._abandoned = threading.Event()

    def abandon(self) -> None:
        self._abandoned.set()

    def run(self) -> None:
        """Run on the worker thread. Never raises: the outcome, a
        ``BaseException`` included, goes to the waiting request."""
        if self._abandoned.is_set():
            return
        result: Any = None
        error: BaseException | None = None
        try:
            result = self._fn(self._arg)
        except BaseException as exc:  # noqa: BLE001
            error = exc
        future = self._future

        def settle() -> None:
            if future.done():  # the request gave up and cancelled it
                return
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(result)

        try:
            self._loop.call_soon_threadsafe(settle)
        except RuntimeError:  # the loop is closed; nobody is waiting
            pass


class _AuthWorker:
    """One daemon thread (``mcp-auth``) fed by a queue of fixed size.

    Only ``submit`` takes ``_lock``. The worker thread takes none of ours.
    Process-wide, like the pools above: see ``_auth_worker``.
    """

    def __init__(self, limit: int) -> None:
        self._queue: queue.Queue = queue.Queue(maxsize=limit)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def queued(self) -> int:
        return self._queue.qsize()

    def submit(self, job: _AuthJob) -> bool:
        """Queue *job*. False when the queue is full.

        A missing or dead thread is replaced first. When the thread start fails,
        the exception leaves before anything joins the queue. The next
        submission tries again. The queue outlives a dead thread, and the
        replacement serves its items.
        """
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                thread = threading.Thread(target=self._loop, name="mcp-auth", daemon=True)
                thread.start()
                self._thread = thread
            try:
                self._queue.put_nowait(job)
            except queue.Full:
                return False
        return True

    def _loop(self) -> None:
        while True:
            job = self._queue.get()
            if job is _STOP:
                return
            job.run()

    def stop_for_tests(self, timeout: float = 10.0) -> None:
        """For test fixtures only: end the thread so that a test session does not
        collect one thread per test. Product code never calls this; the worker
        is a daemon thread of the process. The caller empties the queue first:
        requests still queued get no answer."""
        thread = self._thread
        if thread is None or not thread.is_alive():
            return
        self._queue.put(_STOP, timeout=timeout)
        thread.join(timeout)


def _auth_worker() -> _AuthWorker:
    with _POOLS_LOCK:
        worker = _POOLS.get("auth")
        if worker is None:
            worker = _POOLS["auth"] = _AuthWorker(_AUTH_QUEUE_LIMIT)
        return worker


def _call_kind(item: Any, principal: Principal) -> str | None:
    """Pool kind for one JSON-RPC item, or None when it is not a tools/call.

    The kinds "write", "search" and "read" come from ``tool_pool_kind``. A tools/call that names an
    unknown or hidden tool is "unknown". Never raises on client-shaped JSON.
    """
    if not isinstance(item, dict) or item.get("method") != "tools/call":
        return None
    params = item.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    return tool_pool_kind(name, principal) or "unknown"


def _call_label(pool: str, item: Any, principal: Principal) -> str:
    """The pool and the tool name for a log line. A name the caller cannot use
    is "unknown": it is client text."""
    known = _call_kind(item, principal) in _WORKERS
    return f"{pool}:{item['params']['name'] if known else 'unknown'}"


def _choose_pool(items: list[Any], principal: Principal) -> str | None:
    """Which pool runs these request items; None keeps them on the loop.

    컨텍스트가 비어 있으면 읽기 도구도 쓰기 풀에서 실행한다. 이 풀 선택은
    첫 초기화를 한 워커에 모으는 기존 정책이다. 도구 계층은 이 선택과 별개로
    초기화 잠금을 write.lock보다 먼저 얻어 잠금 역전을 막는다(#684).
    초기화가 끝나면 질문을 임베딩하는 도구는 검색 풀을, 나머지 읽기 도구는 읽기 풀을 사용한다.
    임베딩이 느려도 나머지 읽기는 기다리지 않는다(#1451). 컨텍스트 게시가 딕셔너리를
    재바인딩하므로 호출 시점의 패키지 속성을 읽는다.
    """
    kinds = [k for k in (_call_kind(item, principal) for item in items) if k is not None]
    if not kinds:
        return None
    if "write" in kinds:
        return "write"
    if "search" in kinds or "read" in kinds:
        if not tools_pkg._context:
            return "write"
        return "search" if "search" in kinds else "read"
    return "read"  # only unknown or hidden tool names: rejected before any context use


def mcp_router(*, allow_query_token: bool = False) -> APIRouter:
    """
    Build the shared ``/mcp`` routes (POST / GET / DELETE) and ``GET /status`` (#89).

    Every route requires a valid per-user token; there is no unauthenticated
    mode. Dispatch is delegated to ``MCPServer.handle_request`` so stdio and
    HTTP share one source of truth.

    ``allow_query_token`` defaults to **False** at every call site on purpose:
    a deployment that does not need URL credentials must not carry their
    exposure. Only ``opencrab serve --transport http --allow-query-token``
    turns it on.

    The router also installs the uvicorn log redaction (#608). Every process
    that mounts these routes can receive ``?token=`` on any path, whether or
    not it accepts that credential, and uvicorn logs the request line before
    the 401.
    """
    install_access_log_redaction()
    router = APIRouter()
    server = MCPServer()  # constructed once; tool stores lazy-init on first call
    bearer = HTTPBearer(auto_error=False)

    def _unauthorized(reason: str, error: str | None = None) -> HTTPException:
        """The one 401 of this router. Only the log line names the reason (#1256)."""
        _AUTH_LOG.refused(reason, error)
        return HTTPException(
            status_code=401,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Bearer", **_NO_STORE},
        )

    # One SQLStore for token lookups, opened lazily and reused. Deliberately
    # NOT the MCP tool context: `_get_context()` builds every store -- graph,
    # doc, vector, billing -- so routing an unauthenticated request through it
    # let a single junk token materialise nine database files. Authentication
    # must not be able to make the server do work on an anonymous caller's
    # behalf. This reads users/api_tokens and nothing else, and never runs DDL:
    # a database that does not exist yet cannot hold a valid token anyway.
    #
    # #302 reachability note: `_auth_store()` below has the same
    # check-then-act shape as the embedding/BM25 sites that issue fixed (read
    # `auth_sql`, maybe build+append), but it deliberately carries NO lock.
    # What makes that safe is that exactly ONE thread ever runs `_lookup()`:
    # since #577 that is the `mcp-auth` worker (see `_check_off_loop`), where
    # before it was the event-loop thread. One thread cannot interleave with
    # itself, so the closure's `auth_sql` list needs no lock.
    # This is a structural judgment, not an absence of observed incidents.
    # It stops holding the moment `_lookup()` (or `_auth_store()` itself) can
    # run on a second thread -- a second auth worker thread, a direct
    # call from a route, a call from a tool worker. Any of those needs the same
    # instance-level lock the embedding and BM25 sites got.
    auth_sql: list[Any] = []

    def _auth_store() -> Any | None:
        """The lookup store, or None when there is demonstrably nothing to
        look up (the caller answers 401). If a store cannot connect,
        ``_auth_store`` returns it unchanged, and ``_lookup`` answers 503 for it.
        """
        if not auth_sql:
            from opencrab.config import get_settings
            from opencrab.stores.factory import make_auth_sql_store

            # One rule for every auth path (opencrab.auth.require_local_principal too): no DDL, and on
            # SQLite no connect to a missing opencrab.db, since an unauthenticated request must not leave a
            # database behind. None means there is nothing to look up (401). A single SQLite file that
            # cannot be opened raises SingleFileUnavailableError, which _lookup answers with 503 (#671).
            store = make_auth_sql_store(get_settings())
            if store is None:
                return None
            if not getattr(store, "available", False):
                # Do NOT cache a store that failed to connect. SQLStore
                # swallows a connect failure into `available = False` and
                # keeps the object, so caching it here would make one
                # transient outage at the moment of the first authentication
                # permanent: every subsequent request would reuse the dead
                # handle and 401 until the process restarted. Fail this
                # request, retry the connection on the next one.
                return store
            auth_sql.append(store)
        return auth_sql[0]

    def _lookup(presented: str) -> Principal | tuple[str, str | None]:
        """Look the token up. Runs on the ``mcp-auth`` worker thread.

        Returns a Principal for a valid token. Returns the reason and the error for
        the log when the answer is "not authenticated" (401). Three cases do that. First, the store confirmed
        that the token is not valid. Second, there is nothing to look up.
        Third, the lookup failed and the code does not classify the failure as
        temporary (a missing table, an unclassified driver error). The third case keeps
        the answer from before #580 and is no proof that the token is invalid.
        A store that cannot answer right now raises a 503 instead (#580). That
        says nothing about the token, and a 401 would send the client into an
        OAuth flow.
        """
        try:
            store = _auth_store()
        except Exception as exc:  # noqa: BLE001
            # A five-file store that the unmanaged single-file check (#671) could not judge is built unavailable
            # (no exception here); the lookup below answers 503 for it. This clause still covers the single-mode
            # open failure that make_auth_sql_store reports with a reason. Anything the code does not classify,
            # such as the single-mode refusal, propagates as before. This try covers only the store lookup; the verify_token try below
            # keeps its own answer (401) for an unclassified error.
            reason = token_store_unavailable_reason(exc)
            if reason is None:
                raise
            raise _unavailable(reason) from None
        if store is None:
            return "no_store", None
        if not getattr(store, "available", False):
            raise _unavailable("store-unavailable")
        # verify_token does a hash-equality lookup (opencrab/auth.py), not a
        # string compare, so there is no separate timing side-channel to defend
        # with hmac.compare_digest here (unlike the deleted shared-secret path).
        try:
            return verify_token(store, presented) or ("unknown_token", None)
        except Exception as exc:  # noqa: BLE001
            reason = token_store_unavailable_reason(exc)
            if reason is not None:
                raise _unavailable(reason) from None
            # No users table yet, or another failure a retry does not fix.
            # Either way the caller is not authenticated, and the answer stays
            # the 401 it was before #580. The log names the type of the error.
            return "lookup_failed", db_errors.safe_error_text(exc)

    def _presented(request: Request, creds: HTTPAuthorizationCredentials | None) -> str | None:
        """The token the request offers, or None when it offers none.

        No I/O, so it runs on the event loop. A present Authorization header
        decides the request outright -- valid or not. Checking the raw header
        rather than `creds` is deliberate: HTTPBearer(auto_error=False) also
        yields None for a malformed or non-Bearer header, so `creds is None`
        cannot distinguish "no header" from "bad header". Falling back to the
        query parameter on a bad header would let anyone bypass
        allow_query_token by attaching junk. `is not None`, not truthiness: an
        empty `Authorization:` is still a header the client chose to send.
        Treating it as absent would route it to the query-parameter branch --
        harmless today (that branch is off by default) but it makes the rule
        "a header decides the request" conditional on the header's *value*,
        which is not the rule.
        """
        if request.headers.get("authorization") is not None:
            return creds.credentials if (creds and creds.scheme.lower() == "bearer") else None
        if allow_query_token:
            return request.query_params.get("token")
        return None

    async def _offload(pool_name: str, fn: Callable[..., Any], *args: Any) -> Any:
        """Run ``fn(*args)`` on a pool thread without blocking the loop.

        The context is copied first so ``current_principal()`` (bound by
        ``principal_scope`` in the caller) is visible in the worker. If the
        awaiting task is cancelled, the cancellation is passed on to the
        executor future. A job the worker has not started by then does not run.
        A job that has started finishes on its thread and its result is
        dropped. A single call that starts after a stop signal does not run and
        answers 503 (#932).

        The context also carries the time of this call. A write tool subtracts
        the time it waited in the queue from its lock wait limit (#986).
        """
        ctx = contextvars.copy_context()
        ctx.run(tools_pkg.request_queued_at.set, time.monotonic())
        try:
            return await asyncio.get_running_loop().run_in_executor(
                _pool(pool_name), ctx.run, fn, *args
            )
        except _ServerStoppingError:
            raise _tool_unavailable("Server is stopping; this call was not run") from None

    async def _check_off_loop(
        request: Request, creds: HTTPAuthorizationCredentials | None
    ) -> Principal:
        # A request that offers no usable token needs no lookup: answer 401 here
        # and never queue it (a full queue must not turn it into a 503).
        presented = _presented(request, creds)
        if presented is None or not presented.strip():
            raise _unauthorized(credential_fault(request.headers.get("authorization"), presented))
        # The token lookup is a database read; a write committing on the same
        # file in this process could make it wait. Run it on the one auth
        # thread so the loop never waits on the database (and see the #302
        # note above for why one thread is also what keeps it lock free).
        # The wait has a deadline and the queue a bound (#580); both answer 503.
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        job = _AuthJob(_lookup, presented, loop, future)
        try:
            queued = _auth_worker().submit(job)
        except BaseException:
            job.abandon()
            raise
        if not queued:
            raise _unavailable("queue-full")
        try:
            done, _ = await asyncio.wait({future}, timeout=_AUTH_DEADLINE_SECONDS)
        except BaseException:
            # Cancelled while waiting. The job stays queued; the worker skips it.
            job.abandon()
            future.cancel()
            raise
        if not done:
            job.abandon()
            future.cancel()
            raise _unavailable("deadline")
        answer = future.result()  # may raise the 503 from _lookup
        if isinstance(answer, tuple):
            raise _unauthorized(*answer)
        return answer

    def _handle_batch(items: list[Any]) -> list[Any]:
        return [r for r in (server.handle_request(item) for item in items) if r is not None]

    def _run_batch(pool: str, items: list[Any], principal: Principal) -> list[Any]:
        """A batch with a tools/call. It is one pool job, and each item is one
        call (#932): a stop ends the batch between two items, never inside one."""
        out = []
        for item in items:
            try:
                resp = _run_call(_call_label(pool, item, principal), server.handle_request, item)
            except _ServerStoppingError:
                if not isinstance(item, dict) or "id" not in item:
                    continue
                resp = server._error_response(
                    item["id"], INTERNAL_ERROR, "Server is stopping; this request was not run"
                )
            if resp is not None:
                out.append(resp)
        return out

    @router.post("/mcp")
    @router.post("/mcp/", include_in_schema=False)
    async def mcp_post(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    ):
        principal = await _check_off_loop(request, creds)
        with principal_scope(principal):
            try:
                body = await request.json()
            except HTTPException:
                raise  # The body is too large (#1285).
            except Exception:
                return _jsonrpc_response(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                    status_code=400,
                    headers=_NO_STORE,
                )
            # #250: whether this server serves the legacy era at all -- fixed
            # at construction time by MCP_PROTOCOL_VERSIONS. With it off the
            # server is modern-only, and every transport rejection below is a
            # modern one (status mapping; batch/scalar/notification rules).
            legacy_enabled = bool(server._enabled_legacy)
            # JSON-RPC batch: legacy-only LocalCrab extension (#136) --
            # anything modern-flagged in or on the array is rejected outright,
            # and with the legacy era disabled EVERY array is, empty included
            # (#250).
            if isinstance(body, list):
                if not legacy_enabled or _batch_is_modern(request, body):
                    return _jsonrpc_response(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {
                                "code": -32600,
                                "message": (
                                    "JSON-RPC batch is a legacy-only extension; modern "
                                    "(2026-07-28) requests must be sent individually"
                                ),
                            },
                        },
                        status_code=400,
                        headers=_NO_STORE,
                    )
                pool = _choose_pool(body, principal)
                if pool is None:
                    out = _handle_batch(body)
                else:
                    out = await _offload(pool, _run_batch, pool, body, principal)
                if not out:
                    return Response(status_code=202, headers=_NO_STORE)
                return _jsonrpc_response(out, headers=_NO_STORE)

            # #250: a body that is neither an object nor an array is Invalid
            # Request (400 + -32600). #1051: a server with the legacy era
            # enabled failed on this shape with a 500.
            if not isinstance(body, dict):
                return _jsonrpc_response(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32600,
                            "message": "Invalid Request: the request body must be a JSON object",
                        },
                    },
                    status_code=400,
                    headers=_NO_STORE,
                )

            # #136: a single request runs under modern transport rules when
            # its body is modern-era OR it carries a modern version header --
            # a modern header on a legacy body must not slip through as
            # unvalidated legacy traffic (design §4.3.1).
            modern_http = (
                protocol.is_modern_request(body.get("method"), body.get("params") or {})
                or request.headers.get("mcp-protocol-version") in protocol.MODERN_VERSIONS
            )
            if modern_http:
                fault = _modern_header_fault(request, body)
                if fault is not None:
                    if "id" not in body:
                        # PR review R1: a NOTIFICATION failing header
                        # validation is rejected at the transport (400) with
                        # an empty body. The spec leaves the JSON-RPC error
                        # body optional (MAY) for rejected notifications;
                        # omitting it keeps this layer consistent with
                        # handle_request, which never answers a notification.
                        return Response(status_code=400, headers=_NO_STORE)
                    return _jsonrpc_response(
                        {
                            "jsonrpc": "2.0",
                            "id": body.get("id"),
                            "error": {"code": protocol.HEADER_MISMATCH, "message": fault},
                        },
                        status_code=400,
                        headers=_NO_STORE,
                    )
                if "id" not in body:
                    # PR review R3: a NOTIFICATION failing BODY validation
                    # (unsupported version with matching header, malformed
                    # _meta shape) must not be 202-acknowledged either.
                    # handle_request rightly stays silent for notifications,
                    # so the transport pre-checks the body here and rejects
                    # with the same empty-body 400 as a header fault.
                    # validate_modern is pure (no side effects on the second
                    # call inside handle_request), and a notification that
                    # PASSES it but names an unknown method stays a silent
                    # 202 -- JSON-RPC drops unknown-method notifications,
                    # exactly as the legacy path does.
                    body_fault = protocol.validate_modern(
                        body.get("params") or {}, server._enabled_modern
                    )
                    if body_fault is not None:
                        return Response(status_code=400, headers=_NO_STORE)
                    # PR review R5: the same courtesy for call-shape faults --
                    # a tools/call notification with a malformed name or
                    # arguments would otherwise be swallowed into a 202 by
                    # handle_request's notification silence. Shared validator,
                    # tools/call only; a VALID call notification still runs
                    # fire-and-forget and 202s.
                    if body.get("method") == "tools/call":
                        call_fault = protocol.validate_tools_call_params(
                            body.get("params") or {}
                        )
                        if call_fault is not None:
                            return Response(status_code=400, headers=_NO_STORE)
            elif not legacy_enabled and "id" not in body:
                # #250: a legacy-shaped NOTIFICATION on a modern-only server
                # must not be 202-acknowledged. handle_request rightly stays
                # silent for notifications, so the transport rejects it here
                # with the same empty-body 400 the modern notification faults
                # use (the error body is a spec MAY for rejected
                # notifications). Legacy-shaped REQUESTS (id present) fall
                # through: handle_request's legacy-disabled gate produces
                # their error envelope, and the status mapping below applies.
                return Response(status_code=400, headers=_NO_STORE)
            pool = _choose_pool([body], principal)
            if pool is None:
                resp = server.handle_request(body)
            else:
                resp = await _offload(
                    pool, _run_call, _call_label(pool, body, principal), server.handle_request, body
                )
            # Notifications (no id) get no body → 202 Accepted
            if resp is None:
                return Response(status_code=202, headers=_NO_STORE)
            # #136: modern requests carry the modern status mapping; #250: on
            # a modern-only server every single request does -- the JSON-RPC
            # error envelope is untouched either way, only the HTTP status
            # changes.
            if (modern_http or not legacy_enabled) and "error" in resp:
                status = _MODERN_ERROR_STATUS.get(resp["error"]["code"], 200)
                return _jsonrpc_response(resp, status_code=status, headers=_NO_STORE)
            return _jsonrpc_response(resp, headers=_NO_STORE)

    @router.get("/mcp")
    @router.get("/mcp/", include_in_schema=False)
    async def mcp_get(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    ):
        await _check_off_loop(request, creds)  # auth before the stateless-405 response
        # Stateless server offers no server→client SSE stream; per spec, 405.
        # #136: 2026-07-28 removed the GET stream endpoint outright, and
        # DELETE is no longer allowed either -- Allow shrinks to POST.
        return Response(status_code=405, headers={"Allow": "POST", **_NO_STORE})

    @router.delete("/mcp")
    @router.delete("/mcp/", include_in_schema=False)
    async def mcp_delete(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    ):
        await _check_off_loop(request, creds)
        # #136: 2026-07-28 prescribes 405 for DELETE on the MCP endpoint, and
        # the legacy Streamable HTTP revisions equally allow 405 from a server
        # that never minted a session (this one never did). Auth-first is kept
        # for parity with GET (401 before 405).
        return Response(status_code=405, headers={"Allow": "POST", **_NO_STORE})

    @router.get("/status")
    @router.get("/status/", include_in_schema=False)
    async def status(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    ):
        """#89: embedding calls of THIS process, remote and local fallback.

        Each server process has its own counts, so ask each one. The handler
        reads counters in memory. It builds no tool context and opens no
        vector store; only the token lookup reads the database.

        #1443: ``primary_backend`` is present only when no remote server is
        configured. Then the primary counts are those of the local model.
        """
        from opencrab.config import get_settings

        await _check_off_loop(request, creds)
        usage: dict[str, Any] = dict(PROCESS_USAGE.snapshot())
        if not get_settings().openai_api_bases:
            usage["primary_backend"] = "local"
        return JSONResponse({"embedding": usage}, headers=_NO_STORE)

    return router


def _on_mcp_router(request: Request) -> bool:
    """True for the paths ``mcp_router`` serves (/mcp, and /status since #89)
    and their trailing-slash aliases, and nothing else."""
    return request.url.path.rstrip("/") in ("/mcp", "/status")


def install_mcp_no_store(app: FastAPI) -> None:
    """Guarantee ``Cache-Control: no-store`` on every ``/mcp`` and ``/status`` response.

    The per-handler headers cover the responses this module writes, but not the
    ones the framework produces on its own -- 405s from route matching,
    OPTIONS, request-validation errors. When the credential rides in the URL
    (``allow_query_token``) those responses are just as sensitive as the
    successful ones: their *URLs* carry the secret.

    Applied at the app level rather than the router so it also covers whatever
    Starlette generates before a route is reached, and it must be installed on
    BOTH apps that mount the router -- ``create_app`` here and ``apps/api`` --
    since a header attached in one says nothing about the other.
    """

    @app.middleware("http")
    async def _no_store(request: Request, call_next):
        response = await call_next(request)
        if _on_mcp_router(request):
            response.headers["Cache-Control"] = "no-store"
        return response

    # The middleware above cannot reach a 500 produced by an unhandled
    # exception: Starlette's ServerErrorMiddleware sits *outside* the user
    # middleware stack, so that response is built after `_no_store` has
    # already returned. Registering a handler for bare Exception is what
    # Starlette hands to ServerErrorMiddleware itself, which is the only
    # layer that sees it -- verified by injecting a handler-level raise and
    # watching the 500 come back with no Cache-Control before this existed.
    async def _no_store_on_error(request: Request, exc: Exception):
        if not _on_mcp_router(request):
            # Registered app-wide because Starlette takes only one bare
            # Exception handler, but this function has no business changing
            # anything outside those paths -- apps/api serves /api/* from the same
            # app, and swapping its 500 body for this one would be a
            # behaviour change nobody asked for. Re-raising hands the request
            # straight back to ServerErrorMiddleware, which produces exactly
            # the response and logging it did before.
            raise exc
        return JSONResponse(
            {"detail": "Internal Server Error"}, status_code=500, headers=dict(_NO_STORE)
        )

    app.add_exception_handler(Exception, _no_store_on_error)


def install_mcp_origin_guard(app: FastAPI) -> None:
    """#136: Origin validation on every ``/mcp`` request (2026-07-28
    Streamable HTTP "Security & Endpoint" MUST -- DNS-rebinding defence).
    ``/status`` takes the same token, so it sits behind the same check (#89).

    App-level middleware, NOT a route check: framework-generated responses
    (e.g. the 405 for an unrouted PUT) must also sit behind it, so an
    invalid Origin gets 403 before routing happens at all. An absent Origin
    passes -- every measured non-browser consumer (lc_call/curl, Claude
    Code, server-to-server connector traffic) sends none. A present Origin
    must be loopback or exactly allowlisted via MCP_ALLOWED_ORIGINS.

    Install this BEFORE install_mcp_no_store on BOTH mounting apps:
    Starlette places the later-registered middleware outermost, and the
    no-store invariant must wrap this guard's 403 as well. The 403 also
    carries _NO_STORE directly, so a future ordering mistake degrades to
    redundancy rather than cache exposure.
    """
    from opencrab.config import get_settings

    try:
        allowed = protocol.parse_allowed_origins(
            getattr(get_settings(), "mcp_allowed_origins", None)
        )
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc

    @app.middleware("http")
    async def _origin_guard(request: Request, call_next):
        if _on_mcp_router(request):
            origin = request.headers.get("origin")
            if origin is not None and not protocol.origin_allowed(origin, allowed):
                return JSONResponse(
                    {"detail": "Origin not allowed"}, status_code=403, headers=dict(_NO_STORE)
                )
        return await call_next(request)


@asynccontextmanager
async def _startup_registry_check(app: FastAPI) -> Any:
    """#147 §3.11: refuse ASGI startup when the graph holds pack_ids the
    ``packs`` registry has never heard of.

    Deliberately an ASGI ``lifespan``, not code that runs inline in
    ``create_app()``: this app's stores are otherwise built lazily
    (``mcp_router()``'s tool dispatch builds its own via
    ``opencrab.mcp.tools._get_context`` on the first ``tools/call``, and its
    own auth lookup store is separately lazy too -- see
    ``TestAuthDoesNoWorkForAnonymousCallers`` in tests/test_auth_boundary.py,
    which pins that constructing this app and rejecting an unauthenticated
    caller must not touch disk). Building sql/graph stores directly inside
    ``create_app()`` would run this check -- and create graph.db/opencrab.db
    -- every time a test merely calls ``create_app()`` to get an app object,
    which is exactly the "authenticating does work on the caller's behalf"
    failure mode that boundary exists to prevent. An ASGI lifespan instead
    only fires when the app is actually served: real ``uvicorn.run()``
    traffic, or a test that opts in via ``with TestClient(app) as client:``.
    Built directly via the store factory (not ``_get_context``, which also
    loads the vector/doc/billing stores this check does not need) and closed
    again immediately after.

    #959: then the search caches load in the background, while the app serves requests.
    """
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
        logger.warning(off)
    async with mcp_shutdown_scope():
        # Build both stores inside the try (#578). A constructor raises when
        # write.lock stays busy. The finally block then closes the store that
        # already exists.
        startup_sql = startup_graph = None
        try:
            # #892: Starlette가 기동 예외를 문자열로 바꿔 Uvicorn에 넘기므로 기록 정제기가 보지 못한다.
            with db_errors.reraise_redacted(logger, "MCP HTTP startup registry check failed"):
                refuse_unready_folder(cfg)  # 거부할 폴더에 SQL 파일을 만들지 않는다(#773, #1006).
                refuse_unready_local_model(cfg)
                startup_sql = make_sql_store(cfg)
                startup_graph = make_graph_store(cfg)
                assert_registry_covers_graph(startup_sql, startup_graph)
                warn_storage(cfg, startup_graph, log=logger)
        finally:
            for store in (startup_sql, startup_graph):
                close = getattr(store, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
        cancel_warm = _start_warm()
        try:
            yield
        finally:
            cancel_warm()


def create_app(*, allow_query_token: bool = False) -> FastAPI:
    """Lightweight FastAPI app for ``serve --transport http`` — MCP router + healthz."""
    refuse_stale_shared_secret_env()
    if allow_query_token:
        logger.warning(
            "?token= query-parameter auth is ENABLED. The credential will appear "
            "in reverse-proxy logs, browser history and Referer headers "
            "(this server masks it in its own logs). Rotate these tokens more often than header-borne ones, and "
            "issue a separate token per client so one leak revokes one client. "
            "See docs/mcp-client-auth.md."
        )

    app = RequestContextApp(docs_url=None, redoc_url=None, lifespan=_startup_registry_check)
    app.include_router(mcp_router(allow_query_token=allow_query_token))
    # #136: guard first, no_store second -- the later registration is the
    # outer middleware, and no-store must wrap the guard's 403 responses.
    install_mcp_origin_guard(app)
    install_mcp_no_store(app)
    install_body_read_rules(app)

    @app.get("/healthz")
    async def healthz():  # auth-exempt: lets cloudflared / monitoring probe freely
        return PlainTextResponse("ok")

    return app
