from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading
from collections import Counter, deque
from collections.abc import Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import uuid4

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)
from pydantic.functional_validators import ModelWrapValidatorHandler
from pydantic_core import to_jsonable_python

from opencrab.auth import TOKEN_STORE_RETRY_AFTER, Principal
from opencrab.common.graph_identity import (
    EdgeIdentityConflict,
    GraphSchemaMigrationRequired,
    GraphWriteUnavailable,
    NodeIdentityConflict,
)
from opencrab.common.json_walk import MAX_REQUEST_DEPTH, nested_deeper_than
from opencrab.config import get_settings
from opencrab.grammar.meanings import GrammarNameError
from opencrab.grammar.validator import describe_grammar
from opencrab.locking import WriteLockBusyError, close_quietly, write_lock
from opencrab.mcp.tools import client_error_text, safe_tool_error
from opencrab.observability import db_errors
from opencrab.observability.auth_log import AuthLog, credential_fault
from opencrab.observability.error_origin import OperatorActionError, type_or_action
from opencrab.observability.tool_calls import timed_call
from opencrab.ontology import property_patch
from opencrab.ontology.builder import (
    GRAPH_WRITE_NOT_CONFIRMED,
    OntologyBuilder,
    graph_write_failed,
    refuse_new_edge,
    refuse_new_node,
)
from opencrab.ontology.claim_status import (
    STALE,
    ClaimNotFoundError,
    ClaimStatusConflictError,
)
from opencrab.ontology.impact import CHANGE_TYPES, ImpactEngine, check_change_type
from opencrab.ontology.query import MAX_GRAPH_DEPTH, HybridQuery, query_options
from opencrab.pack.prepared_write import (
    WritePlan,
    plan_claim_status,
    plan_node_update,
    plan_nodes,
    plan_source,
    prepared_write,
)
from opencrab.pack.read_scope import assert_registry_covers_graph, read_scope
from opencrab.pack.request_items import item_problem
from opencrab.pack.write_gate import (
    CONFLICT_UNVERIFIABLE,
    IdentityUnverifiableError,
    identity_rejection,
    public_properties,
    reject_boundary_identity,
)
from opencrab.request_context import RequestContextApp
from opencrab.services.pack_selection import (
    mcp_warning_text,
    resolve_packs,
    validate_pack_family,
)
from opencrab.stores._pg_data_dir import DataDirMismatchError
from opencrab.stores._single_file import (
    REFUSED_GRAPH_UNAVAILABLE,
    REFUSED_PACK_CHANGED,
    PackStateChangedError,
)
from opencrab.stores.factory import (
    embedding_fallback_off,
    make_doc_store,
    make_graph_store,
    make_sql_store,
    make_vector_store,
    refuse_unready_folder,
    refuse_unready_local_model,
    warn_storage,
)

logger = logging.getLogger("opencrab.api")
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=getattr(logging, get_settings().log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

security = HTTPBearer(auto_error=False)
FREE_MAX_VECTORS = 1000
FREE_MAX_SOURCES = 1
# Fixed response texts of a write that the stores refused (#948, #952).
_SOURCE_NOT_CONFIRMED = "no store confirmed the source text; see stores for the status of each store"
_PACK_CHANGED = (
    "the pack is being deleted or was replaced; read the pack again before you resend this write"
)


def _check_body(value: Any) -> Any:
    """Refuse a decoded body that a store or a response cannot carry.

    A lone surrogate in a key or a value (#678): UTF-8 cannot carry one. A stored one
    makes every later response that contains it fail. Deep nesting (#1010): the checks and
    the stores below walk the value recursively.
    """
    if nested_deeper_than(value, MAX_REQUEST_DEPTH):
        raise ValueError(f"request body must not be nested deeper than {MAX_REQUEST_DEPTH} levels")
    try:
        json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("request body must not contain lone surrogate code points") from None
    return value


class ApiRequest(BaseModel):
    """The base of every ``/api`` request model.

    An unknown field is an error (#644). A field that the server drops makes the
    caller believe that the server applied it.
    """

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="wrap")
    @classmethod
    def _check_text(cls, data: Any, handler: ModelWrapValidatorHandler[Any]) -> Any:
        # The field rules run first: their errors name the field. pydantic stops at a key
        # with a lone surrogate and names no field, so such a key goes in as "?". It stays
        # unknown, because no field name has that character.
        fields = data
        if isinstance(data, dict):
            fields = {key.encode("utf-8", "replace").decode("utf-8"): value for key, value in data.items()}
        model = handler(fields)
        # `dict[str, Any]` and `Any` fields accept every string, so check the whole body.
        _check_body(data)
        return model


class IngestRequest(ApiRequest):
    text: str = Field(..., min_length=1, description="Text to ingest into the ontology vector layer.")
    source_id: str | None = Field(default=None, description="Optional stable source identifier.")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Optional metadata for the ingested source.")


class QueryRequest(ApiRequest):
    question: str = Field(..., min_length=1, pattern=r"\S", description="Natural language query.")
    spaces: list[str] | None = Field(default=None, description="Optional space filter.")
    limit: int = Field(default=10, ge=1, le=25, description="Maximum result count.")
    offset: StrictInt = Field(
        default=0, ge=0,
        description="Position inside the window of the first `limit` results. Keep the same limit for the next page.",
    )
    graph_depth: int = Field(default=1, ge=1, le=MAX_GRAPH_DEPTH, description="Neighborhood expansion depth.")
    pack_ids: list[str] | None = Field(default=None, description="Restrict search to these content packs.")
    pack_family: StrictStr | None = Field(
        default=None,
        description=(
            "Search a family of packs with one value. Members are the packs you can read "
            "whose id equals this value or starts with it followed by '-', '.' or '_' "
            "(\"conv\" takes \"conv-a\", not \"convx\"). Packs you cannot read never join. "
            "Joined with pack_ids (union). Wins over auto_pack. A family with no readable "
            "pack returns empty results and a warning; it never widens to all your packs, "
            "and the keyword fallback does not run. Null is the same as omission. Must not "
            "end with '-', '.' or '_'. (#585)"
        ),
    )
    auto_pack: bool | None = Field(
        default=None,
        description="Also search in the one pack that best fits the question, and give its results in turn with the results of all packs. On by default when no pack is named; false searches once and is faster.",
    )
    include_unpackaged: bool = Field(default=False, description=("IGNORED (#147). Reads are always scoped to the packs you can read; data belonging to no pack is outside every scope. Passing true returns a warning, not unpackaged rows."))
    # #810 HS1 (design 9, 11) and #868: the time coordinates and the replay coordinates of an
    # earlier response's as_of block. The type is Any so that the version rules give the same
    # error names as MCP (design 13).
    valid_at: Any = Field(
        default=None,
        description=(
            "Validity time. A date-time needs an offset; a date uses the time zone of each "
            "result unit. Not with valid_window. (#810, #868)"
        ),
    )
    known_at: Any = Field(
        default=None,
        description="Record time with an offset: what the store knew then. Not with known_seq. (#810, #868)",
    )
    known_seq: Any = Field(default=None, description="as_of.known_seq of an earlier response. Give it with epoch. (#810)")
    epoch: Any = Field(default=None, description="as_of.epoch of an earlier response. Give it with known_seq. (#810)")
    valid_window: Any = Field(default=None, description="as_of.valid_window of an earlier response. (#810)")

    @field_validator("pack_family")
    @classmethod
    def _check_pack_family(cls, value: str | None) -> str | None:
        # #585: the same rule as MCP; a ValueError here becomes a 422 response.
        return validate_pack_family(value)


class ImpactRequest(ApiRequest):
    node_id: str = Field(..., min_length=1)
    change_type: str = Field(default="update", min_length=1, description=f"One of: {', '.join(CHANGE_TYPES)}.")
    depth: int = Field(default=2, ge=1, le=5)

    @field_validator("change_type")
    @classmethod
    def _check_change_type(cls, value: str) -> str:
        return check_change_type(value)  # #1148: a ValueError here becomes a 422 response.


class NodeRequest(ApiRequest):
    space: str = Field(..., min_length=1)
    node_type: str = Field(..., min_length=1)
    node_id: str = Field(..., min_length=1)
    properties: dict[str, Any] = Field(default_factory=dict)
    pack_id: str | None = Field(default=None, description="Optional destination pack_id. Defaults to the caller's default pack.")


class ClaimStatusRequest(ApiRequest):
    node_id: str = Field(..., min_length=1)
    status: str = Field(..., description="One of candidate, validated, promoted, rejected.")


class VisibilityRequest(ApiRequest):
    visibility: str = Field(..., min_length=1, description="One of opencrab.pack.ownership.VISIBILITIES.")


class NodeUpdateRequest(ApiRequest):
    node_id: str = Field(..., min_length=1)
    set: dict[str, Any] | None = None
    unset: list[str] | None = None


