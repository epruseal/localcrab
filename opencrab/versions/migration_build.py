"""판본 이관 입력의 정규화와 보존 대상 대조(#811 7.1절)."""

from __future__ import annotations

import graphlib
import hashlib
from collections import defaultdict
from pathlib import Path

from opencrab.pack import load_versions as loader
from opencrab.pack import normalize
from opencrab.pack.jsonl_io import iter_jsonl
from opencrab.pack.load import _doc_owner_pred, _is_anchor_node
from opencrab.pack.schema import has_unknown_degree
from opencrab.stores._sql_dialect import SQLITE
from opencrab.versions import owned
from opencrab.versions.errors import VersionWriteError
from opencrab.versions.legacy import canonical, digest, metadata, without_place
from opencrab.versions.request import parse_batch


def ordinary_sources(conn, pack):
    return conn.execute('SELECT source_id,text,metadata,ingested_at FROM doc_sources WHERE '
                        + _doc_owner_pred(SQLITE) + ' AND source_id NOT IN (SELECT source_id FROM content_sources) '
                        'ORDER BY source_id', {'pack': pack})


def source_snapshot(conn, pack):
    return {r[0]: digest(list(r)) for r in ordinary_sources(conn, pack)}


def _unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise VersionWriteError('duplicate_input')
        out[key] = value
    return out


def _node(pack, row):
    space, kind, key, props = normalize.transform_node(pack, row)
    return key, (space, kind, without_place(props, key, space))


def _edge(pack, row, nodes):
    src = row.get('source_id') or row['from_id']
    dst = row.get('target_id') or row['to_id']
    label = row.get('label') or row['relation']
    _, rel, _, reverse = normalize.resolve_edge(label, nodes[src][0], nodes[dst][0])
    if reverse:
        src, dst = dst, src
    props = normalize.edge_properties(pack, row, label, nodes[src][0], nodes[dst][0])
    props.update(from_id=src, relation=rel, to_id=dst)
    return (src, rel, dst), props


