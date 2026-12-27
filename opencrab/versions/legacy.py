"""이관 대상의 옛 일반 행을 같은 SQLite 시점에서 읽고 대조한다(#811 7.2절)."""

from __future__ import annotations

import hashlib
import json
import struct
from collections import Counter
from dataclasses import dataclass, field

from opencrab.common import provenance
from opencrab.pack import write_gate
from opencrab.pack.schema import has_unknown_degree
from opencrab.stores import _source_fts_sqlite
from opencrab.versions.errors import VersionWriteError


def canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def metadata(raw):
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def without_place(props, key, space):
    """노드의 id, 공간을 되풀이한 속성 ``id``와 ``space``를 뺀 사본이다(#1213).

    그래프는 모든 노드의 속성에 둘을 더해 저장한다. 파일과 노드 문서에는 팩이 적었을 때만 있다.
    """
    place = {"id": key, "space": space}
    return {name: value for name, value in props.items() if name not in place or value != place[name]}


# 적재기와 쓰기 도구가 원문 행과 벡터 행에 붙이는 이름. 팩이 적은 뜻이 없어 없어져도 세지 않는다.
_ROW_STAMPS = frozenset({*write_gate.SOURCE_STAMPED, *write_gate.NODE_STAMPED, 'pack', 'node_id', 'space', 'document_id', 'evidence_index',
                         'char_start', 'char_end'})


def _row_attributes(raw, slot, pack):
    """행이 적은 속성의 자리와 값. 자리는 ``(이름, 출처 객체의 필드)``이고 보통 속성의 필드는 ``None``이다."""
    for name, value in metadata(raw).items():
        if name == provenance.KEY and isinstance(value, dict):
            yield from (((name, part), v) for part, v in value.items() if not provenance.is_empty(v))
        elif not (name in _ROW_STAMPS or provenance.is_empty(value) or (name == 'source_id' and value == slot)
                  or (name == 'source' and value in (pack, *provenance.WRITER_NAMES))):
            yield (name, None), value


def _equal(kept, value):
    return json.dumps(kept, sort_keys=True) == json.dumps(value, sort_keys=True)


def _holds(props, place, value):
    """``props``가 같은 이름이나 출처의 새 자리에 같은 값을 적었는지 본다."""
    name, part = place
    origin = provenance.stored(props)
    if part is not None:
        kept = origin.get(part)
        if isinstance(kept, dict) and isinstance(value, dict):  # 옛 이름의 위치를 더해 적은 객체도 남은 것이다.
            return all(k in kept and _equal(kept[k], v) for k, v in value.items())
        return _equal(kept, value)
    kept = props.get(name)
    there, moved = provenance.new_place(name, origin), provenance.as_moved(name, value)
    # 적재기는 원문 행의 목록과 객체를 글로 바꿔 적었다(``normalize.scalar_meta``).
    return (_equal(kept, value) or (isinstance(kept, (list, dict)) and str(kept) == value)
            or (moved is not None and _equal(there, moved)) or (provenance.is_url(there) and there == value))


def _label(place):
    """출력에 적는 이름. 객체의 필드와 같아 보이는 보통 이름은 따옴표로 감싸고, 글로 쓸 수 없는 문자는 이스케이프한다."""
    name, part = place
    if part is not None:
        name = f'{name}.{part}'
    elif name.startswith(f'{provenance.KEY}.'):
        name = json.dumps(name)
    return name.encode('utf-8', 'backslashreplace').decode()


