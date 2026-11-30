from __future__ import annotations

import json
import os

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.ontology.builder import OntologyBuilder, store_write_failures
from opencrab.ontology.query import HybridQuery
from opencrab.pack import load
from opencrab.pack.ownership import create_pack
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.stores.sql_store import SQLStore
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from tests._vec_helpers import MockEF

PACK = 'rule-probe'

def write(path, rows):
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
    return path


@pytest.mark.parametrize("layout", ["five", "single"])
@pytest.mark.parametrize("first", ["fresh", "incremental"])
def test_rule_body_survives_loads(tmp_path, monkeypatch, layout, first):
    root = tmp_path
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", os.devnull)
    d = root / f'{layout}-{first}'
    d.mkdir(parents=True)
    monkeypatch.setenv('LOCAL_DATA_DIR', str(d))
    shared = None
    if layout == 'single':
        from scripts.probe_single_db_crash import _supported_single_fixture

        shared = SharedSqliteFile(str(_supported_single_fixture(d, dim=32)))
    kw = {'shared': shared} if shared else {}
    def db(name):
        return str(d / ('single.db' if shared else name))
    sql = SQLStore('sqlite:///' + db('registry.db'), **kw)
    docs = LocalSQLDocStore(db('docs.db'), **kw)
    graph = LocalGraphStore(db('graph.db'), **kw)
    vec = SqliteVecStore(db('vectors.db'), embedding_function=MockEF(32), dim=32, **kw)
    user = create_user(sql, 'probe-owner', is_local=True)
    create_pack(sql, user, PACK)
    builder = OntologyBuilder(graph, docs, sql, vec)
    nodes = [
        {'id': 'doc', 'space': 'resource', 'node_type': 'Document', 'label': 'source document'},
        {'id': 'claim', 'space': 'claim', 'node_type': 'Claim', 'label': 'short claim label'},
        {'id': 'policy', 'space': 'policy', 'node_type': 'Policy', 'label': 'short policy label'},
        {'id': 'evidence', 'space': 'evidence', 'node_type': 'Evidence', 'label': 'support excerpt'},
    ]
    bodies = {'claim': 'alpha claim rule body', 'policy': 'beta policy rule body', 'evidence': 'gamma evidence excerpt'}
    chunks = [{'id': nid, 'document_id': 'doc', 'text': text,
               'metadata': {'space': nid, 'evidence_index': index}}
              for index, (nid, text) in enumerate(bodies.items(), 1)]
    nf = write(d / 'nodes.jsonl', nodes)
    cf = write(d / 'chunks.jsonl', chunks)
    records = []
    def snapshot(stage):
        rows = {}
        for nid, text in bodies.items():
            v = vec.get_by_id(nid)
            source = docs.get_source(nid)
            assert v is not None and v['document'] == text, (stage, nid, v)
            assert v['metadata']['space'] == nid, (stage, nid, v)
            assert source['text'] == text and source['metadata']['space'] == nid, source
            hits = vec.query(text, n_results=1, where={'space': nid})
            assert hits[0]['id'] == nid and hits[0]['document'] == text, hits
            rows[nid] = {'document': v['document'], 'metadata': v['metadata'],
                         'source_metadata': source['metadata'], 'hit_id': hits[0]['id']}
        records.append({'stage': stage, 'rows': rows})
    def incremental():
        state = load.live_pack_state(PACK, graph, docs, vec)
        nr = load.load_nodes_incremental(PACK, nf, builder, {}, state['nodes'], graph, docs,
                                         state['doc_node_spaces'], vec=vec, sql=sql)
        cr = load.load_chunks_incremental(PACK, cf, vec, docs, state['chunks'], sql=sql)
        assert nr[4] == cr[4] == 0, (nr, cr)
        return {'nodes': list(nr[:5]), 'chunks': list(cr[:5])}
    try:
        with principal_scope(Principal(user_id=user, is_local=True, disabled=False)):
            if first == 'fresh':
                assert load.load_nodes(PACK, nf, builder, {})[2] == 0
                node_vectors = {nid: vec.get_by_id(nid) for nid in bodies}
                assert all(v['document'] != bodies[nid] for nid, v in node_vectors.items())
                assert load.load_chunks(PACK, cf, vec, docs, sql=sql) == (3, 0)
                records.append({'stage': 'node-before-chunk', 'rows': node_vectors})
            else:
                records.append({'stage': 'first-incremental', 'counts': incremental()})
            snapshot('after-first-load')
            for nid, relation in [('claim', 'supports'), ('policy', 'cites')]:
                src, dst = ('evidence', nid) if nid == 'claim' else (nid, 'evidence')
                receipt = builder.add_edge('evidence' if nid == 'claim' else nid, src, relation,
                                           nid if nid == 'claim' else 'evidence', dst, pack_id=PACK)
                assert not store_write_failures(receipt['stores']), receipt
            query = HybridQuery(vec, graph, doc_store=docs)
            for nid in ['claim', 'policy']:
                hits = query._vector_search(bodies[nid], [nid], 1, pack_ids=[PACK])
                assert len(hits) == 1 and hits[0].node_id == nid, hits
                expanded = query._graph_expand([hits[0].node_id], 1, 10, pack_ids=[PACK])
                proofs = [r for r in expanded if r.node_id == 'evidence']
                assert len(proofs) == 1, expanded
                proof = proofs[0]
                assert proof.graph_context['anchor_id'] == nid, proof
                stored = graph.get_node('Evidence', 'evidence')
                assert stored is not None and stored['space'] == 'evidence', stored
                records.append({'stage': 'depth-one-proof', 'rule_anchor': nid,
                                'context': proof.graph_context, 'proof_space': stored['space']})
            for node in nodes:
                if node['id'] in ['claim', 'policy']:
                    node['label'] += ' revised'
            write(nf, nodes)
            records.append({'stage': 'changed-node-incremental', 'counts': incremental()})
            snapshot('after-changed-node')
            records.append({'stage': 'repeat-incremental', 'counts': incremental()})
            snapshot('after-repeat')
    except Exception as exc:
        records.append({'stage': 'exception', 'type': type(exc).__name__, 'message': str(exc)})
    finally:
        for store in [graph, docs, vec, sql]:
            store.close()
    print(json.dumps({'layout': layout, 'first': first, 'records': records}, ensure_ascii=False), flush=True)
    assert not any(row['stage'] == 'exception' for row in records), records