class Build:
    """한 번 읽은 입력을 계획과 실행이 공유한다. 실행 중 파일을 다시 열지 않는다."""

    def __init__(self, pack, folder):
        self.pack = pack
        path = Path(folder)
        lines = loader._read_lines(path / 'versions.jsonl')
        self.build = loader._common_build(lines)
        rows = [list(iter_jsonl(path / f'{name}.jsonl', missing_ok=True)) for name in ('nodes', 'chunks', 'edges')]
        self.fingerprint = digest([pack, lines, rows])
        self.nodes = _unique(_node(pack, r) for r in rows[0])
        self.chunks = _unique((r['id'], r) for r in rows[1])
        self.edges = _unique(_edge(pack, r, self.nodes) for r in rows[2])
        sources, items = {}, []
        for _, line in lines:
            for name, value in line.get('sources', {}).items():
                if sources.setdefault(name, value) != value:
                    raise VersionWriteError('invalid_request')
            if not isinstance(line['items'], list) or not line['items']:
                raise VersionWriteError('invalid_request')
            items.extend(line['items'])
        self.raw = {'pack_id': pack, 'items': items, 'sources': sources}
        self.time_errors = {}
        # 잘못된 시각도 해당 키의 거부로 보고한다. 대체 입력은 키와 본문 해석에만 쓴다.
        preview = list(items)
        while True:
            try:
                self.parsed = parse_batch({**self.raw, 'items': preview})
                break
            except VersionWriteError as exc:
                if (exc.item is None or exc.item in self.time_errors or
                        exc.error not in ('invalid_time_value', 'invalid_time_zone', 'time_boundary_required')):
                    raise
                self.time_errors[exc.item] = exc.error
                item = items[exc.item]
                version = dict(item['version'])
                version.pop('jurisdiction_time_zone', None)
                preview[exc.item] = {**item, 'version': version, 'time': {}, 'source_dates': {}}
        self.groups = defaultdict(list)
        providers = {}
        for it in self.parsed.items:
            if it.op != 'record' or it.content is None:
                raise VersionWriteError('invalid_request')
            self.groups[it.logical_id].append(it)
            providers[it.logical_id] = it.logical_id
            for sid in it.content.source_ids():
                providers[sid] = it.logical_id
        deps = {key: set() for key in self.groups}
        for it in self.parsed.items:
            refs = [e.get('source_id') for e in it.evidence] + [dst for _, dst, _ in it.content.edges]
            deps[it.logical_id].update(providers[r] for r in refs if r in providers and providers[r] != it.logical_id)
        try:
            self.order = list(graphlib.TopologicalSorter({k: sorted(v) for k, v in deps.items()}).static_order())
        except graphlib.CycleError:
            raise VersionWriteError('migration_dependency_cycle') from None

    def batch(self, key):
        return {**self.raw, 'items': [self.raw['items'][it.index] for it in self.groups[key]]}

    def check_preserved(self, conn, table, old):
        """보존 대상은 쓰지 않는다. 공간별 문서와 벡터를 포함한 전체 행을 승인에 묶는다."""
        pack = self.pack
        registered = owned.pack_owned(conn, pack)
        exclude = set(self.groups) | registered['nodes']
        old_src = {sid for target in old for sid in target.sources} | registered['sources']
        old_vec = {vid for target in old for vid in target.vectors} | registered['sources']
        errors, missing = [], []
        fingerprint = hashlib.sha256()

        def observe(kind, row):
            fingerprint.update(canonical([kind, list(row)]).encode())

        def compare(kind, key, found, expected):
            if expected is None:
                missing.append(digest([kind, key]))
                errors.append(f'preserved_{kind}_missing')
            elif canonical(found) != canonical(expected):
                errors.append(f'preserved_{kind}_changed')

        nodes, chunks, edges = set(), set(), set()
        for row in conn.execute("SELECT node_id,space_id,node_type,properties FROM graph_nodes "
                                "WHERE json_extract(properties,'$.pack_id')=? ORDER BY node_id", (pack,)):
            key, space, kind, raw = row
            if key in exclude:
                continue
            props = metadata(raw)
            observe('node', row)
            nodes.add(key)
            if _is_anchor_node(key, props) and key not in self.nodes:
                continue
            props.pop('owner_id', None)
            props.pop("id", None)
            props.pop("space", None)
            given = self.nodes.get(key)
            if given and 'degree' not in given[2] and has_unknown_degree(props):
                del props['degree']  # 전에 적은 0은 바뀐 값이 아니다(#1155).
            compare('row', key, (space, kind, props), given)
        for row in conn.execute("SELECT * FROM doc_nodes WHERE json_extract(properties,'$.pack_id')=? "
                                "ORDER BY node_id,space", (pack,)):
            key = row['node_id']
            if key not in exclude:
                observe('doc', row)
                if key not in nodes and not _is_anchor_node(key, metadata(row['properties'])):
                    compare('row', key, None, None)
        for row in ordinary_sources(conn, pack):
            key, text, raw, _ = row
            if key in old_src:
                continue
            observe('source', row)
            chunks.add(key)
            supplied = self.chunks.get(key)
            expected = None
            meta = metadata(raw)
            if supplied:
                normalized = normalize.transform_chunk_meta(pack, supplied)
                if not meta.get('pack_id'):
                    # 기존 source 폴백 행은 빌더가 덧붙일 소유 태그 없이 비교한다.
                    normalized.pop('pack_id', None)
                    if 'pack_id' in meta:
                        normalized['pack_id'] = meta['pack_id']
                if 'space' in meta or normalize.raw_chunk_space(supplied):
                    normalized = normalize.with_chunk_space(normalized, normalize.resolve_chunk_space(supplied, meta))
                expected = (supplied['text'], normalized)
            compare('row', key, (text, meta), expected)
        for row in conn.execute(f'SELECT node_id,document,metadata,embedding FROM {table} WHERE pack_id=? '
                                'ORDER BY node_id', (pack,)):
            key, text, raw, blob = row
            if key not in old_vec:
                observe('vector', (key, text, raw, hashlib.sha256(blob).hexdigest()))
                if key not in nodes and key not in chunks and key not in registered['nodes']:
                    compare('row', key, None, None)
        for row in conn.execute("SELECT from_id,relation,to_id,properties FROM graph_edges "
                                "WHERE json_extract(properties,'$.pack_id')=? ORDER BY from_id,relation,to_id", (pack,)):
            key = tuple(row[:3])
            if key[0] in registered['contents']:
                continue
            observe('edge', row)
            edges.add(key)
            compare('edge', key, metadata(row[3]), self.edges.get(key))
        if (set(self.nodes) - nodes - set(self.groups) or set(self.chunks) - chunks or set(self.edges) - edges):
            errors.append('ordinary_addition')
        return {'digest': fingerprint.hexdigest(), 'rows': len(nodes) + len(chunks), 'edges': len(edges),
                'errors': errors, 'missing': missing, 'not_migrated': len(nodes - registered['targets'])}
