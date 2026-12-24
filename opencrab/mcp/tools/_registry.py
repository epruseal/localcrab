"""@tool registry — the single source for MCP tool name/schema/handler/order.

Handlers live in the sibling submodules (``graph.py`` / ``query.py`` /
``pack.py`` / ``schema.py`` / ``harness.py``) and register themselves via
``@tool(name, schema, order=N)``. The package ``__init__.py`` imports those
modules, then derives TOOLS / TOOL_SCHEMAS / _TOOL_FUNCTIONS / dispatch_tool
from ``_REGISTRY`` here. ``order`` pins the golden TOOLS ordering (which is
interleaved across modules — see ``tool()``'s docstring); duplicate names and
order collisions both raise at import time.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from opencrab.common.json_walk import MAX_REQUEST_DEPTH, nested_deeper_than
from opencrab.observability.error_origin import authored_text, request_error
from opencrab.observability.tool_calls import timed_call
from opencrab.pack.write_gate import boundary_identity_violations

if TYPE_CHECKING:
    from opencrab.auth import Principal

logger = logging.getLogger(__name__)

_REGISTRY: dict[str, ToolSpec] = {}


class AccessTier(StrEnum):
    """Exposure/permission tier for MCP tool listing and dispatch (#150).

    A DIFFERENT axis from ``ToolSpec.writes``: `writes` means "needs the
    cross-process write.lock", not "read vs write vs admin" (see that
    field's own docstring). A tool can be `writes=False` and still be
    WRITE- or ADMIN-tier here — `ontology_query` is the concrete example:
    `writes=False` (no lock needed, its billing insert lives in its own
    SQLite file) but it is NOT the side-effect-free read its name suggests,
    so it is WRITE-tier, not READ-tier (#150's test pins this).

    READ  -- no mutation of any kind.
    WRITE -- mutates graph/doc/vector/SQL state, including a read-shaped
             tool with a write side effect (ontology_query's billing insert).
    ADMIN -- mutates the host filesystem or process-global schema state
             (schema_pack_install/uninstall write YAML in the data
             directory; harness_promotion_apply applies a promotion
             package). See `allowed_access_tiers` for who gets to see/call
             ADMIN-tier tools.
    """

    READ = "read"
    WRITE = "write"
    ADMIN = "admin"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    schema: dict[str, Any]
    fn: Callable[..., Any]
    order: int
    # Required, no default (#150): a tool registered without an access tier
    # must fail at import time (like a duplicate name / order collision
    # below), not silently default to some tier. See `tool()`'s `access`
    # parameter, which is what actually enforces "no default".
    access: AccessTier
    # NOTE: `writes` means "needs the cross-process write.lock", NOT "touches a
    # store". See `tool()`'s docstring — a tool can INSERT and still be
    # writes=False if serialising it behind the lock would cost more (a
    # read-shaped, high-frequency path) than the write is worth protecting
    # (billing_events via ontology_query is the concrete example, decided in
    # issue #65's review; issue #105 corrected the idempotency rationale
    # originally recorded here — see `tool()`'s docstring below).
    writes: bool = False
    # 도구 실행과 잠금 실패를 같은 응답으로 내는 도구만 지정한다. 인가와 인자 검사는 제외한다.
    execution_error: Callable[[Exception], dict[str, Any]] | None = None
    # 쓰기 도구가 임베딩할 글을 잠금 앞에서 정하는 함수(#331). ``tool()``의 설명을 본다.
    plan: Callable[..., Any] | None = None
    # 도구 목록에 싣지 않는 긴 글(#531). ``tool()``의 설명을 본다.
    details: str | None = None
    argument_details: dict[str, str] = field(default_factory=dict)


def tool(
    name: str,
    schema: dict[str, Any],
    *,
    access: AccessTier,
    order: int | None = None,
    writes: bool = False,
    execution_error: Callable[[Exception], dict[str, Any]] | None = None,
    plan: Callable[..., Any] | None = None,
    details: str | None = None,
    argument_details: dict[str, str] | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register `fn` as the handler for MCP tool `name`, with its tools/list schema.

    `order` pins the position in ``build_tools()``'s output explicitly. Needed
    because the golden tool order (tests/test_tool_registry_contract.py) is
    interleaved across handler modules (e.g. graph.py, query.py, graph.py,
    query.py, ...) — plain decoration/import order can't reproduce that once
    handlers live in separate files, since each module executes top-to-bottom
    as one unit. When omitted, falls back to registration (insertion) order,
    which is sufficient for ad-hoc/test registrations.

    `writes=True` means *this handler needs the cross-process write.lock held
    for its call* — it is NOT a "does this handler ever touch a store" flag.
    `dispatch_tool` reads it to decide whether to wrap the call in
    `_write_lock()` (see `opencrab.mcp.tools.WRITE_TOOLS`, which is *derived*
    from this flag rather than hand-maintained — issue #65: a hand-maintained
    WRITE_TOOLS set silently missed two write handlers).

    The lock exists to serialise concurrent writers across processes so they
    don't race each other. `ontology_query` -> `billing.on_query()` ->
    `billing_events` INSERT is the one handler that skips it despite writing:
    NOT because that insert is idempotent (issue #105: it isn't — each call
    mints a fresh event_id, so the table's UNIQUE(event_id) + INSERT OR
    IGNORE / ON CONFLICT DO NOTHING only dedupes a literal double-send of the
    same event_id, and can never resurrect one that failed to persist), and
    NOT because losing a billing event would be an acceptable trade for
    query throughput — protecting billing IS a correctness goal, which is
    the entire reason issue #105 exists. `writes=False` is safe here because
    the contention this lock would otherwise be needed for DOESN'T HAPPEN:
    billing_events lives in its own SQLite file (`billing.db`, local
    mode — see `opencrab.stores.factory.make_billing_sql_store`), separate
    from the write.lock'd tables' file (`opencrab.db`). SQLite's write lock
    is per-file, so a billing insert never contends with an unrelated write
    there no matter how long that write holds `write.lock`. (An earlier
    version of this fix instead retried the insert with backoff on lock
    contention while still sharing the file — that only shrank the failure
    window and blocked the request thread doing it; see
    `opencrab.billing.hooks`'s module docstring for the full analysis,
    including why WAL would not have been sufficient either.) Reviewed
    against issue #68 (E-4, lock ownership map) in #65's review round. If a
    future handler performs a store mutation that a shared file's write
    lock is the only thing protecting, it must be `writes=True` regardless
    of how "read-shaped" the tool's name looks (this is exactly how #65 was
    missed for ontology_impact/ontology_lever_simulate, which wrote a row
    until #1072).

    `access` (#150) is required and keyword-only with NO default: a missing
    value fails the call with ``TypeError`` before ``deco`` even runs, i.e.
    at import time, the same way a duplicate name or an order collision does
    below — a default would let a new tool register with an unreviewed tier
    instead of failing loudly. See ``AccessTier`` for what each tier means
    and ``allowed_access_tiers`` for how a tier maps to who can see/call it.

    `plan` (#331) is for a write handler that embeds text. `dispatch_tool`
    calls ``plan(get_context, **arguments)`` before it takes write.lock, embeds
    the texts of the returned ``WritePlan``, and then calls the handler under
    the lock. A plan only reads. It must build the same texts as the handler. A
    text that the plan misses is embedded under the lock and counted in the
    log line of the request, so a wrong plan costs time, not data. A handler
    that embeds and has no plan holds write.lock for the whole embedding call.

    `details` and `argument_details` (#531) hold the text that is too long for
    tools/list. A client puts tools/list into the context of the model at each
    connection, so the descriptions in `schema` are short: what the tool does,
    and what a caller must know before the first call. A test limits their
    length. `details` is the full description of the tool. `argument_details`
    maps the name of a top-level argument to its full description. Only
    `tool_search` with include_schema=true returns them, in the place of the
    short text. A tool with one of them ends its short description with
    "Details: tool_search.". A name that is not in the schema fails at import.
    """
    unknown = set(argument_details or {}) - set(schema.get("inputSchema", {}).get("properties", {}))
    if unknown:
        raise ValueError(f"tool {name!r}: argument_details for unknown argument(s) {sorted(unknown)}")

    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        if name in _REGISTRY:
            raise ValueError(f"tool {name!r} already registered")
        resolved_order = order if order is not None else len(_REGISTRY)
        collision = next((s.name for s in _REGISTRY.values() if s.order == resolved_order), None)
        if collision is not None:
            raise ValueError(f"tool {name!r} order={resolved_order} collides with {collision!r}")
        _REGISTRY[name] = ToolSpec(
            name=name, schema=schema, fn=fn, order=resolved_order, access=access, writes=writes,
            execution_error=execution_error, plan=plan, details=details, argument_details=argument_details or {},
        )
        return fn

    return deco


class UnknownToolError(KeyError):
    """Raised by dispatch_tool() when `name` is not a registered tool.

    Mirrors the pre-migration ``opencrab.mcp.tools.UnknownToolError`` exactly
    (KeyError subclass, identical "Unknown tool: ... Available: ..." message)
    so the eventual cut-over is behavior-identical. Not the canonical class
    yet — ``__init__.py`` still exports the pre-migration one.
    """


class ForbiddenArgumentError(ValueError):
    """Raised by dispatch_tool() when `arguments` carries a client-supplied
    ``tenant_id`` / ``subject_id`` (#145, #143 invariant 2: principal is
    server-derived, never client-supplied). Rejected explicitly rather than
    silently stripped -- a caller whose value was quietly dropped would
    believe it had taken effect."""


class ToolArgumentError(TypeError):
    """호출 인자가 도구의 ``inputSchema``와 맞지 않을 때 dispatch_tool()이 던진다(#627, #1148).

    스키마의 ``properties``에 없는 이름, ``required``에 있는데 빠진 이름과 스키마의
    규칙을 어긴 값이 대상이다. 도구 함수를 부르기 전에 거르므로 호출자의 실수가 함수 바인딩의
    TypeError와 ERROR, Traceback 기록으로 바뀌지 않는다. 메시지는 도구 이름과
    거부된 인자 이름과 어긴 규칙을 담고, 스키마 밖 이름이 있으면 그 도구가 받는 인자 이름도
    담는다. 받는 인자 이름은 이 호출자에게 tools/list로 이미 보이는 스키마
    이름이다.

    같은 실수를 파이썬 직접 호출은 TypeError로 보고하므로 TypeError 하위형으로
    둔다. dispatch_tool을 직접 부르며 TypeError를 잡던 호출자는 그대로 잡는다.
    """


def allowed_access_tiers(principal: Principal) -> frozenset[AccessTier]:
    """Access tiers *principal* may see (tools/list) and call (dispatch_tool).

    Derived from ``Principal.is_local`` -- there is deliberately no
    ``users.role`` column (#150 design decision, see the PR description for
    the full rationale). Short version: ADMIN-tier tools mutate the HOST
    FILESYSTEM or process-global schema state (schema_pack_install/
    uninstall, harness_promotion_apply). A local principal (stdio/CLI) is
    already someone who can edit those same files directly, so there is no
    privilege boundary MCP tool exposure could add for them. A remote
    (token-authenticated, ``is_local=False``) principal has no such standing
    access, so ADMIN-tier tools are withheld from it. The upgrade path, if a
    deployment ever needs more than one remote admin, is to add
    ``users.role`` then -- not to build it now for a boundary with a single
    inhabitant (the local user).

    This is a DIFFERENT axis from pack ownership (#143): pack write
    authorization is per-pack-owner and applies identically to local and
    remote principals; #143's "stdio/CLI has no admin bypass" is about that
    axis, not this one.

    Fail-closed by construction: there is no branch here that returns "all
    tiers" for anything other than ``is_local is True`` on an already
    server-derived ``Principal`` -- a caller with no bound principal never
    reaches this function (``current_principal()`` raises first, both here
    and in ``dispatch_tool``).
    """
    if principal.is_local:
        return frozenset(AccessTier)
    return frozenset({AccessTier.READ, AccessTier.WRITE})


def _tool_allowed(spec: ToolSpec, principal: Principal) -> bool:
    """Shared judgment call used, independently, by both the tools/list
    filter (`tools_for_principal`) and the tools/call gate (`dispatch_tool`)
    -- see #150: neither may be the only place this is decided."""
    return spec.access in allowed_access_tiers(principal)


def tools_for_principal(principal: Principal) -> list[dict[str, Any]]:
    """tools/list view scoped to *principal*'s access tiers (#150).

    Same tool descriptor shape as ``build_tools()``, filtered by
    ``_tool_allowed``. Computed fresh on every call (no memoisation here or
    in the caller) -- with a per-process cache keyed only by tool name, a
    remote caller's filtered list could leak from/into a local caller's
    request on the same server process. There is currently no such cache to
    keep straight: this function and ``build_tools()`` both walk
    ``_REGISTRY`` on every call.
    """
    return [
        {"name": spec.name, **spec.schema}
        for spec in sorted(_REGISTRY.values(), key=lambda s: s.order)
        if _tool_allowed(spec, principal)
    ]


def tool_pool_kind(name: Any, principal: Principal) -> str | None:
    """Which worker pool should run a ``tools/call`` for *name* (#577).

    Returns ``"write"`` when the principal may call the tool and the tool
    needs the cross-process write.lock (``spec.writes``), ``"read"`` when it
    may call a tool that does not, and ``None`` when *name* is not a string,
    is unhashable, is not registered, or is hidden from the principal. The
    last case is the one ``dispatch_tool`` turns into ``UnknownToolError``
    before it runs any tool code, so there is no tool body to run.

    Reads ``_REGISTRY`` live, as ``dispatch_tool`` does. ``WRITE_TOOLS`` is an
    import-time snapshot and would miss a tool registered later. Never
    raises: the transport calls this on client-controlled JSON.
    """
    try:
        spec = _REGISTRY.get(name)
    except TypeError:  # unhashable name
        return None
    if spec is None or not _tool_allowed(spec, principal):
        return None
    return "write" if spec.writes else "read"


def _full_input_schema(spec: ToolSpec) -> dict[str, Any]:
    """A copy of the tool's inputSchema with the full argument descriptions (#531)."""
    schema = copy.deepcopy(spec.schema.get("inputSchema", {}))
    for argument, text in spec.argument_details.items():
        schema["properties"][argument]["description"] = text
    return schema


def get_tool_catalog(principal: Principal) -> dict[str, Any]:
    """Principal-scoped tool catalog snapshot with a content fingerprint (#135).

    Entries mirror ``tools_for_principal``'s visibility exactly (same
    ``_tool_allowed`` filter, same ``order``-sorted deterministic sequence)
    but carry the catalog metadata #135 asks for: the ACCESS TIER -- not the
    ``writes`` flag, which is the cross-process-lock axis and is exposed
    honestly as ``requires_write_lock`` instead (see ``AccessTier``'s
    docstring for why the two must not be conflated).

    ``summary`` is the short description of tools/list. ``description`` and
    ``inputSchema`` carry the full text (#531). The fingerprint hashes the
    tools/list view too, so it moves when a short or a full text changes.

    Raw ``order`` values are deliberately absent from both the entries and
    the fingerprint input: array position already carries determinism, and
    integer gaps in a remote caller's view would hint at hidden slots,
    breaking #150's hidden==unregistered invariant. The fingerprint hashes
    ONLY what is visible (canonical JSON, sha256), so a hidden tool's
    existence, removal, or mutation never moves a remote caller's
    fingerprint. Entries are deep-copied -- mutating a returned snapshot
    must not reach the registry or the next snapshot. Computed fresh per
    call, like ``tools_for_principal`` (no cache to leak across
    principals). The registry is import-time-static today, so within one
    process lifetime the fingerprint is constant per view; it exists so a
    future runtime-mutable registry has a stale-detection primitive ready.
    """
    entries = [
        {
            "name": spec.name,
            "summary": spec.schema.get("description", ""),
            "description": spec.details or spec.schema.get("description", ""),
            "inputSchema": _full_input_schema(spec),
            "access": spec.access.value,
            "requires_write_lock": spec.writes,
        }
        for spec in sorted(_REGISTRY.values(), key=lambda s: s.order)
        if _tool_allowed(spec, principal)
    ]
    canonical = json.dumps([tools_for_principal(principal), entries], sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "fingerprint": hashlib.sha256(canonical.encode("ascii")).hexdigest(),
        "tools": entries,
    }


# Client-supplied identity fields dispatch_tool refuses outright. The
# principal reaching a handler must come from current_principal() (bound by
# the caller -- opencrab/mcp/http_app.py's per-request token verification or
# opencrab/cli.py's stdio local-user binding), never from `arguments`.
_FORBIDDEN_ARGS = ("tenant_id", "subject_id")

# The same identities can also arrive INSIDE a payload, and rejecting only the
# top-level arguments would leave the door beside the gate wide open. That walk
# now lives in opencrab/pack/write_gate.py so REST enforces the SAME rule from
# the SAME code (#148): keeping a second copy here meant a key added on one
# side would silently diverge from the other, which is the failure mode this
# work is supposed to remove.
_reserved_identity_violations = boundary_identity_violations


# JSON Schema의 형. 2.0은 정수이고 bool은 수가 아니다. 파이썬의 JSON 해석기는 NaN과 Infinity도 받는다.
_JSON_TYPES: dict[str, Callable[[Any], bool]] = {
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: not isinstance(v, bool) and (isinstance(v, int) or isinstance(v, float) and v.is_integer()),
    "number": lambda v: not isinstance(v, bool) and (isinstance(v, int) or isinstance(v, float) and math.isfinite(v)),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
    "null": lambda v: v is None,
}


def _value_rule(value: Any, schema: dict[str, Any]) -> str | None:
    """``value``가 어긴 규칙의 문장이다. 맞으면 None이다(#1148).

    ``type``, ``enum``, ``minimum``, ``maximum``을 보고, 목록은 원소도 본다. 객체 안은 보지 않는다.
    """
    declared = schema.get("type")
    types = [declared] if isinstance(declared, str) else declared or []
    if types and not any(_JSON_TYPES[name](value) for name in types):
        return f"must be {' or '.join(types)}"
    if value is None:
        return None
    if "enum" in schema and value not in schema["enum"]:
        return f"must be one of {[name for name in schema['enum'] if name is not None]}"
    if "minimum" in schema and value < schema["minimum"]:
        return f"must be at least {schema['minimum']}"
    if "maximum" in schema and value > schema["maximum"]:
        return f"must be at most {schema['maximum']}"
    if isinstance(value, list):
        for index, item in enumerate(value):
            rule = _value_rule(item, schema.get("items", {}))
            if rule is not None:
                return f"item {index} {rule}"
    return None


def _handler_arguments(input_schema: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    """도구 함수에 넘길 인자의 사본이다.

    선택 인자의 ``null``은 뺀다(#1177). 함수의 기본값이 뜻을 정하므로 ``null``과 생략이 같다.
    정수 자리의 2.0은 2로 바꾼다. 함수는 정수만 받는다.
    """
    properties = input_schema.get("properties", {})
    required = input_schema.get("required", [])
    return {
        key: int(value) if isinstance(value, float) and "integer" in str(properties[key].get("type")) else value
        for key, value in arguments.items()
        if value is not None or key in required
    }


def _tool_argument_error(
    name: str, input_schema: dict[str, Any], arguments: dict[str, Any]
) -> ToolArgumentError | None:
    """인자의 이름이나 값이 스키마와 맞지 않으면 던질 예외를 만들어 돌려준다(#627, #1148).

    돌려주기 전에 WARNING 수준 기록을 한 번 부른다.

    최상위 인자만 본다. 값의 규칙은 ``_value_rule``이고 객체 안은 보지 않는다. 스키마
    밖 이름은 호출자가 보낸 순서를, 빠진 필수 이름은 스키마의 순서를 따른다.
    모두 맞으면 None을 돌려준다.

    로그에는 도구 이름, 스키마 밖 이름의 개수, 빠진 필수 이름, 값이 틀린 인자의
    이름만 싣는다. 뒤의 둘은 스키마가 정한 서버 쪽 이름이다. 호출자가 보낸 키 이름과
    값은 입력 원문이라 싣지 않는다(docs/observability-rules.md). 예외를 로그 호출보다 먼저 만들고
    로그 호출의 Exception 계열 실패를 버리므로, 기록 경로의 예외가 이 입력 오류를
    대신하지 않는다(safe_tool_error의 로그 보호와 같은 방식).
    """
    properties = input_schema.get("properties", {})
    unexpected = [key for key in arguments if key not in properties]
    required = input_schema.get("required", [])
    missing = [key for key in required if key not in arguments]
    # 선택 인자의 null은 생략과 같다(#1177). enum이 있는 선택 인자의 빈 글자는 도구가 판단한다.
    invalid = {
        key: rule
        for key, value in arguments.items()
        if key in properties
        and (key in required or not (value is None or value == "" and "enum" in properties[key]))
        and (rule := _value_rule(value, properties[key])) is not None
    }
    if not unexpected and not missing and not invalid:
        return None
    problems = []
    if unexpected:
        accepted = list(properties)
        problems.append(
            f"unexpected argument(s) {unexpected} -- not in this tool's inputSchema; "
            f"accepted arguments: {accepted}"
        )
    if missing:
        problems.append(f"missing required argument(s) {missing}")
    problems += [f"argument {key!r} {rule}" for key, rule in invalid.items()]
    error = ToolArgumentError(f"tool {name!r}: " + "; ".join(problems))
    try:
        logger.warning(
            "tool %r: rejected call arguments before the handler ran "
            "(unexpected=%d, missing=%s, invalid=%s)",
            name, len(unexpected), missing, list(invalid),
        )
    except Exception:  # noqa: BLE001
        pass
    return error


def safe_tool_error(source: str, exc: Exception) -> str:
    """Caller-facing message for an exception a broad `except` caught.

    #168: a broad ``except Exception: ... str(exc)`` (or a narrower type
    whose message was never author-reviewed, e.g. ``current_principal()``'s
    bare ``LookupError``) can put backend errors, filesystem paths, or
    internal object reprs straight into a response an authenticated remote
    caller reads. The one thing always safe to return is built from ONLY
    ``source`` (a tool name or dispatch method name, already known to the
    caller who made the request) and ``type(exc).__name__`` (a static
    Python identifier this codebase defines or imports, never user data) --
    never ``str(exc)`` or ``repr(exc)``. The one exception is
    ``OperatorActionError``: its text is a constant of this codebase (#947).
    ``NotStartedError`` adds such a constant too (#1054).

    Full detail (`str(exc)`, traceback) goes to the operator-only log
    channel, not the response. This is a log-sink trust boundary: whatever
    consumes ``logger``'s output for this process must not itself be a
    remote-readable channel, same as any other server error log.

    Never itself raises: exc's own __str__ (invoked by the %-formatting
    below) or the logging pipeline could misbehave on a malformed
    exception object, and a safe-response helper must not let that break
    the response it exists to produce. The safe return string is built
    FIRST, from `source`/`type(exc).__name__` alone -- neither can raise --
    so its value never depends on whether logging succeeds. BOTH log
    attempts below are then individually swallowed; a failure in either one
    degrades this call to "no operator log line" but never to "no
    response" or "unsafe response".
    """
    safe_message = f"{source} failed ({request_error(exc)})"
    try:
        logger.error("%s failed: %s: %s", source, type(exc).__name__, exc, exc_info=True)
    except Exception:  # noqa: BLE001
        try:
            logger.error("%s failed: %s (unloggable exception detail)", source, type(exc).__name__)
        except Exception:  # noqa: BLE001
            pass
    return safe_message


def client_error_text(source: str, exc: Exception) -> str:
    """Caller-facing text for an exception a NARROW catch took as a client error (#895).

    The narrow catches (``ValueError`` family, node and edge identity conflicts) keep
    the message this codebase wrote for the caller -- grammar guidance, an
    identity conflict on the caller's own id. The exception type cannot tell
    that guidance from a ``ValueError`` a driver or library raised while it
    read stored data (a value out of range, a parse failure): both are
    ``ValueError``. So the origin decides: when the last traceback frame is
    in the ``opencrab`` package, this codebase raised it and its message is
    returned. Otherwise the text is ``safe_tool_error``'s fixed phrase and
    type name, and the detail goes to the operator log. An exception with no
    traceback, a pseudo file name, or a ``__str__`` that fails, also gets
    the safe text. The rule lives in ``opencrab.observability.error_origin``.

    Limit: a message this codebase raised is trusted as written. Code that
    raises must not put stored values into the message, and a builtin such
    as ``int()`` called by this codebase on a stored value is attributed to
    this codebase.
    """
    text = authored_text(exc)
    return text if text is not None else safe_tool_error(source, exc)


def _envelope(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap `fn` so any exception becomes ``{"error": str(exc)}`` exactly once.

    Unused for now. Today's handlers already self-wrap their own
    try/except -> {"error": ...} (~23 copies in __init__.py), and
    dispatch_tool must reproduce that exact observable behavior during the
    migration. This decorator is for a LATER dedup pass, applied only once a
    handler's self-wrapping is proven behavior-identical to it.
    """

    @functools.wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}

    return wrapped


def build_tools() -> list[dict[str, Any]]:
    """Combined tool descriptor list (name + schema), in registration order."""
    return [
        {"name": spec.name, **spec.schema}
        for spec in sorted(_REGISTRY.values(), key=lambda s: s.order)
    ]


def dispatch_tool(name: str, arguments: dict[str, Any]) -> Any:
    """Look up, authorize, and call a registered tool by name.

    #150 v3: the dispatch order is deliberate and load-bearing --

        1. principal            -- current_principal(), LookupError if unbound
        2. lookup + authorize   -- merged: a name that isn't registered and a
                                   name the principal isn't tiered for produce
                                   the SAME UnknownToolError, computed from
                                   the SAME tools_for_principal(principal)
                                   "Available" list
        3. client-argument validation -- _FORBIDDEN_ARGS / reserved-identity,
                                   이어서 인자의 이름과 값을 inputSchema와 대조
                                   (ToolArgumentError, #627, #1148)
        4. handler execution

    Step 2 running before step 3 is the fix: the earlier ordering validated
    arguments before checking tier, so a remote caller that already knew an
    ADMIN-tier tool's name could attach a client-supplied ``subject_id`` and
    get back ForbiddenArgumentError instead of "unknown tool" -- confirming
    the tool exists and revealing which gate rejected it. With lookup+
    authorization first, that path now dead-ends at the exact same
    UnknownToolError a genuinely unregistered name would raise.

    "The same" is intentionally an invariant, not a coincidence: a hidden
    tool (registered, but outside the caller's access tier) must be
    indistinguishable, at the HTTP response, from a name absent from
    ``_REGISTRY`` altogether -- otherwise the list filter in
    ``tools_for_principal`` is decoration, not access control. The
    "Available" list embedded in the message is themselves scoped by
    ``tools_for_principal(principal)`` (not the raw registry), so it never
    differs between the two cases either.

    This does NOT try to close every side channel: server logs (see the
    WARNING below), and dispatch timing, both still distinguish "hidden"
    from "never existed" -- accepted, documented limits (issue #150's PR
    description), not gaps in this function.

    #145: a client-supplied ``tenant_id`` / ``subject_id`` in `arguments` is
    rejected outright (ForbiddenArgumentError), and the handler itself runs
    inside ``principal_scope(current_principal())`` -- re-binding the
    *already* server-derived principal explicitly here means a handler that
    calls ``current_principal()`` never depends on the caller having
    remembered to open the scope correctly; dispatch_tool is the one place
    that must get this right. ``current_principal()`` raises LookupError if
    no principal is bound at all -- by design there is no anonymous
    fallback (#143), so every path into dispatch_tool (stdio via cli.py's
    `serve`, HTTP via http_app.py's `_check`) must have bound one first.
    Calling dispatch_tool() directly with no principal_scope open (e.g. a
    bare script, or a test that forgot to bind one) now fails on step 1
    with LookupError, before the name is even looked up -- a behavior
    change from the pre-#150 dispatch order, where an unregistered name
    would have raised UnknownToolError first regardless of principal.

    #573: 호출마다 INFO 한 줄을 남긴다. 등록되지 않은 이름은 외부 입력이므로 ``unknown``으로 적는다.
    """
    answered: list[Exception] = []
    return timed_call(
        name if name in _REGISTRY else "unknown",
        lambda: _dispatch(name, arguments, answered),
        classify=lambda exc: "rejected" if isinstance(exc, _REJECTIONS) else None,
        answered=answered,
    )


# 도구 함수에 닿기 전에 호출을 거부하는 예외(#573의 ``rejected``).
_REJECTIONS = (UnknownToolError, ForbiddenArgumentError, ToolArgumentError)


def _dispatch(name: str, arguments: dict[str, Any], answered: list[Exception]) -> Any:
    """``dispatch_tool``의 본문. 순서와 뜻은 그 설명에 있다. ``answered``에는 답으로 바꾼 예외를 더한다."""
    # Import from the package (__init__.py) itself, NOT the opencrab.mcp.tools._shared
    # shim submodule: importing a submodule for the first time binds it as an
    # attribute of the parent package under its own name, which would silently
    # overwrite __init__.py's module-level `_context` dict (same name) the moment
    # this import ran — verified empirically (tests/test_mcp.py's `_context.clear()`
    # started hitting a module object instead of a dict).
    from opencrab.auth import current_principal, principal_scope
    from opencrab.mcp.tools import _planned_write_lock, _write_lock
    from opencrab.pack.prepared_write import PACK_REPLACED, PackReplacedError

    # Step 1: principal. LookupError propagates as-is (#143: no anonymous
    # fallback) -- nothing below may run without one.
    principal = current_principal()

    # Step 2: lookup + authorization, merged. A caller must not be able to
    # tell "never registered" apart from "registered but not in my tier" --
    # so both produce the identical UnknownToolError, built from the
    # identical tools_for_principal(principal)-scoped Available list.
    spec = _REGISTRY.get(name)
    if spec is None or not _tool_allowed(spec, principal):
        if spec is not None:
            # Hidden, not missing: worth a server-side WARNING (principal,
            # tool, required tier) for operators -- the response itself
            # carries none of this. A genuinely unregistered name logs
            # nothing here, same as before #150.
            logger.warning(
                "hidden tool call: %r requires %r access; principal %r "
                "(is_local=%s) does not have it -- reporting as unknown",
                name, spec.access.value, principal.user_id, principal.is_local,
            )
        available = [s["name"] for s in tools_for_principal(principal)]
        raise UnknownToolError(f"Unknown tool: '{name}'. Available: {available}")

    # Step 3: client-argument validation -- only reached once the caller is
    # both known and authorized for this tool.
    forbidden = [key for key in _FORBIDDEN_ARGS if key in arguments]
    if forbidden:
        raise ForbiddenArgumentError(
            f"tool {name!r}: client-supplied {forbidden} is not allowed -- "
            "the principal is derived server-side from the caller's "
            "authenticated identity, never from tool arguments."
        )

    # #1010: before the walks below, which recurse. A stored value of this depth also
    # makes REST responses fail.
    if nested_deeper_than(arguments, MAX_REQUEST_DEPTH):
        raise ToolArgumentError(
            f"tool {name!r}: arguments must not be nested deeper than {MAX_REQUEST_DEPTH} levels"
        )

    embedded = _reserved_identity_violations(arguments)
    if embedded:
        raise ForbiddenArgumentError(
            f"tool {name!r}: reserved identity key(s) {embedded} in the payload "
            "are not allowed -- the server derives these from the caller's "
            "authenticated identity. Rejected rather than overwritten so the "
            "caller does not believe its value was stored."
        )

    # #627, #1148: 인자의 이름과 값을 inputSchema와 대조한다. 권한 확인 뒤에 두므로 숨긴
    # 도구의 스키마 이름은 메시지로 새지 않는다. 실행(write.lock 획득 포함)
    # 앞에 두므로 거부된 호출은 도구 함수에 닿지 않는다.
    argument_error = _tool_argument_error(name, spec.schema.get("inputSchema", {}), arguments)
    if argument_error is not None:
        raise argument_error
    arguments = _handler_arguments(spec.schema.get("inputSchema", {}), arguments)

    # Step 4: execute.
    try:
        with principal_scope(principal):
            if spec.writes:
                purpose = f"mcp tool: {name}"
                lock = (
                    _write_lock(purpose=purpose) if spec.plan is None
                    else _planned_write_lock(purpose, lambda get_context: spec.plan(get_context, **arguments))
                )
                with lock:
                    return spec.fn(**arguments)
            return spec.fn(**arguments)
    except Exception as exc:
        if spec.execution_error is None:
            if isinstance(exc, PackReplacedError):
                return dict(PACK_REPLACED)
            raise
        answered.append(exc)
        return spec.execution_error(exc)
