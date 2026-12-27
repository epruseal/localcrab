"""
MCP Tool Definitions for OpenCrab / LocalCrab.

Each tool is a plain function decorated with ``@tool(name, schema)``
(see ``_registry.py``), which registers it into a single source-of-truth
registry. ``TOOLS`` / ``TOOL_SCHEMAS`` / ``_TOOL_FUNCTIONS`` / ``dispatch_tool``
/ ``UnknownToolError`` are all derived from that registry at import time.

Exposed tools: the single source of truth is the ``@tool`` registrations in
the handler submodules (graph.py / query.py / pack.py / schema.py /
harness.py / catalog.py), pinned by the golden snapshot in
tests/test_tool_registry_contract.py. Enumerating them here rotted twice
(#146, #201), so this docstring deliberately carries no count or list —
query a live server via tools/list or the ``tool_search`` tool (#135).

── R9 패키지 분해 완료 (Stage 10 — 물리 분할 컷오버) ─────────────────────────
핸들러 본체는 이제 이 파일이 아니라 graph.py / query.py / pack.py / schema.py /
harness.py / catalog.py 서브모듈에 물리적으로 산다. 이 파일(``__init__.py``)은
공유 플러밍(``_get_context`` / ``_context`` 딕셔너리와 그 초기화 락 /
``_clean_str`` / 락 헬퍼 / ``WRITE_TOOLS`` / BillingHooks
배선)만 소유하고,
서브모듈 임포트로 ``@tool`` 데코레이터를 실행시켜 등록을 트리거한 뒤, 모든
공개·과거-임포트 가능 이름을 재노출한다.

**mock.patch 네임스페이스 바인딩**: ``patch("opencrab.mcp.tools.<name>")``은
"그 이름이 물리적으로 정의된 모듈"이 아니라 "그 이름을 속성으로 가진 모듈
객체"(여기서는 이 패키지 자체)를 몽키패치한다. 서브모듈의 핸들러 함수 바디가
``_get_context``/``_clean_str``/``content_pack_list`` 등을
호출할 때 모듈 최상단에서 미리 임포트해두면, 그 이름은 서브모듈 자신의
(패치 불가능한) 전역에 영구 바인딩되어버려 이 패키지 속성에 걸린 패치를 보지
못한다. 그래서 각 핸들러 바디는 함수 스코프에서
``from opencrab.mcp.tools import _get_context, ...`` 형태로 호출 시점마다
새로 임포트한다 — 이 패키지 모듈 객체의 "현재" 속성(패치되어 있으면 패치된
Mock)을 읽으므로 패치가 그대로 유효하다. 49개의 기존 ``_get_context`` 패치와
``content_pack_list`` 패치 8개(tests/test_mcp.py ×2, tests/
test_tools_handlers_direct.py ×6) 모두 이 방식으로 무변경 유지된다(직접
재현·확인함).

**컨텍스트 초기화 직렬화(#192)**: ``_get_context`` 는 최초 호출에서만 스토어를
만들고, 그 초기화를 모듈 레벨 ``_context_init_lock`` 으로 직렬화한다. 락이 없으면
두 스레드가 동시에 최초 호출할 때 각자 팩토리를 실행해 같은 백엔드를 가리키는
인스턴스가 2벌 생기고, 어댑터의 인스턴스 레벨 락이 그 둘 사이에서는 아무것도
직렬화하지 못한다. 프로세스 **간** 초기화 경합은 여기 소관이 아니라
``write.lock`` 소관이다(#141).

**TOOLS 등록 순서**: 골든 스냅샷(tests/test_tool_registry_contract.py) 순서는
그래프→쿼리→그래프→쿼리→팩→스키마→팩→하네스로 모듈 경계를 넘나들며
인터리빙되어 있어, 단순 "임포트 순서 × 파일 내 정의 순서"로는 재현 불가능하다
(각 모듈은 임포트 시 통째로 top-to-bottom 실행되므로). 대신 ``_registry.tool()``
에 명시적 ``order=`` 인자를 추가해 각 핸들러가 자신의 골든 인덱스를 직접
선언한다 — 물리적 파일 위치·임포트 순서와 무관하게 TOOLS 출력 순서를 보장한다.

query_bm25, ontology_rebac_check, ontology_extract, ontology_ingest,
workflow_create_run/advance, approval_request, identity_*(5),
canonicalize_*(2), promotion_*(4), billing_*(2) — 실사용 이력 0 / MCP
비노출이던 휴면 코드는 삭제됨(git history에 보존). 필요 시 git log로 복원.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from time import monotonic
from typing import Any

from opencrab.locking import lock_data_dir, short_lock_waits
from opencrab.observability import db_errors

from ._registry import _REGISTRY, build_tools
from ._registry import AccessTier as AccessTier
from ._registry import ForbiddenArgumentError as ForbiddenArgumentError
from ._registry import ToolArgumentError as ToolArgumentError
from ._registry import UnknownToolError as UnknownToolError
from ._registry import client_error_text as client_error_text
from ._registry import dispatch_tool as _registry_dispatch_tool
from ._registry import safe_tool_error as safe_tool_error
from ._registry import tool_pool_kind as tool_pool_kind
from ._registry import tools_for_principal as tools_for_principal

logger = logging.getLogger(__name__)


def _lock_data_dir() -> str:
    """락 파일(write.lock)을 둘 데이터 디렉터리 경로.

    os.environ.get() 직독을 get_settings() 보다 우선한다 — get_settings()는
    lru_cache라 테스트가 실행 도중 monkeypatch한 LOCAL_DATA_DIR을 못 보는 stale
    캐시 문제가 있다(env 직독은 매 호출 즉시 반영). 환경변수 미설정 시에만
    get_settings().local_data_dir(HOME 파생 기본값 포함)로 폴백한다.

    CI 러너처럼 .env가 없어 기본 디렉터리가 실제로 아직 존재하지 않는 경우를
    대비해, 반환 전 os.makedirs(exist_ok=True)로 생성을 보장한다(락 파일 open()이
    FileNotFoundError로 죽는 것을 방지).
    """
    return lock_data_dir()


# WRITE_TOOLS (names of tools that mutate the stores) is computed further down,
# once every handler submodule has registered via @tool(..., writes=True) — see
# that assembly for the full rationale of *why* write tools need serialising.


# HTTP 서버가 이 요청을 작업 스레드에 넘긴 시각(``monotonic``). 줄을 거치지 않는 호출에서는 None이다(#986).
request_queued_at: ContextVar[float | None] = ContextVar("opencrab_request_queued_at", default=None)


class _LockWait:
    """요청 하나가 쓰기 잠금을 기다릴 수 있는 시간. WRITE_LOCK_TIMEOUT에서 줄과 잠금을 기다린 시간을 뺀다(#986).

    쓰기 스레드는 하나다. 줄에서 기다린 시간을 빼지 않으면 뒤에 선 요청일수록 상한의 몇 배를 기다린다.
    """

    def __init__(self) -> None:
        from opencrab.locking import default_lock_wait_timeout

        queued_at = request_queued_at.get()
        self.limit = default_lock_wait_timeout()
        self.queued = 0.0 if queued_at is None else monotonic() - queued_at
        self.locks = 0.0

    @contextmanager
    def timed(self):
        """잠금 하나를 기다리는 구간. 남은 시간을 준다. 0이어도 비어 있는 잠금은 얻는다."""
        started = monotonic()
        try:
            yield max(0.0, self.limit - self.queued - self.locks)
        finally:
            self.locks += monotonic() - started


@contextmanager
def _write_lock(purpose: str | None = None, wait: _LockWait | None = None):
    """Hold an exclusive cross-process lock for the duration of a write tool.

    컨텍스트 초기화 잠금을 먼저 잡아 첫 읽기와 쓰기의 잠금 역전을 막는다(#684).
    handler는 필요할 때만 컨텍스트를 만든다. 초기화된 읽기는 잠금을 거치지 않는다.
    HTTP 서버의 줄, 초기화 잠금과 write.lock에서 기다리는 시간은 WRITE_LOCK_TIMEOUT 하나를 나눠 쓴다.

    Goes through ``opencrab.locking.write_lock`` rather than calling
    ``file_lock`` directly (#69): a bare ``file_lock("write.lock", ...)``
    with no timeout let one slow or crashed write-tool call block every
    other write tool call forever. ``write_lock`` bounds the wait by
    default and raises a clear error naming write.lock when it gives up.

    ``purpose`` (#352) is diagnostic only. It ends up in the holder record
    written into write.lock, and from there into a timeout error's message
    for the next waiter. Omit it and the record still carries pid and
    acquisition time, just no purpose text.

    Single SQLite mode (#671): the binding decision comes BEFORE write.lock.
    ``hold_single_file`` opens and validates the shared file first, so the
    first factory call inside this lock reuses the open object instead of
    meeting the lifetime-lock order rule, and a refused (unauthorized) root
    leaves no write.lock behind. It does nothing when SINGLE_SQLITE_FILE is
    empty.

    ``wait`` is the bound of a request that waits for the lock more than once
    (``_planned_write_lock``). The time spent here is added to it.
    """
    from opencrab.config import get_settings
    from opencrab.locking import WriteLockBusyError, WriteLockWaitCancelledError, write_lock
    from opencrab.stores.factory import hold_single_file

    wait = _LockWait() if wait is None else wait
    with ExitStack() as held:
        try:
            with wait.timed() as left:
                if not _context_init_lock.acquire(timeout=left):
                    raise WriteLockBusyError("write.lock entry timed out at context initialisation lock")
                held.callback(_context_init_lock.release)
            held.enter_context(hold_single_file(get_settings()))
            with wait.timed() as left:
                held.enter_context(write_lock(_lock_data_dir(), purpose=purpose, timeout=left))
        except WriteLockWaitCancelledError:
            raise  # 서버의 정지다. 시간 초과가 아니다(#932).
        except WriteLockBusyError:
            with suppress(Exception):  # 기록 실패가 원래 오류를 바꾸지 않는다.
                logger.warning(
                    "write lock wait timed out: purpose=%s queued=%.1fs locks=%.1fs limit=%gs",
                    purpose, wait.queued, wait.locks, wait.limit,
                )
            raise
        yield


@contextmanager
def _planned_write_lock(purpose: str, plan: Callable[[Callable[[], dict[str, Any]]], Any]):
    """임베딩을 잠금 앞에서 끝내고 쓰기 도구의 잠금을 잡는다(#331).

    계획 함수는 필요할 때만 컨텍스트를 얻는다. 첫 쓰기에는 컨텍스트가 없다. 그때는 전과 같이 잠금 안에서
    만들고, 잠금을 푼 뒤 임베딩한다. 줄에서 기다린 시간과 두 번의 잠금 대기는 WRITE_LOCK_TIMEOUT 하나를
    나눠 쓴다. 임베딩에 걸린 시간은 이 상한에 들지 않는다.
    """
    from opencrab.pack.prepared_write import StoresNotOpenedError, prepared_write

    wait = _LockWait()

    def context() -> dict[str, Any]:
        if _context:
            return _get_context()
        try:
            with _write_lock(purpose=purpose, wait=wait):
                return _get_context()
        except Exception as exc:
            raise StoresNotOpenedError from exc

    with prepared_write(purpose, lambda: plan(context), lambda: _write_lock(purpose=purpose, wait=wait)):
        yield


def _clean_str(s: str) -> str:
    """Strip surrogate characters introduced by Windows MCP pipeline encoding."""
    if not isinstance(s, str):
        return str(s)
    return s.encode("utf-8", errors="replace").decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Store / engine singletons (lazily initialised)
# ---------------------------------------------------------------------------
# These are populated by _get_context() which is called on first tool use.
# This design avoids importing heavy dependencies at module load time.

def _current_read_scope(ctx: dict[str, Any]) -> frozenset[str]:
    """The calling principal's readable pack set, for this request (#147).

    One line, but it lives here rather than being inlined in each handler
    for the same reason ``_get_context`` does: every read tool must derive
    its filter from the SAME place, and a handler that grew its own
    variation is how "this one entry point forgot to scope" happens.

    Deliberately not cached. Scope is per principal and reflects pack
    visibility at call time; a stale entry would keep serving a pack after
    it was un-published.

    Exceptions propagate. A handler that cannot determine its scope must
    fail its call -- there is no safe default here, since the two
    candidates are "show nothing" (hides the caller's own data behind what
    reads as a permission decision) and "show everything" (the fail-open
    this whole execution exists to close).
    """
    from opencrab.auth import current_principal
    from opencrab.pack.read_scope import read_scope

    return read_scope(ctx["sql"], current_principal())


_context: dict[str, Any] = {}

# Serialises the *initialisation* of _context (#192). Without it, two threads
# making the very first call both pass the `if _context:` check and each run
# every store factory, leaving the process with two store instances per
# backend. Each adapter's instance-level lock is per instance, so duplicated
# instances serialise nothing against each other.
#
# Scope: threads within one process. Cross-process initialisation is a
# separate concern owned by write.lock (#141).
# 쓰기 wrapper가 먼저 잡은 잠금에 같은 스레드의 첫 초기화가 다시 진입한다(#684).
_context_init_lock = threading.RLock()

# 초기화 본문을 실행하는 스레드를 표시한다. 초기화 본문 밖에서는 None이다.
# 이 표시가 현재 스레드를 가리키면 그 스레드는 초기화 잠금을 보유한다.
# 쓰기 wrapper는 초기화 본문에 들어가기 전에도 잠금을 보유할 수 있다.
#
# It holds the Thread object rather than its ident because the OS reuses a
# finished thread's ident, and a reused ident would let an unrelated thread
# read as the owner. Object identity never collides that way.
#
# 소유자 검사는 같은 스레드의 factory가 _get_context에 다시 진입하면 즉시 거부한다.
# RLock은 쓰기 wrapper에서 첫 초기화로의 재진입만 허용한다. factory의 재진입까지
# 허용하면 같은 저장소의 중복 인스턴스를 만들므로 소유자 검사를 유지한다.
#
# LIMIT: a factory that hands the work to a CHILD thread and waits for it
# still deadlocks. The child has a different identity, so it passes the guard
# and then parks on the lock the parent is holding while it waits. Detecting
# that needs initialisation ownership tracked per logical task rather than per
# thread, which is far more machinery than this defect warrants. Such a
# factory must be fixed on the factory side.
_context_init_owner: threading.Thread | None = None


def _close_all(stores: list[Any]) -> bool:
    """Close every store that was built, newest first, swallowing close errors.

    Used on the initialisation failure path and by ``close_context``. On the
    failure path the caller is already unwinding an exception that describes
    what actually went wrong, so a secondary failure while tidying up must not
    replace it. Returns False when a ``close()`` raised. The log gets
    ``safe_error_text`` only: driver text can carry a path or a value.
    """
    clean = True
    for store in reversed(stores):
        close = getattr(store, "close", None)
        if not callable(close):
            continue
        try:
            close()
        except Exception as exc:  # noqa: BLE001
            clean = False
            logger.warning("Failed to close %s during context cleanup: %s",
                           type(store).__name__, db_errors.safe_error_text(exc))
    return clean


# Seconds that ``close_context`` callers give the BM25 worker to end its round.
CONTEXT_CLOSE_SECONDS = 5.0


def close_context(timeout: float) -> bool | None:
    """Stop the BM25 worker, then close the stores of the MCP context (#590).

    A server calls this when no tool call runs any more. Returns None when no
    context exists. Returns False when the initialisation lock stays busy or the
    worker still runs after ``timeout`` seconds (plus the default wait of
    ``shutdown_bm25``). The stores then stay open: the worker still reads them,
    and the end of the process releases them. Returns True after every store
    closed, and False when a close failed. In both cases the context is gone and
    the next ``_get_context()`` call builds a new one.
    """
    global _context
    if not _context_init_lock.acquire(timeout=timeout):
        logger.warning("MCP context cleanup: the initialisation lock is busy; stores stay open")
        return False
    try:
        ctx = _context
        if not ctx:
            return None
        hybrid = ctx.get("hybrid")
        if hybrid is not None and not hybrid.stop_bm25_worker(timeout):
            logger.warning("MCP context cleanup: the BM25 rebuild worker still runs; stores stay open")
            return False
        _context = {}
        stores = [ctx.get(name) for name in ("graph", "vector", "docs", "sql")]
        # pg mode shares one SQL store with billing.
        billing_sql = getattr(ctx.get("billing"), "_sql", None)
        if billing_sql is not stores[-1]:
            stores.append(billing_sql)
        return _close_all(stores)
    finally:
        _context_init_lock.release()


# Seconds that ``_get_context(early=True)`` waits for one busy lock.
EARLY_LOCK_WAIT_SECONDS = 1.0


class StoreUnavailableError(RuntimeError):
    """An early initialisation met a store that did not open, so it published nothing (#959)."""


def _get_context(*, early: bool = False) -> dict[str, Any]:
    """Lazily initialise LocalCrab stores and engines using the local factory.

    ``early`` is for the warm start, which runs before any caller asks (#959). A caller can
    then wait for this initialisation. So it gives up soon on a busy lock, and it does not
    publish a store that is unavailable: the first call opens the stores as before.

    Initialisation is serialised so that concurrent first callers share one
    set of store instances (#192). The fast path below reads ``_context``
    without the lock; that is safe under CPython, where a global read and a
    global rebinding each execute atomically under the GIL, and the fully
    built dictionary is published in a single assignment at the end (never
    filled in place, which would expose a half-populated mapping to a
    lock-free reader). On a free-threading build the fast path would have to
    move inside the lock.
    """
    global _context, _context_init_owner
    if _context:
        return _context

    if _context_init_owner is threading.current_thread():
        raise RuntimeError(
            "reentrant _get_context() call: a store factory called back into "
            "the context initialiser on the same thread, which cannot complete "
            "while it is still running. Break the cycle in the factory."
        )

    with _context_init_lock:
        # Another thread may have finished initialising while this one waited.
        if _context:
            return _context
        try:
            # Claimed inside the try, so that an exception raised between the
            # claim and the body -- an asynchronous KeyboardInterrupt, say --
            # still clears the marker. A stale marker would let a later thread
            # that reuses this one's identity walk straight past
            # _build_context()'s ownership check.
            _context_init_owner = threading.current_thread()
            with short_lock_waits(EARLY_LOCK_WAIT_SECONDS) if early else nullcontext():
                return _build_context(only_available=early)
        finally:
            _context_init_owner = None


def _build_context(*, only_available: bool = False) -> dict[str, Any]:
    """Build and publish the store/engine context. The caller holds the lock.

    Split out only so the initialisation body keeps its original indentation
    and stays readable; it is not a separate entry point. On failure nothing
    is published, so the next _get_context() call retries from scratch.

    "Not a separate entry point" is enforced rather than merely documented:
    calling this directly would run every factory again and overwrite
    ``_context``, re-creating the duplication #192 exists to remove.
    소유자 표시는 잠금 안의 초기화 본문에서만 설정한다. 이 함수는 표시가 현재
    스레드를 가리키는지 확인해 초기화 본문 밖에서 직접 들어온 호출을 거부한다.
    """
    global _context

    if _context_init_owner is not threading.current_thread():
        raise RuntimeError(
            "_build_context() called without holding the context "
            "initialisation lock. It is internal to _get_context(); call that "
            "instead."
        )

    from opencrab.config import get_settings
    from opencrab.stores.factory import (
        make_billing_sql_store,
        make_doc_store,
        make_graph_store,
        make_sql_store,
        make_vector_store,
    )

    cfg = get_settings()

    # #140: the stores are built into a list first so a factory that raises
    # part-way through can close the ones already built.
    built: list[Any] = []

    def _make(factory: Callable[..., Any], *args: Any) -> Any:
        store = factory(*args)
        built.append(store)
        return store

    try:
        graph = _make(make_graph_store, cfg)
        vector = _make(make_vector_store, cfg)
        docs = _make(make_doc_store, cfg)
        sql = _make(make_sql_store, cfg)
        billing_sql = _make(make_billing_sql_store, cfg, sql)
        if only_available:
            for store in built:
                if getattr(store, "available", True) is False:
                    raise StoreUnavailableError(type(store).__name__)
        return _assemble_context(graph, vector, docs, sql, billing_sql, only_available=only_available)
    except BaseException:
        # The boundary runs to the published context, not just to the last
        # factory (#140). Engine and BillingHooks construction can raise, and
        # a narrower boundary left every store open with nothing to close them.
        _close_all(built)
        raise


def _assemble_context(graph, vector, docs, sql, billing_sql, *, only_available: bool = False) -> dict[str, Any]:
    """Build the engines over already-created stores and publish the context.

    Split out of _build_context only so the failure boundary there can wrap
    engine construction as well as the factories (#140). Not a separate entry
    point -- _build_context is the only caller and holds the initialisation
    lock throughout.
    """
    global _context

    from opencrab.config import get_settings
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.ontology.impact import ImpactEngine
    from opencrab.ontology.query import HybridQuery, query_options

    builder = OntologyBuilder(graph, docs, sql, vec=vector)
    impact = ImpactEngine(graph)
    hybrid = HybridQuery(vector, graph, doc_store=docs, **query_options(get_settings()))

    # Phase 5: billing hooks
    # issue #105: billing_events gets its own SQLite file in sqlite mode
    # (a no-op passthrough to `sql` in pg mode) — see
    # make_billing_sql_store's docstring and opencrab/billing/hooks.py's
    # module docstring (including "NO AUTOMATIC MIGRATION") for why.
    from opencrab.billing.hooks import BillingHooks

    billing = BillingHooks(billing_sql)
    if only_available and not billing.tables_ready:
        # ``BillingHooks`` makes its table only here, and a short lock wait can fail it (#959).
        raise StoreUnavailableError("BillingHooks")

    _context = {
        "graph": graph,
        "vector": vector,
        "docs": docs,
        "sql": sql,
        "builder": builder,
        "impact": impact,
        "hybrid": hybrid,
        "billing": billing,
    }
    return _context


# ---------------------------------------------------------------------------
# Tool implementations — physically split across handler submodules.
# Importing each submodule executes its @tool(...)-decorated definitions,
# which populates _registry._REGISTRY (see that module's docstring for why
# TOOLS order is controlled by an explicit `order=` kwarg rather than by
# this import sequence).
# ---------------------------------------------------------------------------

from .catalog import tool_search  # noqa: E402
from .graph import (  # noqa: E402
    ontology_add_edge,
    ontology_add_node,
    ontology_get_node,
    ontology_list_edges,
    ontology_list_nodes,
    ontology_manifest,
    ontology_set_claim_status,
    ontology_update_edge,
    ontology_update_node,
)
from .harness import harness_promotion_apply  # noqa: E402
from .pack import (  # noqa: E402
    _NINE_SPACE_HINT,
    _ingest_into_pack,
    _nine_space_hint,
    _slugify,
    content_pack_list,
    pack_create,
    pack_diagnose_residue,
    pack_fork,
    pack_ingest,
    pack_publish,
)
from .query import (  # noqa: E402
    ontology_get_source_range,
    ontology_impact,
    ontology_lever_simulate,
    ontology_query,
)
from .schema import (  # noqa: E402
    schema_pack_install,
    schema_pack_list,
    schema_pack_uninstall,
)
from .versions import ontology_record_versions, ontology_versions  # noqa: E402

__all__ = [
    "TOOLS",
    "TOOL_SCHEMAS",
    "AccessTier",
    "ForbiddenArgumentError",
    "ToolArgumentError",
    "UnknownToolError",
    "WRITE_TOOLS",
    "_NINE_SPACE_HINT",
    "_TOOL_FUNCTIONS",
    "_clean_str",
    "_context",
    "_current_read_scope",
    "_get_context",
    "_ingest_into_pack",
    "_lock_data_dir",
    "_nine_space_hint",
    "_slugify",
    "_write_lock",
    "content_pack_list",
    "dispatch_tool",
    "harness_promotion_apply",
    "ontology_add_edge",
    "ontology_add_node",
    "ontology_get_node",
    "ontology_get_source_range",
    "ontology_impact",
    "ontology_lever_simulate",
    "ontology_list_edges",
    "ontology_list_nodes",
    "ontology_manifest",
    "ontology_query",
    "ontology_record_versions",
    "ontology_set_claim_status",
    "ontology_update_edge",
    "ontology_update_node",
    "ontology_versions",
    "pack_create",
    "pack_diagnose_residue",
    "pack_ingest",
    "pack_fork",
    "pack_publish",
    "schema_pack_install",
    "schema_pack_list",
    "schema_pack_uninstall",
    "tool_pool_kind",
    "tool_search",
    "tools_for_principal",
]

# ---------------------------------------------------------------------------
# Tool registry (used by the MCP server for tools/list / tools/call)
# ---------------------------------------------------------------------------
# Derived from _registry._REGISTRY, which every @tool-decorated handler in the
# submodules above populated in decoration order (positioned via `order=`).
# TOOL_SCHEMAS / _TOOL_FUNCTIONS are kept as back-compat aliases — tests and
# _legacy.py import them by name.

TOOLS: list[dict[str, Any]] = build_tools()
TOOL_SCHEMAS: dict[str, dict[str, Any]] = {name: spec.schema for name, spec in _REGISTRY.items()}
_TOOL_FUNCTIONS: dict[str, Callable[..., Any]] = {name: spec.fn for name, spec in _REGISTRY.items()}
dispatch_tool = _registry_dispatch_tool

# Tools that need the cross-process write.lock (NOT "tools that touch a store" —
# see the `writes` field docstring in _registry.py#tool; a store write whose
# file is structurally independent of every write.lock'd writer's file, so
# there is no contention for the lock to prevent in the first place, e.g.
# billing_events via ontology_query (its own billing.db — issue #105
# corrected both the earlier idempotency rationale and a later
# retry-with-backoff attempt, neither of which was the real fix), deliberately
# stays out of this set. When several MCP server processes run against the
# same data dir (e.g. the unauthenticated + authenticated HTTP instances), their
# writes must be serialised. dispatch_tool's write.lock is a *per-write* exclusive
# lock on a dedicated write.lock file. Reads take no lock.
#
# *Derived* from each handler's `@tool(..., writes=True)` declaration (see
# _registry.tool) rather than hand-copied here. Issue #65: a hand-maintained
# WRITE_TOOLS set silently missed ontology_impact / ontology_lever_simulate,
# which wrote a row until #1072, so dispatch_tool never locked around them.
# Deriving it means a future write handler that forgets
# `writes=True` fails the registry contract test instead of silently
# bypassing the lock.
#
# One-time snapshot, not a live view: computed once here, after all five
# handler submodules (graph/query/pack/schema/harness) have been imported
# above and finished registering into _REGISTRY, so it correctly captures
# every built-in tool. A tool registered into _REGISTRY *after* this line
# would not appear in WRITE_TOOLS — acceptable today because nothing
# registers tools post-import except tests, which clean up their probe
# registrations in a `finally` (see
# tests/test_tool_registry_contract.py::TestWriteLockCoverage).
WRITE_TOOLS: frozenset[str] = frozenset(name for name, spec in _REGISTRY.items() if spec.writes)
