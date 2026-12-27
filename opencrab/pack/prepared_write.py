"""쓰기 요청의 임베딩을 write.lock 앞에서 끝내는 입구 도우미(#331).

MCP, REST, CLI의 쓰기 입구는 ``prepared_write``로 잠금을 잡는다. 순서는 다음과 같다.

1. 계획 함수가 저장소를 읽어 쓸 글과 대상 팩의 세대를 정한다. 아무것도 쓰지 않는다.
2. 글을 임베딩해 요청의 표에 둔다(``opencrab.stores._prepared_embeddings``).
3. 잠금을 잡고 팩 세대를 다시 읽는다. 그 사이 같은 id로 다시 만든 팩이면 요청 전체를 거부한다.
4. 쓰기 함수를 부른다. 인가, 신원 확인과 저장은 전과 같이 모두 잠금 안에서 한다.

계획은 추측이다. 계획이 실패하거나 빗나가도 요청을 거부하지 않는다. 빠진 글은 잠금 안에서 임베딩한다.
보통은 쓰기 함수가 같은 오류를 자기 자리에서 낸다. 노드 속성 변경은 첫 읽기의 지문과 거부를 보존한다.
새 값을 읽고 변경을 다시 적용하면 그 사이의 쓰기를 덮을 수 있다(#1200).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from opencrab.common.error_name import ErrorName
from opencrab.pack.ownership import (
    PackForbiddenError,
    PackNotFoundError,
    anchor_node_id,
    assert_writable,
    find_default_pack,
    get_pack,
    same_pack_id_candidates,
)
from opencrab.stores import _prepared_embeddings as embeddings
from opencrab.stores._single_file import PackStateChangedError
from opencrab.versions.errors import VersionWriteError

logger = logging.getLogger(__name__)


class PackReplacedError(PackStateChangedError):
    """임베딩하는 동안 대상 팩을 같은 id로 다시 만들었다. 요청은 아무것도 쓰지 않았다."""

    def __init__(self) -> None:
        super().__init__("the pack was replaced while the write was prepared")


class StoresNotOpenedError(Exception):
    """계획이 저장소를 열지 못했다. 원인은 ``__cause__``다. 쓰기도 저장소가 있어야 하므로 다시 열지 않는다."""


# MCP가 낼 오류 객체. 판본 쓰기 입구가 같은 거부에 쓰는 이름과 같다.
PACK_REPLACED = {
    "error": ErrorName("pack_write_rejected"),
    "detail": "the pack changed during the write; read it again and retry",
}


class PackGeneration:
    """요청을 준비할 때 읽은 팩 세대. 세대를 두지 않는 배치에서는 아무것도 비교하지 않는다.

    없어진 팩은 통과한다. 쓰기의 인가가 "팩 없음"으로 거부한다. 없는 팩을 만드는 요청이면 ``must_exist``로
    거부한다. 있던 팩에 더하려던 내용이나 지운 생성의 나머지로 새 팩을 만들지 않는다.
    """

    def __init__(self, read: Callable[[], Any] | None, *, must_exist: bool = False) -> None:
        self._read, self._must_exist = read, must_exist
        self._before = None if read is None else read()

    def check(self) -> None:
        """잠금을 얻은 직후에 부른다."""
        if self._read is None or self._before is None:
            return
        now = self._read()
        if now != self._before and (now is not None or self._must_exist):
            raise PackReplacedError


def read_generation(sql: Any, pack_id: str, *, must_exist: bool = False) -> PackGeneration:
    """단일 SQLite의 팩 세대. 다섯 파일과 PostgreSQL의 보통 쓰기에는 세대가 없다."""
    shared = getattr(sql, "shared_file", None)
    if shared is None:
        return PackGeneration(None)

    def read() -> str | None:
        return None if get_pack(sql, pack_id) is None else shared.pack_incarnation(pack_id)

    return PackGeneration(read, must_exist=must_exist)


@dataclass
class WritePlan:
    """계획 함수의 답. ``groups``의 묶음 하나가 임베딩 호출 하나다.

    묶음 하나라도 실패하면 아무것도 쓰지 않는 요청은 ``all_or_nothing``이다. 첫 실패 뒤는 임베딩하지 않는다.
    ``max_bytes``는 팩 적재만 준다(``opencrab.pack.load.prepared_load``).
    """

    vector: Any
    groups: Iterable[list[str]] = ()
    generation: PackGeneration = field(default_factory=lambda: PackGeneration(None))
    all_or_nothing: bool = False
    max_bytes: int | None = None


@dataclass
class NodeUpdatePlan(WritePlan):
    """첫 읽기의 지문이나 거부를 잠금 안까지 보존한다. 노드 변경은 새 값에 다시 적용하면 안 된다."""

    digest: str | None = None
    source: bool = False
    refusal: Exception | None = None


_node_plan: ContextVar[NodeUpdatePlan | None] = ContextVar("node_plan", default=None)


def planned_node_update() -> NodeUpdatePlan | None:
    plan = _node_plan.get()
    if plan is not None and plan.refusal is not None:
        raise plan.refusal
    return plan


@contextmanager
def prepared_write(
    label: str,
    plan: Callable[[], WritePlan | None],
    lock: Callable[[], AbstractContextManager[Any]],
) -> Iterator[None]:
    """``plan``의 글을 임베딩한 뒤 ``lock``을 잡고 블록을 실행한다. 순서는 모듈 설명을 본다."""
    with embeddings.request_scope(label), same_pack_id_candidates():
        ready = None
        try:
            ready = plan()
            if ready is not None:
                embeddings.prepare(
                    ready.vector, ready.groups, all_or_nothing=ready.all_or_nothing, max_bytes=ready.max_bytes,
                )
        except StoresNotOpenedError as exc:
            assert exc.__cause__ is not None
            raise exc.__cause__  # noqa: B904 -- 저장소를 여는 오류를 그대로 올린다.
        except (PackForbiddenError, PackNotFoundError, ValueError, VersionWriteError):
            pass  # 쓰기 함수가 거부할 요청이다. 임베딩하지 않는다.
        except Exception as exc:  # noqa: BLE001 -- 계획은 추측이다. 쓰기 함수가 같은 오류를 낸다.
            embeddings.note_reason(embeddings.PREPARE_FAILED)
            with suppress(Exception):  # 기록 실패도 쓰기를 거부하지 않는다.
                logger.warning("write embeddings not prepared: %s error_type=%s", label, type(exc).__name__)
        with lock(), embeddings.under_lock():
            if ready is not None:
                ready.generation.check()
            token = _node_plan.set(ready if isinstance(ready, NodeUpdatePlan) else None)
            try:
                yield
            finally:
                _node_plan.reset(token)


def writable_pack(sql: Any, principal: Any, requested: str | None) -> str | None:
    """이 요청이 쓸 팩. 기본 팩이 아직 없으면 만들지 않고 ``None``이다. 쓸 수 없는 팩이면 예외다."""
    pack_id = requested or find_default_pack(sql, principal.user_id)
    if pack_id is None:
        # 새 팩의 id가 글에 들어가므로 미리 만들 수 없다. 사용자마다 한 번이다.
        embeddings.note_reason(embeddings.NO_DEFAULT_PACK)
        return None
    assert_writable(sql, principal, pack_id)
    return pack_id


def planned_node(
    graph: Any, principal: Any, pack_id: str, node: Mapping[str, Any], *, origin: str = "client", replaces: bool = False,
    docs: Any = None, vector: Any = None, check_vector_hold: bool = True, stored_digest: str | None = None,
) -> tuple[str, str | None]:
    """``OntologyBuilder.add_node``가 이 노드로 임베딩할 글과 그래프가 저장할 지문이다.

    ``origin``은 ``add_node``에 넘길 값이다. ``replaces``는 저장된 행을 읽고 바꾸는 쓰기다. 저장된 내용과 달라도
    거부되지 않는다.

    같은 팩의 원문이 벡터를 가진 id의 글은 빈 글이다. 적재기가 원문 삭제에 대비할 때는 글을 낸다(#1165).

    적재기는 노드마다 읽지 않는다. 저장된 행을 묶음으로 읽고, 견줄 지문이 있으면 ``stored_digest``로 넘긴다(#1412).

    빈 글은 임베딩하지 않는다. 지문은 같은 요청의 노드끼리 견줄 때 쓴다. 구하지 못하면 ``None``이다. 쓰기가 거부할 노드면 같은 형의 예외(``ValueError``, ``NodeIdentityConflict``)를 낸다.
    """
    from opencrab.common.graph_identity import NodeIdentityConflict, prepare_node
    from opencrab.common.json_walk import reject_nul
    from opencrab.ontology.bm25 import _node_text
    from opencrab.ontology.builder import (
        VECTOR_OF_SOURCE,
        node_write_conflict,
        refuse_absent_promoted,
        validate_node_input,
        vector_hold,
    )
    from opencrab.versions.owned import reject_reserved

    reject_nul("properties", node.get("properties"), graph, docs, vector)
    space, node_type, node_id = node["space"], node["node_type"], node["node_id"]
    reject_reserved(node_id)
    props = validate_node_input(
        node.get("properties"), space=space, node_type=node_type,
        principal=principal, pack_id=pack_id, origin=origin,
    )
    if origin == "client":
        refuse_absent_promoted(graph, node_type, node_id, props, pack_id)
    if not replaces and (conflict := node_write_conflict(graph, node_type, node_id, props, space)):
        raise conflict
    form = getattr(graph, "stored_form", None)
    stored = form(props) if form else props
    try:
        digest = prepare_node(node_type, node_id, stored, space)[3]
    except ValueError:
        digest = None
    if stored_digest is not None and stored_digest != digest:
        raise NodeIdentityConflict(node_id)
    text = _node_text({"node_id": node_id, "node_type": node_type, "properties": props})
    held = check_vector_hold and vector_hold(docs, node_id, pack_id) == VECTOR_OF_SOURCE
    return text if text.strip() and not held else "", digest


def node_texts(
    graph: Any, principal: Any, pack_id: str, nodes: Iterable[Mapping[str, Any]], *, docs: Any, vector: Any,
) -> Iterator[list[str]]:
    """노드마다 임베딩할 글을 하나씩 낸다. 쓰기가 거부할 노드는 건너뛴다."""
    from opencrab.common.graph_identity import NodeIdentityConflict
    from opencrab.pack.write_gate import CONFLICT_FOREIGN, node_identity_conflict

    for node in nodes:
        try:
            text, _ = planned_node(graph, principal, pack_id, node, docs=docs, vector=vector)
        except (ValueError, NodeIdentityConflict):
            continue
        if text and node_identity_conflict(
            graph, docs, vector, space=node["space"], node_type=node["node_type"],
            node_id=node["node_id"], pack_id=pack_id,
        ) != CONFLICT_FOREIGN:
            yield [text]


def anchor_texts(
    graph: Any, principal: Any, pack_id: str, properties: Mapping[str, Any], *, docs: Any, vector: Any,
) -> Iterator[list[str]]:
    """팩의 앵커 노드로 임베딩할 글."""
    return node_texts(graph, principal, pack_id, [{
        "space": "resource", "node_type": "Dataset", "node_id": anchor_node_id(pack_id), "properties": properties,
    }], docs=docs, vector=vector)


def plan_nodes(
    *, graph: Any, docs: Any, vector: Any, sql: Any, principal: Any, pack_id: str | None,
    nodes: Iterable[Mapping[str, Any]],
) -> WritePlan | None:
    """노드 쓰기의 계획."""
    target = writable_pack(sql, principal, pack_id)
    if target is None:
        return None
    groups = node_texts(graph, principal, target, nodes, docs=docs, vector=vector)
    return WritePlan(vector, groups, read_generation(sql, target))


def plan_node_update(
    builder: Any, *, vector: Any, sql: Any, node_id: str,
    set: dict[str, Any] | None = None, unset: list[str] | None = None,
) -> NodeUpdatePlan:
    """노드를 읽고 새 글을 준비한다. 첫 읽기가 실패하면 쓰기 입구가 그 오류를 알린다."""
    try:
        change = builder.node_property_change(node_id, set, unset)
        text = "" if change.source else change.text()
        return NodeUpdatePlan(vector, [[text]] if text.strip() else [], read_generation(sql, change.pack_id),
                              digest=change.digest, source=change.source)
    except Exception as exc:
        return NodeUpdatePlan(vector, refusal=exc)


def plan_claim_status(builder: Any, *, vector: Any, sql: Any, node_id: str, status: str) -> WritePlan:
    """주장의 상태를 바꾸는 쓰기의 계획(#1090)."""
    from opencrab.ontology.builder import vector_hold

    change = builder.claim_status_change(node_id, status)
    text = "" if vector_hold(builder._docs, node_id, change.pack_id) else change.text()
    return WritePlan(vector, [[text]] if text.strip() else [], read_generation(sql, change.pack_id))


def plan_source(
    *, graph: Any, docs: Any, vector: Any, sql: Any, principal: Any, pack_id: str | None,
    text: str, source_id: str, metadata: Mapping[str, Any] | None, anchor_builder: Any = None,
) -> WritePlan | None:
    """원문 쓰기의 계획. 쓰기가 임베딩하기 전에 거부하는 요청은 임베딩하지 않는다.

    ``anchor_builder``는 같은 요청이 잃은 앵커를 먼저 복구할 때(CLI ``ingest``) 그 앵커를 쓰는 객체다.
    """
    from opencrab.pack.lifecycle import lost_anchor_texts
    from opencrab.pack.source_writer import check_source

    target = writable_pack(sql, principal, pack_id)
    if target is None:
        return None

    def groups() -> Iterator[list[str]]:
        # 앵커는 원문이 거부돼도 복구된다. 그래서 원문의 검사보다 먼저 낸다.
        if anchor_builder:
            yield from lost_anchor_texts(sql, anchor_builder, target)
        check_source(
            docs, vector, graph=graph, text=text, source_id=source_id, metadata=metadata, principal=principal, pack_id=target,
        )
        yield [text]

    return WritePlan(vector, groups(), read_generation(sql, target))