class EdgeUpdateRequest(ApiRequest):
    from_id: str = Field(..., min_length=1)
    relation: str = Field(..., min_length=1)
    to_id: str = Field(..., min_length=1)
    set: dict[str, Any] | None = None
    unset: list[str] | None = None


class EdgeRequest(ApiRequest):
    from_space: str = Field(..., min_length=1)
    from_id: str = Field(..., min_length=1)
    relation: str = Field(..., min_length=1)
    to_space: str = Field(..., min_length=1)
    to_id: str = Field(..., min_length=1)
    properties: dict[str, Any] = Field(default_factory=dict)
    pack_id: str | None = Field(default=None, description="Optional destination pack_id. Defaults to the caller's default pack.")


@dataclass(frozen=True)
class AuthContext:
    user_id: str
    tier: str
    # #147: the verified Principal, so every scoped read on this request can
    # derive its pack filter from opencrab.pack.read_scope.read_scope(sql,
    # principal) instead of a second, ad-hoc identity. `user_id` stays a
    # separate field (== principal.user_id) rather than being removed,
    # because ~30 existing reads of `auth.user_id` in this module (owner
    # stamping, ingest quota checks, audit attribution, /api/usage) must not
    # all change at once for an unrelated reason.
    principal: Principal


@dataclass(frozen=True)
class CountResult:
    """Result of a counter query.

    `status` distinguishes a real 0 from a degraded count:
      - "ok": value is accurate
      - "unavailable": underlying store is not connected
      - "timeout": query exceeded a deadline (statement timeout, etc.)
      - "error": unexpected exception; see `detail`
    """

    value: int = 0
    status: str = "ok"
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"value": self.value, "status": self.status}
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass
class ApiContext:
    settings: Any
    graph: Any
    vector: Any
    docs: Any
    sql: Any
    hybrid: HybridQuery
    impact: ImpactEngine
    records: _RecordQueue = field(default_factory=lambda: _RecordQueue())


def _tier() -> str:
    tier = get_settings().opencrab_tier.strip().lower()
    return tier if tier in {"free", "pro", "api"} else "free"


def _limits_for_tier(tier: str) -> dict[str, int | None]:
    if tier == "free":
        return {"max_vectors": FREE_MAX_VECTORS, "max_sources": FREE_MAX_SOURCES}
    return {"max_vectors": None, "max_sources": None}


def _is_timeout_exc(exc: BaseException) -> bool:
    """Detect timeout exceptions by name: the builtin and the SQLAlchemy pool share it."""
    return type(exc).__name__ == "TimeoutError"


def _classify_count_exc(exc: BaseException) -> CountResult:
    # #895: 응답의 detail에는 예외 형 이름만 싣는다(#168). 저장소 예외 문장은 행 값이나 SQL 문장을 담는다.
    # 기록 factory가 밖에서 온 예외의 문장을 뺀다(#909).
    name = type(exc).__name__
    status = "timeout" if _is_timeout_exc(exc) else "error"
    try:
        logger.warning("usage count failed: status=%s error_type=%s: %s", status, name, exc)
    except Exception:  # noqa: BLE001 -- 기록 실패가 집계 결과를 바꾸지 않는다
        pass
    return CountResult(value=0, status=status, detail=name)


def _safe_count(fn: Any) -> CountResult:
    """Wrap a zero-arg counter callable into a CountResult."""
    try:
        return CountResult(value=int(fn()), status="ok")
    except Exception as exc:
        return _classify_count_exc(exc)


def _docs_available(docs: Any) -> bool:
    return bool(getattr(docs, "available", False))


def _source_owner(docs: Any, source_id: str) -> str | None:
    """The user of a stored source, or None when no such source exists.

    A row that cannot be read is not a missing row (#952). As a missing row it became
    a new source, and the limit of the free tier answered 429 for an update.
    """
    if not _docs_available(docs):
        return None

    try:
        source = docs.get_source(source_id)
    except Exception as exc:  # noqa: BLE001 -- the handler logs the chained cause
        raise identity_rejection("source", source_id, CONFLICT_UNVERIFIABLE) from exc

    if not source:
        return None
    if source.get("property_decode_error"):
        raise identity_rejection("source", source_id, CONFLICT_UNVERIFIABLE)
    metadata = source.get("metadata") or {}
    return metadata.get("user_id")


def _log_event(docs: Any, event_type: str, user_id: str, details: dict[str, Any]) -> None:
    """Write one audit or metering row. A lost row never changes the response.

    In single SQLite file mode the write waits for ``write.lock``. A request that does
    not hold that lock uses ``ApiContext.records`` instead (#949).
    """
    reason = _write_event(docs, event_type, user_id, details)
    if reason is not None:
        _warn_event_lost(event_type, details, reason)


def _write_event(
    docs: Any, event_type: str, user_id: str, details: dict[str, Any], timestamp: datetime | None = None
) -> str | None:
    """Write the row. Return None, or the reason why it is lost."""
    if not _docs_available(docs):
        return "unavailable"
    try:
        docs.log_event(event_type, subject_id=user_id, details=details, timestamp=timestamp)
    except Exception as exc:  # noqa: BLE001 -- the caller logs the reason
        return db_errors.safe_error_text(exc)
    return None


def _warn_event_lost(event_type: str, details: dict[str, Any], reason: str) -> None:
    """#945: each lost row leaves one WARNING. It carries only fixed identifiers: the
    event type, the metered endpoint and the error type. The details hold the question
    and an exception text can hold a path or a row value, so neither is logged.
    """
    logger.warning(
        "REST audit record lost: event=%s endpoint=%s error=%s",
        event_type, details.get("endpoint", "-"), reason,
    )


# How many rows can wait for the writer. A row is small (the question is cut at 240
# characters). The limit bounds the memory and the rows that a killed process loses.
_RECORD_LIMIT = 1000


class _RecordQueue:
    """The audit and metering rows of requests that must not wait for them (#949).

    One daemon thread writes the rows in the order of ``add``. Each row has the time of
    its ``add``. ``_changed`` guards the state. No write and no thread wait runs under it.
    """

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._waiting: deque[tuple[Any, str, str, dict[str, Any], datetime]] = deque()
        self._writing: tuple[Any, str, str, dict[str, Any], datetime] | None = None
        self._writer: threading.Thread | None = None
        self._closed = False

    def add(self, docs: Any, event_type: str, user_id: str, details: dict[str, Any]) -> None:
        with self._changed:
            reason = self._refusal()
            if reason is None:
                self._waiting.append((docs, event_type, user_id, details, datetime.now(UTC)))
                self._changed.notify()
        if reason is not None:
            _warn_event_lost(event_type, details, reason)

    def _refusal(self) -> str | None:
        if self._closed:
            return "server stopped"
        if len(self._waiting) >= _RECORD_LIMIT:
            return "queue full"
        if self._writer is None or not self._writer.is_alive():  # a log handler can raise in the thread
            writer = threading.Thread(target=self._write, name="rest-records", daemon=True)
            try:
                writer.start()
            except RuntimeError as exc:  # the process has no thread left
                return db_errors.safe_error_text(exc)
            self._writer = writer
        return None

    def _write(self) -> None:
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._waiting or self._closed)
                if not self._waiting:
                    return
                row = self._writing = self._waiting.popleft()
            reason = _write_event(*row)
            with self._changed:
                reported = self._writing is None  # ``abandon`` named this row
                self._writing = None
            if reason is not None and not reported:
                _warn_event_lost(row[1], row[3], reason)

    def close(self) -> None:
        """Take no more rows. Return when the thread has written the waiting rows and ended.

        The wait has no limit: no store closes under a write. The server ends this
        cleanup at the limit of ``mcp_shutdown_scope`` and then calls ``abandon``.
        """
        with self._changed:
            self._closed = True
            self._changed.notify()
            writer = self._writer
        if writer is not None:
            writer.join()

    def abandon(self) -> None:
        """Name the rows that have no result when the server ends.

        A waiting row is lost: no thread takes it after this call. The row that the thread
        writes now can still reach the store, so it is only not confirmed. This runs after
        the limit of the cleanup, so lost rows with the same identifiers share one line.
        """
        with self._changed:
            self._closed = True
            writing, self._writing = self._writing, None
            waiting = list(self._waiting)
            self._waiting.clear()
            self._changed.notify()
        if writing is not None:
            logger.warning(
                "REST audit record not confirmed: event=%s endpoint=%s",
                writing[1], writing[3].get("endpoint", "-"),
            )
        counts = Counter((row[1], row[3].get("endpoint", "-")) for row in waiting)
        for (event_type, endpoint), count in counts.items():
            _warn_event_lost(event_type, {"endpoint": endpoint}, f"server stopped count={count}")


def _count_in_store(docs: Any, method: str, *args: str) -> CountResult:
    """Count in the store. A listing has a limit, so its rows are not a total (#960)."""
    if not _docs_available(docs):
        return CountResult(value=0, status="unavailable")
    return _safe_count(lambda: getattr(docs, method)(*args))


