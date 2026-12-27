"""``packs backfill-pack-id``의 계획과 단일 SQLite 파일의 적용(#686).

이 명령은 그래프의 ``pack_id``만 채운다. 단일 파일에서는 계획, 확인, 쓰기와 팩의 시각이 트랜잭션 하나다.
단일 파일의 보통 쓰기가 지키는 것을 이 쓰기도 지킨다. 바뀌는 행의 팩은 쓰기를 받는 팩이어야 하고, 판본이
소유한 행은 건너뛰며(#808 계약 10절), 엣지와 끝점의 소유가 갈리는 새 엣지를 만들지 않는다(#148).
팩을 받을 노드의 문서, 원문이나 벡터가 다른 팩의 것이거나 소유 팩이 없으면 쓰지 않는다. 그래프만 팩을 얻으면
진단이 실패로 바뀌고 그 팩을 지울 수 없게 되기 때문이다.
"""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from opencrab.ontology import pack_provenance
from opencrab.pack import audit
from opencrab.versions.owned import owned_content_ids, owned_node_ids

# 그래프가 팩을 얻은 뒤에 진단이 실패로 볼 소유의 어긋남.
OWNER_CHECKS = ("document_owner_differs", "source_owner_differs", "vector_owner_differs")


def read_plan(source: str | Path | sqlite3.Connection, assume_pack_id: str | None) -> dict[str, Any]:
    """추론 수와 고정한 계획. 둘을 한 스냅숏에서 읽는다."""
    with pack_provenance.graph_reader(source) as cursor:
        conn = cursor.connection
        return {
            **pack_provenance._backfill_pack_ids_unlocked(conn, assume_pack_id=assume_pack_id),
            **pack_provenance.inspect_pack_ids(conn, assume_pack_id=assume_pack_id),
        }


def touches_import(registry: Path, records: tuple[dict[str, Any], ...]) -> bool:
    """다섯 파일의 쓰기 잠금 안에서 바뀔 행의 대상 팩만 확인한다."""
    from opencrab.pack.ownership import PACK_STATUS_CREATING, PACK_STATUS_PARTIAL, is_import_tag

    targets = {r["proposed_pack_id"] for r in records if any(r["allowed_properties_delta"].values())}
    if not targets:
        return False
    try:
        registry.stat()
    except FileNotFoundError:
        return False  # 등록부가 없는 옛 배치에는 불러오기 예약도 없다.
    with pack_provenance.graph_reader(registry) as cursor:
        columns = {r[1] for r in cursor.execute("PRAGMA table_info(packs)")}
        if not {"status", "forked_from"} <= columns:
            return False
        for pack in targets:
            row = cursor.execute("SELECT status, forked_from FROM packs WHERE pack_id=?", (pack,)).fetchone()
            if row and row[0] in (PACK_STATUS_CREATING, PACK_STATUS_PARTIAL) and is_import_tag(row[1]):
                return True
    return False


@dataclass(frozen=True)
class SinglePlan:
    """단일 파일의 계획. ``summary``는 명령의 출력이고 나머지는 적용에 쓴다."""

    summary: dict[str, Any]
    changes: list[dict[str, Any]]  # 실제로 바뀌는 행. 판본 소유 행은 없다
    incarnations: dict[str, str]  # 바뀌는 행의 팩 가운데 쓰기를 받는 팩의 세대
    gained: set[str]  # 새 행을 받는 팩. 옛 별칭만 지우는 팩은 없다

    @property
    def refused(self) -> bool:
        return any(self.summary[name] for name in ("refused_packs", "new_cross_pack_edges", "owner_conflicts"))


def _gains(record: dict[str, Any]) -> bool:
    return "pack_id" in record["allowed_properties_delta"]["set"]


def _changes(conn: sqlite3.Connection, records: tuple[dict[str, Any], ...]) -> tuple[list[dict[str, Any]], int]:
    """바뀌는 행과, 판본이 소유해서 건너뛴 행의 수."""
    changed = [r for r in records if any(r["allowed_properties_delta"].values())]
    nodes = owned_node_ids(conn, [r["node_id"] for r in changed if r["kind"] == "node"])
    # 엣지는 개정본에서 나가는 것만 판본 소유다.
    contents = owned_content_ids(conn, [r["from_id"] for r in changed if r["kind"] == "edge"])
    kept = [r for r in changed if (r["node_id"] not in nodes if r["kind"] == "node" else r["from_id"] not in contents)]
    return kept, len(changed) - len(kept)


def _pack_states(conn: sqlite3.Connection, packs: set[str]) -> tuple[dict[str, str], list[dict[str, str]]]:
    """쓰기를 받는 팩의 세대와, 받지 못하는 팩의 이유."""
    from opencrab.pack.ownership import PACK_STATUS_READY

    rows = {row[0]: tuple(row)[1:] for row in conn.execute(
        "SELECT p.pack_id, p.status, p.incarnation, EXISTS (SELECT 1 FROM main.pack_delete_operations AS o "
        "WHERE o.pack_id = p.pack_id AND o.state = 'pending') FROM main.packs AS p")}
    incarnations, refused = {}, []
    for pack in sorted(packs):
        if pack not in rows:
            refused.append({"pack_id": pack, "reason": "not_registered"})
            continue
        status, incarnation, deleting = rows[pack]
        if status != PACK_STATUS_READY or deleting or not incarnation:
            reason = "deletion_pending" if deleting else "not_ready" if status != PACK_STATUS_READY else (
                "incarnation_missing")
            refused.append({"pack_id": pack, "reason": reason})
        else:
            incarnations[pack] = str(incarnation)
    return incarnations, refused


