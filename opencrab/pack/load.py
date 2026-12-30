"""팩 적재 계층 — `{nodes,edges,chunks}.jsonl` 을 4스토어(graph/doc/sql/vector)에 반영.

생산자(`opencrab.pack.build`)와 소비자(여기)가 서로 다른 리포에 있던 동안 아무도 둘을
대조하지 않았고, 그래서 많은 노드 커스텀 필드가 파일에는 있는데 라이브에는 없는 상태로
방치됐다 — 생산자는 props 를 노드 최상위에 펼쳤고 소비자는 중첩 `properties` 만 읽었다.
어느 게이트도 잡지 못했다. 계약(`schema`)·생산자(`build`)·정규화(`normalize`)·소비자(여기)를
한 패키지에 모아 빌드에서 적재까지 한 스위트로 왕복 검증할 수 있게 하는 것이 이 이관이다.

**쓰기 함수는 인가를 지난다(#148, #205).** 노드·엣지는 `OntologyBuilder` 안에서 게이트를
지나고, 청크는 `load_chunks`/`load_chunks_incremental` 이 진입에서 직접
`write_gate.authorize` 를 부른다 — 청크 축만 배치 임베딩 때문에 두 writer 어느 쪽도
지나지 않고 스토어를 직접 부르기 때문이다(그 예외는 `tests/test_write_sink_inventory.py`
의 ALLOWED 에 선언돼 있다).

그래서 두 청크 로더는 등록부 스토어를 **키워드 전용 필수 인자 `sql`** 로 받는다. 저장소
밖 적재 도구의 이관 경로는 셋이다.

1. 구 호출(`sql` 없음)은 `TypeError` 로 **첫 호출 즉시, 아무것도 쓰기 전에** 죽는다.
   조용한 fail-open 대신 조용하지 않은 fail-closed 다.
2. 같은 프로세스에서 도는 도구는 등록부 `SQLStore` 를 `sql=` 로 넘기고 진입점에서
   `principal_scope(...)` 를 연다(노드·엣지 축이 이미 요구하던 조건과 같다).
3. 등록부를 들 수 없는 원격 도구는 서버측에서 인가가 도는 `pack_ingest_chunks` MCP
   도구가 경로다(`docs/ingestion-via-mcp-plan.md`). 미구현이다.

**쓰기 함수는 각자 `require_live_data()` 를 부른다.** 진입점에서 한 번 부르는 방식은
진입점을 안 거치고 이 함수들을 직접 호출하는 경로에서 통째로 빠진다(실측: 그런 호출
스크립트가 3종 있었다). 계약은 `tests/test_pack_load.py` 가 AST 로 건다.

**스토어 private `_conn` 속성 직접 접근은 0곳이다(r11 P1, #142 재리뷰).** 종전엔
`graph._conn`/`docs._conn` 을 직접 열어 sqlite 방언 SQL(`?` 위치 파라미터·`json_extract`·
`GLOB`)을 실행했다 — PG 스토어(`PGGraphStore`/`PgDocStore`)의 `_conn` 은 속성이 아니라
`@contextmanager` **메서드**라 이 모듈은 PG 모드에서 전멸했다. 지금은 두 스토어가 이미
노출하는 중립 훅(`_fetch_all`/`_fetch_one`/`_exec_write`(`:name` named 파라미터)·
`_dialect.json_get`/`_table(...)`)만 거친다 — sqlite/PG 어느 쪽에서도 이 모듈은 `_conn` 을
모른다. 재현: `tests/test_pack_load.py::TestNoRawConnAccess`(AST 스캔, vec 백엔드 판별용
`getattr(vec, "_conn", None)` 1곳만 명시 예외).

스토어 protocol(`opencrab/stores/_graph_protocol.py`)에는 여전히 삭제·카운트 API 가 없다 —
그 사실 자체는 이번 전환으로 안 바뀐다. protocol 승격은 4백엔드 전부 구현을 요구하므로
별건으로 다룬다.

**`sys.exit` 가 `incremental_finalize` 안에 있다**(증분 삭제 안전핀). 라이브러리
코드로서는 부적절하지만 이 커밋은 순수 이동이라 행동을 바꾸지 않는다. 예외로의 승격도 별건.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache, partial, wraps
from itertools import islice
from pathlib import Path
from time import monotonic, sleep
from typing import Any, NamedTuple, NoReturn
from weakref import WeakKeyDictionary

from opencrab.common.graph_identity import (
    GraphMigrationConflict,
    GraphPropertyCorruptionError,
    GraphPropertyValidationError,
    NodeIdentityConflict,
    prepare_node,
)
from opencrab.common.ids import time_ordered_id
from opencrab.common.json_walk import reject_nul, same_json
from opencrab.common.pack_tags import RETIRED_KEYS, strip_retired_keys
from opencrab.common.timefmt import utc_seconds
from opencrab.grammar.manifest import SPACES, space_for_node_type
from opencrab.grammar.validator import GrammarValidationError, validate_edge
from opencrab.locking import (
    LOCK_POLL_SECONDS,
    file_lock,
    held_write_lock_dir,
    lock_data_dir,
    write_lock_data_dir,
)
from opencrab.observability import db_errors
from opencrab.observability.error_origin import OperatorActionError
from opencrab.ontology.bm25 import _node_text
from opencrab.ontology.builder import (
    VECTOR_OF_SOURCE,
    OntologyBuilder,
    discard_failed_vector,
    load_write_failures,
    node_vector_metadata,
    store_write_succeeded,
    vector_hold,
)
from opencrab.pack import delete_journal, delete_rows
from opencrab.pack.delete_rows import ALL_ROWS
from opencrab.pack.jsonl_io import iter_jsonl, jsonl_sealed, numbered_lines, shard_paths
from opencrab.pack.live_data import require_live_data
from opencrab.pack.normalize import (
    FORMER_RELATION,
    RowError,
    dropped_node_space,
    edge_properties,
    resolve_chunk_space,
    resolve_edge,
    resolve_node_space_type,
    row_error,
    transform_chunk_meta,
    transform_node,
    unknown_chunk_space,
    with_chunk_space,
)
from opencrab.pack.ownership import assert_writable, get_pack, in_open_unit, record_pack_write
from opencrab.pack.ownership import same_pack_source as _same_pack_source
from opencrab.pack.ownership import source_owner as _source_owner
from opencrab.pack.prepared_write import PackReplacedError, WritePlan, planned_node, prepared_write
from opencrab.pack.schema import (
    EDGE_KEY_ALIASES,
    PackSchemaError,
    has_unknown_degree,
    unread_chunk_fields,
    unread_edge_fields,
)
from opencrab.pack.write_gate import (
    IdentityUnverifiableError,
    IdentityWriteRejectedError,
    authorize,
    authorize_delete,
)
from opencrab.stores import _prepared_embeddings as embeddings
from opencrab.stores._pg_data_dir import check_data_dir
from opencrab.stores._pg_uow import common_pg_uow
from opencrab.stores._single_file import is_single_file
from opencrab.stores._sql_dialect import SQLITE, SqlDialect, json_valid_expr
from opencrab.stores._vector_base import InvalidEmbeddingError, slot_owner
from opencrab.stores.sqlite_vec_store import pack_rows_from
from opencrab.versions.owned import is_reserved as is_reserved_id
from opencrab.versions.owned import version_owned_now

# 로거 이름은 `__name__` 이다. 이관 전에는 호출자 스크립트 파일명으로 고정돼 있었는데
# 그 이름에 의존하는 곳은 정의 자신뿐이었다(전수 grep 1건).
log = logging.getLogger(__name__)

# 청크 적재가 한 번에 임베딩하는 건수의 기본값. ``prepared_load``도 같은 묶음으로 준비한다.
CHUNK_BATCH = 256
# 엣지 적재가 그대로인 엣지를 한 번에 가려내는 행 수(#1078).
EDGE_BATCH = 256
_FINALIZE_BATCH = 256
_FINALIZE_SECONDS = 0.5
_FINALIZE_PAUSE = LOCK_POLL_SECONDS * 1.2
_FINALIZE_PROGRESS = 2_000


class ChunkTransactionUncertainError(RuntimeError):
    """청크 트랜잭션의 실패 상태를 확인하지 못했다."""


class LoaderWriteCleanupError(RuntimeError):
    """DB 결과를 확인했지만 쓰기 잠금 정리에 실패했다."""


class LoaderRollbackOnlyError(RuntimeError):
    """정상 본문 뒤 쓰기 단위가 rollback_only로 종료됐다."""


class _ChunkTransactionStartError(Exception):
    def __init__(self, original):
        self.original = original


class _LoaderWriteAbort(BaseException):
    """발생 경계의 중단을 행별 Exception 처리와 구분한다."""

    def __init__(self, original):
        self.original = original


def _loader_write_boundary(function):
    @wraps(function)
    def call(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except _LoaderWriteAbort as abort:
            raise abort.original
    return call


@contextlib.contextmanager
def _chunk_transaction(pg_uow, shared, sql=None):
    outcome = {}
    entered = False
    body_error = None
    try:
        if pg_uow is not None:
            manager = pg_uow.unit_of_work(outcome=outcome)
        elif sql is not None:
            from opencrab.stores.sql_store import shared_write_unit

            manager = shared_write_unit(sql, outcome=outcome, safe_log=True)
        else:
            manager = shared.unit_of_work(outcome=outcome, safe_log=True)
        with manager:
            entered = True
            try:
                yield outcome
            except BaseException as exc:
                body_error = exc
                raise
    except BaseException as exc:
        if pg_uow is not None:
            if not isinstance(exc, Exception):
                raise
            if not entered:
                raise _ChunkTransactionStartError(exc) from exc
            if outcome.get("state") != "rolled_back":
                raise ChunkTransactionUncertainError("chunk transaction outcome is not confirmed") from exc
            raise
        state = outcome.get("state")
        cleanup = outcome.get("cleanup_error")
        unit_error = outcome.get("unit_error")
        if state == "committed" and unit_error is not None and not isinstance(unit_error, Exception):
            if cleanup is not None:
                log.error("쓰기 취소 뒤 잠금 정리 실패: state=%s", state)
            raise _LoaderWriteAbort(unit_error) from exc
        if not entered:
            if cleanup is not None:
                log.error("쓰기 시작 실패 뒤 잠금 정리 실패")
            raise _LoaderWriteAbort(outcome.get("unit_error", exc)) from exc
        if state not in {"committed", "rolled_back"}:
            error = ChunkTransactionUncertainError("chunk transaction outcome is not confirmed")
        elif outcome.get("rollback_only") and body_error is None:
            error = LoaderRollbackOnlyError("loader write unit is rollback-only")
        elif cleanup is not None:
            error = LoaderWriteCleanupError(f"loader write cleanup failed; state={state}")
        else:
            raise
        error.outcome = outcome.copy()
        error.body_error = outcome.get("body_error", body_error)
        error.rollback_error = outcome.get("rollback_error")
        error.cleanup_error = cleanup
        raise _LoaderWriteAbort(error) from exc


def _loader_shared_entry(sql, principal, pack_name, *, docs, graph=None, vec=None,
                         node_indexes=False, incremental=False):
    pg_uow = getattr(sql, "_pg_uow", None)
    if pg_uow is not None and pg_uow.active:
        # 호출자가 연 단위다. 문서를 먼저 지우고 그래프 잠금을 나중에 잡지 않게 여기서 순서대로 잡는다(#504).
        pg_uow.lock_pack(pack_name, graph=graph)
    stores = [docs, sql]
    if graph is not None:
        stores.append(graph)
    if vec is not None:
        stores.append(vec)
    if not is_single_file(*stores):
        return None, None
    shared = sql.shared_file
    if shared.in_unit_of_work or shared.connection().in_transaction:
        raise RuntimeError("chunk loader cannot run inside a shared unit of work or raw transaction")
    if vec is None or not vec.available:
        raise RuntimeError("single SQLite loader requires an available vector store")
    if incremental:
        if any(not callable(getattr(docs, name, None)) for name in
               ("read_source_state_exact", "rewrite_source_metadata")):
            raise RuntimeError("doc store lacks source-state rewrite boundary")
    if (node_indexes or incremental) and callable(getattr(vec, "update_metadata", None)):
        raise RuntimeError("metadata updater cannot join a shared transaction")
    incarnation = shared.pack_incarnation(pack_name)
    if incarnation is None:
        raise RuntimeError("single SQLite loader requires the supported deletion journal schema")
    with _loader_write_unit(shared, sql, principal, pack_name, incarnation,
                            docs=docs, graph=graph, vec=vec, node_indexes=node_indexes):
        shared.connection().execute("UPDATE main.packs SET incarnation=incarnation WHERE 0")
    return shared, incarnation


@contextlib.contextmanager
def _loader_write_unit(shared, sql, principal, pack_name, incarnation, *,
                       docs, graph=None, vec=None, node_indexes=False, pg_uow=None):
    if shared is None and pg_uow is None:
        yield
        return
    try:
        with _chunk_transaction(pg_uow, shared, sql) as outcome:
            locked_at = outcome.pop("lock_acquired_at", None)
            if pg_uow is not None:
                # 청크도 소유 확인 뒤 다른 팩이 같은 id에 노드를 쓰지 못하게 한다.
                from opencrab.stores.pg_graph_store import PGGraphStore

                pg_uow.lock_pack(pack_name, graph=graph if graph is not None else PGGraphStore)
            if shared is not None:
                shared.require_write_layout(node_indexes=node_indexes, docs=docs, graph=graph, vec=vec)
                shared.validate_pack_writes({pack_name: incarnation})
                shared._uow.requested_pack = pack_name
                authorize(sql, principal, pack_name)
            yield locked_at
    except _ChunkTransactionStartError as exc:
        if pg_uow is not None:
            raise _LoaderWriteAbort(exc.original) from exc
        raise
    except ChunkTransactionUncertainError as exc:
        if pg_uow is not None:
            raise _LoaderWriteAbort(exc) from exc
        raise


def _time_after(earlier: datetime | None) -> datetime | None:
    """감사 행의 시각. 시계가 뒤로 가도 ``earlier``보다 늦다. None이면 저장소가 지금을 쓴다(#1435)."""
    return None if earlier is None else max(datetime.now(UTC), earlier + timedelta(microseconds=1))


def _audit_load(docs, principal, pack_name, step, after: datetime | None = None, **start: Any) -> Callable[..., None]:
    """적재 함수 호출의 시작을 감사 기록에 한 줄 남기고, 끝을 남기는 함수를 준다(#1197).

    두 줄은 ``details.load_id``가 같다. 예외나 강제 종료로 끊긴 호출은 시작한 줄만 남는다. 기록하지 못해도 적재의
    결과를 바꾸지 않고 경고만 남긴다. 호출자가 연 쓰기 단위 안이면 그 단위와 함께 남거나 사라진다.
    ``after``는 이 두 줄보다 앞서야 하는 기록의 시각이다. ``start``는 시작한 줄에만 더한다. 삭제 상한의 분모
    ``bases``가 든 시작을 기록하지 못하면 예외를 낸다. 다음 적재가 잘못된 분모로 지우지 않게 첫 쓰기 앞에서 멈춘다(#1446).
    """
    load_id = time_ordered_id()

    def record(event, **counts):
        if not getattr(docs, "available", False):
            return
        try:
            docs.log_event(event, subject_id=principal.user_id,
                           details={"pack_id": pack_name, "step": step, "load_id": load_id, **counts},
                           timestamp=_time_after(after))
        except Exception as exc:  # noqa: BLE001 -- 감사 행의 실패는 적재의 실패가 아니다(#375)
            log.warning("적재 감사 기록 유실(%s) step=%s event=%s reason=audit_write_failed error=%s",
                        pack_name, step, event, db_errors.safe_error_text(exc))
            if "bases" in counts:
                raise

    record("pack_load_start", **start)
    return partial(record, "pack_load_end")


def _audit_incremental(docs, principal, pack_name, step, pack_row, append_only: bool,
                       live: dict[str, dict]) -> Callable[..., None]:
    """증분 단계의 시작에 삭제 상한의 분모를 남긴다. 마감 전에 끊겨도 다음 적재가 그 수로 센다(#1446).

    ``live``는 축마다 id가 키인 라이브 행이다. 마감처럼 판본 소유 id를 빼고 센다. 비어 있는 축은 지킬 행이 없으므로
    남기지 않는다. 0을 남기면 끊긴 처음 적재를 고쳐 다시 돌릴 때 한 행만 빠져도 멈춘다.
    """
    if append_only:
        return _audit_load(docs, principal, pack_name, step)
    owned = version_owned_ids(docs, pack_name)
    owned_ids = owned["nodes"] | owned["sources"]
    now = {axis: len(rows) - sum(key in rows for key in owned_ids) for axis, rows in live.items()}
    created_at = utc_seconds(pack_row["created_at"])
    bases, last = _delete_bases(docs, pack_name, created_at, {axis: count for axis, count in now.items() if count})
    return _audit_load(docs, principal, pack_name, step, last, pack_created_at=created_at, bases=bases)


def _other_owner_map(graph, docs, keys, pack_name) -> tuple[dict[str, set[str]], dict[tuple[str, str], str]]:
    """노드 ``keys``((space, node_id))에 닿는 엣지와 그 노드 문서 가운데 다른 팩이 소유한 것(#504).

    첫 값은 노드 id마다 엣지의 소유 팩이고 둘째 값은 노드 문서마다 소유 팩이다. ``docs``가 None이면 엣지만
    본다. 지우기 전에 부른다.
    """
    edges: dict[str, set[str]] = {}
    twins: dict[tuple[str, str], str] = {}
    keys = set(keys)

    def other(owner):
        return isinstance(owner, str) and owner and owner != pack_name

    for batch in _batched(sorted({node_id for _space, node_id in keys}), 250):
        members = set(batch)
        froms, from_params = _in_names("fid", batch)
        tos, to_params = _in_names("tid", batch)
        owner = graph._dialect.json_get_safe("properties", "pack_id")
        for row in graph._fetch_all(
            f"SELECT DISTINCT from_id, to_id, {owner} FROM {graph._table('graph_edges')} "
            f"WHERE (from_id IN ({froms}) OR to_id IN ({tos})) AND {owner} <> :pack",
            {**from_params, **to_params, "pack": pack_name}):
            if other(row[2]):
                for node_id in {row[0], row[1]} & members:
                    edges.setdefault(node_id, set()).add(row[2])
        if docs is None:
            continue
        # 기본 키가 (space, node_id)이므로 공간을 함께 준다. id만 주면 표 전체를 읽는다.
        names, params = _in_names("nid", batch)
        spaces, space_params = _in_names("spc", sorted({space for space, node_id in keys if node_id in members}))
        owner = docs._dialect.json_get_safe("properties", "pack_id")
        for row in docs._fetch_all(
            f"SELECT space, node_id, {owner} AS owner FROM {docs._table('doc_nodes')} "
            f"WHERE space IN ({spaces}) AND node_id IN ({names}) AND {owner} <> :pack",
            {**params, **space_params, "pack": pack_name}):
            key = (docs._row_get(row, "space"), docs._row_get(row, "node_id"))
            if key in keys and other(docs._row_get(row, "owner")):
                twins[key] = docs._row_get(row, "owner")
    return edges, twins


def _other_owners(graph, docs, keys, pack_name) -> list[str]:
    """노드 ``keys``를 한 트랜잭션에서 지울 때 행을 잃는 다른 팩(#504)."""
    edges, twins = _other_owner_map(graph, docs, keys, pack_name)
    return sorted(set(twins.values()).union(*edges.values()))


def _pack_rows(sql, pack_ids) -> list[dict[str, Any]]:
    """등록된 팩의 등록부 행. 지우기 전에 읽어, 그사이 다시 만든 팩에 시각을 남기지 않게 한다(#504)."""
    return [row for pack_id in sorted(pack_ids) if (row := get_pack(sql, pack_id)) is not None]


def _read_for_times(sql, read, otherwise):
    """다른 팩의 시각에만 쓰는 읽기. 열린 단위 밖에서 실패하면 경고만 남기고 삭제는 그대로 한다(#504)."""
    if in_open_unit(sql):
        return read()
    try:
        return read()
    except Exception as exc:  # noqa: BLE001 -- 시각을 남기지 못해도 삭제를 막지 않는다
        log.warning("다른 팩의 변경 시각을 남기지 못한다: %s", type(exc).__name__)
        return otherwise


def _delete_graph_node(graph, sql, pack_row, node_type, node_id, *, record_owner=True) -> bool:
    """노드와 닿는 엣지를 지운다. 묶음 삭제에서는 호출자가 요청 팩의 시각을 남긴다(#504)."""
    others = _read_for_times(sql, lambda: _pack_rows(
        sql, _other_owners(graph, None, {(None, node_id)}, pack_row["pack_id"])), [])
    deleted = graph.delete_node(node_type, node_id)
    if deleted:
        if record_owner:
            record_pack_write(sql, pack_row["pack_id"], ingested=False, row=pack_row)
        for row in others:
            record_pack_write(sql, row["pack_id"], ingested=False, row=row)
    return deleted


def _start_incarnation(builder, principal, pack_name) -> dict[str, str]:
    """적재 호출이 시작할 때의 팩 세대. 행마다 부르는 빌더에 그대로 넘길 인자로 준다(#732).

    빌더는 인자가 없으면 행마다 세대를 새로 읽는다. 그러면 도중에 지워지고 같은 이름으로 다시 만들어진 팩에
    남은 행이 들어간다. 인가와 세대는 한 스냅숏에서 읽는다. 등록되지 않은 팩과 남의 비공개 팩은 같은
    ``PackNotFoundError``로 끝난다. 호출자가 연 쓰기 단위 안이면 그 연결로 읽는다. 단일 SQLite가 아니거나
    삭제 저널 표가 없는 파일이면 세대가 없으므로 빈 인자를 준다.
    """
    stores = [builder._graph, builder._docs, builder._sql]
    if not is_single_file(*stores):
        return {}
    shared = builder._sql.shared_file
    view = contextlib.nullcontext() if shared.in_unit_of_work else shared.read_transaction()
    with view as snapshot:
        authorize(builder._sql, principal, pack_name, snapshot=snapshot)
        incarnation = shared.pack_incarnation(pack_name, snapshot=snapshot)
    return {} if incarnation is None else {"_expected_pack_incarnation": incarnation}


class NodeIncrementalResult(tuple):
    """Keep the seven-value node loader contract and expose error classes.

    ``repeated_same``와 ``repeated_other``는 앞에 나온 id를 되풀이해 쓰지 않은 행의 수다(#1168). 내용이 다른 행은
    ``ingest_err``에도 센다."""

    def __new__(
        cls,
        values,
        *,
        ingest_err: int | None = None,
        cleanup_err: int | None = None,
        repeated_same: int = 0,
        repeated_other: int = 0,
    ):
        values = tuple(values)
        if len(values) != 7:
            raise ValueError("NodeIncrementalResult requires seven values")
        result = super().__new__(cls, values)
        result.ingest_err = values[4] if ingest_err is None else ingest_err
        result.cleanup_err = 0 if cleanup_err is None else cleanup_err
        result.repeated_same = repeated_same
        result.repeated_other = repeated_other
        return result

# 증분 비교의 키 제외는 두 질문으로 판정한다.
#
#   Q1. 파일 쪽 props 가 이 키를 정당한 값으로 실어 올 수 있는가?
#   Q2. 값이 다를 때 재기록(add_node 호출)이 일어나야 하는가?
#
# Q1=No 인 키(라이브 쪽에만 있다)는 **라이브 쪽에서만** 빼면 된다. 파일
# 쪽 props 에는 애초에 그 키가 없으므로 양쪽 다 "키 없음"으로 일치한다.
# Q1=Yes 인 키(양쪽에 다 나타날 수 있다)는 **양쪽에서 같이** 빼야 한다.
# 한쪽에서만 걸러내면 그 쪽에서만 키가 사라져 나머지 값이 전부 같아도
# 딕셔너리 비교가 깨진다. #358 의 근본원인이 이것이다(space, 아래 참고).
#
# ── id : Q1=Yes(중첩 properties.id 로), Q2=No(#379 이전) ──
# `absorb_legacy_top_level`(opencrab/pack/schema.py) 은 최상위 stray 키만
# NODE_STRUCT_KEYS 기준으로 거른다 — 중첩 `properties.id` 는 그대로 남는다.
# #379 이전에는 파일 쪽 필터가 "id" 를 빼지 않아, 중첩 id 를 실은 파일
# 행은 값이 일치하든 불일치하든 항상 이 키 하나 때문에 라이브 쪽(항상
# "id" 없음)과 키 집합이 달라 매번 chg 로 떨어졌다. 그래서 값이 다른
# 중첩 id 가 same 으로 잘못 통과하는 사례는 없었다. 다만 값이 일치하는
# 중첩 id 도 구분 없이 매번 chg 로 재기록됐다(비용 문제, 오판 문제가
# 아니다). #379 부터는 비교 직전에 `graph_identity.prepare_node` 를 원본
# props 에 통과시킨다. `normalize_node_properties` 는 이 비교 지점이
# 정규화한 `props` 에 `id` 를 node_id 로 **항상** 채워 넣으므로(원본
# 파일에 중첩 id 가 전혀 없던 행도 포함해서), 이 주입을 라이브 쪽에서만
# 빼면 이제는 모든 행이(중첩 id 유무와 무관하게) 파일 쪽에만 이 키가
# 구조적으로 남아 매번 chg 로 어긋난다. 그래서 이제는 양쪽에서 같이
# 뺀다(아래 `FILE_NODE_IGNORED_KEYS`).
#
# ── space : Q1=Yes(중첩 properties.space 로, #125, #358), Q2=No ──
# 라이브 쪽 값은 `graph_identity.normalize_space` 가 항상 노드의 공간으로 적어 신뢰할 수
# 있는 단일 진실이다(실측: LocalGraphStore/PGGraphStore 원시 properties 컬럼에
# `space` 키가 항상 존재, 2026-09-14). 파일의 다른 값은 `transform_node` 가 뺀다(#1169).
# 재기록으로 바꿀 이유가 없다. 레거시 생산자가 실제로 중첩 `properties.space` 를 실어 보낸
# 사례가 있으므로(#125, #358 원 보고) 양쪽에서 같이 뺀다.
#
# `_merge_space`(opencrab/stores/_graph_common.py) 의 docstring 은 "SQL 백엔드는
# id 만 주입하고 space 는 호출자가 넣었을 때만 properties 에 실린다"고 적는데,
# 이는 `normalize_space` 도입 이전 서술로 보이며 위 실측과 어긋난다 — #372 로 그
# 어긋남을 추적한다(이 파일의 수정 범위 밖).
#
# ── owner_id : Q1 이론상 Yes, 이 PR 은 Q1=No 로 취급(범위 좁힘) ──
# `absorb_legacy_top_level` 이 거르는 `NODE_STRUCT_KEYS` 목록에 owner_id 가
# 없으므로 파일이 최상위나 중첩 properties 로 owner_id 를 실으면 이론적으로
# space 와 같은 형태의 대칭 결함이 재현될 수 있다. 그런데 실측(전체 grammar·
# schema 정의, 2026-09-14): 어떤 노드 타입도 owner_id 를 스키마 필드로
# 선언하지 않는다. `write_gate.py` 의 `NODE_STAMPED = ("pack_id", "owner_id")`
# 가 유일한 실체이고, 실제로 owner_id 를 싣는 파일 행은 없다(순수 시스템
# 스탬프 값). #358 이 보고한 증상은 space 만이며, owner_id 를 실은 파일이
# 실 데이터에 없으므로 이 PR 은 owner_id 를 **라이브 쪽에서만** 뺀다(#148
# 이래 동작, main 과 동일). principal 교체 시의 재스탬프(값이 다를 때 Q2=Yes
# 로 재기록을 강제하는 것)는 #358 의 space 버그와 무관한 별개 개선이고,
# 그 재스탬프 로직 자체가 리뷰 4 회 연속으로 결함을 낸 축이었다. 별도
# 이슈로 리드에 접수했다(이 파일의 수정 범위 밖).
#
# ── pack (RETIRED_KEYS) : Q1≈No, Q2=No ──
# `apply_pack_tag`(opencrab/common/pack_tags.py) 가 파일 쪽 원시 pack 값을
# 항상 버리고 pack_id 로 대체하므로 파일 쪽 props 에 남을 경로가 없다.
# `canonicalize_pack_alias` 와 `pack_provenance.py` 의 마이그레이션 코드가
# 이 키의 존재를 별칭 검증·정리 목적으로 읽지만, 그 경로는 증분 same/chg
# 비교와 무관하다 — 이 비교가 값을 다르게 봐서 재기록해야 할 소비자는
# 없다. 빼지 않으면 그 키를 가진 라이브 행이 매 증분 전량 chg 로 잡힌다.
# 라이브 쪽에서만 뺀다.
#
# 새 키를 추가할 때는 위 두 질문부터 답하고, Q1=Yes 면 space 처럼 양쪽에서
# 같이 빼라.
# 저장된 노드(그래프 행과 문서 행)의 properties 에서 뺄 키. 라이브 쪽 same 판정과
# 문서 지문이 이 집합을 쓴다.
STORED_NODE_IGNORED_KEYS = frozenset({"id", "space", "owner_id"}) | RETIRED_KEYS

# 파일 쪽에서만 추가로 빼는 키(#358, #379). Q1=Yes 라서 양쪽 다 빼야 하는
# space/id 를 담는다. `owner_id` 는 넣지 않는다. `prepare_node` 가 값을
# 손대지 않아 대칭화가 강제되지 않고, 위 owner_id 주석대로 파일이 owner_id
# 를 실으면 값과 무관하게 항상 chg 로 재기록돼야 한다(#378). RETIRED_KEYS 는
# 위 설명대로 파일 쪽에 실릴 경로가 없어 넣어도 동작에 차이가 없지만,
# `STORED_NODE_IGNORED_KEYS` 와 구성을 맞추려고 남겨 둔다.
FILE_NODE_IGNORED_KEYS = frozenset({"space", "id"}) | RETIRED_KEYS


# ── 방언 중립 SQL 빌더(r11 P1, #142 재리뷰) ─────────────────────────────
#
# 이 절 전체가 `_conn` 직접 접근·sqlite 전용 SQL 을 걷어내고 두 스토어가 이미
# 노출하는 중립 훅(`_fetch_all`/`_fetch_one`/`_exec_write`(`:name`)·
# `_dialect.json_get`/`_table`)으로 전환하는 자리다. `ANCHOR_SQL`/`COUNT_SQL`/
# `COUNT_SQL_ARGC` 는 **레거시 export** 로 남는다(호출자 호환) — 지금은
# `build_anchor_sql(SQLITE)`/`build_count_sql(SQLITE)` 산출물에서 기계 파생된다.


def _json_string_present(dialect: SqlDialect, col: str, key: str) -> str:
    """`col->key` 가 **JSON 문자열 타입으로 존재하는가**(값 비교 없음).

    `_json_str_eq`와 팩 진단이 이 판정을 쓴다.
    """
    # issue #415: CASE-guard the SQLite branch so a syntactically malformed
    # `col` value folds to falsy (0) instead of raising -- json_type() itself
    # throws before this ever reaches the WHERE-clause AND. Signature is
    # unchanged (#377 조율 경계 유지).
    if dialect.name == "sqlite":
        return f"(CASE WHEN {json_valid_expr(col)} THEN json_type({col}, '$.{key}') = 'text' ELSE 0 END)"
    return f"jsonb_typeof({col}->'{key}') = 'string'"


def _json_str_eq(dialect: SqlDialect, col: str, key: str, param: str) -> str:
    """JSON 필드의 **문자열 스칼라 전용** 등가 비교 — `col->key == :param`.

    바닥 `json_extract`/`->>` 등가는 타입을 안 가린다(JSON 정수·불리언·복합값도
    텍스트로 변환돼 매치될 수 있다). `pack_id`/`source` 는 실측상 전량 문자열이라
    (전 팩 대사, v6 검수에서 갈리는 사례가 없었다) 문자열 전용으로 좁혀도 행 집합이
    바뀌지 않는다. sqlite `json_type=... AND json_extract=...` / PG
    `jsonb_typeof=... AND ->>=...` — 두 형 모두 "이 키가 JSON 문자열이고 그 값이
    param 과 같다"만 참으로 본다. 비문자열 `pack_id`(정의된 비지원, docstring)는
    이 술어 아래서는 항상 거짓이다.
    """
    present = _json_string_present(dialect, col, key)
    if dialect.name == "sqlite":
        return f"{present} AND json_extract({col}, '$.{key}') = :{param}"
    return f"{present} AND {col}->>'{key}' = :{param}"


def _doc_owner_pred(dialect: SqlDialect) -> str:
    """`doc_sources`(청크) 소유 판정 정본(r13, #142 재리뷰) — 3자리(대사 카운트·
    `delete_pack`·`live_pack_state`) 공용 단일 헬퍼. `pack_id` 가 소유 정본이고
    `source` 는 `pack_id` 가 없을 때만 폴백으로 본다:

        ({pack_id 문자열 매치}) OR ({pack_id 없음} AND {source 문자열 매치})

    **종전엔 무조건 OR**(`pack_id == :pack OR source == :pack`)였다 — 혼합
    태그 문서(`pack_id="B", source="A"`, mcp `_ingest_into_pack` 이 caller
    metadata 의 `source` 를 보존한 채 `pack_id` 를 독립 설정할 때 생긴다)가
    A 쪽 대사·삭제·증분 분류 세 자리 모두에서 A 소유로 오포섭됐다 — A 를
    `delete_pack` 하면 실제로는 B 소유인 문서가 함께, 영구히 지워졌다.
    노드/엣지 축은 같은 클래스를 이미 `pack_id` 단일 소유 키로 좁혀 고쳤다
    (:295 `_json_str_eq` 근거 주석·:495 회수 술어) — docs 축만 넓은 OR 로
    남아 있었다.

    **"pack_id 없음" 판정은 그래프 축 소유 판정(`_SqlGraphStoreBase._pack_where`)
    과 같은 정본을 재사용한다**: `SqlDialect.json_truthy_text` 는 부재·JSON
    null 뿐 아니라 `""`/`false`/`0` 도 "없음"으로 본다(이슈 #62 cluster 5).
    그 값들을 가진 레거시 문서(`pack_id` 가 존재하되 falsy)는 여전히 `source`
    폴백으로 잡힌다(현행 소유 보존) — `COALESCE(json_type,...)='null'` 류의
    안은 `pack_id: ""` 행을 폴백에서 빠뜨려 고아로 만들므로 쓰지 않는다.

    **`pack_id` 존재·non-falsy 비문자열**(정수·불리언·object·array 등 — 현재
    라이브 데이터에는 없다, 2026-08-05 실측 전량 문자열/부재. 단 apps/api 가
    caller metadata 를 검증 없이 그대로 저장하므로 도달 자체가 불가능하지는
    않다)은 문자열 매치도 폴백도 불발해 비소유로 본다 — r11 의 "문자열
    전용은 정의된 비지원"(`_json_str_eq` docstring) 정책과 일관된 선택이다.

    반환은 바깥 괄호로 감싼다 — 호출부가 나중에 `AND {pred}` 로 결합해도
    OR 우선순위가 안 깨진다.
    """
    pack_match = _json_str_eq(dialect, "metadata", "pack_id", "pack")
    source_match = _json_str_eq(dialect, "metadata", "source", "pack")
    pack_absent = f"{dialect.json_truthy_text('metadata', 'pack_id')} IS NULL"
    return f"(({pack_match}) OR ({pack_absent} AND ({source_match})))"


def _in_names(prefix: str, seq: list[str]) -> tuple[str, dict[str, str]]:
    """`IN (...)` 목록을 named 플레이스홀더로 전개 — `_sql_graph_base.py:717-723`
    의 `_SqlGraphStoreBase._in_placeholders`(스토어 정적 메서드)와 같은 형태다.
    그 메서드는 스토어 인스턴스에 묶여 있어 load.py(호출자)에서 직접 재사용할
    수 없다 — 이 지역 사본이 세 번째 사본으로 또 갈리지 않도록 출처를 여기 적는다.

    빈 `seq` 는 `("", {})` 를 낸다 — 현재 호출 지점은 전부 `_batched(...)` 를 거쳐
    도달하므로(`_batched([])` 는 배치를 하나도 안 낸다) 실행 시 이 분기에 닿지
    않지만, PG 는 `IN ()` 을 문법 오류로 거부하므로(sqlite 도 마찬가지) 방어적으로
    조기 반환한다.
    """
    if not seq:
        return "", {}
    names = [f"{prefix}{i}" for i in range(len(seq))]
    return ", ".join(f":{n}" for n in names), dict(zip(names, seq, strict=True))


def build_anchor_sql(dialect: SqlDialect) -> str:
    """앵커 노드 판정(F4-a) SQL — **양성 술어**(호출부가 필요시 `AND NOT (...)` 로
    감싼다. `_is_anchor_node` 의 SQL 쪽 정본, 두 방언에서 같은 판정을 낸다.

    `dataset:` 프리픽스 노드나 title-backfill 이 만든 노드는 graph 트윈이 없거나
    있어도 삭제 후보에서 빼야 한다 — 이 판정을 Python 술어(`_is_anchor_node`)와
    SQL WHERE 조각에서 각자 구현하면 갈린다.

    대소문자 함정: sqlite `LIKE` 는 ASCII 대소문자를 무시해서 `DATASET:x` 도
    앵커로 잡는데 Python `str.startswith` 는 그 행을 안 잡는다 — 그러면 graph
    축과 doc 축이 서로 다른 노드를 앵커로 본다. sqlite 는 `GLOB`(대소문자 구분)
    을 쓴다. PG 의 `LIKE` 는 (sqlite 와 달리) 기본이 대소문자 구분이라 그대로
    Python 쪽과 일치한다(v6 검수 실증: `text()` 바인드 오인 없음·이스케이프 정확).
    """
    # issue #415: json_get_safe -- one syntactically malformed properties row
    # must not crash this whole anchor-node scan.
    created_by = dialect.json_get_safe("properties", "created_by")
    prefix_pred = "node_id GLOB 'dataset:*'" if dialect.name == "sqlite" else "node_id LIKE 'dataset:%'"
    return f"({prefix_pred} OR COALESCE({created_by},'') = 'title-backfill')"


def build_count_sql(
    dialect: SqlDialect, *,
    graph_table: Callable[[str], str] | None = None,
    doc_table: Callable[[str], str] | None = None,
) -> dict[str, str]:
    """4축 대사 카운트 SQL(named 플레이스홀더, 문자열 전용 스칼라 정책) —
    `pack_live_counts()` 의 정본. `graph_table`/`doc_table` 은 축별 테이블명
    리졸버(기본 bare = 현행과 동일한 테이블명 — PG 는 `store._table` 을 넘겨
    스키마 프리픽스를 받는다).

    파라미터 이름은 **의도적으로 재사용**한다(`:pack` 이 한 쿼리 안에 여러 번
    나올 수 있다) — sqlite3 named 스타일도 SQLAlchemy `text()` 도 같은 이름의
    반복 바인드를 지원하므로 호출자는 `{"pack": pack_name}` 하나만 넘기면 된다.
    """
    gt = graph_table or (lambda n: n)
    dt = doc_table or (lambda n: n)
    node_pred = _json_str_eq(dialect, "properties", "pack_id", "pack")
    edge_pred = _json_str_eq(dialect, "properties", "pack_id", "pack")
    # docs 는 **두 형태**로 태그돼 있다(pack_id·source) — 한쪽만 세면 조용히
    # 적게 나온다(실측: 5벌 사본 중 하나가 이 함정에 걸렸다, 2026-08-11).
    # 소유 우선순위: `pack_id` 가 정본, `source` 는 `pack_id` 가 없을 때만
    # 폴백이다(무조건 OR 이면 혼합 태그 문서가 남의 팩에 오계수된다, r13
    # #142 재리뷰) — `_doc_owner_pred` 참고.
    doc_pred = _doc_owner_pred(dialect)
    return {
        "nodes": f"SELECT COUNT(*) AS n FROM {gt('graph_nodes')} WHERE {node_pred}",
        "edges": f"SELECT COUNT(*) AS n FROM {gt('graph_edges')} WHERE {edge_pred}",
        "docs": f"SELECT COUNT(*) AS n FROM {dt('doc_sources')} WHERE {doc_pred}",
    }


def _as_json_dict(value) -> dict:
    """JSON 컬럼 값 정규화(그래프/문서 축 공용). sqlite 는 TEXT 로, PG(jsonb) 는
    드라이버가 이미 dict 로 디코드해 돌려준다 — 이 함수 하나가 양쪽을 받는다.
    `None` 은 빈 dict(컬럼 기본값 `'{}'` 과 같은 의미)."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes, bytearray)):
        return json.loads(value)
    return dict(value)


#  `(?<!:)` — 앞 문자가 `:` 가 아니어야 매치. PG `expr::numeric` 캐스트의
# 두 번째 `:` 를 named 토큰으로 오인하지 않는다(r13 #142 재리뷰): 이 패턴
# 없이는 `::numeric` 이 `:numeric` 을 named 파라미터로 잡아 `?` 로 치환하고,
# 그러면 `_named_to_qmark` 가 실제로 존재하지 않는 PG 캐스트 파라미터를
# 만들어 파생 SQL 이 깨진다. `json_truthy_text` 의 PG 산출물(숫자 분기)이
# `(col->'key')::numeric` 을 쓰므로 이 지뢰가 처음으로 실사거리에 들어왔다.
_NAMED_TOKEN_RE = re.compile(r"(?<!:):[A-Za-z_]\w*")


def _assert_no_named_token_in_string_literals(sql: str) -> None:
    """`:name` 토큰이 SQL 문자열 리터럴(작은따옴표 구간) 안에 있으면 아래
    named→qmark 위치 전개가 리터럴 내용을 오염시킨다 — 그런 리터럴이 없는지
    정적으로 확인한다(게이트 ⑨). 이 모듈이 생성하는 SQL 은 이스케이프된
    작은따옴표를 쓰지 않으므로 단순 홀짝 분리로 충분하다.
    """
    parts = sql.split("'")
    literals = parts[1::2]  # 홀수 인덱스가 따옴표로 감싸인 구간
    for lit in literals:
        assert not _NAMED_TOKEN_RE.search(lit), (
            f"SQL 리터럴 안에 named 토큰이 있다 — named→qmark 전개가 리터럴을 깬다: {lit!r}")


def _named_to_qmark(sql: str) -> tuple[str, int]:
    """named(`:name`) 플레이스홀더를 qmark(`?`) 위치 파라미터로 전개 — 레거시
    `COUNT_SQL` export 의 파생 규칙. ARGC 는 치환된 토큰 출현 수(같은 이름이
    반복돼도 각 출현이 위치 파라미터 하나다)."""
    _assert_no_named_token_in_string_literals(sql)
    argc = 0

    def _sub(_m: re.Match) -> str:
        nonlocal argc
        argc += 1
        return "?"

    return _NAMED_TOKEN_RE.sub(_sub, sql), argc


# ── 앵커 SQL — sqlite 방언 산출물이 레거시 export다(과거 리터럴과 공백만 다르다:
# `_dialect.json_get` 이 쉼표 뒤 공백을 낸다 — 의미는 동일, gate ④가 공백
# 정규화로 확인한다).
ANCHOR_SQL = build_anchor_sql(SQLITE)


def _is_anchor_node(node_id: str, props: dict) -> bool:
    """앵커 노드 판정의 Python 쪽 정본. `ANCHOR_SQL` 과 같은 조건을 낸다.

    `live_nodes` 같은 특정 dict 를 안에서 조회하지 않는다 — 호출자가 props 를
    직접 넘긴다. 예전 구현은 `incremental_finalize` 지역 함수가 `live_nodes`
    를 닫혀서 참조했는데, `live_nodes` 밖 node_id(예: doc_nodes 에만 있는 앵커)
    는 조회하면 빈 dict 를 받아 앵커가 앵커로 안 잡혔다.
    """
    if node_id.startswith("dataset:"):
        return True
    return props.get("created_by") == "title-backfill"


def _batched(seq: list, size: int = 500):
    """SQLite 파라미터 상한(기본 999) 회피용 배치 분할."""
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


# 4축 대사 쿼리 **레거시 qmark export**. `pack_live_counts()` 자신은 이제
# `build_count_sql()` 의 named-플레이스홀더 산출물을 `_fetch_one` 으로 실행한다
# (아래 정의) — 이 딕셔너리는 스토어 객체 없이 raw sqlite3 로 세는 호출자용
# 하위호환이다(그런 호출자는 `sqlite3.connect(..., mode=ro)` 로 파일을 직접 열어
# 스토어 훅을 못 쓴다). `build_count_sql(SQLITE)` 산출물에서 named→qmark 로
# **기계 파생**한다 — 손으로 두 벌을 유지하지 않는다(과거 5벌 사본 중 하나가
# `$.source` 절을 빠뜨려 그 형태로 태그된 행을 통째로 못 셌다, 2026-08-11 적대
# 검증). 행 집합은 `build_count_sql` 과 동일(문자열 전용 스칼라 정책은 양쪽 다
# 적용) — 리터럴 텍스트는 과거 손으로 쓴 버전과 다르다(정상, 파생 규칙 산출물).
_COUNT_SQL_NAMED = build_count_sql(SQLITE)
COUNT_SQL: dict[str, str] = {}
COUNT_SQL_ARGC: dict[str, int] = {}
for _axis, _sql in _COUNT_SQL_NAMED.items():
    COUNT_SQL[_axis], COUNT_SQL_ARGC[_axis] = _named_to_qmark(_sql)
del _axis, _sql, _COUNT_SQL_NAMED


def _vec_shape(vec):
    """벡터 스토어 객체가 **어떤 백엔드 모양을 갖고 있는가** — `available` 을 보지 않는다.

    반환은 `_vec_backend()` 와 같은 3튜플이되, `available=False` 인 객체도 모양이
    있으면 `None` 이 아닌 kind 를 돌려준다. `_vec_backend()` 의 `available` 게이트를
    그대로 두면 "벡터 스토어를 아예 안 준 경우"(`_NoVec` — `_conn`/`_engine`
    어느 것도 없다, 구조적 미지원)와 "벡터 스토어는 있는데 연결·초기화가
    실패한 경우"(모양은 있는데 `available=False`, 재시도하면 나을 수 있다)가 똑같이
    `(None, None, None)` 로 뭉개진다(#327 로컬 지적 4). `delete_pack` 의 재개 저널이
    이 둘을 구분해야 하므로, 모양 판별만 하는 이 함수를 게이트 앞에 따로 둔다.
    """
    # 존재 여부(hasattr)로만 모양을 정한다 — 값(`is not None`)으로 재기 시작하면
    # "모양은 있는데 지금 값이 비어 있다"(연결 실패로 `_engine=None`이 된
    # `PgVectorStore` 등)가 다시 "모양이 아예 없다"로 뭉개진다(PR #360 리뷰 지적 2,
    # `_conn`/`conn`/`_engine`이 있는데 값이 falsy/None인 백엔드가 구조적 미지원으로
    # 오분류돼 재개 저널이 `vectors` 축을 즉시 done=True로 확정해 버렸다).
    if hasattr(vec, "_conn") or hasattr(vec, "conn"):
        conn = getattr(vec, "_conn", None) or getattr(vec, "conn", None)
        return ("sql", conn, getattr(vec, "_table", None) or getattr(vec, "table_name", "vectors_kure"))
    if hasattr(vec, "_engine"):
        return ("sqlalchemy", getattr(vec, "_engine", None), getattr(vec, "_table", None) or "vectors")
    return (None, None, None)


def _vec_backend(vec):
    """벡터 스토어가 **팩 단위 연산을 어떤 방식으로 지원하는가**.

    반환: `("sql", conn, table)` · `("sqlalchemy", engine, table)` · `(None, None, None)`

    **왜 한 자리로 모으는가.** 종전에는 삭제(`delete_pack`)·수집(`live_pack_state`)이
    백엔드 모양을 따로 열거했고,
    그 목록에서 **pgvector 가 빠져 있었다**(`_engine`/`_table` 만 노출한다).
    결과는 조용한 실패였다 — 삭제는 "성공"을 보고하면서 벡터가 전부 남고,
    증분은 `vec_ids` 가 항상 비어 고아 임베딩을 영영 못 지운다(2026-08-11 리뷰 지적).

    같은 열거를 두 곳에 두면 한쪽만 고쳐진다. 판별을 여기 하나로 두고,
    **지원하지 않는 백엔드는 `None` 으로 명시**해 호출자가 조용히 0 을 내지 않게 한다.

    `available` 이 거짓이면 모양을 보지 않고 `None` 을 낸다. 모양 판별 자체는 `_vec_shape()` 가 한다.
    거짓과 읽기 실패를 갈라야 하는 삭제 경로(`delete_pack`, `incremental_finalize`)는 이 함수를 쓰지 않고
    `available` 을 직접 한 번 읽어 `_vec_mode()` 에 넘긴다.
    """
    if not getattr(vec, "available", False):
        return (None, None, None)
    return _vec_shape(vec)


def _vec_mode(vec, available: bool | None) -> str:
    """벡터 삭제 단계가 이 백엔드를 어떻게 다룰지 정한다(#640).

    `available` 은 호출자가 이미 읽은 값이다. 이 함수는 `available` 을 다시 읽지
    않는다(`delete_pack` 의 호출당 한 번 읽기, #327 리뷰 P2). `None` 은 그 읽기가
    예외로 끝났다는 뜻이다.

    반환:
      - `"ready"`: `available` 이 참이다. 삭제를 시도한다.
      - `"absent"`: 가용하지 않고 백엔드 모양도 없다(`_NoVec` 류). 벡터 저장소가
        없으므로 기다릴 것이 없다.
      - `"unavailable"`: 모양은 있는데 가용하지 않다(연결, 초기화 실패).
      - `"available-unknown"`: `available` 읽기가 실패했다.
      - `"shape-unknown"`: 가용하지 않고 모양 판별 자체가 예외로 끝났다. 형에 연결 속성이 선언돼 있는데
        읽히지 않는 경우도 든다. `hasattr` 는 property 가 낸 `AttributeError` 를 속성 없음으로 접는다
        (확장 적재를 지원하지 않는 sqlite3 빌드의 `SqliteVecStore`). 저장소가 없는 것과 다르다.

    뒤의 세 값은 "벡터 삭제를 확인할 수 없다"는 뜻이다. 모양 판별 실패를 모양
    없음으로 접으면 재시도할 상태가 구조적 미지원으로 굳는다(#327 P2). 실
    `SqliteVecStore` 는 확장 적재에 실패하면 `_conn` property 가 판별 중에 같은
    예외를 다시 던진다. `incremental_finalize` 와 `_delete_pack_vectors` 가 이 판정
    하나를 공유한다. 두 벌로 두면 한쪽만 고쳐진다(`_vec_backend` 와 같은 교훈).
    """
    if available is None:
        return "available-unknown"
    if available:
        return "ready"
    try:
        if _vec_shape(vec)[0] is not None:
            return "unavailable"
        declared = any(hasattr(type(vec), name) for name in ("_conn", "conn", "_engine"))
    except Exception:
        return "shape-unknown"
    return "shape-unknown" if declared else "absent"


# `_vec_backend()`가 실제로 내는 kind 전체(`None` 제외) — 새 백엔드가 추가되면
# 이 목록과, kind 를 분기하는 모든 소비자(`_live_vec_ids`/`pack_live_counts`/
# `delete_pack`/`_vec_meta_update`)를 함께 갱신해야 한다. 한쪽만 고치면 그 kind가
# 새 소비자에서 조용히 미지원 취급으로 떨어진다(pgvector 가 `_vec_meta_update` 에서
# 그랬다, #172) — `tests/test_pack_load.py::TestVecBackendKindsCoverage` 가 소스를
# AST 로 대사해 어긋나면 실패한다.
_VEC_BACKEND_KINDS = ("sql", "sqlalchemy")


def _safe_type_name(obj) -> str:
    """`type(obj).__name__` 을 안전하게 얻는다. 두 실패 모두 고정 문자열로
    떨어진다: 접근 자체가 던지는 경우(적대적 메타클래스의 `__getattribute__`),
    그리고 접근은 성공하지만 **`str` 이 아닌 값**을 돌려주는 경우(같은
    메타클래스가 `__name__` 을 문자열이 아닌 다른 적대적 객체로 위장하는
    경우 — 이 값을 그대로 돌리면 나중에 그 값을 다시 포맷하는 자리에서
    같은 소실이 재발한다, 적대 검증 지적 #1).
    """
    try:
        name = type(obj).__name__
    except Exception:
        return "<식별불가>"
    return name if type(name) is str else "<식별불가>"


def _safe_str(obj) -> str:
    """예외는 운영 기록용 연쇄 요약으로 바꾼다. 그 밖의 객체는 문자열 변환이 실패하면 형 이름을 쓴다."""
    if isinstance(obj, BaseException):
        return db_errors.redacted_chain_text(obj)
    try:
        s = str(obj)
    except Exception:
        s = None
    if type(s) is not str:
        return f"<{_safe_type_name(obj)} (str 실패)>"
    return s


def _invalidate_vec_ann(vec) -> None:
    """벡터 저장소의 ANN 캐시를 commit 뒤에 비운다(#671). 헬퍼가 없는 시험 대역은 건너뛴다."""
    hook = getattr(vec, "_invalidate_ann_after_write", None)
    if callable(hook):
        hook()


def _confirmed_rowcount(rc) -> int | None:
    """드라이버가 **실제로 센 삭제 행 수**일 때만 그 값, 아니면 `None`(미확인).

    삭제 카운트에서 "세어보니 0"과 "드라이버가 안 세어줬다"는 다른 사실이다. 종전엔
    `sql` 분기가 미보고(`rowcount < 0`)를 `0` 으로 접고, `sqlalchemy` 분기는
    `r.rowcount or 0` 로 `-1` 을 그대로 통과시켜 **음수 카운트**를 냈다(#165). 두
    분기를 이 한 자리로 통일한다.

    `bool` 을 먼저 배제한다 — `isinstance(True, int)` 가 참이라 안 막으면 `True` 가
    "1건 삭제"로 발행된다. `int` 아닌 정수형(`numpy.int64`·`Decimal`)도 미확인으로
    떨어진다: 이 자리에서는 틀린 수보다 미확인이 안전하고, 그런 드라이버가 실제로
    나타나면 "미확인"이 신호로 보인다(조용히 틀리지 않는다).
    """
    # **정확히 내장 `int`** 여야 한다. `isinstance` 로는 두 가지가 새 나간다:
    # `bool`(`isinstance(True, int)` 이 참이라 `True` 가 "1건 삭제"로 발행된다)과
    # 비교 연산을 거짓말하는 `int` 서브클래스(`rc < 0` 검사를 통과해 **음수 카운트**가
    # 발행된다, 적대 검증 실증). 실 드라이버는 평 `int` 를 낸다 — sqlite3·psycopg2 의
    # DELETE `rowcount` 도, 그것을 그대로 전달하는 SQLAlchemy `CursorResult.rowcount`
    # 도 그렇다. `numpy.int64`·`Decimal` 같은 것이 오면 미확인으로 떨어지는데, 이
    # 자리에서는 그쪽이 안전한 방향이다.
    if type(rc) is not int or rc < 0:
        return None
    return rc


def _rowcount_reason(rc) -> str:
    """`_confirmed_rowcount(rc) is None` 일 때 **왜** 미확인인지 한 단어로.

    **이 함수는 그 조건에서만 불린다** — `"음수"` 분기는 `type(rc) is int` 가
    참일 때만 도달하므로 진짜 음수만 남는다.

    분류는 `is` 와 `type()` 만 쓴다. 적대적 객체의 메서드를 부르지 않으려는 것이다 —
    로그 인자로 원시 rowcount 나 그 타입을 넘기면 **포맷 단계**에서 `__repr__`·
    메타클래스 `__str__` 이 돌고, 거기서 터지면 `logging` 이 레코드를 통째로
    버려 사유가 사라진다(적대 검증 실증). 그래서 원시값 대신 이 분류만 남긴다.
    """
    if rc is None:
        return "없음"
    if type(rc) is bool:
        return "bool"
    if type(rc) is not int:
        return "정수아님"
    return "음수"


def _live_vec_ids(
    vec, pack_name: str, *, backend: tuple | None = None
) -> set[str] | None:
    """이 팩의 라이브 벡터 ID 전량. 가용성 판정은 `_vec_backend()` 의 **kind**
    기준이다 — `vec.available` 만 보면 "가용하지만 열거를 지원 안 하는 백엔드"
    (kind `None`, `available=True`)를 "가용하지만 벡터 0건"과 구분 못 하고,
    그 둘을 섞어 빈 집합을 돌려주면 호출자가 "벡터가 없다"로 오인해 **존재하는
    벡터까지 매번 재임베딩**하게 된다(2026-08-13 재리뷰 R1). kind 가 `None`
    이면(미가용·미인식 공히) **`None`** 을 돌려줘 호출자가 검사 자체를 skip
    하게 한다 — `0`(세어보니 없다)과 "모른다"를 섞지 않는다.

    `live_pack_state` 와 `load_chunks_incremental` 이 이 헬퍼 하나를 공유한다
    (사본 금지 — 갈리면 한쪽만 고쳐진다, `_vec_backend` 자신의 교훈과 동일).

    `backend` 를 생략하면 이 함수가 직접 `_vec_backend(vec)` 를 불러
    `vec.available` 을 다시 읽는다. 기존 두 호출자(`live_pack_state`,
    `load_chunks_incremental`)는 인자 없이 그대로 호출한다 — 이 함수 자체가
    `kind` 인식 불가 분기에서 로그용으로 `available` 을 한 번 더 읽는 기존
    동작을 포함해 **전혀 바뀌지 않는다**. `delete_pack` 의 드리프트 재확인
    경로만 캐시된 값을 넘겨 "호출당 정확히 한 번" 규율(#327 리뷰 P2)을
    지킨다.

    **한계**: 공유-id 팩(evidence 노드 id == 청크 id)에서는 노드 벡터와 청크
    벡터가 같은 슬롯(`pack_id` 컬럼의 같은 `node_id`)을 쓴다 — 이 함수는 그
    슬롯 충돌 자체를 고치지 않는다(기존 한계, `load.py` 상단 주석 참고).
    이 함수는 **존재 검사**만 한다: 슬롯이 있으면(누가 채웠든) 존재로 본다.
    """
    vec_ids: set[str] = set()
    kind, handle, table = backend if backend is not None else _vec_backend(vec)
    if kind == "sql":
        for (node_id,) in handle.execute(
            f"SELECT node_id {pack_rows_from(handle, table)}", (pack_name,)
        ).fetchall():
            vec_ids.add(node_id)
    elif kind == "sqlalchemy":
        from sqlalchemy import text as _sa_text
        pg_uow = getattr(vec, "_pg_uow", None)
        cm = pg_uow.connection() if pg_uow is not None else handle.connect()
        with cm as _c:
            for (node_id,) in _c.execute(
                _sa_text(f"SELECT node_id FROM {table} WHERE pack_id = :p"), {"p": pack_name}):
                vec_ids.add(node_id)
    else:
        if getattr(vec, "available", False):
            # 가용하지만 열거를 지원 안 하는 백엔드 — 빈 집합은 "벡터가 없다"로
            # 읽힌다. 그러면 증분이 고아 임베딩을 **영영 못 지운다**(delete_pack
            # 축 교훈과 동일) 또는 존재하는 벡터를 매번 재임베딩한다(R1). 모른다는
            # 것을 말한다.
            log.warning("벡터 ID 열거 미지원 백엔드(%s) — 벡터 존재를 판정할 수 없다",
                        type(vec).__name__)
        return None
    return vec_ids


def _vector_reader(vec: Any) -> Any:
    """벡터 한 줄을 읽는 함수, 없으면 None. 메타데이터를 읽지 못한 행은 소유를 알 수 없어 조회 실패로 다룬다(#759)."""
    get = getattr(vec, "get_by_id", None)
    if not callable(get):
        return None

    def read(item_id: str) -> Any:
        hit = get(item_id)
        if hit and hit.get("property_decode_error"):
            raise OperatorActionError("the stored vector metadata cannot be decoded")
        return hit

    return read


def _live_vec_ids_or_unconfirmed(
    vec, pack_name: str
) -> tuple[set[str] | None, bool]:
    """노드와 청크 적재가 공유하는 벡터 열거 진입점(#425).

    반환 `(vec_set, enum_failed)`. `_live_vec_ids` 가 백엔드 오류로 던지면
    "벡터 상태 미확인"으로 접어 `(None, True)` 를 돌려주고 경고를 남긴다.
    `None` 은 호출자의 기존 미확인 갈래(열거 불가 백엔드와 같다)로 흘러,
    열거 결과로는 존재를 확인하지 못한 same 후보의 벡터 유실 회수는 단건 조회로도
    확인하지 못할 때만 보류되고 `vec_unrecovered` 로 세어진다. 그래프와 문서
    동기화와 신규 행과 변경 행의 벡터 쓰기는 계속된다. 이 열거 결과로는 어떤
    벡터도 지우지 않는다. 미회수 슬롯은 다음 적재가 열거에 성공하면 R1 이
    회수한다. 고아 벡터 회수는 이 열거를 쓰지 않는다(`live_pack_state` 와 `incremental_finalize`).

    삼키는 범위: 백엔드 오류(`Exception` 하위)만이다. 호출 코드의 결함을
    가리키는 `TypeError`, `AttributeError`, `NameError`, `ImportError`,
    `AssertionError` 는 다시 던진다. 팩 인가 오류(`PermissionError`,
    `LookupError`)도 다시 던진다. 인가는 이 호출 앞에서 이미 끝나므로 이
    분기는 방어다. 한계: 열거 코드의 `ValueError` 와 SQLAlchemy 의 잘못된 SQL
    오류는 백엔드 오류와 구분되지 않아 같이 접힌다. 접힌 실패는 매 적재 경고와
    `vec_unrecovered` 로 드러나므로 조용하지 않다. `recover_vectors=True` 이고
    백엔드가 단건 조회를 지원하면 열거 실패 뒤에도 행마다 단건 조회로 존재를
    확인한다. 조회가 성공하면 그 판정은 확인된 사실이라 미확인으로 세지 않는다.
    부재나 다른 팩 소유를 확인한 행은 회수를 시도하고, 이 팩의 슬롯이 이미 있는
    행은 회수하지 않는다. 조회가 던지면 미확인으로 센다. `enum_failed` 가 거짓이고
    `vec_set` 이 `None` 이면 종전의 "열거 불가 백엔드"다.
    """
    try:
        return _live_vec_ids(vec, pack_name), False
    except (TypeError, AttributeError, NameError, ImportError, AssertionError,
            PermissionError, LookupError):
        raise
    except Exception as exc:
        if getattr(vec, "shared_file", None) is not None:
            log.warning("벡터 ID 열거 실패(%s) reason=vector_enumeration_failed", pack_name)
        else:
            log.warning(
                "벡터 ID 열거 실패(%s): 벡터 상태 미확인으로 처리해 "
                "단건 조회로도 확인하지 못한 행의 벡터 유실 회수를 보류하고 그래프와 "
                "문서 동기화는 계속한다. 다음 적재가 열거에 성공하면 유실 슬롯을 "
                "회수한다. 원인 %s: %s",
                pack_name, type(exc).__name__, exc)
        return None, True


def _sqlalchemy_meta_update_sql(table: str, dialect_name: str) -> str:
    """sqlalchemy(pgvector) 분기의 UPDATE 문. PostgreSQL 에서는 `(:meta)::jsonb`
    명시 캐스트 — PgVectorStore 자신의 INSERT/UPSERT 가 이 컬럼에 쓰는 것과 같은
    관례다. psycopg2 는 unknown 리터럴을 대입 캐스트로 우연히 통과시키지만
    드라이버 의존이고(psycopg3 는 타입 오류) 스토어 관례와도 어긋난다.
    다른 dialect(테스트 더블의 sqlite 등)에는 `::` 구문이 없으므로 무캐스트.

    `WHERE` 절은 `node_id`뿐 아니라 `pack_id`도 건다(#172 재리뷰 P1) — 아래
    `_vec_meta_update` docstring 의 "fast-path pack 스코프" 참고."""
    if dialect_name == "postgresql":
        return (f"UPDATE {table} SET metadata = (:meta)::jsonb "
                 "WHERE node_id = :id AND pack_id = :pid")  # noqa: S608
    return (f"UPDATE {table} SET metadata = :meta "
            "WHERE node_id = :id AND pack_id = :pid")  # noqa: S608


def _vector_write_connection(vec, engine):
    """직접 쓰기도 저장소의 보호 트리거 검사와 공유 작업 단위를 거친다."""
    from opencrab.stores.pg_vector_store import PgVectorStore

    if isinstance(vec, PgVectorStore):
        return vec._pg_connection(write=True)
    unit = getattr(vec, '_pg_uow', None)
    return unit.connection(write=True) if unit is not None else engine.begin()


def _vec_meta_update(vec, chunk_id: str, meta: dict, pack_id: str) -> bool:
    """벡터 레코드의 **메타데이터만** 갱신. 성공하면 True.

    텍스트가 안 바뀌었으니 임베딩은 그대로 두고 메타만 맞춘다. 백엔드가 그 연산을
    지원하지 않으면 **False 를 돌려 호출자가 재임베딩으로 우회**하게 한다 —
    조용히 True 를 내면 그 어긋남이 영구히 남는다(다음 증분이 "동일"로 판정하므로).

    **`pack_id` 는 호출자(현재 처리 중인 팩)를 명시한다(#172 재리뷰 P1).** 두
    분기(sql/sqlalchemy) 모두 이 값과 실제 레코드 소유 팩이 다르면
    매칭 0건(= 매칭 안 됨)으로 취급해 **False** 를 돌려준다 — 매칭 0건은
    이 함수의 기존 계약(부재)과 동일하게 재임베딩 우회로 이어진다.

    **왜 필요한가**: 공유 evidence/chunk id 가 같은 vector 슬롯(`node_id`)을
    재사용하면(다른 팩이 먼저 그 id 로 벡터를 썼으면), pack 스코프 없는
    `WHERE node_id = ?` 는 **남의 행의 metadata 만** 갈아치우고 성공을
    반환한다 — 남의 `pack_id`·`document`·`embedding` 은 그대로인 채(부분
    오염) 호출자는 doc 기준을 전진시킨다. False 로 물러나면 호출자가
    `upsert_texts` 재임베딩으로 우회하고, **그 우회는 이제 거부된다**(아래).

    **[#197] 우회 뒤에 무슨 일이 벌어지는가**: 이 함수의 pack 스코프는 **메타
    전용 fast-path 의 부분 오염만** 막는다. 슬롯 자체를 남의 팩이 차지하는 것은
    벡터 스토어의 쓰기 게이트가 막는다(`_vector_base.py` 모듈 docstring 의
    소유권 CONTRACT). 종전에는 False 이후의 `upsert_texts` 가 슬롯을 통째로
    현재 팩 값으로 재작성했고, 부분 오염은 아니었지만 먼저 쓴 팩의 문서와
    임베딩이 사라졌다. 이제 그 호출이 `ValueError` 를 낸다.

    호출자에게 그것은 청크 실패다. `load_chunks`/`load_chunks_incremental` 의
    배치 `flush` 가 예외를 잡아 건별 재시도로 분해하고, 건별로도 실패하면 `err`
    을 올리고 경고를 남긴다. doc 기준선이 전진하지 않으므로 다음 증분이
    재시도하고, 충돌이 그대로면 계속 실패한다. 그것이 받아들이는 결과다.
    시끄러운 실패가 조용한 소실보다 낫다.

    두 분기 모두 메타데이터 열만 원자적으로 **치환**한다. 옛 키는 남지 않는다. sql 분기는 문법의 space가
    바뀔 때만 같은 벡터로 행을 다시 쓴다(#1307, `replace_vector_metadata`).

    JSON 으로 저장할 수 없는 값(NaN, Infinity, 겹치는 키)은 `dump_props` 가 `ValueError` 로 거부한다(#334).
    이 예외는 False 로 접지 않는다. False 는 "이 백엔드가 못 한다"는 뜻이라 호출자가 재임베딩을 하는데,
    입력이 틀린 것이라 다시 써도 저장할 수 없다. 호출자는 그 청크를 `err` 로 센다. 벡터와 원본은 옛 값 그대로다.
    """
    from opencrab.stores._json import dump_props

    encoded = dump_props(meta, ensure_ascii=False)
    # 백엔드가 전용 API 를 내놓으면 그것을 쓴다 — 내부 속성을 뒤지는 것보다 낫고,
    # 테스트 더블도 이 축으로 실계약을 흉내낼 수 있다. **주의**: 이 지름길은
    # `pack_id` 를 전달하지 않는다 — 현재 어떤 실 스토어도 `update_metadata` 를
    # 구현하지 않는다(전부 아래 kind 분기를 탄다). 장차 이 훅을 구현하는
    # 백엔드가 생기면 **그 구현 자신이** pack 스코프를 책임져야 한다(위
    # docstring 의 fast-path pack 스코프 계약과 동일한 의무).
    updater = getattr(vec, "update_metadata", None)
    if callable(updater):
        shared = getattr(vec, "shared_file", None)
        if shared is not None and shared.in_unit_of_work:
            raise RuntimeError("metadata updater cannot join a shared transaction")
        try:
            return bool(updater(chunk_id, meta))
        except Exception as exc:                              # noqa: BLE001
            log.warning("벡터 메타 갱신 실패(%s): %s — 재임베딩으로 우회한다", chunk_id, exc)
            return False

    kind, handle, table = _vec_backend(vec)
    try:
        if kind == "sql":
            shared = getattr(vec, "shared_file", None)
            if shared is not None:
                marker = handle.execute(
                    "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
                ).fetchone()
                if marker is not None:
                    if not shared.in_unit_of_work:
                        raise RuntimeError("single SQLite vector write requires a guarded unit")
                    if shared._uow.delete_operation is None:
                        requested = shared.require_requested_pack()
                        owner_valid = pack_id == requested and meta.get("pack_id") == requested
                    else:
                        owner_valid = pack_id in shared._uow.validated_packs and meta.get("pack_id") == pack_id
                    if not owner_valid:
                        shared.mark_rollback_only()
                        raise RuntimeError("vector owner is not validated")
            # vec0에는 트리거가 없다. 판본 소유 벡터의 메타데이터는 이 검사만 지킨다(#808 계약 10.3절).
            from opencrab.versions.owned import owned_source_ids

            if owned_source_ids(handle, [chunk_id]):
                log.warning("벡터 메타 갱신 건너뜀 %s reason=version_owned", chunk_id)
                return False
            from opencrab.stores.sqlite_vec_store import replace_vector_metadata

            changed = replace_vector_metadata(handle, table, chunk_id, pack_id, encoded)
            shared = getattr(vec, "shared_file", None)
            if shared is None or not shared.in_unit_of_work:
                handle.commit()
            # False이면 아무 행도 못 건드린 것이다(node_id가 벡터
            # 테이블에 없음, 또는 있어도 다른 팩 소유 — #172 재리뷰) — 그런데도
            # True를 돌려주면 호출자가 "메타를 고쳤다"고 믿고 doc 기준을 옮기고,
            # 벡터는 옛 메타 그대로(자기 팩) 또는 남의 메타 그대로(남의 팩) 남아
            # 다음 증분이 c_same으로 넘어간다(영구 불일치). 이 값을 봐야
            # 재임베딩 경로로 보낼 수 있다.
            return changed
        if kind == "sqlalchemy":
            from sqlalchemy import text as _sa_text
            with _vector_write_connection(vec, handle) as _c:
                cur = _c.execute(
                    _sa_text(_sqlalchemy_meta_update_sql(table, handle.dialect.name)),
                    {"meta": encoded, "id": chunk_id, "pid": pack_id},
                )
                # sql 분기와 동일 계약: rowcount == 0(node_id 가 벡터 테이블에 없음,
                # 또는 있어도 다른 팩 소유)이면 False — 조용히 True 를 내면 doc
                # 기준만 옮겨가고 벡터는 옛/남의 메타로 영구히 남는다(위 sql 분기
                # 주석과 동일 근거).
                return bool(cur.rowcount)
    except Exception as exc:                                  # noqa: BLE001
        shared = getattr(vec, "shared_file", None)
        pg_uow = getattr(vec, "_pg_uow", None)
        if (shared is not None and (shared.in_unit_of_work or shared.connection().in_transaction)) or (pg_uow is not None and pg_uow.active):
            raise
        log.warning("벡터 메타 갱신 실패(%s): %s — 재임베딩으로 우회한다", chunk_id, exc)
    return False


# graph/doc 두 축이 이 모듈의 SQL 진입점(`pack_live_counts`·`delete_pack`·
# `live_pack_state`)에 필요로 하는 훅 세트. graph 축엔 `_row_get` 이 없다
# (`_sql_graph_base.py` 의 계약 — 위치 접근이 정착 관례).
# Graph mutations go through delete_node/delete_edge.  The SQL graph base no
# longer exposes a raw write hook, so keeping `_exec_write` here would reject
# every upgraded LocalGraphStore and tempt callers back into direct DML.
_GRAPH_SQL_HOOKS = ("_table", "_fetch_all", "_fetch_one", "delete_node", "delete_edge")
_DOC_SQL_HOOKS = ("_table", "_fetch_all", "_fetch_one", "_exec_write", "_row_get")


def _require_sql_hooks(store, hooks: tuple[str, ...], label: str) -> None:
    """SQL 훅 세트가 없는 스토어(시험 대역이나 저장소 밖 구현)는 이 모듈의
    적재/회수 진입점을 쓸 수 없다. 예전엔 그런 스토어로 부르면 `_conn` 없는
    속성 접근이 `AttributeError` 로 죽었다 — 원인이 모호했다. 여기서 명시적으로
    거부해 무엇이 왜 안 되는지 말한다."""
    missing = [h for h in hooks if not hasattr(store, h)]
    if label == "graph 스토어":
        dialect = getattr(store, "_dialect", None)
        if not callable(getattr(dialect, "json_get", None)):
            missing.append("_dialect")
    if missing:
        raise NotImplementedError(
            f"pack 적재/회수는 SQL 계열 graph/doc 스토어 전용입니다"
            f"({label} 이 {', '.join(missing)} 훅이 없습니다: {type(store).__name__})")


def _read_failure_voids_writes(*stores) -> bool:
    """방금 난 읽기 예외 때문에 앞서 끝낸 쓰기를 믿을 수 없는가. 참이면 호출자가 그 예외를 다시 던진다.

    PostgreSQL 은 질의 하나가 실패하면 트랜잭션 전체를 버린다. 호출자가 연 작업 단위 안에서 예외를 접으면
    되돌려질 삭제를 지웠다고 보고하게 된다. 바깥 호출자가 예외를 잡아도 커밋되지 않게 단위를 표시한다.
    단일 SQLite 파일은 연결을 다시 얻어 본다. 파일이나 수명 잠금이 바뀌었으면 거기서 그 예외가 나간다.
    """
    for store in stores:
        shared = getattr(store, "shared_file", None)
        if shared is not None:
            shared.connection()
        unit = getattr(store, "_pg_uow", None)
        if getattr(unit, "active", False) is True:
            unit.mark_rollback_only()
            return True
    return False


def pack_live_counts(pack_name: str, graph, docs, vec) -> dict[str, int | None]:
    """팩 하나의 **라이브 4축 카운트**. 적재 전후 대사의 정본이다.

    노드·엣지·문서·벡터를 스토어에서 직접 센다. 이 SQL 은 **스토어 스키마 세부**라
    호출자 리포가 아니라 여기가 자리다 — 호출자가 같은 쿼리를 따로 적어 두면 스키마가
    바뀔 때 한쪽만 고쳐지고, 그 어긋남은 "카운트가 안 맞는다"로만 보여 원인 추적이 어렵다.
    실제로 `incremental_finalize` 와 호출자의 대사 스크립트가 **같은 쿼리를 두 벌** 갖고
    있었다(2026-08-11 이관 정리에서 통합).

    **엣지축은 2026-07-30 에 추가됐다.** 노드·문서·벡터만 대사하던 동안 by-pack 대비
    미적재 엣지가 여러 팩에 있었는데 전 팩이 "정상" 판정을 통과했다. 축을 하나 빼면 그 축의
    결손은 영영 안 보인다.

    결손의 **원인**(grammar 공간쌍 미정의 등)은 판정하지 않는다 — 숫자만 낸다.

    **`vectors` 는 `int | None`.** 벡터 카운트는 `_vec_backend()` 로 가용성과 모양을 함께 판별한다.
    종전에는 `getattr(vec, "_conn")` 를 직접 봐서 pgvector 에서 **항상 0**
    이었다(`_conn` 을 안 낸다). 팩 단위 카운트를 낼 수 있으면(`sql`/
    `sqlalchemy`) 실제로 세어 `int` 를 돌려주고(빈 스토어면 `0`), 낼 수
    없으면(백엔드 미지원·미가용) `None` 을 돌려준다. **`0` 과 `None` 은 다른
    사실이다** — `0` 은 "세어보니 없다", `None` 은 "셀 방법이 없어 모른다"다.
    이 둘을 섞으면 "벡터 0건"이라는 잘못된 결론이 조용히 보고서에 남는다.
    벡터 단계의 예외(`available` 읽기, 모양 판별, 카운트 질의)도 `vectors` 만 `None` 으로 접고 예외 형
    이름을 경고로 남긴다(#653, #749). 다른 세 축은 그대로 센다. 그래프와 문서 카운트의 예외는 전파한다.
    앞선 쓰기를 믿을 수 없게 되는 예외는 벡터 것도 전파한다(`_read_failure_voids_writes`).

    graph/doc SQL 은 `build_count_sql()`(named 플레이스홀더, 방언 중립)을
    `_fetch_one` 으로 실행한다 — sqlite/PG 어느 쪽에서도 `_conn` 을 직접 열지
    않는다(r11 P1). graph 축은 SELECT 컬럼이 COUNT 하나뿐이라 위치 접근(`[0]`)
    이고, doc 축은 `_row_get` 로 읽는다(두 축의 기존 관례 그대로).
    """
    _require_sql_hooks(graph, _GRAPH_SQL_HOOKS, "graph 스토어")
    _require_sql_hooks(docs, _DOC_SQL_HOOKS, "doc 스토어")
    graph_sql = build_count_sql(graph._dialect, graph_table=graph._table)
    doc_sql = build_count_sql(docs._dialect, doc_table=docs._table)
    g = graph._fetch_one(graph_sql["nodes"], {"pack": pack_name})[0]
    e = graph._fetch_one(graph_sql["edges"], {"pack": pack_name})[0]
    d = docs._row_get(docs._fetch_one(doc_sql["docs"], {"pack": pack_name}), "n")

    v: int | None
    try:
        kind, handle, table = _vec_backend(vec)
        if kind == "sql":
            v = handle.execute(
                f"SELECT COUNT(*) {pack_rows_from(handle, table)}", (pack_name,)
            ).fetchone()[0]
        elif kind == "sqlalchemy":
            from sqlalchemy import text as _sa_text
            pg_uow = getattr(vec, "_pg_uow", None)
            cm = pg_uow.connection() if pg_uow is not None else handle.connect()
            with cm as _c:
                v = _c.execute(
                    _sa_text(f"SELECT COUNT(*) FROM {table} WHERE pack_id = :p"), {"p": pack_name}
                ).scalar()
        else:
            v = None
    except Exception as exc:
        if _read_failure_voids_writes(vec):
            raise
        log.warning("벡터 카운트 미확인(%s) reason=vector_count_failed error=%s", pack_name, type(exc).__name__)
        v = None
    return {"nodes": g, "edges": e, "docs": d, "vectors": v}


def _delete_pack_vectors(
    pack_name: str, vec, vec_available: bool | None
) -> tuple[int | None, str | None, bool]:
    """벡터 축 하나를 실행하고 `(chunk_vec_del, kind, vec_confirmed)` 를 돌려준다.

    `vec_available` 은 **호출자가 이미 읽어 캐시한 값을 그대로 받는다** — 이
    함수 안에서 `vec.available` 을 다시 읽지 않는다(#327 리뷰 P2 실증: 호출자의
    드리프트 탐침이 먼저 한 번 읽고 이 함수가 내부에서 또 읽으면, 상태를 가진
    property 의 두 번째 접근이 던지는 예외가 vectors 축이 저널에 커밋되기
    **전에** `delete_pack` 밖으로 새 나간다. 앞선 축은 이미 커밋됐어도
    vectors 축 자체는 시도됐다는 기록조차 없이 유실된다). `available` 은
    `delete_pack` 호출당 정확히 한 곳(드리프트 탐침)에서만 읽는다.

    `vec_available` 은 `bool | None` 이다(#327 리뷰 P2-2). `None` 은 그 한 번의
    `available` 읽기 자체가 예외로 실패했다는 뜻으로, `False`(읽기는 성공했고
    백엔드가 스스로 미가용이라고 답했다)와 구분한다. 이 구분은 새 계약이 아니라
    이 PR 이 이미 세운 "구조적 미지원"과 "확인 불가"의 구분(#165 R1/R2 확인-건수
    규율, `지적 1: 드리프트 감지` 의 v2 — 구조적 미지원과 확인 불가를 분리)을
    `available` 값 자체에 한 자리 더 적용한 것이다: 읽기 실패는 "확인 불가"이지
    "구조적으로 없다"가 아니므로, 아래 갈래 1(구조적 미지원)로 흘려보내면 안
    된다.

    `chunk_vec_del`(#165 확인-건수 규율, R1/R2 는 아래 본문 참고)과 `vec_confirmed`
    (#327 재개 저널의 `done`/`clean` 판정 근거)는 **서로 다른 축**이다. 섞으면 안
    되는 이유: `chunk_vec_del` 은 "몇 건 지웠는지"만 말하고, 연결이 없어 삭제를
    시도조차 안 했을 때도 참인 값 `0`(0건 삭제가 확인된 사실)을
    낸다 — 그 `0` 을 "축 완료"로 오인하면 다시 조회하면 나을 상황을 영구 방치한다.

    **네 갈래(#327 로컬 지적 4, P2-2 로 갈래 0 추가)**:
      0. `available` 읽기 자체가 실패했다(`vec_available is None`) → 가용성을
         몰라서 실패한 것이지 확실히 벡터스토어가 없는 것이 아니므로, 모양
         판별 결과와 무관하게 무조건 `vec_confirmed=False`(재시도 대상).
      1. 백엔드 모양 자체가 없다(`_vec_shape` 가 `None`, 예: `_NoVec`) → 구조적
         미지원 — 대기할 것이 없으므로 즉시 `vec_confirmed=True`(#165 기존 계약과
         동형, `chunk_vec_del=0`).
      2. 백엔드 모양은 있는데 `available=False`(연결·초기화 실패) → 재시도하면 나을 수 있는
         상태이므로 `vec_confirmed=False` 로 남긴다 — 즉시 done 을 확정하면 재시도
         기회가 영구히 사라진다.
      3. `available=True` → 기존 kind 기반 삭제를 그대로 실행한다. 삭제 도중
         "확인 불가"(rowcount 미확인, 예외, `_vec_shape` 가 모르는 모양) 신호가
         하나라도 뜨면 `vec_confirmed=False`. 그래서 `vec_confirmed` 가 참이면
         이번 시도에서 모르는 것이 없었다.
         `delete_pack` 은 이 값을 doc_sources 삭제와 graph_nodes 축의 문으로 쓴다.

    갈래 0, 1, 2 와 3 의 진입 판정은 `_vec_mode()` 하나로 한다(#640,
    `incremental_finalize` 와 공유).
    """
    chunk_vec_del: int | None = 0
    kind = None
    vec_confirmed = True
    # 갈래 판정은 `incremental_finalize` 와 같은 `_vec_mode` 하나로 한다(#640).
    mode = _vec_mode(vec, vec_available)
    if mode == "available-unknown":
        # 갈래 0: 가용성 확인 자체가 실패했다. 재시도 대상이다.
        log.warning(
            "벡터 백엔드 가용성 확인 실패(%s) — 팩 %s 의 벡터 축을 재시도 대상으로 남긴다",
            _safe_type_name(vec), pack_name)
        return chunk_vec_del, kind, False
    if mode == "shape-unknown":
        # [#327 리뷰 P2] 모양 판별 자체가 실패했다는 사실을 "모양이 없다"
        # (구조적 미지원, 갈래 1)와 뭉개면 안 된다. 위 갈래 0 과 같은
        # "구조적 미지원과 확인 불가" 구분을 여기도 적용한다. 뭉개면
        # done=True 로 즉시 확정돼 재시도 기회가 영구히 사라진다.
        log.warning(
            "벡터 백엔드 모양 판별 실패(%s) — 팩 %s 의 벡터 축을 재시도 대상으로 남긴다",
            _safe_type_name(vec), pack_name)
        return chunk_vec_del, kind, False
    if mode == "unavailable":
        # 갈래 2: 연결이나 초기화가 실패했다. 재시도 대상이다.
        log.warning(
            "벡터 백엔드 연결 미가용(%s) — 팩 %s 의 벡터 축을 재시도 대상으로 남긴다",
            _safe_type_name(vec), pack_name)
        return chunk_vec_del, kind, False
    if mode == "absent":
        # 갈래 1: vec_confirmed=True 를 유지한다(대기할 것이 없다).
        return chunk_vec_del, kind, vec_confirmed

    try:
        # 이 지점은 `vec_available` 이 이미 참으로 확인된 뒤에만 도달한다(위
        # 조기 반환 참고) — `_vec_backend(vec)` 를 부르면 그 함수 자신이
        # `available` 게이트를 다시 읽어(#327 리뷰 P2) 이 함수를 호출당 정확히
        # 한 번 읽기 계약 밖으로 밀어낸다. 같은 모양 판별을 게이트 없이 주는
        # `_vec_shape(vec)` 를 대신 부른다 — `available` 이 이미 참이므로
        # `_vec_backend` 의 게이트를 통과했을 때와 결과가 같다.
        kind, handle, table = _vec_shape(vec)
        if kind == "sql":
            shared = getattr(vec, "shared_file", None)
            if shared is not None:
                marker = handle.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pack_delete_operations'"
                ).fetchone()
                if marker is not None:
                    if not shared.in_unit_of_work:
                        raise RuntimeError("single SQLite vector write requires a guarded unit")
                    if pack_name not in shared._uow.validated_packs:
                        shared.mark_rollback_only()
                        raise RuntimeError("vector owner is not validated")
            chunk_vec_del = None                                   # R1
            cur = handle.execute(f"DELETE FROM {table} WHERE pack_id = ?", (pack_name,))
            rc = cur.rowcount                     # 담아만 둔다 — 아직 발행 안 한다
            shared = getattr(vec, "shared_file", None)
            if shared is None or not shared.in_unit_of_work:
                handle.commit()
            chunk_vec_del = _confirmed_rowcount(rc)                # R2
            _invalidate_vec_ann(vec)
            if chunk_vec_del is None:
                vec_confirmed = False
                # 미확인은 **보이는** 실패여야 한다 — 요약의 "미확인"만으로는
                # 어느 백엔드가 무엇을 안 세어줬는지 알 수 없다.
                log.warning("벡터 삭제 수 미확인(%s, 팩 %s): 드라이버 rowcount %s",
                            kind, pack_name, _rowcount_reason(rc))
        elif kind == "sqlalchemy":
            from sqlalchemy import text as _sa_text
            chunk_vec_del = None                                   # R1
            with _vector_write_connection(vec, handle) as _c:
                rc = _c.execute(_sa_text(f"DELETE FROM {table} WHERE pack_id = :p"),
                                {"p": pack_name}).rowcount
            chunk_vec_del = _confirmed_rowcount(rc)   # R2 — commit(컨텍스트 종료) 뒤
            if chunk_vec_del is None:
                vec_confirmed = False
                log.warning("벡터 삭제 수 미확인(%s, 팩 %s): 드라이버 rowcount %s",
                            kind, pack_name, _rowcount_reason(rc))
        else:
            # 가용한데 `_vec_shape` 가 모르는 백엔드다. 벡터가 남아 있는지 알 수
            # 없으므로 축을 완료로 올리지 않는다(#361). 카운트 `0` 은 맞다. 삭제를
            # 시도하지 않았으므로 0건 삭제가 확인된 사실이다.
            vec_confirmed = False
            log.warning(
                "벡터 삭제 미지원 백엔드(%s): 팩 %s 의 벡터 축을 미확인으로 남긴다. "
                "_vec_shape 가 이 백엔드를 알아보게 고친 뒤 다시 실행한다",
                _safe_type_name(vec), pack_name)
    except Exception as e:
        shared = getattr(vec, "shared_file", None)
        if shared is not None and shared.in_unit_of_work:
            shared.mark_rollback_only()
        pg_uow = getattr(vec, "_pg_uow", None)
        if pg_uow is not None and pg_uow.active:
            pg_uow.mark_rollback_only()
        vec_confirmed = False   # 예외로 중단됐으니 축 완료로 볼 수 없다.
        log.warning("벡터 delete 오류(%s): %s", pack_name, _safe_str(e))

    return chunk_vec_del, kind, vec_confirmed


_DELETE_JOURNAL_AXES = delete_journal.JOURNAL_AXES


def _delete_pack_pending_message(pack_name: str, journal: dict, graph, docs, vec) -> str:
    """`DeletePackJournalPending` 메시지 — 축 상태·라이브 카운트·창 경고·완주 안내.

    형식은 GREEN 구현과 이 문자열을 검사하는 테스트가 함께 참조하는 정본이다
    (`tests/test_delete_pack_journal.py::TestDefaultResumeRequiresExplicitConfirmation`).
    """
    axis_line = "; ".join(
        f"{axis}: {'완료' if info.get('done') else '대기'}"
        for axis, info in journal["axes"].items()
    )
    try:
        live_counts = pack_live_counts(pack_name, graph, docs, vec)
    except Exception:
        log.warning(
            "팩 '%s' 의 대기 저널 안내에 필요한 라이브 카운트 조회가 실패했다 — "
            "값을 미확인으로 남기고 DeletePackJournalPending 은 그대로 던진다",
            pack_name,
        )
        live_counts = {"nodes": None, "edges": None, "docs": None, "vectors": None}
    count_line = ", ".join(
        f"{key}={val if val is not None else '미확인'}" for key, val in live_counts.items()
    )
    return (
        f"팩 '{pack_name}' 에 이전 delete_pack 실행의 저널이 남아 있다(중간에 멈췄다). "
        f"축 상태: {axis_line}. 지금 라이브 카운트: {count_line}. 저널 생성 이후 이 팩에 "
        "새 콘텐츠가 추가됐을 수 있고, 재개는 그것도 함께 지운다. 검토한 뒤 완주하려면 "
        "delete_pack(..., resume=True) 로 다시 실행해라."
    )


def _reserve_single_file_delete(shared, sql, principal, pack_name: str) -> tuple[str, str]:
    """재인가한 팩의 삭제 예약을 독립 트랜잭션에 기록한다."""
    import uuid

    if shared.in_unit_of_work:
        shared.mark_rollback_only()
        raise RuntimeError("delete reservation requires a separate transaction")
    with shared.unit_of_work() as conn:
        authorize_delete(sql, principal, pack_name)
        row = conn.execute(
            "SELECT incarnation FROM packs WHERE pack_id = ?", (pack_name,)
        ).fetchone()
        if row is None or not row[0]:
            raise delete_journal.DeletePackJournalConflict("pack incarnation is missing")
        incarnation = str(row[0])
        for operation_id, result_json, raw in conn.execute(
            "SELECT operation_id,result_json,evidence_json FROM pack_delete_operations WHERE pack_id=? AND incarnation=? AND state='committed'",
            (pack_name, incarnation),
        ).fetchall():
            evidence = json.loads(raw)
            if isinstance(evidence, dict) and evidence.get("mode") == "atomic":
                _verify_atomic_delete_evidence(raw, operation_id, incarnation, json.loads(result_json), pack_name)
                raise delete_journal.DeletePackJournalConflict("pack incarnation already ended")
        pending = conn.execute(
            "SELECT 1 FROM pack_delete_operations WHERE pack_id = ? AND state = 'pending'",
            (pack_name,),
        ).fetchone()
        if pending is not None:
            raise delete_journal.DeletePackJournalPending("pack deletion is pending")
        operation_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO pack_delete_operations "
            "(operation_id, pack_id, incarnation, state, result_json) VALUES (?, ?, ?, 'pending', NULL)",
            (operation_id, pack_name, incarnation),
        )
    return operation_id, incarnation


def _start_single_file_delete(shared, sql, principal, pack_name: str, data_dir: str) -> dict:
    """저널 충돌을 확인한 뒤 삭제 예약과 외부 저널을 차례로 기록한다."""
    existing = delete_journal.load_journal(data_dir, pack_name, schema=2)
    if existing is not None:
        raise delete_journal.DeletePackJournalPending("pack deletion journal exists")
    operation_id, incarnation = _reserve_single_file_delete(shared, sql, principal, pack_name)
    journal = {
        "schema": 2,
        "pack_id": pack_name,
        "operation_id": operation_id,
        "incarnation": incarnation,
        "state": "pending",
        "result": None,
    }
    delete_journal.save_journal(data_dir, pack_name, journal)
    return journal


def _single_file_delete_owner(conn, raw, *, unregistered=False):
    """참조 행의 팩 태그를 엄격히 읽고 등록된 팩의 예약을 확인한다. ``unregistered``면 등록 행이 없는 팩도 받는다."""
    from opencrab.stores._graph_common import decode_properties

    props, corrupt = decode_properties(raw)
    if corrupt:
        raise RuntimeError("delete reference properties are invalid")
    owner = props.get("pack_id")
    if owner is None or owner == "":
        return None
    if not isinstance(owner, str):
        raise RuntimeError("delete reference pack identity is invalid")
    row = conn.execute("SELECT incarnation FROM packs WHERE pack_id=?", (owner,)).fetchone()
    if row is None and unregistered:
        return owner, None
    if row is None or not row[0]:
        raise RuntimeError("delete reference pack incarnation is missing")
    return owner, str(row[0])


def _single_file_delete_evidence(operation_id, incarnation, result, keys):
    """삭제 집합을 정규화하고 완료 결과와 결속한다."""
    if not isinstance(keys, dict):
        raise RuntimeError("delete evidence kinds are invalid")
    kinds = ("nodes", "edges", "doc_twins", "doc_extras", "sources", "vectors")
    if set(keys) != set(kinds):
        raise RuntimeError("delete evidence kinds are incomplete")
    lengths = {"nodes": 3, "edges": 3, "doc_twins": 2, "doc_extras": 2, "sources": 1, "vectors": 1}
    if any(
        not isinstance(keys[kind], (list, tuple))
        or any(not isinstance(row, (list, tuple)) or len(row) != lengths[kind]
               or any(not isinstance(value, str) or not value for value in row)
               for row in keys[kind])
        for kind in kinds
    ):
        raise RuntimeError("delete evidence keys are invalid")
    normalized = {kind: sorted([list(key) for key in keys[kind]]) for kind in kinds}
    if any(len(rows) != len({tuple(row) for row in rows}) for rows in normalized.values()):
        raise RuntimeError("delete evidence contains duplicate keys")
    expected_result = [len(normalized["nodes"]) + len(normalized["doc_extras"]),
                       len(normalized["sources"]), len(normalized["vectors"])]
    if result != expected_result:
        raise RuntimeError("delete evidence result differs from keys")
    payload = {"operation_id": operation_id, "incarnation": incarnation,
               "result": list(result), "keys": normalized,
               "counts": {kind: len(normalized[kind]) for kind in kinds}}
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return {**payload, "sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest()}


def _verify_single_file_delete_evidence(raw, operation_id, incarnation, result):
    """완료 증거의 식별, 종류, 개수와 해시를 검증한다."""
    def unique_pairs(pairs):
        values = {}
        for key, value in pairs:
            if key in values:
                raise ValueError("duplicate evidence field")
            values[key] = value
        return values

    try:
        evidence = json.loads(raw, object_pairs_hook=unique_pairs)
        if not isinstance(evidence, dict) or set(evidence) != {
            "operation_id", "incarnation", "result", "keys", "counts", "sha256"
        }:
            raise ValueError("evidence fields differ")
        expected = _single_file_delete_evidence(operation_id, incarnation, result, evidence["keys"])
        if evidence != expected:
            raise ValueError("evidence contents differ")
        return evidence["keys"]
    except (TypeError, ValueError, KeyError, RuntimeError) as exc:
        raise delete_journal.DeletePackJournalConflict("delete evidence is invalid") from exc


def _single_file_delete_history_references(conn, pack_name, current_scope, incarnation=None):
    """완료 이력의 참조가 현재 삭제 대상과 연결되는지 확인한다."""
    rows = conn.execute(
        "SELECT operation_id, incarnation, predecessor, result_json, evidence_json "
        "FROM pack_delete_operations WHERE pack_id=? AND state='committed'"
        + (" AND incarnation=?" if incarnation is not None else ""),
        (pack_name, incarnation) if incarnation is not None else (pack_name,),
    ).fetchall()
    operations = {row[0]: row for row in rows}
    if len(operations) != len(rows):
        raise delete_journal.DeletePackJournalConflict("duplicate delete operation")
    edges, twins, successors = set(), set(), set()
    for operation_id, incarnation, predecessor, result_json, evidence_json in rows:
        if predecessor is not None:
            previous = operations.get(predecessor)
            if previous is None or previous[1] != incarnation or predecessor in successors:
                raise delete_journal.DeletePackJournalConflict("delete predecessor is invalid")
            successors.add(predecessor)
        try:
            result = json.loads(result_json)
        except (TypeError, ValueError) as exc:
            raise delete_journal.DeletePackJournalConflict("delete result is invalid") from exc
        if not isinstance(result, list) or len(result) != 3 or any(type(n) is not int or n < 0 for n in result):
            raise delete_journal.DeletePackJournalConflict("delete result is invalid")
        evidence = json.loads(evidence_json)
        if isinstance(evidence, dict) and evidence.get("mode") == "atomic":
            _verify_atomic_delete_evidence(evidence_json, operation_id, incarnation, result, pack_name)
            raise delete_journal.DeletePackJournalConflict("pack incarnation already ended")
        keys = _verify_single_file_delete_evidence(evidence_json, operation_id, incarnation, result)
        edges.update(map(tuple, keys["edges"]))
        twins.update(map(tuple, keys["doc_twins"]))
    checked = set()
    for operation_id in operations:
        seen = set()
        cursor = operation_id
        while cursor is not None and cursor not in checked:
            if cursor in seen:
                raise delete_journal.DeletePackJournalConflict("delete predecessor cycle")
            seen.add(cursor)
            cursor = operations[cursor][2]
        checked.update(seen)
    allowed_edges = set(map(tuple, current_scope["edges"]))
    allowed_twins = set(map(tuple, current_scope["doc_twins"]))
    for key in edges:
        if conn.execute("SELECT 1 FROM graph_edges WHERE from_id=? AND relation=? AND to_id=?", key).fetchone():
            if key not in allowed_edges:
                raise delete_journal.DeletePackJournalConflict("historical edge lacks current authority")
    for key in twins:
        if conn.execute("SELECT 1 FROM doc_nodes WHERE space=? AND node_id=?", key).fetchone():
            if key not in allowed_twins:
                raise delete_journal.DeletePackJournalConflict("historical twin lacks current authority")


def _single_file_delete_scope(conn, pack_name, graph, docs, vec, rows=ALL_ROWS, *, atomic=False, unregistered=False):
    """같은 트랜잭션에서 대상과 정확한 참조 키를 고정한다. ``unregistered``는 등록부 밖 id의 회수다(#179).

    ``rows``는 같은 트랜잭션에서 고른 후보다(#1133). 없으면 표 전체를 본다.
    """
    from opencrab.stores._graph_common import decode_properties

    binds = {"pack": pack_name, **rows.params}
    for table, column, keys in (
        ("graph_nodes", "properties", ("pack_id",)),
        *((("graph_edges", "properties", ("pack_id",)),) if atomic else ()),
        ("doc_nodes", "properties", ("pack_id",)),
        ("doc_sources", "metadata", ("pack_id", "source")),
    ):
        names = ",".join(f"'{key}'" for key in keys)
        tagged = conn.execute(
            f"SELECT {column} FROM {rows.table(table)} WHERE EXISTS ("
            f"SELECT 1 FROM json_each(CASE WHEN json_valid({column}) THEN {column} ELSE '{{}}' END) "
            f"WHERE key IN ({names}) AND type='text' AND value=:pack)",
            binds,
        )
        for (raw,) in tagged:
            _, corrupt = decode_properties(raw)
            if corrupt:
                raise RuntimeError("delete owner properties are invalid")
    node_pred = _json_str_eq(graph._dialect, "properties", "pack_id", "pack")
    space_expr = graph._dialect.json_get_safe("properties", "space")
    nodes = [tuple(row) for row in graph._fetch_all(
        f"SELECT node_type, node_id, COALESCE({space_expr}, 'concept') "
        f"FROM {rows.table('graph_nodes')} WHERE {node_pred}", binds
    )]
    if atomic:
        nodes = [(node_type, node_id, _atomic_delete_space(raw, column_space))
                 for node_type, node_id, column_space, raw in conn.execute(
                     f"SELECT node_type,node_id,space_id,properties FROM {rows.table('graph_nodes')} "
                     f"WHERE {node_pred}", binds)]
    edges = set()
    twins = set()
    references = []
    if atomic:
        edge_pred = _json_str_eq(graph._dialect, "properties", "pack_id", "pack")
        for row in conn.execute(
            f"SELECT from_id,relation,to_id,properties FROM {rows.table('graph_edges')} WHERE {edge_pred}",
            binds,
        ):
            edges.add(tuple(row[:3]))
            references.append(row[3])
    ends = delete_rows.edges_at(conn, "from_id, relation, to_id, properties")
    for node_type, node_id, space in nodes:
        node_row = conn.execute(
            "SELECT properties FROM graph_nodes WHERE node_type=? AND node_id=?", (node_type, node_id)
        ).fetchone()
        identity = _single_file_delete_owner(conn, node_row[0], unregistered=unregistered) if node_row is not None else None
        if identity is None or identity[0] != pack_name:
            raise RuntimeError("delete node owner differs")
        for row in (row for sql in ends for row in conn.execute(sql, (node_id,))):
            edges.add(tuple(row[:3]))
            references.append(row[3])
        doc_row = conn.execute(
            "SELECT properties FROM doc_nodes WHERE space=? AND node_id=?", (space, node_id)
        ).fetchone()
        if doc_row is not None:
            twins.add((space, node_id))
            references.append(doc_row[0])
    for raw in references:
        if raw is None:
            raise RuntimeError("delete reference properties are invalid")
        identity = _single_file_delete_owner(conn, raw, unregistered=unregistered)
        if identity is None or identity[0] == pack_name:
            continue
        pending = conn.execute(
            "SELECT 1 FROM pack_delete_operations WHERE pack_id=? AND state='pending'", (identity[0],)
        ).fetchone()
        if pending is not None:
            raise RuntimeError("delete reference pack is pending")
    doc_pred = _json_str_eq(docs._dialect, "properties", "pack_id", "pack")
    extras = {tuple(row) for row in docs._fetch_all(
        f"SELECT space, node_id FROM {rows.table('doc_nodes')} WHERE {doc_pred}", binds
    )} - twins
    for space, node_id in extras:
        row = conn.execute("SELECT properties FROM doc_nodes WHERE space=? AND node_id=?", (space, node_id)).fetchone()
        identity = (_single_file_delete_owner(conn, row[0], unregistered=unregistered)
                    if row is not None and row[0] is not None else None)
        if identity is None or identity[0] != pack_name:
            raise RuntimeError("delete document owner differs")
    source_pred = _doc_owner_pred(docs._dialect)
    sources = [tuple(row) for row in docs._fetch_all(
        f"SELECT source_id FROM {rows.table('doc_sources')} WHERE {source_pred}", binds
    )]
    for (source_id,) in sources:
        row = conn.execute("SELECT metadata FROM doc_sources WHERE source_id=?", (source_id,)).fetchone()
        props, corrupt = decode_properties(row[0]) if row is not None and row[0] is not None else ({}, True)
        if corrupt:
            raise RuntimeError("delete source properties are invalid")
        tag = props.get("pack_id")
        owner = tag or props.get("source")
        if not isinstance(owner, str) or owner != pack_name:
            raise RuntimeError("delete source owner differs")
    vectors = [tuple(row) for row in conn.execute(
        f"SELECT node_id {pack_rows_from(conn, vec._table)}", (pack_name,)
    ).fetchall()]
    return {"nodes": nodes, "edges": list(edges), "doc_twins": list(twins),
            "doc_extras": list(extras), "sources": sources, "vectors": vectors}


def _independent_single_file_delete_keys(conn, pack_name, vec, rows=ALL_ROWS, *, atomic=False):
    """원시 행에서 삭제 키를 별도로 산출한다. ``rows``는 ``_single_file_delete_scope``에 준 것과 같은 후보다."""
    from opencrab.stores._graph_common import decode_properties

    def properties(raw):
        value, corrupt = decode_properties(raw)
        if corrupt:
            raise RuntimeError("delete scope properties are invalid")
        return value

    nodes = set()

    def stored(columns, table):
        return conn.execute(f"SELECT {columns} FROM {rows.table(table)}", rows.params)

    for row in stored("node_type,node_id,properties" + (",space_id" if atomic else ""), "graph_nodes"):
        node_type, node_id, raw = row[:3]
        try:
            props = properties(raw)
        except RuntimeError:
            continue
        if props.get("pack_id") == pack_name:
            space = _atomic_delete_space(raw, row[3]) if atomic else props.get("space") if props.get("space") is not None else "concept"
            nodes.add((node_type, node_id, space))
    ids = {node_id for _, node_id, _ in nodes}
    edges = set()
    for row in stored("from_id,relation,to_id,properties", "graph_edges") if atomic else ():
        try:
            owned = properties(row[3]).get("pack_id") == pack_name
        except RuntimeError:
            continue
        if owned:
            edges.add(tuple(row[:3]))
    ends = delete_rows.edges_at(conn, "from_id, relation, to_id")
    for node_id in ids:
        for sql in ends:
            edges.update(map(tuple, conn.execute(sql, (node_id,))))
    twins = set()
    extras = set()
    for pair in {(space, node_id) for _, node_id, space in nodes}:
        twins.update(map(tuple, conn.execute("SELECT space, node_id FROM doc_nodes WHERE space=? AND node_id=?", pair)))
    for space, node_id, raw in stored("space, node_id, properties", "doc_nodes"):
        key = (space, node_id)
        if key in twins:
            continue
        try:
            props = properties(raw)
        except RuntimeError:
            continue
        if props.get("pack_id") == pack_name:
            extras.add(key)
    sources = set()
    for source_id, raw in stored("source_id, metadata", "doc_sources"):
        try:
            props = properties(raw)
        except RuntimeError:
            continue
        tag = props.get("pack_id")
        if isinstance(tag, str) and tag:
            owner = tag
        elif tag is None or tag == "" or tag is False or tag == 0:
            owner = props.get("source")
        else:
            owner = None
        if owner == pack_name:
            sources.add((source_id,))
    # 범위 읽기(`pack_rows_from`)는 그림자 표를 읽는다. 여기서는 가상 표를 직접 읽어 그 답을 따로 확인한다(#989).
    vectors = {tuple(row) for row in conn.execute(f"SELECT node_id FROM {vec._table} WHERE pack_id=?", (pack_name,))}
    return {"nodes": nodes, "edges": edges, "doc_twins": twins,
            "doc_extras": extras, "sources": sources, "vectors": vectors}


def _atomic_delete_space(raw, column_space):
    """원시 노드의 두 공간 표현을 대조한다."""
    from opencrab.stores._graph_common import decode_properties

    props, corrupt = decode_properties(raw)
    if corrupt:
        raise RuntimeError("delete node properties are invalid")
    space = props.get("space")
    if any(value is not None and (not isinstance(value, str) or not value) for value in (space, column_space)):
        raise RuntimeError("delete node space is invalid")
    if space is not None and column_space is not None and space != column_space:
        raise RuntimeError("delete node spaces differ")
    return space or column_space or "concept"


def _atomic_delete_registry_keys(conn, scope):
    """현재 그래프가 증명하는 공간의 등록부 키만 고정한다.

    #635 앞의 판이 쓴 행이다. 형은 그래프와 다를 수 있으므로 보지 않는다. 어긋난 형이 삭제를 막지 않는다.
    """
    nodes = []
    edges = []
    endpoints = set()
    # 등록부의 키는 (from_space, from_id, relation, ...)이다. 공간을 주지 않으면 엣지마다 표 전체를 읽는다(#1133).
    # PostgreSQL의 삭제도 이 함수를 부른다. 두 방언에 있는 문장만 쓴다.
    spaces_in_use = delete_rows.distinct(conn, "ontology_edges", "from_space")
    for _node_type, node_id, space in scope["nodes"]:
        if conn.execute("SELECT 1 FROM ontology_nodes WHERE space=? AND node_id=?", (space, node_id)).fetchone():
            nodes.append((space, node_id))
    for from_id, relation, to_id in scope["edges"]:
        registered = {tuple(row) for space in spaces_in_use for row in conn.execute(
            "SELECT from_space,from_id,relation,to_space,to_id FROM ontology_edges "
            "WHERE from_space=? AND from_id=? AND relation=? AND to_id=?", (space, from_id, relation, to_id))}
        if not registered:
            continue
        spaces = []
        for node_id in (from_id, to_id):
            row = conn.execute("SELECT properties,space_id FROM graph_nodes WHERE node_id=?", (node_id,)).fetchone()
            if row is None:
                raise RuntimeError("delete registry edge identity is unknown")
            spaces.append(_atomic_delete_space(*row))
        key = (spaces[0], from_id, relation, spaces[1], to_id)
        if key in registered:
            edges.append(key)
            endpoints.update(((spaces[0], from_id), (spaces[1], to_id)))
    return {"nodes": sorted(nodes), "edges": sorted(edges), "endpoints": sorted(endpoints)}


def _atomic_delete_registry(conn, registry):
    """고정한 등록부 키를 삭제한다."""
    for space, node_id in registry["nodes"]:
        if conn.execute("DELETE FROM ontology_nodes WHERE space=? AND node_id=?", (space, node_id)).rowcount != 1:
            raise RuntimeError("delete registry node changed")
    for key in registry["edges"]:
        if conn.execute("DELETE FROM ontology_edges WHERE from_space=? AND from_id=? AND relation=? AND to_space=? AND to_id=?", key).rowcount != 1:
            raise RuntimeError("delete registry edge changed")


def _verify_atomic_delete_evidence(raw, operation_id, incarnation, result, pack_name):
    """원자 완료 증거와 등록부 키의 해시를 대조한다."""
    def pairs(items):
        values = {}
        for key, value in items:
            if key in values:
                raise ValueError("duplicate atomic evidence field")
            values[key] = value
        return values

    try:
        if not isinstance(result, list) or len(result) != 3 or any(type(count) is not int or count < 0 for count in result):
            raise ValueError("atomic result is invalid")
        value = json.loads(raw, object_pairs_hook=pairs)
        if not isinstance(value, dict) or set(value) != {"mode", "pack_id", "content", "registry", "sha256"} or value["mode"] != "atomic":
            raise ValueError("atomic evidence fields differ")
        if value["pack_id"] != pack_name:
            raise ValueError("atomic evidence pack differs")
        payload = {key: value[key] for key in ("mode", "pack_id", "content", "registry")}
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        if value["sha256"] != hashlib.sha256(encoded.encode()).hexdigest():
            raise ValueError("atomic evidence hash differs")
        registry = value["registry"]
        if not isinstance(registry, dict) or set(registry) != {"nodes", "edges", "endpoints"}:
            raise ValueError("atomic registry kinds differ")
        for kind, length in (("nodes", 2), ("edges", 5), ("endpoints", 2)):
            keys = registry[kind]
            if not isinstance(keys, list) or any(not isinstance(key, list) or len(key) != length or any(not isinstance(part, str) or not part for part in key) for key in keys):
                raise ValueError("atomic registry key is invalid")
            if keys != sorted(keys) or len(keys) != len({tuple(key) for key in keys}):
                raise ValueError("atomic registry keys are not unique")
        content = _verify_single_file_delete_evidence(json.dumps(value["content"]), operation_id, incarnation, result)
        node_keys = {(space, node_id) for _kind, node_id, space in content["nodes"]}
        if any(tuple(key) not in node_keys for key in registry["nodes"]):
            raise ValueError("atomic registry node has no content key")
        edge_keys = {tuple(key) for key in content["edges"]}
        if any((key[1], key[2], key[4]) not in edge_keys for key in registry["edges"]):
            raise ValueError("atomic registry edge has no content key")
        endpoint_spaces = {node_id: space for space, node_id in registry["endpoints"]}
        if len(endpoint_spaces) != len(registry["endpoints"]):
            raise ValueError("atomic endpoint spaces differ")
        required_ids = {key[index] for key in registry["edges"] for index in (1, 4)}
        if set(endpoint_spaces) != required_ids:
            raise ValueError("atomic endpoint proof is incomplete")
        content_spaces = {}
        for _kind, node_id, space in content["nodes"]:
            if node_id in content_spaces and content_spaces[node_id] != space:
                raise ValueError("atomic content node spaces differ")
            content_spaces[node_id] = space
        if any(node_id in content_spaces and content_spaces[node_id] != space for node_id, space in endpoint_spaces.items()):
            raise ValueError("atomic endpoint differs from content space")
        if any(endpoint_spaces[key[1]] != key[0] or endpoint_spaces[key[4]] != key[3] for key in registry["edges"]):
            raise ValueError("atomic registry edge spaces differ")
        return value
    except (ValueError, TypeError, KeyError) as exc:
        raise delete_journal.DeletePackJournalConflict("atomic delete evidence is invalid") from exc


class RegisteredPackError(RuntimeError):
    """등록부 밖 id의 삭제가 등록 행을 만났다."""


def _atomic_delete_predecessor(conn, pack_name, incarnation):
    """이전 삭제 이력이 있는 같은 세대는 새 원자 삭제에서 거부한다."""
    rows = conn.execute(
        "SELECT state FROM pack_delete_operations WHERE pack_id=? AND incarnation=?",
        (pack_name, incarnation),
    ).fetchall()
    if any(row[0] == "pending" for row in rows):
        raise delete_journal.DeletePackJournalPending("pack deletion is pending")
    if rows:
        raise delete_journal.DeletePackJournalConflict("pack incarnation has prior deletion history")
    if conn.execute("SELECT 1 FROM pack_delete_active WHERE pack_id=?", (pack_name,)).fetchone():
        raise delete_journal.DeletePackJournalConflict("active delete pointer exists")
    return None


def _other_vector_collections(conn, vec_table):
    """설정한 벡터 표 밖의 가상 표. (따옴표를 씌운 이름, 소문자로 접은 열 이름)을 낸다."""
    from sqlalchemy.dialects.sqlite import dialect

    from opencrab.stores._single_file import ascii_identifier

    tables = [(row[1], row[2]) for row in conn.execute("PRAGMA main.table_list") if row[0] == "main"]
    if not any(ascii_identifier(name) == ascii_identifier(vec_table) and kind == "virtual" for name, kind in tables):
        raise RuntimeError("selected vector collection metadata is missing")
    quote = dialect().identifier_preparer.quote_identifier
    for table, kind in tables:
        if kind != "virtual" or ascii_identifier(table) == ascii_identifier(vec_table):
            continue
        columns = [row[1] for row in conn.execute(f"PRAGMA main.table_xinfo({quote(table)})")]
        if not columns:
            raise RuntimeError("vector collection metadata is missing")
        yield quote(table), {ascii_identifier(column) for column in columns}


def _refuse_other_vector_collections(conn, vec_table, pack_name):
    """설정한 벡터 표 밖에 이 팩의 행이 있으면 거부한다. 삭제와 그 계획이 함께 쓴다."""
    for table, columns in _other_vector_collections(conn, vec_table):
        if "pack_id" in columns and conn.execute(
                f"SELECT 1 FROM main.{table} WHERE pack_id=? LIMIT 1", (pack_name,)).fetchone():
            raise RuntimeError("another vector collection contains pack records")


def _atomic_single_file_delete(shared, sql, principal, pack_name, graph, docs, vec, resume, lock_timeout,
                               *, review=None, unregistered=False):
    """외부 저널 없이 삭제와 세대 종료를 한 번에 커밋한다.

    ``unregistered``는 등록 행이 없는 팩 id를 지운다(#179). 세대를 여기서 정하고, 등록 행은 삭제 트랜잭션
    안에서만 만든다.
    """
    import uuid

    from opencrab.locking import write_lock

    if shared.in_unit_of_work or shared.connection().in_transaction:
        if shared.in_unit_of_work:
            shared.mark_rollback_only()
        raise RuntimeError("atomic delete requires a separate transaction")
    if unregistered:
        incarnation = uuid.uuid4().hex
    else:
        with shared.unit_of_work():
            authorize_delete(sql, principal, pack_name)
            incarnation = shared.pack_incarnation(pack_name)
    if resume:
        raise delete_journal.DeletePackJournalConflict("atomic deletion cannot resume; inspect the completed operation")
    root = str(Path(shared.db_path).resolve().parent)
    with write_lock(root, timeout=lock_timeout):
        with file_lock(delete_journal.lock_filename(pack_name), root, timeout=lock_timeout):
            with delete_journal.journal_lock(root, timeout=lock_timeout):
                path = delete_journal.journal_path(root, pack_name)
                if path.exists() or path.is_symlink():
                    raise delete_journal.DeletePackJournalConflict("external deletion journal exists")
                journal = {"operation_id": uuid.uuid4().hex, "incarnation": incarnation}
                return _apply_single_file_delete(shared, sql, principal, pack_name, journal, graph, docs, vec,
                                                 atomic=True, review=review, unregistered=unregistered)


def _apply_single_file_delete(shared, sql, principal, pack_name, journal, graph, docs, vec, *, atomic=False,
                              review=None, unregistered=False):
    """검증한 삭제 작업의 모든 저장소 변경과 완료 상태를 함께 커밋한다."""
    from opencrab.stores import _node_bm25_sqlite, _source_fts_sqlite

    if shared.in_unit_of_work:
        shared.mark_rollback_only()
        raise RuntimeError("delete apply requires a separate transaction")
    if any(getattr(store, "shared_file", None) is not shared for store in (graph, docs, vec, sql)):
        raise RuntimeError("delete stores do not share the same SQLite file")
    with shared.unit_of_work(safe_log=review is not None) as conn:
        if unregistered:
            # 이 트랜잭션이 끝날 때 없어지는 등록 행이다. 있는 행은 지우지 않는다. 되돌리면 함께 사라진다.
            from opencrab.pack.ownership import PACK_STATUS_CREATING, _insert_pack

            if not _insert_pack(sql, pack_name, principal.user_id, None, None, None, status=PACK_STATUS_CREATING,
                                incarnation=journal["incarnation"]):
                raise RegisteredPackError("pack is registered")
        authorize_delete(sql, principal, pack_name)
        if atomic:
            shared.require_write_layout(node_indexes=True, graph=graph, docs=docs, vec=vec)
            if shared.pack_incarnation(pack_name) != journal["incarnation"]:
                raise RuntimeError("delete pack incarnation changed")
            predecessor = _atomic_delete_predecessor(conn, pack_name, journal["incarnation"])
            _refuse_other_vector_collections(conn, vec._table, pack_name)
            conn.execute(
                "INSERT INTO pack_delete_operations(operation_id,pack_id,incarnation,predecessor,state) VALUES (?,?,?,?,'pending')",
                (journal["operation_id"], pack_name, journal["incarnation"], predecessor),
            )
        shared.validate_delete_operation(pack_name, journal["incarnation"], journal["operation_id"])
        if not all((graph.available, docs.available, vec.available)):
            raise RuntimeError("delete store is unavailable")
        rows = delete_rows.find(conn, pack_name)
        scope = _single_file_delete_scope(conn, pack_name, graph, docs, vec, rows,
                                          **({"atomic": True, "unregistered": unregistered} if atomic else {}))
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pack_delete_active'"
        ).fetchone():
            if not atomic:
                _single_file_delete_history_references(conn, pack_name, scope, journal["incarnation"])
        confirmation = _independent_single_file_delete_keys(conn, pack_name, vec, rows, atomic=atomic)
        registry = _atomic_delete_registry_keys(conn, scope) if atomic else None
        if set(scope) != set(confirmation) or any(set(map(tuple, scope[kind])) != confirmation[kind] for kind in scope):
            raise RuntimeError("delete scope changed before mutation")
        if review is not None:
            review.before(conn, scope, rows)
        # 행을 잃는 다른 팩(#504). 범위에 그 엣지와 노드 문서의 키가 모두 있다.
        owner = graph._dialect.json_get_safe("properties", "pack_id")
        changed_packs = sorted({row[0] for sql_text, keys in (
            (f"SELECT {owner} FROM graph_edges WHERE from_id=? AND relation=? AND to_id=?", scope["edges"]),
            (f"SELECT {owner} FROM doc_nodes WHERE space=? AND node_id=?", scope["doc_twins"]),
        ) for key in keys for row in conn.execute(sql_text, key)
            if isinstance(row[0], str) and row[0] and row[0] != pack_name})
        # 판본 이력을 먼저 지운다(#808 계약 11.1절). 그 뒤 구성 행은 보호 대상이 아니다.
        from opencrab.versions.owned import delete_pack_versions

        delete_pack_versions(conn, pack_name)
        for space, node_id in scope["doc_twins"] + scope["doc_extras"]:
            if conn.execute("DELETE FROM doc_nodes WHERE space=? AND node_id=?", (space, node_id)).rowcount != 1:
                raise RuntimeError("node document deletion could not be confirmed")
            if docs._node_bm25_ok:
                with shared.joined_tx():
                    _node_bm25_sqlite.reindex_key(conn, docs._row_to_node, space, node_id)
        for (node_id,) in scope["vectors"]:
            if conn.execute(f"DELETE FROM {vec._table} WHERE node_id=? AND pack_id=?", (node_id, pack_name)).rowcount != 1:
                raise RuntimeError("vector deletion could not be confirmed")
        for (source_id,) in scope["sources"]:
            if conn.execute("DELETE FROM doc_sources WHERE source_id=?", (source_id,)).rowcount != 1:
                raise RuntimeError("source deletion could not be confirmed")
            conn.execute("DELETE FROM doc_source_integrity WHERE source_id=?", (source_id,))
            if docs._fts_ok:
                _source_fts_sqlite.delete_tracked(conn, source_id)
        for from_id, relation, to_id in scope["edges"]:
            if conn.execute(
                "DELETE FROM graph_edges WHERE from_id=? AND relation=? AND to_id=?",
                (from_id, relation, to_id),
            ).rowcount != 1:
                raise RuntimeError("graph edge deletion could not be confirmed")
        for node_type, node_id, _space in scope["nodes"]:
            if conn.execute("DELETE FROM graph_nodes WHERE node_type=? AND node_id=?", (node_type, node_id)).rowcount != 1:
                raise RuntimeError("graph node deletion could not be confirmed")
        checks = {
            "nodes": "SELECT 1 FROM graph_nodes WHERE node_type=? AND node_id=?",
            "edges": "SELECT 1 FROM graph_edges WHERE from_id=? AND relation=? AND to_id=?",
            "doc_twins": "SELECT 1 FROM doc_nodes WHERE space=? AND node_id=?",
            "doc_extras": "SELECT 1 FROM doc_nodes WHERE space=? AND node_id=?",
            "sources": "SELECT 1 FROM doc_sources WHERE source_id=?",
            "vectors": f"SELECT 1 FROM {vec._table} WHERE node_id=?",
        }
        for kind, query in checks.items():
            for key in scope[kind]:
                params = key[:2] if kind == "nodes" else key
                if conn.execute(query, params).fetchone() is not None:
                    raise RuntimeError("pack deletion has remaining records")
        rows = delete_rows.find(conn, pack_name)
        remaining = _single_file_delete_scope(conn, pack_name, graph, docs, vec, rows,
                                              **({"atomic": True, "unregistered": unregistered} if atomic else {}))
        if any(remaining[kind] for kind in ("nodes", "doc_extras", "sources", "vectors", *(('edges',) if atomic else ()))):
            raise RuntimeError("pack deletion left owned records")
        result = [len(scope["doc_extras"]) + len(scope["nodes"]), len(scope["sources"]), len(scope["vectors"])]
        evidence = _single_file_delete_evidence(journal["operation_id"], journal["incarnation"], result, scope)
        if atomic:
            _atomic_delete_registry(conn, registry)
            for space, node_id in registry["nodes"]:
                if conn.execute("SELECT 1 FROM ontology_nodes WHERE space=? AND node_id=?", (space, node_id)).fetchone():
                    raise RuntimeError("delete registry node remains")
            for key in registry["edges"]:
                if conn.execute("SELECT 1 FROM ontology_edges WHERE from_space=? AND from_id=? AND relation=? AND to_space=? AND to_id=?", key).fetchone():
                    raise RuntimeError("delete registry edge remains")
            payload = {"mode": "atomic", "pack_id": pack_name, "content": evidence, "registry": registry}
            encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            evidence = {**payload, "sha256": hashlib.sha256(encoded.encode()).hexdigest()}
            _verify_atomic_delete_evidence(json.dumps(evidence), journal["operation_id"], journal["incarnation"], result, pack_name)
            deleted_ids = {node_id for _kind, node_id, _space in scope["nodes"]}
            for space, node_id in registry["endpoints"]:
                if node_id in deleted_ids:
                    continue
                row = conn.execute("SELECT properties,space_id FROM graph_nodes WHERE node_id=?", (node_id,)).fetchone()
                if row is None or _atomic_delete_space(*row) != space:
                    raise delete_journal.DeletePackJournalConflict("atomic external endpoint differs from graph space")
        if scope["vectors"]:
            _invalidate_vec_ann(vec)
        changed = conn.execute(
            "UPDATE pack_delete_operations SET state='committed', result_json=?, evidence_json=? "
            "WHERE operation_id=? AND pack_id=? AND incarnation=? AND state='pending'",
            (json.dumps(result), json.dumps(evidence), journal["operation_id"], pack_name, journal["incarnation"]),
        ).rowcount
        if changed != 1:
            raise RuntimeError("delete operation changed during transaction")
        for changed in changed_packs if atomic or not any(result) else (pack_name, *changed_packs):
            record_pack_write(sql, changed, ingested=False)
        if atomic:
            conn.execute("DELETE FROM pack_delete_active WHERE pack_id=? AND incarnation=?", (pack_name, journal["incarnation"]))
            if conn.execute("DELETE FROM packs WHERE pack_id=? AND incarnation=?", (pack_name, journal["incarnation"])).rowcount != 1:
                raise RuntimeError("delete pack registry changed")
        if review is not None:
            review.after(conn, rows)
    return tuple(result)


def _resume_single_file_delete(shared, sql, principal, pack_name, data_dir, journal, graph, docs, vec):
    """삭제 작업의 DB 상태와 저널을 대조해 명시적 재개를 수행한다."""
    with shared.unit_of_work() as conn:
        authorize_delete(sql, principal, pack_name)
        row = conn.execute(
            "SELECT p.incarnation, o.incarnation, o.state, o.result_json, o.evidence_json "
            "FROM packs p JOIN pack_delete_operations o ON o.pack_id=p.pack_id "
            "WHERE p.pack_id=? AND o.operation_id=?",
            (pack_name, journal["operation_id"]),
        ).fetchone()
        if row is None or row[0] != journal["incarnation"] or row[1] != journal["incarnation"]:
            raise delete_journal.DeletePackJournalConflict("delete operation identity differs")
        state, result_json, evidence_json = row[2], row[3], row[4]
        if state == "pending":
            if journal["state"] != "pending" or result_json is not None or evidence_json is not None:
                raise delete_journal.DeletePackJournalConflict("pending delete states differ")
        elif state == "committed":
            try:
                result = json.loads(result_json)
            except (TypeError, ValueError) as exc:
                raise delete_journal.DeletePackJournalConflict("delete result is invalid") from exc
            if not isinstance(result, list) or len(result) != 3 or any(type(n) is not int or n < 0 for n in result):
                raise delete_journal.DeletePackJournalConflict("delete result is invalid")
            if journal["state"] == "committed" and journal["result"] != result:
                raise delete_journal.DeletePackJournalConflict("delete results differ")
            keys = _verify_single_file_delete_evidence(
                evidence_json, journal["operation_id"], journal["incarnation"], result
            )
            checks = {
                "nodes": "SELECT 1 FROM graph_nodes WHERE node_type=? AND node_id=?",
                "edges": "SELECT 1 FROM graph_edges WHERE from_id=? AND relation=? AND to_id=?",
                "doc_twins": "SELECT 1 FROM doc_nodes WHERE space=? AND node_id=?",
                "doc_extras": "SELECT 1 FROM doc_nodes WHERE space=? AND node_id=?",
                "sources": "SELECT 1 FROM doc_sources WHERE source_id=?",
                "vectors": f"SELECT 1 FROM {vec._table} WHERE node_id=?",
            }
            for kind, query in checks.items():
                for key in keys[kind]:
                    params = key[:2] if kind == "nodes" else key
                    if conn.execute(query, params).fetchone() is not None:
                        raise delete_journal.DeletePackJournalConflict("committed deletion has remaining records")
            remaining = _single_file_delete_scope(conn, pack_name, graph, docs, vec)
            if any(remaining[kind] for kind in ("nodes", "doc_extras", "sources", "vectors")):
                raise delete_journal.DeletePackJournalConflict("committed deletion has remaining records")
        else:
            raise delete_journal.DeletePackJournalConflict("delete operation state is invalid")
    if state == "pending":
        result = list(_apply_single_file_delete(shared, sql, principal, pack_name, journal, graph, docs, vec))
    completed = {**journal, "state": "committed", "result": result}
    delete_journal.save_journal(data_dir, pack_name, completed)
    return tuple(result)


def _single_file_delete(shared, sql, principal, pack_name, graph, docs, vec, resume, lock_timeout):
    """팩 잠금 아래 삭제 예약과 명시적 재개를 처리한다."""
    with file_lock(delete_journal.lock_filename(pack_name), timeout=lock_timeout):
        authorize_delete(sql, principal, pack_name)
        data_dir = lock_data_dir()
        journal = delete_journal.load_journal(data_dir, pack_name, schema=2)
        if journal is None:
            pending = shared.connection().execute(
                "SELECT 1 FROM pack_delete_operations WHERE pack_id=? AND state='pending'", (pack_name,)
            ).fetchone()
            if pending is not None:
                raise delete_journal.DeletePackJournalConflict("pending operation has no journal")
            journal = _start_single_file_delete(shared, sql, principal, pack_name, data_dir)
        else:
            identity = shared.connection().execute(
                "SELECT p.incarnation, o.incarnation, o.state FROM packs p "
                "JOIN pack_delete_operations o ON o.pack_id=p.pack_id "
                "WHERE p.pack_id=? AND o.operation_id=?",
                (pack_name, journal["operation_id"]),
            ).fetchone()
            if identity is None or identity[0] != journal["incarnation"] or identity[1] != journal["incarnation"]:
                raise delete_journal.DeletePackJournalConflict("delete operation identity differs")
            if identity[2] not in ("pending", "committed") or (identity[2] == "pending" and journal["state"] != "pending"):
                raise delete_journal.DeletePackJournalConflict("delete states differ")
            if not resume:
                raise delete_journal.DeletePackJournalPending("pack deletion journal exists; specify resume")
        return _resume_single_file_delete(shared, sql, principal, pack_name, data_dir, journal, graph, docs, vec)


def delete_unregistered_pack(pack_name: str, graph, docs, vec, *, sql, review: Any) -> tuple[int, int, int]:
    """등록 행이 없는 팩 id의 내용을 지운다(#179). 단일 SQLite 파일에서만 된다.

    잠금과 삭제 본체는 ``delete_pack``과 같다. 등록 행이 있으면 상태와 무관하게 거부한다. 저장소 파일을 다루는
    운영자의 경로다. 원격 호출자에게 내놓지 않는다.
    """
    require_live_data("delete_unregistered_pack")
    principal = _require_bound_principal()
    if not is_single_file(graph, docs, vec, sql):
        raise RuntimeError("an unregistered pack id can be deleted in the single SQLite file only")
    return _atomic_single_file_delete(sql.shared_file, sql, principal, pack_name, graph, docs, vec, False, None,
                                      review=review, unregistered=True)


def delete_pack(
    pack_name: str,
    graph,
    docs,
    vec,
    *,
    sql,
    resume: bool = False,
    lock_timeout: float | None = None,
    review: Any = None,
) -> tuple[int, int, int | None]:
    """기존 팩 노드·엣지(cascade)·청크를 삭제. 반환: (node_del, chunk_sql_del, chunk_vec_del)

    ``review``는 단일 SQLite에서만 받는다(#178). ``before(conn, scope, rows)``는 지울 행을 정한 뒤 첫 삭제 앞에서,
    ``after(conn, rows)``는 확정하기 앞에서 같은 트랜잭션으로 부른다. ``rows``는 그때 고른 후보 행이다
    (``delete_rows.find``). 예외를 던지면 전부 되돌린다.

    지원 단일 SQLite에서는 콘텐츠와 등록부, 팩 세대 및 완료 이력을 함께 커밋한다.
    외부 저널은 만들지 않는다. ``resume=True``는 새 삭제를 시작하지 않고 거부한다.
    기존 외부 저널과 미해결 예약은 보존한 채 거부한다. 판본을 설치한 PostgreSQL은 판본 유무와 무관하게
    팩 등록부와 콘텐츠를 함께 지운다. 아래 축별 재개 설명은 다섯 파일과 판본 미설치 PG에 적용한다.

    **`chunk_vec_del` 은 `int | None` 이다.** `0` 은 "0건 지웠다"(대상이 없었거나 삭제를
    시도하지 않았다), `None` 은 **"몇 개가 지워졌는지 확인할 수 없다"** 다 — 같은 모듈의
    `pack_live_counts()["vectors"]`·`_live_vec_ids()` 와 같은 어휘다. 이 둘을 섞으면
    일부만 지워진 삭제가 "전량 삭제"로 보고된다(#165). 소비자는 `None` 을 수로 쓰지 말고
    재조회하거나 수동 확인해야 한다.

    **이 함수는 벡터 스토어에 대한 배타 접근을 전제한다.** 동시 writer 가 있으면 삭제
    자체가 이미 불완전하다(삭제 뒤에 들어온 벡터는 남는다). 프로세스 **간** 창은
    호출자가 `write.lock` 으로 막는다.

    **재개 저널(#327).** 이 함수 전체를
    `file_lock(delete_journal.lock_filename(pack_name))` 로 감싼다. 4축을 `node_twin_loop`,
    `vectors`, `doc_node_extra_and_sources`, `graph_nodes` 순서로 실행하고 각각을
    `{done, ...}` 으로 저널에 원자 기록하고, `done` 하나로만 재실행 여부를 정한다
    (`count`/`clean` 이 있어도 그것만으로 건너뛰지 않는다). `node_twin_loop` 이 `done`
    이 아니면 `graph_nodes` 축에 진입하지 않는다(doc 트윈 삭제가 개별 실패를 삼키고
    진행하므로 graph 삭제가 먼저 나가면 doc 없이 고아가 될 수 있다).

    **벡터는 소유 행보다 먼저 지운다(#640).** `vectors` 축 자신은 다른 축을 기다리지
    않는다. 대신 `vectors` 가 `done` 이 아니면 doc_sources 삭제와 `graph_nodes` 축이
    기다린다. 종전 순서(그래프와 doc_sources 먼저)는 중단이나 벡터 실패 뒤 그래프 노드
    없는 노드 벡터와 원본 없는 청크 벡터를 남겼고, 하이브리드 질의의 벡터 레그가 그
    행을 canonical `node_not_found` 결과로 냈다. `doc_node_extra_and_sources` 축의
    doc_nodes 일괄 삭제는 벡터의 소유 행이 아니므로 기다리지 않는다. 그 축의 `done` 은
    doc_sources 삭제까지 실행했을 때만 참이다. 계약 서술:
    `docs/pack-contract-layer.md` 의 6-2절.

    **완료(`done=True`) 축도 무조건 스킵하지는 않는다(PR #360 리뷰 지적 1/2).**
    `done` 플래그를 영구 신뢰하면, 완료 이후 새로 들어온 `doc_nodes`/`doc_sources`
    행이나 연결이 복구된 벡터스토어의 잔존 벡터를 영원히 건너뛴다. 그래서 매 호출
    "무해한 읽기"로 `doc_node_extra_and_sources`(고아 `doc_nodes` 포함) 축의 라이브
    카운트를 다시 재고, 하나라도 남아 있으면 `done=True` 라도 축을 재시도한다.
    `vectors` 축은 `_vec_shape()`(모양)와 `available`(속성)로 "모양은 있는데
    지금 `available` 이 아니다"(연결 실패 등, 리뷰 지적 2)를 잡아 재시도
    대상으로 남긴다. **더해서 `done=True`·`available=True` 인 축도 라이브
    ID 존재 검사(`_live_vec_ids`)를 한 번 더 실행해, 완료 이후 이 팩에
    재유입된 벡터가 있으면 재진입한다(#327 재리뷰 P1)** — 다른 세 축과
    대칭이다. 이 존재 검사 자체가 실패하면(핸들 접근 예외 등) "확인 불가"로
    보고 재시도 대상에 남긴다 — 조회를 아예 안 하는 경우는 없다. v3
    addendum 이 도입했던 "이미 완료·available 한 벡터스토어는 매 재개마다
    재조회하지 않는다"는 성능 트레이드오프는 파기했다 — 그 교환이 완전
    삭제 계약을 깨뜨린다는 것이 이후 리뷰에서 드러났다.

    저널이 있으면 기본은 **탐지·보고뿐**이다(`DeletePackJournalPending`, 무쓰기).
    `resume=True` 를 명시해야 완주한다. 저널 생성 시점에 팩 동일성 스냅샷(레지스트리
    행의 `created_at`)을 남겼다면, 재개 시점에 `created_at` 이 다르면(부정 신호)
    `resume=True` 라도 `DeletePackJournalConflict` 로 거부한다. 자동 재개는 없다.
    모든 재개는 운영자의 명시 확인을 요구한다.

    **완료 정리(#682).** 한 호출이 정상 종료하면서 네 축을 모두 `done` 으로 두면 반환
    전에 저널을 지운다(새 삭제와 재개 모두). 같은 팩의 다음 삭제는 저널 없이 시작한다.
    축 하나라도 `done` 이 아니면 저널을 남긴다. 진입에서 읽은 저널은 모든 축이 `done`
    이어도 위 규칙(기본 보고, 명시 재개)을 따른다. 재개 도중 죽은 저널도 모든 축이 참일
    수 있어 완료로 접지 않는다.

    **소유권 인가(#434).** `sql` 은 키워드 전용 필수 인자다(등록부 `SQLStore`).
    진입에서 `require_live_data`, principal 확인, `write_gate.authorize_delete` 순으로
    건 뒤에야 잠금 파일, 저널, 스토어에 닿는다. 잠금을 잡은 뒤 저널을 읽기 전에 한 번
    더 건다. 소유자는 팩 상태와 무관하게 지울 수 있다(`creating`/`partial` 팩의 잔재를
    회수하는 운영자 경로다). 비소유자는 공개 여부와 무관하게 미완성 팩을 못 보고
    (`PackNotFoundError`), ready 팩은 지우지 못한다. 등록부 행이 사라진 팩의 재개는
    이제 `DeletePackJournalConflict` 가 아니라 `PackNotFoundError` 로 먼저 끝난다.
    호출자는 넘긴 스토어가 속한 등록부 `SQLStore` 를 `sql` 로 넘긴다. 이 함수는 두
    대상이 같은 팩 집합을 가리키는지 확인하지 않는다(다른 인가 축과 같은 호출자 책임).
    """
    require_live_data("delete_pack")
    principal = _require_bound_principal()
    authorize_delete(sql, principal, pack_name)
    if is_single_file(graph, docs, vec, sql):
        marker = sql.shared_file.connection().execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pack_delete_operations'"
        ).fetchone()
        if marker is not None:
            return _atomic_single_file_delete(
                sql.shared_file, sql, principal, pack_name, graph, docs, vec, resume, lock_timeout, review=review,
            )
    if review is not None:
        raise RuntimeError("a reviewed deletion requires the single SQLite file")
    # 비소유자는 스토어와 잠금 파일 및 저널에 닿기 전에 거부된다. 다른 데이터 디렉터리의 삭제도 여기서
    # 거부한다. 저널을 먼저 쓰면 이 디렉터리에 끝낼 수 없는 저널이 남는다(#947). 삭제 잠금과 저널은 대조한
    # 디렉터리에 둔다. 쥔 write.lock과 LOCAL_DATA_DIR이 다르면 그 잠금의 디렉터리다.
    check_data_dir(sql, graph, docs, vec)
    data_dir = write_lock_data_dir()
    pg_uow = getattr(sql, "_pg_uow", None)
    if pg_uow is not None and pg_uow.active:
        raise RuntimeError("delete_pack cannot run inside a PostgreSQL unit of work")
    _require_sql_hooks(graph, _GRAPH_SQL_HOOKS, "graph 스토어")
    _require_sql_hooks(docs, _DOC_SQL_HOOKS, "doc 스토어")

    with file_lock(delete_journal.lock_filename(pack_name), data_dir, timeout=lock_timeout):
        from opencrab.pack.ownership import PackNotFoundError
        from opencrab.versions import pg_delete, pg_schema

        # 판본을 설치한 PostgreSQL은 재인가 전에 세대를 읽는다. 원자 삭제는 이 세대의 팩만 지운다.
        version_state = pg_delete.prepare(graph, pack_name) if pg_delete.applies(graph) else None
        # 잠금을 기다리는 동안 소유권이 바뀌었을 수 있다. 저널을 읽기 전에 다시 건다.
        # 동일성 스냅샷도 이 검사가 돌려준 행에서 만든다(별도 조회로 갈라지지 않게).
        row = authorize_delete(sql, principal, pack_name)
        journal = delete_journal.load_journal(data_dir, pack_name)
        existed_before = journal is not None

        if version_state is not None:
            state, generation = version_state
            if state == pg_schema.VersionSchemaState.PARTIAL:
                raise RuntimeError('version schema is partially installed')
            if state == pg_schema.VersionSchemaState.INSTALLED:
                if existed_before or resume:
                    raise delete_journal.DeletePackJournalConflict('versioned deletion cannot resume a journal')
                if generation is None:
                    raise PackNotFoundError(pack_name)
                return pg_delete.delete(graph, docs, vec, sql, principal, pack_name, generation)

        current_identity = {"created_at": row["created_at"]}

        if journal is not None:
            if not resume:
                raise delete_journal.DeletePackJournalPending(
                    _delete_pack_pending_message(pack_name, journal, graph, docs, vec)
                )
            snapshot = journal.get("pack_identity")
            if snapshot is not None and (
                current_identity is None
                or current_identity["created_at"] != snapshot["created_at"]
            ):
                raise delete_journal.DeletePackJournalConflict(
                    f"팩 '{pack_name}' 의 동일성이 저널 생성 시점과 다르다(레지스트리 행이 "
                    "사라졌거나 created_at 이 다르다). 저널을 어떻게 처리할지 확인한 뒤 "
                    "다시 실행해라."
                )
        else:
            journal = {
                "schema": delete_journal.JOURNAL_SCHEMA,
                "pack_identity": current_identity,
                # 4축 모두 자리표시자로 미리 채운다 — 그래야 이후 어느 축이든 실제로
                # 실행되기 전에 죽어도(예: node_twin_loop 커밋 직후 SIGKILL) 재조회가
                # `journal["axes"]["graph_nodes"]` 구독에서 KeyError 를 만나지 않는다.
                # done 은 항상 False 로 시작하고, 실제 커밋(`_commit_axis`)이 전체
                # 항목을 덮어써 최종 값을 결정한다.
                "axes": {name: {"done": False} for name in _DELETE_JOURNAL_AXES},
            }
            delete_journal.save_journal(data_dir, pack_name, journal, **({"timeout": lock_timeout} if lock_timeout is not None else {}))

        resumed = existed_before   # 저널이 이번 호출 전부터 있었으면 이전 부분 실행이 있었다
        axes = journal["axes"]

        def _axis_done(name: str) -> bool:
            return axes.get(name, {}).get("done") is True

        def _commit_axis(name: str, entry: dict) -> None:
            axes[name] = entry
            delete_journal.save_journal(data_dir, pack_name, journal, **({"timeout": lock_timeout} if lock_timeout is not None else {}))

        def _removed(count: int | None, others=()) -> None:
            # #504: 등록부 행이 남는 배치다. 지운 자리마다 남겨서 도중에 멈춘 삭제도 반영한다.
            # None은 몇 개를 지웠는지 모르는 벡터 삭제다. 지웠을 수 있으므로 남긴다.
            for changed in ([row] if count != 0 else []) + [r for r in other_rows if r["pack_id"] in others]:
                record_pack_write(sql, changed["pack_id"], ingested=False, row=changed)

        # ── graph_nodes/node_twin_loop 공용 조회: pack_id == pack_name 인 노드 ──
        #
        # **레거시 `source` 폴백은 정확일치여야 한다.** `LIKE '%{pack}%'` 였을 때
        # 한 팩 이름이 다른 팩 이름의 **부분 문자열**이면 경계를 넘었다 — `pack-a` 를
        # 지우면 `pack_id` 가 `pack-a-v2` 인 노드까지 삭제되고 엣지가 cascade 로 따라간다
        # (재현: 그 노드의 레거시 `source` 가 "pack-a-legacy-dump" 이면 걸린다, 2026-08-11).
        # **삭제는 되돌릴 수 없다** — 경계 판정을 문자열 포함으로 하면 안 되는 자리다.
        #
        # **회수(reclaim) 술어를 `pack_id` 단일 소유 키로 좁힌다.** 한동안 `source`/
        # `source_id`/`pack` 까지 OR 로 넓게 봤는데, 그 세 키는 이 노드의 **소유**를
        # 말하지 않는다.
        #   - `source`/`source_id`: `transform_node` 가 입력의 외래 `source`/`source_id`
        #     를 properties 에 **보존**한다(`normalize.py:297-301` 이 NODE_STRUCT_KEYS
        #     밖 키를 그대로 병합). 그것을 회수 키로 두면 `pack_id` 가 다른 팩인 행이
        #     엉뚱한 `delete_pack('A')` 호출에 걸린다 — 소유 키가 아니다.
        #   - `pack`: 생산자가 `pack` 을 `pack_id` 와 **같은 값으로만** 쓴다
        #     (`normalize.py:308-309`). 넓혀도 회수 범위가 한 행도 안 늘고, rename 이
        #     `pack` 을 갱신 안 해 생기는 stale alias 를 오히려 회수 술어가 보게 만든다.
        # 대사(reconcile) 술어(COUNT_SQL·live_pack_state)와 폭이 다른 것은 의도다 —
        # `docs/pack-contract-layer.md` 의 회수/대사 분리 서술과 일치시킨다.
        #
        # 매 호출마다 다시 조회한다(축이 이미 done 이라 안 쓰여도 무해한 읽기다) —
        # 재개 실행에서는 이전 실행이 이미 지운 행이 빠진 채로 돌아온다.
        # issue #415: json_get_safe -- one syntactically malformed properties
        # row must not crash this whole delete_pack node scan.
        space_expr = graph._dialect.json_get_safe("properties", "space")
        node_pack_pred = _json_str_eq(graph._dialect, "properties", "pack_id", "pack")
        rows = graph._fetch_all(
            f"""
            SELECT node_type, node_id, COALESCE({space_expr}, 'concept') AS space
            FROM {graph._table('graph_nodes')}
            WHERE {node_pack_pred}
            """,
            {"pack": pack_name},
        )

        def _others():
            edges, twins = _other_owner_map(
                graph, docs, {(space, node_id) for _type, node_id, space in rows}, pack_name)
            return edges, twins, _pack_rows(sql, set(twins.values()).union(*edges.values()))

        edge_owners, twin_owners, other_rows = _read_for_times(sql, _others, ({}, {}, []))

        # ── 드리프트 감지용 라이브 카운트(PR #360 리뷰 지적 1) ──
        #
        # done=True 저널을 무조건 신뢰하면, 완료 이후 새로 들어온 doc_nodes/
        # doc_sources 행이나 연결이 복구된 벡터스토어의 잔존 벡터를 영원히
        # 건너뛰고 "재개 완료"만 보고한다. 아래 값들은 축이 이미 done 이라도
        # 매 호출 다시 구해 "done 인데 실제로 남아 있다"를 잡는다 — 위 `rows`
        # 와 같은 "무해한 읽기" 관례를 따른다.
        #
        # doc_node_extra_and_sources 축은 doc_sources 뿐 아니라 고아 doc_nodes 도
        # 지운다(아래 축 2 본문). `pack_live_counts()["docs"]` 는 doc_sources 만
        # 세므로 doc_nodes 만의 드리프트는 그 값으로는 안 보인다(설계검증 v1
        # 반례 B) — 축 2 본문과 동일한 술어로 doc_nodes 를 따로 센다.
        live_docs = docs._row_get(
            docs._fetch_one(
                build_count_sql(docs._dialect, doc_table=docs._table)["docs"],
                {"pack": pack_name},
            ),
            "n",
        )
        doc_nodes_pred = _json_str_eq(docs._dialect, "properties", "pack_id", "pack")
        doc_nodes_live = docs._row_get(
            docs._fetch_one(
                f"SELECT COUNT(*) AS n FROM {docs._table('doc_nodes')} WHERE {doc_nodes_pred}",
                {"pack": pack_name},
            ),
            "n",
        )

        # vectors 축의 완료 판정은 `available`/`_vec_shape` 만으로 끝나지
        # 않는다. `done=True`·`available=True`·모양 인식됨 조합이면, 아래에서
        # 뽑은 값을 그대로 캐시로 넘겨(추가 `.available` 읽기 없이)
        # `_live_vec_ids` 로 라이브 ID 전량을 한 번 더 조회한다(peek 블록,
        # 아래) — 완료 이후 이 팩에 재유입된 벡터가 있으면 재시도 대상으로
        # 되돌리기 위해서다(#327 재리뷰 P1). `pack_live_counts()` 의 vectors
        # 분기가 이미 `available=True` 면 실제 조회를 하고 있으므로(설계검증
        # v3 1라운드 반례), 여기서도 같은 조회를 한 번 더 하는 것은 새 원칙이
        # 아니라 다른 세 축·다른 함수와의 비대칭을 없애는 것이다. 조회 자체가
        # 실패하면(핸들 접근 예외 등) "확인 불가"로 보고 보수적으로 재시도
        # 대상에 넣는다 — 이 파일 전역의 "구조적 미지원 vs 확인 불가" 구분
        # (#165 R1/R2, #327 리뷰 P2)과 동형이다. v3 addendum 이 도입했던
        # "이미 완료·available 한 벡터스토어는 매 재개마다 재조회하지 않는다"
        # 는 성능 트레이드오프는 파기했다 — 그 교환이 완전 삭제 계약을
        # 깨뜨린다는 것이 이후 리뷰에서 드러났다(재리뷰 P1, 설계검증
        # v4/v5 DISAGREE 를 받아들인다).
        #
        # `available` 은 여기서 **호출당 정확히 한 번만** 읽어 캐시한다(#327
        # 리뷰 P2 실증 — 상태를 가진 property 가 여기서 한 번, 아래
        # `_delete_pack_vectors` 내부에서 다시 한 번 읽히면, 두 번째 접근이
        # 던지는 예외가 vectors 축이 저널에 커밋되기 전에 `delete_pack` 밖으로
        # 새 나간다. 앞선 축은 이미 커밋됐어도 vectors 축 자체는 시도됐다는
        # 기록조차 없이 유실된다). 캐시한 값을 `_delete_pack_vectors` 에 그대로
        # 넘기고, 그 함수는 더 이상 `vec.available` 을 읽지 않는다. 아래 peek
        # 블록도 같은 이유로 캐시된 모양(`backend=`)을 넘겨 `_live_vec_ids` 가
        # `.available` 을 다시 읽지 않게 한다.
        try:
            vec_available = bool(vec.available)
        except Exception:
            # [#327 리뷰 P2-2] 읽기 자체가 실패했다는 사실을 "정상적으로
            # available=False 라고 확인했다"와 뭉개면 안 된다 — 이 PR 이 이미
            # 세운 "구조적 미지원 vs 확인 불가" 구분(#165 R1/R2)을 이 값에도
            # 적용해 `None` sentinel 로 구분한다. `_delete_pack_vectors` 는
            # `None` 을 무조건 재시도 대상(갈래 0)으로 다룬다.
            vec_available = None
        try:
            _vec_shape_kind, _vec_shape_handle, _vec_shape_table = _vec_shape(vec)
            _vec_shape_probe_failed = False
        except Exception:
            # 모양 판별 자체가 실패했다 — "모양이 없다"(구조적 미지원)가 아니라
            # "확인 못 함"이다(#327 P2 가 세운 구분을 이 호출자 쪽 같은 값에
            # 적용, 재리뷰 지적 2 / 전수 스윕이 독립 확인). 뭉개서
            # `_vec_shape_kind = None` 으로만 두면 done=True+available=False
            # 조합에서 드리프트 판정 자체가 통째로 스킵된다.
            _vec_shape_kind = _vec_shape_handle = _vec_shape_table = None
            _vec_shape_probe_failed = True
        # `vec_available is None`(읽기 자체가 실패)이거나 모양 판별 자체가
        # 실패했으면 모양 판별 결과와 무관하게 무조건 드리프트로 잡는다 —
        # 그래야 이미 done=True 로 확정된 축도 재개 호출에서 다시 시도된다
        # (설계검증 r1 DISAGREE: `vec_available is None` 항이 없으면
        # `_vec_shape_kind is None` 인 조합에서 아래 식 전체가 `False`가 되어
        # 재확인 자체가 일어나지 않는다).
        vectors_drift = (
            vec_available is None
            or _vec_shape_probe_failed
            or (_vec_shape_kind is not None and vec_available is False)
        )

        if (
            not vectors_drift
            and vec_available
            and _vec_shape_kind is not None
            and _axis_done("vectors")
        ):
            # 이미 done=True·available=True 인 vectors 축도, 완료 이후
            # 재유입된 라이브 벡터가 있으면 재진입한다(#327 재리뷰 P1) —
            # doc_node_extra_and_sources/node_twin_loop/graph_nodes 축과 동일한
            # "done 이어도 무해한 존재 확인으로 드리프트를 재검사" 패턴을
            # vectors 축에도 맞춘다.
            #
            # `backend=` 로 이미 위에서 뽑은 모양(kind/handle/table)을 그대로
            # 넘긴다 — `_live_vec_ids` 가 기본 경로(`_vec_backend(vec)`)로 가면
            # `vec.available` 을 다시 읽어 호출당 정확히 한 번 규율(#327 P2)을
            # 어긴다. `_vec_shape_kind is not None` 을 이미 위에서 확인했으므로
            # 이 튜플은 `_vec_backend` 가 `available=True` 일 때 내는 것과
            # 같다.
            #
            # 조회 자체가 실패하면(핸들 접근 예외 등) "확인 불가"다 — 이 파일
            # 전역에서 "재시도 대상"으로 통일한 것과 동형이다(갈래 0, P2, 위
            # 호출자 보강). 강제 재시도는 `delete_pack` 안에 루프를 만들지
            # 않는다 — 재개는 호출자가 명시적으로 다시 부른다.
            try:
                live_ids = _live_vec_ids(
                    vec, pack_name,
                    backend=(_vec_shape_kind, _vec_shape_handle, _vec_shape_table),
                )
            except Exception:
                vectors_drift = True
                log.warning(
                    "라이브 벡터 존재 확인 실패(%s) — 팩 %s 의 vectors 축을 "
                    "재시도 대상으로 남긴다", _safe_type_name(vec), pack_name)
            else:
                # `live_ids is None` — `_live_vec_ids` 자신이 구조적으로 열거를
                # 지원 안 하는 kind 라고 판정한 것(이미 위에서 확인한 shape 와
                # 같은 근거, 새 정보 아님) → 강제 재시도 없이 기존 done 유지.
                # 빈 집합이면 실제로 열거해 라이브 벡터가 없음을 **확인**한
                # 것이므로 `False` 가 맞다 — `None`(모른다)과 `set()`(0 이라고
                # 확인함)을 섞지 않는다.
                vectors_drift = bool(live_ids)

        # ── 1. node_twin_loop: doc 트윈 삭제. 개별 노드 실패는 삼키고 계속 진행하되
        # (기존 관용 계약 불변), 하나라도 삼켰으면 sticky 플래그로 done=False 를
        # 고정한다(#327 로컬 지적 7) — "예외 없이 루프가 끝났다"만으로 done 을
        # 정하면 개별 예외가 항상 삼켜지므로 그 조건이 거의 항상 참이 돼 결함을
        # 못 잡는다.
        # `or rows`: 축이 이미 done 이어도 `rows`(위 공용 조회)에 신규 노드가
        # 있으면 재진입한다 — 같은 팩이 재적재돼 그래프 노드가 새로 생긴 뒤
        # 재개(resume=True) 호출이 done 플래그만 보고 조용히 건너뛰면 그 신규
        # 노드의 doc 트윈이 영원히 안 지워진다(#327 재리뷰 P1, id 3947844473;
        # 상위 원지적 id 3946096629). doc_node_extra_and_sources/vectors 축과
        # 같은 드리프트 재검사 패턴이다. `docs.delete_node_doc` 은 이미 지워진
        # 대상에 멱등하므로 이미 처리된 노드를 다시 순회해도 무해하다. 이
        # 조건은 review-fix-design-v2.md 가 이미 제시하고 codex 가 AGREE 한
        # 설계 그대로다 — 구현 커밋(`2999bd8`)에서 누락됐던 것을 채운다.
        if not _axis_done("node_twin_loop") or rows:
            any_doc_failed = False
            own_twins, losers = 0, set()
            for _node_type, node_id, space in rows:
                try:
                    if docs.delete_node_doc(space, node_id):
                        owner = twin_owners.get((space, node_id))
                        own_twins += owner is None
                        losers |= {owner} - {None}
                except Exception:
                    any_doc_failed = True
            _removed(own_twins, losers)
            _commit_axis(
                "node_twin_loop",
                {"done": not any_doc_failed, "clean": not any_doc_failed},
            )

        # ── 2. vectors: 소유 행(그래프 노드, doc_sources)보다 먼저 지운다(#640) ──
        # 이 축 자신은 다른 축을 기다리지 않는다. 갈래는 `_vec_mode()` 가 정한다
        # (구조적 미지원/연결 실패/확인 불가/삭제 실행). 아래 doc_sources 삭제와
        # graph_nodes 축이 이 축의 done 을 기다린다. 종전에는 이 축이 마지막이라
        # 앞 축을 커밋한 뒤 멈추거나 이 축이 실패하면 주인 없는 벡터가 남았다.
        if not _axis_done("vectors") or vectors_drift:
            vec_skipped = False
            chunk_vec_del, kind, vec_confirmed = _delete_pack_vectors(
                pack_name, vec, vec_available
            )
            _removed(chunk_vec_del)
            _commit_axis(
                "vectors",
                {"done": vec_confirmed, "clean": vec_confirmed, "count": chunk_vec_del},
            )
        else:
            # 이미 done 인 축은 벡터스토어에 어떤 파괴적 호출도 하지 않으므로 이번
            # 실행의 확인 건수는 0이다(과거 count 를 재사용하면 §1 계약 위반,
            # #327 로컬 지적). 저널은 `kind`/`vec_available` 을 저장하지 않으므로
            # (축 항목 형태는 {done, clean, count} 뿐) 원래 갈래를 복원할 수 없다 —
            # 추측 대신 `vec_skipped` 로 중립 라벨("이전 완료")을 낸다(아래
            # `vec_backend` 조립 참고). `kind`/`vec_available` 자체는 이 분기에서
            # 더 이상 만들지 않는다.
            vec_skipped = True
            chunk_vec_del = 0
        vectors_done = _axis_done("vectors")

        # ── 3. doc_node_extra_and_sources: 고아 doc_nodes 와 doc_sources 행(청크, helper, FTS)을 삭제한다.
        # doc_nodes 일괄 삭제는 벡터를 기다리지 않는다(벡터의 소유 행이 아니다).
        # doc_sources 는 청크 벡터의 소유 행이므로 vectors 가 done 일 때만 지운다
        # (#640). 축의 done 은 doc_sources 삭제까지 실행했을 때만 참이다.
        if not _axis_done("doc_node_extra_and_sources") or live_docs or doc_nodes_live:
            # (예: backfill이 생성한 dataset: 앵커 — graph_nodes cascade에서 누락됨)
            # 위 조회와 동일하게 `pack_id` 단일 소유 키만 본다(위 주석의
            # source/source_id/pack 제외 근거를 그대로 적용한다).
            # 조회 후 행별 삭제 대신 **집합 단위 DELETE 1문장** — 삭제 집합이 바로 위
            # graph_nodes 조회와 동일한 술어(`$.pack_id`)이므로 rowcount 가 행별 삭제
            # 총합과 등가다(게이트 ⑪, 실측 대조로 확인). 조회를 유지할 이유가 없다.
            dn_pack_pred = _json_str_eq(docs._dialect, "properties", "pack_id", "pack")
            doc_node_extra_del = docs._exec_write(
                f"DELETE FROM {docs._table('doc_nodes')} WHERE {dn_pack_pred}",
                {"pack": pack_name},
            )
            _removed(doc_node_extra_del)

            chunk_sql_del = 0
            if vectors_done:
                # metadata.pack_id == pack_name 이 소유 정본이고, metadata.source 는
                # pack_id 가 없을 때만 폴백으로 본다(레거시 source-만 문서 지원).
                # 무조건 OR 이면 혼합 태그 문서(pack_id="B", source="A")가 A 삭제에
                # 함께 지워진다(r13 #142 재리뷰) — `_doc_owner_pred` 참고.
                src_pred = _doc_owner_pred(docs._dialect)
                src_rows = docs._fetch_all(
                    f"SELECT source_id FROM {docs._table('doc_sources')} WHERE {src_pred}",
                    {"pack": pack_name},
                )
                src_ids = [docs._row_get(r, "source_id") for r in src_rows]

                for batch in _batched(src_ids):
                    # 삭제 경계의 예외는 이 함수 밖으로 전파된다.
                    delete_sources = getattr(docs, "delete_sources_with_state", None)
                    if not callable(delete_sources):
                        raise RuntimeError("doc store lacks source-state delete boundary")
                    deleted = delete_sources(batch)
                    chunk_sql_del += deleted
                    _removed(deleted)
            _commit_axis(
                "doc_node_extra_and_sources",
                {"done": vectors_done, "count": doc_node_extra_del + chunk_sql_del},
            )
        else:
            doc_node_extra_del = 0
            chunk_sql_del = 0

        # ── 4. 게이팅: node_twin_loop 과 vectors 가 done 이어야만 graph_nodes 축에 진입한다 ──
        # vectors: 노드 벡터가 남은 채 그래프 노드를 지우면 주인 없는 벡터가 된다(#640).
        # `or rows`: 위 node_twin_loop 축과 동일한 이유(#327 재리뷰 P1, id
        # 3947844473) — 신규 노드가 있으면 graph_nodes 축이 이미 done 이어도
        # 재진입해 삭제를 시도한다. 정상 가용 상태에서 이미 지워진 노드에 대한
        # `graph.delete_node` 는 예외 없이 False 를 반환하므로 재순회는
        # 무해하다(백엔드 연결 장애 자체는 이 전제의 범위 밖이며 capability
        # 예외로 별도 처리된다). review-fix-design-v2.md 가 이미 제시하고
        # codex 가 AGREE 한 설계 그대로이며, 구현 커밋(`2999bd8`)에서
        # 누락됐던 것을 채운다.
        node_del = doc_node_extra_del
        if (
            _axis_done("node_twin_loop")
            and vectors_done
            and (not _axis_done("graph_nodes") or rows)
        ):
            any_graph_failed = False
            graph_deleted = 0
            losers = set()
            for node_type, node_id, _space in rows:
                # delete_node: 노드 + 관련 엣지 cascade. bool을 돌려준다
                # (_sql_graph_base.py 4백엔드 통일 계약, "Returns True iff the node
                # itself was deleted") — 그 값을 보고서만 센다. cascade로 함께
                # 지워지는 엣지 수는 이 반환값에 없으므로 여기서 세지 않는다
                # (엣지는 별도 축).
                try:
                    deleted = graph.delete_node(node_type, node_id)
                except Exception as exc:
                    deleted = False
                    any_graph_failed = True
                    log.warning("노드 삭제 오류(%s) %s/%s: %s", pack_name, node_type, node_id, exc)
                if deleted:
                    graph_deleted += 1
                    losers |= edge_owners.get(node_id, set())
            _removed(graph_deleted, losers)
            node_del += graph_deleted
            _commit_axis("graph_nodes", {"done": not any_graph_failed, "count": graph_deleted})
        # elif _axis_done("graph_nodes"): 이미 done 인 축은 이번 호출에서 아무
        # 노드도 지우지 않았으므로 node_del 에 아무것도 더하지 않는다 — 저널의
        # 과거 count 를 이번 실행 확인 건수로 재사용하면 "재개 실행은 이번 실행
        # 확인 건수만 낸다"(§1) 계약을 어긴다(#327 로컬 지적, codex 1라운드 반례).
        # node_twin_loop 이나 vectors 가 done 이 아니면 graph_nodes 진입 없이 그냥
        # 지나간다. 남은 노드는 다음 resume=True 실행이 처리한다. 저널 생성 시점에
        # 이미 4축 전부 자리표시자(`{"done": False}`)로 채워 놓았으므로(위 journal
        # 초기화 참고) 여기서 다시 쓰지 않아도 `journal["axes"]["graph_nodes"]` 구독은
        # 안전하다.
        if not vectors_done and (rows or live_docs):
            log.warning(
                "벡터 축 미완(%s): 그래프 노드와 doc_sources 삭제를 보류했다. 벡터 "
                "백엔드를 확인한 뒤 resume=True 로 다시 실행해라(#640)", pack_name)

        # 이번 호출이 정상 종료하며 모든 축을 done 으로 두었으면 저널을 지운다(#682).
        # 남겨 두면 같은 팩의 다음 삭제가 resume 없이 언제나 Pending 으로 멈춘다.
        # 팩 잠금 안이라 같은 팩의 다른 삭제는 중간 상태를 보지 못한다. 정리 전에
        # 죽어 남은 완료 저널은 다음 호출이 다른 저널처럼 보고하고 resume 이 정리한다.
        # 정리 실패는 이미 커밋된 삭제 결과를 바꾸지 않으므로 경고만 남긴다.
        if delete_journal.is_complete(journal):
            try:
                delete_journal.clear_journal(
                    data_dir, pack_name,
                    **({"timeout": lock_timeout} if lock_timeout is not None else {}),
                )
            except OSError as exc:
                log.warning("삭제 저널 정리 실패(%s): %s", pack_name, _safe_str(exc))

        # 백엔드 이름은 `_vec_backend` 판별 결과에서 가져온다 — 종전엔 "sqlite-vec" 고정
        # 문자열이라 pgvector 로 돌아도 sqlite-vec 라고 찍혔다(#165). kind 를 그대로
        # 쓰고 표시명 매핑표를 만들지 않는다: `sql` 은 `_conn` 을 노출하는 아무 스토어나,
        # `sqlalchemy` 는 `_engine` 을 노출하는 아무 스토어나 잡으므로 sqlite-vec/pgvector
        # 로 옮겨 적는 순간 거짓이 될 수 있고, `_VEC_BACKEND_KINDS` 주석이 경고하는
        # "kind 를 분기하는 소비자"가 하나 더 느는 것이다.
        vec_backend = "이전 완료" if vec_skipped else (kind or ("미지원" if vec_available else "미가용"))
        vec_shown = chunk_vec_del if chunk_vec_del is not None else "미확인"
        resume_tag = "(재개) " if resumed else ""
        prior_unknown = " 이전 부분 실행이 있었으며 그 건수는 알 수 없음." if resumed else ""
        print(
            f"  [{pack_name}] {resume_tag}삭제: 노드+엣지 {node_del}개(doc_nodes 보강 {doc_node_extra_del}), "
            f"doc_sources {chunk_sql_del}개, 벡터({vec_backend}) {vec_shown}개."
            f"{prior_unknown}",
            flush=True,
        )
        return node_del, chunk_sql_del, chunk_vec_del


def live_pack_state(pack_name: str, graph, docs, vec) -> dict:
    """증분 대조용 라이브 상태 로드 (delete_pack과 동일한 접근 관례: 방언 중립 훅
    — `_fetch_all`/`_dialect.json_get`/`_table`, `_conn` 직접 접근 없음).

    반환 dict:
      nodes: {node_id: (node_type, space_id, props_dict)}
      chunks: {source_id: (text, metadata_dict)}
      edges: {(from_id, relation, to_id), ...}
      vec_ids: {node_id, ...}
      vec_ids_confirmed: 벡터 id 를 실제로 열거했는가. 거짓이면 `vec_ids` 가 빈 것은 "없다"가 아니라
        "모른다"다. 마감이 `delete_deferred` 를 미확인으로 낼지 이 값으로 정한다(#161).
      doc_node_spaces: {node_id: {space, ...}} — doc_nodes 축 대사용(F4). doc 축
        쿼리들은 각자 `docs._fetch_all` 로 독립 호출한다(PG 는 매 호출이 단명
        커넥션 — sqlite 처럼 하나의 커넥션을 계속 쥐고 있지 않는다). 앵커는
        뺀다 — 앵커는 삭제 후보가 아니므로 대사 대상도 아니다.
      version_owned: {"targets", "contents", "sources", "nodes"} 판본 소유 id 집합(#808 계약
        10.2절). 판본 표가 없는 저장소는 모두 빈 집합이다.
    """
    _require_sql_hooks(graph, _GRAPH_SQL_HOOKS, "graph 스토어")
    _require_sql_hooks(docs, _DOC_SQL_HOOKS, "doc 스토어")

    node_pred = _json_str_eq(graph._dialect, "properties", "pack_id", "pack")
    nodes: dict[str, tuple[str, str, dict]] = {}
    for node_type, node_id, space_id, properties in graph._fetch_all(
        f"""
        SELECT node_type, node_id, space_id, properties
        FROM {graph._table('graph_nodes')}
        WHERE {node_pred}
        """,
        {"pack": pack_name},
    ):
        if node_id in nodes:
            # The qualified target is keyed by bare node_id.  Do not silently
            # choose whichever typed row happened to be returned last if a
            # legacy or manually corrupted reader exposes both rows.
            raise GraphMigrationConflict(
                f"ambiguous graph node identity in pack state: {node_id}"
            )
        nodes[node_id] = (node_type, space_id, _as_json_dict(properties))

    # 소유 우선순위는 delete_pack/build_count_sql 과 같은 정본(`_doc_owner_pred`)
    # 을 쓴다 — 무조건 OR 로 갈리면 혼합 태그 문서가 다른 팩의 증분 분류에
    # 오포섭돼 finalize 삭제 후보가 된다(r13 #142 재리뷰).
    chunk_pred = _doc_owner_pred(docs._dialect)
    chunks: dict[str, tuple[str, dict]] = {}
    for row in docs._fetch_all(
        f"""
        SELECT source_id, text, metadata
        FROM {docs._table('doc_sources')}
        WHERE {chunk_pred}
        """,
        {"pack": pack_name},
    ):
        source_id = docs._row_get(row, "source_id")
        text = docs._row_get(row, "text")
        metadata = docs._row_get(row, "metadata")
        chunks[source_id] = (text, _as_json_dict(metadata))

    edge_pred = _json_str_eq(graph._dialect, "properties", "pack_id", "pack")
    edges: set[tuple[str, str, str]] = set()
    for from_id, relation, to_id in graph._fetch_all(
        f"""
        SELECT from_id, relation, to_id
        FROM {graph._table('graph_edges')}
        WHERE {edge_pred}
        """,
        {"pack": pack_name},
    ):
        edges.add((from_id, relation, to_id))

    # `_live_vec_ids` 가 kind 판별·3분기 열거를 전담한다(R1, #142 재리뷰 —
    # `load_chunks_incremental` 과 이 헬퍼를 공유해 사본이 갈리지 않게 한다).
    # 이 함수의 기존 계약은 "vec_ids 는 항상 set"이다 — 헬퍼가 kind 미가용·
    # 미인식이면 None 을 돌려주므로(호출자가 검사를 skip 하도록) 여기서 빈
    # 집합으로 되접어 호환을 유지한다(게이트 ㉱: 이 함수의 vec_ids 결과 불변).
    # 열거하지 못했다는 사실은 `vec_ids_confirmed` 로 따로 낸다.
    vec_ids = _live_vec_ids(vec, pack_name)
    vec_ids_confirmed = vec_ids is not None
    if vec_ids is None:
        vec_ids = set()

    # doc_node_spaces (F4-b): 노드축 **대사(reconcile)** 술어(pack_id 단일 키) —
    # 위 nodes 조회와 동일한 폭이다. 이 폭은 회수(delete_pack, 역시 pack_id 단일
    # 키)와 이미 같다(F6/G6) — 둘 다 4키 시절은 지났다. 남는 사각지대는 `pack_id`
    # 자체가 없고 `source`/`source_id` 로만 태그된 행이며, 그 행은 회수/대사
    # 술어가 직접 조회하지는 않는다(단 `graph_edges` 와 `doc_nodes` 는 예외 —
    # `graph_edges` 는 양 끝 노드가 `pack_id` 로 회수되면 그 cascade 로, 이
    # `doc_nodes` 축 자신도 짝 graph 노드가 `pack_id` 로 회수되면 `delete_pack`
    # 이 그 node_id 로 부르는 `docs.delete_node_doc()` 로 함께 지워진다).
    dn_pred = _json_str_eq(docs._dialect, "properties", "pack_id", "pack")
    anchor_sql = build_anchor_sql(docs._dialect)
    doc_node_spaces: dict[str, set[str]] = {}
    for row in docs._fetch_all(
        f"""
        SELECT node_id, space
        FROM {docs._table('doc_nodes')}
        WHERE {dn_pred}
          AND NOT {anchor_sql}
        """,
        {"pack": pack_name},
    ):
        node_id = docs._row_get(row, "node_id")
        space = docs._row_get(row, "space")
        doc_node_spaces.setdefault(node_id, set()).add(space)

    # 판본 소유 id를 따로 낸다(#808 계약 10.2절). 개정본 노드, 원문과 개정본 엣지는 여기서 뺀다.
    # 논리 대상 노드는 `nodes`와 `doc_node_spaces`에 남긴다. 입력에 있는 논리 대상의 같음 판정을
    # `load_nodes_incremental`이 지금처럼 하게 하기 위해서다. `incremental_finalize`는 진입에서
    # `version_owned`의 모든 id를 라이브 집합에서 뺀다.
    owned = version_owned_ids(graph, pack_name)
    for node_id in owned["contents"]:
        nodes.pop(node_id, None)
        doc_node_spaces.pop(node_id, None)
    for source_id in owned["sources"]:
        chunks.pop(source_id, None)
    if owned["contents"]:
        edges = {edge for edge in edges if edge[0] not in owned["contents"]}
    vec_ids = vec_ids - owned["sources"] - owned["contents"]

    return {
        "nodes": nodes, "chunks": chunks, "edges": edges, "vec_ids": vec_ids,
        "vec_ids_confirmed": vec_ids_confirmed, "doc_node_spaces": doc_node_spaces, "version_owned": owned,
    }


def version_owned_ids(graph, pack_name: str) -> dict[str, set]:
    """팩 하나의 판본 소유 id(#808 계약 10.1절). 판본 표가 없는 저장소는 빈 집합이다.

    ``graph``에는 같은 파일이나 스키마를 쓰는 문서 저장소를 주어도 된다(#1446).
    """
    from opencrab.versions import pg_delete
    from opencrab.versions.owned import pack_owned

    if pg_delete.applies(graph):
        return pg_delete.pack_owned(graph, pack_name)
    shared = getattr(graph, "shared_file", None)
    if shared is None:
        return {"targets": set(), "contents": set(), "sources": set(), "nodes": set()}
    return pack_owned(shared.connection(), pack_name)


def _merge_owned(*parts: dict[str, set] | None) -> dict[str, set]:
    """판본 소유 id 집합 여럿을 축별로 합친다. ``None``은 건너뛴다."""
    merged: dict[str, set] = {"targets": set(), "contents": set(), "sources": set(), "nodes": set()}
    for part in parts:
        for key, ids in (part or {}).items():
            merged.setdefault(key, set()).update(ids)
    return merged


def _require_bound_principal():
    """바인딩된 principal 을 돌려준다. 이 로더들은 principal 을 **스스로
    바인딩하지 않는다**(#148).

    한때 "미바인딩이면 로컬 principal 을 바인딩한다" 로 만들었다가 되돌렸다.
    그 폴백은 신원에 대해 fail-open 이다 — HTTP 처럼 요청마다 principal 이
    다른 표면에서 어느 진입점이 바인딩을 빠뜨리면, 쓰기가 실패하는 대신
    **요청자가 아니라 로컬 사용자에게 조용히 귀속된다.** 그건 이 설계가
    없애려는 사칭 그 자체다(#143 불변식 2: principal 은 서버가 유도한다).

    그래서 여기서는 없으면 거부만 한다. 바인딩은 진입점(도구 디스패처, CLI,
    스크립트)의 책임이다.

    반환값은 청크 로더가 `write_gate.authorize` 에 넘길 principal 이다(#205).
    `load_edges`와 `load_nodes`는 단일 SQLite에서 진입할 때 인가하고(#732),
    그 밖에서는 builder 안에서 행마다 인가한다. 노드 로더 가운데 `load_nodes_incremental`은 다르다(#377
    2라운드, #424): "same" 판정 행이 builder를 거치지 않고 벡터 백엔드와 doc
    삭제에 직접 닿을 수 있어서, 이 반환값을 받아 진입부에서 별도로
    `write_gate.authorize`를 부른다(아래 해당 함수 본문 참고).
    """
    from opencrab.auth import current_principal

    try:
        return current_principal()
    except LookupError:
        raise RuntimeError(
            "pack load requires a bound principal; open principal_scope(...) at "
            "the entry point (the loader does not pick one for you)"
        ) from None


def _safe_summary_token(value: str) -> str:
    """Return a bounded token that cannot add a log line and that every output can encode."""
    value = value.encode("utf-8", errors="replace").decode()
    return re.sub(r"[\x00-\x1f\x7f\x85  ]", "?", value)[:80]


def _print_node_skip_reasons(pack_name: str, reasons: Counter) -> None:
    """Print bounded grammar skip reasons without values from input rows."""
    if not reasons:
        return
    shown = reasons.most_common(8)
    summary = "; ".join(
        f"{_safe_summary_token(field)} expected={_safe_summary_token(expected)} "
        f"actual={_safe_summary_token(actual)} x{count}"
        for (_kind, field, expected, actual), count in shown
    )
    remaining = sum(reasons.values()) - sum(count for _, count in shown)
    if remaining:
        summary += f"; other-kinds={len(reasons) - len(shown)} other-items={remaining}"
    print(
        f"    [{_safe_summary_token(pack_name)}] node grammar skip reasons ({len(reasons)} kinds): {summary}",
        flush=True,
    )


def _print_changed_types(pack_name: str, changed: Counter) -> None:
    """유형을 바꿔 저장하려 한 노드를 원래 유형마다 센다(#1088)."""
    if not changed:
        return
    shown = changed.most_common(40)
    summary = "; ".join(
        f"{_safe_summary_token(old)} -> {_safe_summary_token(new)} x{count}" for (old, new), count in shown)
    if len(changed) > len(shown):
        summary += f"; other-kinds={len(changed) - len(shown)} " \
                   f"other-items={sum(changed.values()) - sum(count for _, count in shown)}"
    print(f"    [{_safe_summary_token(pack_name)}] node types changed ({sum(changed.values())}): {summary}", flush=True)


def _counted(counts: Counter, limit: int = 8) -> str:
    """``이름 x건수``를 많은 순서로 잇는다. 넘친 몫은 합계로 적는다."""
    shown = counts.most_common(limit)
    text = "; ".join(f"{name} x{count}" for name, count in shown)
    if len(counts) > len(shown):
        text += f"; 그 외 {len(counts) - len(shown)}종 {sum(counts.values()) - sum(n for _, n in shown)}건"
    return text


def _refusal(exc: ValueError) -> str:
    """값 검증이 행을 거부한 까닭(#1168). 입력의 값은 적지 않는다."""
    if isinstance(exc, IdentityWriteRejectedError):
        return "신원 충돌"
    if isinstance(exc, GraphPropertyValidationError):
        return "예약된 속성 이름 " + ", ".join(f"`{name}`" for name in exc.names) if exc.names else f"값 거부({exc})"
    return f"값 거부({type(exc).__name__})"


def _print_refused_nodes(pack_name: str, refused: Counter, respaced: int, unchangeable: int = 0) -> None:
    """문법이 아닌 까닭으로 쓰지 않은 노드. ``unchangeable``은 전량 적재가 저장된 노드와 달라 거부당한 수다(#1168).

    ``respaced``는 속성 ``space``가 노드의 공간과 달라 그 값을 뺀 행의 수다(#1169). 거부한 행도 센다."""
    name = _safe_summary_token(pack_name)
    if refused:
        print(f"    [{name}] 노드 거부 {sum(refused.values())}건: {_counted(refused)}", flush=True)
    if respaced:
        print(f"    [{name}] 노드 행 {respaced}건의 속성 `space`를 저장하지 않았다(노드의 공간과 다르다)", flush=True)
    if unchangeable:
        print(f"    [{name}] 저장된 노드와 내용이 다르다 {unchangeable}건. 전량 적재는 저장된 노드를 바꾸지 않는다. "
              "증분으로 적재한다", flush=True)


def _print_unread_fields(pack_name: str, kind: str, home: str, fields: Counter) -> None:
    """저장하지 않은 최상위 필드를 이름마다 센다(#1168)."""
    stray, aliases = Counter(), Counter()
    for key, count in fields.items():
        if key in EDGE_KEY_ALIASES and kind == "엣지":
            aliases[f"{key}({EDGE_KEY_ALIASES[key]}의 값과 다르다)"] += count
        else:
            stray[_safe_summary_token(str(key))] += count
    name = _safe_summary_token(pack_name)
    if stray:
        print(f"    [{name}] {kind} 행의 최상위 필드를 저장하지 않았다({home}에 넣는다): {_counted(stray, 40)}", flush=True)
    if aliases:
        print(f"    [{name}] {kind} 행의 다른 이름을 읽지 않았다: {_counted(aliases)}", flush=True)


def _print_unknown_spaces(pack_name: str, spaces: Counter) -> None:
    """공간의 이름이 아닌 청크의 ``metadata.space``를 값마다 센다(#1169)."""
    if spaces:
        print(f"    [{_safe_summary_token(pack_name)}] 청크 행의 metadata.space가 공간의 이름이 아니다: {_counted(spaces)}", flush=True)


def _node_content(graph, space, node_type, node_id, props: dict) -> object:
    """같은 id의 노드 행을 견줄 값. 저장되는 노드의 지문이고, 서버가 채우는 소유자는 뺀다(#1168)."""
    given = {key: value for key, value in props.items() if key != "owner_id"}
    try:
        return prepare_node(node_type, node_id, graph.stored_form(given), space_id=space)[3]
    except (ValueError, RecursionError):
        return space, node_type, given  # 저장이 거부될 행이다.


class _FirstRows:
    """한 번의 적재에서 id마다 첫 행만 쓴다(#1168). 뒤 행은 첫 행과 내용이 같은지만 본다."""

    def __init__(self) -> None:
        self._first: dict[Any, object] = {}
        self.same = 0
        self.other: list[str] = []

    def repeats(self, row_id, content) -> str | None:
        """처음 나온 id면 ``None``, 아니면 첫 행과 견준 ``same``이나 ``other``다."""
        try:
            digest: object = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).digest()
        except RecursionError:
            digest = object()  # 견줄 수 없으면 다른 것으로 본다.
        first = self._first.setdefault(row_id, digest)
        if first is digest:
            return None
        if first == digest:
            self.same += 1
            return "same"
        self.other.append(str(row_id))
        return "other"

    def report(self, pack_name: str, kind: str) -> None:
        name = _safe_summary_token(pack_name)
        if self.same:
            print(f"    [{name}] 앞 행과 같은 {kind} 행 {self.same}건을 넘어갔다", flush=True)
        if self.other:
            ids = ", ".join(_safe_summary_token(row_id) for row_id in self.other[:8])
            more = f" 그 외 {len(self.other) - 8}건" if len(self.other) > 8 else ""
            print(f"    [{name}] id가 같고 내용이 다른 {kind} 행 {len(self.other)}건을 쓰지 않았다(id마다 첫 행만 쓴다): "
                  f"{ids}{more}", flush=True)


class _SkippedNode(tuple):
    """문법 위반으로 건너뛴 노드의 `id_map` 값이다. 보통의 `(space, node_type)`과 같게 비교되고 풀린다.

    적재기는 `id_map`을 함수 사이로 넘기거나 `update`로 합친다. 값에 붙인 표시는 그때도 남는다.
    표시를 잃으면 그 노드를 가리키는 엣지는 `err`로 센다(#1023)."""

    __slots__ = ()


def _failure_text(failures: list[tuple[str, str]]) -> str:
    """끝점 조회의 상세 안내만 가린다. 저장소 오류의 형과 고정 조치는 남긴다."""
    def reason(status: str) -> str:
        if status.startswith("unavailable (endpoint type lookup failed:"):
            return "endpoint_lookup_failed"
        return status

    return "; ".join(f"{store}: {reason(status)}" for store, status in failures)


def _only_blocked_by_skipped_node(res, failures, *endpoints: tuple[str, tuple[str, str]]) -> bool:
    """건너뛴 노드가 없다는 것이 이 엣지가 저장되지 않은 유일한 까닭인가. `endpoints`는 `(id, (space, node_type))`이다.

    빌더는 없는 끝점을 `missing_nodes`에 `공간/id`로 적는다. 하나라도 건너뛴 노드면 다른 끝점을 고쳐도 이
    엣지는 저장되지 않는다. 다른 실패나 모르는 상태가 함께 있으면 거짓이다."""
    statuses = dict(failures)
    if not statuses.pop("graph", "").startswith("no match") or statuses:
        return False
    missing = res.get("missing_nodes") or ()
    return any(isinstance(info, _SkippedNode) and f"{info[0]}/{node_id}" in missing for node_id, info in endpoints)


@dataclass
class _InputCheck:
    stamp: tuple
    error: str | None
    source_ids: set[str] | None = None

    def current(self, path) -> bool:
        """같은 조각에서 찾은 오류는 그 파일을 적재할 때 낸다."""
        if self.stamp != _input_stamp(path):
            return False
        if self.error:
            raise PackSchemaError(self.error)
        return True


def _input_stamp(path) -> tuple:
    """준비 뒤에 조각이 바뀌었으면 다시 검사한다."""
    parts = []
    for part in shard_paths(path):
        stat = part.stat()
        parts.append((part.absolute(), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    return tuple(parts)


def _checked_rows(path, kind, checked=None):
    """준비가 끝까지 읽은 파일만 검사 결과를 재사용한다."""
    stamp = _input_stamp(path) if checked is not None else ()
    count = 0
    samples = []
    for part, number, line in numbered_lines(path):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            reason = "JSON을 읽을 수 없다"
        else:
            reason = row_error(kind, row)
            if reason == RowError.TEXT:
                # 본문 오류만 있으면 id를 마감에 넘긴다. 뒤의 metadata 오류도 확인한다.
                reason = row_error(kind, {**row, "text": ""})
            if reason is None:
                yield row
                continue
        count += 1
        if len(samples) < 5:
            samples.append(f"{part.name}:{number} {reason}")
    error = f"적재 입력 오류 총 {count}건. " + ", ".join(samples) if count else None
    if checked is not None:
        checked[kind, Path(path)] = _InputCheck(stamp, error)
    if error:
        raise PackSchemaError(error)


def _iter_input(path, kind):
    """감사 시작과 첫 쓰기 전에 모든 조각을 검사한다."""
    if not jsonl_sealed(path):
        log.info("적재 입력의 완결을 확인하지 못했다 file=%s reason=input_unsealed", Path(path).name)
    plan = _prepared_sources.get()
    checked = plan.checked if plan else None
    prior = checked.get((kind, Path(path))) if checked is not None else None
    if prior is None or not prior.current(path):
        for _ in _checked_rows(path, kind, checked):
            pass
    return iter_jsonl(path)


def _node_with_zero_degree(write, props: dict):
    """``write(props)``의 답. 저장된 행과 다르다고 거부되면 ``degree`` 0을 붙여 한 번 더 부른다(#1155).

    적재기는 전에 생산자가 주지 않은 ``degree``를 0으로 적었다. 그것만 다른 노드는 같은 노드다. 전량 적재는 저장된
    행을 읽지 않으므로 거부된 뒤에 안다."""
    try:
        return write(props)
    except NodeIdentityConflict:
        if "degree" in props:
            raise
        return write({**props, "degree": 0})


@dataclass
class _DeferredSlots:
    """같은 등록부와 팩으로 이어서 부르는 청크 적재기에 넘길 노드다."""

    graph: Any
    docs: Any
    vec: Any
    incarnation: str | None
    ids: set[str]

    def publish(self, sql, pack_name: str) -> None:
        """노드 적재가 끝난 뒤에만 청크 적재기에 넘긴다."""
        if self.ids:
            _pending_slots(sql, create=True)[pack_name] = self


@dataclass
class _SourcePlan:
    builder: OntologyBuilder
    upcoming: dict[tuple[str, str, bool], Path | None]
    pending: dict[str, _DeferredSlots]
    checked: dict[tuple[str, Path], _InputCheck]

    def ids(self, pack_name, nodes_file, incremental, fallback=None) -> set[str]:
        if nodes_file is None:
            return set()
        key = (pack_name, os.path.abspath(nodes_file), incremental)
        if key not in self.upcoming:
            return fallback or set()
        return _upcoming_sources(self.upcoming[key], self.checked)


_prepared_sources: ContextVar[_SourcePlan | None] = ContextVar("prepared_sources", default=None)
# 청크 적재기는 빌더를 받지 않는다. 등록부로 두 호출을 잇고 등록부와 함께 중단된 호출의 id도 놓는다.
_direct_slots: WeakKeyDictionary[Any, dict[str, _DeferredSlots]] = WeakKeyDictionary()


def _pending_slots(sql, *, create=False) -> dict[str, _DeferredSlots]:
    plan = _prepared_sources.get()
    if plan is not None and plan.builder._sql is sql:
        return plan.pending
    if create:
        return _direct_slots.setdefault(sql, {})
    return _direct_slots.get(sql, {}) if _direct_slots else {}


def _slot_deferred(receipt) -> bool:
    """그래프를 다시 읽어 저장을 확인하면 문서 쓰기가 성공할 수 있다(#495). 공유 단위의 롤백은 뺀다."""
    stores = receipt["stores"]
    return stores.get("vector") == VECTOR_OF_SOURCE and (
        store_write_succeeded(stores, "graph") or store_write_succeeded(stores, "docs"))


def _take_node_slots(sql, pack_name: str) -> _DeferredSlots | None:
    """호출이 도중에 멈춰도 다음 호출에 미룬 칸이 남지 않게 한다."""
    return _pending_slots(sql).pop(pack_name, None)


def _node_sources(builder, pack_name, nodes_file, incremental, upcoming) -> set[str]:
    """쓰기 준비 전에 짝인 청크를 확인한다. 준비한 입력은 호출자가 준 id보다 먼저 쓴다."""
    plan = _prepared_sources.get()
    if plan is not None and builder is plan.builder:
        upcoming = plan.ids(pack_name, nodes_file, incremental, upcoming)
    return upcoming if upcoming and getattr(builder._vec, "available", False) else set()


def _node_slots(builder, pack_name, incarnation) -> _DeferredSlots:
    """같은 팩의 여러 노드 파일이 미룬 칸을 모은다.

    직접 부르면 새로 시작한다. 앞 호출이 청크 단계 앞에서 멈췄으면 그 칸의 노드가 이번 입력에 없을 수 있다.
    """
    slots = _take_node_slots(builder._sql, pack_name)
    plan = _prepared_sources.get()
    if plan is not None and builder is plan.builder and slots is not None and slots.incarnation == incarnation:
        return slots
    return _DeferredSlots(builder._graph, builder._docs, builder._vec, incarnation, set())


def _can_defer_node(row, upcoming, vec_set) -> bool:
    """빈 칸만 미룬다. 그래프가 덧쓰는 속성은 저장한 뒤에는 원래 글로 되돌릴 수 없다."""
    node_id = row["id"]
    if node_id not in upcoming or not _vector_lost(vec_set, node_id):
        return False
    props = row.get("properties") or {}
    return "space" not in props and "id" not in props


def load_nodes(
    pack_name: str,
    nodes_file: Path,
    builder: OntologyBuilder,
    id_map: dict[str, tuple[str, str]],
    *,
    upcoming_source_ids: set[str] | None = None,
) -> tuple[int, int, int]:
    """노드 적재. id_map에 추가. 반환: (ok, skip, err)

    같은 잠금 안에서 이어서 실을 원문의 id를 ``upcoming_source_ids``로 주면 빈 칸의 노드 벡터만 미룬다.
    청크 적재를 마칠 때 저장되지 않은 원문의 칸을 노드의 글로 채운다.

    단일 SQLite에서 도중에 팩이 다시 만들어지면 남은 행은 저장되지 않고 err로 센다(#732). 문법이나 식별 검증에
    걸린 행은 그때도 skip이다. 쓸 수 없는 팩이면 첫 행 전에 ``PackNotFoundError``나 ``PackForbiddenError``로
    끝난다.

    id마다 첫 행만 쓴다. 내용이 같은 뒤 행은 세지 않고, 다른 뒤 행은 쓰지 않고 err로 센다(#1168). 저장된 노드와
    내용이 다른 노드도 err다. 전량 적재는 저장된 노드를 바꾸지 않는다."""
    require_live_data("load_nodes")
    ok = skip = err = unchangeable = respaced = 0
    grammar_reasons: Counter = Counter()
    refused: Counter = Counter()
    changed_types: Counter = Counter()
    first_rows = _FirstRows()

    principal = _require_bound_principal()
    started = _start_incarnation(builder, principal, pack_name)
    input_rows = _iter_input(nodes_file, "node")
    upcoming = _node_sources(builder, pack_name, nodes_file, False, upcoming_source_ids)
    check_data_dir(builder._sql, builder._graph, builder._docs, builder._vec)
    pending = _node_slots(builder, pack_name, started.get("_expected_pack_incarnation"))
    if upcoming and not started:
        # 빌더를 부르기 전에 원문을 읽는다. 단일 파일은 시작 세대를 읽을 때 인가했다.
        authorize(builder._sql, principal, pack_name)
    vec_set = _live_vec_ids_or_unconfirmed(builder._vec, pack_name)[0] if upcoming else None
    finished = _audit_load(builder._docs, principal, pack_name, "nodes")
    for row in input_rows:
        space, node_type, node_id, props = transform_node(pack_name, row)
        if repeated := first_rows.repeats(node_id, _node_content(builder._graph, space, node_type, node_id, props)):
            if repeated == "other":
                err += 1
                log.warning("노드 %s/%s/%s reason=duplicate_id", space, node_type, _safe_summary_token(str(node_id)))
            continue
        id_map[node_id] = (space, node_type)
        respaced += dropped_node_space(row, props)
        if (given := row.get("node_type", "Concept")) != node_type:
            changed_types[str(given), node_type] += 1

        try:
            options = started
            defer = False
            if _can_defer_node(row, upcoming, vec_set):
                hold = vector_hold(builder._docs, node_id, pack_name)
                defer = hold is None
                options = {**started, "_vector_hold": hold or VECTOR_OF_SOURCE}
            res = _node_with_zero_degree(
                lambda given, key=(space, node_type, node_id): builder.add_node(
                    *key, properties=given, pack_id=pack_name, origin="server", _row_audit=False, **options), props)
            if defer and _slot_deferred(res):
                pending.ids.add(node_id)
            # **영수증을 본다.** `add_node`는 스토어 실패를 예외로 올리지 않고 반환
            # dict에 적는다. `load_write_failures()`가 비어 있을 때만
            # 저장된 것이다. 모르는 상태와 빠진 키도 실패다(#1023).
            fails = load_write_failures(res, "node")
            if fails:
                err += 1
                log.warning("노드 저장 실패 %s (%s/%s): %s",
                            node_id, space, node_type, _failure_text(fails))
            else:
                ok += 1
        except GrammarValidationError as exc:
            skip += 1
            id_map[node_id] = _SkippedNode(id_map[node_id])
            grammar_reasons[exc.reason] += 1
            log.debug("노드 문법위반 skip %s (%s/%s) reason=%s", node_id, space, node_type, exc.reason)
        except IdentityUnverifiableError as exc:
            err += 1
            log.warning("노드 신원 확인 실패 %s: %s", node_id, exc)
        except ValueError as ve:
            skip += 1
            refused[_refusal(ve)] += 1
            log.debug("노드 검증 skip %s (%s/%s): %s", node_id, space, node_type, ve)
        except NodeIdentityConflict:
            err += 1
            unchangeable += 1
            log.warning("노드 %s/%s/%s reason=stored_node_differs", space, node_type, _safe_summary_token(str(node_id)))
        except Exception as exc:
            err += 1
            log.warning("노드 오류 %s: %s", node_id, exc)

        done = ok + skip + err
        if done % 500 == 0:
            print(f"    …노드 {done} (ok={ok} skip={skip} err={err})", flush=True)

    _print_node_skip_reasons(pack_name, grammar_reasons)
    _print_refused_nodes(pack_name, refused, respaced, unchangeable)
    first_rows.report(pack_name, "노드")
    _print_changed_types(pack_name, changed_types)
    finished(stored=ok, skipped=skip, failed=err)
    pending.publish(builder._sql, pack_name)
    return ok, skip, err


def _dup_type_node_rows(graph, pack_name: str) -> dict[str, set[str]]:
    """이 팩의 `graph_nodes` 를 node_id 로 묶어 **어떤 타입 행들이 실재하는가**를
    낸다(R3, #142 재리뷰). 컬럼 2개(`node_type`, `node_id`)짜리 팩 스코프 1회
    조회 — `live_pack_state` nodes 축과 같은 술어(`_json_str_eq`, r11 중립 훅)를
    쓴다.

    `live_pack_state` 는 node_id 로 **collapse** 한다(:609 부근) — 한 node_id 에
    타입이 둘 이상이면 하나만 남기고 나머지는 조회 결과에서 보이지 않는다.
    이 함수는 그 collapse **이전**의 raw 집합을 낸다 — 구 타입 행 스윕(아래
    `load_nodes_incremental` 말미)이 collapse 뒤에서는 볼 수 없는 중복을
    찾는 유일한 자리다. PG 형 fake 로 직접 단위 검사할 수 있도록 독립
    함수로 뺐다(전체 `load_nodes_incremental` 은 OntologyBuilder 배선이
    필요해 PG fake 만으로는 못 돌린다).
    """
    _require_sql_hooks(graph, _GRAPH_SQL_HOOKS, "graph 스토어")
    pred = _json_str_eq(graph._dialect, "properties", "pack_id", "pack")
    by_node: dict[str, set[str]] = {}
    for node_type, node_id in graph._fetch_all(
        f"""
        SELECT node_type, node_id
        FROM {graph._table('graph_nodes')}
        WHERE {pred}
        """,
        {"pack": pack_name},
    ):
        by_node.setdefault(node_id, set()).add(node_type)
    return by_node


# #374: 문서 sink 자신의 값을 same 판정이 보게 하는 지문. 키셋 페이지 크기.
_DOC_FP_BATCH = 2000


def _canon_json(value) -> str:
    """지문용 정규 JSON 문자열. 객체는 키 정렬, 배열은 순서 유지.

    숫자는 문맥과 무관한 정확한 10진 표기로 쓴다. PG `jsonb` 는 숫자를 `numeric`
    으로 저장해서 `1e22` 가 정수 `10**22` 로, `-0.0` 이 `0.0` 으로 돌아온다. 바이트
    비교는 그런 행을 매 런 어긋남으로 오판한다(#358 형). `Decimal.normalize()` 는
    문맥 정밀도로 큰 정수 둘을 같게 만들므로 쓰지 않는다. 생성자와 `as_tuple()` 과
    정수 연산만 쓴다. 불리언과 null 은 숫자와 구분한다.
    """
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        dec = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
        if not dec.is_finite():
            raise ValueError("non-finite number")
        sign, digits, exp = dec.as_tuple()
        if not any(digits):
            return "0"
        ds = list(digits)
        while ds[-1] == 0:
            ds.pop()
            exp += 1
        return f"{'-' if sign else ''}{''.join(map(str, ds))}e{exp}"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=True)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_canon_json(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(
            f"{json.dumps(k, ensure_ascii=True)}:{_canon_json(value[k])}"
            for k in sorted(value)) + "}"
    raise TypeError(f"not a JSON value: {type(value).__name__}")


def _doc_content_fingerprint(node_type: str, props: dict) -> tuple[str, bytes]:
    """문서 행(`doc_nodes`)의 비교 대상 둘을 `(node_type, properties 지문)` 으로 접는다.

    properties 지문은 `STORED_NODE_IGNORED_KEYS` 를 뺀 정규 JSON 의 sha256 이다.
    빼는 키는 그래프 쪽 same 판정과 같다(`id` 와 `space` 는 저장소 주입, `owner_id` 는
    #378 소관, 폐기 별칭). 문서 행은 `add_node` 가 스탬프한 properties 를 그대로
    저장하고 그래프 행은 거기에 `id`/`space` 만 더한다. 그래서 같은 필터를 양쪽에
    쓰면 정상 적재는 같은 지문을 낸다. 지문만 남기는 이유는 행마다 properties
    사본을 쥐지 않으려는 것이다.
    """
    kept = {k: v for k, v in props.items() if k not in STORED_NODE_IGNORED_KEYS}
    return node_type, hashlib.sha256(_canon_json(kept).encode("utf-8")).digest()


def _doc_node_fingerprints(
    docs, pack_name: str,
) -> dict[tuple[str, str], tuple[str, bytes] | None] | None:
    """이 팩의 `doc_nodes` 행별 `(space, node_id) -> 지문`. 앵커는 뺀다.

    `live_pack_state` 의 `doc_node_spaces` 와 같은 소유 술어(`pack_id`)와 앵커
    제외를 쓴다. 이 술어는 문자열 `pack_id` 를 가진 JSON 객체만 고른다. 그 밖의
    행(손상 JSON, 배열, `pack_id` 없음)은 이 맵에도 `doc_node_spaces` 에도 없고
    기존 `doc_row_missing` 경로가 다룬다. 술어를 통과했어도 지문을 못 만드는 행
    (JSON5, 무한대 숫자, 깊은 중첩 등)은 값 `None` 으로 남기고 계속 읽는다. `None`
    은 "비교 불가"이며 어긋남도 부재도 아니다. 그런 행에는 이 검사가 아무것도 하지
    않는다. 쓰기 게이트가 고칠 수 있는 행도 같이 빠지는 것은 의도한 한계다(게이트를
    부르지 않고는 둘을 못 가른다). 페이지 조회 자체가 실패하면(드라이버 디코딩 실패
    등) 맵 전체를 쓸 수 없으므로 `None` 을 돌려주고 호출자가 비교를 건너뛴다. 부분
    맵은 돌려주지 않는다. properties 를 한 번에 올리지 않도록 키셋으로 나눠 읽고
    행마다 지문만 남긴다. SQLite 의 키는 `rowid` 다. 팩 색인의 항목은 그 순서이고 색인이
    없으면 표가 그 순서라서, 어느 쪽이든 앞 묶음의 행을 다시 읽지 않는다. `(space, node_id)`
    로 나누면 팩 색인이 있을 때 묶음마다 팩의 모든 행을 읽고 정렬한다(#975). 의도한 모서리: 맵은
    팩의 문서 행 수만큼 상주한다. 팩이 메모리를 넘기면 입력 샤드의 node_id 로
    범위를 좁히는 것이 업그레이드 경로다.
    """
    table = docs._table("doc_nodes")
    pred = _json_str_eq(docs._dialect, "properties", "pack_id", "pack")
    anchor_sql = build_anchor_sql(docs._dialect)
    by_rowid = docs._dialect.name == "sqlite"
    key = ("rowid",) if by_rowid else ("space", "node_id")
    binds = [f"last_{column}" for column in key]
    # 첫 묶음은 하한도 읽는다. SQLite의 가장 작은 rowid가 그 값이다.
    first, following = (f"""
        SELECT space, node_id, node_type, properties{", rowid AS row_number" if by_rowid else ""}
        FROM {table}
        WHERE {pred}
          AND NOT {anchor_sql}
          AND ({", ".join(key)}) {after} ({", ".join(f":{bind}" for bind in binds)})
        ORDER BY {", ".join(key)}
        LIMIT :batch
    """ for after in (">=", ">"))
    sql = first
    out: dict[tuple[str, str], tuple[str, bytes] | None] = {}
    last: tuple[Any, ...] = (-(2**63),) if by_rowid else ("", "")
    while True:
        try:
            rows = docs._fetch_all(sql, {
                "pack": pack_name, "batch": _DOC_FP_BATCH, **dict(zip(binds, last, strict=True)),
            })
            sql = following
        except Exception as exc:
            if getattr(docs, "shared_file", None) is not None:
                log.warning("doc 지문 조회 실패(%s) reason=doc_fingerprint_unavailable", pack_name)
            else:
                log.warning("%s doc 행 지문 조회 실패, 이번 런은 문서 값을 비교하지 않는다(#374): %s",
                            pack_name, exc)
            return None
        for row in rows:
            space = docs._row_get(row, "space")
            node_id = docs._row_get(row, "node_id")
            # 예외 경로에서도 커서가 전진한다
            last = (docs._row_get(row, "row_number"),) if by_rowid else (space, node_id)
            try:
                out[(space, node_id)] = _doc_content_fingerprint(
                    docs._row_get(row, "node_type"),
                    _as_json_dict(docs._row_get(row, "properties")))
            except Exception:
                out[(space, node_id)] = None
        if len(rows) < _DOC_FP_BATCH:
            return out


class _NodeState(NamedTuple):
    """입력 노드 하나를 저장된 행과 비교한 결과. ``space``는 같음을 판정할 수 있으면 정규화한 공간이다."""

    space: Any
    same: bool = False
    doc_missing: bool = False
    doc_stale: bool = False
    doc_unreadable: bool = False


def _node_state(graph, node_type, node_id, space, props, live, doc_node_spaces, doc_fps) -> _NodeState:
    """입력 노드가 저장된 그래프 행 ``live``와 문서 행과 같은지 본다. 쓰지 않는다.

    증분 적재와 ``prepared_load``(#1058)가 함께 부른다. 둘이 다르게 판정하면 잠금 안에서 다시 임베딩한다.
    """
    # #379: same 판정 전에 `prepare_node()`(add_node 가 쓰는 것과
    # 같은 정규화/검증 함수)를 raw `props` 에 통과시킨다. 필터로
    # 키를 빼서 비교하기 전에 값 자체를 검증해, 필터가 불량 값을
    # 함께 지워 same 으로 오판하는 부류(중첩 properties.space 타입
    # 오류, 중첩 properties.id 불일치 등)를 필터 키 구성과 무관하게
    # 막는다. 실패하면 이 행은 same 후보에서 빠지고
    # raw space/props 를 그대로 쓴 기존 쓰기 시도 경로로 간다.
    # 그 경로가 어떤 카운터(skip/chg/err)로 떨어지는지는 이 비교
    # 단계가 정하지 않는다(설계 문서 첫 줄의 비약속 참고).
    try:
        # 1e23은 JSONB가 돌려주는 10**23과 파이썬에서 같지 않다.
        if form := getattr(graph, "stored_form", None):
            props = form(props)
        cmp_node_type, cmp_props, cmp_space, _cmp_digest = prepare_node(
            node_type, node_id, props, space_id=space,
        )
    except (GraphPropertyValidationError, ValueError):
        return _NodeState(space)
    # #301 등 이 행의 나머지 처리(doc 대사, 구 타입 스윕, 쓰기
    # 시도)가 정규화된 space 와 정합하도록 raw 값을 대신한다.
    # 재대입을 생략하면 top-level space=None + 중첩
    # properties.space="concept" 조합에서 아래의 같음 판정은
    # `cmp_space` 를 직접 봐 그대로 참이지만, same 경로 안의
    # `doc_row_missing` 판정(아래)은 이 지역 `space`(raw
    # None)를 써 실제로 존재하는 doc space 를 유실로
    # 오판한다(#301 오경보). doc_row_missing 이 참이면 same
    # 경로의 doc 정리(`_cleanup_stale_doc_spaces`)는 건너뛰고
    # 대신 chg 경로로 낙하해 raw space=None 으로 쓰기를
    # 시도하며, 그 쓰기는 문법 검증에서 거부돼 skip 으로
    # 떨어진다(실측:
    # test_normalized_space_reassignment_avoids_false_doc_row_missing,
    # tests/test_pack_load.py). doc 행이 실제로 지워지는 것은
    # 아니다.
    space = cmp_space

    # `normalize_node_properties` 가 "id" 를 node_id 로
    # **항상** 채워 넣는다(원본에 없어도). 불일치는 여기서 이미
    # 거부하므로(중첩 properties.id 불일치 방어), 통과한 시점의
    # "id" 는 무조건 node_id 와 같다. "space" 는 다르다:
    # `normalize_space` 는 effective 값이 있으면 "space" 를 그
    # 값으로 채우지만 없으면(top-level space=None 이고 중첩
    # properties.space 도 없으면) 아예 키를 지운다(조건부
    # 주입/제거, prepare_node 직접 호출로 실측). 이 두 값의
    # 동일성은 아래 딕셔너리 비교가 아니라
    # `live[0]==cmp_node_type`/`live[1]==cmp_space` 로 이미
    # 따로 검사하므로, 딕셔너리 비교에서는 기존
    # `FILE_NODE_IGNORED_KEYS`/`STORED_NODE_IGNORED_KEYS` 로
    # 뺀다(안 빼면 `live[2]` 가 이 두 키를 구조적으로 안 담는
    # 라이브 스냅샷과 매번 chg 로 어긋난다,
    # test_identical_row_is_skipped_without_touching_any_store /
    # test_live_property_drift_converges_in_one_run /
    # test_file_side_store_injected_key_converges_after_first_run
    # 로 검출력 확인). 이 정규화 이전에는 파일 쪽에서 "id" 를
    # 빼지 않아도 됐지만(파일 원본 props 에 "id" 가 없으면
    # 라이브와 저절로 키 집합이 맞았다), `prepare_node` 가 "id"
    # 를 항상 주입하므로 이제는 파일 쪽도 반드시 빼야 한다(위
    # 상수 주석, #379). `owner_id` 는 `prepare_node` 가 값을
    # 손대지 않으므로 이 정규화가 강제하는 대칭 삭제 사유가
    # 없고, 기존 설계(위 상수 주석, #358)가 정한 대로 라이브
    # 쪽에서만 빠진다(#378 관찰 유지).
    file_cmp = {k: v for k, v in cmp_props.items()
                if k not in FILE_NODE_IGNORED_KEYS}
    if "degree" not in file_cmp and has_unknown_degree(live[2]):
        # #1155: 전에 적은 0은 파일이 바뀐 것이 아니다. 이것만으로 팩의 노드를 모두 다시 쓰지 않는다.
        file_cmp["degree"] = live[2]["degree"]
    live_cmp = {k: v for k, v in live[2].items()
                if k not in STORED_NODE_IGNORED_KEYS}
    # 싱크 완전성 표(#358 재리뷰, 리드 요청). `add_node`
    # (opencrab/ontology/builder.py) 가 쓰는 영속 저장소 5개가
    # 이 same 판정 뒤에도 어긋날 수 있는지, 어긋나면 어느 조건이
    # 잡는지 전수 정리한다. 설계 근거: #358 설계 r7(문서 소유자
    # 누락 키).
    #
    # | 저장소                          | same 뒤 어긋날 수 있는가 | 잡는 조건                                    |
    # |----------------------------------|--------------------------|-----------------------------------------------|
    # | graph(노드+인접 edge 타입 스냅샷) | 그렇다(그래프 쓰기 실패) | same_json(file_cmp, live_cmp), live[1]==cmp_space(P1-A, #379 재검토). edge 타입 스냅샷은 노드 갱신과 같은 트랜잭션(_sql_graph_base.py, neo4j_store.py)이라 독립 축이 아니다 |
    # | docs(행 존재, 일반 노드)          | 그렇다                   | doc_row_missing(R2)                            |
    # | docs(행 존재/공간 잔재, 앵커)     | **그렇다(의도적 미검사, 이번 라운드가 만든 gap 아님)** | 없음. F4-b 가 doc_node_spaces 조회에서 앵커를 빼고, R2 가 doc_row_missing 에도 같은 제외를 걸어 그 오탐(앵커마다 매 런 행 부재로 오판)을 막았다 |
    # | docs(공간 잔재, 일반 노드)        | 그렇다                   | _cleanup_stale_doc_spaces(F4-c)                |
    # | docs.properties.owner_id          | **그렇다, 이 PR 은 안 잡는다(범위 좁힘, 위 상수 주석 참고)** | 없음. owner_id 는 스키마 정의가 없는 순수 시스템 스탬프 필드라 실 데이터에 파일 쪽 owner_id 가 실리지 않는다(2026-09-14 실측: grammar/schema 전역에 owner_id 필드 정의 0건). 안 실리면 재스탬프가 영영 안 되고, 실리면 매 런 전량 재기록이 된다. 양방향으로 어긋난 계약이라 #378 로 이관 |
    # | docs.node_type                    | 그렇다                   | doc_row_stale(#374, `_doc_node_fingerprints` 의 node_type 비교). 비교는 행을 읽고 지문으로 만들 수 있고 팩의 지문 조회가 성공했을 때만 한다. 아니면 기존 same 경로를 따르고 비교 생략 집계 경고를 남긴다 |
    # | docs.properties.<그 외 필드>      | 그렇다                   | doc_row_stale(#374, 무시 키를 뺀 properties 지문 비교). 부분 기록 잔존(그래프 성공, upsert_node_doc 실패)을 다음 런이 고친다. #358 이 없앤 우연한 자가 치유의 대체물이다. node_type 행과 같은 비교 가능 조건이 붙는다 |
    # | docs(audit_log, 별도 테이블)      | **그렇다, 이 PR 은 안 잡는다(2라운드 신규 확인)** | 없음. log_event 가 문서 upsert 와 같은 try 블록이라 그 실패만으로 stores.docs 상태가 에러로 찍힐 수 있다. #375 로 이관 |
    # | vector(노드 임베딩)               | 그렇다(부분 복원·백엔드 삭제) | vec_row_missing(R1/opt-in, #377 로 해소 — load_chunks_incremental 의 R1/recover_vectors(#332) 와 같은 패턴을 `load_nodes_incremental`의 same 갈래에 이식) |
    #
    # 표가 드러내는 것: docs.node_type 과 docs.properties.<그 외 필드>는
    # #374 가 아래 doc_row_stale 로 닫았다. docs(audit_log)는 #375 가 상태를
    # 분리했고 치유는 하지 않는다(추가만 되는 이벤트라 비교할 기대 상태가
    # 없다). owner_id 는 #378 로 이관했다. 노드 등록부에는 쓰지 않는다(#635).
    # vector(노드)는 #377 이 `load_nodes_incremental` 안에서 해소했다(그 함수의
    # vec_row_missing). "add_node 가 여러 저장소에 나눠 쓰고 부분
    # 실패가 가능하다"는 더 큰 부류의 남은 사각지대이며, #358(space 대칭
    # 필터)의 범위를 넘는다. docs(행 존재/공간 잔재, 앵커)는 이 네 축과
    # 성격이 다르다(#377 해소로 다섯에서 넷으로 줄었다). 이번 라운드가
    # 만든 gap 이 아니라 F4-b 와 R2 가 이미 받아들인 기존 설계 경계이므로 이슈로 묶지 않는다.
    # docs(행 존재, 일반 노드) 행의 재발 여부는 `load_nodes_incremental`의 `n_doc_recovered`
    # 집계 경고로 관측한다(#301). doc 쓰기가 지속 실패 중이면 이 값이
    # 매 런 0 아래로 안 떨어진다.
    if not (live[0] == cmp_node_type and same_json(file_cmp, live_cmp) and live[1] == cmp_space):
        return _NodeState(space)

    # R2(#142 재리뷰): graph 는 same 이어도 이번 space 의 doc 행이
    # 없을 수 있다 — 지난 런의 add_node 가 graph 는 쓰고 doc 만
    # 실패한 잔재(그 실패는 err 로 잡혔지만 graph 기준선은 이미
    # 전진해 다음 런이 same 으로만 본다, doc 행 영구 유실).
    # 앵커는 doc_node_spaces 에 애초에 없다(F4-b 가 뺀다) — 검사하면
    # 앵커마다 매 런 오탐 재적재 루프가 열린다.
    is_anchor = _is_anchor_node(node_id, props)
    doc_row_missing = (
        not is_anchor
        and space not in doc_node_spaces.get(node_id, set())
    )
    # #374: 행이 있어도 값이 `add_node` 가 쓸 것(`file_cmp`, 이 시점엔
    # `live_cmp` 와 같다)과 다르면 지난 런의 문서 쓰기 실패 잔재다.
    # 지문 맵에 행이 없으면(호출자 스냅샷 이후 삭제) 같은 취급이다.
    # 지문 맵이 `None`(조회 실패)이거나 이 행의 값이 `None`(해석 불가)이거나
    # 파일 쪽 지문을 못 만들면 비교하지 않는다. 기존 same 경로 그대로다.
    doc_row_stale = doc_unreadable = False
    if not is_anchor and not doc_row_missing and doc_fps is not None:
        try:
            if (space, node_id) not in doc_fps:
                doc_row_stale = True  # 스냅샷 뒤 행이 사라졌다
            else:
                doc_fp = doc_fps[(space, node_id)]
                if doc_fp is None:
                    doc_unreadable = True
                else:
                    doc_row_stale = doc_fp != _doc_content_fingerprint(
                        cmp_node_type, file_cmp)
        except Exception:
            doc_unreadable = True
    return _NodeState(space, True, doc_row_missing, doc_row_stale, doc_unreadable)


def _vector_lost(vec_set, item_id) -> bool:
    """열거한 벡터 id에 없는가. 열거하지 못했으면(``None``) 거짓이다."""
    return vec_set is not None and item_id not in vec_set


def _chunk_text_change(live, text) -> str | None:
    """청크를 새로 임베딩할 이유. 저장된 행이 없으면 ``"new"``, 본문이 다르면 ``"txt"``다."""
    if live is None:
        return "new"
    return "txt" if live[0] != text else None


def _same_chunk_meta(stored: dict, meta: dict) -> bool:
    if same_json(stored, meta):
        return True
    try:  # JSONB가 돌려주는 10**23은 파이썬에서 1e23과 같지 않다. 느린 비교는 다르다고 나온 값에만 한다.
        return stored.keys() == meta.keys() and all(
            same_json(value, meta[key]) or _canon_json(value) == _canon_json(meta[key]) for key, value in stored.items())
    except (ValueError, RecursionError):
        return False


@_loader_write_boundary
def load_nodes_incremental(
    pack_name: str,
    nodes_file: Path,
    builder: OntologyBuilder,
    id_map: dict[str, tuple[str, str]],
    live_nodes: dict[str, tuple[str, str, dict]],
    graph,
    docs,
    doc_node_spaces: dict[str, set[str]],
    *,
    vec=None,
    sql: Any = None,
    recover_vectors: bool = False,
    upcoming_source_ids: set[str] | None = None,
    append_only: bool = False,
) -> tuple[int, int, int, int, int, set, int]:
    """노드 증분 적재. 라이브와 동일한 행은 완전 스킵(어떤 스토어도 미접촉).

    ``upcoming_source_ids``는 전량 적재와 같다. 벡터 유실과 변경은 미루기 전에 판정한다.
    ``append_only``는 이 적재를 마감하지 않는다는 뜻이다. 삭제 상한의 분모를 남기지 않는다(#1446).

    "동일"은 그래프 행과 문서 행 양쪽이 파일과 같다는 뜻이다(#374). 문서 행의
    `node_type` 과 properties(무시 키 제외)가 다르면 same 으로 세지 않고 chg 로
    다시 쓴다. 문서 행 지문은 이 함수가 시작할 때 `docs` 에서 직접 한 번 읽는다
    (읽기만 하고 쓰지 않는다).

    graph/docs는 명시 파라미터 — OntologyBuilder는 스토어를 비공개 속성(_graph/_docs)으로
    보관하므로 builder 속성에 기대지 않는다. `vec`도 같은
    이유로 명시 파라미터다(#377) — 호출자는 `builder`를 구성할 때 쓴 것과
    동일한 벡터 스토어 인스턴스를 넘겨야 한다. 기본값 `None`은 벡터 축 없는
    배포에서 이 검사 전체를 안전하게 skip한다(아래 R1 설명).

    `sql`(#377 2라운드, #424): 키워드 전용 필수 인자다(기본값 `None`은
    생략 시 `TypeError` 대신 `ValueError`를 내려는 것이지 생략을 허용하지
    않는다). "same" 판정 행은 `builder.add_node()`(팩 소유권 `authorize()`가
    도는 자리)에 닿지 않고 벡터 백엔드와 doc 정리와 구 타입 스윕을 직접
    건드리므로, 이 함수 진입부에서 별도로 `authorize(sql, principal,
    pack_name)`을 부른다. 벡터 축 유무(`vec is None`)와 무관하다. 바인딩은
    됐지만 이 팩을 소유하지 않은 principal은 `PackNotFoundError` 또는
    `PackForbiddenError`로 호출 전체가 스토어 접촉 전에 중단된다. 종전에는
    소유하지 않은 행의 `add_node` 실패만 행 단위로 `err`에 세고 계속
    진행했고, same 행은 검사 자체가 없었다. 호출자는 `builder`가 물린 것과
    동일한 등록부 `SQLStore` 인스턴스를 넘겨야 한다(청크 축의 `sql` 계약과
    같은 레지스트리 동일성 요구).

    단일 SQLite 모드는 진입에서 지원 스키마, 그래프, BM25, 원본 FTS와 벡터를 확인한다.
    활성 공유 단위나 원시 트랜잭션에서의 최외곽 호출은 거부한다. 직접 삭제 단위마다
    시작 세대와 요청 팩을 검증하고 재인가한다. 빌더는 로더 내부 표식을 받아 임베딩 뒤
    실제 단위에서 구성을 재검사하고 시작 세대 및 요청 팩을 검증한다. 재귀 인가도 유지한다.
    공유 신원 충돌은 skip으로 세고 전체 요청 키와 고정 사유 코드로 경고한다.
    비공유 모드는 기존 호출당 인가를 유지한다. 호출 사이 전체 적재 원자성은 보장하지 않는다.

    `doc_node_spaces`는 F4-b `live_pack_state` 의 반환이다 — **필수 인자**다.
    노드가 이번 적재에서 space X 로 확인됐는데 doc_nodes 에 다른 space Y 의 행이
    남아 있는 경우 그 자리에서 Y 행을 지운다(F4-c). 한동안 기본값 `None` 으로
    받아 생략을 허용했는데, 그러면 호출자가 안 넘겨도 예외 없이 이 정리가
    **조용히 꺼진다** — 그리고 그 누락을 `incremental_finalize`(F4-d)가 못 잡는다.
    F4-d 의 doc 축 후보는 `set(doc_node_spaces) - bypack_node_ids` 라 **입력에
    아직 있는 노드**(bypack_node_ids 안)의 이종 space 잔재는 그쪽 후보에 안 잡힌다
    — 그게 정확히 F4-c 의 몫이다. 조용히 꺼지면 타입 변경 잔재가 영영 안 걷힌다.
    빈 dict(`{}`)는 유효하다 — "대사할 doc 행이 없다"는 사실이고, 없는 것과는
    다르다.

    반환: (n_new, n_chg, n_same, skip, err, bypack_ids, vec_unrecovered).
    `err`는 적재 오류와 정리 오류의 합계다. 반환 객체의 `ingest_err`와
    `cleanup_err` 속성은 두 오류를 따로 제공한다.

    #301: 이 함수는 doc 행 유실 회수(R2, 아래 `doc_row_missing`) 발동 횟수를
    지역 카운터 `n_doc_recovered` 로 세지만 반환값에는 안 싣는다. 대신 진행
    print 줄과 루프 종료 직후의 집계 `log.warning` 으로만 나간다. 이 카운터는
    `add_node` 의 `res["stores"]["docs"]` 상태 문자열을 안 본다. 그 문자열은
    #375(문서 upsert 성공 뒤 같은 try 블록의 audit_log 실패가 성공한 쓰기를
    에러로 덮어쓴다)로 오염될 수 있다. `doc_row_missing` 은 이번 런 **시작
    시점**의 `live_pack_state` 스냅샷에서 나온 사실이라 그 오염 경로에 안
    걸린다.

    `vec_unrecovered`(#377, `load_chunks_incremental`의 `recover_vectors`(#332)와
    같은 패턴): 그래프/문서가 라이브와 같아도 벡터 슬롯만 유실됐을 수 있다.
    열거 가능한 백엔드(R1, `_live_vec_ids`가 이 팩의 벡터 id를 열거할 수 있는
    경우)에서는 `recover_vectors` 값과 무관하게 **항상** 그 유실을 검사해
    chg 경로로 재기록한다 — 팩당 열거 쿼리 1회로 저렴하기 때문에 opt-in으로
    가두지 않는다(반환 튜플 확장과 별개로, 이 갈래는 노드 축의 기본 분류
    자체를 바꾼다 — same이던 노드가 chg가 될 수 있다. 이것이 이 이슈가
    고치는 유실 회수 그 자체다). 열거 불가 백엔드에서는 `recover_vectors=True`
    이고 `vec.get_by_id(node_id) -> dict | None`이 콜러블일 때만 same-후보
    입력 행마다 단건 조회로 존재를 확인한다(배치 열거보다 훨씬 비싸므로
    opt-in). 열거 불가 + opt-out(또는 조회 수단 없음, 또는 조회 예외)이면
    그 행은 기존과 같이 same으로 남되(분류를 바꾸지 않음), 판정 시점에
    벡터 존재를 확인 못 했다는 사실을 `vec_unrecovered`로 세고 루프 종료 후
    원인을 구분한 경고 로그를 남긴다 — 조용히 same으로 묻지 않는다. 이
    카운터는 최종 same/chg 분류와 무관하게 "판정 시점에 미확인"이라는
    사실만 정확히 반영한다(doc 유실로 이미 chg 낙하가 확정된 행도 포함).

    **`vec is None`(벡터 축 자체가 없는 배포)은 위 opt-out 갈래와 다르다**
    (#377 v3, 구현 보고 검토 뒤 리드 지시 반영). `vec is None`이면 이
    배포에는 애초에 벡터 축이 없다는 뜻이지 유실이 아니다 — `vec_unrecovered`
    를 전혀 올리지 않고(그 행은 0으로 남는다), 원인별 경고도 내지 않는다.
    매 런 반복되는 opt-out 경고를 벡터 축 없는 배포에도 그대로 내면 그
    경고가 영구 잡음이 되어, 정작 벡터 축이 있는데 미확인인 배포의 같은
    경고까지 함께 무시된다. 대신 함수 진입 시 런당 정확히 1회
    `log.debug`로 "벡터 축 없음"만 남긴다(반복 경고가 아니라 단발 관측
    로그).

    반환 튜플 6→7 확장은 파괴적 변경이다. 기존 6-값 위치 언패킹 호출부는
    `ValueError: too many values to unpack (expected 6)`로 즉시 실패한다 —
    조용한 오염보다 시끄러운 실패가 낫다는 `load_chunks_incremental`(#332)과
    같은 설계 철학이다. 이 저장소 안 호출부(시험 전용, 프로덕션 호출 0건)는
    전부 갱신했다. 저장소 밖 소비자는 별도 업그레이드가
    필요하다 — 이 소비자는 #332의 청크 축 확장에도 이미 같은 방식으로
    맞춰 갱신한 전례가 있다.

    **열거 실패(#425)**: 이 함수의 시작 열거가 백엔드 오류로 실패하면
    `_live_vec_ids_or_unconfirmed` 가 "벡터 상태 미확인"으로 접는다. 적재는
    끝까지 가고, 열거 결과로 존재를 확인하지 못한 same 후보의 벡터 유실 회수는
    단건 조회로도 확인하지 못할 때만 보류한다. 단건 조회가 부재를 확인한 행은
    회수를 시도하고 미확인으로 세지 않는다. 보류한 행은 `vec_unrecovered` 에
    세어지고 경고가 남는다. 반환 형태는 그대로다.

    성능 요구치(판정 비용, 코드가 바뀌어도 유지되는 상한): 열거 조회
    (`_live_vec_ids`)는 실행당 정확히 1회. 단건 조회(opt-in, 열거 불가일
    때만)는 판정 루프가 처리하는 입력 노드 id당 최대 1회(#1168부터 id마다
    첫 행만 다룬다). 실제 회수 "쓰기"는
    기존 `builder.add_node` 경로(`write_gate.node_identity_conflict`가
    자신의 `get_by_id` 프로브를 이미 호출함, #377 이전부터 모든 chg 행에
    있던 비용)를 그대로 타므로 이 요구치에 포함하지 않는다.
    """
    require_live_data("load_nodes_incremental")
    n_new = n_chg = n_same = skip = ingest_err = cleanup_err = 0
    grammar_reasons: Counter = Counter()
    refused: Counter = Counter()
    respaced = 0
    first_rows = _FirstRows()
    changed_types: Counter = Counter()
    n_doc_recovered = 0
    vec_unrecovered = 0  # #377: 판정 시점에 벡터 존재를 확인 못 한 same-후보 입력 행 수
    bypack_ids: set[str] = set()
    # R3(#142 재리뷰): 파일이 확정한 노드별 최종 타입 — 루프 말미의 구 타입
    # 행 스윕이 대조 기준으로 쓴다. same-continue **앞**에서 수집해야 same
    # 판정 노드(정확히 목표 상태)도 스윕이 놓치지 않는다.
    file_types: dict[str, str] = {}

    def _drop_space(other_space: str, node_id: str) -> bool:
        """노드가 떠난 space 의 등록부 행과 doc 행을 지운다. doc 행을 지웠으면 True 다(#1140).

        등록부 행은 #635 앞의 판이 쓴 것이다. 먼저 지운다. 실패하면 doc 행이 남아 다음 증분이 `doc_node_spaces` 로 다시 시도한다.
        """
        with write_unit():
            sql.unregister_node(other_space, node_id)
            deleted = docs.delete_node_doc(other_space, node_id)
            if deleted:
                record_pack_write(sql, pack_name, ingested=False, row=pack_row)
        return deleted

    def _cleanup_stale_doc_spaces(
        node_id: str, space: str, already_deleted_spaces: frozenset[str] = frozenset(),
    ) -> None:
        """이 node_id 가 이번에 `space` 로 확정됐다 — doc_node_spaces 에 기록된
        다른 space 의 doc 행은 이제 고아다.

        `incremental_finalize` 의 doc 축 정리(F4-d)가 증분 사이에 놓친 것을
        뒤에서 한 번 더 쓸어가긴 하지만, 그 전까지 다른 space 의 stale 행이
        살아 있으면 검색이 옛 space 로도 이 노드를 반환한다. 여기서 즉시
        지우면 그 창을 없앤다. 멱등이다 — 이번에 실패해도(반환 False·예외)
        다음 실행이 `doc_node_spaces` 를 다시 계산해 재시도한다.
        """
        nonlocal cleanup_err
        if not doc_node_spaces or node_id in version_owned:
            # 판본 소유 id는 이종 공간 정리에서 건너뛴다(#808 계약 10.2절).
            return
        stale = doc_node_spaces.get(node_id, set()) - {space} - already_deleted_spaces
        for other_space in stale:
            try:
                ok_del = _drop_space(other_space, node_id)
            except Exception as exc:
                cleanup_err += 1
                if shared is not None:
                    log.warning("노드 정리 %s/%s reason=stale_doc_delete_failed", other_space, node_id)
                else:
                    log.warning("doc 이종 space 정리 오류 %s space=%s: %s", node_id, other_space, exc)
                continue
            if not ok_del:
                log.warning("doc 이종 space 정리 실패(반환 False) %s space=%s", node_id, other_space)

    # 진입 게이트 순서(형제 축 load_chunks_incremental과 같다): require_live_data
    # (위), principal, authorize, 그 뒤에야 어떤 스토어에든 닿는다. 이 순서는
    # 두 이슈가 차례로 세웠다.
    # - PR #421 인라인 리뷰(codex, P2, 2026-09-28): 미바인딩 principal 호출은
    #   벡터 백엔드에 도달하면 안 된다. 정확한 보장은 "principal 오류가 항상
    #   최초 오류"가 아니라 "미바인딩 호출은 벡터 접근에 도달하지 않는다"이다.
    #   require_live_data가 먼저 실패하면 그 오류가 대신 난다.
    # - #424: same 판정 행은 builder.add_node()(팩 소유권 authorize()가 도는
    #   자리)를 부르지 않는다. 그 경로의 doc 공간 잔재 정리와 루프 뒤 구 타입
    #   행 스윕이 인가 없이 삭제했다. 그래서 인가는 벡터 유무와 무관하게
    #   진입에서 한 번 건다. 이 함수의 모든 분기(same 정리, 스윕, 구 타입
    #   삭제, 벡터 접근)가 이 한 지점을 지난다. 분기마다 따로 걸지 않는다.
    # 게이트: tests/test_pack_load_r15_node_vec_gates.py::
    # TestNodeVecAccessGatedByPrincipal, tests/test_pack_load_r16_node_same_delete_gate.py.
    principal = _require_bound_principal()
    if sql is None:
        raise ValueError(
            "load_nodes_incremental: sql은 필수다(팩 소유권 인가, #424)")
    pack_row = authorize(sql, principal, pack_name)
    input_rows = _iter_input(nodes_file, "node")
    upcoming = _node_sources(builder, pack_name, nodes_file, True, upcoming_source_ids)
    check_data_dir(sql, graph, docs, vec)
    required = [graph, docs, sql]
    if vec is not None:
        required.append(vec)
    shared, incarnation = _loader_shared_entry(
        sql, principal, pack_name, docs=docs, graph=graph, vec=vec, node_indexes=True)

    def write_unit():
        return _loader_write_unit(shared, sql, principal, pack_name, incarnation,
                                  docs=docs, graph=graph, vec=vec, node_indexes=True)

    pending = _node_slots(builder, pack_name, incarnation)
    finished = _audit_incremental(docs, principal, pack_name, "nodes", pack_row, append_only,
                                  {"nodes": live_nodes, "docs": doc_node_spaces})

    # 판본 소유 id(#808 계약 10.2절). 이종 공간 정리와 구 타입 행 정리가 건너뛴다.
    version_owned = version_owned_ids(graph, pack_name)["nodes"]

    # #374: same 판정이 문서 sink 자신의 값(node_type 컬럼, properties)도 보도록
    # 문서 행 지문을 한 번 읽는다. 호출자가 넘긴 `doc_node_spaces` 는 행 존재만
    # 말하므로 값 비교에는 못 쓴다. 시그니처를 바꾸지 않으려고 이 함수가 직접 읽는다
    # (소비 저장소는 `doc_node_spaces` 만 넘긴다).
    doc_fps = _doc_node_fingerprints(docs, pack_name)
    n_doc_stale = 0
    n_doc_unreadable = 0

    # R1(#377, load_chunks_incremental의 #142 재리뷰 패턴 이식): 그래프/문서가
    # 라이브와 같아도 벡터만 유실됐을 수 있다. 열거 가능 백엔드에서는
    # recover_vectors 값과 무관하게 항상 검사한다(§5: principal 검사를
    # 통과한 실행당 1회, 저렴).
    vec_set, vec_enum_failed = _live_vec_ids_or_unconfirmed(vec, pack_name)

    # #377 v3(구현 보고 검토 뒤 리드 지시, 설계 v3 §4): `vec is None`은
    # 이 배포에 벡터 축 자체가 없다는 뜻이지 유실이 아니다. 아래 opt-out
    # 갈래(열거 불가 + 조회 수단 없음)와 같은 취급으로 매 런
    # `vec_unrecovered`를 올리고 경고를 반복하면, 벡터 축 없는 배포에서 그
    # 경고가 영구 잡음이 되어 실제 유실 경고의 신호까지 함께 죽인다(codex
    # 좁은 검증 PASS, 2026-09-28). 이 배포에는 "확인 못 함"이 아니라 "확인할
    # 대상 자체가 없다" — 카운터도 원인별 경고도 내지 않고, 런당 정확히
    # 1회만 관측용 debug 로그를 남긴다.
    vec_axis_absent = vec is None
    if vec_axis_absent:
        log.debug("%s 증분: 벡터 축 없음(vec=None) — 벡터 유실 판정을 skip한다", pack_name)

    # #377: vec_set 이 None(열거 불가)이어도 백엔드가 단건 조회를 지원하면
    # recover_vectors=True 로 그 수단을 켠다. `available` 을 확인 안 하면
    # "확인 안 됨"(백엔드 비활성)을 "확인된 부재"로 격상시킬 위험이 있다.
    vec_get_by_id = _vector_reader(vec) if recover_vectors and getattr(vec, "available", False) else None

    for row in input_rows:
        space, node_type, node_id, props = transform_node(pack_name, row)
        if repeated := first_rows.repeats(node_id, _node_content(graph, space, node_type, node_id, props)):
            # 뒤 행을 쓰면 적재할 때마다 첫 행과 서로를 바꾼다(#1168).
            if repeated == "other":
                ingest_err += 1
                log.warning("노드 %s/%s/%s reason=duplicate_id", space, node_type, _safe_summary_token(str(node_id)))
            continue
        if is_reserved_id(node_id):
            # 판본 소유 id의 접두사는 판본 쓰기만 쓴다. DB 트리거보다 먼저 거부한다(#808 계약 10.3절).
            skip += 1
            grammar_reasons[("reserved_id", "node_id", "unreserved", "reserved")] += 1
            log.warning("노드 %s/%s/%s reason=reserved_id", space, node_type, node_id)
            # 아직 쓰지 않은 개정본으로 가는 엣지를 skip이 아니라 err로 세려고 끝점을 기억한다(#1023).
            # 저장된 개정본은 load_edges가 저장소에서 찾는다(#1048).
            id_map[node_id] = (space, node_type)
            continue
        id_map[node_id] = (space, node_type)
        bypack_ids.add(node_id)  # add 성공 여부와 무관하게 항상(엣지 endpoint·삭제 대조용)
        respaced += dropped_node_space(row, props)
        if (given := row.get("node_type", "Concept")) != node_type:
            changed_types[str(given), node_type] += 1
        file_types[node_id] = node_type  # same-continue 앞 — same 판정 노드도 스윕 대상에 든다

        live = live_nodes.get(node_id)
        if live is not None:
            state = _node_state(graph, node_type, node_id, space, props, live, doc_node_spaces, doc_fps)
            # 이 행의 나머지 처리(doc 대사, 구 타입 스윕, 쓰기 시도)도 정규화한 공간을 쓴다.
            space = state.space
            if state.same:
                doc_row_missing, doc_row_stale = state.doc_missing, state.doc_stale
                n_doc_unreadable += state.doc_unreadable

                # R1/opt-in(#377): doc 과 독립으로 벡터 유실을 판정한다. 하나의
                # if/else 에 얹으면 ①벡터만 유실인데 doc 로그가 같이 찍히거나
                # ②doc 유실로 chg 낙하가 이미 확정된 행에서 vec_unrecovered
                # 증가가 누락되는 오류가 생긴다(설계 v2 §7, codex 1라운드
                # 차단 사유 1) — 그래서 완전히 분리한다.
                vec_row_missing = False
                if vec_set is not None:
                    vec_row_missing = _vector_lost(vec_set, node_id)
                elif vec_get_by_id is not None:
                    try:
                        hit = vec_get_by_id(node_id)
                    except Exception as exc:
                        vec_unrecovered += 1
                        if shared is not None:
                            log.warning("노드 벡터 조회 오류(%s) %s/%s/%s reason=vector_read_failed",
                                        pack_name, space, node_type, node_id)
                        else:
                            log.warning(
                                "노드 단건 벡터 조회 오류(%s) %s: %s — 미확인으로 남긴다",
                                pack_name, node_id, exc)
                    else:
                        owner = slot_owner(hit.get("metadata") if hit else None)
                        if hit is None or owner != pack_name:
                            vec_row_missing = True
                elif not vec_axis_absent:
                    # 열거 불가 + (opt-out 이거나 단건 조회 수단이 없다) — 판정
                    # 시점에 존재를 확인 못 했다. doc_row_missing 때문에 이 행이
                    # 뒤에서 chg 로 낙하해도 이 증가는 그대로 유효하다(§5/§7:
                    # "판정 시점 미확인"이라는 사실만 반영, 최종 분류와 무관).
                    vec_unrecovered += 1
                # else(vec_axis_absent): 벡터 축 자체가 없는 배포 — 유실이
                # 아니므로 vec_row_missing 은 False 로 남고 vec_unrecovered 도
                # 안 오른다(#377 v3, 위 진입 전 설명 참고).

                if not doc_row_missing and not doc_row_stale and not vec_row_missing:
                    n_same += 1
                    # F4-c: 노드 자체는 안 바뀌었어도 doc 이 다른 space 를 가리키는
                    # 채로 남아 있을 수 있다(예: 지난 증분이 이 정리 전에 실패했다).
                    # same 경로도 확인한다.
                    _cleanup_stale_doc_spaces(node_id, space)
                    err = ingest_err + cleanup_err
                    done = n_new + n_chg + n_same + skip + ingest_err
                    if done % 500 == 0:
                        print(f"    …노드(증분) {done} (new={n_new} chg={n_chg} same={n_same} skip={skip} err={err} doc_recovered={n_doc_recovered} vec_unrecovered={vec_unrecovered})", flush=True)
                    continue
                if doc_row_missing:
                    log.warning("doc 행 유실 회수(%s) %s space=%s", pack_name, node_id, space)
                    n_doc_recovered += 1  # #301: 집계. 매 런 0 이 아니면 doc 쓰기가 지속 실패 중이란 신호
                if doc_row_stale:
                    log.warning("doc 행 값 어긋남 회수(%s) %s space=%s", pack_name, node_id, space)
                    n_doc_stale += 1  # #374: 집계. 쓰기 성공이 아니라 재기록 시도 건수다
                if vec_row_missing:
                    log.warning("벡터 유실 회수(%s) %s", pack_name, node_id)
                # doc, vec 둘 중 하나라도 missing 이면 same 으로 안 잡고 아래
                # chg 낙하 경로로 흐른다 — live[0]==node_type 이므로 stale_typed
                # 는 자연히 None(구 타입 삭제 로직 미개입, R2 와 동일한 안전성
                # 근거).

        # 타입이 바뀐 구 행은 **새 노드가 실제로 저장된 뒤에** 지운다(아래).
        #
        # 종전에는 `add_node` **전에** 지웠다. 그러면 저장이 실패했을 때 구 노드와
        # cascade 엣지가 이미 없어 **재시도로도 복구되지 않는다** — 다음 증분은
        # `live is None` 으로 보고 다시 시도하다 같은 이유로 또 실패한다. 영구 소실이다.
        # Qualified graph identity is node_id alone, so a type change cannot
        # briefly coexist with the old row. The explicit graph writer rejects
        # that identity conflict; this cleanup remains only for legacy rows
        # observed by a read-only migration or recovery path.
        stale_typed = (live[0], live[1] or space) if (live and live[0] != node_type) else None
        if stale_typed is not None and node_id in version_owned:
            stale_typed = None  # 논리 대상의 구 타입 행은 지우지 않는다(#808 계약 10.2절).

        # Read the source before the broad write try. A missing source reader,
        # source error, or malformed result must stop before this node can
        # overwrite a same-id chunk vector. Earlier rows keep the loader's
        # existing row-at-a-time commits. No store holds an id that cannot be
        # stored, so the write rejects that row alone (#1418).
        try:
            shared_source = _can_be_stored(graph, node_id) and _same_pack_source(docs, node_id, pack_name)
        except Exception as exc:
            if shared is not None:
                from opencrab.common.graph_identity import PropertyDecodeDepthError

                log.warning("노드 원본 판독 오류(%s) %s/%s/%s reason=source_read_failed",
                            pack_name, space, node_type, node_id)
                if isinstance(exc, PropertyDecodeDepthError):
                    ingest_err += 1
                    continue
            raise

        try:
            # Qualified graph identity makes ``upsert_node`` a
            # create-or-verify write: an existing row with a different
            # digest is rejected. Every update of a live row therefore
            # needs the CAS digest — a property-only change included, not
            # only a type change. Passing it only for type changes made
            # every property drift fail with ``node identity conflict``
            # (2026-09-02, measured on one pack). A store without
            # ``get_node_digest`` keeps the legacy upsert path.
            expected_current_digest = None
            if live is not None:
                get_digest = getattr(graph, "get_node_digest", None)
                if callable(get_digest):
                    expected_current_digest = get_digest(node_id, node_type=live[0]) or None
                if stale_typed is not None:
                    if not callable(get_digest):
                        raise RuntimeError("graph store cannot CAS-reclassify a node")
                    if not expected_current_digest:
                        raise RuntimeError(f"current node digest unavailable: {node_id}")
            defer = not shared_source and _can_defer_node(row, upcoming, vec_set)
            res = builder.add_node(space, node_type, node_id, properties=props,
                                     pack_id=pack_name, origin="server", _row_audit=False,
                                     _vector_hold=VECTOR_OF_SOURCE if shared_source or defer else "",
                                     _expected_current_digest=expected_current_digest,
                                     **({"_expected_pack_incarnation": incarnation, "_loader_write": True} if shared is not None else {}))
            if defer and _slot_deferred(res):
                pending.ids.add(node_id)
            # **영수증을 본다.** `add_node` 는 스토어 실패를 예외로 올리지 않고 반환
            # dict 에 적는다. `load_write_failures()` 가 비어 있을 때만
            # 저장된 것이다. 모르는 상태와 빠진 키도 실패다(#1023).
            fails = load_write_failures(res, "node")
            if fails:
                ingest_err += 1
                if shared is not None:
                    for store, _status in fails:
                        log.warning("노드 저장 실패 %s/%s/%s store=%s reason=store_write_failed",
                                    space, node_type, node_id, store)
                else:
                    log.warning("노드 저장 실패 %s (%s/%s): %s",
                                node_id, space, node_type, _failure_text(fails))
            else:
                already_deleted_spaces: frozenset[str] = frozenset()
                if stale_typed is not None:
                    # 새 행이 저장된 뒤에만 구 타입 행을 지운다.
                    try:
                        with write_unit():
                            _delete_graph_node(graph, sql, pack_row, stale_typed[0], node_id)
                    except Exception as exc:
                        # R3(#142 재리뷰): 즉시 신호 — 이 실패는 warning 만 남기고
                        # err 미계수였다. live_pack_state 는 node_id 로 collapse
                        # 하므로(신 행이 이겨 구 행을 가린다) 다음 런이 same 으로
                        # 보고 재시도하지 않아 구 행 + cascade 엣지가 영구 잔존했다
                        # — err+1 은 즉시 신호, 루프 말미 스윕(아래)이 구조적 회수다.
                        cleanup_err += 1
                        if shared is not None:
                            log.warning("노드 정리 %s/%s reason=stale_node_delete_failed", stale_typed[0], node_id)
                        else:
                            log.warning("구 타입 노드 삭제 실패 %s(%s): %s",
                                        node_id, stale_typed[0], exc)
                    # space 동일성 가드(2026-08-12, 이관 회귀 수정): `doc_nodes`
                    # PK 는 `(space, node_id)` 로 타입을 안 담는다. space 가 같으면
                    # 위 `add_node` 의 `upsert_node_doc` 이 **같은 행을 이미 신 값으로
                    # 갱신**했으므로 지울 구 행이 없다 — 여기서 지우면 방금 갱신한
                    # 행이 사라진다(2026-08-12 실측: doc 행 0 소실). space 가 다를
                    # 때만 구 space 행이 별도로 남아 삭제 대상이다. 원본(이관 전)은
                    # 삭제가 add_node **앞**이라 이 문제가 없었고, 저장 실패 시 영구
                    # 소실을 막으려 저장-후-삭제로 순서를 바꾼 것(위 주석)이 이 가드를
                    # 필요하게 만들었다.
                    if stale_typed[1] != space:
                        try:
                            if _drop_space(stale_typed[1], node_id):
                                already_deleted_spaces = frozenset({stale_typed[1]})
                        except Exception as exc:
                            cleanup_err += 1
                            if shared is not None:
                                log.warning("노드 정리 %s/%s reason=stale_doc_delete_failed", stale_typed[1], node_id)
                            else:
                                log.warning("구 타입 노드 doc 삭제 실패 %s(%s): %s",
                                            node_id, stale_typed[1], exc)
                # F4-c: 저장이 확인된 뒤 doc_node_spaces 기준으로 다른 space 의
                # doc 행을 정리한다. stale_typed 삭제와는 별개다 — 저건 "타입이
                # 바뀐 구 행"이고 이건 "같은 노드가 다른 space 로도 찍혀 있던 것"이다.
                _cleanup_stale_doc_spaces(node_id, space, already_deleted_spaces)
                if live is None:
                    n_new += 1
                else:
                    n_chg += 1
        except GrammarValidationError as exc:
            skip += 1
            id_map[node_id] = _SkippedNode(id_map[node_id])
            grammar_reasons[exc.reason] += 1
            if shared is not None:
                log.debug("노드 검증 %s/%s/%s reason=grammar_rejected", space, node_type, node_id)
            else:
                log.debug("노드 문법위반 skip %s (%s/%s) reason=%s", node_id, space, node_type, exc.reason)
        except IdentityUnverifiableError as exc:
            # 저장된 행의 소유를 읽지 못했다. 입력의 거부가 아니라 저장소의 실패다(#1023).
            ingest_err += 1
            if shared is not None:
                log.warning("노드 신원 확인 실패 %s/%s/%s reason=node_identity_unverifiable", space, node_type, node_id)
            else:
                log.warning("노드 신원 확인 실패 %s: %s", node_id, exc)
        except IdentityWriteRejectedError as ve:
            skip += 1
            refused[_refusal(ve)] += 1
            if shared is not None:
                log.warning("노드 신원 충돌 %s/%s/%s reason=node_identity_conflict", space, node_type, node_id)
            else:
                log.debug("노드 검증 skip %s (%s/%s): %s", node_id, space, node_type, ve)
        except ValueError as ve:
            skip += 1
            refused[_refusal(ve)] += 1
            if shared is not None:
                log.debug("노드 검증 %s/%s/%s reason=validation_rejected", space, node_type, node_id)
            else:
                log.debug("노드 검증 skip %s (%s/%s): %s", node_id, space, node_type, ve)
        except Exception as exc:
            ingest_err += 1
            if shared is not None:
                log.warning("노드 오류 %s/%s/%s reason=node_write_failed", space, node_type, node_id)
            else:
                log.warning("노드 오류 %s: %s", node_id, exc)

        err = ingest_err + cleanup_err
        done = n_new + n_chg + n_same + skip + ingest_err
        if done % 500 == 0:
            print(f"    …노드(증분) {done} (new={n_new} chg={n_chg} same={n_same} skip={skip} err={err} doc_recovered={n_doc_recovered} vec_unrecovered={vec_unrecovered})", flush=True)

    # #301: doc 행 유실 회수(R2) 누적 집계. 매 런 0 이 아니면 doc 쓰기가
    # 지속 실패 중이라는 신호다. R3 구 타입 스윕(아래)은 별개 축이라 이
    # 집계 앞에서 낸다.
    if n_doc_recovered:
        log.warning(
            "%s 증분 doc 행 유실 회수 누적 %d건(전체 chg=%d), 매 런 "
            "반복되면 doc 쓰기가 지속 실패 중이라는 뜻이다(#301)",
            pack_name, n_doc_recovered, n_chg)

    # #374: 문서 행 값 어긋남 재기록 시도 누적 집계. 쓰기가 계속 실패하면 그래프는
    # 수렴해도 이 값이 매 런 0 아래로 안 떨어진다(#301 과 같은 신호 형태).
    if n_doc_stale:
        log.warning(
            "%s 증분 doc 행 값 어긋남 회수 누적 %d건(재기록 시도 건수, 성공 건수가 "
            "아니다), 매 런 반복되면 doc 쓰기가 지속 실패 중이라는 뜻이다(#374)",
            pack_name, n_doc_stale)

    # #374: 값 비교를 못 한 행. 입력 행 중 문서 값을 비교하지 못한 건수를 한 번 알린다.
    # 지문 조회 자체가 실패한 런은 정상 행도 비교하지 않았다.
    if doc_fps is None:
        log.warning("%s 증분 doc 행 해석 불가 비교 생략: 지문 조회 실패로 이번 런 전체의 "
                    "문서 값을 비교하지 않았다(#374)", pack_name)
    elif n_doc_unreadable:
        log.warning("%s 증분 doc 행 해석 불가 비교 생략 %d건: 문서 값을 읽거나 지문으로 "
                    "만들 수 없어 비교하지 않았다(#374)", pack_name, n_doc_unreadable)

    # #377: 벡터 유실 회수 미확인 누적 집계. load_chunks_incremental(#332)의
    # 종료 후 경고와 같은 패턴 — 실행당 1회, 세 원인 중 무엇으로 미확인이
    # 남았는지 정확히 구분한다(원인이 실제와 어긋나면 소비자가 잘못된 조치를
    # 취한다).
    if vec_unrecovered:
        if vec_enum_failed:
            log.warning(
                "벡터 유실 회수 미확인(%s): 벡터 ID 열거 실패로 %d건 확인 못 함. "
                "다음 적재가 열거에 성공하면 회수한다", pack_name, vec_unrecovered)
        elif not recover_vectors:
            log.warning(
                "벡터 유실 회수 미확인(%s): 열거 불가 백엔드에서 %d건 확인 못 함 — "
                "recover_vectors=True 로 단건 조회 회수를 켤 수 있다",
                pack_name, vec_unrecovered)
        elif vec_get_by_id is None:
            log.warning(
                "벡터 유실 회수 미확인(%s): %d건 — 단건 조회를 지원하지 않거나 "
                "백엔드가 비활성이다", pack_name, vec_unrecovered)
        else:
            log.warning(
                "벡터 유실 회수 미확인(%s): %d건 — 단건 조회 오류로 확인하지 못했다",
                pack_name, vec_unrecovered)

    # ── R3(#142 재리뷰): 구 타입 행 구조적 회수(매 런) ──────────────────────
    # 위 저장-후-삭제 순서 안에서 `graph.delete_node` 가 실패하면(경합·스토어
    # 일시 오류) 구 타입 행이 warning(+err, 위)만 남기고 그 실행에서는 못
    # 지워진다. `live_pack_state` 는 node_id 로 collapse 해 신 행이 구 행을
    # 가리므로 다음 런이 same 으로 보고 재시도하지 않는다 — 매 런 팩 스코프로
    # 훑어 파일이 확정한 타입 행이 실재하는 노드의 나머지 타입 행을 지운다
    # (cascade 엣지 포함). 즉시 err 계수(위)와 별개로 **다음 런까지 남지
    # 않게** 하는 구조적 안전망이다.
    def _is_anchor(node_id: str) -> bool:
        return _is_anchor_node(node_id, live_nodes.get(node_id, (None, None, {}))[2])

    for node_id, types in _dup_type_node_rows(graph, pack_name).items():
        if len(types) < 2:
            continue                        # 중복 타입 없음 — 스윕 대상 아님
        file_type = file_types.get(node_id)
        if file_type is None or file_type not in types:
            # 이번 적재 밖이거나(입력에 없는 node_id) 파일 타입 행이 아직
            # 없다(= add_node 실패 상태) — **보존**(:816 현상 유지 원칙과 동일
            # 근거: 파일 타입 행마저 없는데 구 행을 지우면 영구 소실이다).
            continue
        if _is_anchor(node_id):
            continue                        # 실데이터 도달 불가지만 다른 삭제 지점과 일관
        if node_id in version_owned:
            continue                        # 판본 소유 id는 건너뛴다(#808 계약 10.2절)
        for stale_type in types - {file_type}:
            try:
                with write_unit():
                    _delete_graph_node(graph, sql, pack_row, stale_type, node_id)
            except Exception as exc:
                cleanup_err += 1
                if shared is not None:
                    log.warning("노드 정리 %s/%s reason=stale_type_delete_failed", stale_type, node_id)
                else:
                    log.warning("구 타입 행 스윕 삭제 실패 %s(%s): %s", node_id, stale_type, exc)
            else:
                log.warning("구 타입 행 스윕 삭제(%s) %s(%s)", pack_name, node_id, stale_type)

    _print_node_skip_reasons(pack_name, grammar_reasons)
    _print_refused_nodes(pack_name, refused, respaced)
    first_rows.report(pack_name, "노드")
    _print_changed_types(pack_name, changed_types)
    err = ingest_err + cleanup_err
    finished(new=n_new, changed=n_chg, same=n_same, skipped=skip, failed=err)
    pending.publish(builder._sql, pack_name)
    return NodeIncrementalResult(
        (n_new, n_chg, n_same, skip, err, bypack_ids, vec_unrecovered),
        ingest_err=ingest_err,
        cleanup_err=cleanup_err,
        repeated_same=first_rows.same,
        repeated_other=len(first_rows.other),
    )


class EdgeEndpointUnresolvedError(RuntimeError):
    """엣지의 끝점 노드가 저장소에 있는데 공간을 알 수 없어 관계를 정하지 못했다. 마감을 돌리면 안 된다(#1048)."""


def _endpoint_reader(graph, id_map):
    """엣지 끝점의 `(space, node_type)`을 찾는 함수를 돌려준다. 저장소에도 입력에도 없는 노드는 None이다(#1048).

    저장된 공간이 먼저다. 관계는 끝점의 공간으로 정해지고, 노드 입력에는 없거나 저장이 거부된 노드가 있다.
    저장된 공간이 없으면 저장된 유형의 공간이고, 유형으로도 모르면 `id_map`이다. 노드가 저장소에 있는데 어느
    쪽도 공간을 주지 못하면 예외다. 유형의 공간과 `id_map`의 공간이 서로 달라도 예외다. 어느 쪽이 맞는지 알 수
    없고, 틀린 쪽으로 정하면 관계가 바뀌어 마감이 옛 엣지를 지운다(#1103).
    그래서 None인 끝점은 저장소에 없는 노드뿐이고, 그 엣지는 반영 목록에서 빠져도 된다. id마다 한 번만
    읽는다. 예외로 끝나면 호출자가 연 작업 단위도 커밋되지 않는다.
    """

    @cache
    def endpoint(node_id):
        given = id_map.get(node_id)
        if not _can_be_stored(graph, node_id):
            return given
        try:
            rows = graph.get_nodes_by_id(node_id)
            if len(rows) == 1 and isinstance(rows[0].get("space"), str) and rows[0]["space"]:
                return rows[0]["space"], rows[0]["node_type"]
            typed = space_for_node_type(rows[0]["node_type"]) if len(rows) == 1 else None
            known = given is not None and given[0] in SPACES
            if typed and (not known or given[0] == typed):
                return typed, rows[0]["node_type"]
            if rows and (typed or not known):
                raise EdgeEndpointUnresolvedError(
                    f"엣지의 끝점 노드 {node_id!r}가 저장소에 있지만 공간을 알 수 없다({len(rows)}행). "
                    "이 노드를 맞는 공간으로 노드 입력에 넣거나 저장된 공간을 고친 뒤 다시 적재한다.")
        except Exception:
            _read_failure_voids_writes(graph)
            raise
        return given

    return endpoint


def _can_be_stored(graph, node_id) -> bool:
    """저장소에 있을 수 있는 id인가. 아닌 값으로 조회하면 드라이버가 예외를 내 적재 전체가 멈춘다.

    NUL이 든 id를 SQLite는 저장하고 PostgreSQL은 거부한다."""
    if not isinstance(node_id, str) or not node_id:
        return False
    try:
        node_id.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return "\x00" not in node_id or graph._dialect.name == "sqlite"


def _unchanged_edges(builder, rows, pack_name, started) -> list[bool]:
    """행마다 ``add_edge``로 보내지 않아도 되는가. 저장소가 받지 못하는 id의 행은 묻지 않는다."""
    ask = [i for i, row in enumerate(rows)
           if _can_be_stored(builder._graph, row[2]) and _can_be_stored(builder._graph, row[5])]
    answer = [False] * len(rows)
    for i, same in zip(ask, builder.unchanged_edges(
            [rows[i][1:7] for i in ask], pack_id=pack_name, **started), strict=True):
        answer[i] = same
    return answer


def load_edges(
    pack_name: str,
    edges_file: Path,
    builder: OntologyBuilder,
    id_map: dict[str, tuple[str, str]],
    applied: set | None = None,
    reasons: Counter | None = None,
    *,
    replace_changed: bool = False,
    counters: Counter | None = None,
) -> tuple[int, int, int]:
    """엣지 적재. 반환: (ok, skip, err)

    `replace_changed=True`(키워드 전용, 기본 False)는 이 팩이 소유한 기존 엣지와 키
    (from_id, relation, to_id)가 같고 속성만 다른 행을 CAS 로 교체한다. 기본값에서는
    종전과 같이 그 행이 `EdgeIdentityConflict` 로 err 에 센다. 행마다
    `builder.add_edge(..., replace_own=True)` 로 보내며, 인가와 소유 팩 확인은 엣지 생성과
    같은 경로(`add_edge` 안의 `authorize`)가 맡는다. 교체는 저장된 속성 전체를 파일
    행의 속성으로 덮어쓴다. 소유 팩이 다른 엣지, `pack_id` 없는 엣지, digest 가 그새
    바뀐 엣지는 교체하지 않고 err 또는 skip 으로 센다.

    같은 호출 안에서 최종 키가 같은 행이 둘 이상이면(`normalize.REL_MAP` 이 여러 원라벨을
    한 관계로 접는다) 첫 행만 교체 후보다. 뒤 행은 `replace_own=False` 로 보내 종전과 같이
    충돌을 err 로 드러낸다. 이렇게 하지 않으면 두 행이 실행마다 서로를 교체한다.

    단일 SQLite에서 도중에 팩이 지워지고 다시 만들어지면 남은 행은 저장되지 않고 err 로 센다(#732).
    그 행의 키도 `applied` 에 들어간다. 쓸 수 없는 팩이면 첫 행 전에 `PackNotFoundError` 나
    `PackForbiddenError` 로 끝난다.

    끝점의 공간은 저장소의 행을 `id_map`보다 먼저 쓴다. 끝점 노드가 저장소에 있는데 공간을 알 수 없으면
    `EdgeEndpointUnresolvedError`로, 조회가 실패하면 그 예외로 끝난다. `applied`가 온전하지 않으므로
    호출자는 마감을 돌리지 않는다(#1048).

    저장된 것과 같은 엣지는 `add_edge`로 보내지 않고 ok 로 센다(#1078). 입력을 `EDGE_BATCH` 행씩 모아 한 번에
    가린다. 행의 모양이 틀리면 첫 묶음 전에 파일을 거부한다. 가려낸 행은 그때 저장되어 있던
    것이다. 같은 묶음을 쓰는 동안 팩이 다시 만들어져도 `ok`로 남고, 쓰려던 행은 err다.

    `counters`는 출력 인자다(`applied`, `reasons`와 같은 관용). 교체한 행 수를
    `counters["replaced"]`에 더한다. 교체 행은 ok 에도 센다(replaced 는 ok 의 부분집합). 보내지 않은 행 수는
    `counters["same"]`에 더한다. 건수가 있으면 각각 요약 한 줄을 출력한다. 저장하지 않은 최상위 필드의 수는
    `counters["unread_fields"]`에 더하고 요약에 이름마다 적는다(#1168).

    skip·err 사유를 (종류, 원라벨, from_space, to_space)로 집계해 **호출부와 무관하게** 요약을
    출력한다 — 사유가 log.debug 뿐이라 미적재 엣지가 카운트만 남고 원인이 증발하던 것을 막는다
    (2026-07-30: 라이브 실손실이 사유 불명으로 누적돼 있었다).
    집계·출력을 함수 안에 두는 이유: 호출부에 맡기면 형제 호출부(reload_nodes_only·
    load_packs_into_kure)가 빠진다 — 실제로 처음엔 그렇게 만들었다가 지적받았다.
    reasons를 넘기면 집계 Counter를 그대로 돌려받는다(호출부 추가 가공용).
    """
    require_live_data("load_edges")
    ok = skip = err = n_replaced = n_blocked = n_same = 0
    if reasons is None:
        reasons = Counter()
    handled_keys: set[tuple[str, str, str]] = set()

    shared_edges = getattr(builder._graph, "shared_file", None) is not None
    principal = _require_bound_principal()
    started = _start_incarnation(builder, principal, pack_name)
    input_rows = _iter_input(edges_file, "edge")
    check_data_dir(builder._sql, builder._graph, builder._docs)
    finished = _audit_load(builder._docs, principal, pack_name, "edges")
    endpoint = _endpoint_reader(builder._graph, id_map)
    # 관계 이름이 바뀐 라벨의 행이 전에 쓰던 키(#1114). 그런 행이 하나도 저장되지 않은 키는 끝에서 보호한다.
    # 새 키로 가리지 않는다. 다른 라벨의 행이 같은 새 키를 먼저 차지하면 옛 엣지의 속성을 잃는다.
    former_keys: set[tuple[str, str, str]] = set()
    moved: set[tuple[str, str, str]] = set()

    def send(rows) -> None:
        nonlocal ok, skip, err, n_replaced, n_blocked, n_same
        same = _unchanged_edges(builder, rows, pack_name, started)
        sent: set[tuple[str, str, str]] = set()
        for (raw_label, from_space, src_id, relation, to_space, tgt_id, props, src_info, tgt_info,
                replace_own, former_key), unchanged in zip(rows, same, strict=True):
            edge_key = (src_id, relation, tgt_id)
            if unchanged and edge_key not in sent:
                ok += 1
                n_same += 1
                moved.add(former_key)
                continue
            sent.add(edge_key)  # 이 엣지를 읽어 둔 값은 낡았다. 같은 키의 뒤 행도 보낸다.
            try:
                res = builder.add_edge(from_space, src_id, relation, to_space, tgt_id,
                                         properties=props, pack_id=pack_name, origin="server",
                                         replace_own=replace_own, _row_audit=False, **started,
                                         **({"_loader_write": True} if shared_edges else {}))
                # **영수증을 본다.** `add_edge`도 `add_node`와 같은 계약이다 — 스토어
                # 실패를 예외로 올리지 않고 반환 dict에 적으므로, 호출자가 이것을 불러야
                # 실제 성공 여부를 안다(`load_write_failures()`).
                fails = load_write_failures(res, "edge")
                if fails and _only_blocked_by_skipped_node(res, fails, (src_id, src_info), (tgt_id, tgt_info)):
                    skip += 1
                    n_blocked += 1
                    reasons[("끝점 노드 건너뜀", f"{raw_label}:{relation}", from_space, to_space)] += 1
                    log.debug("엣지 끝점 노드 건너뜀 skip %s->%s (%s)", src_id, tgt_id, raw_label)
                elif fails:
                    err += 1
                    reasons[('저장 실패', f'{raw_label}→{relation}', from_space, to_space)] += 1
                    if shared_edges:
                        for store, _status in fails:
                            log.warning("엣지 저장 실패 %s/%s-%s->%s/%s store=%s reason=store_write_failed",
                                        from_space, src_id, relation, to_space, tgt_id, store)
                    else:
                        log.warning("엣지 저장 실패 %s->%s [%s→%s]: %s",
                                    src_id[:8], tgt_id[:8], raw_label, relation, _failure_text(fails))
                else:
                    ok += 1
                    moved.add(former_key)
                    if isinstance(res, dict) and res.get("replaced"):
                        n_replaced += 1
            except IdentityUnverifiableError as exc:
                err += 1
                reasons[("신원 확인 실패", f"{raw_label}:{relation}", from_space, to_space)] += 1
                if shared_edges:
                    log.warning("엣지 신원 확인 실패 %s/%s-%s->%s/%s reason=edge_identity_unverifiable",
                                from_space, src_id, relation, to_space, tgt_id)
                else:
                    log.warning("엣지 신원 확인 실패 %s->%s: %s", src_id, tgt_id, exc)
            except ValueError as ve:
                skip += 1
                identity = shared_edges and isinstance(ve, IdentityWriteRejectedError)
                legal = validate_edge(from_space, to_space, relation)
                reasons[(_refusal(ve) if legal else "grammar 위반",
                         f'{raw_label}→{relation}', from_space, to_space)] += 1
                if identity:
                    log.warning("엣지 신원 충돌 %s/%s-%s->%s/%s reason=edge_identity_conflict", from_space, src_id, relation, to_space, tgt_id)
                else:
                    if shared_edges:
                        log.debug("엣지 검증 %s/%s-%s->%s/%s reason=validation_rejected",
                                  from_space, src_id, relation, to_space, tgt_id)
                    else:
                        log.debug("엣지 거부 skip %s->%s [%s→%s]: %s", src_id[:8], tgt_id[:8], raw_label, relation, ve)
            except Exception as exc:
                err += 1
                # err도 사유를 남긴다 — skip만 집계하면 예외 경로가 감시 밖에 남는다
                reasons[('예외', f'{raw_label}: {type(exc).__name__}', from_space, to_space)] += 1
                if shared_edges:
                    log.warning("엣지 오류 %s/%s-%s->%s/%s reason=edge_write_failed", from_space, src_id, relation, to_space, tgt_id)
                else:
                    log.warning("엣지 오류 %s->%s: %s", src_id[:8], tgt_id[:8], exc)

    rows: list[tuple] = []
    unread: Counter = Counter()
    for row in input_rows:
        unread.update(unread_edge_fields(row))
        raw_label = row.get("label") or row.get("relation") or ""
        src_id    = row.get("source_id") or row.get("from_id") or ""
        tgt_id    = row.get("target_id") or row.get("to_id")   or ""

        src_info = endpoint(src_id)
        tgt_info = endpoint(tgt_id)
        if src_info is None or tgt_info is None:
            skip += 1
            miss = 'src' if src_info is None else ''
            miss += ('+' if miss and tgt_info is None else '') + ('tgt' if tgt_info is None else '')
            reasons[('endpoint 미존재', raw_label, miss, '')] += 1
            log.debug("엣지 endpoint 미존재 skip: %s->%s (%s)", (src_id if shared_edges else src_id[:8]), (tgt_id if shared_edges else tgt_id[:8]), raw_label)
            continue

        from_space = src_info[0]
        to_space   = tgt_info[0]

        # 라벨/공간 해석은 normalize.resolve_edge 가 정본이다(게이트와 공용).
        # 반전이면 space 는 이미 뒤바뀐 값이 오므로 endpoint 도 함께 바꾼다.
        # 어느 표에도 없으면 lowercase 로 귀착 — 원본 라벨은 아래 source_label 로 보존된다.
        from_space, relation, to_space, _reversed = resolve_edge(
            raw_label, from_space, to_space)
        if _reversed:
            src_id, tgt_id = tgt_id, src_id
            src_info, tgt_info = tgt_info, src_info

        if applied is not None:
            # **성공/실패와 무관하게 넣는다.** 이 시점에서 (src_id, relation, tgt_id)는
            # 반전까지 반영된 최종 형태로 확정됐다 — 이 행이 파일에 있다는 사실 자체가
            # "고아가 아니다"의 근거다. 저장이 실패해도 여기 안 넣으면, 이전 증분에서
            # 이미 라이브에 들어가 있는 동일 엣지가 `incremental_finalize`의
            # `stale_edges = live_edges - applied_edges`에 걸려 **삭제**된다
            # (재현: live_edges={('f','r','t')}, applied_edges={('a','r','b')},
            # stale_delete_would_run=True, 2026-08-11 적대 검증).
            applied.add((src_id, relation, tgt_id))

        props = edge_properties(pack_name, row, raw_label, from_space, to_space)

        # 같은 호출에서 이미 처리한 최종 키는 교체 후보가 아니다(위 docstring).
        edge_key = (src_id, relation, tgt_id)
        replace_own = replace_changed and edge_key not in handled_keys
        handled_keys.add(edge_key)
        former = FORMER_RELATION.get((raw_label.upper(), from_space, to_space))
        former_key = (src_id, former, tgt_id) if former else None
        if former_key:
            former_keys.add(former_key)

        rows.append((raw_label, from_space, src_id, relation, to_space, tgt_id, props, src_info, tgt_info, replace_own,
                     former_key))
        if len(rows) >= EDGE_BATCH:
            send(rows)
            rows = []
    send(rows)
    if applied is not None:
        applied |= former_keys - moved

    _print_unread_fields(pack_name, "엣지", "properties", unread)
    if unread and counters is not None:
        counters["unread_fields"] += unread.total()

    if n_same:
        if counters is not None:
            counters["same"] += n_same
        print(f"    [{pack_name}] 엣지 그대로 {n_same}건", flush=True)

    if n_replaced:
        if counters is not None:
            counters["replaced"] += n_replaced
        print(f"    [{pack_name}] 엣지 교체 {n_replaced}건", flush=True)

    if n_blocked:
        # 아래 상위 사유에 들지 못해도 보이게 합계를 따로 낸다(#1023).
        print(f"    [{pack_name}] 끝점 노드 건너뜀: 문법 위반 노드를 가리키는 엣지 {n_blocked}건", flush=True)

    if skip or err:
        # 사유는 log.debug라 조작자에게 보이지 않는다 — 상위 사유를 노출한다.
        # 상위에 안 든 몫도 건수로 밝혀 "일부만 보여주고 숨김"이 되지 않게 한다.
        # 집계 총합은 reasons가 아니라 이 호출에서 센 skip+err로 잡는다 —
        # 호출부가 내용이 든 Counter를 재사용하면 '그 외 -99건' 같은 음수가 나온다.
        shown = [(tuple(_safe_summary_token(str(part)) for part in why), n) for why, n in reasons.most_common(8)]
        print(f"    [{pack_name}] skip/err 사유({len(reasons)}종): " + ' · '.join(
            f'{kind} {lbl} {a}->{b} x{n}' if b else f'{kind} {lbl}({a}) x{n}'
            for (kind, lbl, a, b), n in shown), flush=True)
        assert sum(reasons.values()) == skip + err, (
            f'{pack_name}: 사유 집계 {sum(reasons.values())} != skip+err {skip + err} — '
            f'미집계 경로가 있거나 호출부가 쓰던 Counter를 넘겼다')
        rest = (skip + err) - sum(n for _, n in shown)
        if rest:
            print(f"    … 그 외 {len(reasons) - len(shown)}종 {rest}건", flush=True)

    finished(stored=ok - n_same, replaced=n_replaced, same=n_same, skipped=skip, failed=err)
    return ok, skip, err




def _invalid_chunk_text(row: dict, docs, vec) -> bool:
    """임베딩 계획과 적재에서 같은 행을 뺀다."""
    if row_error("chunk", row) == RowError.TEXT:
        return True
    try:
        row["text"].encode("utf-8")
        reject_nul("text", row["text"], docs, vec)
        reject_nul("metadata", row.get("metadata"), docs, vec)
    except (UnicodeEncodeError, GraphPropertyValidationError):
        return True
    return False


class _ChunkRows(_FirstRows):
    """첫 행의 오류는 id마다 한 번, 내용이 다른 뒤 행은 행마다 센다."""

    def __init__(self) -> None:
        super().__init__()
        self.failed: set[str] = set()

    def errors(self) -> int:
        return len(self.failed) + len(self.other)

    def reject_text(self, row: dict, docs, vec) -> bool:
        """본문 오류로 같은 묶음의 다른 글까지 임베딩에 실패하지 않게 한다."""
        if not _invalid_chunk_text(row, docs, vec):
            return False
        self.failed.add(row["id"])
        log.warning("청크 %s reason=invalid_text", _safe_summary_token(row["id"]))
        return True

    def absent(self, ids: set[str]) -> int:
        return sum(key not in self._first for key in ids)


def _filter_chunk_owners(docs, pack_name: str, ids: list[str], *columns: list) -> set[str]:
    """한 번에 소유를 확인한다. 거부한 행은 벡터와 변경 종류도 같은 자리에서 뺀다."""
    blocked = docs.foreign_node_ids(ids, pack_name, graph=True, sources=True)
    if not blocked:
        return blocked
    if not columns:  # 한 건의 쓰기
        raise OperatorActionError("A node or a source of another pack owns this id.")
    keep = [i for i, key in enumerate(ids) if key not in blocked]
    for column in (ids, *columns):
        column[:] = [column[i] for i in keep]
    log.warning("청크 거부(%s) %d reason=foreign_pack_identity", pack_name, len(blocked))
    return blocked


def _drop_unusable(pack_name: str, exc: InvalidEmbeddingError, failed: set[str], ids: list[str], *columns: list) -> list:
    """쓸 수 없는 벡터를 받은 청크를 묶음에서 빼고 실패로 센다. 남은 청크의 벡터를 같은 순서로 돌려준다(#1465).

    쓰기 잠금 안일 수 있으므로 그 글을 다시 묻지 않는다. 다음 증분 적재가 다시 넣는다.
    """
    for sid, vector in zip(ids, exc.partial, strict=True):
        if vector is None:
            failed.add(sid)
            log.warning("청크 거부(%s) %s reason=unusable_vector", pack_name, sid)
    keep = [i for i, vector in enumerate(exc.partial) if vector is not None]
    for column in (ids, *columns):
        column[:] = [column[i] for i in keep]
    return [exc.partial[i] for i in keep]


def _undo_chunk_vector(vec, docs, pack_name: str, sid: str, txt: str) -> None:
    """벡터를 쓴 뒤 원문을 저장하지 못한 청크의 칸을 저장된 원문에 맞춘다(#1358).

    원문이 없으면 지운다. 옛 원문이 있으면 그 글로 다시 써서 의미 검색에 남긴다.
    """
    try:
        source = docs.get_source(sid)
        if source is None:
            vec.delete([sid], pack_id=pack_name)
        elif source["text"] != txt:
            # `source`만 있는 옛 원문도 이 팩의 것이다. 벡터의 소유 팩은 `pack_id`로 적는다.
            vec.upsert_texts(texts=[source["text"]], ids=[sid], metadatas=[{**source["metadata"], "pack_id": pack_name}])
    except Exception:  # noqa: BLE001 -- 원래 쓰기의 오류만 보고한다.
        pass


def _note_chunk_target(targets: Counter, row: dict) -> None:
    """입력에서 다른 id를 가리키는 참조를 센다. 변환 전의 문자열만 쓴다."""
    meta = row.get("metadata")
    target = meta.get("node_id") if isinstance(meta, dict) else None
    if isinstance(target, str) and target and target != row["id"]:
        targets[target] += 1


def _warn_chunk_targets(pack_name: str, docs, targets: Counter) -> None:
    """다른 팩의 노드를 가리키는 청크 수를 알린다."""
    if not targets:
        return
    try:
        foreign = docs.foreign_node_ids(list(targets), pack_name, graph=True)
        count = sum(targets[key] for key in foreign)
    except Exception as exc:
        log.warning("청크 결속 확인 실패(%s) reason=chunk_node_read_failed error=%s",
                    _safe_summary_token(pack_name), type(exc).__name__)
        return
    if count:
        log.warning("청크 metadata.node_id가 다른 팩의 노드를 가리킴(%s) reason=chunk_names_foreign_node count=%d",
                    _safe_summary_token(pack_name), count)


@_loader_write_boundary
def load_chunks(
    pack_name: str,
    chunks_file: Path,
    vec,
    docs,
    batch_size: int = CHUNK_BATCH,
    *,
    sql,
) -> tuple[int, int]:
    """청크 적재. 반환: (ok, err)

    id마다 첫 행만 쓴다. 글과 메타데이터가 같은 뒤 행은 세지 않고, 다른 뒤 행은 err로 센다(#1168).
    미룬 노드 벡터를 채우지 못한 id는 청크 오류와 합쳐 한 번만 센다(#1252).

    `sql`(등록부 스토어)은 **키워드 전용 필수 인자**다(#205). 기본값을 주는 순간
    "주어지면 인가한다" 가 되는데, 그건 #204 에서 신원 축에서 되돌린 fail-open 과
    같은 형태다. 빠뜨린 호출은 본문에 들어오지도 못하고 `TypeError` 로 죽는다 —
    아무것도 쓰기 전에.

    단일 SQLite 모드는 vec, docs, sql의 공유 구성, 원본 FTS와 벡터 가용성을 검사한다.
    지원 삭제 저널이 없거나 활성 작업 단위 또는 원시 트랜잭션이 있으면 쓰기 전에 거부한다.
    각 단위는 호출 시작 세대와 요청 팩을 검증하고 실제 연결에서 재인가한다.
    벡터 값이 잘못된 글만 err로 세고 나머지는 받은 벡터로 쓴다. 그 밖의 준비 오류는 각 id를 err로 세고 배치를 한 번 비운다.
    시작 실패는 원 예외로 중단한다. 결과 미확인은 `ChunkTransactionUncertainError`,
    정상 본문 뒤 rollback_only는 `LoaderRollbackOnlyError`, 정리 실패는
    `LoaderWriteCleanupError`로 중단한다. 확인된 본문 rollback과 정상 정리만 재시도한다.
    결과 미확인은 본문과 정리 오류보다 우선한다. 정상 본문 뒤 rollback_only는 정리 오류보다 우선한다.
    정리에서만 발생한 취소는 LoaderWriteCleanupError이며 원 cleanup 객체를 보존한다.
    공유 경고는 전체 요청 키와 고정 사유 코드만 기록한다. 취소는 재시도하지 않는다.
    비공유 및 PostgreSQL의 기존 준비 재시도는 유지한다.

    예외: 미바인딩 principal 은 `RuntimeError`, 남의 팩(비공개)은
    `PackNotFoundError`, 남의 공개 팩은 `PackForbiddenError`, 등록부 미가용은
    `RuntimeError`. 전부 첫 쓰기 이전에 난다.
    """
    require_live_data("load_chunks")
    slots = _take_node_slots(sql, pack_name)
    principal = _require_bound_principal()
    # 소유자 검사는 `vec.available` 단락보다 **앞**이다. 뒤에 두면 벡터 없는
    # 배포에서 비소유자 호출이 거부 대신 "0건 성공" 으로 보인다 — 거부 여부가
    # 배포 형태에 좌우돼선 안 된다.
    pack_row = authorize(sql, principal, pack_name)
    ok = 0
    # #671: 벡터와 doc 저장소가 같은 SharedSqliteFile을 나눠 쓰면 한 트랜잭션으로 쓴다.
    # 아니면(기본) 아래 기존 경로가 한 줄도 달라지지 않는다.
    sqlite_shared = is_single_file(vec, docs, sql)
    if not sqlite_shared and not vec.available:
        _iter_input(chunks_file, "chunk")
        check_data_dir(sql, docs, vec)
        print(f"  [{pack_name}] 벡터 저장소 미가용 -> 청크 skip", flush=True)
        return 0, 0
    pg_uow = common_pg_uow(vec, docs, sql)
    if pg_uow is not None and sqlite_shared:
        raise RuntimeError("chunk stores cannot mix shared PostgreSQL and SQLite units of work")
    atomic = pg_uow is not None or sqlite_shared
    shared = sql.shared_file if sqlite_shared else None
    if (pg_uow is not None and pg_uow.active) or (shared is not None and (shared.in_unit_of_work or shared.connection().in_transaction)):
        raise RuntimeError("chunk loader cannot run inside a shared unit of work")
    input_rows = _iter_input(chunks_file, "chunk")
    check_data_dir(sql, docs, vec)
    shared, incarnation = _loader_shared_entry(
        sql, principal, pack_name, docs=docs, vec=vec, incremental=False)
    finished = _audit_load(docs, principal, pack_name, "chunks")

    def write_unit():
        return _loader_write_unit(shared, sql, principal, pack_name, incarnation,
                                  docs=docs, vec=vec, pg_uow=pg_uow)

    def ingested():
        record_pack_write(sql, pack_name, ingested=True, row=pack_row)

    first_rows = _ChunkRows()
    unread: Counter = Counter()
    unknown_spaces: Counter = Counter()
    targets: Counter = Counter()
    b_texts: list[str]  = []
    b_ids:   list[str]  = []
    b_metas: list[dict] = []
    placed: set[str] = set()  # 벡터를 쓴 청크. 저장소마다 따로 커밋할 때만 채운다.

    def flush_single(sid: str, txt: str, meta: dict, vector: Any = None) -> bool:
        """청크 1건 upsert. 성공 시 True — **doc 쓰기까지 성공해야** True다.

        [Δ r11 P2, #142 재리뷰] 종전엔 `docs.upsert_source` 실패를 통째로
        삼켰다(`except Exception: pass`) — 벡터는 써졌는데 doc(BM25 색인·앵커
        판정의 근거)만 결손 나도 `ok` 가 올라 호출자가 실패를 알 방법이 없었다.
        이제 doc 쓰기 실패는 err 로 세고 청크 ID 와 함께 경고를 남긴다 — 그
        청크는 doc_sources 기준선이 안 움직이므로 다음 증분이 재시도한다.
        """
        nonlocal ok
        if atomic:
            # #671: 한 건의 벡터와 doc을 한 트랜잭션에 넣는다. 실패하면 둘 다 남지 않는다.
            try:
                if vector is None:
                    vector = vec.prepare_upsert_vectors([txt])[0]
                with write_unit():
                    _filter_chunk_owners(docs, pack_name, [sid])
                    vec.upsert_precomputed([txt], [meta], [sid], [vector])
                    docs.upsert_source(sid, txt, meta)
                    ingested()
            except Exception as exc_unit:
                first_rows.failed.add(sid)
                if shared is not None:
                    log.warning("청크 개별 오류(%s) %s reason=chunk_write_failed", pack_name, sid)
                else:
                    log.warning("청크 개별 오류(%s) %s: %s", pack_name, (sid if shared is not None else sid[:8]), exc_unit)
                return False
            ok += 1
            return True
        try:
            _filter_chunk_owners(docs, pack_name, [sid])
            vec.upsert_texts(texts=[txt], ids=[sid], metadatas=[meta])
            placed.add(sid)
            ingested()
        except Exception as exc2:
            first_rows.failed.add(sid)
            if sid in placed:
                _undo_chunk_vector(vec, docs, pack_name, sid, txt)
            log.warning("청크 개별 오류(%s) %s: %s", pack_name, (sid if shared is not None else sid[:8]), exc2)
            return False
        try:
            docs.upsert_source(sid, txt, meta)
        except Exception as exc3:
            first_rows.failed.add(sid)
            _undo_chunk_vector(vec, docs, pack_name, sid, txt)
            log.warning("청크 doc 쓰기 오류(%s) %s: %s", pack_name, (sid if shared is not None else sid[:8]), exc3)
            return False
        ok += 1
        return True

    def flush() -> None:
        nonlocal ok
        if not b_texts:
            return
        if atomic:
            # #671: 벡터와 doc이 한 파일을 나눠 쓴다. 배치 전체를 한 트랜잭션에 넣고 예외를
            # 삼키지 않는다. 어느 한 쓰기라도 실패하면 배치 전체가 롤백된다(고아 행 없음).
            # 그다음 건별 재시도로 내려가 문제 건만 err로 센다.
            vectors = None
            try:
                vectors = vec.prepare_upsert_vectors(b_texts)
                if shared is not None and len(vectors) != len(b_texts):
                    raise ValueError("embedding result count differs from chunk count")
            except InvalidEmbeddingError as exc:
                vectors = _drop_unusable(pack_name, exc, first_rows.failed, b_ids, b_texts, b_metas)
            except Exception:
                if shared is not None:
                    for sid in b_ids:
                        log.warning("청크 준비 오류(%s) %s reason=embedding_preparation_failed", pack_name, sid)
                    first_rows.failed.update(b_ids)
                    b_texts.clear()
                    b_ids.clear()
                    b_metas.clear()
                    return
                vectors = None
            try:
                if vectors is None:
                    raise RuntimeError("chunk batch preparation failed")
                with write_unit():
                    blocked = _filter_chunk_owners(docs, pack_name, b_ids, b_texts, b_metas, vectors)
                    first_rows.failed.update(blocked)
                    if not b_ids:
                        return
                    vec.upsert_precomputed(b_texts, b_metas, b_ids, vectors)
                    for sid, txt, meta in zip(b_ids, b_texts, b_metas):
                        docs.upsert_source(sid, txt, meta)
                    ingested()
            except Exception as exc:
                if vectors is None:
                    log.warning("청크 준비 오류(%s), 건별 재시도 reason=embedding_preparation_failed", pack_name)
                elif shared is not None:
                    log.warning("청크 배치 롤백(%s) reason=batch_write_failed", pack_name)
                else:
                    log.warning("청크 배치 롤백(%s), 건별 재시도: %s", pack_name, exc)
                for index, (sid, txt, meta) in enumerate(zip(b_ids, b_texts, b_metas)):
                    flush_single(sid, txt, meta, None if vectors is None or index >= len(vectors) else vectors[index])
            else:
                ok += len(b_texts)
        else:
            try:
                first_rows.failed.update(_filter_chunk_owners(docs, pack_name, b_ids, b_texts, b_metas))
                if not b_ids:
                    return
                try:
                    vec.upsert_texts(texts=b_texts, ids=b_ids, metadatas=b_metas)
                except InvalidEmbeddingError as exc:
                    vectors = _drop_unusable(pack_name, exc, first_rows.failed, b_ids, b_texts, b_metas)
                    if not b_ids:
                        return
                    vec.upsert_precomputed(b_texts, b_metas, b_ids, vectors)
                placed.update(b_ids)
                ingested()
            except Exception as exc:
                # 배치 실패 시 건별 재시도 (1건 결함이 배치 전체를 날리지 않게)
                log.warning("청크 배치 오류(%s), 건별 재시도: %s", pack_name, exc)
                for sid, txt, meta in zip(b_ids, b_texts, b_metas):
                    flush_single(sid, txt, meta)
            else:
                # [Δ r11 P2] doc 쓰기 실패를 더 이상 삼키지 않는다 — flush_single 과
                # 같은 계약(벡터 성공 + doc 성공이어야 ok).
                for sid, txt, meta in zip(b_ids, b_texts, b_metas):
                    try:
                        docs.upsert_source(sid, txt, meta)
                    except Exception as exc3:
                        first_rows.failed.add(sid)
                        _undo_chunk_vector(vec, docs, pack_name, sid, txt)
                        log.warning("청크 doc 쓰기 오류(%s) %s: %s", pack_name, (sid if shared is not None else sid[:8]), exc3)
                    else:
                        ok += 1
        b_texts.clear()
        b_ids.clear()
        b_metas.clear()

    for row in input_rows:
            chunk_id = row["id"]
            unread.update(unread_chunk_fields(row))
            if (named := unknown_chunk_space(row)) is not None:
                unknown_spaces[_safe_summary_token(named)] += 1
            meta: dict = transform_chunk_meta(pack_name, row)
            # #110: 전량 적재기는 라이브 값을 읽지 않는다. 유효한 원본 space, 없으면 evidence 를 넣고
            # 기존 레코드 위 재적재는 라이브의 비기본 space 를 이 결과로 바꾼다.
            # 결정기는 원본 row 를 읽고 변환 사본의 space 는 참조하지 않는다.
            with_chunk_space(meta, resolve_chunk_space(row))
            if repeated := first_rows.repeats(chunk_id, (row["text"], meta)):
                if repeated == "other":
                    log.warning("청크(%s) %s reason=duplicate_id", pack_name, _safe_summary_token(str(chunk_id)))
                continue
            if is_reserved_id(chunk_id):
                # 판본 소유 id의 접두사는 판본 쓰기만 쓴다. 쓰기 전에 거부한다(#808 계약 W-07).
                first_rows.failed.add(chunk_id)
                log.warning("청크(%s) %s reason=reserved_id", pack_name, chunk_id)
                continue
            _note_chunk_target(targets, row)
            if first_rows.reject_text(row, docs, vec):
                continue
            b_texts.append(row["text"])
            b_ids.append(chunk_id)
            b_metas.append(meta)
            if len(b_texts) >= batch_size:
                flush()

    flush()
    err = first_rows.errors()
    err += _finish_node_slots(sql, pack_name, docs, vec, slots, chunks=first_rows)
    _print_unread_fields(pack_name, "청크", "metadata", unread)
    _print_unknown_spaces(pack_name, unknown_spaces)
    _warn_chunk_targets(pack_name, docs, targets)
    first_rows.report(pack_name, "청크")
    finished(stored=ok, failed=err)
    return ok, err


@_loader_write_boundary
def load_chunks_incremental(
    pack_name: str,
    chunks_file: Path,
    vec,
    docs,
    live_chunks: dict[str, tuple[str, dict]],
    batch_size: int = CHUNK_BATCH,
    *,
    sql,
    recover_vectors: bool = False,
    append_only: bool = False,
) -> tuple[int, int, int, int, int, set, int]:
    """청크 증분 적재.

    ``append_only``는 노드 증분 적재와 같다.

    반환: (c_new, c_txt, c_meta, c_same, err, bypack_ids, vec_unrecovered)
    - c_meta: 텍스트 불변·메타 변경 행 중 `rewrite_source_metadata` 가 정상 반환한 행만 센다.
    - err: 처리하지 못한 청크 수. 앞에 나온 id를 되풀이했고 글이나 메타데이터가 다른 행도 센다(#1168).
      미룬 노드 벡터를 채우지 못한 id는 청크 오류와 합쳐 한 번만 센다(#1252).

    열거 실패(#425): 시작 열거가 백엔드 오류로 실패하면 `_live_vec_ids_or_unconfirmed`
    가 "벡터 상태 미확인"으로 접는다. 적재는 끝까지 가고, 열거 결과로 존재를
    확인하지 못한 same 후보의 벡터 유실 회수는 단건 조회로도 확인하지 못할
    때만 보류한다. 단건 조회가 부재를 확인한 행은 회수를 시도하고 미확인으로
    세지 않는다. 보류한 행은 `vec_unrecovered` 에 세어지고 경고가 남는다.
    반환 형태는 그대로다.

    `sql`과 단위별 재인가, 시작 세대, 준비 실패 집계 및 공개 중단 예외는
    `load_chunks`의 계약을 따른다. 단일 SQLite 모드는 공유 구성, 원본 FTS와 벡터를 확인한다.
    `read_source_state_exact`와 `rewrite_source_metadata`도 첫 쓰기 전에 요구한다.
    callable `vec.update_metadata`는 공유 단위에 합류하지 못하므로 진입에서 거부한다.
    메타데이터 대조와 벡터 및 원본 변경은 같은 단위에서 실행한다.

    `recover_vectors`(#332, 기본 `False`): R1(아래)의 존재 확인은 `_live_vec_ids`
    가 이 팩의 벡터 ID를 **열거**할 수 있는 백엔드에서만 동작한다. 열거를
    지원하지 않는 백엔드(`_live_vec_ids` 가 `None`)에서는 종전에 그 검사 자체를
    skip 하고 텍스트·메타 동일 청크를 바로 `c_same` 처리했다 — 그 백엔드에서
    벡터만 유실돼도 텍스트·메타가 계속 같으므로 매 증분이 다시 `c_same` 으로
    떨어져 **영구히 회수되지 않는다**. `recover_vectors=True` 이고 `vec` 이
    `get_by_id(doc_id) -> dict | None` 콜러블을 노출하면(3 백엔드 전부 이미
    구현) 그런 청크마다 `chunk_id` 단건 조회로 존재를 확인해, 없거나 다른 팩
    소유면 재임베딩 경로로 보낸다. 단건 조회는 배치 열거보다 훨씬 비싸므로
    옵트인으로 게이트한다.

    `recover_vectors=False`(기본)일 때의 카운트 산출 알고리즘(어떤 청크가
    new/txt/meta/same 어느 쪽으로 세어지는가)은 이 옵션 도입 이전과 동일하다 —
    신규 회수 분기는 `recover_vectors=True` 일 때만 도달한다. 그러나 **반환값의
    튜플 계약**(길이 6→7)은 `recover_vectors` 값과 무관하게 이 변경으로 깨진다.
    기존 6-값 위치 언패킹 호출부는 전부 `ValueError: too many values to unpack
    (expected 6)` 로 즉시 실패한다 — 조용한 오염보다 시끄러운 실패가 낫다는 이
    함수의 기존 설계 철학과 같다. 이 저장소 안 호출부는 전부 갱신했다. 저장소
    밖 소비자는 이 PR 이 통제할 수 없는 별도 업그레이드가 필요하다(breaking
    change).
    """
    require_live_data("load_chunks_incremental")
    slots = _take_node_slots(sql, pack_name)
    principal = _require_bound_principal()
    pack_row = authorize(sql, principal, pack_name)
    c_new = c_txt = c_meta = c_same = 0
    reserved_skips = 0  # #808 계약 10.3절: 예약 id 청크는 쓰지 않고 센다
    vec_unrecovered = 0  # #332: 열거 불가 백엔드에서 존재를 확인 못 한 c_same 후보 수
    pg_uow = common_pg_uow(vec, docs, sql)
    sqlite_shared = is_single_file(vec, docs, sql)
    if pg_uow is not None and sqlite_shared:
        raise RuntimeError("chunk stores cannot mix shared PostgreSQL and SQLite units of work")
    atomic = pg_uow is not None or sqlite_shared
    shared = sql.shared_file if sqlite_shared else None
    if (pg_uow is not None and pg_uow.active) or (shared is not None and (shared.in_unit_of_work or shared.connection().in_transaction)):
        raise RuntimeError("chunk loader cannot run inside a shared unit of work")
    input_rows = _iter_input(chunks_file, "chunk")
    check_data_dir(sql, docs, vec)
    shared, incarnation = _loader_shared_entry(
        sql, principal, pack_name, docs=docs, vec=vec, incremental=True)
    finished = _audit_incremental(docs, principal, pack_name, "chunks", pack_row, append_only, {"chunks": live_chunks})

    def write_unit():
        return _loader_write_unit(shared, sql, principal, pack_name, incarnation,
                                  docs=docs, vec=vec, pg_uow=pg_uow)

    def ingested():
        record_pack_write(sql, pack_name, ingested=True, row=pack_row)

    first_rows = _ChunkRows()
    unread: Counter = Counter()
    unknown_spaces: Counter = Counter()
    targets: Counter = Counter()
    bypack_ids: set[str] = set()
    b_texts: list[str]  = []
    b_ids:   list[str]  = []
    b_metas: list[dict] = []
    placed: set[str] = set()  # 벡터를 쓴 청크. 저장소마다 따로 커밋할 때만 채운다.
    b_kinds: list[str]  = []      # "new" | "txt" — flush 후 c_new/c_txt 반영용

    # R1(#142 재리뷰): text·meta 가 라이브와 동일해도 **벡터만** 유실됐을 수
    # 있다(부분 복원·백엔드 삭제). c_same 판정 앞에서 벡터 존재를 확인해 그
    # 경우 txt 경로로 재임베딩시킨다 — 1회 계산, None 이면(벡터 축 없는 배포)
    # 검사 전체를 skip 한다(현행 동작 보존).
    vec_set, vec_enum_failed = _live_vec_ids_or_unconfirmed(vec, pack_name)

    # #332: vec_set 이 None(열거 불가)이어도 백엔드가 단건 조회를 지원하면
    # recover_vectors=True 로 그 수단을 켠다. `_vec_backend` 와 같은 이유로
    # 호출당 1회만 판정한다. `available` 을 확인 안 하면 "확인 안 됨"(백엔드
    # 비활성)을 "확인된 부재"로 격상시킬 위험이 있다(`_live_vec_ids` else 분기와
    # 같은 구분).
    vec_get_by_id = _vector_reader(vec) if recover_vectors and getattr(vec, "available", False) else None

    def flush_single(sid: str, txt: str, meta: dict, kind: str, vector: Any = None) -> None:
        """청크 1건 upsert(재임베딩). doc 쓰기까지 성공해야 kind 에 따라
        c_new/c_txt 반영한다(불변식 ①, [Δ r11 P2] — 형제 `flush()` 와 동일)."""
        nonlocal c_new, c_txt
        if atomic:
            try:
                if vector is None:
                    vector = vec.prepare_upsert_vectors([txt])[0]
                with write_unit():
                    _filter_chunk_owners(docs, pack_name, [sid])
                    vec.upsert_precomputed([txt], [meta], [sid], [vector])
                    docs.upsert_source(sid, txt, meta)
                    ingested()
            except Exception as exc:
                first_rows.failed.add(sid)
                if shared is not None:
                    log.warning("증분 청크 오류(%s) %s reason=chunk_write_failed", pack_name, sid)
                else:
                    log.warning("증분 청크 오류(%s) %s: %s", pack_name, (sid if shared is not None else sid[:8]), exc)
                return
            if kind == "new":
                c_new += 1
            else:
                c_txt += 1
            return
        try:
            _filter_chunk_owners(docs, pack_name, [sid])
            vec.upsert_texts(texts=[txt], ids=[sid], metadatas=[meta])
            placed.add(sid)
            ingested()
        except Exception as exc2:
            first_rows.failed.add(sid)
            if sid in placed:
                _undo_chunk_vector(vec, docs, pack_name, sid, txt)
            log.warning("청크 개별 오류(%s) %s: %s", pack_name, (sid if shared is not None else sid[:8]), exc2)
            return
        try:
            docs.upsert_source(sid, txt, meta)
        except Exception as exc3:
            first_rows.failed.add(sid)
            _undo_chunk_vector(vec, docs, pack_name, sid, txt)
            log.warning("청크 doc 쓰기 오류(%s) %s: %s", pack_name, (sid if shared is not None else sid[:8]), exc3)
            return
        if kind == "new":
            c_new += 1
        else:
            c_txt += 1

    def flush() -> None:
        nonlocal c_new, c_txt
        if not b_texts:
            return
        if atomic:
            vectors = None
            try:
                vectors = vec.prepare_upsert_vectors(b_texts)
                if shared is not None and len(vectors) != len(b_texts):
                    raise ValueError("embedding result count differs from chunk count")
            except InvalidEmbeddingError as exc:
                vectors = _drop_unusable(pack_name, exc, first_rows.failed, b_ids, b_texts, b_metas, b_kinds)
            except Exception:
                if shared is not None:
                    for sid in b_ids:
                        log.warning("청크 준비 오류(%s) %s reason=embedding_preparation_failed", pack_name, sid)
                    first_rows.failed.update(b_ids)
                    b_texts.clear()
                    b_ids.clear()
                    b_metas.clear()
                    b_kinds.clear()
                    return
                vectors = None
            try:
                if vectors is None:
                    raise RuntimeError("chunk batch preparation failed")
                with write_unit():
                    blocked = _filter_chunk_owners(docs, pack_name, b_ids, b_texts, b_metas, b_kinds, vectors)
                    first_rows.failed.update(blocked)
                    if not b_ids:
                        return
                    vec.upsert_precomputed(b_texts, b_metas, b_ids, vectors)
                    for sid, txt, meta in zip(b_ids, b_texts, b_metas):
                        docs.upsert_source(sid, txt, meta)
                    ingested()
            except Exception as exc:
                if vectors is None:
                    log.warning("증분 청크 준비 오류(%s), 건별 재시도 reason=embedding_preparation_failed", pack_name)
                elif shared is not None:
                    log.warning("증분 청크 배치 롤백(%s) reason=batch_write_failed", pack_name)
                else:
                    log.warning("증분 청크 배치 롤백(%s), 건별 재시도: %s", pack_name, exc)
                for index, (sid, txt, meta, kind) in enumerate(zip(b_ids, b_texts, b_metas, b_kinds)):
                    flush_single(sid, txt, meta, kind, None if vectors is None or index >= len(vectors) else vectors[index])
            else:
                c_new += b_kinds.count("new")
                c_txt += b_kinds.count("txt")
            b_texts.clear()
            b_ids.clear()
            b_metas.clear()
            b_kinds.clear()
            return
        try:
            first_rows.failed.update(_filter_chunk_owners(docs, pack_name, b_ids, b_texts, b_metas, b_kinds))
            if not b_ids:
                return
            try:
                vec.upsert_texts(texts=b_texts, ids=b_ids, metadatas=b_metas)
            except InvalidEmbeddingError as exc:
                vectors = _drop_unusable(pack_name, exc, first_rows.failed, b_ids, b_texts, b_metas, b_kinds)
                if not b_ids:
                    return
                vec.upsert_precomputed(b_texts, b_metas, b_ids, vectors)
            placed.update(b_ids)
            ingested()
        except Exception as exc:
            # 배치 실패 시 건별 재시도 (1건 결함이 배치 전체를 날리지 않게)
            log.warning("청크 배치 오류(%s), 건별 재시도: %s", pack_name, exc)
            for sid, txt, meta, kind in zip(b_ids, b_texts, b_metas, b_kinds):
                flush_single(sid, txt, meta, kind)
        else:
            # [Δ r11 P2] doc 쓰기 실패를 더 이상 삼키지 않는다.
            for sid, txt, meta, kind in zip(b_ids, b_texts, b_metas, b_kinds):
                try:
                    docs.upsert_source(sid, txt, meta)
                except Exception as exc3:
                    first_rows.failed.add(sid)
                    _undo_chunk_vector(vec, docs, pack_name, sid, txt)
                    log.warning("청크 doc 쓰기 오류(%s) %s: %s", pack_name, (sid if shared is not None else sid[:8]), exc3)
                    continue
                if kind == "new":
                    c_new += 1
                else:
                    c_txt += 1
        b_texts.clear()
        b_ids.clear()
        b_metas.clear()
        b_kinds.clear()

    for row in input_rows:
            chunk_id = row["id"]
            unread.update(unread_chunk_fields(row))
            if (named := unknown_chunk_space(row)) is not None:
                unknown_spaces[_safe_summary_token(named)] += 1
            meta: dict = transform_chunk_meta(pack_name, row)
            live = live_chunks.get(chunk_id)
            # #110: 라이브 조회 직후, 분기 선택 앞에서 space 를 한 번 결정한다. 비교와
            # 모든 쓰기 큐가 같은 meta 를 쓴다(원본 유효값 > 라이브 유효값 > evidence).
            # 결정기는 원본 row 를 읽고 변환 사본의 space 는 참조하지 않는다.
            with_chunk_space(meta, resolve_chunk_space(row, live[1] if live is not None else None))
            if repeated := first_rows.repeats(chunk_id, (row["text"], meta)):
                if repeated == "other":
                    log.warning("청크(%s) %s reason=duplicate_id", pack_name, _safe_summary_token(str(chunk_id)))
                continue
            if is_reserved_id(chunk_id):
                # 판본 소유 id의 접두사는 판본 쓰기만 쓴다(#808 계약 10.3절).
                reserved_skips += 1
                log.warning("청크(%s) %s reason=reserved_id", pack_name, chunk_id)
                continue
            _note_chunk_target(targets, row)
            bypack_ids.add(chunk_id)  # 중복 제외 후
            if first_rows.reject_text(row, docs, vec):
                continue

            change = _chunk_text_change(live, row["text"])
            if change is not None:
                b_ids.append(chunk_id)
                b_texts.append(row["text"])
                b_metas.append(meta)
                b_kinds.append(change)
            elif not _same_chunk_meta(strip_retired_keys(live[1]), meta):
                try:
                    with (write_unit() if atomic else contextlib.nullcontext()):
                        _filter_chunk_owners(docs, pack_name, [chunk_id])
                        updated = _vec_meta_update(vec, chunk_id, meta, pack_name)
                        if updated:
                            ingested()  # 원자 단위가 아니면 아래 원문 쓰기가 실패해도 벡터는 이미 바뀌었다.
                            state_reader = getattr(docs, "read_source_state_exact", None)
                            metadata_rewriter = getattr(docs, "rewrite_source_metadata", None)
                            if not (callable(state_reader) and callable(metadata_rewriter)):
                                raise RuntimeError("doc store lacks source-state rewrite boundary")
                            metadata_rewriter(chunk_id, meta, state_reader(chunk_id))
                    if updated:
                        c_meta += 1
                    else:
                        b_ids.append(chunk_id)
                        b_texts.append(row["text"])
                        b_metas.append(meta)
                        b_kinds.append("txt")
                        continue
                except Exception as exc:
                    first_rows.failed.add(chunk_id)
                    if shared is not None:
                        log.warning("청크 메타갱신 오류(%s) %s reason=metadata_write_failed", pack_name, chunk_id)
                    else:
                        log.warning("청크 메타갱신 오류(%s) %s: %s", pack_name, (chunk_id if shared is not None else chunk_id[:8]), exc)
            elif _vector_lost(vec_set, chunk_id):
                # R1: 텍스트·메타 모두 라이브와 동일하지만 벡터가 없다(부분 복원·
                # 백엔드 삭제로 유실). same 으로 넘기면 다음 증분도 텍스트·메타가
                # 여전히 같으니 또 same — **영구 부재**다. 기존 txt 배치 경로로
                # 재임베딩시켜 회수한다(doc 재쓰기는 내용이 같아 무해).
                b_ids.append(chunk_id)
                b_texts.append(row["text"])
                b_metas.append(meta)
                b_kinds.append("txt")
                log.warning("벡터 유실 회수(%s) %s", pack_name, (chunk_id if shared is not None else chunk_id[:8]))
            elif vec_set is None and vec_get_by_id is not None:
                # #332: 열거 불가 백엔드지만 단건 조회는 지원하고
                # recover_vectors=True 다 — chunk_id 하나로 존재를 확인한다.
                try:
                    hit = vec_get_by_id(chunk_id)
                except Exception as exc:
                    vec_unrecovered += 1
                    c_same += 1
                    if shared is not None:
                        log.warning("청크 벡터 조회 오류(%s) %s reason=vector_read_failed", pack_name, chunk_id)
                    else:
                        log.warning(
                            "청크 단건 벡터 조회 오류(%s) %s: %s — 미확인으로 남긴다",
                            pack_name, chunk_id[:8], exc)
                else:
                    # get_by_id 는 pack_id 로 좁히지 않는다(3 백엔드 공통, node_id
                    # 단일 키 조회) — 슬롯을 다른 팩이 차지했으면 "존재"로 오판해
                    # 이 팩의 유실을 가린다(공유-id 팩 구성, `_live_vec_ids`
                    # docstring "한계" 절과 같은 슬롯 충돌 축). `slot_owner()`
                    # (쓰기 게이트가 쓰는 것과 동일 함수)로 소유자를 대조해야
                    # 진짜 존재 판정이다. 소유자가 다르거나(또는 unowned) 슬롯이
                    # 아예 없으면 회수 경로로 보낸다 — 진짜 슬롯 충돌이면 기존
                    # 쓰기 게이트가 그 자리에서 거부해 `err` 로 드러난다(신설
                    # 로직이 아니라 flush/flush_single 의 기존 예외 처리가 흡수).
                    owner = slot_owner(hit.get("metadata") if hit else None)
                    if hit is None or owner != pack_name:
                        b_ids.append(chunk_id)
                        b_texts.append(row["text"])
                        b_metas.append(meta)
                        b_kinds.append("txt")
                        log.warning(
                            "벡터 유실 회수(단건조회, %s) %s", pack_name, (chunk_id if shared is not None else chunk_id[:8]))
                    else:
                        c_same += 1
            elif vec_set is None:
                # 열거 불가 + (opt-out 이거나 단건 조회 수단이 없다) — 확인 자체를
                # 못 했다. 종전과 같이 same 처리하되 미확인 건수로 명시한다.
                vec_unrecovered += 1
                c_same += 1
            else:
                c_same += 1

            if len(b_texts) >= batch_size:
                flush()

    flush()
    err = first_rows.errors()
    err += _finish_node_slots(sql, pack_name, docs, vec, slots, chunks=first_rows)
    _print_unread_fields(pack_name, "청크", "metadata", unread)
    _print_unknown_spaces(pack_name, unknown_spaces)
    _warn_chunk_targets(pack_name, docs, targets)
    first_rows.report(pack_name, "청크")
    if reserved_skips:
        print(f"    청크(증분) reason=reserved_id 건너뜀 {reserved_skips}", flush=True)
    if vec_unrecovered:
        # #332: 실행당 1회, 세 원인 중 무엇으로 미확인이 남았는지 정확히
        # 구분한다 — 안내 문구가 실제 원인과 어긋나면(예: 옵트아웃인데 "조회
        # 오류" 라고 말하면) 소비자가 잘못된 조치를 취한다. #425: 열거 실패가
        # 네 번째 원인이다.
        if vec_enum_failed:
            log.warning(
                "벡터 유실 회수 미확인(%s): 벡터 ID 열거 실패로 %d건 확인 못 함. "
                "다음 적재가 열거에 성공하면 회수한다", pack_name, vec_unrecovered)
        elif not recover_vectors:
            log.warning(
                "벡터 유실 회수 미확인(%s): 열거 불가 백엔드에서 %d건 확인 못 함 — "
                "recover_vectors=True 로 단건 조회 회수를 켤 수 있다",
                pack_name, vec_unrecovered)
        elif vec_get_by_id is None:
            log.warning(
                "벡터 유실 회수 미확인(%s): %d건 — 단건 조회를 지원하지 않거나 "
                "백엔드가 비활성이다", pack_name, vec_unrecovered)
        else:
            log.warning(
                "벡터 유실 회수 미확인(%s): %d건 — 단건 조회 오류로 확인하지 못했다",
                pack_name, vec_unrecovered)
    finished(new=c_new, changed=c_txt, metadata=c_meta, same=c_same, skipped=reserved_skips, failed=err)
    return c_new, c_txt, c_meta, c_same, err, bypack_ids, vec_unrecovered


@dataclass(frozen=True)
class LoadInput:
    """``prepared_load``가 임베딩을 준비할 팩 하나. ``incremental``은 뒤에 부를 적재기의 종류다."""

    pack_name: str
    nodes_file: Path | None = None
    chunks_file: Path | None = None
    incremental: bool = True


@contextlib.contextmanager
def prepared_load(
    inputs: Iterable[LoadInput],
    *,
    builder: OntologyBuilder,
    lock: Callable[[], contextlib.AbstractContextManager[Any]],
    max_bytes: int = 256 * 1024 * 1024,
) -> Iterator[None]:
    """적재할 글을 임베딩한 뒤 ``lock``을 잡고 블록을 실행한다. 블록 안에서 지금의 적재기를 그대로 부른다(#1058).

    임베딩하는 동안 다른 쓰기가 기다리지 않게 하려는 것이다. 저장 결과를 바꾸지 않는다. 적재기는 잠금 안에서
    저장소를 다시 읽고 판정하며, 준비가 빗나간 글만 그 자리에서 임베딩한다.

    - 두 파일을 함께 주면 청크 id를 미리 읽는다. 빈 칸이고 저장한 행에서 글을 복원할 수 있으면 노드 벡터를 미룬다.
      원문을 저장하지 못하면 잠금을 놓기 전에 노드의 글을 임베딩한다. 예외로 중단하면 다시 적재한다.
    - 행 오류는 블록 안에서 해당 팩을 적재할 때 낸다. 노드 적재기는 쓰기 전에 짝인 청크도 확인한다.
      준비가 끝까지 읽지 못했거나 조각이 바뀌었으면 id를 다시 모은다. 읽기 자체가 실패하면 청크 적재기가 오류를 낸다.
    - 저장소는 이 함수를 부르기 전에 열고 블록 안에서 그대로 쓴다. 다시 열면 준비한 벡터를 쓰지 못한다.
    - 열린 쓰기 단위 안에서 부르지 않는다. 임베딩하는 동안 그 단위의 잠금을 쥐게 된다.
    - 팩은 미리 등록한다. 쓸 수 없는 팩은 준비하지 않는다. 오류는 적재기가 낸다.
    - 준비하는 동안 대상 팩의 등록이 지워졌거나, 생겼거나, 같은 id로 다시 만들어졌으면 블록을 실행하지 않고
      ``PackReplacedError``로 끝난다. 그대로 적재하면 마감이 새 팩의 행을 지울 수 있다.
    - 글과 벡터가 ``max_bytes``를 넘으면 남은 글은 잠금 안에서 임베딩한다. 피하려면 팩을 나눠 부른다. 한 팩의
      입력을 나누면 안 된다. 마감은 팩의 전체 입력으로 한 번만 한다.
    """
    require_live_data("prepared_load")
    if not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    principal = _require_bound_principal()
    inputs = list(inputs)
    sql = builder._sql
    names = sorted({item.pack_name for item in inputs})
    before = _pack_identities(sql, names)
    # 준비 용량을 먼저 다 써도 뒤 팩의 노드를 쓸 때는 id를 읽을 수 있다.
    checked: dict[tuple[str, Path], _InputCheck] = {}
    sources = _SourcePlan(builder, {
        (item.pack_name, os.path.abspath(item.nodes_file), item.incremental): item.chunks_file
        for item in inputs if item.nodes_file is not None
    }, {}, checked)

    @contextlib.contextmanager
    def locked() -> Iterator[None]:
        # 계획이 예외로 끝나도 이 검사는 남는다.
        with lock():
            if _pack_identities(sql, names) != before:
                raise PackReplacedError
            yield

    def plan() -> WritePlan:
        return WritePlan(builder._vec, _load_texts(inputs, builder, principal, sources), max_bytes=max_bytes)

    with prepared_write("pack load", plan, locked):
        token = _prepared_sources.set(sources)
        try:
            yield
            # 청크 함수를 부르지 않고 정상 종료한 팩도 잠금을 놓기 전에 채운다.
            failed = sum(_finish_node_slots(sql, name, builder._docs, builder._vec, slots)
                         for name, slots in sources.pending.items())
            if failed:
                raise RuntimeError("deferred node vector write failed")
        finally:
            _prepared_sources.reset(token)


def _pack_identities(sql, names) -> dict[str, tuple[Any, Any] | None]:
    """팩마다 등록 시각과 세대. 세대는 단일 SQLite에서만 읽는다. 등록되지 않은 팩은 ``None``이다.

    다섯 파일의 등록 시각은 초 단위라, 만든 팩을 같은 초 안에 지우고 다시 만들면 구별하지 못한다.
    """
    shared = getattr(sql, "shared_file", None)

    def registered(row):
        # PostgreSQL의 글자는 접속의 시간대를 따른다. 접속이 달라도 같은 시각이면 같은 팩이다.
        try:
            return datetime.fromisoformat(row["created_at"])
        except (TypeError, ValueError):
            return row["created_at"]

    return {
        name: None if (row := get_pack(sql, name)) is None
        else (registered(row), None if shared is None else shared.pack_incarnation(name))
        for name in names
    }


def _upcoming_sources(path: Path | None, checked) -> set[str]:
    if path is None:
        return set()
    key = ("chunk", Path(path))
    prior = checked.get(key)
    try:
        if prior is not None and prior.current(path) and prior.source_ids is not None:
            return prior.source_ids
        ids = {row["id"] for row in _checked_rows(path, "chunk", checked) if not is_reserved_id(row["id"])}
        checked[key].source_ids = ids
        return ids
    except (OSError, RuntimeError, UnicodeDecodeError):
        # 읽을 수 없는 파일은 청크 적재기가 거부한다. 이미 미루기로 한 칸은 그대로 둔다.
        if prior is not None and prior.source_ids is not None:
            return prior.source_ids
        return set()


def _load_texts(inputs, builder, principal, sources) -> Iterator[list[str]]:
    """적재기가 임베딩할 글을 같은 묶음으로 낸다. 팩 하나를 준비하지 못해도 다음 팩으로 간다."""
    for item in inputs:
        try:
            assert_writable(builder._sql, principal, item.pack_name)
            upcoming = sources.ids(item.pack_name, item.nodes_file, item.incremental)
            yield from _pack_texts(item, builder, principal, upcoming, sources.checked)
        except Exception as exc:  # noqa: BLE001 -- 준비는 추측이다. 같은 오류를 적재기가 자기 자리에서 낸다.
            embeddings.note_reason(embeddings.PREPARE_FAILED)
            log.warning("적재 임베딩 준비 중단(%s): %s", item.pack_name, type(exc).__name__)


def _foreign_vector_ids(vec, ids: list[str], pack_name: str) -> set[str]:
    """다른 팩의 벡터가 있는 id. 한 문장으로 읽고, SQLite도 id마다 키로 찾는다."""
    kind, handle, table = _vec_backend(vec)
    owners: dict[str, str] = {}
    if kind == "sql":
        owners = dict(handle.execute(
            f"SELECT v.node_id, v.pack_id FROM json_each(?) wanted CROSS JOIN {table} v ON v.node_id = wanted.value",
            (json.dumps(ids),),
        ))
    elif kind == "sqlalchemy":
        with vec._pg_connection() as conn:
            owners = vec._slot_owners(conn, ids)
    return {key for key, owner in owners.items() if owner and owner != pack_name}


def _node_plan_batch(builder, pack_name: str, rows: list[dict], live, incremental: bool) -> tuple[set[str], dict[str, str]]:
    """미리 임베딩하지 않을 노드의 id와, 저장된 자기 노드의 지문을 묶음으로 읽는다(#1412).

    쓰기가 거부할 노드(``node_identity_conflict``, ``node_write_conflict``)와 원문이 칸을 가진 노드를 뺀다.
    읽지 못하면 빼지 않는다. 미리 임베딩하고 쓰기가 판정한다. 증분 적재는 ``live``에 없는 노드만 지문을 읽는다.
    """
    graph, docs = builder._graph, builder._docs
    blocked: set[str] = set()
    digests: dict[str, str] = {}
    try:
        spaces: dict[str, str] = {}
        for row in rows:
            key = row["id"]
            if key in spaces:
                continue
            try:
                key.encode("utf-8")
                reject_nul("id", key, graph, docs, builder._vec)
            except (UnicodeEncodeError, GraphPropertyValidationError):
                blocked.add(key)  # 이 id를 바인딩할 수 없어도 나머지 행은 조회한다.
                continue
            spaces[key] = resolve_node_space_type(row.get("space", "concept"), row.get("node_type", "Concept"))[0]
        if not spaces:
            return blocked, digests
        if unread := [key for key in spaces if key not in live["nodes"]]:
            names, params = _in_names("nid", unread)
            for key, *stored in graph._fetch_all(
                f"SELECT node_id, node_type, space_id, properties FROM {graph._table('graph_nodes')} "
                f"WHERE node_id IN ({names})", params,
            ):
                try:
                    props, digest = graph._stored_node(key, stored)
                except GraphPropertyCorruptionError:
                    continue  # 손상된 한 행만 쓰기에서 다시 판정한다.
                if props.get("pack_id") == pack_name:
                    digests[key] = digest
                else:
                    blocked.add(key)  # 소유 팩이 없는 노드도 저장된 것과 달라 거부된다.
        own = [key for key in spaces if key in digests or key in live["nodes"]]
        new = [key for key in spaces if key not in digests and key not in live["nodes"]]
        if own:
            blocked |= docs.foreign_node_ids(own, pack_name, graph=False, spaces=spaces)
        if new:  # 자기 노드를 다시 쓰면 다른 팩의 원문은 보지 않는다(#1401).
            blocked |= docs.foreign_node_ids(new, pack_name, graph=False, sources=True, spaces=spaces)
        if not incremental:
            blocked |= _current_source_ids(docs, spaces, pack_name)
        blocked |= _foreign_vector_ids(builder._vec, list(spaces), pack_name)
    except Exception:  # noqa: BLE001
        pass
    return blocked, digests


def _pack_texts(item, builder, principal, upcoming, checked) -> Iterator[list[str]]:
    graph, docs, vec = builder._graph, builder._docs, builder._vec
    pack_name = item.pack_name
    live = {"nodes": {}, "chunks": {}, "doc_node_spaces": {}}
    doc_fps = vec_set = None
    if item.incremental:
        live = live_pack_state(pack_name, graph, docs, vec)
        doc_fps = _doc_node_fingerprints(docs, pack_name) if item.nodes_file is not None else None
        vec_set = live["vec_ids"] if live["vec_ids_confirmed"] else None
    elif upcoming:
        vec_set, _ = _live_vec_ids_or_unconfirmed(vec, pack_name)
    changed: dict[str, str] = {}  # 청크가 칸을 가진 노드의 새 글. 그 청크를 지우면 칸에 쓴다(#1165).

    written: set = set()

    def node_text(row, blocked, digests) -> str:
        """이 행을 적재할 때 임베딩할 글. 임베딩하지 않으면 빈 글이다."""
        space, node_type, node_id, props = transform_node(pack_name, row)
        if node_id in written:
            return ""  # 적재기는 id마다 첫 행만 쓴다(#1168).
        written.add(node_id)
        if node_id in blocked or _can_defer_node(row, upcoming, vec_set):
            return ""
        stored = live["nodes"].get(node_id)
        if item.incremental:
            if stored is not None:
                state = _node_state(
                    graph, node_type, node_id, space, props, stored, live["doc_node_spaces"], doc_fps)
                space = state.space
                if (state.same and not state.doc_missing and not state.doc_stale
                        and not _vector_lost(vec_set, node_id)):
                    return ""
        of_chunk = node_id in live["chunks"]
        text = _node_with_zero_degree(lambda given: planned_node(
            graph, principal, pack_name,
            {"space": space, "node_type": node_type, "node_id": node_id, "properties": given},
            origin="server", replaces=True, docs=docs, vector=vec, check_vector_hold=False,
            stored_digest=digests.get(node_id))[0], props)
        if of_chunk:
            changed[node_id] = text
            return ""
        return text

    file_nodes: set[str] = set()
    rows = _checked_rows(item.nodes_file, "node", checked) if item.nodes_file is not None else iter(())
    while group := list(islice(rows, CHUNK_BATCH)):
        file_nodes.update(row["id"] for row in group)
        blocked, digests = _node_plan_batch(builder, pack_name, group, live, item.incremental)
        for row in group:
            try:
                text = node_text(row, blocked, digests)
            except Exception:  # noqa: BLE001 -- 적재기가 건너뛰거나 오류로 셀 행이다.
                continue
            if text:
                yield [text]

    if item.chunks_file is None:
        return
    # 노드 파일이 있으면 원문 id를 모을 때 이미 검사했다.
    chunks = (iter_jsonl(item.chunks_file) if item.nodes_file is not None
              else _checked_rows(item.chunks_file, "chunk", checked))
    seen: set[str] = set()
    texts: list[str] = []
    for row in chunks:
        chunk_id = row["id"]
        if chunk_id in seen or is_reserved_id(chunk_id):
            continue
        seen.add(chunk_id)
        if _invalid_chunk_text(row, docs, vec):
            continue
        if _chunk_text_change(live["chunks"].get(chunk_id), row["text"]) or _vector_lost(vec_set, chunk_id):
            texts.append(row["text"])
        if len(texts) >= CHUNK_BATCH:
            yield texts
            texts = []
    if texts:
        yield texts
    # 마감이 파일에서 빠진 청크를 지우고 그 id의 노드가 남으면 칸을 노드의 글로 다시 쓴다(#1165).
    dropped = [node_id for node_id in sorted(live["chunks"].keys() - seen) if node_id in changed or (
        node_id in live["nodes"] and (
            node_id in file_nodes or _is_anchor_node(node_id, live["nodes"][node_id][2])))]
    for batch in _batched(dropped, CHUNK_BATCH):
        # 마감은 문서가 아니라 벡터만 쓴다. 벡터를 읽지 못해도 글은 준비한다.
        try:
            foreign = _foreign_vector_ids(vec, batch, pack_name)
        except Exception:  # noqa: BLE001
            foreign = set()
        texts = [changed.get(node_id) or _stored_node_text(node_id, live["nodes"][node_id][0], live["nodes"][node_id][2])
                 for node_id in batch if node_id not in foreign]
        if texts:
            yield texts


def _stored_node_text(node_id: str, node_type: str, props: Mapping) -> str:
    """그래프에 저장된 노드로 임베딩할 글. 그래프가 더한 ``id``와 ``space``는 노드의 글이 아니다."""
    return _node_text({"node_id": node_id, "node_type": node_type,
                       "properties": {key: value for key, value in props.items() if key not in ("id", "space")}})


@_loader_write_boundary
def _finish_node_slots(
    sql, pack_name, docs, vec, slots: _DeferredSlots | None, *, chunks: _ChunkRows | None = None,
) -> int:
    """실제 원문이 없는 칸을 채우고 청크 오류로 세지 않은 실패 수를 돌려준다."""
    if slots is None or not slots.ids:
        return 0
    if slots.docs is not docs or slots.vec is not vec:
        raise ValueError("node and chunk loaders must use the same stores")
    require_live_data("_finish_node_slots")
    principal = _require_bound_principal()
    row = authorize(sql, principal, pack_name)
    graph = slots.graph
    check_data_dir(sql, graph, docs, vec)
    # 다섯 파일은 원문보다 벡터를 먼저 쓴다. 벡터가 있어도 원문 저장이 실패했을 수 있다.
    try:
        missing = slots.ids - _current_source_ids(docs, slots.ids, pack_name)
    except PackReplacedError:
        raise
    except Exception as exc:
        if _read_failure_voids_writes(docs):
            raise
        log.warning("미룬 칸의 원문 판독 실패(%s) %d건 reason=source_read_failed error=%s",
                    pack_name, len(slots.ids), type(exc).__name__)
        # 첫 행은 성공이나 실패로 이미 셌다. 원문을 확인하지 못하면 입력에서 빠진 칸만 더한다.
        return chunks.absent(slots.ids) if chunks is not None else len(slots.ids)
    if not missing:
        return 0
    shared, incarnation = _loader_shared_entry(
        sql, principal, pack_name, docs=docs, graph=graph, vec=vec, node_indexes=True)
    if slots.incarnation != incarnation:
        return 0  # 다시 만들기 전의 팩에서 미룬 칸이다. 지금 팩의 노드가 아니다.

    def write_unit():
        return _loader_write_unit(shared, sql, principal, pack_name, incarnation,
                                  docs=docs, graph=graph, vec=vec, node_indexes=True,
                                  pg_uow=common_pg_uow(graph, docs, vec, sql))

    _, failed = _rewrite_node_slots(graph, vec, pack_name, missing, write_unit,
                                    lambda: record_pack_write(sql, pack_name, ingested=True, row=row),
                                    counted=chunks.failed if chunks is not None else None)
    return failed


def _rewrite_node_slots(graph, vec, pack_name: str, ids, write_unit, written, *,
                        counted: set[str] | None = None) -> tuple[int, int]:
    """원문이 없는 칸을 남은 노드의 글로 쓴다(#1165, #1252). 쓴 수와 새로 센 실패 수를 돌려준다.

    다음 증분 적재가 입력에 있는 노드의 빈 칸을 채운다.
    """
    nodes: dict[str, tuple[str, dict]] = {}
    done = failed = 0

    def fail(keys: list[str], reason: str, error: str = "-") -> None:
        nonlocal failed
        failed += len(keys) if counted is None else sum(key not in counted for key in keys)
        log.warning("원문이 없는 칸을 노드의 글로 쓰지 못함(%s) %d건 reason=%s error=%s",
                    pack_name, len(keys), reason, error)

    def write_slots(batch: list[tuple[str, tuple[str, dict]]], *, retry: bool = False) -> None:
        nonlocal done
        texts = [text for _node_id, (text, _meta) in batch]
        with write_unit():
            try:
                vec.upsert_texts(texts=texts, metadatas=[meta for _node_id, (_text, meta) in batch],
                                 ids=[node_id for node_id, _slot in batch])
            except Exception:
                if retry:
                    discard_failed_vector(vec, batch[0][0], pack_name, texts[0])
                raise
            written()
        done += len(batch)

    for ids_batch in _batched(sorted(ids)):
        names, params = _in_names("nid", ids_batch)
        try:
            rows = graph._fetch_all(
                f"SELECT node_type, node_id, space_id, properties FROM {graph._table('graph_nodes')} "
                f"WHERE node_id IN ({names})", params)
        except Exception as exc:  # noqa: BLE001 -- 실패로 세고 나머지 칸을 채운다.
            fail(ids_batch, "node_read_failed", type(exc).__name__)
            continue
        for node_type, node_id, space, raw in rows:
            props = _readable_props(raw)
            if props is None:
                fail([node_id], "props_unreadable")
            elif props.get("pack_id") == pack_name:
                nodes[node_id] = (_stored_node_text(node_id, node_type, props),
                                  node_vector_metadata(props.get("space") or space, node_id, pack_name))
    for batch in _batched(list(nodes.items()), CHUNK_BATCH):
        # 묶음에서 받은 벡터를 이 표에 두고 하나씩 다시 쓸 때도 쓴다(#1465).
        with embeddings.embedded_first(vec, [text for _node_id, (text, _meta) in batch], check=False):
            try:
                write_slots(batch)
            except Exception as first:  # noqa: BLE001 -- 한 글의 실패가 같은 묶음의 칸을 비우지 않게 하나씩 다시 쓴다.
                for item in batch:
                    if not isinstance(first, InvalidEmbeddingError):
                        embeddings.prepare(vec, [[item[1][0]]])
                    try:
                        write_slots([item], retry=True)
                    except Exception as exc:  # noqa: BLE001
                        fail([item[0]], "node_vector_write_failed", type(exc).__name__)
    return done, failed


def _current_graph_rows(graph, ids) -> dict[str, list[tuple[str, object]]]:
    """`ids` 의 현재 그래프 노드 행을 `{node_id: [(node_type, raw_properties), ...]}` 로 읽는다.

    방언 훅(`_fetch_all`, `_table`)만 쓴다. 팩 술어를 걸지 않는다. 다른 팩의 행도 읽는다.
    """
    rows: dict[str, list[tuple[str, object]]] = {}
    for batch in _batched(sorted(ids)):
        names, params = _in_names("cid", batch)
        for node_type, node_id, properties in graph._fetch_all(
            f"SELECT node_type, node_id, properties FROM {graph._table('graph_nodes')} "
            f"WHERE node_id IN ({names})",
            params,
        ):
            rows.setdefault(node_id, []).append((node_type, properties))
    return rows


# 재판정의 속성 판독이 실제 그래프 삭제보다 남겨 두는 Python 프레임 수(#750). 그래프
# 삭제는 저장소 래퍼와 트랜잭션 콜백을 거쳐 재판정보다 깊은 곳에서 같은 해석기를 부른다.
# 해석기는 중첩 한 단마다 프레임 하나를 쓰므로, 이 여유분이 그 차이를 덮어야 두 판정이
# 같다. 보존 쪽으로만 넉넉하게 잡은 값이다.
_DECODE_FRAME_MARGIN = 100


def _nesting_depth(value) -> int:
    """객체와 리스트의 중첩 깊이를 반복문으로 센다. 최상위 객체가 1 이다."""
    deepest = 0
    pending = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, Mapping):
            children = item.values()
        elif isinstance(item, (list, tuple)):
            children = item
        else:
            continue
        deepest = max(deepest, depth)
        pending.extend((child, depth + 1) for child in children)
    return deepest


def _stack_depth() -> int:
    """호출자 기준 현재 Python 스택의 프레임 수."""
    frame, depth = sys._getframe(1), 0
    while frame is not None:
        depth += 1
        frame = frame.f_back
    return depth


def _readable_props(raw) -> dict | None:
    """그래프 속성을 실제 그래프 삭제와 같은 해석기로 읽는다. 해석하지 못하면 `None`.

    `decode_properties` 는 `_sql_graph_base.delete_node` 가 노드 행과 인접 엣지에 쓰는
    해석기다. 중복 키 문자열, 객체가 아닌 값, 드라이버가 디코딩한 리스트를 손상으로 본다.
    해석기는 재귀로 검사하므로 성공 여부가 호출 지점의 스택 깊이에 달려 있다. 그래서
    해석에 성공해도 중첩 깊이와 지금 스택 깊이와 `_DECODE_FRAME_MARGIN` 의 합이 재귀
    한도에 닿으면 `None` 을 낸다. 실제 삭제가 더 깊은 곳에서 같은 값을 거부할 수 있기
    때문이다(#750).
    """
    from opencrab.stores._graph_common import decode_properties

    try:
        props, corrupted = decode_properties(raw)
    except RecursionError:
        return None
    if corrupted:
        return None
    if _nesting_depth(props) + _stack_depth() + _DECODE_FRAME_MARGIN >= sys.getrecursionlimit():
        return None
    return props


def _unreadable_incident_edges(graph, ids) -> set[str]:
    """`ids` 가운데 인접 엣지 속성을 해석하지 못하는 id 를 낸다.

    `_sql_graph_base.delete_node` 와 같은 행 집합(`from_id` 나 `to_id` 가 그 id)과 같은
    해석기를 쓴다. 그 삭제는 이런 엣지가 하나라도 있으면 노드 삭제를 거부한다.
    """
    edges = graph._table("graph_edges")
    found: set[str] = set()
    # 배치 하나가 IN 목록 둘을 쓰므로 SQLite 파라미터 상한 아래로 절반 크기를 쓴다.
    for batch in _batched(sorted(ids), 250):
        froms, from_params = _in_names("fid", batch)
        tos, to_params = _in_names("tid", batch)
        members = set(batch)
        for from_id, to_id, properties in graph._fetch_all(
            f"SELECT from_id, to_id, properties FROM {edges} "
            f"WHERE from_id IN ({froms}) OR to_id IN ({tos})",
            {**from_params, **to_params},
        ):
            if _readable_props(properties) is None:
                found.update({from_id, to_id} & members)
    return found


def _current_source_ids(docs, ids, pack_name=None) -> set[str]:
    """현재 원문이 있는 id를 낸다. 팩을 주면 그 팩의 원문만 센다."""
    found: set[str] = set()
    owner = "" if pack_name is None else f" AND {_doc_owner_pred(docs._dialect)}"
    for batch in _batched(sorted(ids)):
        names, params = _in_names("sid", batch)
        for row in docs._fetch_all(
            f"SELECT source_id FROM {docs._table('doc_sources')} WHERE source_id IN ({names}){owner}",
            params if pack_name is None else {**params, "pack": pack_name},
        ):
            found.add(docs._row_get(row, "source_id"))
    return found


def _finalize_source_hold(docs, pack_name: str, chunk_ids: set[str],
                          orphan_ids: set[str]) -> tuple[dict[str, str], set[str]]:
    """청크 원본의 현재 소유를 지우기 전에 다시 판정한다(#762). 반환은 `(hold, kept)` 다.

    `hold` 는 `chunk_ids` 가운데 원본 삭제에서 뺄 id 와 사유 코드다. 현재 원본 행이 있는 후보는
    두 판독기가 모두 요청 팩 소유로 볼 때만 지운다. 하나는 단일 모드 원본 가드와 같은 해석기
    (`decode_properties`)와 `_source_owner` 규칙이고, 다른 하나는 스냅샷이 쓴 SQL 술어
    (`_doc_owner_pred`)다. 해석 실패나 두 판독기의 불일치는 `owner_unreadable`, 둘 다 요청 팩
    소유가 아니면 `owner_conflict` 다. 현재 원본 행이 없는 후보는 판정하지 않는다.
    `kept` 는 이번 실행이 지우지 않는 현재 원본 행의 id 다. `hold` 와, `chunk_ids` 가 아닌
    `orphan_ids` 가운데 원본 행이 있는 id 다. 슬롯은 원본 보호와 별도로 현재 소유를 확인한다(#744, #786).
    계약: `docs/pack-contract-layer.md` 6-2절.
    """
    from opencrab.stores._graph_common import decode_properties

    owned = _doc_owner_pred(docs._dialect)
    if docs._dialect.name == "sqlite":
        # 결과 열의 AND 는 유효하지 않은 JSON 에서 오류를 낸다. CASE 로 그 행을 거짓으로 접는다.
        owned = f"(CASE WHEN {json_valid_expr('metadata')} THEN {owned} ELSE 0 END)"
    hold: dict[str, str] = {}
    for batch in _batched(sorted(chunk_ids)):
        names, params = _in_names("sid", batch)
        for row in docs._fetch_all(
            f"SELECT source_id, metadata, {owned} AS owned FROM {docs._table('doc_sources')} "
            f"WHERE source_id IN ({names})",
            {**params, "pack": pack_name},
        ):
            source_id = docs._row_get(row, "source_id")
            sql_owned = bool(docs._row_get(row, "owned"))  # SQL NULL 은 거짓이다.
            try:
                metadata, corrupted = decode_properties(docs._row_get(row, "metadata"))
            except Exception:
                corrupted = True
            if corrupted:
                hold[source_id] = "owner_unreadable"
                continue
            parsed_owned = _source_owner(metadata) == pack_name
            if parsed_owned and sql_owned:
                continue
            hold[source_id] = "owner_unreadable" if parsed_owned or sql_owned else "owner_conflict"
    orphans = orphan_ids - chunk_ids
    return hold, set(hold) | (_current_source_ids(docs, orphans) if orphans else set())


def _finalize_protection(graph, docs, pack_name: str, live_nodes: dict, node_candidates: set[str],
                         doc_candidates: set[str], input_chunks: set[str],
                         current: dict) -> dict[str, tuple[str, str]]:
    """마감 후보 가운데 이번 실행에서 지우지 않을 id 와 그 사유를 정한다(#725, #728).

    반환은 `{node_id: (node_type, reason)}` 이다. 사유는 고정 코드다. 노드 삭제 후보는
    `props_unreadable`, `anchor`, `type_changed`, `owner_conflict`, `owner_unreadable` 순서로
    처음 맞는 하나를 받는다. 노드 삭제 후보가 아닌 doc 축 후보는 현재 그래프 행이 있을 때만
    `props_unreadable`, `anchor`, `owner_conflict`, `added_after_snapshot` 가운데 하나를 받는다.
    현재 그래프 행이 없는 id 는 보호하지 않는다. 앞 사유도 단일 모드 가드의 사유도 받지 않은
    노드 삭제 후보는 인접 엣지 속성을 해석하지 못하면 `owner_unreadable` 을 받는다. 다섯 파일과
    PG 그래프 삭제도 그런 엣지가 있으면 노드 삭제를 거부하기 때문이다. 그다음으로 입력 청크 id 인
    노드 삭제 후보는 현재 청크 원본 행이 없으면 `input_chunk_missing` 을 받는다. 그 슬롯은 입력 청크
    id 라서 두 벡터 삭제에서 빠지므로, 그래프 노드를 지우면 소유 행 없이 남는다.
    노드 행과 인접 엣지의 판독은 `_readable_props` 로 한다. 재귀 한도 근처의 중첩 깊이는
    실제 삭제가 거부할 수 있으므로 해석 실패로 본다(#750).
    계약: `docs/pack-contract-layer.md` 6-2절.
    """
    refusal = getattr(graph, "node_delete_refusal", None)
    protected: dict[str, tuple[str, str]] = {}
    edge_check: set[str] = set()
    for node_id in node_candidates | doc_candidates:
        rows = current.get(node_id)
        if not rows:
            continue
        parsed = [(node_type, _readable_props(raw)) for node_type, raw in rows]
        if any(props is None for _, props in parsed):
            reason = "props_unreadable"
        elif any(_is_anchor_node(node_id, props) for _, props in parsed):
            reason = "anchor"
        elif node_id in node_candidates:
            snapshot_type = live_nodes[node_id][0]
            typed = [props for node_type, props in parsed if node_type == snapshot_type]
            if not typed:
                reason = "type_changed"
            elif any(props.get("pack_id") != pack_name for props in typed):
                reason = "owner_conflict"
            else:
                reason = refusal(snapshot_type, node_id, pack_name) if callable(refusal) else None
                if reason is None:
                    edge_check.add(node_id)
        elif any(props.get("pack_id") != pack_name for _, props in parsed):
            reason = "owner_conflict"
        else:
            reason = "added_after_snapshot"
        if reason is not None:
            node_type = live_nodes[node_id][0] if node_id in node_candidates else parsed[0][0]
            protected[node_id] = (node_type, reason)
    for node_id in _unreadable_incident_edges(graph, edge_check):
        protected[node_id] = (live_nodes[node_id][0], "owner_unreadable")
    source_check = {i for i in edge_check if i in input_chunks and i not in protected}
    if source_check:
        for node_id in source_check - _current_source_ids(docs, source_check):
            protected[node_id] = (live_nodes[node_id][0], "input_chunk_missing")
    return protected


def _finalize_shared_vector_ids(graph, docs, pack_name, ids, node_targets, source_kept):
    """남는 다른 팩 원본만 참조하는 슬롯 후보를 낸다(#744, #786)."""
    from opencrab.stores._graph_common import decode_properties

    reclaimable = set(ids)
    for store, table, key, column in (
        (graph, "graph_nodes", "node_id", "properties"),
        (docs, "doc_sources", "source_id", "metadata"),
    ):
        candidates = reclaimable if table == "graph_nodes" else reclaimable & source_kept
        if store._dialect.name == "sqlite":
            object_sql = f"CASE WHEN {json_valid_expr(column)} THEN json_type({column}) = 'object' ELSE 0 END"
        else:
            object_sql = f"jsonb_typeof({column}) = 'object'"
        for batch in _batched(sorted(candidates)):
            names, params = _in_names("shared", batch)
            for item_id, raw, is_object in store._fetch_all(
                f"SELECT {key}, {column}, {object_sql} AS is_object FROM {store._table(table)} "
                f"WHERE {key} IN ({names})", params,
            ):
                if table == "graph_nodes":
                    props = _readable_props(raw)
                    owner = props.get("pack_id") if props is not None else None
                    valid = props is not None and not _is_anchor_node(item_id, props)
                else:
                    try:
                        props, corrupted = decode_properties(raw)
                    except Exception:
                        props, corrupted = {}, True
                    owner = _source_owner(props) if not corrupted else None
                    valid = not corrupted
                deleting_node = table == "graph_nodes" and item_id in node_targets
                if not (valid and is_object
                        and (deleting_node or isinstance(owner, str) and owner and owner != pack_name)):
                    reclaimable.discard(item_id)
                elif table == "doc_sources":
                    owned = store._fetch_one(
                        f"SELECT source_id FROM {store._table(table)} WHERE source_id=:sid "
                        f"AND {_doc_owner_pred(store._dialect)}", {"sid": item_id, "pack": owner})
                    if owned is None:
                        reclaimable.discard(item_id)
    # doc 축 뒤에도 남은 요청 팩 행은 그래프 유무와 무관하게 슬롯을 보호한다.
    for batch in _batched(sorted(reclaimable)):
        names, params = _in_names("shared", batch)
        for row in docs._fetch_all(
            f"SELECT node_id FROM {docs._table('doc_nodes')} WHERE node_id IN ({names}) "
            f"AND {_json_str_eq(docs._dialect, 'properties', 'pack_id', 'pack')}",
            {**params, "pack": pack_name},
        ):
            reclaimable.discard(docs._row_get(row, "node_id"))
    return reclaimable


def _finalize_version_report(graph, pack_name: str, owned_live: dict, version_now: set[str],
                             bypack_node_ids: set[str], version_input: set[str] | None):
    """판본 소유로 건너뛴 수(축별), 입력에 없는 논리 대상, 입력에 없는 판본을 낸다(#808 계약 10.2절).

    보고는 지금 팩의 전체 논리 대상과 판본으로 한다. 마감 진입 뒤에 등록된 판본도 빠지지 않는다.
    """
    targets_now = set(owned_live["targets"]) | version_owned_ids(graph, pack_name)["targets"]
    version_owned = {
        "targets": len(targets_now),
        "contents": len(owned_live["contents"]),
        "sources": len(owned_live["sources"]),
        "rechecked": len(version_now),
    }
    absent_targets = sorted(targets_now - bypack_node_ids)
    absent_versions: list[str] = []
    shared_file = getattr(graph, "shared_file", None)
    if shared_file is not None and targets_now:
        from opencrab.versions.owned import pack_versions_of_targets

        if version_input is not None:
            every = pack_versions_of_targets(shared_file.connection(), pack_name, targets_now)
            absent_versions = sorted(set(every) - set(version_input))
        elif absent_targets:
            absent_versions = pack_versions_of_targets(shared_file.connection(), pack_name, absent_targets)
    elif targets_now:
        from opencrab.versions import pg_delete

        if pg_delete.applies(graph):
            targets = targets_now if version_input is not None else set(absent_targets)
            every = pg_delete.versions_of_targets(graph, pack_name, targets)
            absent_versions = sorted(every - set(version_input or ()))
    return version_owned, absent_targets, absent_versions


def _delete_bases(docs, pack_name: str, created_at: str | None,
                  now: dict[str, int]) -> tuple[dict[str, int], datetime | None]:
    """삭제 상한의 분모. 마지막으로 끝난 마감 뒤의 증분 적재가 남긴 수와 지금 수 가운데 축마다 작은 쪽이다(#1435, #1446).

    끊기거나 멈춘 적재가 저장한 행은 남는다. 그 행을 다음 분모에 넣으면 같은 입력이 상한을 통과한다. 증분의 시작과
    마감의 멈춤은 앞선 줄의 분모를 이어받으므로 마지막 한 줄만 읽는다. 끝까지 간 마감이 앞선 분모를 끝낸다. 같은
    이름으로 다시 만든 팩은 등록 시각이 다르다. 둘째 값은 읽은 줄의 시각이다. 다음 줄은 시계가 뒤로 가도 그보다 늦어야 한다.
    """
    step, pack, bases = (docs._dialect.json_get_safe("details", key) for key in ("step", "pack_id", "bases"))
    row = docs._fetch_one(
        f"SELECT event_type, details, timestamp FROM {docs._table('audit_log')} "
        f"WHERE event_type IN ('pack_load_start', 'pack_load_end', 'pack_load_blocked') AND {pack} = :pack "
        f"AND (event_type <> 'pack_load_start' AND {step} = 'finalize' OR {bases} IS NOT NULL) "
        "ORDER BY timestamp DESC LIMIT 1", {"pack": pack_name})
    if row is None:
        return now, None
    last = datetime.fromisoformat(str(docs._row_get(row, "timestamp")))
    if docs._row_get(row, "event_type") == "pack_load_end":
        return now, last
    details = _as_json_dict(docs._row_get(row, "details"))
    if details["pack_created_at"] != created_at:
        return now, last
    earlier = details["bases"]
    return {**earlier, **{axis: min(count, earlier.get(axis, count)) for axis, count in now.items()}}, last


class _FinalizeDelete(NamedTuple):
    key: Any
    deleted: bool = False
    incident: tuple[tuple[str, str, str], ...] = ()
    cascade: bool = False
    error: Exception | None = None


@_loader_write_boundary
def incremental_finalize(
    pack_name: str,
    graph,
    docs,
    vec,
    live: dict,
    bypack_node_ids: set[str],
    bypack_chunk_ids: set[str],
    applied_edges: set[tuple[str, str, str]],
    force_delete: bool,
    nodes_total: int,
    chunks_total: int,
    *,
    sql,
    version_input: set[str] | None = None,
    migration: bool = False,
) -> dict:
    """증분 삭제 + 3원 대사. live는 live_pack_state()의 반환 dict.

    반환: {"node_del":…, "chunk_del":…, "edge_del":…, "vec_orphan_del":…,
           "doc_orphan_del":…, "delete_failed":…, "delete_deferred":…}. 앞의 다섯은 지운 수다.
           `vec_orphan_del`은 성공한 고아 정리 호출이 보고한 삭제 행 수의 합이고, 보고하지 않은 호출이
           있으면 `None`(미확인)이다. `delete_failed`는 예외로 끝난 삭제의 수다(doc 행, 벡터 id, 노드, 청크
           원본, 엣지를 하나씩 센다). 지운 청크의 칸이나 미룬 칸을 마감에서 채우지 못한 수도 더한다.
           `delete_deferred`는 앞 단계 때문에 시도하지 않고 남긴 삭제의 수고(남긴 노드나
           원본과 id가 같은 벡터는 따로 세지 않는다),
           스냅숏이 벡터 id를 열거하지 못했으면 `None`(미확인)이다. 둘 다 0이면 이 실행이 하려던 정리가
           끝났다. 지우면 안 되는 행을 남긴 보호와 보류는 어느 쪽에도 들지 않는다.
           판본 소유 행이 있는 팩은 `version_owned`(축별 건너뛴 수),
           `version_targets_absent`(이번 노드 입력에 없는 논리 대상 id)와 `versions_absent`(이번
           입력에 없는 판본 id)를 더 받는다. 셋 다 보고만 하고, 읽지 못하면 셋 다 `None`이다.
           `version_input`은 이번 실행이 판본 쓰기
           함수에 넘긴 판본 id다. 없으면 노드 입력에 없는 논리 대상의 판본을 입력에 없는 판본으로 본다.

    삭제를 끝낸 뒤의 대사와 판본 보고는 예외를 내도 반환 dict를 잃게 하지 않는다(#749). 읽지 못한 값을
    미확인으로 낸다. 앞선 삭제를 믿을 수 없게 되는 예외는 전파한다(`_read_failure_voids_writes`).

    판본 소유 id(#808 계약 10.2절)는 진입에서 라이브 집합에서 빠지고, 재판정 시점에 판본 소유인
    id는 사유 `version_owned`로 doc 축, 두 벡터 삭제, 그래프 노드 삭제, 청크 원문 삭제에서 빠진다.

    `sql`(#434): 키워드 전용 필수 인자다. 이 함수는 라이브에만 남은 노드, 문서, 청크,
    엣지, 벡터를 **지운다.** 진입에서 `require_live_data`, principal 확인,
    `authorize(sql, principal, pack_name)` 순으로 건 뒤에야 어떤 스토어에든 닿는다.
    바인딩됐어도 이 팩의 소유자가 아니면(또는 팩이 ready 가 아니면)
    `PackNotFoundError`/`PackForbiddenError` 로 아무것도 지우지 않고 끝난다. 청크 축
    비공유 모드는 호출당 1회 검사한다. 단일 SQLite 모드는 지원 삭제 저널, 그래프,
    BM25, 원본 FTS와 벡터를 진입에서 확인한다. 활성 UOW와 원시 트랜잭션은 거부한다.
    삭제 단위마다 시작 세대와 요청 팩을 검증하고 재인가한다. rollback을 확인하면 실패한
    묶음 전체를 건별로 다시 시도한다. 시작 실패, 미확인 결과, rollback_only와 정리 오류는
    실행 전체를 중단한다. 이미 커밋된 단위는 유지한다. 호출 사이 원자성은 보장하지 않는다.
    호출자는 증분 적재에 넘긴 것과 같은 등록부 `SQLStore`를 넘긴다.

    삭제 순서(#636): 후보 노드의 doc 행을 먼저 지우고, 그 뒤 그래프 노드를 지운다. 한
    노드의 doc 행을 지우다 예외가 나면 그 노드는 이번 실행에서 그래프에 남기고 건수를 경고로
    남긴다(`node_del` 은 실제로 지운 수 그대로다). 그래서 doc 삭제 실패나 중단 뒤에도
    `live_pack_state` 가 이 팩의 비앵커 doc 행으로 읽는 행은 그래프 노드 없이 남지 않는다.
    이 팩 태그가 없는 doc 행은 이 단계가 보지 못한다. 중단하면 doc 행 없는 그래프 노드가 남을 수
    있고, 같은 입력의 다음 실행이 후보로 다시 잡아 지운다. 계약 서술:
    `docs/pack-contract-layer.md` 의 6-1절.

    벡터는 소유 행보다 먼저 지운다(#640). doc 축 다음, 그래프 노드 삭제 앞에 벡터 단계가
    있다. 벡터 고아 정리와 청크 벡터 삭제가 여기서 돈다. 벡터 삭제가 예외로 끝난 id 의
    그래프 노드와 청크 원본은 이번 실행에서 남긴다. 벡터 백엔드의 가용성이나 모양을 확인할
    수 없으면(`_vec_mode()` 의 미확인 세 갈래) 이번 실행은 그래프 노드와 청크 원본을 하나도
    지우지 않는다. 그래서 중단이나 벡터 실패 뒤에도 이 팩 벡터 가운데 그래프 노드 id 도 청크
    원본 id 도 아닌 행이 새로 생기지 않는다. 벗어나는 조건과 회수 경로는
    `docs/pack-contract-layer.md` 의 6-2절에 있다.

    현재 상태 재판정(#724, #725, #728): 안전핀 다음, 첫 데이터 삭제 전에 후보 id 의 현재 그래프
    행을 한 번 읽는다. 스냅샷 뒤 앵커가 되거나 타입이나 소유가 바뀐 노드, 속성을 해석하지 못하는
    노드, 단일 모드 그래프 가드가 거부할 노드는 `reason=` 경고를 남기고 doc 축, 벡터, 그래프
    삭제에서 모두 뺀다. 재판정 시점에 남는 id 의 슬롯은 벡터 고아 정리가 남긴다. 청크를 지우고 노드가
    남는 id 의 슬롯은 지운 뒤 노드의 글로 다시 쓴다(#1165).
    입력 노드 id 인데 현재 그래프 행이 없는 청크 후보는 `reason=input_node_missing` 경고를 남기고
    원본과 슬롯을 모두 남긴다. 입력 청크 id 인데 현재 원본 행이 없는 노드 후보는
    `reason=input_chunk_missing` 으로 보호한다. 청크 후보의 현재 원본 행은 해석기와 SQL 소유
    술어가 모두 요청 팩 소유로 볼 때만 지운다. 그렇지 않으면 `reason=owner_unreadable` 이나
    `reason=owner_conflict` 경고를 남기고 원본과 슬롯을 남긴다(#762). 현재 원본 행이 있는 비청크
    벡터 고아의 슬롯도 남긴다. 다만 정상 다른 팩 원본만으로 남는 id는 현재 슬롯 소유를 따로
    확인해 요청 팩 슬롯만 회수한다(#744, #786). 입력 id, 그래프 보호 id와 앵커,
    doc 축 뒤 남은 요청 팩 doc 행은 이 회수에서 제외한다.
    이 보존은 이번 실행 밖의 작성자가 재판정이 읽은 원본과 그래프 행을 재판정부터, 이 팩 벡터 행을
    스냅샷부터 마감 끝까지 바꾸지 않는다는 전제(모든 작성자가 운영 쓰기 잠금을 지킨다)에서 성립한다.
    순서, 사유 코드, 전제는 6-2절에 있다.
    """
    require_live_data("incremental_finalize")
    principal = _require_bound_principal()
    pack_row = authorize(sql, principal, pack_name)
    check_data_dir(sql, graph, docs, vec)
    shared, incarnation = _loader_shared_entry(
        sql, principal, pack_name, docs=docs, graph=graph, vec=vec, node_indexes=True)

    can_pause = shared is not None and held_write_lock_dir() is None
    held_seconds = 0.0

    @contextlib.contextmanager
    def write_unit():
        nonlocal held_seconds
        if can_pause and held_seconds >= _FINALIZE_SECONDS:
            # 잠금을 기다리는 쓰기가 한 번은 다시 시도할 수 있게 한다.
            sleep(_FINALIZE_PAUSE)
            held_seconds = 0.0
        locked_at = None
        try:
            with _loader_write_unit(shared, sql, principal, pack_name, incarnation,
                                    docs=docs, graph=graph, vec=vec, node_indexes=True) as locked_at:
                yield locked_at
        finally:
            # 되돌린 묶음도 잠금을 쥐고 있었다.
            if locked_at is not None:
                held_seconds += monotonic() - locked_at

    def removed(count):
        # None은 저장소가 지운 수를 알리지 않은 것이다. 지웠을 수 있으므로 남긴다.
        if count != 0:
            record_pack_write(sql, pack_name, ingested=False, row=pack_row)

    _require_sql_hooks(graph, _GRAPH_SQL_HOOKS, "graph 스토어")
    _require_sql_hooks(docs, _DOC_SQL_HOOKS, "doc 스토어")
    live_nodes  = live["nodes"]
    live_chunks = live["chunks"]
    live_edges  = live["edges"]
    live_vecids = live["vec_ids"]
    doc_node_spaces = live["doc_node_spaces"]  # F4-b: {node_id: {space, ...}}
    # 판본 소유 id는 삭제 후보와 두 안전핀의 분자와 분모에서 모두 뺀다(#808 계약 10.2절, W-05).
    # 스냅숏의 소유 집합에 지금 소유 집합을 더한다. 스냅숏 뒤 판본 쓰기가 등록한 논리 대상도
    # 안전핀 입력과 라이브 집합에서 빠진다. 이 키가 없는 옛 형태의 스냅숏은 지금 집합만 쓴다.
    owned_live = _merge_owned(live.get("version_owned"), version_owned_ids(graph, pack_name))
    owned_ids = set(owned_live["nodes"]) | set(owned_live["sources"])
    if owned_ids:
        live_nodes = {k: v for k, v in live_nodes.items() if k not in owned_ids}
        live_chunks = {k: v for k, v in live_chunks.items() if k not in owned_ids}
        live_edges = {edge for edge in live_edges if edge[0] not in owned_live["contents"]}
        live_vecids = set(live_vecids) - owned_ids
        doc_node_spaces = {k: v for k, v in doc_node_spaces.items() if k not in owned_ids}

    def _is_anchor(node_id: str) -> bool:
        return _is_anchor_node(node_id, live_nodes.get(node_id, (None, None, {}))[2])

    node_del = chunk_del = edge_del = doc_orphan_del = 0
    vec_orphan_del: int | None = 0
    delete_failed = 0
    delete_deferred: int | None = 0

    # 입력 쪽도 판본 소유 id를 뺀 집합으로 센다. 입력에 논리 대상만 남아도 일반 노드 입력 0건을 잡는다.
    pin_node_input = set(bypack_node_ids) - owned_ids
    pin_chunk_input = set(bypack_chunk_ids) - owned_ids
    if migration:
        # I-16: 보존 대조를 통과한 이관의 승인 삭제 집합은 항상 비어 있다.
        # 일반 마감의 삭제 경로와 경고에는 진입하지 않는다. 후보가 있으면 비율과 무관하게 거부한다.
        from opencrab.versions.errors import VersionWriteError

        ordinary = {key for key in live_nodes if not _is_anchor(key)}
        if (ordinary - pin_node_input or set(live_chunks) - pin_chunk_input
                or set(doc_node_spaces) - bypack_node_ids or live_edges - applied_edges
                or live_vecids - bypack_node_ids - bypack_chunk_ids - set(live_nodes)):
            raise VersionWriteError("legacy_changed")
        return {"node_del": 0, "chunk_del": 0, "edge_del": 0, "vec_orphan_del": 0, "doc_orphan_del": 0,
                "delete_failed": 0, "delete_deferred": 0}

    # ── 삭제 후보 (앵커 제외) ──────────────────────────────────────────
    node_del_candidates = {nid for nid in (set(live_nodes) - bypack_node_ids) if not _is_anchor(nid)}
    chunk_del_candidates = set(live_chunks) - bypack_chunk_ids
    # doc 축 후보(F4-d). 노드 축 후보와 축이 다르다 — node_del_candidates 는
    # "노드 자체가 사라졌는가"고, 이건 "이 노드가 남아있어도 이 space 의 doc
    # 행은 재확인됐는가"다. doc_node_spaces 는 이미 앵커를 뺀 채로 온다(F4-b).
    doc_del_candidates = set(doc_node_spaces) - bypack_node_ids

    now = {"nodes": len(live_nodes), "chunks": len(live_chunks), "docs": len(doc_node_spaces)}
    pack_created_at = utc_seconds(pack_row["created_at"])
    bases, last = _delete_bases(docs, pack_name, pack_created_at, now)

    def stop(reason: str) -> NoReturn:
        """이번 적재가 저장한 행은 남는다. 다음 마감이 그 행을 분모에 넣지 않게 지금 분모를 남기고 멈춘다."""
        try:
            docs.log_event("pack_load_blocked", subject_id=principal.user_id, details={
                "pack_id": pack_name, "step": "finalize", "pack_created_at": pack_created_at, "bases": bases},
                timestamp=_time_after(last))
        except Exception as exc:  # noqa: BLE001 -- 기록하지 못해도 이번 마감은 멈춘다.
            log.warning("멈춤 기록 유실(%s) reason=audit_write_failed error=%s", pack_name, db_errors.safe_error_text(exc))
            reason += " 멈춘 사실을 기록하지 못했다. 앞 단계가 분모를 남기지 않았으면 다시 돌릴 때 지울 수 있으므로 자동 재실행을 멈춘다."
        sys.exit(f"ERROR: [{pack_name}] {reason}")

    # ── 안전핀 0: by-pack 파일 누락 의심 (0-항목인데 라이브엔 데이터 존재) ──
    if not pin_node_input and live_nodes:
        stop(
            f"by-pack 노드 0건 · 라이브 {len(live_nodes)}건 —"
            " by-pack 파일 누락 의심 — 삭제 폭주 방지 중단"
        )
    if not pin_chunk_input and live_chunks:
        stop(
            f"by-pack 청크 0건 · 라이브 {len(live_chunks)}건 —"
            " by-pack 파일 누락 의심 — 삭제 폭주 방지 중단"
        )

    # ── 안전핀: doc_node_spaces 가 비었는데 후보가 있으면 불변식 위반 ──────
    # doc_del_candidates 는 집합 뺄셈이라 정의상 doc_node_spaces 의 부분집합이다.
    # 그런데도 위반이 보이면 doc_node_spaces 계산 자체가 깨진 것이고, 그 상태로는
    # 30% 핀도 못 막는다(분모가 0이라 `max(1, ...)` 로 얼버무리면 100% 넘는 삭제가
    # 조용히 통과한다). 즉시 중단한다.
    if not doc_node_spaces and doc_del_candidates:
        sys.exit(
            f"ERROR: [{pack_name}] doc_node_spaces 0건인데 doc 삭제 후보"
            f" {len(doc_del_candidates)}건 — 불변식 위반(후보는 doc_node_spaces 의"
            " 부분집합이어야 한다), 중단"
        )

    # ── 안전핀 30%: 삭제 폭주 방지 ───────────────────────────────────────
    # doc 축의 분모는 doc_node_spaces 의 **노드 수**다(행 수가 아니다). 한 노드가 여러 space 에
    # 걸쳐 있으면 행 수가 노드 수보다 많아 같은 삭제량도 비율이 낮게 나온다.
    node_ratio = len(node_del_candidates) / max(1, bases["nodes"])
    chunk_ratio = len(chunk_del_candidates) / max(1, bases["chunks"])
    doc_ratio = len(doc_del_candidates) / max(1, bases["docs"])
    if max(node_ratio, chunk_ratio, doc_ratio) > 0.30 and not force_delete:
        over = (
            f"삭제 후보 비율 초과 — 노드 {len(node_del_candidates)}/{bases['nodes']}({node_ratio:.1%}) "
            f"청크 {len(chunk_del_candidates)}/{bases['chunks']}({chunk_ratio:.1%})"
            if max(node_ratio, chunk_ratio) > 0.30 else
            f"doc 삭제 후보 비율 초과 — {len(doc_del_candidates)}/{bases['docs']}({doc_ratio:.1%})")
        stop(f"{over} — --force-delete 로 강행하십시오." + (
            "" if bases == now else
            f" 분모는 앞서 끊기거나 멈춘 적재의 수다. 지금은 노드 {now['nodes']}, 청크 {now['chunks']}, doc {now['docs']}이다."))

    # 안전핀이 멈춘 호출은 아무것도 지우지 않으므로 시작한 줄도 남기지 않는다.
    finished = _audit_load(docs, principal, pack_name, "finalize", last)
    delete_failed += _finish_node_slots(sql, pack_name, docs, vec, _take_node_slots(sql, pack_name))

    # ── 현재 상태 재판정: 첫 데이터 삭제 전에 지우지 않을 id 를 정한다(#724, #725, #728) ──
    # 후보는 스냅샷(`live`)으로 정했다. 스냅샷 뒤 앵커가 되거나 타입이나 소유가 바뀐 노드,
    # 단일 모드 그래프 가드가 거부할 노드를 여기서 거른다. 예전에는 거부가 그래프 노드 삭제
    # 단계에서야 드러나 그 노드의 doc 행과 벡터가 이미 지워진 뒤였다(#725). 보호 id 는 doc 축,
    # 벡터 고아 정리, 그래프 노드 삭제에서 모두 빠진다. `remaining` 은 재판정 시점에 남는 id 다
    # (현재 그래프 행 가운데 노드 삭제 대상이 아닌 id). 슬롯은 남는 소유 행을 따라 남으므로
    # (6-2절 공유 id) 벡터 고아 정리가 뺀다(#724). 청크를 지우는 id 의 슬롯은 지우고 다시 쓴다(#1165). 노드 삭제 대상의 doc 삭제만 실패하면
    # 그 그래프 행은 남지만 `remaining` 에 들지 않는다. 그 id 가 입력 청크 id 가 아니고 재판정이
    # 남긴 원본 행도 없으면 고아 정리가 슬롯을 지운다. 입력 청크 id 이면 고아 후보가 아니고, 재판정이
    # 남긴 원본 행이 있으면 `remaining` 에 들므로(#762) 슬롯이 남는다(6-1절).
    # 안전핀 비율은 위에서 판정 전 후보로 이미 계산했다.
    vec_orphan_candidates = live_vecids - (bypack_node_ids | bypack_chunk_ids)
    current = _current_graph_rows(
        graph, node_del_candidates | doc_del_candidates | chunk_del_candidates | vec_orphan_candidates)
    protected = _finalize_protection(
        graph, docs, pack_name, live_nodes, node_del_candidates, doc_del_candidates,
        bypack_chunk_ids, current)
    # 재판정 시점에 판본 소유인 id(#808 계약 10.2절). 스냅숏 뒤 판본 쓰기가 기존 노드를 논리 대상으로
    # 등록한 경우를 잡는다. 노드와 doc 축 후보는 사유 `version_owned`로 보호하고, 청크 후보와
    # 벡터 고아는 남는 id에 넣어 원문 삭제와 두 벡터 삭제에서 뺀다.
    version_now = version_owned_now(
        graph, node_del_candidates | doc_del_candidates | chunk_del_candidates | vec_orphan_candidates)
    for node_id in version_now & (node_del_candidates | doc_del_candidates):
        if node_id in live_nodes:
            node_type = live_nodes[node_id][0]
        else:
            node_type = current[node_id][0][0] if current.get(node_id) else "-"
        protected[node_id] = (node_type, "version_owned")
    version_held = version_now & chunk_del_candidates
    for source_id in sorted(version_held):
        log.warning("마감 보류(%s) chunk/%s reason=version_owned", pack_name, source_id)
    for node_id in sorted(protected):
        node_type, reason = protected[node_id]
        log.warning("마감 보호(%s) %s/%s reason=%s", pack_name, node_type, node_id, reason)
    node_del_candidates = node_del_candidates - set(protected)
    doc_del_candidates = doc_del_candidates - set(protected)
    chunk_del_candidates = chunk_del_candidates - version_held
    remaining = (set(current) - node_del_candidates) | version_now
    # 보류: 입력 노드 id 인데 현재 그래프 행이 없는 청크 후보. 원본도 슬롯도 남긴다. 같은 입력의
    # 다음 실행은 노드 적재가 그래프 행을 다시 쓴 뒤 둘을 지우고 슬롯을 노드의 글로 다시 쓴다.
    held = {i for i in chunk_del_candidates if i in bypack_node_ids and i not in current}
    for source_id in sorted(held):
        log.warning("마감 보류(%s) chunk/%s reason=input_node_missing", pack_name, source_id)
    # 보류: 현재 소유를 요청 팩으로 확정하지 못한 청크 원본(#762). 스냅샷 뒤 소유 변경, 해석 실패,
    # 두 판독기의 불일치가 여기 든다. 원본은 지우지 않고, 그 id 와
    # 현재 원본 행이 있는 비청크 벡터 고아는 남는 id 에 넣어 두 벡터 삭제에서 뺀다. 슬롯은 남는
    # 원본을 따라 남는다.
    source_hold, source_kept = _finalize_source_hold(
        docs, pack_name, chunk_del_candidates - held, vec_orphan_candidates)
    for source_id in sorted(source_hold):
        log.warning("마감 보류(%s) chunk/%s reason=%s", pack_name, source_id, source_hold[source_id])
    remaining |= source_kept

    # ── doc 축 정리: 후보 노드의 모든 space 행을 그래프 노드보다 먼저 지운다(#636) ──
    # load_nodes_incremental 의 F4-c 가 매 증분 실시간으로 대부분 정리하지만,
    # 그 경로를 안 거치는 자리(아래 노드 삭제 경로 등)의 doc 삭제도 여기서 합류한다.
    # 순서가 계약이다. 예전에는 그래프 노드를 먼저 지웠다. 그래서 doc 삭제가 실패하거나
    # 두 단계 사이에서 멈추면 그래프 노드 없이 doc 행만 남았고, 그 행은 노드 BM25 결과로
    # 나와 canonical 이 node_not_found 를 냈다. 지금은 행 하나라도 예외로 못 지운 노드를
    # `doc_failed` 에 모으고, 아래 노드 삭제가 그 노드를 건너뛴다. 반환 False 는 지울 행이
    # 없었다는 뜻이라 실패가 아니다. 이 순서에서 멈추면 doc 행 없는 그래프 노드가 남을 수
    # 있다. 그 노드는 다음 증분의 live_pack_state 가 다시 읽어 같은 입력이면 다시 후보로
    # 잡는다. 저널은 두지 않는다. 후보를 매 실행 입력과 라이브의 차이로 다시 정하기 때문이다.
    processed = 0

    def delete_in_units(items, delete_batch, *, record=True):
        """쓰기 단위가 끝난 뒤에만 결과를 넘긴다. 중단 예외는 벡터 삭제처럼 그대로 올린다."""
        nonlocal processed

        def run(batch):
            results = []
            with write_unit() as locked_at:
                for result in delete_batch(batch):
                    results.append(result)
                    if locked_at is not None and monotonic() - locked_at >= _FINALIZE_SECONDS:
                        break
                if record:
                    removed(any(row.deleted for row in results))
            return results

        def singles(keys):
            for key in keys:
                try:
                    row, = run([key])
                except Exception as exc:
                    row = _FinalizeDelete(key, error=exc)
                yield row

        if shared is None:
            # 다른 배치는 저장소가 한 건씩 커밋하므로 묶거나 재시도하지 않는다.
            yield from singles(items)
            return

        pending = iter(items)
        batch = []
        while True:
            batch.extend(islice(pending, _FINALIZE_BATCH - len(batch)))
            if not batch:
                return
            try:
                results = run(batch)
            except Exception:
                # 아직 시도하지 않은 뒷부분도 한 건씩 처리한다.
                results = singles(batch)
                batch = []
            else:
                del batch[:len(results)]
            for row in results:
                yield row
                processed += 1
                if processed % _FINALIZE_PROGRESS == 0:
                    print(f"    …삭제(증분) {processed}", flush=True)

    def delete_docs(batch):
        for key in batch:
            yield _FinalizeDelete(key, docs.delete_node_doc(*key))

    doc_failed: set[str] = set()
    doc_keys = ((space, node_id) for node_id in doc_del_candidates for space in doc_node_spaces[node_id])
    for result in delete_in_units(doc_keys, delete_docs):
        if result.error is not None:
            space, node_id = result.key
            doc_failed.add(node_id)
            delete_failed += 1
            if shared is not None:
                log.warning("doc 고아 삭제 오류(%s) %s/%s reason=doc_delete_failed", pack_name, space, node_id)
            else:
                log.warning("doc 고아 삭제 오류(%s) %s space=%s: %s", pack_name, node_id, space, result.error)
        elif result.deleted:
            doc_orphan_del += 1

    # ── 벡터 정리: 그래프 노드와 청크 원본보다 먼저 지운다(#640) ─────────────
    # 예전에는 이 두 호출이 그래프 노드와 청크 원본 삭제 뒤에 있었다. 그래서 그 사이에서
    # 멈추거나 벡터 삭제가 예외로 끝나면 소유 행 없는 벡터가 남았고, 하이브리드 질의의
    # 벡터 레그가 그 행을 canonical node_not_found 결과로 냈다. 지금은 벡터를 먼저 지우고,
    # 벡터 삭제가 예외로 끝난 id 를 `vec_failed` 에 모아 아래 두 삭제가 건너뛴다. 벡터
    # 백엔드의 가용성이나 모양을 확인할 수 없으면 벡터를 부르지 않고 소유 행을 모두 남긴다.
    try:
        vec_available: bool | None = bool(getattr(vec, "available", False))
    except Exception:
        vec_available = None
    vec_mode = _vec_mode(vec, vec_available)
    keep_owners = vec_mode in ("unavailable", "available-unknown", "shape-unknown")
    vec_failed: set[str] = set()
    # 벡터 고아 정리: live vec_ids 가운데 이번 적재의 노드와 청크 어느 쪽 id 도 아닌 것.
    # 스냅샷 앵커와 재판정 시점에 남는 id(`remaining`)는 뺀다.
    vec_orphans = [
        i for i in vec_orphan_candidates if not _is_anchor(i) and i not in remaining
    ]
    shared_vectors: set[str] = set()
    if vec_mode != "absent":
        shared_candidates = (vec_orphan_candidates | chunk_del_candidates) & remaining
        shared_candidates -= bypack_node_ids | bypack_chunk_ids | set(protected) | version_now
        shared_candidates = {i for i in shared_candidates if not _is_anchor(i)}
        shared_vectors = _finalize_shared_vector_ids(
            graph, docs, pack_name, shared_candidates, node_del_candidates, source_kept)
    if keep_owners:
        log.warning(
            "벡터 백엔드 상태 미확인(%s, %s): 벡터 삭제를 확인할 수 없어 이번 실행은 그래프 "
            "노드와 청크 원본을 지우지 않는다(#640)", pack_name, vec_mode)
    elif vec_mode == "ready":
        def owned_vectors(ids):
            kind, handle, _table = _vec_shape(vec)
            if kind == "sql":
                owners = vec._slot_owners(handle, ids)
            elif kind == "sqlalchemy":
                with vec._pg_connection() as conn:
                    owners = vec._slot_owners(conn, ids)
            else:
                raise RuntimeError("vector owner lookup is unsupported")
            return [i for i in ids if owners.get(i) == pack_name]

        def count_orphans(deleted):
            # 한 번이라도 저장소가 행 수를 보고하지 않으면 합 전체가 미확인이다.
            nonlocal vec_orphan_del
            confirmed = _confirmed_rowcount(deleted)
            vec_orphan_del = None if confirmed is None or vec_orphan_del is None else vec_orphan_del + confirmed

        # 마감의 모든 벡터 삭제가 `pack_id` 를 준다. 후보는 우리 팩의 id 이지만 그 슬롯의 주인은 다른 팩일 수
        # 있다(#307). 그 슬롯은 건너뛰고, 우리 원본은 우리 슬롯이 없는 것으로 보아 그대로 지운다.
        def delete_vectors(ids, *, orphan, owned_only=False):
            for batch in _batched(ids):
                # 소유를 읽지 못하면 후보 전체가 실패다. 읽은 뒤에는 실제로 요청한 id만 실패다.
                requested = batch
                try:
                    with write_unit():
                        if owned_only:
                            requested = owned_vectors(batch)
                        deleted = vec.delete(requested, pack_id=pack_name) if requested else 0
                        removed(deleted)
                except Exception as exc:
                    if shared is None:
                        vec_failed.update(requested)
                        log.warning("벡터 삭제 오류(%s): %s", pack_name, exc)
                        continue
                    for sid in batch:
                        try:
                            with write_unit():
                                own = owned_vectors([sid]) if owned_only else [sid]
                                deleted = vec.delete(own, pack_id=pack_name) if own else 0
                                removed(deleted)
                        except Exception:
                            vec_failed.add(sid)
                            log.warning("벡터 삭제 오류(%s) %s reason=vector_delete_failed", pack_name, sid)
                        else:
                            if orphan:
                                count_orphans(deleted)
                else:
                    if orphan:
                        count_orphans(deleted)

        # 청크 벡터 삭제: 원본을 지울 청크의 슬롯에는 그 청크의 글이 들어 있다. 노드가 남는 id 도
        # 지우고, 원본을 지운 뒤 노드의 글로 다시 쓴다(#1165). 원본을 남기는 id(`held`, `source_hold`)의
        # 슬롯은 그대로 둔다. 다른 팩의 슬롯은 `delete` 가 건너뛴다. 공유 슬롯 회수가 다루는 id 는 뺀다.
        vec_del_ids = sorted(chunk_del_candidates - held - set(source_hold) - shared_vectors)
        delete_vectors(sorted(shared_vectors), orphan=True, owned_only=True)
        if shared is not None:
            delete_vectors(vec_orphans, orphan=True)
            delete_vectors(vec_del_ids, orphan=False)
        else:
            for batch in _batched(vec_orphans):
                try:
                    deleted = vec.delete(batch, pack_id=pack_name)
                    count_orphans(deleted)
                    removed(deleted)
                except Exception as exc:
                    vec_failed.update(batch)
                    log.warning("벡터 고아 삭제 오류(%s): %s", pack_name, exc)
            try:
                if vec_del_ids:
                    removed(vec.delete(vec_del_ids, pack_id=pack_name))
            except Exception as exc:
                vec_failed.update(vec_del_ids)
                log.warning("청크 벡터 삭제 오류(%s): %s", pack_name, exc)
    # vec_mode == "absent": 벡터 저장소가 없다. 지울 벡터가 없으므로 부르지 않는다.
    delete_failed += len(vec_failed)

    # ── 노드 삭제: doc 행과 벡터를 다 지운 노드만 ───────────────────────────
    # doc 삭제는 여기서 하지 않는다. 위 doc 축 정리(doc_del_candidates)가 이 node_id 의
    # 모든 space 를 한 번에 지운다. 예전엔 여기서 live_nodes 의 space_id 하나만 지워서
    # 다른 space 의 행을 놓쳤다(F4-d, 2026-08-11 설계 지적).
    def delete_nodes(batch):
        for node_id in batch:
            incident = ()
            if shared is not None:
                incident = tuple(tuple(row) for row in shared.connection().execute(
                    "SELECT from_id, relation, to_id FROM main.graph_edges WHERE from_id=? OR to_id=?",
                    (node_id, node_id)))
            deleted = _delete_graph_node(graph, sql, pack_row, live_nodes[node_id][0], node_id,
                                         record_owner=shared is None)
            yield _FinalizeDelete(node_id, deleted, incident)

    cascaded_edges = set()
    deleted_nodes = set()
    node_deferred = len(node_del_candidates & doc_failed)
    node_keys = [i for i in node_del_candidates if i not in doc_failed and not (keep_owners or i in vec_failed)]
    node_vec_deferred = len(node_del_candidates) - node_deferred - len(node_keys)
    for result in delete_in_units(node_keys, delete_nodes, record=shared is not None):
        node_id = result.key
        if result.error is not None:
            node_type = live_nodes[node_id][0]
            delete_failed += 1
            if shared is not None:
                log.warning("노드 삭제 오류(%s) %s/%s reason=node_delete_failed", pack_name, node_type, node_id)
            else:
                log.warning("노드 삭제 오류(%s) %s type=%s: %s", pack_name, node_id, node_type, result.error)
        elif result.deleted:
            node_del += 1
            deleted_nodes.add(node_id)
            cascaded_edges.update(result.incident)
    if node_deferred:
        log.warning(
            "그래프 노드 삭제 보류(%s): %d건. doc 행 삭제가 실패한 노드는 그래프에 남기고 "
            "다음 증분이 다시 시도한다(#636)", pack_name, node_deferred)

    # ── 청크 삭제 (delete_pack과 동일 배치 패턴): 벡터를 다 지운 청크만 ──────
    chunk_targets = chunk_del_candidates - held - set(source_hold)
    chunk_del_list = [
        i for i in chunk_targets if not (keep_owners or i in vec_failed)
    ]
    chunk_vec_deferred = len(chunk_targets) - len(chunk_del_list)
    chunk_deleted: set[str] = set()
    for batch in _batched(chunk_del_list):
        try:
            # 삭제 경계의 예외는 경고로 남기고 계속한다.
            delete_sources = getattr(docs, "delete_sources_with_state", None)
            if not callable(delete_sources):
                raise RuntimeError("doc store lacks source-state delete boundary")
            with write_unit():
                deleted_sources = delete_sources(batch)
                removed(deleted_sources)
            chunk_del += deleted_sources
            chunk_deleted.update(batch)
        except Exception as exc:
            if shared is None:
                delete_failed += len(batch)
                log.warning("청크 삭제 오류(%s): %s", pack_name, exc)
                continue
            for sid in batch:
                try:
                    with write_unit():
                        deleted_sources = delete_sources([sid])
                        removed(deleted_sources)
                    chunk_del += deleted_sources
                    chunk_deleted.add(sid)
                except Exception:
                    delete_failed += 1
                    log.warning("청크 삭제 오류(%s) %s reason=source_delete_failed", pack_name, sid)
    slot_rewritten = 0
    if vec_mode == "ready" and (slots := (chunk_deleted & set(current)) - deleted_nodes):
        slot_rewritten, slot_failed = _rewrite_node_slots(
            graph, vec, pack_name, slots, write_unit, lambda: removed(None))
        delete_failed += slot_failed
    if node_vec_deferred or chunk_vec_deferred:
        log.warning(
            "벡터 삭제 미확인 보류(%s): 그래프 노드 %d건, 청크 원본 %d건. 벡터를 먼저 "
            "지우지 못한 행은 남기고 다음 증분이 다시 시도한다(#640)",
            pack_name, node_vec_deferred, chunk_vec_deferred)
    delete_deferred += node_deferred + node_vec_deferred + chunk_vec_deferred
    if keep_owners:
        # 지우려던 노드와 청크 원본의 벡터는 그 행의 보류로 이미 셌다. 나머지 벡터만 더한다.
        delete_deferred += len(((set(vec_orphans) | shared_vectors) & live_vecids)
                               - node_del_candidates - chunk_targets)

    # ── 엣지 정리 (live에 있으나 이번 적재에서 재확인되지 않은 엣지) ──────
    # 안전핀: applied가 통째로 비었는데 live 엣지가 있으면 edges.jsonl 누락이나
    # 끝점 전부 부재 의심 — 전량 삭제 대신 스킵(0-항목 핀과 동일 클래스, 2026-07-22)
    if not applied_edges and live_edges:
        print(
            f"  ⚠️ [{pack_name}] 반영 엣지 0건·라이브 {len(live_edges)}건 — "
            "edges.jsonl 누락 의심, 엣지 정리 스킵",
            flush=True,
        )
        stale_edges = set()
        # 이번에 지운 노드의 엣지는 노드 삭제가 함께 지웠다.
        delete_deferred += sum(1 for f_id, _r, t_id in live_edges
                               if f_id not in deleted_nodes and t_id not in deleted_nodes)
    else:
        stale_edges = live_edges - applied_edges

    def delete_edges(batch):
        absent = cascaded_edges.intersection(batch)
        if absent:
            # 같은 쓰기 단위의 공유 연결로 읽어 확인과 삭제 사이에 다른 쓰기가 끼지 못하게 한다.
            values = ",".join(["(?,?,?)"] * len(absent))
            present = shared.connection().execute(
                "SELECT from_id, relation, to_id FROM main.graph_edges "
                f"WHERE (from_id, relation, to_id) IN (VALUES {values})",
                [part for key in absent for part in key])
            absent.difference_update(map(tuple, present))
        for key in batch:
            if key in absent:
                yield _FinalizeDelete(key, cascade=True)
            else:
                yield _FinalizeDelete(key, graph.delete_edge(*key, owner_pack_id=pack_name))

    confirmed = 0
    for result in delete_in_units(stale_edges, delete_edges):
        f_id, r, t_id = result.key
        if result.error is not None:
            delete_failed += 1
            if shared is not None:
                log.warning("엣지 삭제 오류(%s) %s-%s->%s reason=edge_delete_failed", pack_name, f_id, r, t_id)
            else:
                log.warning("엣지 삭제 오류(%s) %s-%s->%s: %s", pack_name, f_id[:8], r, t_id[:8], result.error)
        elif result.cascade:
            confirmed += 1
        elif result.deleted:
            edge_del += 1
        elif shared is not None:
            log.warning("엣지 삭제 반환 False(%s) %s-%s->%s reason=missing_or_owner_conflict",
                        pack_name, f_id, r, t_id)
    if confirmed:
        log.info("노드와 함께 지운 엣지(%s) count=%d reason=confirmed_node_cascade", pack_name, confirmed)

    if vec_mode != "absent" and not live.get("vec_ids_confirmed", True):
        # 스냅숏이 벡터 id 를 열거하지 못했다. 남은 고아가 있는지조차 모르므로 수를 내지 않는다.
        delete_deferred = None

    # ── 3원 대사 출력 (assert 아님 — 숫자 보고) ────────────────────────────
    # 삭제는 이미 끝났다. 여기서 예외가 나가면 호출자가 반환 dict 를 잃으므로 미확인으로 접는다(#749).
    try:
        counts = pack_live_counts(pack_name, graph, docs, vec)
    except Exception as exc:
        if _read_failure_voids_writes(graph, docs, vec):
            raise
        log.warning("마감 대사 미확인(%s) reason=live_count_failed error=%s", pack_name, type(exc).__name__)
        counts = {"nodes": None, "docs": None, "vectors": None}

    def count_line(count, basis, expected):
        # 미확인(`None`)은 0 이 아니므로 산술하지 않는다.
        return (f"? ({basis} {expected}, 미확인)" if count is None
                else f"{count} ({basis} {expected} {count - expected:+d})")

    print(
        f"  [{pack_name}] 3원 대사: graph {count_line(counts['nodes'], 'by-pack', nodes_total)} / "
        f"doc {count_line(counts['docs'], 'by-pack', chunks_total)} / "
        f"vec {count_line(counts['vectors'], '기대', len(bypack_node_ids | bypack_chunk_ids))}",
        flush=True,
    )
    print(
        f"  [{pack_name}] 증분 삭제: 노드 {node_del} / 청크 {chunk_del} / 엣지 {edge_del} / "
        f"벡터고아 {'미확인' if vec_orphan_del is None else vec_orphan_del} / doc고아 {doc_orphan_del} / "
        f"실패 {delete_failed} / 보류 {'미확인' if delete_deferred is None else delete_deferred}"
        + (f" / 노드 글로 다시 쓴 칸 {slot_rewritten}" if slot_rewritten else ""),
        flush=True,
    )
    result = {
        "node_del": node_del,
        "chunk_del": chunk_del,
        "edge_del": edge_del,
        "vec_orphan_del": vec_orphan_del,
        "doc_orphan_del": doc_orphan_del,
        "delete_failed": delete_failed,
        "delete_deferred": delete_deferred,
    }
    finished = partial(finished, **result)
    try:
        version_owned, absent_targets, absent_versions = _finalize_version_report(
            graph, pack_name, owned_live, version_now, bypack_node_ids, version_input)
    except Exception as exc:
        if _read_failure_voids_writes(graph, docs, vec):
            raise
        log.warning("마감 판본 보고 미확인(%s) reason=version_report_failed error=%s",
                    pack_name, type(exc).__name__)
        # 키를 빼면 "판본 없음"으로 읽힌다.
        finished()
        return {**result, "version_owned": None, "version_targets_absent": None, "versions_absent": None}
    if any(version_owned.values()):
        print(
            f"  [{pack_name}] 판본 소유 건너뜀: 논리 대상 {version_owned['targets']} / "
            f"개정본 {version_owned['contents']} / 원문 {version_owned['sources']} / "
            f"재판정 {version_owned['rechecked']} / 입력에 없는 논리 대상 {len(absent_targets)} / "
            f"입력에 없는 판본 {len(absent_versions)}",
            flush=True,
        )
        # 입력에 없는 판본은 보고만 한다. 철회나 삭제가 아니다(W-05).
        for version_id in absent_versions:
            log.info("마감 보고(%s) 입력에 없는 판본 %s reason=version_owned", pack_name, version_id)
        # 판본 소유 행이 없는 팩은 이 세 키를 받지 않는다.
        result.update(version_owned=version_owned, version_targets_absent=absent_targets,
                      versions_absent=absent_versions)
    finished()
    return result