class Slots:
    """읽기 전용 연결에서도 쓰기 가드의 조회 축을 모두 같은 스냅숏으로 제공한다."""

    available = True

    def __init__(self, conn, table, key):
        self.key = key
        self.nodes = [tuple(r) for r in conn.execute(
            'SELECT space_id,node_type,properties FROM graph_nodes WHERE node_id=?', (key,))]
        self.docs = [tuple(r) for r in conn.execute(
            'SELECT space,node_type,properties FROM doc_nodes WHERE node_id=? ORDER BY space', (key,))]
        self.source = conn.execute('SELECT text,metadata,ingested_at FROM doc_sources WHERE source_id=?',
                                   (key,)).fetchone()
        self.vector = conn.execute(f'SELECT document,metadata,pack_id,embedding FROM {table} WHERE node_id=?',
                                   (key,)).fetchone()

    def get_node(self, kind, key):
        return next((metadata(raw) for _, t, raw in self.nodes if t == kind), None)

    def get_nodes_by_id(self, key):
        return [metadata(raw) for _, _, raw in self.nodes]

    def get_node_doc(self, space, key):
        return next(({'properties': metadata(raw)} for s, _, raw in self.docs if s == space), None)

    def foreign_node_ids(self, ids, pack_id, *, graph):
        rows = self.docs + self.nodes if graph else self.docs
        for _, _, raw in rows:
            owner = metadata(raw).get('pack_id')
            if owner and owner != pack_id and self.key in ids:
                return {self.key}
        return set()

    def get_source(self, key):
        return {'metadata': metadata(self.source[1])} if self.source else None

    def get_by_id(self, key):
        return {'metadata': metadata(self.vector[1])} if self.vector else None

    def conflicts(self, key, pack):
        reasons = [write_gate.source_identity_conflict(self, self, source_id=key, pack_id=pack)]
        for space, kind, _ in self.nodes + self.docs or [('', '', '')]:
            reasons.append(write_gate.node_identity_conflict(self, self, self, space=space, node_type=kind,
                                                              node_id=key, pack_id=pack))
        owners = [metadata(raw).get('pack_id') for _, _, raw in self.nodes + self.docs]
        for row in (self.source, self.vector):
            if row:
                owners.append(metadata(row[1]).get('pack_id'))
        if self.vector:
            owners.append(self.vector[2])
        if 'unverifiable' in reasons or any(not owner for owner in owners):
            yield 'legacy_owner_unknown'
        if 'foreign' in reasons or any(owner and owner != pack for owner in owners):
            yield 'legacy_owner_mismatch'


