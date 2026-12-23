"""저장소 밖의 스크립트가 가져다 쓰는 이름과, 그 이름으로 만든 객체의 이름이 모두 있는지 본다(#1105, #1199).

여기 있는 이름은 이 저장소 안에 부르는 곳이 없어도 지우거나 바꾸지 않는다. 지우거나 바꾸려면 바깥의 스크립트를 먼저
고치고 목록에서 뺀다. 이름의 유무만 본다. 인자가 바뀐 것은 이 시험이 찾지 못하므로 배포 전에 두 판을 견줘 따로 본다.
"""

from __future__ import annotations

import importlib

import pytest

from opencrab.auth import Principal
from opencrab.common.graph_identity import GraphSchemaMigrationRequired
from opencrab.config import Settings
from opencrab.pack.build import Pack
from opencrab.pack.jsonl_io import ShardedAppender
from tests._version_env import VersionEnv

# 모듈과 그 모듈에서 쓰는 이름. 모듈을 통째로 가져가 속성으로 쓰는 이름도 넣는다.
NAMES = {
    "opencrab": "config locking",
    "opencrab.auth": (
        "Principal bootstrap_local_user_idempotent create_user current_principal principal_scope "
        "require_local_principal"
    ),
    "opencrab.common.graph_identity": "EdgeIdentityConflict NodeIdentityConflict",
    "opencrab.common.pack_tags": "LEGACY_PACK_ALIAS_KEY",
    "opencrab.config": "get_settings",
    "opencrab.grammar.validator": "validate_edge validate_node validate_node_properties",
    "opencrab.locking": "file_lock write_lock",
    "opencrab.ontology.builder": "OntologyBuilder",
    "opencrab.pack": "build delete_journal jsonl_io live_data normalize schema",
    "opencrab.pack.build": "ALL_SPACES DEFAULT_OUT_ROOT Pack json",
    "opencrab.pack.cloud": "build_zip",
    "opencrab.pack.delete_journal": "JOURNAL_SCHEMA journal_path load_journal save_journal",
    "opencrab.pack.gates.dangling": "check_pack",
    "opencrab.pack.gates.grammar_fit": (
        "edge_allowed effective_spaces fits predict_grammar_fit resolve_effective_space"
    ),
    "opencrab.pack.gates.score": "grade_pack",
    "opencrab.pack.jsonl_io": (
        "SHARD_LIMIT ShardedAppender _shard_path count_jsonl iter_jsonl iter_jsonl_lines jsonl_exists "
        "logical_sha256 now_iso sha shard_paths slug write_jsonl write_jsonl_sharded"
    ),
    "opencrab.pack.live_data": "require_live_data",
    "opencrab.pack.load": (
        "COUNT_SQL COUNT_SQL_ARGC _batched build_count_sql delete_pack incremental_finalize "
        "live_pack_state load_chunks load_chunks_incremental load_edges load_nodes "
        "load_nodes_incremental pack_live_counts"
    ),
    "opencrab.pack.normalize": (
        "LABEL_SPACE_OVERRIDE REL_MAP REVERSE_RELATIONS _GRAMMAR_NODE_TYPES chroma_safe_meta "
        "flatten_props resolve_chunk_space resolve_edge resolve_node_space_type transform_chunk_meta "
        "transform_node with_chunk_space"
    ),
    "opencrab.pack.ownership": (
        "PackForbiddenError PackNotFoundError create_pack delete_pack_row get_pack set_visibility"
    ),
    "opencrab.pack.schema": "ALLOWED ALL_SPACES FIX KEEP NODE_TYPE_OVERRIDE SPACE_DEFAULT_TYPE TRACE_SRC",
    "opencrab.pack.write_gate": "authorize",
    "opencrab.stores": "factory",
    "opencrab.stores._json": "dump_props",
    "opencrab.stores._single_file": "SharedSqliteFile unit_of_work_for",
    "opencrab.stores._sql_dialect": "SQLITE",
    "opencrab.stores.factory": (
        "_make_kure_embedding_function hold_single_file make_doc_store make_graph_store make_sql_store "
        "make_vector_store"
    ),
    "opencrab.stores.local_graph_store": "LocalGraphStore",
    "opencrab.stores.local_sql_doc_store": "LocalSQLDocStore",
    "opencrab.stores.resilient_embedding": "ResilientEmbeddingFunction",
    "opencrab.stores.sql_store": "SQLStore",
    "opencrab.stores.sqlite_vec_store": "SqliteVecStore",
    "opencrab.versions.owned": "tables_present",
}


@pytest.mark.parametrize(("module", "name"), [(m, n) for m, names in NAMES.items() for n in names.split()])
def test_a_name_used_outside_can_be_imported(module, name):
    """``from module import name``과 같다. 이름은 하위 모듈일 수도 있다."""
    if not hasattr(importlib.import_module(module), name):
        importlib.import_module(f"{module}.{name}")


# 클래스와 그 객체에서 쓰는 이름. 만들 때 정해지는 이름이 있어 객체를 만들어 본다.
MEMBERS = {
    "LocalGraphStore": (
        "_conn _fetch_all _table available ensure_constraints get_edge get_node get_nodes_by_id list_packs "
        "lookup_node_type shared_file upsert_edge upsert_edges_batch upsert_node upsert_nodes_batch"
    ),
    "LocalSQLDocStore": "shared_file upsert_node_doc upsert_source",
    "SqliteVecStore": "_ef available prepare_upsert_vectors shared_file upsert_precomputed upsert_texts",
    "SQLStore": "shared_file",
    "SharedSqliteFile": "connection pack_incarnation validate_pack_writes",
    "Settings": (
        "embed_collection embedding_backend is_local local_data_dir openai_api_base single_sqlite_file sqlite_url "
        "storage_mode vector_backend_resolved vector_collection vector_db_file"
    ),
    "Principal": "user_id",
    "ShardedAppender": "flush write",
    "Pack": (
        "_ek _eskip _ev_of _evidx _nid _space chunks claim community concept edge edges ev lever node nodes now out "
        "outcome policy resource save source_type subject uid validate"
    ),
}


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    folder = tmp_path_factory.mktemp("outside")
    with pytest.MonkeyPatch.context() as patch:
        env = VersionEnv(folder / "store", patch)
        objects = [
            env.graph, env.docs, env.vec, env.sql, env.shared, Settings(LOCAL_DATA_DIR=str(folder / "store")),
            Principal(user_id="u", is_local=True, disabled=False), ShardedAppender(folder / "rows.jsonl"),
            Pack("outside", "바깥", out_root=folder / "packs"),
        ]
        yield {type(item).__name__: item for item in objects}
        env.close()


@pytest.mark.parametrize(("owner", "name"), [(o, n) for o, names in MEMBERS.items() for n in names.split()])
def test_an_object_has_the_name_used_outside(made, owner, name):
    assert hasattr(made[owner], name)


def test_ensure_constraints_only_checks_that_writes_are_possible(made, monkeypatch):
    graph = made["LocalGraphStore"]
    before = list(graph._conn.iterdump())
    assert graph.ensure_constraints() is None and list(graph._conn.iterdump()) == before
    monkeypatch.setattr(graph, "_schema_state", "legacy_migration_required")
    for write in (graph.ensure_constraints, lambda: graph.upsert_node("Topic", "n", {})):
        with pytest.raises(GraphSchemaMigrationRequired, match="^graph schema migration required$"):
            write()
