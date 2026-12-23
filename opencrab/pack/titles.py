"""등록된 팩의 제목과 설명을 바꾼다(#1119). ``opencrab packs set-title``의 본체다.

등록부 행과 앵커 노드(``dataset:<팩 id>``)의 두 값을 함께 바꾼다. 앵커의 다른 속성은 그대로 둔다. 앵커의 글은
임베딩하므로 ``write.lock``을 잡기 전에 임베딩한다.

단일 SQLite와 PostgreSQL은 둘을 한 트랜잭션에 쓴다. 다섯 파일은 앵커를 먼저 쓴다. 중간에 끊기면 같은 명령을 다시
실행한다. 앵커의 값이 이미 같아도 다시 쓰므로, 쓰다 만 문서와 벡터도 맞춰진다.
"""

from __future__ import annotations

import contextlib
from typing import Any

from opencrab.auth import Principal, principal_scope
from opencrab.locking import write_lock
from opencrab.ontology.builder import OntologyBuilder, load_write_failures
from opencrab.pack import ownership
from opencrab.pack.prepared_write import (
    PackReplacedError,
    WritePlan,
    planned_node,
    prepared_write,
    read_generation,
)
from opencrab.stores._pg_uow import common_pg_uow
from opencrab.stores._single_file import is_single_file
from opencrab.versions.admin import AdminError

SCHEMA = "localcrab.pack-title/v1"
TITLE_LIMIT = 512  # PostgreSQL의 ``packs.title`` 열 길이


def set_title(
    stores: Any, principal: Principal, pack_id: str, *, title: str | None, description: str | None,
    data_dir: str, apply: bool,
) -> dict[str, Any]:
    """확인하고, ``apply``이면 바꾼다. 거부는 ``AdminError``다. ``None``인 값은 바꾸지 않는다."""
    changes = _changes(title, description)
    if not apply:
        return _report(pack_id, _registry(stores, principal, pack_id), _anchor(stores.graph, pack_id), changes, False)

    def plan() -> WritePlan | None:
        try:
            _registry(stores, principal, pack_id)
            node = _new_anchor(_anchor(stores.graph, pack_id), pack_id, changes)
        except AdminError:
            return None  # 잠금 안의 확인이 같은 이유로 거부한다.
        text = "" if node is None else planned_node(
            stores.graph, principal, pack_id, node, origin="server", replaces=True)[0]
        return WritePlan(stores.vector, [[text]] if text else [], read_generation(stores.sql, pack_id))

    try:
        with principal_scope(principal), prepared_write(
            "packs set-title", plan, lambda: write_lock(data_dir, purpose="packs set-title"),
        ):
            row, anchor = _registry(stores, principal, pack_id), _anchor(stores.graph, pack_id)
            _write(stores, principal, pack_id, _new_anchor(anchor, pack_id, changes), changes)
            return _report(pack_id, row, anchor, changes, True)
    except (ownership.PackNotFoundError, ownership.PackForbiddenError) as exc:
        raise _not_found() from exc
    except PackReplacedError as exc:
        raise AdminError("changed", "the pack was made again during the command; run it again") from exc


def _changes(title: str | None, description: str | None) -> dict[str, str]:
    given = {"title": title, "description": description}
    changes = {key: value.encode("utf-8", errors="replace").decode("utf-8").strip()
               for key, value in given.items() if value is not None}
    if not changes:
        raise AdminError("nothing_to_change", "give --title, --description or both")
    if changes.get("title") == "":
        raise AdminError("empty_title", "the title must have a character that is not a space")
    if len(changes.get("title", "")) > TITLE_LIMIT:
        raise AdminError("title_too_long", f"the registry holds titles of {TITLE_LIMIT} characters or fewer")
    return changes


def _registry(stores: Any, principal: Principal, pack_id: str) -> dict[str, Any]:
    if not stores.sql.available:
        raise AdminError("store_unavailable", "the pack registry is not available")
    try:
        return ownership.assert_writable(stores.sql, principal, pack_id)
    except (ownership.PackNotFoundError, ownership.PackForbiddenError) as exc:
        raise _not_found() from exc


def _not_found() -> AdminError:
    return AdminError("pack_not_found", "the local user owns no ready pack with this id")