@dataclass
class Legacy:
    key: str
    pack: str
    table: str
    sources: dict = field(default_factory=dict)
    vectors: dict = field(default_factory=dict)
    nodes: list = field(default_factory=list)
    docs: list = field(default_factory=list)
    errors: set = field(default_factory=set)
    removed: list = field(default_factory=list)
    keep: dict = field(default_factory=dict)
    created: tuple | None = None

    @property
    def fingerprint(self):
        return digest([self.sources, self.vectors, self.nodes, self.docs])

    @property
    def retained(self):
        if self.created:
            return digest([self.keep, [self.created], [self.created]])
        return digest([self.keep, [r[:2] for r in self.nodes], [r[:2] for r in self.docs]])

    @property
    def counts(self):
        return {'sources': len(self.sources), 'vectors': len(self.vectors), 'properties': len(self.removed)}

    def lost(self, texts):
        values = [row[0] for row in (*self.sources.values(), *self.vectors.values())] + self.removed
        return [i for i, text in enumerate(values) if text not in texts]

    def attributes_lost(self, contents):
        """전환이 지울 행에만 있는 속성의 이름과 행의 수(#1120). id가 같은 원문 행과 벡터 행은 하나로 센다.

        행의 글을 담은 개정본이 모두 적었거나 남는 노드가 적은 속성은 없어지지 않는다.
        """
        revisions = [(content.properties, set(content.texts())) for content in contents]
        lost = Counter()
        for slot in self.sources.keys() | self.vectors.keys():
            places = set()
            for text, raw, _ in filter(None, (self.sources.get(slot), self.vectors.get(slot))):
                holders = [props for props, texts in revisions if text in texts]
                places.update(place for place, value in _row_attributes(raw, slot, self.pack)
                              if not _holds(self.keep, place, value)
                              and not (holders and all(_holds(props, place, value) for props in holders)))
            lost.update(map(_label, places))
        return dict(sorted(lost.items()))

    def reduce(self, wanted):
        if not self.nodes:
            if self.docs:
                self.errors.add('legacy_row_shared')
            return
        space, kind, raw = self.nodes[0]
        props = metadata(raw)
        if not wanted or wanted[:2] != (space, kind):
            self.errors.add('logical_target_mismatch')
            return
        self.keep = dict(wanted[2])
        for name in ('owner_id', 'created_by'):
            if name in props:
                self.keep[name] = props[name]
        if 'degree' not in self.keep and has_unknown_degree(props):
            self.keep['degree'] = props['degree']  # 입력에 없는 0은 바뀐 값도 없어질 글도 아니다(#1155).
        for index, (row_space, _, raw) in enumerate(self.nodes + self.docs):
            current = metadata(raw)
            if index == 0:
                current.pop("id", None)
                current.pop("space", None)
            else:
                current = without_place(current, self.key, row_space)
            if any(k not in current or canonical(current[k]) != canonical(v) for k, v in self.keep.items()):
                self.errors.add('preserved_row_changed')
            for k, v in current.items():
                if k not in self.keep:
                    self.removed.append(v if isinstance(v, str) else canonical(v))

    def copies(self, conn, texts):
        copies = {text: list(struct.unpack(f'<{len(blob) // 8}f', bytes.fromhex(blob)))
                  for text, _, blob in self.vectors.values()}
        missing = set(texts) - copies.keys()
        if missing:
            for text, blob, raw in conn.execute(
                    f'SELECT document,embedding,metadata FROM {self.table} WHERE pack_id=? ORDER BY node_id',
                    (self.pack,)):
                if text in missing and metadata(raw).get('pack_id') == self.pack:
                    copies[text] = list(struct.unpack(f'<{len(blob) // 4}f', blob))
                    missing.remove(text)
                    if not missing:
                        break
        return copies

    def finish(self, conn, stores):
        """판본 기록과 같은 작업 단위 안에서만 호출한다."""
        from opencrab.versions.owned import check_vector_write

        check_vector_write(conn, self.vectors, inserting=False)
        for key in self.vectors:
            n = conn.execute(f'DELETE FROM {self.table} WHERE node_id=? AND pack_id=?', (key, self.pack)).rowcount
            if n != 1:
                raise VersionWriteError('legacy_changed')
        if self.vectors:
            stores.vec._invalidate_ann_after_write()
        for key in self.sources:
            _source_fts_sqlite.delete_protected(conn, key)
            conn.execute('DELETE FROM doc_source_integrity WHERE source_id=?', (key,))
            n = conn.execute("DELETE FROM doc_sources WHERE source_id=? AND json_extract(metadata,'$.pack_id')=?",
                             (key, self.pack)).rowcount
            if n != 1:
                raise VersionWriteError('legacy_changed')
        if self.removed:
            space, kind, _ = self.nodes[0]
            stores.graph.update_node(self.key, stores.graph.get_node_digest(self.key), kind, self.keep, space)
            for doc_space, doc_kind, _ in self.docs:
                stores.docs.write_version_node_doc(doc_space, doc_kind, self.key, self.keep)


def inspect(conn, table, pack, key, wanted, chunks):
    """원문 id가 연결하는 벡터와 메타데이터로만 연결된 벡터를 모두 확인한다."""
    old = Legacy(key, pack, table)
    sources = {r[0] for r in conn.execute(
        "SELECT source_id FROM doc_sources WHERE CASE WHEN json_valid(metadata) THEN "
        "json_extract(metadata,'$.pack_id')=? AND json_extract(metadata,'$.node_id')=? END "
        "AND source_id NOT IN (SELECT source_id FROM content_sources)", (pack, key))}
    vectors = {r[0] for r in conn.execute(
        f"SELECT node_id FROM {table} WHERE pack_id=? AND CASE WHEN json_valid(metadata) THEN "
        "json_extract(metadata,'$.node_id')=? END", (pack, key))}
    for slot in sorted(sources | vectors | {key}):
        rows = Slots(conn, table, slot)
        old.errors.update(rows.conflicts(slot, pack))
        if slot == key:
            old.nodes, old.docs = rows.nodes, rows.docs
        elif rows.nodes or rows.docs or (slot not in sources and rows.source):
            old.errors.add('legacy_row_shared')
        for row in (rows.source, rows.vector):
            if row and metadata(row[1]).get('node_id') not in (None, key):
                old.errors.add('legacy_row_shared')
        if rows.source:
            old.sources[slot] = tuple(rows.source)
        if rows.vector:
            text, raw, _, blob = rows.vector
            old.vectors[slot] = (text, raw, bytes(blob).hex())
        if slot in chunks:
            old.errors.add('legacy_id_reused')
    old.reduce(wanted)
    return old
