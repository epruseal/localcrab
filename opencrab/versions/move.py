"""판본 팩 이동의 판본 쪽 판정과 쓰기(#808 계약 11.2절, S-12 이동 해제).

``opencrab.pack.move.MoveNodes``가 이 함수들을 부른다. 선택 단위는 판본 묶음이다. 논리 대상 하나와 그 모든
판본의 모든 개정본 노드가 한 묶음이다. 판본 표가 없는 파일에서는 모든 조회가 빈 결과이므로 기존 이동 동작이
바뀌지 않는다.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from opencrab.versions import owned

PARTIAL = "version_move_partial_selection"
CROSSING = "version_move_evidence_crossing"
MISMATCH = "version_move_pack_mismatch"
UNSUPPORTED = "version_move_unsupported"
LINEAGE = "version_move_fork_lineage_conflict"
LOCATOR_NOTICE = "source locators issued before this move now return source_not_found"


@dataclass
class Closure:
    """선택 안의 판본 묶음. ``contents``는 논리 대상별 개정본 id, ``owners``는 청크 원문 id별 개정본 id다."""

    contents: dict[str, list[str]] = field(default_factory=dict)
    owners: dict[str, str] = field(default_factory=dict)
    evidence: list[tuple[str, str]] = field(default_factory=list)

    def manifest(self) -> dict[str, Any]:
        """원장(판 2)의 ``versions`` 값.

        ``contents``는 ``[논리 대상, [개정본...]]`` 쌍의 목록이다. 사용자 id를 JSON 객체 키로 쓰지 않는다.
        원장 디코더는 키가 ``bytes`` 하나인 객체를 바이트 값으로 읽기 때문이다.
        """
        return {"contents": [[t, sorted(cs)] for t, cs in sorted(self.contents.items())],
                "evidence": [list(p) for p in sorted(set(self.evidence))]}


def manifest_contents(versions: dict[str, Any]) -> dict[str, list[str]]:
    """원장 ``versions``의 ``contents`` 쌍 목록을 논리 대상별 개정본 목록으로 읽는다."""
    return {t: list(cs) for t, cs in versions["contents"]}


def links(versions: dict[str, Any]) -> list[list[str]]:
    """배치 분할이 나누지 않을 연결. 논리 대상과 개정본, 선택 안의 근거 연결이다."""
    pairs = [[t, c] for t, cs in manifest_contents(versions).items() for c in cs]
    return pairs + [list(p) for p in versions["evidence"] if p[0] != p[1]]


def _rows(conn: sqlite3.Connection, sql: str, ids: Iterable[str]) -> list[tuple]:
    values = sorted({v for v in ids if isinstance(v, str)})
    out: list[tuple] = []
    for start in range(0, len(values), 500):
        part = values[start:start + 500]
        out.extend(tuple(r) for r in conn.execute(sql.format(marks=",".join("?" * len(part))), part))
    return out


def targets_in(conn: sqlite3.Connection, ids: Iterable[str]) -> set[str]:
    if not owned.tables_present(conn):
        return set()
    return {r[0] for r in _rows(conn, "SELECT logical_id FROM main.logical_targets WHERE logical_id IN ({marks})", ids)}


def content_targets(conn: sqlite3.Connection, ids: Iterable[str]) -> dict[str, str]:
    """``ids`` 가운데 개정본 노드와 그 논리 대상."""
    if not owned.tables_present(conn):
        return {}
    return {r[0]: r[1] for r in _rows(conn, (
        "SELECT r.content_id, v.logical_id FROM main.content_revisions r "
        "JOIN main.versions v ON v.version_id = r.version_id WHERE r.content_id IN ({marks})"), ids)}


def _contents_of(conn: sqlite3.Connection, targets: Iterable[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {t: [] for t in targets}
    for logical_id, content_id in _rows(conn, (
            "SELECT v.logical_id, r.content_id FROM main.content_revisions r "
            "JOIN main.versions v ON v.version_id = r.version_id WHERE v.logical_id IN ({marks})"), out):
        out[logical_id].append(content_id)
    return {t: sorted(cs) for t, cs in out.items()}


def _chunk_owners(conn: sqlite3.Connection, contents: Iterable[str]) -> dict[str, str]:
    """개정본의 청크 원문. 본문 원문 id는 개정본 id와 같아 노드 행과 함께 모인다."""
    return {r[0]: r[1] for r in _rows(conn, (
        "SELECT source_id, content_id FROM main.content_sources "
        "WHERE content_id IN ({marks}) AND source_id <> content_id"), contents)}


def evidence_pairs(conn: sqlite3.Connection, targets: Iterable[str]) -> list[tuple[str, str]]:
    """상태의 논리 대상과 근거 원문의 논리 대상 쌍. 어느 한쪽이 ``targets``에 들면 모은다. 과거 상태를 포함한다."""
    ids = sorted(set(targets))
    if not ids or not owned.tables_present(conn):
        return []
    pairs: set[tuple[str, str]] = set()
    for column in ("sv.logical_id", "rv.logical_id"):
        pairs.update(_rows(conn, (
            "SELECT sv.logical_id, rv.logical_id FROM main.state_evidence e "
            "JOIN main.versions sv ON sv.version_id = e.version_id "
            "JOIN main.content_sources cs ON cs.source_id = e.source_id "
            "JOIN main.content_revisions r ON r.content_id = cs.content_id "
            "JOIN main.versions rv ON rv.version_id = r.version_id "
            f"WHERE {column} IN ({{marks}})"), ids))
    return sorted(pairs)


def require_whole_selection(conn: sqlite3.Connection, ids: set[str], *, explicit: bool) -> None:
    """개정본 노드를 직접 고르거나, 조건이 개정본만 고르고 그 논리 대상은 고르지 않으면 거부한다."""
    contents = content_targets(conn, ids)
    if contents and (explicit or any(target not in ids for target in contents.values())):
        raise MoveSelectionError(PARTIAL)


def expand(conn: sqlite3.Connection, ids: set[str]) -> set[str]:
    """고른 논리 대상과 개정본의 묶음 전체를 더한다."""
    targets = targets_in(conn, ids) | set(content_targets(conn, ids).values())
    out = set(ids) | targets
    for contents in _contents_of(conn, targets).values():
        out.update(contents)
    return out


def closure(conn: sqlite3.Connection, ids: set[str]) -> Closure:
    """선택 ``ids``의 판본 묶음. 근거가 선택 경계를 넘으면 거부한다(양방향, 과거 상태 포함)."""
    targets = targets_in(conn, ids)
    contents = _contents_of(conn, targets)
    if any(target not in targets for target in content_targets(conn, ids).values()):
        raise MoveSelectionError(PARTIAL)
    if any(c not in ids for cs in contents.values() for c in cs):
        raise MoveSelectionError(PARTIAL)
    evidence = evidence_pairs(conn, targets)
    if any((a in targets) != (b in targets) for a, b in evidence):
        raise MoveSelectionError(CROSSING)
    owners = _chunk_owners(conn, [c for cs in contents.values() for c in cs])
    return Closure(contents=contents, owners=owners, evidence=evidence)


def require_unchanged(conn: sqlite3.Connection, pending: set[str], plan_versions: dict[str, Any],
                      plan_owners: dict[str, str]) -> list[str]:
    """이번 배치가 쓸 노드의 묶음이 원장과 같은지 다시 본다(#807 모델 10.2절 배치 검사).

    쓰지 않는 노드는 보지 않는다. 그래서 남은 일반 노드에만 판본이 생겨도 완료된 배치의 역방향은 막히지 않는다
    (#811 10절 1번). 옮길 논리 대상 목록을 낸다.
    """
    expected = {t: cs for t, cs in manifest_contents(plan_versions).items() if t in pending}
    targets = targets_in(conn, pending)
    if targets != set(expected):
        raise MoveSelectionError(PARTIAL)
    if _contents_of(conn, targets) != {t: sorted(cs) for t, cs in expected.items()}:
        raise MoveSelectionError(PARTIAL)
    planned_contents = {c for cs in expected.values() for c in cs}
    if set(content_targets(conn, pending)) != planned_contents:
        raise MoveSelectionError(PARTIAL)
    owners = {s: c for s, c in plan_owners.items() if c in planned_contents}
    if _chunk_owners(conn, planned_contents) != owners:
        raise MoveSelectionError(PARTIAL)
    if any(a not in targets or b not in targets for a, b in evidence_pairs(conn, targets)):
        raise MoveSelectionError(CROSSING)
    return sorted(targets)


_LINEAGE_SQL = (
    # 옮길 논리 대상이 fork 사본이고, 그 원본이 도착 팩에 있거나 함께 옮겨진다.
    "SELECT 1 FROM main.logical_targets c JOIN main.logical_targets o ON o.logical_id = c.forked_from_id "
    "WHERE c.logical_id IN (SELECT value FROM json_each(:ids)) "
    "AND (o.pack_id = :dest OR o.logical_id IN (SELECT value FROM json_each(:ids))) "
    # 옮길 논리 대상이 원본이고, 그 fork 사본이 도착 팩에 있다.
    "UNION ALL SELECT 1 FROM main.logical_targets c WHERE c.pack_id = :dest "
    "AND c.forked_from_id IN (SELECT value FROM json_each(:ids)) LIMIT 1")


def require_no_fork_lineage(conn: sqlite3.Connection, targets: Iterable[str], destination: str) -> None:
    """이동 뒤 도착 팩에 원본 논리 대상 E와 ``forked_from_id = E``인 사본이 함께 있으면 거부한다(#870).

    #808 계약 11.3절의 재입력 거부는 사본이 있는 팩에서 E의 기록을 막는다. 이동이 그 상태를 만들면 원본
    대상이 자기 팩에서 새 판본을 받지 못한다. 옮길 대상이 낀 쌍만 본다. 도착 팩에 이미 있는 무관한 위반은
    검증 질의가 센다. 같은 원자료의 사본 둘은 서로 다른 id이므로 거부하지 않는다.
    """
    ids = sorted(set(targets))
    if not ids or not owned.tables_present(conn):
        return
    if conn.execute(_LINEAGE_SQL, {"ids": json.dumps(ids), "dest": destination}).fetchone() is not None:
        raise MoveSelectionError(LINEAGE)


def move_targets(conn: sqlite3.Connection, targets: list[str], source: str, target: str) -> None:
    """``logical_targets.pack_id``를 먼저 바꾼다. ``ON UPDATE CASCADE``가 ``versions.pack_id``를 따라 바꾼다."""
    moved = 0
    for start in range(0, len(targets), 500):
        part = targets[start:start + 500]
        marks = ",".join("?" * len(part))
        moved += conn.execute(
            f"UPDATE main.logical_targets SET pack_id = ? WHERE pack_id = ? AND logical_id IN ({marks})",  # noqa: S608
            [target, source, *part]).rowcount
    if moved != len(targets):
        raise MoveSelectionError(MISMATCH)


def bump_member_gen(conn: sqlite3.Connection, packs: Iterable[str]) -> None:
    """판본 행을 옮긴 배치는 원천과 대상 팩의 구성 세대를 함께 올린다(#809 계약 9.2절)."""
    names = sorted(set(packs))
    marks = ",".join("?" * len(names))
    cur = conn.execute(f"UPDATE main.packs SET member_gen = member_gen + 1 WHERE pack_id IN ({marks})",  # noqa: S608
                       names)
    if cur.rowcount != len(names):
        raise MoveSelectionError(MISMATCH)


_PACK = "json_extract({}, '$.pack_id')"


def mismatches(conn: sqlite3.Connection, targets: list[str], vector_table: str) -> dict[str, int]:
    """확정 직전 검증(#808 계약 11.2절, #807 N3). 옮긴 논리 대상마다 판본 팩과 다른 구성 행을 센다."""
    if not targets:
        return {}
    scope = "(SELECT value FROM json_each(:ids))"
    versions = f"(SELECT version_id FROM main.versions WHERE logical_id IN {scope})"
    contents = f"(SELECT content_id FROM main.content_revisions WHERE version_id IN {versions})"
    vpack = "(SELECT v.pack_id FROM main.content_revisions r JOIN main.versions v ON v.version_id = r.version_id "
    queries = {
        "target_node_pack": (
            "SELECT count(*) FROM main.logical_targets t LEFT JOIN main.graph_nodes n ON n.node_id = t.logical_id "
            f"WHERE t.logical_id IN {scope} AND (n.node_id IS NULL OR {_PACK.format('n.properties')} IS NOT t.pack_id)"),
        "version_target_pack": (
            "SELECT count(*) FROM main.versions v JOIN main.logical_targets t ON t.logical_id = v.logical_id "
            f"WHERE v.logical_id IN {scope} AND v.pack_id IS NOT t.pack_id"),
        "content_node_pack": (
            "SELECT count(*) FROM main.content_revisions r JOIN main.versions v ON v.version_id = r.version_id "
            "LEFT JOIN main.graph_nodes n ON n.node_id = r.content_id "
            f"WHERE v.logical_id IN {scope} AND (n.node_id IS NULL OR {_PACK.format('n.properties')} IS NOT v.pack_id)"),
        "content_doc_node_pack": (
            "SELECT count(*) FROM main.content_revisions r JOIN main.versions v ON v.version_id = r.version_id "
            "LEFT JOIN main.doc_nodes d ON d.node_id = r.content_id "
            f"WHERE v.logical_id IN {scope} AND (d.node_id IS NULL OR {_PACK.format('d.properties')} IS NOT v.pack_id)"),
        "target_doc_node_pack": (
            "SELECT count(*) FROM main.logical_targets t JOIN main.doc_nodes d ON d.node_id = t.logical_id "
            f"WHERE t.logical_id IN {scope} AND {_PACK.format('d.properties')} IS NOT t.pack_id"),
        "content_source_pack": (
            "SELECT count(*) FROM main.content_sources cs LEFT JOIN main.doc_sources s ON s.source_id = cs.source_id "
            f"WHERE cs.content_id IN {contents} AND (s.source_id IS NULL "
            f"OR {_PACK.format('s.metadata')} IS NOT {vpack}WHERE r.content_id = cs.content_id))"),
        "content_edge_pack": (
            "SELECT count(*) FROM main.graph_edges e LEFT JOIN main.graph_nodes n ON n.node_id = e.to_id "
            f"WHERE e.from_id IN {contents} AND (n.node_id IS NULL "
            f"OR {_PACK.format('e.properties')} IS NOT {vpack}WHERE r.content_id = e.from_id) "
            f"OR {_PACK.format('n.properties')} IS NOT {vpack}WHERE r.content_id = e.from_id))"),
        "evidence_pack": (
            "SELECT count(*) FROM main.state_evidence e JOIN main.versions sv ON sv.version_id = e.version_id "
            "JOIN main.content_sources cs ON cs.source_id = e.source_id "
            "JOIN main.content_revisions r ON r.content_id = cs.content_id "
            "JOIN main.versions rv ON rv.version_id = r.version_id "
            f"WHERE (sv.logical_id IN {scope} OR rv.logical_id IN {scope}) AND sv.pack_id IS NOT rv.pack_id"),
    }
    params = {"ids": json.dumps(sorted(targets))}
    out = {name: int(conn.execute(sql, params).fetchone()[0]) for name, sql in queries.items()}
    vector_bad = 0
    for source_id, pack in conn.execute(
            "SELECT cs.source_id, v.pack_id FROM main.content_sources cs "
            "JOIN main.content_revisions r ON r.content_id = cs.content_id "
            f"JOIN main.versions v ON v.version_id = r.version_id WHERE v.logical_id IN {scope}", params).fetchall():
        row = conn.execute(f'SELECT pack_id, metadata FROM main."{vector_table}" WHERE node_id = ?',  # noqa: S608
                           (source_id,)).fetchone()
        if row is None or row[0] != pack or json.loads(row[1] or "{}").get("pack_id") != pack:
            vector_bad += 1
    out["content_vector_pack"] = vector_bad
    return {k: v for k, v in out.items() if v}


def require_consistent(conn: sqlite3.Connection, targets: list[str], vector_table: str) -> None:
    if mismatches(conn, targets, vector_table):
        raise MoveSelectionError(MISMATCH)


def _without_pack(raw: Any) -> Any:
    obj = json.loads(raw or "{}")
    obj.pop("pack_id", None)
    return obj


def move_protected_vector(conn: sqlite3.Connection, table: str, before: dict[str, Any], after: dict[str, Any]) -> None:
    """판본 소유 원문 벡터의 partition 이동(#808 계약 11.2절의 ``move_protected_vectors``).

    ``vec0``는 트리거를 받지 않으므로 이 함수가 보호를 맡는다. 같은 트랜잭션에서 그 id의 판본 팩이 이미 새
    partition 팩인지 확인하고, 지운 행과 같은 임베딩과 문서로만 다시 넣는다. 다른 값의 재삽입은 거부한다.
    """
    node_id = before["node_id"]
    row = conn.execute(
        "SELECT v.pack_id FROM main.content_sources cs JOIN main.content_revisions r ON r.content_id = cs.content_id "
        "JOIN main.versions v ON v.version_id = r.version_id WHERE cs.source_id = ?", (node_id,)).fetchone()
    if row is None or row[0] != after["pack_id"] or after["node_id"] != node_id:
        raise MoveSelectionError(MISMATCH)
    if set(before) != set(after) or any(
            before[k] != after[k] for k in before if k not in ("pack_id", "metadata")):
        raise MoveSelectionError("version_content_immutable")
    if _without_pack(before["metadata"]) != _without_pack(after["metadata"]):
        raise MoveSelectionError("version_content_immutable")
    if json.loads(after["metadata"] or "{}").get("pack_id") != after["pack_id"]:
        raise MoveSelectionError(MISMATCH)
    stored = conn.execute(f'SELECT * FROM main."{table}" WHERE node_id = ? AND pack_id = ?',  # noqa: S608
                          (node_id, before["pack_id"])).fetchone()
    if stored is None or dict(stored) != before:
        raise MoveSelectionError("version_content_immutable")
    cur = conn.execute(f'DELETE FROM main."{table}" WHERE node_id = ? AND pack_id = ?',  # noqa: S608
                       (node_id, before["pack_id"]))
    if cur.rowcount != 1:
        raise MoveSelectionError("version_content_immutable")
    columns = list(after)
    slots = ["vec_bit(?)" if column == "embedding_bit" else "?" for column in columns]
    names = ",".join(f'"{column}"' for column in columns)
    conn.execute(f'INSERT INTO main."{table}"({names}) VALUES ({",".join(slots)})',  # noqa: S608
                 list(after.values()))


class MoveSelectionError(RuntimeError):
    """판본 팩 이동의 거부. 문장은 #808 계약 14절의 오류 이름이다."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error