def _count_user_nodes(docs: Any, user_id: str) -> CountResult:
    return _count_in_store(docs, "count_nodes_by_owner", user_id)


def _count_user_sources(docs: Any, user_id: str) -> CountResult:
    return _count_in_store(docs, "count_sources_by_user", user_id)


def _count_user_queries(docs: Any, user_id: str) -> CountResult:
    return _count_in_store(docs, "count_audit_events", user_id, "query")


def _recent_activity(docs: Any, user_id: str, limit: int = 8) -> list[dict[str, Any]]:
    if not _docs_available(docs):
        return []

    try:
        rows = docs.get_audit_log(limit=limit, subject_id=user_id)
    except Exception:
        return []

    return [
        {
            "event_type": row.get("event_type"),
            "timestamp": row.get("timestamp"),
            "details": row.get("details") or {},
        }
        for row in rows
    ]


def _meter_call(ctx: ApiContext, auth: AuthContext, endpoint: str, *, in_write_lock: bool = False) -> None:
    """Meter one request. A caller that holds ``write.lock`` writes the row at once (#949)."""
    if auth.tier != "api":
        return

    record = _log_event if in_write_lock else ctx.records.add
    record(ctx.docs, "api_meter", auth.user_id, {"endpoint": endpoint, "tier": auth.tier})


def _build_context() -> ApiContext:
    settings = get_settings()

    # #140: build into a list so a factory raising part-way through can close
    # what already exists.
    built: list[Any] = []

    def _make(factory: Any, *args: Any) -> Any:
        store = factory(*args)
        built.append(store)
        return store

    try:
        graph = _make(make_graph_store, settings)
        vector = _make(make_vector_store, settings)
        docs = _make(make_doc_store, settings)
        sql = _make(make_sql_store, settings)
        # The boundary runs to the ApiContext return, not just to the last
        # factory (#140). Engine construction can raise -- an invalid tunable
        # parsed inside HybridQuery, say -- and stopping the boundary earlier
        # left four open stores for the traceback to carry off.
        return ApiContext(
            settings=settings,
            graph=graph,
            vector=vector,
            docs=docs,
            sql=sql,
            hybrid=HybridQuery(vector, graph, doc_store=docs, **query_options(settings)),
            impact=ImpactEngine(graph),
        )
    except BaseException:
        for store in reversed(built):
            close_quietly(store, f"{type(store).__name__} (context cleanup)", log=logger)
        raise


def _stop_bm25_worker(hybrid: Any) -> None:
    """Stop the BM25 rebuild worker, then wait until it ends (#568).

    REST ingest starts that worker once the query object has a doc store.
    ``HybridQuery.stop_bm25_worker`` holds the contract that REST and MCP share
    (#590). REST waits without a time limit: no store closes under a live worker.
    Section 3.3 of docs/issue-568-rest-doc-store.md states it. The server ends
    this cleanup at the limit of ``mcp_shutdown_scope`` (#933).
    """
    if hybrid is None:
        return
    try:
        hybrid.stop_bm25_worker()
    except Exception as exc:
        logger.debug("Failed to stop the BM25 worker: %s", exc)


def _close_context(ctx: ApiContext | None) -> None:
    if ctx is None:
        return

    _stop_bm25_worker(getattr(ctx, "hybrid", None))
    ctx.records.close()
    for store_name in ("graph", "docs", "vector", "sql"):
        store = getattr(ctx, store_name, None)
        close = getattr(store, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:
                logger.debug("Failed to close %s: %s", store_name, exc)


@asynccontextmanager
async def lifespan(app: FastAPI) -> Any:
    from opencrab.mcp.http_app import mcp_shutdown_scope, refuse_stale_shared_secret_env

    refuse_stale_shared_secret_env()
    # The assignment itself is INSIDE the scope, not before it. Two hazards, one
    # boundary (#140). The guard below can refuse startup, and a refusal
    # outside the scope left a fully built context open for the life of the process. And an
    # asynchronous interrupt landing between the assignment and the scope would
    # do the same. close() reads through getattr, so it copes with the
    # attribute never having been set.
    #
    # #932: the /mcp routes of this app build their own context. The scope closes
    # it and ends lock waits, those of the startup below included, when a stop
    # signal arrives. #933: it closes both contexts only when no REST request and
    # no /mcp call still runs.
    def close() -> None:
        _close_context(getattr(app.state, "context", None))

    try:
        async with mcp_shutdown_scope(close):
            # #892: Starlette가 기동 예외를 문자열로 바꿔 Uvicorn에 넘기므로 기록 정제기가 보지 못한다.
            # 그래서 기동 단계만 감싼다. yield는 밖에 두어 종료 단계의 예외는 그대로 둔다.
            with db_errors.reraise_redacted(logger, "API startup failed"):
                if off := embedding_fallback_off(get_settings()):
                    logger.warning(off)
                refuse_unready_folder(get_settings())  # 거부할 폴더에 파일을 만들지 않는다(#1006).
                refuse_unready_local_model(get_settings())
                app.state.context = _build_context()
                # #147: the registry/graph reconciliation guard needs a live sql + graph
                # store, so it cannot run before _build_context() the way
                # refuse_stale_shared_secret_env() does -- there is nothing to check
                # against yet at that point.
                assert_registry_covers_graph(app.state.context.sql, app.state.context.graph)
                warn_storage(get_settings(), app.state.context.graph, log=logger)
            yield
    finally:
        # #949: a request that still runs, or a cleanup over its limit, leaves rows here.
        ctx = getattr(app.state, "context", None)
        if ctx is not None:
            ctx.records.abandon()


# Not ``request.state``: a server that does not copy the state for each request would share it.
_AUTH_KEY = "opencrab.auth"


class TokenFirstRoute(APIRoute):
    """Check the token before FastAPI reads the request body (#1285).

    FastAPI reads the whole body before it solves the dependencies. So a client without
    a token could make the server hold a large body. The routes keep their own
    ``Depends(require_auth)``, and it finds the answer of this check.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()
        if all(dependency.call is not require_auth for dependency in self.dependant.dependencies):
            return handle

        async def token_first(request: Request) -> Response:
            # Only tests replace a dependency. FastAPI solves the replacement.
            if not app.dependency_overrides:
                request.scope[_AUTH_KEY] = await run_in_threadpool(
                    require_auth, request, await security(request), get_context()
                )
            return await handle(request)

        return token_first


app = RequestContextApp(
    title="OpenCrab SaaS API",
    version="2.0.0",
    lifespan=lifespan,
)
app.router.route_class = TokenFirstRoute  # before the first route

cors_origins = [
    item.strip()
    for item in get_settings().opencrab_cors_origins.split(",")
    if item.strip()
]
# Fail CLOSED on an empty allowlist (#145). The previous `cors_origins or ["*"]`
# turned "the operator set OPENCRAB_CORS_ORIGINS to an empty value" into "every
# origin may send credentialed requests" -- the opposite of what clearing a
# setting should mean. An empty list means no cross-origin access; a browser
# deployment must name its origins explicitly. (`*` with
# allow_credentials=True is rejected by browsers anyway, so the old fallback
# was both unsafe in intent and broken in practice.)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(RequestValidationError)
async def _invalid_request(request: Request, exc: RequestValidationError) -> Response:
    """The 422 response of FastAPI without ``input`` (#678).

    ``input`` repeats what the caller sent. It can hold a credential, and a lone
    surrogate or a NaN in it makes the response fail with status 500.
    """
    errors = [{key: value for key, value in error.items() if key != "input"} for error in exc.errors()]
    return await request_validation_exception_handler(request, RequestValidationError(errors))


@app.exception_handler(OperatorActionError)
async def _operator_must_act(_request: Request, exc: OperatorActionError) -> Response:
    """The server cannot do this write until its operator acts (#947). The text is a constant of this codebase."""
    return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"detail": str(exc)})


def get_context() -> ApiContext:
    return app.state.context


_AUTH_LOG = AuthLog(logger, "REST")


def require_auth(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    ctx: ApiContext = Depends(get_context),
) -> AuthContext:
    """Derive the principal from a per-user bearer token (#145).

    Replaces the pre-#145 shared ``OPENCRAB_API_KEY`` + client-asserted
    ``X-User-Id`` header: that let any key holder impersonate any user
    (#143's #72). The principal is now verified server-side
    (``opencrab.auth.verify_token``) and every downstream use of
    ``auth.user_id`` in this module -- owner stamping, ingest quota checks,
    audit attribution, ``/api/usage`` -- reads this server-derived value
    instead of a client-supplied one.
    """
    from opencrab.auth import token_store_unavailable_reason, verify_token

    checked = request.scope.get(_AUTH_KEY)
    if checked is not None:  # TokenFirstRoute called this function before (#1285).
        return checked
    presented = (
        credentials.credentials
        if (credentials is not None and credentials.scheme.lower() == "bearer")
        else None
    )
    try:
        principal = verify_token(ctx.sql, presented) if presented else None
    except Exception as exc:
        # #601: a store that cannot answer right now says nothing about the
        # token. Answer 503, not 500. Let every other error leave this
        # dependency as before. Do not read `ctx.sql.available`: the store is
        # built once at startup and nothing refreshes the flag.
        reason = token_store_unavailable_reason(exc)
        if reason is None:
            raise
        _AUTH_LOG.unavailable(reason)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication temporarily unavailable",
            headers={"Retry-After": TOKEN_STORE_RETRY_AFTER, "Cache-Control": "no-store"},
        ) from None
    if principal is None:
        # #1256: only the log line names the reason.
        _AUTH_LOG.refused("unknown_token" if presented else credential_fault(request.headers.get("authorization")))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return AuthContext(user_id=principal.user_id, tier=_tier(), principal=principal)