def _anchor(graph: Any, pack_id: str) -> dict[str, Any] | None:
    """이 팩의 앵커 속성. 없거나 그 id의 노드가 다른 팩의 것이면 ``None``이다."""
    node_id = ownership.anchor_node_id(pack_id)
    node_type = graph.lookup_node_type(node_id)
    props = None if node_type is None else graph.get_node(node_type, node_id)
    if props is None or props.get("pack_id") != pack_id:
        return None
    if (node_type, props.get("space")) != ("Dataset", "resource"):
        raise AdminError("anchor_shape", "the anchor of the pack is not a Dataset node of the resource space")
    # 그래프 저장소가 더한 키다. 문서에는 없으므로 앵커를 다시 쓸 때 넘기지 않는다.
    return {key: value for key, value in props.items() if key not in ("id", "space")}


def _new_anchor(anchor: dict[str, Any] | None, pack_id: str, changes: dict[str, str]) -> dict[str, Any] | None:
    return None if anchor is None else {
        "space": "resource", "node_type": "Dataset", "node_id": ownership.anchor_node_id(pack_id),
        "properties": {**anchor, **changes},
    }


def _write(
    stores: Any, principal: Principal, pack_id: str, node: dict[str, Any] | None, changes: dict[str, str],
) -> None:
    vectors = None
    if node is not None:
        text = planned_node(stores.graph, principal, pack_id, node, origin="server", replaces=True)[0]
        try:
            # 준비해 둔 임베딩을 쓴다. 준비가 실패했으면 첫 저장소에 쓰기 전에 여기서 끝난다.
            vectors = stores.vector.prepare_upsert_vectors([text])
        except Exception as exc:  # noqa: BLE001 -- 임베딩 백엔드의 문장에는 주소와 경로가 있다.
            raise AdminError("embedding_failed", f"nothing was written: {type(exc).__name__}") from exc
    members = (stores.graph, stores.doc, stores.sql, stores.vector)
    pg_uow = common_pg_uow(*members)
    shared = stores.sql.shared_file if is_single_file(*members) else None
    unit: contextlib.AbstractContextManager[Any] = contextlib.nullcontext()
    if pg_uow is not None:
        unit = pg_uow.unit_of_work()
    elif shared is not None:
        from opencrab.stores.sql_store import shared_write_unit

        unit = shared_write_unit(stores.sql)
    with unit:
        incarnation = None
        if pg_uow is not None:
            pg_uow.lock_pack(pack_id, graph=stores.graph)
        elif shared is not None:
            incarnation = shared.pack_incarnation(pack_id)
            if incarnation is not None:
                shared.validate_pack_writes({pack_id: incarnation})
                shared._uow.requested_pack = pack_id
        if node is not None:
            atomic = pg_uow is not None or shared is not None
            receipt = OntologyBuilder(stores.graph, stores.doc, stores.sql, vec=stores.vector).add_node(
                **node, pack_id=pack_id, origin="server", pack_anchor=True, _allow_ready_anchor=True,
                _expected_current_digest=stores.graph.get_node_digest(node["node_id"], node_type="Dataset"),
                _expected_pack_incarnation=incarnation,
                _atomic_inner=atomic, _precomputed_vector=vectors if atomic else None,
            )
            failed = [store for store, _status in load_write_failures(receipt, "node")]
            if failed:
                state = "nothing was written" if atomic else "the registry was not changed; run the command again"
                raise AdminError("anchor_not_written", f"{state}: {', '.join(failed)}")
        ownership.set_pack_texts(stores.sql, principal, pack_id, changes)


def _report(
    pack_id: str, row: dict[str, Any], anchor: dict[str, Any] | None, changes: dict[str, str], applied: bool,
) -> dict[str, Any]:
    def both(values: dict[str, Any]) -> dict[str, Any]:
        before = {key: values.get(key) for key in ("title", "description")}
        return {"before": before, "after": {**before, **changes}}

    out = {"schema": SCHEMA, "mode": "apply" if applied else "plan", "pack_id": pack_id, "registry": both(row),
           "anchor": None if anchor is None else both(anchor), "applied": applied}
    if anchor is None:
        out["note"] = "the pack has no anchor node; packs repair-anchors makes one from the registry"
    return out