def _new_cross_pack_edges(records: tuple[dict[str, Any], ...]) -> list[dict[str, str]]:
    """적용하면 엣지와 끝점의 소유가 새로 갈리는 엣지. 이미 갈려 있던 엣지는 세지 않는다.

    계획의 행은 적용 뒤에 소유 팩이 있는 모든 행이다. 갈림이 새로 생기려면 엣지나 그 끝점이 팩을 새로 받아야 한다.
    """
    owners = {r["node_id"]: (r["proposed_pack_id"], _gains(r)) for r in records if r["kind"] == "node"}
    out = []
    for record in records:
        if record["kind"] != "edge":
            continue
        pack = record["proposed_pack_id"]
        for end in ("from_id", "to_id"):
            owner, gained = owners.get(record[end], (pack, False))
            if owner != pack and (gained or _gains(record)):
                out.append({"from_id": record["from_id"], "relation": record["relation"], "to_id": record["to_id"],
                            "pack_id": pack, "endpoint_id": record[end], "endpoint_pack_id": owner})
    return out


def _owner_conflicts(conn: sqlite3.Connection, changes: list[dict[str, Any]], vector_table: str) -> dict[str, Any]:
    """팩을 받을 노드 가운데 다른 저장소의 행과 소유가 어긋나게 될 것. 검사 이름마다 수와 예시 id다."""
    gained = {r["node_id"]: r["proposed_pack_id"] for r in changes if r["kind"] == "node" and _gains(r)}
    if not gained:
        return {}
    vectors, reason = audit._vectors(conn, vector_table)
    if vectors is None:
        raise RuntimeError(f"the owners of the vectors cannot be read: {reason}")
    store = audit._Store(conn, conn, conn, vectors)
    found: dict[str, Any] = {}
    for batch in audit._batches(gained):
        for node_id, state in store.states(batch).items():
            if state.graph is not None:
                state.graph = (gained[node_id], *state.graph[1:])
            judged = audit.judge(state)
            for check in OWNER_CHECKS:
                if check in judged:
                    entry = found.setdefault(check, {"count": 0, "samples": []})
                    entry["count"] += 1
                    if len(entry["samples"]) < audit.DEFAULT_LIMIT:
                        entry["samples"].append(node_id)
    return found


def plan_single(conn: sqlite3.Connection, assume_pack_id: str | None, vector_table: str) -> SinglePlan:
    """``conn``의 트랜잭션에서 계획을 만들고 거부할 것을 찾는다. 읽기만 한다."""
    plan = read_plan(conn, assume_pack_id)
    changes, skipped = _changes(conn, plan["records"])
    incarnations, refused = _pack_states(conn, {r["proposed_pack_id"] for r in changes})
    summary = {**plan, "version_owned_skipped": skipped, "refused_packs": refused,
               "new_cross_pack_edges": _new_cross_pack_edges(plan["records"]),
               "owner_conflicts": _owner_conflicts(conn, changes, vector_table)}
    return SinglePlan(summary, changes, incarnations, {r["proposed_pack_id"] for r in changes if _gains(r)})


def apply_single(settings: Any, shared: Any, assume_pack_id: str | None) -> tuple[SinglePlan, dict[str, Any]]:
    """계획을 다시 만들어 한 작업 단위에서 쓴다. 거부할 것이 있으면 아무것도 쓰지 않는다.

    ``shared``는 ``hold_single_file``이 준 공유 객체다. 호출자가 ``write.lock``을 쥔다. 예외는 쓰기 0을 뜻한다.
    커밋한 뒤에는 저장소를 닫는 실패도 올리지 않는다. 돌려주는 것은 계획과 명령의 출력이다.
    """
    from opencrab.locking import close_quietly
    from opencrab.pack.ownership import record_pack_write
    from opencrab.stores.factory import make_graph_store

    # 저장소는 작업 단위를 열기 전에 만든다.
    graph = make_graph_store(settings)
    try:
        if not graph.available:
            raise RuntimeError("the graph store is not available")
        receipt = None
        with shared.unit_of_work() as conn:
            plan = plan_single(conn, assume_pack_id, settings.vector_collection)
            if plan.changes and not plan.refused:
                shared.validate_pack_writes(plan.incarnations)
                receipt = asdict(graph.backfill_pack_provenance(plan.changes))
                for pack in sorted(plan.gained):
                    record_pack_write(None, pack, ingested=True, conn=conn)
    finally:
        close_quietly(graph, "graph store")
    return plan, {**plan.summary, "dry_run": False, "receipt": receipt}