def _enforce_ingest_limits(ctx: ApiContext, auth: AuthContext, source_id: str) -> None:
    if auth.tier != "free":
        return

    source_owner = _source_owner(ctx.docs, source_id)
    if source_owner and source_owner != auth.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Source '{source_id}' belongs to another user.",
        )

    if source_owner:
        return

    current_sources = _count_user_sources(ctx.docs, auth.user_id).value
    if current_sources >= FREE_MAX_SOURCES:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Free tier is limited to {FREE_MAX_SOURCES} source.",
        )

    current_vectors = current_sources
    if current_vectors >= FREE_MAX_VECTORS:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Free tier is limited to {FREE_MAX_VECTORS} vectors.",
        )


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    """Auth-exempt liveness probe (#147).

    Locking /api/status behind require_auth (below) removes this app's only
    unauthenticated probe -- monitoring and cloudflared health checks would
    have nothing to poll. This endpoint intentionally carries none of
    /api/status's payload: no storage_mode, no per-store availability. Those
    fields are exactly what #147 is closing off from unauthenticated callers,
    so a "trimmed" /api/status here would still leak them. Mirrors
    opencrab/mcp/http_app.py's own auth-exempt /healthz.
    """
    return {"ok": True}


@app.get("/api/status")
def get_status(
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    return {
        "ok": True,
        "service": "opencrab-api",
        "tier": _tier(),
        "storage_mode": get_settings().storage_mode,
        "stores": {
            "graph": {"available": bool(getattr(ctx.graph, "available", False)), "healthy": bool(_safe_count(ctx.graph.ping).value)},
            "vector": {"available": bool(getattr(ctx.vector, "available", False)), "healthy": bool(_safe_count(ctx.vector.ping).value)},
            "docs": {"available": bool(getattr(ctx.docs, "available", False)), "healthy": bool(_safe_count(ctx.docs.ping).value)},
            "sql": {"available": bool(getattr(ctx.sql, "available", False)), "healthy": bool(_safe_count(ctx.sql.ping).value)},
        },
    }


@app.get("/api/manifest")
def get_manifest(
    space: str | None = None,
    relation: str | None = None,
    auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    ctx = get_context()
    _meter_call(ctx, auth, "/api/manifest")
    try:
        return describe_grammar(space, relation)
    except GrammarNameError as exc:
        raise HTTPException(status_code=422, detail=exc.payload()) from exc


@app.post("/api/ingest")
def ingest_text(
    payload: IngestRequest,
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    # #148: refuse caller-supplied identity BEFORE any server default is
    # filled in -- run it later and the server's own value is what gets
    # rejected. The MCP dispatcher has done this since #145; REST had no
    # equivalent, so the two surfaces disagreed on the same keys. Ahead of
    # resolve_write_pack too: that creates the caller's default pack, and an
    # invalid request must not leave a registry row behind.
    try:
        reject_boundary_identity({"metadata": payload.metadata})
    except ValueError as exc:
        # Client error, not a 500 -- same shape the grammar failures below use.
        raise HTTPException(status_code=422, detail=client_error_text("ingest", exc)) from exc
    from opencrab.auth import principal_scope
    from opencrab.pack.ownership import resolve_write_pack
    from opencrab.pack.source_writer import (
        check_source_metadata,
        preflight_source_write,
        source_write_confirmed,
        write_source,
    )

    # #1068: the id is in the response of every reader, so it does not hold the id of the user.
    source_id = payload.source_id or f"src-{uuid4().hex}"
    try:
        # #1169: before the limits, so that a wrong value is a 422 for every caller.
        metadata = check_source_metadata({"source_id": source_id, **payload.metadata}, source_id=source_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=client_error_text("ingest", exc)) from exc

    def plan() -> WritePlan | None:
        try:
            _enforce_ingest_limits(ctx, auth, source_id)
        except HTTPException:
            return None  # the write refuses this request under the lock
        return plan_source(
            graph=ctx.graph, docs=ctx.docs, vector=ctx.vector, sql=ctx.sql, principal=auth.principal,
            pack_id=None, text=payload.text, source_id=source_id, metadata=metadata,
        )

    try:
        with prepared_write("rest: ingest", plan, write_lock):
            _enforce_ingest_limits(ctx, auth, source_id)
            # IngestRequest carries no pack_id field, so every REST ingest lands
            # in the caller's default pack (unlike /api/nodes /api/edges, which
            # accept an explicit one). #661: this call creates the registry row
            # of a caller with no default pack, so `admit` checks the request
            # first. A rejection from `admit` is a client error of the same
            # kind, and the handler below maps it to status 422. It creates no
            # row.
            target_pack_id = resolve_write_pack(
                ctx.sql, auth.principal, None,
                admit=lambda new_pack_id: preflight_source_write(
                    ctx.docs, ctx.vector, ctx.graph,
                    text=payload.text, source_id=source_id, metadata=metadata,
                    principal=auth.principal, pack_id=new_pack_id,
                ),
            )
            with principal_scope(auth.principal):
                receipt = write_source(
                    ctx.sql, ctx.hybrid, ctx.docs, ctx.vector,
                    graph=ctx.graph,
                    text=payload.text, source_id=source_id,
                    metadata=metadata, pack_id=target_pack_id,
                )
            # #948: `write_source` reports a failed store in the receipt and does not
            # raise. Record and meter only a source whose text a store has.
            landed = source_write_confirmed(receipt.get("stores") or {})
            if landed:
                _log_event(
                    ctx.docs,
                    "ingest",
                    auth.user_id,
                    {
                        "source_id": source_id,
                        "text_length": len(payload.text),
                        "tier": auth.tier,
                    },
                )
                _meter_call(ctx, auth, "/api/ingest", in_write_lock=True)
    except HTTPException:
        raise
    except IdentityUnverifiableError as exc:
        raise _write_raised("ingest", exc) from None
    except (ValueError, NodeIdentityConflict) as exc:
        # Ownership-tag invariant violation (#171) — a client error, not a 500.
        # Same disposition the node/edge endpoints already give ValueError.
        #
        # NodeIdentityConflict joined this catch with #74: the source is now
        # materialised as a graph node, so the same id-already-taken
        # rejection /api/nodes has always mapped to 422 is reachable here
        # too. It is a RuntimeError subclass, so without this it would be a
        # 500 for what is squarely a client error.
        raise HTTPException(status_code=422, detail=client_error_text("ingest", exc)) from exc
    except Exception as exc:  # noqa: BLE001 -- the response carries no exception text (#895)
        raise _write_raised("ingest", exc) from None

    if not landed:
        raise _source_not_confirmed(receipt)

    # Adapter: keep the pre-#148 envelope (source_id/stores/vector_id at
    # the top level, no receipt "metadata") rather than handing the
    # write_source receipt back verbatim -- this shape is a pinned
    # response contract.
    result: dict[str, Any] = {"source_id": source_id, "stores": dict(receipt["stores"])}
    if "vector_id" in receipt:
        result["vector_id"] = receipt["vector_id"]

    sources_count = _count_user_sources(ctx.docs, auth.user_id)
    result["tier"] = auth.tier
    result["usage"] = {
        "user_sources": sources_count.to_dict(),
        "user_vectors": sources_count.to_dict(),
    }
    return result


# pydantic refuses to serialize a value with 255 levels. On Windows the limit is 99.
_PYDANTIC_DEPTH = 90


def _with_stored_rows(content: dict[str, Any]) -> Any:
    """The response of an endpoint that returns stored properties (#1010).

    ``MAX_REQUEST_DEPTH`` stops new requests only. The pack loader and older versions can
    have stored a deeper row, and one such row must not fail the whole response.
    """
    if not nested_deeper_than(content, _PYDANTIC_DEPTH):
        return content
    body = json.dumps(content, ensure_ascii=False, separators=(",", ":"), default=to_jsonable_python)
    return Response(body.encode("utf-8"), media_type="application/json")


def _query_response_bytes(response: dict[str, Any]) -> bytes:
    """Serialize query data with the active default FastAPI route contract."""
    deep = _with_stored_rows(response)
    if isinstance(deep, Response):
        return deep.body
    from fastapi.datastructures import DefaultPlaceholder
    from fastapi.routing import serialize_response

    route = next(route for route in app.routes if getattr(route, "path", None) == "/api/query")
    options = {
        "field": route.response_field,
        "response_content": response,
        "by_alias": True,
        "exclude_unset": False,
        "exclude_defaults": False,
        "exclude_none": False,
        "is_coroutine": False,
    }
    if "dump_json" in inspect.signature(serialize_response).parameters:
        return asyncio.run(serialize_response(**options, dump_json=True))

    content = asyncio.run(serialize_response(**options))
    response_class = route.response_class
    if isinstance(response_class, DefaultPlaceholder):
        response_class = response_class.value
    return response_class(content).body


@app.post("/api/query")
def query_ontology(
    payload: QueryRequest,
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    # #573: MCP의 도구 호출과 같은 한 줄을 남긴다. 결과를 세도록 직렬화하기 전의 답을 잰다.
    return _with_stored_rows(
        timed_call("rest.query", lambda: _answer_query(payload, auth, ctx), classify=_http_status)
    )


def _http_status(exc: BaseException) -> str | None:
    """REST 거부의 ``status``(#573). 500 앞의 상태 코드는 요청이 틀린 것이다."""
    if not isinstance(exc, HTTPException):
        return None
    return "rejected" if exc.status_code < 500 else "tool_error"


def _answer_query(payload: QueryRequest, auth: AuthContext, ctx: ApiContext) -> dict[str, Any]:
    from opencrab.ontology.leg_failure import SEARCH_FAILED, LegFailedError
    from opencrab.services.settled_scope import SCOPE_CHANGED, settle
    from opencrab.versions import search as vsearch
    from opencrab.versions.coords import ReadError

    # #810 HS1 (design 11, 13) and #868: the coordinates follow the MCP rules and are
    # checked before the selection, the search and the metering.
    try:
        version_args = vsearch.normalize_args({
            "valid_at": payload.valid_at, "known_at": payload.known_at, "known_seq": payload.known_seq,
            "epoch": payload.epoch, "valid_window": payload.valid_window,
        })
    except ReadError as exc:
        raise HTTPException(status_code=400, detail=exc.payload()) from exc

    def compute(scope: frozenset[str]) -> tuple[Any, Any, Any, list[dict[str, Any]]]:
        """The answer for one read scope. #826: it can run again."""
        version = vsearch.resolve(graph=ctx.graph, docs=ctx.docs, vec=ctx.vector, sql=ctx.sql,
                                  full_scope=scope, args=version_args)
        vkw: dict[str, Any] = {"version": version} if version is not None else {}
        # Pack selection shares the MCP/CLI service so the three query surfaces agree
        # on the resolved filter and warning vocabulary.
        selection = resolve_packs(
            payload.pack_ids, payload.auto_pack, payload.include_unpackaged, scope=scope, pack_family=payload.pack_family
        )

        outcome = ctx.hybrid.query(
            question=payload.question,
            spaces=payload.spaces,
            limit=payload.limit,
            graph_depth=payload.graph_depth,
            pack_ids=selection.effective_pack_ids,
            prefer_pack=selection.auto_pack_active,
            full_scope=scope,
            **vkw,
        )
        primary_results = outcome.results

        keyword_fallback: list[dict[str, Any]] = []
        # #585: a named family that matched no readable pack gets no whole-scope
        # fallback, even when pack_ids added packs to search. A family with members
        # keeps the fallback, the same as pack_ids naming the same packs.
        if not primary_results and not selection.family_matched_nothing:
            # #147: the CALLER'S FULL readable scope, not selection.effective_pack_ids.
            # This fallback only fires when the primary (pack-filtered) search came
            # up empty, and its job is to widen the search -- narrowing it to the
            # same effective_pack_ids the primary leg already tried would make it
            # search the identical space and always come up empty too. Widening
            # stops at the caller's own read scope, never past it.
            try:
                keyword_fallback = ctx.hybrid.keyword_search(
                    keyword=payload.question,
                    spaces=payload.spaces,
                    limit=payload.limit,
                    pack_ids=sorted(scope),
                    **vkw,
                )
            except LegFailedError as exc:
                outcome.warnings.append(exc.warning)
            if version is not None:
                # #810 HS1 (design 6.7): a revision node of the fallback gets its version block.
                blocks = version.blocks(
                    str((item.get("node") or {}).get("id")) for item in keyword_fallback
                )
                for item in keyword_fallback:
                    block = blocks.get(str((item.get("node") or {}).get("id")))
                    if block is not None:
                        item["version"] = block
        return version, selection, outcome, keyword_fallback

    # #826: a pack that leaves the caller's scope during the search takes its rows with it.
    try:
        version, selection, outcome, keyword_fallback = settle(
            lambda: read_scope(ctx.sql, auth.principal), compute)
    except ReadError as exc:
        code = 503 if exc.error in (SCOPE_CHANGED, SEARCH_FAILED) else 400
        raise HTTPException(status_code=code, detail=exc.payload()) from exc
    results = outcome.results[payload.offset:payload.limit]

    pack_filter: dict[str, Any] = {
        **selection.packs_searched(outcome.selected_packs, brief=False),
        "auto_pack": selection.auto_pack_active,
        "include_unpackaged": selection.include_unpackaged_effective,
    }
    if selection.pack_family is not None:
        pack_filter["pack_family"] = selection.pack_family
    if selection.warnings:
        pack_filter["warnings"] = [mcp_warning_text(w) for w in selection.warnings]

    from opencrab.services import result_caps

    response = {
        "question": payload.question,
        "spaces_filter": payload.spaces,
        "total": len(results),
        "results": [
            result_caps.cap_query_item(result.to_cap_item(), folded=bool(result.folded_count))
            for result in results
        ],
        "keyword_fallback": [
            result_caps.cap_keyword_fallback(item) for item in keyword_fallback
        ],
        "selected_packs": [
            result_caps.cap_selected_pack(item) for item in outcome.selected_packs
        ],
        "pack_filter": pack_filter,
    }
    # 질의의 경고를 MCP와 같은 두 키로 싣는다(#51, #667).
    if warnings := [*outcome.warnings, *result_caps.window_warnings(payload.offset, payload.limit)]:
        response["spaces_filter_warnings"] = warnings
        response["warnings"] = list(warnings)
    response = result_caps.apply_response_budget(
        response,
        offset=payload.offset,
        measure=lambda value: len(_query_response_bytes(value)),
        # #810 HS1 (design 8.1): a version store reserves the as_of block first.
        **({"reserve": ("as_of", version.as_of(), version.always_as_of())} if version is not None else {}),
    )
    ctx.records.add(
        ctx.docs,
        "query",
        auth.user_id,
        {
            "question": payload.question[:240],
            "result_count": len(results),
            "fallback_count": len(keyword_fallback),
        },
    )
    _meter_call(ctx, auth, "/api/query")
    return response


@app.post("/api/impact")
def analyse_impact(
    payload: ImpactRequest,
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    from opencrab.services.settled_scope import settle
    from opencrab.versions.coords import ReadError

    # #1072: several reads without a lock, so a pack can leave the scope between them.
    try:
        result = settle(lambda: read_scope(ctx.sql, auth.principal), lambda scope: ctx.impact.analyse(
            node_id=payload.node_id,
            change_type=payload.change_type,
            depth=payload.depth,
            pack_ids=sorted(scope),
        )).to_dict()
    except ReadError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=exc.payload()) from exc
    ctx.records.add(
        ctx.docs,
        "impact",
        auth.user_id,
        {
            "node_id": payload.node_id,
            "change_type": payload.change_type,
        },
    )
    _meter_call(ctx, auth, "/api/impact")
    return _with_stored_rows(result)


# #1054: the same wait as for a busy token store.
_SEND_AGAIN = {"Retry-After": TOKEN_STORE_RETRY_AFTER}


def _refused_write(code: int, error: str, stores: Any) -> HTTPException:
    """The body carries only a fixed text and the store statuses (#927)."""
    return HTTPException(status_code=code, detail={"error": error, "stores": stores or {}})


def _is_unavailable(state: Any) -> bool:
    """A refused data directory counts too (#947). The request is good, and only the operator can end the refusal."""
    return isinstance(state, str) and (
        state == "unavailable" or state.startswith(("unavailable (", f"error: {DataDirMismatchError.__name__}:")))


def _write_not_confirmed(receipt: dict[str, Any]) -> HTTPException:
    """The failure response of a node or edge write that the graph did not confirm (#927).

    The codes follow ``_VERSION_STATUS``: 409 when the pack or an endpoint differs from
    what the caller expects, 503 when the graph cannot be written or asked, and 500 for
    every other status, also for one that this function does not know.
    """
    stores = receipt.get("stores") or {}
    graph = stores.get("graph")
    if receipt.get("refused") == REFUSED_PACK_CHANGED:
        return _refused_write(status.HTTP_409_CONFLICT, _PACK_CHANGED, stores)
    if isinstance(graph, str) and graph.startswith("no match"):
        code = status.HTTP_409_CONFLICT
    elif _is_unavailable(graph):
        code = status.HTTP_503_SERVICE_UNAVAILABLE
    else:
        code = status.HTTP_500_INTERNAL_SERVER_ERROR
    return _refused_write(code, GRAPH_WRITE_NOT_CONFIRMED, stores)


def _source_not_confirmed(receipt: dict[str, Any]) -> HTTPException:
    """The failure response of ``/api/ingest`` when no store has the text (#948).

    A store that is unavailable is the cause only when no store reports its own error.
    """
    stores = receipt.get("stores") or {}
    refused = receipt.get("refused")
    if refused == REFUSED_PACK_CHANGED:
        return _refused_write(status.HTTP_409_CONFLICT, _PACK_CHANGED, stores)
    failed = any(
        isinstance(state, str) and state.startswith("error:") and state != "error: rolled back"
        and not _is_unavailable(state)
        for state in stores.values()
    )
    unavailable = any(_is_unavailable(stores.get(key)) for key in ("graph", "documents"))
    if refused == REFUSED_GRAPH_UNAVAILABLE:
        # The receipt has the text of the store exception. The response does not.
        code = status.HTTP_503_SERVICE_UNAVAILABLE
        stores = {**stores, "graph": "unavailable (the graph refuses all writes)"}
    elif unavailable and not failed:
        code = status.HTTP_503_SERVICE_UNAVAILABLE
    else:
        code = status.HTTP_500_INTERNAL_SERVER_ERROR
    return _refused_write(code, _SOURCE_NOT_CONFIRMED, stores)


def _write_raised(source: str, exc: Exception) -> HTTPException:
    """The same response for a write that raised instead of returning a receipt (#927).

    The builder raises when the graph refuses all writes, and when the owner of a
    stored row cannot be read (#952). A request without a pack_id also meets a changed
    pack here, before the write starts. The cause goes to the operator log only.
    A write that did not get write.lock has stored nothing, so the caller can send it
    again (#1054). Any other ``TimeoutError`` can come after a store has written.
    """
    safe_tool_error(source, exc)
    if isinstance(exc, WriteLockBusyError):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail={"error": exc.ADVICE, "stores": {}},
            headers=_SEND_AGAIN,
        )
    if isinstance(exc, PackStateChangedError):
        return _refused_write(status.HTTP_409_CONFLICT, _PACK_CHANGED, {})
    if isinstance(exc, IdentityUnverifiableError):
        # `identity_reject_message` writes this text. It has the id of the caller and a fixed phrase.
        return _refused_write(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc), {})
    refused = isinstance(exc, (GraphSchemaMigrationRequired, GraphWriteUnavailable))
    name = type(exc).__name__
    state = f"unavailable ({name})" if refused else f"error: {type_or_action(exc)}"
    if source == "ingest":
        return _source_not_confirmed({"stores": {"documents": state}})
    return _write_not_confirmed({"stores": {"graph": state}})


@app.post("/api/nodes")
def add_node(
    payload: NodeRequest,
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    # #148: refuse caller-supplied identity BEFORE any server default is
    # filled in -- run it later and the server's own value is what gets
    # rejected. The MCP dispatcher has done this since #145; REST had no
    # equivalent, so the two surfaces disagreed on the same keys. Ahead of
    # resolve_write_pack too: that creates the caller's default pack, and an
    # invalid request must not leave a registry row behind.
    try:
        reject_boundary_identity({"properties": payload.properties})
    except ValueError as exc:
        # Client error, not a 500 -- same shape the grammar failures below use.
        raise HTTPException(status_code=422, detail=client_error_text("add_node", exc)) from exc
    # #1169: the check of the MCP tools. It runs before the call that can create the default pack.
    node = payload.model_dump(include={"space", "node_type", "node_id", "properties"})
    if problem := item_problem("node", node):
        raise HTTPException(status_code=422, detail=problem)
    # Route through the shared OntologyBuilder so HTTP and MCP writes converge:
    # deep grammar + required-field validation, receipt stamping, role-based
    # store keys and audit are all produced once. owner_id/pack_id are now
    # stamped by the builder itself (#148) -- no caller-side setdefault here.
    from opencrab.auth import principal_scope
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError, resolve_write_pack

    builder = OntologyBuilder(ctx.graph, ctx.docs, ctx.sql, vec=ctx.vector)
    try:
        # Without a pack_id this waits for write.lock too, so it is inside the try (#927).
        target_pack_id = resolve_write_pack(
            ctx.sql, auth.principal, payload.pack_id,
            admit=lambda new_pack_id: refuse_new_node(
                payload.space, payload.node_type, payload.node_id, payload.properties,
                principal=auth.principal, pack_id=new_pack_id, graph=ctx.graph, docs=ctx.docs, vector=ctx.vector),
        )

        def plan() -> WritePlan | None:
            return plan_nodes(
                graph=ctx.graph, docs=ctx.docs, vector=ctx.vector, sql=ctx.sql, principal=auth.principal,
                pack_id=target_pack_id,
                nodes=[node],
            )

        with principal_scope(auth.principal), prepared_write("rest: add_node", plan, write_lock):
            response = builder.add_node(
                payload.space,
                payload.node_type,
                payload.node_id,
                dict(payload.properties),
                pack_id=target_pack_id,
            )
            # #927: the builder reports a failed store in the receipt and does not
            # raise. Meter only a write that the graph confirmed, as MCP does (#66).
            landed = not graph_write_failed(response.get("stores") or {})
            if landed:
                _meter_call(ctx, auth, "/api/nodes", in_write_lock=True)
    except IdentityUnverifiableError as exc:
        raise _write_raised("add_node", exc) from None
    except (ValueError, NodeIdentityConflict) as exc:
        # Grammar / required-field validation failure — a client error, not a 500.
        raise HTTPException(status_code=422, detail=client_error_text("add_node", exc)) from exc
    except PackNotFoundError:
        # #143 invariant 7: identical response for "doesn't exist at all" and
        # "exists but it's someone else's private pack" -- the response body
        # must not hint at which case this is.
        raise HTTPException(status_code=404, detail="pack not found; use pack_create first") from None
    except PackForbiddenError:
        raise HTTPException(status_code=403, detail="PACK_NOT_WRITABLE: not the pack owner") from None
    except Exception as exc:  # noqa: BLE001 -- the response carries no exception text (#895)
        raise _write_raised("add_node", exc) from None

    if not landed:
        raise _write_not_confirmed(response)
    return _with_stored_rows(response)


@app.post("/api/claims/status")
def set_claim_status(
    payload: ClaimStatusRequest,
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Change the status of a stored claim (#1090). The rules are in ``opencrab.ontology.claim_status``.

    422 is a request that is wrong for every state of the claim, 409 a change that the stored
    claim does not allow now, and 404 a node that is absent or in a pack that the caller cannot read.
    """
    from opencrab.auth import principal_scope
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError

    builder = OntologyBuilder(ctx.graph, ctx.docs, ctx.sql, vec=ctx.vector)

    def plan() -> WritePlan:
        return plan_claim_status(
            builder, vector=ctx.vector, sql=ctx.sql, node_id=payload.node_id, status=payload.status)

    try:
        with principal_scope(auth.principal), prepared_write("rest: set_claim_status", plan, write_lock):
            response = builder.set_claim_status(payload.node_id, payload.status)
            landed = not graph_write_failed(response["stores"])
            if landed:
                _meter_call(ctx, auth, "/api/claims/status", in_write_lock=True)
    except ClaimNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ClaimStatusConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except NodeIdentityConflict:
        raise HTTPException(status_code=409, detail=STALE) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=client_error_text("set_claim_status", exc)) from exc
    except (PackForbiddenError, PackNotFoundError):
        raise HTTPException(status_code=403, detail="PACK_NOT_WRITABLE: not the pack owner") from None
    except Exception as exc:  # noqa: BLE001 -- the response carries no exception text (#895)
        raise _write_raised("set_claim_status", exc) from None
    if not landed:
        raise _write_not_confirmed(response)
    return response


@app.patch("/api/nodes")
def update_node_properties(
    payload: NodeUpdateRequest,
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Change properties of a stored node. An incremental load restores file values.

    A full load reports a conflict and keeps the edited node.
    """
    from opencrab.auth import principal_scope
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError

    builder = OntologyBuilder(ctx.graph, ctx.docs, ctx.sql, vec=ctx.vector)

    def plan() -> WritePlan:
        return plan_node_update(
            builder, vector=ctx.vector, sql=ctx.sql, node_id=payload.node_id, set=payload.set, unset=payload.unset)

    try:
        with principal_scope(auth.principal), prepared_write("rest: update_node_properties", plan, write_lock):
            response = builder.update_node_properties(payload.node_id, payload.set, payload.unset)
            landed = not graph_write_failed(response["stores"])
            if landed:
                ctx.hybrid.invalidate_bm25_cache()
                _meter_call(ctx, auth, "/api/nodes", in_write_lock=True)
    except (property_patch.NodeNotFoundError, PackNotFoundError):
        raise HTTPException(status_code=404, detail=property_patch.NO_NODE) from None
    except PackForbiddenError:
        raise HTTPException(status_code=403, detail=property_patch.NOT_WRITABLE) from None
    except NodeIdentityConflict:
        raise HTTPException(status_code=409, detail=property_patch.STALE_NODE) from None
    except IdentityUnverifiableError as exc:
        raise _write_raised("update_node_properties", exc) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=client_error_text("update_node_properties", exc)) from exc
    except Exception as exc:
        raise _write_raised("update_node_properties", exc) from None
    if not landed:
        raise _write_not_confirmed(response)
    return _with_stored_rows(response)


@app.patch("/api/edges")
def update_edge_properties(
    payload: EdgeUpdateRequest,
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Change properties of a stored edge. The next load of a file pack restores the file values."""
    from opencrab.auth import principal_scope
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError

    builder = OntologyBuilder(ctx.graph, ctx.docs, ctx.sql, vec=ctx.vector)
    try:
        with principal_scope(auth.principal), write_lock():
            response = builder.update_edge_properties(
                payload.from_id, payload.relation, payload.to_id, payload.set, payload.unset)
            landed = not graph_write_failed(response["stores"])
            if landed and not response.get("unchanged"):
                _meter_call(ctx, auth, "/api/edges", in_write_lock=True)
    except (property_patch.EdgeNotFoundError, PackNotFoundError):
        raise HTTPException(status_code=404, detail=property_patch.NO_EDGE) from None
    except PackForbiddenError:
        raise HTTPException(status_code=403, detail=property_patch.NOT_WRITABLE) from None
    except EdgeIdentityConflict:
        raise HTTPException(status_code=409, detail=property_patch.STALE_EDGE) from None
    except IdentityUnverifiableError as exc:
        raise _write_raised("update_edge_properties", exc) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=client_error_text("update_edge_properties", exc)) from exc
    except Exception as exc:
        raise _write_raised("update_edge_properties", exc) from None
    if not landed:
        raise _write_not_confirmed(response)
    return _with_stored_rows(response)


@app.post("/api/edges")
def add_edge(
    payload: EdgeRequest,
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    # #148: refuse caller-supplied identity BEFORE any server default is
    # filled in -- run it later and the server's own value is what gets
    # rejected. The MCP dispatcher has done this since #145; REST had no
    # equivalent, so the two surfaces disagreed on the same keys. Ahead of
    # resolve_write_pack too: that creates the caller's default pack, and an
    # invalid request must not leave a registry row behind.
    try:
        reject_boundary_identity({"properties": payload.properties})
    except ValueError as exc:
        # Client error, not a 500 -- same shape the grammar failures below use.
        raise HTTPException(status_code=422, detail=client_error_text("add_edge", exc)) from exc
    # #1169: see add_node. A refused edge must not create the default pack either.
    edge = payload.model_dump(include={"from_space", "from_id", "relation", "to_space", "to_id", "properties"})
    if problem := item_problem("edge", edge):
        raise HTTPException(status_code=422, detail=problem)
    # Shared OntologyBuilder path (see add_node). The builder resolves real node
    # types via the graph store's lookup_node_type, validates the relation, and
    # produces a receipt + role-based store keys + audit in one place.
    from opencrab.auth import principal_scope
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError, resolve_write_pack

    builder = OntologyBuilder(ctx.graph, ctx.docs, ctx.sql, vec=ctx.vector)
    try:
        # Without a pack_id this waits for write.lock too, so it is inside the try (#927).
        target_pack_id = resolve_write_pack(
            ctx.sql, auth.principal, payload.pack_id,
            admit=lambda new_pack_id: refuse_new_edge(
                payload.from_space, payload.from_id, payload.relation, payload.to_space, payload.properties,
                principal=auth.principal, pack_id=new_pack_id, graph=ctx.graph),
        )
        with principal_scope(auth.principal), write_lock():
            response = builder.add_edge(
                payload.from_space,
                payload.from_id,
                payload.relation,
                payload.to_space,
                payload.to_id,
                payload.properties,
                pack_id=target_pack_id,
            )
            # #927: see add_node.
            landed = not graph_write_failed(response.get("stores") or {})
            if landed:
                _meter_call(ctx, auth, "/api/edges", in_write_lock=True)
    except IdentityUnverifiableError as exc:
        raise _write_raised("add_edge", exc) from None
    except (ValueError, NodeIdentityConflict, EdgeIdentityConflict) as exc:
        raise HTTPException(status_code=422, detail=client_error_text("add_edge", exc)) from exc
    except PackNotFoundError:
        raise HTTPException(status_code=404, detail="pack not found; use pack_create first") from None
    except PackForbiddenError:
        raise HTTPException(status_code=403, detail="PACK_NOT_WRITABLE: not the pack owner") from None
    except Exception as exc:  # noqa: BLE001 -- the response carries no exception text (#895)
        raise _write_raised("add_edge", exc) from None

    if not landed:
        raise _write_not_confirmed(response)
    return response


_VERSION_STATUS = {
    "input": 400,
    "conflict": 409,
    "unavailable": 503,
    "not_found": 404,
    "forbidden": 403,
}


@app.post("/api/versions")
def record_versions_endpoint(
    # Body() stays inside Annotated: FastAPI drops the validator when Body() is the default value.
    payload: Annotated[Any, AfterValidator(_check_body), Body()],
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """판본 묶음 하나를 쓴다(#808 U2, #848). 본문은 묶음 객체다(#808 계약 7.1절).

    거부의 ``detail``은 14절 오류 객체다. 상태 코드는 입력 400, 상태 충돌 409, 쓰기 불가 503, 예상 밖
    실패 500이다. 팩 없음(404)과 남의 팩(403)은 ``/api/nodes``와 같은 문장이다. JSON 문법 오류와 고립
    서러게이트가 든 본문은 묶음 검증 전에 422로 끝난다(#678).
    """
    from opencrab.auth import principal_scope
    from opencrab.versions import entry

    def plan() -> WritePlan | None:
        return entry.plan_versions(
            payload, graph=ctx.graph, docs=ctx.docs, vector=ctx.vector, sql=ctx.sql, principal=auth.principal
        )

    try:
        with principal_scope(auth.principal), prepared_write("rest: record_versions", plan, write_lock):
            response = entry.record(payload, graph=ctx.graph, docs=ctx.docs, vec=ctx.vector, sql=ctx.sql,
                                    principal=auth.principal, channel="rest", hybrid=ctx.hybrid)
    except Exception as exc:  # noqa: BLE001 -- 예외 원문을 응답과 기록에 싣지 않는다(관측 규칙)
        refused = entry.refusal(exc)
        if refused is None:
            busy = isinstance(exc, WriteLockBusyError)
            raise HTTPException(status_code=503 if busy else 500, detail=entry.failure("rest", exc),
                                headers=_SEND_AGAIN if busy else None) from None
        code = _VERSION_STATUS[refused.kind]
        detail: Any = refused.payload["error"] if code in (403, 404) else refused.payload
        raise HTTPException(status_code=code, detail=detail) from None
    # 계량은 확정 뒤의 별도 단계다. 계량 실패를 판본 쓰기 실패로 보고하지 않는다.
    if response.get("seq") is not None:
        _meter_call(ctx, auth, "/api/versions")
    return response


@app.get("/api/usage")
def get_usage(
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    _meter_call(ctx, auth, "/api/usage")

    sources_count = _count_user_sources(ctx.docs, auth.user_id)
    usage = {
        "nodes": _count_user_nodes(ctx.docs, auth.user_id).to_dict(),
        "vectors": sources_count.to_dict(),
        "sources": sources_count.to_dict(),
        "queries": _count_user_queries(ctx.docs, auth.user_id).to_dict(),
    }
    # #147: the `system` block (all-user audit-event count, whole-graph node
    # count, whole-vector-store count) is gone. All three counters were
    # cross-user aggregates with no per-caller filter, on an endpoint whose
    # entire contract is "your own usage" -- removing one and keeping the
    # other two would leave the remaining ones no more scoped than the one
    # that got cut, so keeping any of them is not a smaller version of this
    # fix, it is a different fix that does not address the reason this one
    # exists.
    return {
        "user_id": auth.user_id,
        "tier": auth.tier,
        "limits": _limits_for_tier(auth.tier),
        "usage": usage,
        "recent_activity": _recent_activity(ctx.docs, auth.user_id),
    }


NODE_VIZ_LIMIT = 500
EDGE_VIZ_LIMIT = 2000


def _viz_node_id(props: dict[str, Any]) -> str:
    """Node id as stored by every backend (see ontology_list_nodes)."""
    return props.get("node_id") or props.get("id") or ""


def _viz_space(props: dict[str, Any]) -> str:
    return props.get("space_id") or props.get("space") or "concept"


def _viz_type(labels: list[str] | None, props: dict[str, Any]) -> str:
    return (labels or [None])[0] or props.get("node_type") or "Node"


def _settled_view(
    auth: AuthContext, ctx: ApiContext, name: str, compute: Callable[[list[str]], dict[str, Any]],
) -> dict[str, Any]:
    from opencrab.services.settled_scope import SCOPE_CHANGED, settle
    from opencrab.versions.coords import ReadError

    try:
        return settle(lambda: read_scope(ctx.sql, auth.principal), lambda scope: compute(sorted(scope)))
    except Exception as exc:
        if isinstance(exc, ReadError) and exc.error == SCOPE_CHANGED:
            raise HTTPException(status_code=503, detail=exc.payload()) from exc
        # #895: keep store errors out of the response, including errors from either scope read.
        raise HTTPException(status_code=500, detail=safe_tool_error(name, exc)) from None


@app.get("/api/nodes")
def list_nodes(
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Return nodes for graph visualization.

    ``degree_in_view`` counts a node's links **within the returned edge set**
    (``/api/edges``, capped at ``EDGE_VIZ_LIMIT``), not its degree in the whole
    graph -- a hub node can score far lower here than its edge count overall.
    That is deliberate: this payload drives a rendered subgraph, so sizing and
    "N links" labels should describe what is on screen. Callers needing true
    degree must count edges themselves.

    ``truncated`` is present and true when the scope has more nodes than
    ``NODE_VIZ_LIMIT`` (#995).
    """
    # export_nodes_scoped/export_edges_scoped are the #147 authorization-scoped
    # counterparts of export_nodes/export_edges (opencrab/stores/_graph_protocol.py)
    # -- the plain export_* methods also match on source (and source_id for
    # nodes), which a caller can write, so they would let a node outside the
    # caller's scope through (#147). Every backend implements the _scoped pair.
    def compute(scope_list: list[str]) -> dict[str, Any]:
        raw = ctx.graph.export_nodes_scoped(scope_list, limit=NODE_VIZ_LIMIT + 1) or []

        # Computed from the same edge set the graph view renders, so the two
        # endpoints stay consistent with each other.
        degree_in_view: dict[str, int] = {}
        for item in ctx.graph.export_edges_scoped(scope_list, limit=EDGE_VIZ_LIMIT):
            for side in ("source_props", "target_props"):
                nid = _viz_node_id(item.get(side) or {})
                if nid:
                    degree_in_view[nid] = degree_in_view.get(nid, 0) + 1

        nodes = []
        for item in raw[:NODE_VIZ_LIMIT]:
            props = item.get("props") or {}
            nid = _viz_node_id(props)
            if not nid:
                continue
            visible = {k: v for k, v in public_properties(props).items()
                       if k not in ("id", "node_id", "space", "space_id", "node_type")}
            nodes.append({
                "id": nid,
                "space": _viz_space(props),
                "node_type": _viz_type(item.get("labels"), props),
                "properties": visible,
                "degree_in_view": degree_in_view.get(nid, 0),
            })
        cut = {"truncated": True} if len(raw) > NODE_VIZ_LIMIT else {}
        return _with_stored_rows({"nodes": nodes, "total": len(nodes), **cut})

    return _settled_view(auth, ctx, "list_nodes", compute)


@app.get("/api/edges")
def list_edges(
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    """Return at most ``EDGE_VIZ_LIMIT`` edges for graph visualization. ``truncated``
    is present and true when the scope has more (#995)."""

    def compute(scope_list: list[str]) -> dict[str, Any]:
        raw = ctx.graph.export_edges_scoped(scope_list, limit=EDGE_VIZ_LIMIT + 1) or []
        edges = []
        for item in raw[:EDGE_VIZ_LIMIT]:
            src = item.get("source_props") or {}
            tgt = item.get("target_props") or {}
            from_id, to_id = _viz_node_id(src), _viz_node_id(tgt)
            if not from_id or not to_id:
                continue
            edges.append({
                "from_id": from_id,
                "to_id": to_id,
                "relation": item.get("relation") or "relates_to",
                "from_space": _viz_space(src),
                "to_space": _viz_space(tgt),
            })
        cut = {"truncated": True} if len(raw) > EDGE_VIZ_LIMIT else {}
        return {"edges": edges, "total": len(edges), **cut}

    return _settled_view(auth, ctx, "list_edges", compute)


def _pack_view(row: dict[str, Any], user_id: str, title: str) -> dict[str, Any]:
    """Narrow an ``opencrab.pack.ownership`` registry row to the five-field
    screen contract (design #149 §5.2/§5.3). ``owner_id``, ``status``,
    ``description`` and ``forked_from`` are not in this view -- see the design
    note for why each is excluded. The list adds the times itself (#504), and
    ``forked_from`` for the owner of a fork only (#1171). ``title`` comes from
    ``candidate_titles`` (#1119), which also gives the ``pack_id`` for a pack without a title.
    ``is_owner`` is a display-only derivation, not an authorization
    decision -- ``set_visibility`` below is what actually gates writes.
    """
    return {
        "pack_id": row["pack_id"],
        "title": title,
        "visibility": row["visibility"],
        "is_default": row["is_default"],
        "is_owner": row["owner_id"] == user_id,
    }


@app.get("/api/packs")
def list_packs(
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    from opencrab.ontology.pack_registry import candidate_titles
    from opencrab.pack.ownership import list_packs_for, origin_fields

    rows = list_packs_for(ctx.sql, auth.principal)
    titles = candidate_titles(rows, ctx.settings.local_data_dir, ctx.graph)
    packs = sorted(
        ({**_pack_view(row, auth.user_id, titles[row["pack_id"]]), **origin_fields(row, auth.user_id)} for row in rows),
        key=lambda p: p["pack_id"],
    )
    _meter_call(ctx, auth, "/api/packs")
    return {"packs": packs}


@app.post("/api/packs/{pack_id}/visibility")
def set_pack_visibility(
    pack_id: str,
    payload: VisibilityRequest,
    auth: AuthContext = Depends(require_auth),
    ctx: ApiContext = Depends(get_context),
) -> dict[str, Any]:
    from opencrab.ontology.pack_registry import candidate_titles
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError, set_visibility

    try:
        row = set_visibility(ctx.sql, auth.principal, pack_id, payload.visibility)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=client_error_text("set_pack_visibility", exc)) from exc
    except PackNotFoundError:
        # #143 invariant 7: identical response for "doesn't exist at all" and
        # "exists but it's someone else's private pack" -- the response body
        # must not hint at which case this is.
        raise HTTPException(status_code=404, detail="pack not found; use pack_create first") from None
    except PackForbiddenError:
        raise HTTPException(status_code=403, detail="PACK_NOT_WRITABLE: not the pack owner") from None
    except (PackStateChangedError, WriteLockBusyError) as exc:
        raise _write_raised("set_pack_visibility", exc) from None

    _meter_call(ctx, auth, "/api/packs/{pack_id}/visibility")
    return _pack_view(row, auth.user_id, candidate_titles([row], ctx.settings.local_data_dir, ctx.graph)[row["pack_id"]])


## ─── Remote MCP Server (Streamable HTTP) ────────────────────────────────────
# The /mcp routes are provided by the shared opencrab.mcp.http_app.mcp_router,
# which delegates to MCPServer.handle_request — the same dispatch used by the
# stdio server and `opencrab serve --transport http`. #145: mcp_router() now
# requires its own per-user bearer token on every request (no more
# auth_token=None open mount) — the same verification opencrab.mcp.http_app
# uses standalone, reused here rather than reimplemented.

from opencrab.mcp.http_app import (  # noqa: E402
    RunningRequests,
    install_body_read_rules,
    install_mcp_no_store,
    install_mcp_origin_guard,
    mcp_router,
)

app.include_router(mcp_router())
# Same guarantee as create_app(): /mcp responses this app produces --
# including framework-generated 405s and validation errors -- must be
# uncacheable, and Origin-guarded (#136). Two mount points means two
# installs each, guard first / no_store second: Starlette places the
# later-registered middleware outermost, and the no-store invariant must
# wrap the guard's 403 responses too.
install_mcp_origin_guard(app)
install_mcp_no_store(app)
# #933: outside the others, so that it sees the whole request. It changes no response.
app.add_middleware(RunningRequests)
install_body_read_rules(app)


if __name__ == "__main__":
    import uvicorn

    try:
        port = int(get_settings().port)
    except ValueError:
        raise SystemExit("PORT must be a number. Set it in the environment or in the settings file.") from None
    uvicorn.run(
        "apps.api.main:app",
        host="0.0.0.0",
        port=port,
        # #609: this app has no WebSocket route. The handshake of uvicorn writes every
        # request header, Authorization included, to the log at the DEBUG level.
        ws="none",
        reload=False,
        # #933: without a value uvicorn waits for running requests forever. This server
        # mounts /mcp too, so it uses the setting of `opencrab serve --transport http`.
        timeout_graceful_shutdown=get_settings().mcp_http_shutdown_timeout,
    )
