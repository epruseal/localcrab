"""단일 SQLite 파일에서 노드 id를 보존해 팩 소속을 옮긴다."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from uuid import uuid4

from opencrab.locking import write_lock
from opencrab.pack.ownership import record_pack_write
from opencrab.stores import _fts_rowid_guard
from opencrab.stores import _node_bm25_sqlite as bm25
from opencrab.stores._node_bm25_postings import postings_match, scan_matches
from opencrab.stores.backup import backup_single_root
from opencrab.versions import move as versions_move
from opencrab.versions import owned as versions_owned
from opencrab.versions import schema as versions_schema

logger = logging.getLogger(__name__)

# 원장 형식 판. 판 2는 판본 묶음(#808 계약 11.2절)을 담는다. 판 1 원장의 재개와 역방향은 거부한다(#811 10절).
MANIFEST_VERSION = 2
# 원문을 옮긴 이동의 결과 안내(#808 계약 11.2절). CLI는 판본 쓰기 모듈을 직접 참조하지 않으므로 여기서 낸다.
LOCATOR_NOTICE = versions_move.LOCATOR_NOTICE
# 색인 손상으로 거부할 때의 안내(#924). 배치 도중에 거부해도 앞선 배치는 커밋되어 있다.
INDEX_DAMAGE = {"bm25_mapping_content", "bm25_mapping_keys"}
INDEX_NOTICE = ("이 실행이 커밋한 배치는 {total}개 중 {committed}개이고 커밋된 변경은 되돌아가지 않는다. "
                "BM25 색인과 문서의 대조가 실패했다. 색인을 고치기 전에는 재개와 역방향도 성공으로 끝나지 않는다. "
                "서비스를 멈추고 서비스와 같은 환경에서 `opencrab packs bm25-index rebuild --yes`로 색인을 고친 뒤 "
                "재개하거나 역방향으로 되돌린다.")


def _event(operation_id, start, phase, mode, **counts):
    try:
        logger.info(json.dumps({"schema": 1, "operation_id": operation_id, "phase": phase,
                                "mode": mode, "elapsed": time.monotonic() - start, **counts}))
    except Exception:
        pass


_KEYS = {
    "graph_nodes": ("node_id",),
    "graph_edges": ("from_id", "relation", "to_id"),
    "doc_nodes": ("space", "node_id"),
    "doc_sources": ("source_id",),
}


class MoveConflictError(RuntimeError):
    """원장이나 팩 이동의 전제와 다른 상태다."""


@contextlib.contextmanager
def _version_errors():
    """판본 쪽 거부를 이동 충돌로 바꾼다. 문장은 #808 계약 14절의 오류 이름 그대로다."""
    try:
        yield
    except versions_move.MoveSelectionError as exc:
        raise MoveConflictError(exc.error) from exc


def _object(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise MoveConflictError("duplicate_json_key")
            result[key] = value
        return result

    try:
        value = json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, TypeError, RecursionError) as exc:
        raise MoveConflictError("invalid_json") from exc
    if not isinstance(value, dict):
        raise MoveConflictError("json_object_required")
    return value


def _document_pack(raw):
    pack = _object(raw).get("pack_id")
    if not isinstance(pack, str) or not pack:
        raise MoveConflictError("node_doc_without_pack")
    return pack


# 값이 팩 이름이면 원본의 주소가 아니라 태그인 이름(#1092). 이동은 행의 id를 바꾸지 않으므로 행을 가리킬 수 있는
# ``source_id``와 열쇠인 ``source_key``는 넣지 않는다.
_TAG_NAMES = ("source", "source_doc", "source_url", "url", "source_ref")


def _retag(raw, source, target):
    """최상위 태그 문자열만 교체하고 나머지 JSON 원문은 보존한다."""
    obj = _object(raw)
    decoder = json.JSONDecoder()
    pos = raw.index("{") + 1
    edits = []
    while True:
        while pos < len(raw) and raw[pos].isspace():
            pos += 1
        if raw[pos] == "}":
            break
        key, pos = decoder.raw_decode(raw, pos)
        while raw[pos].isspace():
            pos += 1
        pos += 1
        while raw[pos].isspace():
            pos += 1
        start = pos
        _, pos = decoder.raw_decode(raw, pos)
        if key == "pack_id" or (key in _TAG_NAMES and obj[key] == source):
            edits.append((start, pos, json.dumps(target, ensure_ascii=False)))
        while raw[pos].isspace():
            pos += 1
        if raw[pos] == ",":
            pos += 1
    for start, end, value in reversed(edits):
        raw = raw[:start] + value + raw[end:]
    return raw


