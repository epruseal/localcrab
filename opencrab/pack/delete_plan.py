"""팩 삭제의 계획과 적용(#178), 등록 행이 없는 팩 id의 회수(#179).

``opencrab packs delete``의 본체다. 단일 SQLite 배치만 받는다. 지우는 일은 ``load.delete_pack``과
``load.delete_unregistered_pack``이 한다. 이 모듈은 무엇이 없어지는지 읽고, 승인한 계획만 실행되게 한다.

- 계획(``plan``)은 읽기만 한다. 지울 행의 수, 함께 없어질 다른 팩의 엣지, 이 팩을 fork한 팩의 수와 적용을 막는
  상태를 낸다. 지문은 지울 행의 내용까지 담는다.
- 적용(``apply``)은 백업 세트를 만들거나 이미 만든 세트를 확인한 뒤 지운다. 삭제 트랜잭션이 첫 행을 지우기 앞에서 같은 지문을 다시 만들어
  비교하고, 확정하기 앞에서 그 id의 행이 남았는지 본다. 어긋나면 전부 되돌린다.

결과와 로그에는 id, 건수, 고정된 이유와 예외의 형 이름만 싣는다. 로그에는 팩 id도 싣지 않는다.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import sqlite3
import time
import uuid
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from opencrab.auth import Principal, principal_scope
from opencrab.pack import audit, delete_rows, load, ownership, repair
from opencrab.pack.delete_journal import (
    DeletePackJournalConflict,
    DeletePackJournalPending,
    journal_path,
)
from opencrab.pack.write_gate import authorize_delete
from opencrab.stores._graph_common import pack_tag_where
from opencrab.stores._sql_dialect import SQLITE
from opencrab.versions import admin
from opencrab.versions.admin import AdminError
from opencrab.versions.owned import pack_version_rows

logger = logging.getLogger(__name__)

SCHEMA = "localcrab.pack-delete/v1"
SAMPLES = 20
REGISTER_INSTEAD = "opencrab packs register PACK_ID"


@dataclass(frozen=True)
class _Survey:
    """한 스냅숏에서 본 지울 범위. 계획과 삭제 트랜잭션이 같은 함수로 만든다."""

    deletes: dict[str, Any]
    other_edges: list[dict[str, Any]]
    forks: int
    blocked: list[dict[str, Any]]
    digest: str
    scope: dict[str, list] | None = None
    content: str | None = None  # 지울 내용의 행만의 지문. 백업 세트의 같은 행과 대조한다.
    registered: str | None = None  # 함께 지울 등록부의 행과 원문의 무결성 기록의 지문. 쓰임은 ``content``와 같다.


@dataclass(frozen=True)
class Plan:
    pack_id: str
    principal: Principal
    unregistered: bool
    accept_untagged: bool
    delegated: bool
    pack: dict[str, Any] | None
    survey: _Survey

    @property
    def sha256(self) -> str:
        return self.survey.digest

    def public(self) -> dict[str, Any]:
        out = {"schema": SCHEMA, "mode": "plan", "pack_id": self.pack_id, "registered": not self.unregistered,
               "on_behalf_of_owner": self.delegated, "pack": self.pack, "deletes": self.survey.deletes,
               "other_packs_edges": self.survey.other_edges, "forks": self.survey.forks,
               "blocked": self.survey.blocked, "plan_sha256": self.sha256}
        if self.unregistered:
            # 등록이 빠진 정상 내용일 수도 있다. 지울지 등록할지는 운영자가 정한다.
            out["register_instead"] = REGISTER_INSTEAD
        return out


# ---------------------------------------------------------------------------
# 읽기
# ---------------------------------------------------------------------------


class _RowDigests:
    """행의 지문을 모은다. 표를 읽는 순서는 결과를 바꾸지 않는다."""

    def __init__(self) -> None:
        self.rows: list[bytes] = []

    def add(self, kind: str, row: Iterable[Any]) -> None:
        self.rows.append(hashlib.sha256(repr((kind, *row)).encode("utf-8", "surrogatepass")).digest())

    def hexdigest(self) -> str:
        return hashlib.sha256(b"".join(sorted(self.rows))).hexdigest()


def _tag(column: str) -> str:
    """행의 ``pack_id``가 문자열이면 그 값, 아니면 NULL. 이관이 등록한 옛 id는 어떤 글자로도 시작할 수 있다."""
    return (f"(CASE WHEN json_valid({column}) AND json_type({column}, '$.pack_id') = 'text' "
            f"THEN nullif(json_extract({column}, '$.pack_id'), '') END)")


def _scope(conn: sqlite3.Connection, table: str, pack_id: str, rows: delete_rows.DeleteRows, *,
           unregistered: bool) -> dict[str, list]:
    """삭제가 쓰는 범위 함수를 저장소 객체 없이 부른다. SELECT만 한다."""
    reader = SimpleNamespace(_dialect=SQLITE, _table=lambda name: name,
                             _fetch_all=lambda sql, params: conn.execute(sql, params).fetchall())
    return load._single_file_delete_scope(conn, pack_id, reader, reader, SimpleNamespace(_table=table), rows, atomic=True,
                                          unregistered=unregistered)


def _content(conn: sqlite3.Connection, table: str, pack_id: str, scope: dict[str, list]) -> Iterator[tuple[str, tuple]]:
    """지울 내용의 행을 키로 읽어 (종류, 행)으로 낸다. 노드, 엣지, 문서와 원문의 끝 열은 소유 팩이다."""
    owner_of = {column: _tag(column) for column in ("properties", "metadata")}
    nodes = [(kind, node_id) for kind, node_id, _space in scope["nodes"]]
    for kind, sql, keys in (
        ("node", f"SELECT *, {owner_of['properties']} FROM main.graph_nodes "  # noqa: S608
                 "WHERE node_type = ? AND node_id = ?", nodes),
        ("edge", f"SELECT *, {owner_of['properties']} FROM main.graph_edges "  # noqa: S608
                 "WHERE from_id = ? AND relation = ? AND to_id = ?", scope["edges"]),
        ("document", f"SELECT *, {owner_of['properties']} FROM main.doc_nodes "  # noqa: S608
                     "WHERE space = ? AND node_id = ?", [*scope["doc_twins"], *scope["doc_extras"]]),
        ("source", f"SELECT *, {owner_of['metadata']} FROM main.doc_sources WHERE source_id = ?",  # noqa: S608
         scope["sources"]),
        ("vector", f'SELECT document, metadata, embedding, pack_id FROM main."{table}" WHERE node_id = ?',  # noqa: S608
         scope["vectors"]),
    ):
        for key in keys:
            yield kind, (*key, *(conn.execute(sql, key).fetchone() or ()))
    for name, rows in pack_version_rows(conn, pack_id):
        yield from ((name, tuple(row)) for row in rows)


def _survey(conn: sqlite3.Connection, table: str, pack_id: str, scope: dict[str, list], rows: delete_rows.DeleteRows, *,
            unregistered: bool, accept_untagged: bool) -> _Survey:
    """지울 행을 모두 읽어 건수, 막는 상태와 지문을 만든다."""
    digests = _RowDigests()
    edges: Counter[str | None] = Counter()
    shared: set[str] = set()  # 다른 팩의 행이 있거나, 지운 뒤에도 행이 남는 id
    untagged = 0
    nodes = [(kind, node_id) for kind, node_id, _space in scope["nodes"]]
    documents = [*scope["doc_twins"], *scope["doc_extras"]]
    versions = {name: 0 for name, _rows in pack_version_rows(conn, pack_id)}
    for kind, row in _content(conn, table, pack_id, scope):
        digests.add(kind, row)
        owner = row[-1]
        if kind == "edge" and owner != pack_id:
            edges[owner] += 1
        elif kind == "document" and owner not in (pack_id, None):
            shared.add(row[1])
        elif kind == "source":
            untagged += owner != pack_id
        elif kind in versions:
            versions[kind] += 1
    registry = load._atomic_delete_registry_keys(conn, scope)

    shared |= _left_behind(conn, table, nodes, documents, scope)
    found: dict[str, tuple[int, list[str]]] = {
        "shared_ids": (len(shared), sorted(shared)[:SAMPLES]),
        "source_without_pack_id": (0 if accept_untagged else untagged, []),
        "unmatched_tag": (_unmatched(conn, pack_id, nodes, documents, scope, rows), []),
    }
    if unregistered:
        packs = {row[0] for row in conn.execute("SELECT pack_id FROM main.packs WHERE pack_id <> ?", (pack_id,))}
        found["registered_rows_affected"] = (sum(n for owner, n in edges.items() if owner in packs), [])
    blocked = [{"reason": reason, "count": count} | ({"samples": samples} if samples else {})
               for reason, (count, samples) in found.items() if count]
    forks = sorted(tuple(row) for row in conn.execute(
        "SELECT pack_id, incarnation, status FROM main.packs WHERE forked_from = ?", (pack_id,)))
    # 등록부 밖 id의 임시 등록 행은 삭제 트랜잭션에만 있다. 지문에 넣지 않는다.
    row = None if unregistered else tuple(conn.execute("SELECT * FROM main.packs WHERE pack_id = ?", (pack_id,)).fetchone())
    content, registered = digests.hexdigest(), _registered(conn, pack_id, scope, registry, unregistered=unregistered)
    digest = repair._digest([SCHEMA, pack_id, unregistered, row, forks, blocked, registry, content, registered])
    return _Survey(
        deletes={"nodes": len(nodes), "edges": len(scope["edges"]), "node_documents": len(documents),
                 "sources": len(scope["sources"]), "vectors": len(scope["vectors"]),
                 "registry_nodes": len(registry["nodes"]), "registry_edges": len(registry["edges"]),
                 "version_rows": versions},
        other_edges=[{"pack_id": owner, "count": edges[owner]} for owner in sorted(edges, key=lambda o: o or "")],
        forks=len(forks), blocked=blocked, digest=digest, scope=scope, content=content, registered=registered)


def _left_behind(conn: sqlite3.Connection, table: str, nodes: list[tuple], documents: list[tuple],
                 scope: dict[str, list]) -> set[str]:
    """지울 행의 id 가운데, 지운 뒤에도 그래프, 문서, 원문이나 벡터에 행이 남는 것.

    온전한 저장소에서는 한 id의 행이 모두 한 팩의 것이라 비어 있다. 남는 행은 다른 팩의 것이고, 이 팩의 행을
    지우면 그 행이 짝을 잃는다.
    """
    sources, vectors = {key[0] for key in scope["sources"]}, {key[0] for key in scope["vectors"]}
    ids = sorted({node_id for _, node_id in nodes} | {node_id for _, node_id in documents} | sources | vectors)
    spaces = audit._spaces(conn, "doc_nodes")
    gone_nodes, gone_documents, gone_sources = set(nodes), set(documents), {(key, key) for key in sources}
    left: set[str] = set()
    for batch in audit._batches(ids):
        chosen = json.dumps(batch)
        for sql, args, gone in (
            ("SELECT node_type, node_id FROM json_each(?) AS id CROSS JOIN main.graph_nodes ON node_id = id.value",
             (chosen,), gone_nodes),
            ("SELECT space, node_id FROM json_each(?) AS id CROSS JOIN json_each(?) AS s CROSS JOIN main.doc_nodes "
             "ON space = s.value AND node_id = id.value", (chosen, spaces), gone_documents),
            ("SELECT source_id, source_id FROM json_each(?) AS id CROSS JOIN main.doc_sources ON source_id = id.value",
             (chosen,), gone_sources),
        ):
            left.update(row[1] for row in conn.execute(sql, args) if tuple(row) not in gone)
    # 지울 벡터는 설정한 표의 이 팩 것뿐이다. 다른 표의 행은 모두 남는다.
    others = [name for name, columns in load._other_vector_collections(conn, table) if "node_id" in columns]
    for name, gone in ((f'"{table}"', vectors), *((name, set()) for name in others)):
        left.update(node_id for node_id in ids if node_id not in gone and conn.execute(
            f"SELECT 1 FROM main.{name} WHERE node_id = ?", (node_id,)).fetchone())  # noqa: S608
    return left


def _unmatched(conn: sqlite3.Connection, pack_id: str, nodes: list[tuple], documents: list[tuple],
               scope: dict[str, list], rows: delete_rows.DeleteRows, *, by_source: bool = False) -> int:
    """읽기는 이 팩의 것으로 보지만 삭제의 술어가 고르지 않는 행의 수. 숫자로 저장된 태그가 그렇다.

    ``by_source``면 팩 태그가 없고 ``source``가 이 팩으로 읽히는 원문도 센다. 문서 저장소의 ``has_pack_rows``와 같다.
    """
    count = 0
    for name, column, keys, gone in (
        ("graph_nodes", "properties", "node_type, node_id", nodes),
        ("graph_edges", "properties", "from_id, relation, to_id", scope["edges"]),
        ("doc_nodes", "properties", "space, node_id", documents),
        ("doc_sources", "metadata", "source_id", scope["sources"]),
    ):
        where, params = pack_tag_where(SQLITE, column, pack_id, safe=True)
        if by_source and name == "doc_sources":
            where = (f"({where}) OR ({SQLITE.json_get_safe(column, 'source')} = :pack_tag "
                     f"AND {SQLITE.json_truthy_text(column, 'pack_id')} IS NULL)")
        chosen = set(map(tuple, gone))
        count += sum(tuple(row) not in chosen for row in conn.execute(
            f"SELECT {keys} FROM {rows.table(name)} WHERE {where}", params | rows.params))  # noqa: S608
    return count


# ---------------------------------------------------------------------------
# 계획
# ---------------------------------------------------------------------------


@admin.readable_store()
def plan(settings: Any, principal: Principal, pack_id: str, *, unregistered: bool = False,
         accept_untagged: bool = False, as_user: str | None = None) -> Plan:
    """지울 범위와 막는 상태를 읽는다. ``principal``은 명령을 실행한 로컬 사용자다."""
    table = settings.vector_collection
    with admin.bound_store(settings) as (path, _ident), contextlib.closing(
            admin.connect_read(path, immutable=False)) as conn:
        conn.execute("BEGIN")
        audit._Store(conn, conn, conn, None)  # 옛 열 구성은 unsupported_layout이다.
        if as_user is not None:
            if conn.execute("SELECT 1 FROM main.users WHERE user_id = ?", (as_user,)).fetchone() is None:
                raise AdminError("user_not_found", "--as names no user")
            principal = Principal(user_id=as_user, is_local=False, disabled=False)
        pack = None
        if unregistered:
            if conn.execute("SELECT 1 FROM main.packs WHERE pack_id = ?", (pack_id,)).fetchone() is not None:
                raise AdminError("registered", "the pack id has a registry row; delete it without --unregistered")
        else:
            row = _authorize(conn, principal, pack_id)
            pack = {"status": row["status"], "visibility": row["visibility"], "is_default": bool(row["is_default"]),
                    "is_fork": ownership.fork_source(row) is not None}
        early = _unfinished_deletion(conn, path, pack_id)
        try:
            rows = delete_rows.find(conn, pack_id)
            scope = _scope(conn, table, pack_id, rows, unregistered=unregistered)
            load._refuse_other_vector_collections(conn, table, pack_id)
            survey = _survey(conn, table, pack_id, scope, rows, unregistered=unregistered,
                             accept_untagged=accept_untagged)
        except RuntimeError as exc:  # 삭제의 범위 함수가 거부했다. 그 문장은 고정된 영문이고 값이 없다.
            detail = str(exc) if type(exc) is RuntimeError else type(exc).__name__
            survey = _Survey({}, [], 0, [{"reason": "refused", "detail": detail}],
                             repair._digest([SCHEMA, pack_id, "refused", detail]))
    if early:
        survey = _Survey(survey.deletes, survey.other_edges, survey.forks, [*early, *survey.blocked],
                         repair._digest([survey.digest, early]))
    if unregistered and not survey.blocked and not any(
            survey.deletes[name] for name in ("nodes", "edges", "node_documents", "sources", "vectors")
    ) and not any(survey.deletes["version_rows"].values()):
        raise AdminError("pack_not_found", "no registry row and no content has this pack id")
    return Plan(pack_id, principal, unregistered, accept_untagged, as_user is not None, pack, survey)


def _authorize(conn: sqlite3.Connection, principal: Principal, pack_id: str) -> dict[str, Any]:
    """삭제와 같은 인가를 읽기 전용 연결에서 한다. 없는 팩과 남의 숨은 팩은 같은 답이다."""
    sql = SimpleNamespace(available=True, _shared=SimpleNamespace(in_unit_of_work=True, connection=lambda: conn))
    with _refusals():
        return authorize_delete(sql, principal, pack_id)


def _unfinished_deletion(conn: sqlite3.Connection, path: Path, pack_id: str) -> list[dict[str, Any]]:
    pending = conn.execute("SELECT count(*) FROM main.pack_delete_operations WHERE pack_id = ? AND state = 'pending'",
                           (pack_id,)).fetchone()[0]
    journal = journal_path(str(path.resolve().parent), pack_id)
    found = {"pending_deletion": pending, "external_journal": int(journal.exists() or journal.is_symlink())}
    return [{"reason": reason, "count": count} for reason, count in found.items() if count]


# ---------------------------------------------------------------------------
# 적용
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _refusals():
    """삭제의 거부를 고정된 이름으로 바꾼다. 예외의 문장은 싣지 않는다."""
    try:
        yield
    except ownership.PackNotFoundError as exc:
        raise AdminError("pack_not_found", "no such pack for this user") from exc
    except ownership.PackForbiddenError as exc:
        raise AdminError("pack_not_writable", "the pack belongs to another user") from exc
    except load.RegisteredPackError as exc:
        raise AdminError("registered", "the pack id has a registry row now") from exc
    except (DeletePackJournalPending, DeletePackJournalConflict) as exc:
        raise AdminError("unfinished_deletion", type(exc).__name__) from exc


class _Review:
    """삭제 트랜잭션 안에서 승인한 계획과 결과를 확인한다."""

    def __init__(self, approved: Plan, stores: Any, table: str, reused: _ReusedSet | None = None) -> None:
        self.approved, self.stores, self.table, self.reused = approved, stores, table, reused

    def before(self, conn: sqlite3.Connection, scope: dict[str, list], rows: delete_rows.DeleteRows) -> None:
        plan = self.approved
        now = _survey(conn, self.table, plan.pack_id, scope, rows, unregistered=plan.unregistered,
                      accept_untagged=plan.accept_untagged)
        if now.digest != plan.sha256:
            raise AdminError("plan_changed", "the rows changed after the plan; nothing was deleted")
        if self.reused is not None:
            self.reused.require(now)

    def after(self, conn: sqlite3.Connection, rows: delete_rows.DeleteRows) -> None:
        """``rows``는 지운 뒤에 고른 행이다. 글자 태그가 남지 않은 것은 삭제가 이미 보았다. 여기서는 나머지를 본다."""
        pack_id = self.approved.pack_id
        others = ownership.ContentStores(None, None, self.stores.vector)
        if _unmatched(conn, pack_id, [], [], {"edges": [], "sources": []}, rows, by_source=True) \
                or ownership.leftover_content(self.stores.sql, others, pack_id) is not None:
            raise AdminError("rows_remain", "rows of the pack id would remain; nothing was deleted")


def _registered(conn: sqlite3.Connection, pack_id: str, scope: dict[str, list], registry: dict[str, list], *,
                unregistered: bool) -> str:
    """내용과 함께 지우는 등록부의 행, 원문의 무결성 기록과 팩의 등록 행의 지문.

    등록 행의 ``updated_at``은 뺀다. 이어진 다른 팩을 먼저 지우면 바뀐다. 없는 행은 넣지 않는다. 그래야 무결성
    표가 없는 옛 파일의 계획이, 적용이 저장소를 열며 빈 표를 만든 뒤에도 같다(#1455).
    """
    digests = _RowDigests()
    integrity = conn.execute("SELECT 1 FROM main.sqlite_master WHERE type = 'table' "
                             "AND name = 'doc_source_integrity' COLLATE NOCASE").fetchone()
    for kind, table, keys, where in (
        ("registry_node", "ontology_nodes", registry["nodes"], "space = ? AND node_id = ?"),
        ("registry_edge", "ontology_edges", registry["edges"],
         "from_space = ? AND from_id = ? AND relation = ? AND to_space = ? AND to_id = ?"),
        ("integrity", "doc_source_integrity", scope["sources"] if integrity else [], "source_id = ?"),
    ):
        for key in keys:
            for row in conn.execute(f"SELECT * FROM main.{table} WHERE {where}", key):  # noqa: S608
                digests.add(kind, row)
    if not unregistered:  # 등록부 밖 id의 임시 등록 행은 되돌릴 것이 아니다.
        found = conn.execute("SELECT * FROM main.packs WHERE pack_id = ?", (pack_id,))
        names = [column[0] for column in found.description]
        for row in found:
            digests.add("pack", ((name, value) for name, value in zip(names, row, strict=True) if name != "updated_at"))
    return digests.hexdigest()


@dataclass(frozen=True)
class _ReusedSet:
    """새로 만들지 않고 되돌릴 자리로 쓸 백업 세트. 지울 행이 모두 지금의 내용 그대로 들어 있어야 한다."""

    folder: Path
    created_at: str | None
    marks: dict[Path, tuple[int, ...]]
    content: str
    registered: str

    def require(self, now: _Survey) -> None:
        """삭제 트랜잭션 안에서 부른다. 세트를 확인한 뒤에 그 파일이 바뀌거나 없어진 것도 거부한다."""
        from opencrab.stores.backup import _stat_mark

        with contextlib.suppress(OSError):
            if all(_stat_mark(path) == mark for path, mark in self.marks.items()):
                if (self.content, self.registered) == (now.content, now.registered):
                    return
                raise AdminError("backup_refused",
                                 "nothing was deleted; the set does not hold the rows to delete as they are now")
        raise AdminError("backup_refused", "nothing was deleted; the set changed after its verification")


def _reused_set(settings: Any, approved: Plan, set_dir: str) -> _ReusedSet:
    """세트를 검증하고, 지울 행의 키로 세트의 같은 행을 읽는다. 거부의 문장에는 경로를 싣지 않는다."""
    from opencrab.stores.backup import MANIFEST_NAME, _stat_mark
    from opencrab.stores.single_restore import checked_set
    from opencrab.versions.schema import VersionSchemaState, schema_state

    folder, scope = Path(os.path.abspath(set_dir)), approved.survey.scope or {}
    try:
        marks = {folder / name: _stat_mark(folder / name) for name in (MANIFEST_NAME, "single.db", "billing.db")}
        manifest, files = checked_set(admin.single_db_path(settings).parent, folder, trust_recorded_check=True)
        with contextlib.closing(admin.connect_read(files["single.db"][0], immutable=True)) as conn:
            if schema_state(conn) == VersionSchemaState.PARTIAL:  # 복원이 판본의 epoch를 바꾸지 못한다.
                raise AdminError("partial", "the version tables of the set are incomplete")
            content = _RowDigests()
            for kind, row in _content(conn, settings.vector_collection, approved.pack_id, scope):
                content.add(kind, row)
            created_at = None  # 시각이 아닌 값은 싣지 않는다.
            with contextlib.suppress(TypeError, ValueError):
                created_at = datetime.fromisoformat(manifest.get("created_at")).isoformat()
            return _ReusedSet(folder, created_at, marks, content.hexdigest(),
                              _registered(conn, approved.pack_id, scope, load._atomic_delete_registry_keys(conn, scope),
                                          unregistered=approved.unregistered))
    except Exception as exc:
        raise AdminError("backup_refused", "nothing was deleted; the set is missing, damaged, of another store "
                                           f"or without the rows to delete: {type(exc).__name__}") from exc


def apply(settings: Any, stores: Any, approved: Plan, *, plan_sha256: str, backup_to: str | None = None,
          use_backup: str | None = None) -> dict[str, Any]:
    """승인한 계획을 적용한다. ``approved``는 방금 다시 만든 계획이다. ``use_backup``은 새로 만들지 않고 쓸 세트다."""
    if (backup_to is None) == (use_backup is None):
        raise ValueError("give one of backup_to and use_backup")
    if approved.sha256 != plan_sha256:
        raise AdminError("plan_changed", "the plan is not the approved one; review a new plan")
    if approved.survey.blocked:
        raise AdminError("blocked", "the plan names states that stop the deletion",
                         blocked=approved.survey.blocked)
    started, run_id = time.monotonic(), uuid.uuid4().hex
    out = approved.public() | {"mode": "apply", "run_id": run_id, "backup": None}
    _event(run_id, "start", started, approved)
    try:
        reused = _reused_set(settings, approved, use_backup) if use_backup is not None else None
        if reused is not None:
            out |= {"backup": str(reused.folder), "backup_created_at": reused.created_at}
        else:
            out["backup"] = repair._backup(settings, backup_to)
        review = _Review(approved, stores, settings.vector_collection, reused)
        delete = load.delete_unregistered_pack if approved.unregistered else load.delete_pack
        try:
            with principal_scope(approved.principal), _refusals():
                delete(approved.pack_id, stores.graph, stores.doc, stores.vector, sql=stores.sql, review=review)
        except AdminError as exc:
            exc.extra["backup"] = out["backup"]
            raise
        except Exception as exc:
            raise AdminError("delete_failed", f"plan again to see the state: {type(exc).__name__}",
                             backup=out["backup"]) from exc
    except BaseException as exc:
        _event(run_id, "failed" if isinstance(exc, Exception) else "cancelled", started, approved)
        raise
    _event(run_id, "completed", started, approved)
    return out | {"ok": True}


def _event(run_id: str, phase: str, started: float, approved: Plan) -> None:
    """실행의 단계 하나. 식별자, 단계, 단조 경과 시간과 집계만 적는다. 기록 실패는 작업을 바꾸지 않는다."""
    with contextlib.suppress(Exception):
        counts = {name: count for name, count in approved.survey.deletes.items() if name != "version_rows"}
        logger.info(json.dumps({"schema": 1, "event": "pack_delete", "run_id": run_id, "phase": phase,
                                "elapsed": round(time.monotonic() - started, 3),
                                "unregistered": approved.unregistered, "planned": counts}))