def _encode(value):
    if isinstance(value, bytes):
        return {"bytes": base64.b64encode(value).decode("ascii")}
    if isinstance(value, dict):
        return {key: _encode(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_encode(item) for item in value]
    return value


def _decode(value):
    if isinstance(value, dict):
        if set(value) == {"bytes"}:
            return base64.b64decode(value["bytes"], validate=True)
        return {key: _decode(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode(item) for item in value]
    return value


def _fingerprint(value):
    return hashlib.sha256(json.dumps(_encode(value), sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _owners(plan):
    """원장의 청크 원문 id와 소유 개정본 id(판 2)."""
    return {item["before"].get("source_id", item["before"].get("node_id")): item["owner"]
            for item in plan["entries"] if "owner" in item}


def validate_selection(node_ids=(), node_type=None, space=None, where=()):
    """선택값의 명시 여부와 빈 문자열을 구분한다."""
    if node_type == "" or space == "":
        raise ValueError("empty selection value")
    if node_ids and (node_type is not None or space is not None or where):
        raise ValueError("selection ids and conditions are exclusive")


class MoveNodes:
    """계획과 원장을 기준으로 배치별 소속 변경을 실행한다."""

    def __init__(self, shared, graph, docs, vec, principal, *, settings=None):
        if shared is None or docs._shared is not shared or vec._shared is not shared:
            raise MoveConflictError("single_sqlite_required")
        if not principal.is_local or principal.disabled:
            raise MoveConflictError("local_principal_required")
        if graph._shared is not shared:
            raise MoveConflictError("single_sqlite_required")
        self.shared, self.docs, self.vec, self.principal = shared, docs, vec, principal
        self.graph = graph
        self.settings = settings
        self.table = vec._table
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.table):
            raise MoveConflictError("invalid_collection")
        self.keys = {**_KEYS, self.table: ("node_id",), bm25.DOCS: ("space", "node_id")}
        if vec.table_missing:  # 미리보기는 아직 없는 벡터 표를 만들지 않는다(#1455).
            del self.keys[self.table]

    @contextlib.contextmanager
    def _snapshot(self):
        with self.shared.lock:
            conn = self.shared.connection()
            if conn.in_transaction:
                raise MoveConflictError("nested_snapshot")
            try:
                conn.execute("BEGIN")
                yield conn
            finally:
                self.graph.end_read(conn)

    def _packs(self, conn, source, target):
        if not source or not target or source == target:
            raise MoveConflictError("distinct_packs_required")
        incarnations = {}
        for pack in (source, target):
            row = conn.execute("SELECT owner_id,status,incarnation FROM main.packs WHERE pack_id=?", (pack,)).fetchone()
            if not row or row[0] != self.principal.user_id or row[1] != "ready" or not row[2]:
                raise MoveConflictError("pack_not_writable")
            if conn.execute("SELECT 1 FROM main.pack_delete_operations WHERE pack_id=? AND state='pending'", (pack,)).fetchone():
                raise MoveConflictError("pack_deletion_pending")
            incarnations[pack] = row[2]
        return incarnations

    @staticmethod
    def _version_closure(conn, ids, destination):
        """선택의 판본 묶음(#808 계약 11.2절). 판본 행을 옮기려면 ``packs.member_gen``이 있어야 한다.

        도착 팩에 원본 논리 대상과 그 fork 사본이 함께 생기는 선택은 거부한다(#870).
        """
        with _version_errors():
            closure = versions_move.closure(conn, ids)
            versions_move.require_no_fork_lineage(conn, closure.contents, destination)
        if closure.contents and not versions_schema.has_member_gen(conn):
            raise MoveConflictError(versions_move.UNSUPPORTED)
        return closure

    @staticmethod
    def _version_batch(conn, plan, pending, destination):
        """배치 검사(#807 모델 10.2절 둘째 지점). 이번 배치가 쓸 노드의 묶음과 근거 닫힘이 원장과 같은지 본다.

        ``destination``은 역방향을 반영한 이번 실행의 도착 팩이다. fork 계보 검사(#870)를 같은 잠금 안에서 다시 한다.
        """
        if not pending:
            return []
        with _version_errors():
            targets = versions_move.require_unchanged(conn, pending, plan["versions"], _owners(plan))
            versions_move.require_no_fork_lineage(conn, targets, destination)
        if targets and not versions_schema.has_member_gen(conn):
            raise MoveConflictError(versions_move.UNSUPPORTED)
        return targets

    def _index_config(self, conn):
        if not bm25.is_ready(conn):
            raise MoveConflictError("bm25_not_ready")
        meta = dict(conn.execute(f"SELECT key,value FROM main.{bm25.META}"))
        return {key: meta.get(key) for key in ("format", "max_text_chars")}

    def _global_checks(self, conn, source, target):
        for table, key in (("graph_nodes", "node_id"), ("doc_nodes", "node_id"),
                           ("doc_sources", "source_id"), (self.table, "node_id")):
            if table in self.keys and conn.execute(f'SELECT 1 FROM main."{table}" WHERE "{key}" IN (?,?) LIMIT 1', (source, target)).fetchone():
                raise MoveConflictError("content_name_collision")
        from opencrab.stores.sqlite_vec_store import _is_vec0

        tables = [row[0] for row in conn.execute("SELECT name,sql FROM main.sqlite_master WHERE type='table'") if _is_vec0(row[1])]
        if [name.lower() for name in tables] != [self.table.lower()] * (self.table in self.keys):
            raise MoveConflictError("extra_vector_collection")

    def _rows(self, conn, ids, sources=()):
        """``sources``는 노드 id가 아닌 청크 원문 id다. 그 원문과 같은 id의 벡터 행을 함께 모은다."""
        ids = set(ids)
        source_ids = ids | set(sources)
        result = []
        encoded_ids = json.dumps(sorted(ids))
        encoded_sources = json.dumps(sorted(source_ids))
        scope = "(SELECT value FROM json_each(?))"
        for table in self.keys:
            if table == bm25.DOCS:
                continue
            if table == "graph_edges":
                predicate = f"from_id IN {scope} OR to_id IN {scope}"
                params = (encoded_ids, encoded_ids)
            else:
                id_column = "source_id" if table == "doc_sources" else "node_id"
                predicate = f"{id_column} IN {scope}"
                params = (encoded_sources if table in ("doc_sources", self.table) else encoded_ids,)
                if table != "doc_nodes":
                    column = "properties" if table == "graph_nodes" else "metadata"
                    display = "id" if table == "graph_nodes" else "node_id"
                    # 외부 표시 참조 검사는 배치마다 전량 스캔한다. 임베딩 열은 읽지 않는다.
                    for physical, raw_meta in conn.execute(
                        f'SELECT "{id_column}","{column}" FROM main."{table}" WHERE {id_column} NOT IN {scope}', params
                    ):
                        if _object(raw_meta).get(display) in ids:
                            raise MoveConflictError("external_display_reference")
            for raw in conn.execute(f'SELECT * FROM main."{table}" WHERE {predicate}', params):
                row = dict(raw)
                if table == "graph_edges":
                    inside = (row["from_id"] in ids, row["to_id"] in ids)
                    if any(inside) and not all(inside):
                        raise MoveConflictError("crossing_edge")
                    selected = all(inside)
                    column, display, physical = "properties", None, None
                else:
                    physical = row["source_id"] if table == "doc_sources" else row["node_id"]
                    selected = physical in (source_ids if table in ("doc_sources", self.table) else ids)
                    column = "metadata" if table in ("doc_sources", self.table) else "properties"
                    display = "id" if table == "graph_nodes" else "node_id" if column == "metadata" else None
                if selected or display:
                    obj = _object(row[column])
                    if selected and display and display in obj and obj[display] != physical:
                        raise MoveConflictError("display_id_mismatch")
                    if not selected and display and obj.get(display) in ids:
                        raise MoveConflictError("external_display_reference")
                if selected:
                    result.append((table, row))
        return result

    def _derived(self, row, config):
        node = self.docs._row_to_node(row)
        limit = int(config["max_text_chars"] or "0")
        terms = bm25.node_terms(node, limit if limit > 0 else None)
        return {"space": row["space"], "node_id": row["node_id"],
                "pack_id": _document_pack(row["properties"]), "dl": len(terms),
                "updated_at": str(row["updated_at"] or ""),
                "tokens": [(index, term) for index, term in enumerate(terms)]}

    def _collect(self, conn, ids, config, sources=(), certificate=None, orphans=False):
        """색인의 게시물은 ``certificate``가 없으면 색인을 한 번 훑고, 있으면 싼 쪽으로 대조한다(#924).

        ``orphans``이면 같은 훑기로 문서가 없는 자리의 게시물도 거부한다. 이 실행과 앞선 실행이 비운 자리가
        모두 든다(#980).
        """
        # 색인이 아직 따라가지 못한 문서 변경은 손상이 아니다. 대조보다 먼저 가려 재구성을 안내하지 않는다.
        pending = False
        for row in conn.execute(f"SELECT space,node_id FROM main.{bm25.PENDING}"):
            if row[1] in ids:
                pending = True
                # 색인이 따라잡아도 문서에 빠진 팩은 채워지지 않는다.
                doc = conn.execute("SELECT properties FROM main.doc_nodes WHERE space=? AND node_id=?", tuple(row)).fetchone()
                if doc is not None:
                    _document_pack(doc[0])
        if pending:
            raise MoveConflictError("bm25_pending")
        result = self._rows(conn, ids, sources)
        docs = {(row["space"], row["node_id"]): row for table, row in result if table == "doc_nodes"}
        mappings = {}
        for row in conn.execute(f"SELECT * FROM main.{bm25.DOCS} WHERE node_id IN (SELECT value FROM json_each(?))",
                                (json.dumps(sorted(ids)),)):
            mappings[(row["space"], row["node_id"])] = dict(row)
        if set(docs) != set(mappings):
            raise MoveConflictError("bm25_mapping_keys")
        postings = {}
        for key, doc in docs.items():
            mapping, derived = mappings[key], self._derived(doc, config)
            doc_key, tokens = mapping.pop("doc_key"), derived.pop("tokens")
            if _fingerprint(mapping) != _fingerprint(derived):
                raise MoveConflictError("bm25_mapping_content")
            postings[doc_key] = [term for _, term in tokens]
            mapping["tokens"] = tokens
            result.append((bm25.DOCS, mapping))
        if not (scan_matches(conn, postings, orphans=orphans) if certificate is None
                else postings_match(conn, certificate, postings)):
            raise MoveConflictError("bm25_mapping_content")
        return result

    def _key(self, table, row):
        return (table, *(row[key] for key in self.keys[table]))

    def _transform(self, table, row, source, target):
        changed = dict(row)
        if table == bm25.DOCS:
            raise MoveConflictError("derived_transform_requires_document")
        column = "metadata" if table in (self.table, "doc_sources") else "properties"
        obj = _object(row[column])
        if obj.get("pack_id") != source or "pack" in obj:
            raise MoveConflictError("mixed_pack_or_alias")
        for marker in ("owner_id", "user_id"):
            if marker in obj and obj[marker] != self.principal.user_id:
                raise MoveConflictError("ownership_marker_mismatch")
        if table == self.table:
            if row["pack_id"] != source:
                raise MoveConflictError("vector_partition_mismatch")
            changed["pack_id"] = target
        changed[column] = _retag(row[column], source, target)
        return changed

    def plan(self, source, target, *, node_ids=(), node_type=None, space=None, where=(),
             with_neighbors=False, batch_rows=500):
        if batch_rows < 1:
            raise ValueError("batch_rows must be positive")
        validate_selection(node_ids, node_type, space, where)
        with self._snapshot() as conn:
            packs = self._packs(conn, source, target)
            config = self._index_config(conn)
            self._global_checks(conn, source, target)
            graph = {row["node_id"]: dict(row) for row in conn.execute("SELECT * FROM main.graph_nodes")}
            ids = set(node_ids)
            if not ids:
                if not (node_type or space or where):
                    raise ValueError("selection required")
                for key, row in graph.items():
                    props = _object(row["properties"])
                    if (props.get("pack_id") == source and (not node_type or row["node_type"] == node_type)
                            and (not space or row["space_id"] == space)
                            and all(key in props and str(props[key]) == value for key, value in where)):
                        ids.add(key)
            selected = len(ids)
            # 개정본 노드를 직접 고르거나 조건이 논리 대상 없이 개정본만 고르면 거부하고, 고른 묶음은 통째로 더한다.
            with _version_errors():
                versions_move.require_whole_selection(conn, ids, explicit=bool(node_ids))
                ids = versions_move.expand(conn, ids)
            if with_neighbors:
                edges = list(conn.execute("SELECT from_id,to_id FROM main.graph_edges"))
                while True:
                    added = set()
                    for left, right in edges:
                        if (left in ids) != (right in ids):
                            other = right if left in ids else left
                            if (other in graph and not other.startswith("dataset:")
                                    and _object(graph[other]["properties"]).get("pack_id") == source):
                                added.add(other)
                    if not added:
                        break
                    # 이웃 확장이 판본 묶음에 닿으면 그 묶음 전체를 더한다.
                    ids = versions_move.expand(conn, ids | added)
            if not ids or not ids <= graph.keys() or any(key.startswith("dataset:") for key in ids):
                raise MoveConflictError("invalid_node_selection")
            closure = self._version_closure(conn, ids, target)
            rows = self._collect(conn, ids, config, closure.owners)
            entries = []
            transformed_docs = {}
            for table, before in rows:
                if table == bm25.DOCS:
                    continue
                after = self._transform(table, before, source, target)
                if table == "doc_nodes":
                    transformed_docs[(before["space"], before["node_id"])] = after
                entry = {"table": table, "before": before, "after": after}
                physical = before.get("source_id", before.get("node_id"))
                if table in ("doc_sources", self.table) and physical in closure.owners:
                    entry["owner"] = closure.owners[physical]
                entries.append(entry)
            for table, before in rows:
                if table == bm25.DOCS:
                    after = self._derived(transformed_docs[(before["space"], before["node_id"])], config)
                    entries.append({"table": table, "before": before, "after": after})
            batches, current, size = [], [], 0
            by_node = {node: [] for node in ids}
            for index, item in enumerate(entries):
                by_node[self._entry_node(item)].append(index)
            for component in self._components(ids, entries, versions_move.links(closure.manifest())):
                owned = sorted(number for node in component for number in by_node[node])
                if current and size + len(owned) > batch_rows:
                    batches.append(current)
                    current, size = [], 0
                current.extend(owned)
                size += len(owned)
            if current:
                batches.append(current)
            return {"version": MANIFEST_VERSION, "from": source, "to": target, "packs": packs,
                    "collection": self.table, "ids": sorted(ids), "selected": selected,
                    "expanded": len(ids) - selected, "index": config, "entries": entries,
                    "batches": batches, "batch_rows": batch_rows, "versions": closure.manifest(),
                    "logical_targets": len(closure.contents),
                    "locators_invalidated": any(item["table"] == "doc_sources" for item in entries)}

    @staticmethod
    def _components(ids, entries, links=()):
        neighbors = {node: set() for node in ids}
        for item in entries:
            if item["table"] == "graph_edges":
                left, right = item["before"]["from_id"], item["before"]["to_id"]
                neighbors[left].add(right)
                neighbors[right].add(left)
        for left, right in links:
            neighbors[left].add(right)
            neighbors[right].add(left)
        remaining = set(ids)
        components = []
        for first in sorted(ids):
            if first not in remaining:
                continue
            pending = [first]
            component = set()
            while pending:
                node = pending.pop()
                if node not in component:
                    component.add(node)
                    pending.extend(neighbors[node] - component)
            remaining.difference_update(component)
            components.append(component)
        return components

    def _execution_batches(self, plan):
        # 과거 원장의 경계는 유지하되 연결성분을 가른 인접 구간만 하나의 트랜잭션으로 묶는다.
        owners = {self._entry_node(plan["entries"][number]): index
                  for index, batch in enumerate(plan["batches"]) for number in batch}
        reach = list(range(len(plan["batches"])))
        for component in self._components(plan["ids"], plan["entries"], versions_move.links(plan["versions"])):
            first, last = min(owners[node] for node in component), max(owners[node] for node in component)
            reach[first] = max(reach[first], last)
        groups, current, end = [], [], -1
        for index, batch in enumerate(plan["batches"]):
            current.extend(batch)
            end = max(end, reach[index])
            if index == end:
                groups.append(current)
                current = []
        return groups

    @staticmethod
    def _entry_node(entry):
        if "owner" in entry:
            return entry["owner"]
        row = entry["before"]
        if entry["table"] == "graph_edges":
            return max(row["from_id"], row["to_id"])
        return row.get("node_id", row.get("source_id"))

    def _validate_manifest(self, plan):
        collection = plan["collection"]
        if plan["version"] != MANIFEST_VERSION or not isinstance(collection, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", collection):
            raise MoveConflictError("manifest_format")
        self._validate_versions(plan)
        with self._snapshot() as conn:
            if not conn.execute("SELECT ? = ? COLLATE NOCASE", (collection, self.table)).fetchone()[0]:
                raise MoveConflictError("manifest_format")
        self.table = collection
        self.keys = {**_KEYS, self.table: ("node_id",), bm25.DOCS: ("space", "node_id")}
        if not isinstance(plan["ids"], list) or not plan["ids"] or any(not isinstance(key, str) for key in plan["ids"]):
            raise MoveConflictError("manifest_ids")
        if len(plan["ids"]) != len(set(plan["ids"])) or any(key.startswith("dataset:") for key in plan["ids"]):
            raise MoveConflictError("manifest_ids")
        with self._snapshot() as conn:
            columns = {table: {row[1] for row in conn.execute(f'PRAGMA main.table_info("{table}")')}
                       for table in self.keys if table != bm25.DOCS}
        entries = plan["entries"]
        indexes = [index for batch in plan["batches"] for index in batch]
        if sorted(indexes) != list(range(len(entries))) or len(indexes) != len(set(indexes)):
            raise MoveConflictError("manifest_batches")
        node_batches = {}
        for batch_number, batch in enumerate(plan["batches"]):
            if not batch:
                raise MoveConflictError("manifest_empty_batch")
            for number in batch:
                node_id = self._entry_node(entries[number])
                if node_batches.setdefault(node_id, batch_number) != batch_number:
                    raise MoveConflictError("manifest_split_node")
        if set(node_batches) != set(plan["ids"]):
            raise MoveConflictError("manifest_node_keys")
        if {item["before"]["node_id"] for item in entries if item["table"] == "graph_nodes"} != set(plan["ids"]):
            raise MoveConflictError("manifest_graph_keys")
        docs = {}
        for entry in entries:
            table, before, after = entry["table"], entry["before"], entry["after"]
            if table not in self.keys or self._entry_node(entry) not in plan["ids"]:
                raise MoveConflictError("manifest_row")
            if table != bm25.DOCS:
                if set(before) != columns[table] or set(after) != columns[table]:
                    raise MoveConflictError("manifest_columns")
                expected = self._transform(table, before, plan["from"], plan["to"])
                if _fingerprint(expected) != _fingerprint(after):
                    raise MoveConflictError("manifest_transform")
                if table == "doc_nodes":
                    docs[(before["space"], before["node_id"])] = (before, after)
        for entry in entries:
            if entry["table"] == bm25.DOCS:
                key = (entry["before"]["space"], entry["before"]["node_id"])
                for row, doc in zip((entry["before"], entry["after"]), docs[key], strict=True):
                    if _fingerprint(row) != _fingerprint(self._derived(doc, plan["index"])):
                        raise MoveConflictError("manifest_mapping")
        if len({self._key(item["table"], item["before"]) for item in entries}) != len(entries):
            raise MoveConflictError("manifest_duplicate_key")

    def _validate_versions(self, plan):
        """원장 판 2의 판본 묶음 모양. 값은 배치마다 저장소와 다시 대조한다."""
        versions = plan.get("versions")
        if not isinstance(versions, dict) or set(versions) != {"contents", "evidence"}:
            raise MoveConflictError("manifest_format")
        pairs, evidence = versions["contents"], versions["evidence"]
        ids = set(plan["ids"]) if isinstance(plan["ids"], list) else set()
        if not isinstance(pairs, list) or not isinstance(evidence, list) or any(
                not isinstance(p, list) or len(p) != 2 or not isinstance(p[0], str) or not isinstance(p[1], list)
                for p in pairs):
            raise MoveConflictError("manifest_format")
        contents = versions_move.manifest_contents(versions)
        if len(contents) != len(pairs) or not set(contents) <= ids or any(
                any(not isinstance(c, str) or c not in ids for c in cs) for cs in contents.values()):
            raise MoveConflictError("manifest_format")
        if any(not isinstance(p, list) or len(p) != 2 or any(not isinstance(t, str) or t not in contents for t in p)
               for p in evidence):
            raise MoveConflictError("manifest_format")
        revisions = {c for cs in contents.values() for c in cs}
        for entry in plan["entries"]:
            if "owner" in entry and (entry["table"] not in ("doc_sources", plan["collection"])
                                     or entry["owner"] not in revisions):
                raise MoveConflictError("manifest_format")

    def _check(self, conn, plan, ids, *, final=False, reverse=False, remaining_nodes=None, certificate=None):
        if self._packs(conn, plan["from"], plan["to"]) != plan["packs"]:
            raise MoveConflictError("pack_incarnation_changed")
        if self._index_config(conn) != plan["index"]:
            raise MoveConflictError("bm25_config_changed")
        self._global_checks(conn, plan["from"], plan["to"])
        rows = self._collect(conn, set(plan["ids"]), plan["index"], _owners(plan), certificate, orphans=final)
        current = {self._key(table, row): row for table, row in rows}
        expected = [entry for entry in plan["entries"] if self._entry_node(entry) in ids]
        if set(current) != {self._key(item["table"], item["before"]) for item in plan["entries"]}:
            raise MoveConflictError("row_keys_changed")
        start, end = ("after", "before") if reverse else ("before", "after")
        states = set()
        node_states = {}
        for item in expected:
            actual = _fingerprint(current[self._key(item["table"], item["before"])])
            if actual == _fingerprint(item[end]):
                state = "done"
            elif actual == _fingerprint(item[start]):
                state = "remaining"
            else:
                raise MoveConflictError("row_content_changed")
            states.add(state)
            node_states.setdefault(self._entry_node(item), set()).add(state)
        if final and states != {"done"}:
            raise MoveConflictError("move_incomplete")
        if remaining_nodes is not None:
            if any(len(value) != 1 for value in node_states.values()):
                raise MoveConflictError("mixed_batch")
            remaining_nodes.update(node for node, value in node_states.items() if value == {"remaining"})
        elif not final and len(states) != 1:
            raise MoveConflictError("mixed_batch")
        return states

    def _check_locked(self, conn, plan, *args, **kwargs):
        """쓰기 잠금 안의 `_check`. 인증은 부를 때마다 지금 색인에서 얻는다. 없으면 색인을 한 번 읽어 만든다.

        원장에 문서가 없으면 색인을 건드리지 않으므로 인증도 만들지 않는다(#980).
        """
        certificate = None
        if any(entry["table"] == "doc_nodes" for entry in plan["entries"]):
            certificate = _fts_rowid_guard.acquire(conn, bm25.FTS, f"main.{bm25.VINST}")
        return self._check(conn, plan, *args, certificate=certificate, **kwargs)

    def _write(self, conn, item, reverse):
        table = item["table"]
        if table == bm25.DOCS:
            return
        before, after = (item["after"], item["before"]) if reverse else (item["before"], item["after"])
        keys = self.keys[table]
        if table == self.table and versions_owned.owned_source_ids(conn, [before["node_id"]]):
            # 판본 소유 원문의 벡터는 전용 함수만 옮긴다(#808 계약 11.2절).
            with _version_errors():
                versions_move.move_protected_vector(conn, table, before, after)
        elif table == self.table:
            cur = conn.execute(f'DELETE FROM main."{table}" WHERE node_id=? AND pack_id=?',
                               (before["node_id"], before["pack_id"]))
            if cur.rowcount != 1:
                raise MoveConflictError("vector_delete_count")
            columns = list(after)
            slots = ["vec_bit(?)" if column == "embedding_bit" else "?" for column in columns]
            names = ",".join(f'"{column}"' for column in columns)
            conn.execute(f'INSERT INTO main."{table}"({names}) VALUES ({",".join(slots)})', list(after.values()))
        else:
            column = "metadata" if table == "doc_sources" else "properties"
            predicate = " AND ".join(f'"{key}" IS ?' for key in before)
            cur = conn.execute(f'UPDATE main."{table}" SET "{column}"=? WHERE {predicate}',
                               [after[column], *before.values()])
            if cur.rowcount != 1:
                raise MoveConflictError("conditional_update_count")
        if table == "doc_nodes":
            old_pack = _document_pack(before["properties"])
            new_pack = _document_pack(after["properties"])
            bm25.require_mapping_owner(conn, before["space"], before["node_id"], old_pack)
            cur = conn.execute(f"UPDATE main.{bm25.DOCS} SET pack_id=? WHERE space=? AND node_id=? AND pack_id=?",
                               (new_pack, before["space"], before["node_id"], old_pack))
            if cur.rowcount != 1:
                raise MoveConflictError("mapping_update_count")
            bm25.reindex_key(conn, self.docs._row_to_node, before[keys[0]], before[keys[1]], requested_pack=new_pack)

    def apply(self, plan, *, manifest, backup_to, after_batch=None, on_manifest=None):
        self._validate_manifest(plan)
        if not manifest or not backup_to:
            raise ValueError("manifest and backup_to required")
        path = Path(manifest)
        root = Path(self.shared.db_path).resolve().parent
        if path.resolve().is_relative_to(root):
            raise MoveConflictError("manifest_inside_data_root")
        payload = json.dumps(_encode(plan), ensure_ascii=False, allow_nan=False).encode()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        receipt = hashlib.sha256(payload).hexdigest()
        if on_manifest:
            on_manifest({"manifest": str(path), "manifest_sha256": receipt})
        try:
            result = self._execute(plan, backup_to=backup_to, after_batch=after_batch)
        except BaseException as exc:
            exc.manifest_path = str(path)
            exc.manifest_sha256 = receipt
            raise
        result.update(manifest=str(path), manifest_sha256=receipt)
        return result

    def resume(self, manifest, *, backup_to, manifest_sha256=None, reverse=False, after_batch=None):
        if not manifest_sha256 or not re.fullmatch(r"[0-9a-f]{64}", manifest_sha256):
            raise MoveConflictError("manifest_sha256_required")
        raw = Path(manifest).read_bytes()
        if hashlib.sha256(raw).hexdigest() != manifest_sha256:
            raise MoveConflictError("manifest_digest_mismatch")
        plan = _decode(_object(raw.decode("utf-8")))
        self._validate_manifest(plan)
        result = self._execute(plan, backup_to=backup_to, reverse=reverse, after_batch=after_batch,
                               mode="reverse" if reverse else "resume")
        result.update(manifest=str(manifest), manifest_sha256=manifest_sha256)
        return result

    def _execute(self, plan, *, backup_to, reverse=False, after_batch=None, mode="apply"):
        operation_id, started = uuid4().hex, time.monotonic()
        _event(operation_id, started, "start", mode)
        progress = {}
        try:
            result = self._run(plan, backup_to=backup_to, reverse=reverse, after_batch=after_batch,
                               operation_id=operation_id, started=started, mode=mode, progress=progress)
        except BaseException as exc:
            phase = "cancelled" if isinstance(exc, (KeyboardInterrupt, SystemExit)) else "failed"
            _event(operation_id, started, phase, mode)
            exc.operation_id = operation_id
            if isinstance(exc, MoveConflictError) and str(exc) in INDEX_DAMAGE:
                exc.index_notice = INDEX_NOTICE.format(**progress)
            raise
        _event(operation_id, started, "completed", mode, moved=result["moved"], done=result["done"])
        result["operation_id"] = operation_id
        return result

    def _run(self, plan, *, backup_to, reverse, after_batch, operation_id, started, mode, progress):
        if not backup_to:
            raise ValueError("backup_to required")
        outcome = backup_single_root(Path(self.shared.db_path).parent, backup_to, settings=self.settings)
        if outcome.counts().get("error", 0):
            raise MoveConflictError("backup_failed")
        result = {"verified": False, "done": 0, "remaining": 0, "moved": 0,
                  "backup": str(outcome.set_dir), "rows": len(plan["entries"]),
                  "batches": {"count": 0, "max_hold_seconds": 0.0},
                  "logical_targets": 0, "locators_invalidated": False}
        source, target = (plan["to"], plan["from"]) if reverse else (plan["from"], plan["to"])
        batches = self._execution_batches(plan)
        progress.update(total=len(batches), committed=0)
        # 인증은 만든 뒤 드러난 게시물을 모른다. 첫 쓰기 전에 잠금 밖에서 색인을 한 번 훑어 확인한다(#924).
        with self._snapshot() as conn:
            self._check(conn, plan, {self._entry_node(plan["entries"][number]) for number in batches[0]},
                        reverse=reverse, remaining_nodes=set())
        for index, batch in enumerate(batches):
            entries = [plan["entries"][number] for number in batch]
            ids = {self._entry_node(item) for item in entries}
            with write_lock(str(Path(self.shared.db_path).parent), purpose="pack-move"), self.shared.unit_of_work() as conn:
                start = time.monotonic()
                self.shared.require_write_layout(node_indexes=True, docs=self.docs, graph=self.graph, vec=self.vec)
                self.shared.validate_pack_writes(plan["packs"])
                remaining = set()
                self._check_locked(conn, plan, ids, reverse=reverse, remaining_nodes=remaining)
                targets = self._version_batch(conn, plan, remaining, target)
                pending = [item for item in entries if self._entry_node(item) in remaining]
                result["done"] += len(entries) - len(pending)
                with _version_errors():
                    # logical_targets를 먼저 옮긴다. ON UPDATE CASCADE가 versions.pack_id를 따라 바꾼다.
                    if targets:
                        versions_move.move_targets(conn, targets, source, target)
                    for item in pending:
                        self._write(conn, item, reverse)
                    if targets:
                        versions_move.bump_member_gen(conn, (source, target))
                if self._check_locked(conn, plan, ids, reverse=reverse) != {"done"}:
                    raise MoveConflictError("batch_not_complete")
                if targets:
                    # 확정 직전 검증(#807 N3). 트리거는 logical_targets만 바뀐 상태를 잡지 못한다.
                    with _version_errors():
                        versions_move.require_consistent(conn, targets, self.table)
                if pending:
                    self.vec._invalidate_ann_after_write()
                if pending or targets:
                    record_pack_write(None, target, ingested=True, conn=conn)
                    record_pack_write(None, source, ingested=False, conn=conn)
                result["moved"] += len(pending)
                result["logical_targets"] += len(targets)
                result["locators_invalidated"] |= any(item["table"] == "doc_sources" for item in pending)
            result["batches"]["count"] += 1
            progress["committed"] += 1
            result["batches"]["max_hold_seconds"] = max(result["batches"]["max_hold_seconds"], time.monotonic() - start)
            _event(operation_id, started, "batch", mode, batch=index, rows=len(entries), moved=len(pending))
            if after_batch:
                after_batch(index)
        with self._snapshot() as conn:
            self._check(conn, plan, set(plan["ids"]), final=True, reverse=reverse)
            with _version_errors():
                versions_move.require_consistent(
                    conn, sorted(versions_move.manifest_contents(plan["versions"])), self.table)
        if result["locators_invalidated"]:
            result["locator_notice"] = LOCATOR_NOTICE
        result["verified"] = True
        return result
