"""벡터 축 쓰기 경로 목록 시험(#808 계약 10.4절, W-T20).

SQLite ``vec0``는 트리거를 받지 않는다. 그래서 벡터를 쓰거나 지우는 모든 위치를 정적으로 모으고, 각 위치를
"판본 소유 id 검사를 거침"(``checked:``) 또는 "판본 행에 닿지 않음"(``untouched:`` 이유)으로 분류한다.
수집기는 ``tests/_vector_sink_scan.py``다. 값의 첫 칸은 그 위치의 근거 목록 지문이다. 허용 함수 안에
문장 하나만 더해도 지문이 바뀌어 이 시험이 다시 분류를 요구한다. 지문은
``scripts``가 아니라 이 시험의 ``_regenerate`` 출력으로 갱신한다.
"""

from __future__ import annotations

import ast

import pytest

from tests._vector_sink_scan import REPO, call_sites, classify_sql, fingerprint

ALLOWED: dict[tuple[str, str, str], tuple[str, str]] = {
    ('opencrab/mcp/http_app.py', 'mcp_delete', 'vector_method'): ('128a110318afe9aa', 'untouched: FastAPI route decorator, not a vector store'),
    ('opencrab/ontology/builder.py', '_write_node_legs', 'vector_method'): ('f16aef13ed0b2057', 'checked: calls a vector store method that runs _require_version_free'),
    ('opencrab/ontology/query.py', 'ingest', 'vector_method'): ('121f452756306b78', 'checked: calls a vector store method that runs _require_version_free'),
    ('opencrab/pack/audit.py', '__init__', 'vector_sql'): ('9d06d29c5d3d6ee7', 'untouched: 읽기 전용(mode=ro) 연결의 SELECT, PRAGMA와 읽기 트랜잭션이다. 벡터 행을 쓰지 않는다.'),
    ('opencrab/pack/audit.py', '_data_versions', 'vector_sql'): ('8415d69bd6c6d1c0', 'untouched: 읽기 전용(mode=ro) 연결의 SELECT, PRAGMA와 읽기 트랜잭션이다. 벡터 행을 쓰지 않는다.'),
    ('opencrab/pack/audit.py', '_reading', 'vector_sql'): ('a8402858d4f1e1d2', 'untouched: 읽기 전용(mode=ro) 연결의 SELECT, PRAGMA와 읽기 트랜잭션이다. 벡터 행을 쓰지 않는다.'),
    ('opencrab/pack/audit.py', '_spaces', 'vector_sql'): ('3b863b430823e5f3', 'untouched: 읽기 전용(mode=ro) 연결의 SELECT, PRAGMA와 읽기 트랜잭션이다. 벡터 행을 쓰지 않는다.'),
    ('opencrab/pack/delete_plan.py', '_left_behind', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: 계획과 삭제 트랜잭션 안의 확인에 쓰는 SELECT와 읽기 트랜잭션이다. 벡터 행을 쓰지 않는다.'),
    ('opencrab/pack/delete_plan.py', '_scope', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: 계획과 삭제 트랜잭션 안의 확인에 쓰는 SELECT와 읽기 트랜잭션이다. 벡터 행을 쓰지 않는다.'),
    ('opencrab/pack/delete_plan.py', 'apply', 'vector_method'): ('6197595503f01ee2', 'checked: load.delete_pack과 load.delete_unregistered_pack을 부른다. 벡터 행은 그 삭제 트랜잭션이 지운다.'),
    ('opencrab/pack/delete_plan.py', 'plan', 'vector_sql'): ('a8402858d4f1e1d2', 'untouched: 계획과 삭제 트랜잭션 안의 확인에 쓰는 SELECT와 읽기 트랜잭션이다. 벡터 행을 쓰지 않는다.'),
    ('opencrab/pack/delete_plan.py', 'read', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: 계획과 삭제 트랜잭션 안의 확인에 쓰는 SELECT와 읽기 트랜잭션이다. 벡터 행을 쓰지 않는다.'),
    ('opencrab/pack/fork.py', '__init__', 'vector_sql'): ('399d1ca472e905e7', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/pack/fork.py', '_import_vectors', 'vector_method'): ('3c31869b7455c87c', 'checked: calls a vector store method that runs _require_version_free; version vectors are written by the version path (#844)'),
    ('opencrab/pack/fork.py', 'close', 'vector_sql'): ('587fa628a9fe4642', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/pack/load.py', '_apply_single_file_delete', 'vector_sql'): ('a994910d21f1e825', 'checked: delete_pack_versions removes the pack version rows first in the same transaction'),
    ('opencrab/pack/load.py', '_atomic_delete_registry', 'vector_sql'): ('a6706f29599690c0', 'untouched: registry, journal or non-vector table statement'),
    ('opencrab/pack/load.py', '_delete_pack_vectors', 'vector_sql'): ('cae140c82665bfb1', 'checked: 단일 SQLite는 별도 경로를 쓴다. PostgreSQL은 _vector_write_connection에서 보호 트리거를 확인한다.'),
    ('opencrab/pack/load.py', '_independent_single_file_delete_keys', 'vector_sql'): ('f7164f015e9496a5', 'untouched: dynamic SELECT of delete keys'),
    ('opencrab/pack/load.py', '_live_vec_ids', 'vector_sql'): ('fc7ec06bb2153be2', 'untouched: dynamic SELECT of vector ids'),
    ('opencrab/pack/load.py', '_loader_shared_entry', 'vector_sql'): ('bd878a920d8f4708', 'untouched: registry, journal or non-vector table statement'),
    ('opencrab/pack/load.py', '_other_vector_collections', 'vector_sql'): ('61303e8b7ec6259f', 'untouched: 설정 밖 벡터 표에 팩의 행이 있는지 보는 PRAGMA와 SELECT다. 벡터 행을 쓰지 않는다.'),
    ('opencrab/pack/load.py', '_reserve_single_file_delete', 'vector_sql'): ('95e45a9d1f661085', 'untouched: registry, journal or non-vector table statement'),
    ('opencrab/pack/load.py', '_resume_single_file_delete', 'vector_sql'): ('50b521a82ce2d1b5', 'untouched: dynamic SELECT of the delete journal'),
    ('opencrab/pack/load.py', '_single_file_delete_history_references', 'vector_sql'): ('b1cb323dab4315df', 'untouched: dynamic SELECT of history'),
    ('opencrab/pack/load.py', '_vec_meta_update', 'vector_sql'): ('118fe896fbb4247c', 'checked: SQLite는 owned_source_ids로 판본 행을 건너뛴다. PostgreSQL은 _vector_write_connection에서 보호 트리거를 확인한다.'),
    ('opencrab/pack/load.py', 'delete_vectors', 'vector_method'): ('0334d4f00eac8c76', 'checked: calls a vector store method that runs _require_version_free'),
    ('opencrab/pack/load.py', 'flush', 'vector_method'): ('532eea4d159fae27', 'checked: calls a vector store method that runs _require_version_free'),
    ('opencrab/pack/load.py', 'flush_single', 'vector_method'): ('532eea4d159fae27', 'checked: calls a vector store method that runs _require_version_free'),
    ('opencrab/pack/load.py', 'incremental_finalize', 'vector_method'): ('0334d4f00eac8c76', 'checked: calls a vector store method that runs _require_version_free'),
    ('opencrab/pack/load.py', 'load_chunks_incremental', 'vector_meta'): ('1b753286bd6ec189', 'checked: reserved ids are skipped first, and _vec_meta_update skips version-owned ids'),
    ('opencrab/pack/load.py', 'pack_live_counts', 'vector_sql'): ('53a68404104a0daa', 'untouched: dynamic SELECT COUNT'),
    ('opencrab/pack/move.py', '_snapshot', 'vector_sql'): ('a8402858d4f1e1d2', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/pack/move.py', '_validate_manifest', 'vector_sql'): ('73ae57b098d38d48', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/pack/move.py', '_write', 'vector_sql'): ('8e6533a5c8200091', 'checked: version-owned vectors go to versions.move.move_protected_vector; the batch re-checks the version closure and runs the pre-commit check (#843)'),
    ('opencrab/pack/repair.py', '_write', 'vector_method'): ('38d41eaa4a4ad5ac', 'checked: 판본 소유 id는 계획과 잠금 안에서 거른다(version_owned). 벡터 저장소 메서드도 _require_version_free를 거친다.'),
    ('opencrab/pack/repair.py', 'one', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: 계획과 잠금 안의 확인에 쓰는 SELECT와 읽기 트랜잭션이다. 벡터 행을 쓰지 않는다.'),
    ('opencrab/pack/repair.py', 'plan', 'vector_sql'): ('a8402858d4f1e1d2', 'untouched: 계획과 잠금 안의 확인에 쓰는 SELECT와 읽기 트랜잭션이다. 벡터 행을 쓰지 않는다.'),
    ('opencrab/stores/_single_file.py', '_require_unshadowed_storage', 'vector_sql'): ('398ccb7f2afac8bc', 'untouched: shared unit control, registry, journal or schema statement; no vector row write'),
    ('opencrab/stores/_single_file.py', '_unit_of_work', 'vector_sql'): ('930a777039908789', 'untouched: shared unit control, registry, journal or schema statement; no vector row write'),
    ('opencrab/stores/_single_file.py', 'joined_tx', 'vector_sql'): ('74f39223d23adba1', 'untouched: shared unit control, registry, journal or schema statement; no vector row write'),
    ('opencrab/stores/_single_file.py', 'new_conn', 'vector_sql'): ('a12cbdaa0ad330c0', 'untouched: shared unit control, registry, journal or schema statement; no vector row write'),
    ('opencrab/stores/_single_file.py', 'pack_incarnation', 'vector_sql'): ('513bdc3ba5724d44', 'untouched: shared unit control, registry, journal or schema statement; no vector row write'),
    ('opencrab/stores/_single_file.py', 'read_snapshot', 'vector_sql'): ('7d3d420f9dde508f', 'untouched: shared unit control, registry, journal or schema statement; no vector row write'),
    ('opencrab/stores/_single_file.py', 'read_transaction', 'vector_sql'): ('399d1ca472e905e7', 'untouched: read-only connection and read transaction for version reads; no vector row write'),
    ('opencrab/stores/_single_file.py', 'require_source_tables', 'vector_sql'): ('af1d8623bb3d4fdf', 'untouched: schema read for the source table check; no vector row write'),
    ('opencrab/stores/_single_file.py', 'require_write_layout', 'vector_sql'): ('5c79949f0703748a', 'untouched: shared unit control, registry, journal or schema statement; no vector row write'),
    ('opencrab/stores/_sqlite_base.py', '_exec', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: graph and document store executor; vector rows use the vector store'),
    ('opencrab/stores/_sqlite_base.py', '_new_conn', 'vector_sql'): ('a12cbdaa0ad330c0', 'untouched: graph and document store executor; vector rows use the vector store'),
    ('opencrab/stores/_sqlite_base.py', '_tx', 'vector_sql'): ('b665f6e8b9d0de63', 'untouched: graph and document store executor; vector rows use the vector store'),
    ('opencrab/stores/local_sql_doc_store.py', '_exec_node_write', 'vector_sql'): ('595c7ba7d4ec2b2a', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', '_exec_scoped_write_many', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', '_exec_write', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', '_fetch_all', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', '_fetch_one', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', '_init_db', 'vector_sql'): ('cff755013b7c1bbc', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', '_keyword_ranked', 'vector_sql'): ('a8402858d4f1e1d2', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', '_node_bm25_drain_tx', 'vector_sql'): ('930a777039908789', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', '_node_bm25_try_drain', 'vector_sql'): ('6dbd296942360d78', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', '_ensure_source_change_log', 'vector_sql'): ('930a777039908789', 'untouched: opens the write transaction that creates the source change log (#955)'),
    ('opencrab/stores/local_sql_doc_store.py', '_write_source_state', 'vector_sql'): ('bc2145ecb0ccdf25', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', '_prepare_node_bm25_rebuild', 'vector_sql'): ('3fec22057ba0a338', 'untouched: drops only the node BM25 index triggers and reads the catalog'),
    ('opencrab/stores/local_sql_doc_store.py', 'delete_sources_with_state', 'vector_sql'): ('6f7fb2051a4638e9', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', 'log_event', 'vector_sql'): ('a7cba4cb67bbef8b', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', 'node_bm25_search', 'vector_sql'): ('a8402858d4f1e1d2', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', 'node_bm25_verify', 'vector_sql'): ('a8402858d4f1e1d2', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', 'rewrite_source_metadata', 'vector_sql'): ('59d1f2299f278b9e', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/local_sql_doc_store.py', 'write_version_node_doc', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: document table statement; DB triggers guard version-owned document rows'),
    ('opencrab/stores/pg_vector_store.py', '_ensure_schema', 'vector_sql'): ('1a715b324e238c2e', 'untouched: 확장, 벡터 표와 색인을 준비한다.'),
    ('opencrab/stores/pg_vector_store.py', '_upsert_vectors', 'vector_sql'): ('54b8340b6811a2a6', 'checked: _pg_connection이 INSERT와 UPDATE 전에 판본 보호 트리거를 확인한다.'),
    ('opencrab/stores/pg_vector_store.py', 'add_texts', 'vector_sql'): ('ff556e037a1d5f1a', 'checked: _pg_connection이 추가 전에 판본 보호 트리거를 확인한다.'),
    ('opencrab/stores/pg_vector_store.py', 'delete', 'vector_sql'): ('89bb7d23e4439e6c', 'checked: _pg_connection이 삭제 전에 판본 보호 트리거를 확인한다.'),
    ('opencrab/stores/pg_vector_store.py', 'import_vectors', 'vector_sql'): ('ff556e037a1d5f1a', 'checked: _pg_connection이 반입 전에 판본 보호 트리거를 확인한다.'),
    ('opencrab/stores/pg_vector_store.py', 'query', 'vector_sql'): ('1d3ecb63f6349e4e', 'untouched: 검색 설정을 바꾸고 벡터를 읽는다.'),
    ('opencrab/stores/pg_vector_store.py', '_version_query', 'vector_sql'): ('6ec27af6fbba43ad', 'untouched: 판본 검색의 읽기 전용 스냅숏에서 검색 설정을 바꾸고 벡터를 읽는다(#882).'),
    ('opencrab/stores/pg_vector_store.py', 'reset_collection', 'vector_sql'): ('e364d98c2276eef8', 'checked: _pg_connection이 전체 삭제 전에 판본 보호 트리거를 확인한다.'),
    ('opencrab/stores/sqlite_vec_store.py', '_ann_cache_fresh', 'vector_sql'): ('8415d69bd6c6d1c0', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/stores/sqlite_vec_store.py', '_ann_lineage', 'vector_sql'): ('4806ff831cbb51c6', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/stores/sqlite_vec_store.py', '_configure_connection', 'vector_sql'): ('3fb0d11e1ded7901', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/stores/sqlite_vec_store.py', '_data_version', 'vector_sql'): ('8415d69bd6c6d1c0', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/stores/sqlite_vec_store.py', '_detect_bit_column', 'vector_sql'): ('2f7a0e8def5a81c1', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/stores/sqlite_vec_store.py', '_init_db', 'vector_sql'): ('321505511b6e6a55', 'untouched: CREATE of the vector table'),
    ('opencrab/stores/sqlite_vec_store.py', '_matching_rows', 'vector_sql'): ('a8402858d4f1e1d2', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/stores/sqlite_vec_store.py', '_obtain_ann_cache', 'vector_sql'): ('a8402858d4f1e1d2', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/stores/sqlite_vec_store.py', '_open_snapshot', 'vector_sql'): ('a8402858d4f1e1d2', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/stores/sqlite_vec_store.py', '_pack_rows_in_shadow', 'vector_sql'): ('e553905a0997a334', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/stores/sqlite_vec_store.py', '_table_has_pack', 'vector_sql'): ('a1c6a38c3ff71ed7', 'untouched: reads the chunk table or the vector table for one pack (#920)'),
    ('opencrab/stores/sqlite_vec_store.py', '_vec0_layout', 'vector_sql'): ('4d2f9acdca2c0712', 'untouched: connection setup, schema read or read snapshot statement'),
    ('opencrab/stores/sqlite_vec_store.py', 'add_texts', 'vector_sql'): ('e1ec70d75bc358cd', 'checked: the sqlite-vec method runs _require_version_free before it writes'),
    ('opencrab/stores/sqlite_vec_store.py', 'delete', 'vector_sql'): ('87532f93c155fc7f', 'checked: the sqlite-vec method runs _require_version_free before it writes'),
    ('opencrab/stores/sqlite_vec_store.py', 'import_vectors', 'vector_sql'): ('e1ec70d75bc358cd', 'checked: the sqlite-vec method runs _require_version_free before it writes'),
    ('opencrab/stores/sqlite_vec_store.py', 'reset_collection', 'vector_sql'): ('aa9737aa4399a424', 'untouched: refuses a single SQLite file'),
    ('opencrab/stores/sqlite_vec_store.py', 'upsert_precomputed', 'vector_sql'): ('f11491a23c9406eb', 'checked: the sqlite-vec method runs _require_version_free before it writes'),
    ('opencrab/versions/admin.py', '_connect_write', 'vector_sql'): ('daf8fd5a565a4134', 'untouched: connection setup for the maintenance commands; no vector row write'),
    ('opencrab/versions/admin.py', '_maintenance', 'vector_sql'): ('399d1ca472e905e7', 'untouched: read-only connection and read transaction for the refusal checks before the write connection opens; no vector row write'),
    ('opencrab/versions/admin.py', '_rows', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: read-only source reader for verify --as; its write methods raise'),
    ('opencrab/versions/admin.py', '_verify_path', 'vector_sql'): ('399d1ca472e905e7', 'untouched: read-only connection and read transaction for verify; no vector row write'),
    ('opencrab/versions/admin.py', 'cursor', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: SQLite 검증 질의와 digest에 필요한 행만 읽는다.'),
    ('opencrab/versions/admin.py', 'install_apply', 'vector_sql'): ('23b168abda51663b', 'untouched: version schema DDL, the record_tx seq 0 row and the record clock row under the maintenance locks; no vector row write'),
    ('opencrab/versions/admin.py', 'install_plan', 'vector_sql'): ('cc6349556ddb9831', 'untouched: read-only connection and read transaction for the install plan'),
    ('opencrab/versions/admin.py', 'rotate_apply', 'vector_sql'): ('23b168abda51663b', 'untouched: record clock epoch update under the maintenance locks; no vector row write'),
    ('opencrab/versions/admin.py', 'rotate_epoch', 'vector_sql'): ('14913c1b42503d78', 'untouched: updates the record clock epoch only'),
    ('opencrab/versions/admin.py', 'rotate_plan', 'vector_sql'): ('cc6349556ddb9831', 'untouched: read-only connection and read transaction for the rotate plan'),
    ('opencrab/versions/admin.py', 'rotate_staged_copy', 'vector_sql'): ('4c2f39695372a262', 'untouched: record clock epoch update and checkpoint of an unpublished restore copy'),
    ('opencrab/versions/admin_pg.py', '_fetch_all', 'vector_sql'): ('b27da6e4d5ba2fdb', 'untouched: verify --as의 읽기 전용 트랜잭션에서 문서 목록을 읽는다.'),
    ('opencrab/versions/admin_pg.py', '_fetch_one', 'vector_sql'): ('b27da6e4d5ba2fdb', 'untouched: verify --as의 읽기 전용 트랜잭션에서 문서 한 행을 읽는다.'),
    ('opencrab/versions/admin_pg.py', '_history', 'vector_sql'): ('2b0f8f92515960d5', 'untouched: record_tx 이력과 순번 0 행의 유무를 조회한다.'),
    ('opencrab/versions/admin_pg.py', '_lock', 'vector_sql'): ('69fbc35ef562b107', 'untouched: 정비 잠금과 대기 시간만 설정한다.'),
    ('opencrab/versions/admin_pg.py', '_table_exists', 'vector_sql'): ('fcb48451ec83913a', 'untouched: 카탈로그에서 표의 존재를 확인한다.'),
    ('opencrab/versions/admin_pg.py', '_vector_columns_ok', 'vector_sql'): ('5017be176e7d7268', 'untouched: 카탈로그에서 벡터 표의 열과 기본 키를 확인한다.'),
    ('opencrab/versions/admin_pg.py', '_vector_schema', 'vector_sql'): ('6b79eecbdd19b24f', 'untouched: pgvector 확장의 스키마를 조회한다.'),
    ('opencrab/versions/admin_pg.py', '_verify_conn', 'vector_sql'): ('fc2260e18df04f9e', 'untouched: 판본 검증 중 record_clock을 읽는다.'),
    ('opencrab/versions/admin_pg.py', '_version_rows', 'vector_sql'): ('fbaa2950f8b9bd33', 'untouched: 해제 전에 판본 표의 행 수를 읽는다.'),
    ('opencrab/versions/admin_pg.py', 'count', 'vector_sql'): ('02784cccb0a10f42', 'untouched: 예약 id 행 수를 팩별로 집계한다.'),
    ('opencrab/versions/admin_pg.py', 'cursor', 'vector_sql'): ('b27da6e4d5ba2fdb', 'untouched: PostgreSQL 검증 질의와 digest에 필요한 행만 읽는다.'),
    ('opencrab/versions/admin_pg.py', 'install_apply', 'vector_sql'): ('e0d13abbcb90e3e6', 'untouched: 판본 스키마 설치 후 record_clock의 마지막 순번을 읽는다.'),
    ('opencrab/versions/admin_pg.py', 'other_sessions', 'vector_sql'): ('15df360828560932', 'untouched: 같은 DB에 연결된 다른 세션을 조회한다.'),
    ('opencrab/versions/admin_pg.py', 'reserved_counts', 'vector_sql'): ('214084f308762674', 'untouched: 메타데이터에 예약 id가 있는 행 수를 집계한다.'),
    ('opencrab/versions/admin_pg.py', 'rotate_apply', 'vector_sql'): ('0664f9548b57f17c', 'untouched: record_clock의 epoch만 바꾸고 확인한다.'),
    ('opencrab/versions/admin_pg.py', 'uninstall_apply', 'vector_sql'): ('662053e2eb29c278', 'untouched: 판본 객체 해제 전에 적재 기록 표를 잠그고 행 수를 읽는다.'),
    ('opencrab/versions/admin_pg.py', 'uninstall_plan', 'vector_sql'): ('8f7d9de7a9cab565', 'untouched: 해제 계획에서 적재 기록 수를 조회한다.'),
    ('opencrab/versions/admin_pg.py', 'verify', 'vector_sql'): ('f7b83bf063d9c33d', 'untouched: 읽기 전용 스냅숏을 내보낸다.'),
    ('opencrab/versions/move.py', '_rows', 'vector_sql'): ('839badf9f2739198', 'untouched: dynamic SELECT of version tables'),
    ('opencrab/versions/move.py', 'bump_member_gen', 'vector_sql'): ('94253394d60aade9', 'untouched: registry, journal or non-vector table statement'),
    ('opencrab/versions/move.py', 'mismatches', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: dynamic SELECT of version tables and vector rows'),
    ('opencrab/versions/move.py', 'move_protected_vector', 'vector_sql'): ('5b2c8b194dced5c8', 'checked: the protected vector move itself; it requires the version pack to be the new partition and the same embedding and document (#843)'),
    ('opencrab/versions/move.py', 'move_targets', 'vector_sql'): ('8ee2c71fa984a06b', 'untouched: updates logical_targets, not vector rows; the CASCADE moves versions'),
    ('opencrab/versions/owned.py', '_subset', 'vector_sql'): ('8a3836f8f2cd8c28', 'untouched: dynamic SELECT of version tables'),
    ('opencrab/versions/owned.py', 'delete_pack_versions', 'vector_sql'): ('4edeaa0d4e405a41', 'untouched: deletes version tables and the loader build row, not vector rows, under the pending delete operation'),
    ('opencrab/pack/load.py', 'delete_pack', 'vector_method'): ('138c4e75f1849bd4', 'checked: 판본 설치 저장소는 팩 단위 트랜잭션에서 삭제한다.'),
    ('opencrab/versions/pg_delete.py', '_components', 'vector_sql'): ('2f4ae3cddbf6cf37', 'checked: 같은 트랜잭션에서 판본을 지운 뒤에 해당 팩의 벡터만 지운다.'),
    ('opencrab/versions/pg_delete.py', '_history', 'vector_sql'): ('7af99fb8197046f9', 'untouched: 판본 이력과 적재 기록만 지운다.'),
    ('opencrab/versions/pg_delete.py', 'delete', 'vector_sql'): ('84eaed76c6cb94f4', 'checked: 소유 확인 뒤 트랜잭션 삭제 표식을 두고 판본과 구성 행을 지운다.'),
    ('opencrab/versions/pg_write.py', '_build', 'vector_sql'): ('5eaa37a74a2316ec', 'untouched: 적재 빌드만 기록한다.'),
    ('opencrab/versions/pg_write.py', 'incarnation', 'vector_sql'): ('a6493525ba5fc25c', 'untouched: 팩 세대를 읽고 잠근다.'),
    ('opencrab/versions/pg_write.py', 'writing', 'vector_sql'): ('891d93694a84a2c4', 'untouched: 기록 시계 행을 잠근다.'),
    ('opencrab/versions/pg_schema.py', '_rows', 'vector_sql'): ('5a85728cf8e77e74', 'untouched: 스키마 판정에 필요한 카탈로그와 기록 상태를 읽는다.'),
    ('opencrab/versions/pg_schema.py', 'install', 'vector_sql'): ('c274a1f28c854f77', 'untouched: 판본 객체를 만들고 기록 순번 0과 시계를 초기화한다.'),
    ('opencrab/versions/pg_schema.py', 'protect_vector_table', 'vector_sql'): ('ac68bf1a0b71c9a0', 'untouched: 벡터 행을 바꾸지 않고 보호 트리거만 만든다.'),
    ('opencrab/versions/pg_schema.py', 'uninstall', 'vector_sql'): ('68fd6a41618865be', 'untouched: 판본 트리거, 함수와 판본 표를 제거하고 벡터 표와 행은 남긴다.'),
    ('opencrab/versions/write.py', '_write_content', 'vector_method'): ('7c63ccc3856fc05e', 'checked: the version write itself, under the open record marker'),
    ('scripts/backfill_space.py', '_failure_report', 'vector_sql'): ('0f875dee9b5a7264', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/backfill_space.py', '_inc', 'vector_sql'): ('fef4eb2a0f7d94e4', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/backfill_space.py', '_limited_cursor', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/backfill_space.py', '_next_held_occurrence', 'vector_sql'): ('36acf81ade11174e', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/backfill_space.py', '_note_report', 'vector_sql'): ('2e29a42db5754286', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/backfill_space.py', '_plan_state', 'vector_sql'): ('4362e6fee4ccd133', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/backfill_space.py', '_run_dry_run', 'vector_sql'): ('6d929211f2af51e7', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/backfill_space.py', '_scan_apply_state', 'vector_sql'): ('4ce6ee25ada11d84', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/backfill_space.py', '_state_inc', 'vector_sql'): ('2a35034be239aaa2', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/backfill_space.py', '_write_batches', 'vector_sql'): ('23b168abda51663b', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/backfill_space.py', '_write_one_batch', 'vector_sql'): ('7b01fd67454daed0', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/backfill_space.py', '_write_state_batches', 'vector_sql'): ('8c9c8fd647786ab6', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/backfill_space.py', '_write_state_one_batch', 'vector_sql'): ('11e18ebf413fa76f', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/backfill_space.py', 'reconcile_state', 'vector_sql'): ('fac471cca0f591b6', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/bench_single_db.py', 'billing_probe_loop', 'vector_sql'): ('bb04469ecf07f9b4', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/bench_single_db.py', 'cmd_latency', 'vector_sql'): ('7094db50d7f35db1', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/bench_single_db.py', 'cmd_maintenance', 'vector_sql'): ('4e824b2375f1f457', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/bench_single_db.py', 'cte', 'vector_sql'): ('1dd1e28aff45641e', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/bench_single_db.py', 'restore_copy', 'vector_method'): ('8fc40b88f0024a66', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/bench_single_db.py', 'restore_copy', 'vector_sql'): ('9a6b319baa731496', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/bench_single_db.py', 'writer_loop', 'vector_method'): ('fe3cfe61354e3a36', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/cleanup_openclaw_heartbeat_493.py', '_begin_write', 'vector_sql'): ('41999f5d511f78bc', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/cleanup_openclaw_heartbeat_493.py', '_delete_document', 'vector_sql'): ('a233f5360f511a1d', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/cleanup_openclaw_heartbeat_493.py', '_delete_graph', 'vector_sql'): ('f2c8898739a2a6d0', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/cleanup_openclaw_heartbeat_493.py', '_delete_vector', 'vector_sql'): ('c7bf118249d624d2', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/cleanup_openclaw_heartbeat_493.py', '_ensure_vector_table', 'vector_sql'): ('2f7a0e8def5a81c1', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/cleanup_openclaw_heartbeat_493.py', '_registry_delete', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/cleanup_openclaw_heartbeat_493.py', 'version', 'vector_sql'): ('8415d69bd6c6d1c0', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/find_truncated_vectors.py', '__init__', 'vector_sql'): ('557032bacdb62dd3', 'untouched: opens a backup copy read-only and never writes'),
    ('scripts/find_truncated_vectors.py', '_incarnations', 'vector_sql'): ('b000c7c6d0c4dbbc', 'untouched: opens a backup copy read-only and never writes'),
    ('scripts/merge_sqlite_stores.py', '_authorize_preflight', 'vector_sql'): ('c21fff1dea8cab2b', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/merge_sqlite_stores.py', '_columns', 'vector_sql'): ('1bbdcf6916e290a0', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/merge_sqlite_stores.py', '_copy_table', 'vector_sql'): ('26783f13cb6daaef', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/merge_sqlite_stores.py', '_needs_physical_rowid', 'vector_sql'): ('9d06d29c5d3d6ee7', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/merge_sqlite_stores.py', '_publication_checkpoint', 'vector_sql'): ('b49c9ac8b8c53940', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/merge_sqlite_stores.py', '_publication_inputs', 'vector_sql'): ('2ce4d3d261f98581', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/merge_sqlite_stores.py', '_publication_table_counts', 'vector_sql'): ('2aa3b6339cb3afdb', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/merge_sqlite_stores.py', '_vec_samples', 'vector_sql'): ('9d06d29c5d3d6ee7', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/merge_sqlite_stores.py', '_verify_published', 'vector_sql'): ('c21fff1dea8cab2b', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/merge_sqlite_stores.py', 'finalize', 'vector_sql'): ('c49dcfae445e402c', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/merge_sqlite_stores.py', 'inspect_source', 'vector_sql'): ('c7d6f0e1da47ce23', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/merge_sqlite_stores.py', 'main', 'vector_sql'): ('5703922d81e137ae', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/merge_sqlite_stores.py', 'merge', 'vector_sql'): ('d61a8297ebd426b3', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/merge_sqlite_stores.py', 'verify', 'vector_sql'): ('148e3efe2fbaf18c', 'untouched: refuses a single SQLite source; five-file sources hold no version rows (S-09)'),
    ('scripts/migrate_add_binary_quantization.py', '_connect', 'vector_sql'): ('a12cbdaa0ad330c0', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/migrate_add_binary_quantization.py', '_copy_rows', 'vector_sql'): ('d8f2b6a19e7ae1bd', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/migrate_add_binary_quantization.py', '_has_column', 'vector_sql'): ('2f7a0e8def5a81c1', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/migrate_add_binary_quantization.py', 'main', 'vector_sql'): ('3b6f927e02c41310', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/migrate_pack_ownership.py', '_backfill_vector', 'vector_method'): ('ac3396c6b62b160a', 'checked: calls a vector store method that runs _require_version_free'),
    ('scripts/migrate_sqlite_to_pg.py', '_copy', 'vector_sql'): ('bb52005019e96990', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/migrate_sqlite_to_pg.py', '_copy_natural_key', 'vector_sql'): ('4a3ba334feb411ad', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/migrate_sqlite_to_pg.py', '_fetch_batches', 'vector_sql'): ('18ba5c477fc5ca4c', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/migrate_sqlite_to_pg.py', 'migrate_doc', 'vector_sql'): ('6cf6e3a17a722fa9', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/migrate_sqlite_to_pg.py', 'migrate_vector', 'vector_sql'): ('d60f57805e39f9cd', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/probe_single_db_crash.py', 'inspect', 'vector_sql'): ('2adffca0631babb9', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_time_migration.py', '_schema', 'vector_sql'): ('adadcfaec81fa8e3', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_time_migration.py', 'close', 'vector_sql'): ('4ebc9c1dd9a81dc1', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_time_migration.py', 'copy', 'vector_sql'): ('55921e0ffee88432', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_time_migration.py', 'install_sqlite', 'vector_sql'): ('9dbd014faac767d5', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_time_migration.py', 'open', 'vector_sql'): ('723db6f1523f6e19', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_time_migration.py', 'pg_cases', 'vector_sql'): ('3e2b0deb096c754f', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_time_migration.py', 'pg_install', 'vector_sql'): ('6ac0d6764a5c6709', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_time_migration.py', 'pg_uninstall', 'vector_sql'): ('4c36d4be90b3006a', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_time_migration.py', 'run_old_layout_case', 'vector_sql'): ('a54e7501500cc927', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_time_migration.py', 'run_prefix_cases', 'vector_sql'): ('d8797e0e15e5864a', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_time_migration.py', 'try_insert', 'vector_sql'): ('0f168261ad811311', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_version_storage_model.py', '_sqlite', 'vector_sql'): ('0e8a54dd692d69a5', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_version_storage_model.py', 'begin', 'vector_sql'): ('930a777039908789', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_version_storage_model.py', 'commit', 'vector_sql'): ('79663c1d3b43ceaf', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_version_storage_model.py', 'cost', 'vector_sql'): ('3e3b30f45edb57fd', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_version_storage_model.py', 'exec', 'vector_sql'): ('258e96b472254e93', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_version_storage_model.py', 'execute', 'vector_sql'): ('15dc0fb635cdf4eb', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_version_storage_model.py', 'main', 'vector_sql'): ('0a4540e8c33c7122', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_version_storage_model.py', 'pg_cases', 'vector_sql'): ('834adee497970206', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_version_storage_model.py', 'pg_lock_order', 'vector_sql'): ('c043a8b5d4fe58b5', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_version_storage_model.py', 'rollback', 'vector_sql'): ('587fa628a9fe4642', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_version_storage_model.py', 'try_exec', 'vector_sql'): ('9bd012db895143bd', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_versioned_search.py', 'fts_leg', 'vector_sql'): ('a2fcebbc3510a558', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_versioned_search.py', 'make_pg', 'vector_sql'): ('6532e0eb89ad30a7', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_versioned_search.py', 'make_sqlite', 'vector_sql'): ('766245882fc05d6e', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_versioned_search.py', 'memory_window_leg', 'vector_sql'): ('539da20524eccd70', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_versioned_search.py', 'part_d', 'vector_sql'): ('a485c32aa5baaf5c', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_versioned_search.py', 'run', 'vector_sql'): ('0f397de3e1cd973a', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_versioned_search.py', 'timed', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/probe_versioned_search.py', 'vec_leg', 'vector_sql'): ('9f4ad6eb4fc7dfb8', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/qa/bench_ann_cold_start.py', '_insert', 'vector_method'): ('ef61cbd8e770cd5c', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/qa/bench_ann_cold_start.py', 'cmd_writes', 'vector_method'): ('a61677861f50b068', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/qa/bench_ann_scope.py', 'cmd_build', 'vector_sql'): ('e1ec70d75bc358cd', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/qa/bench_ann_scope.py', 'cmd_measure', 'vector_sql'): ('c8bb5f91b0d8e491', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/qa/bench_ann_scope.py', 'cmd_schema', 'vector_sql'): ('1f89f735ac9c04e0', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/qa/bench_pack_family.py', '_write_nodes', 'vector_method'): ('5e48e1c29c94c710', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/qa/bench_vector_backend.py', 'bench_binary', 'vector_sql'): ('2f7a0e8def5a81c1', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/qa/bench_vector_backend.py', 'bench_pg', 'vector_sql'): ('188a4739467e26c5', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/qa/bench_versioned_search.py', '_write_plain', 'vector_method'): ('d8b673b6d1d6152e', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/qa/bench_versioned_search.py', 'cmd_measure', 'vector_sql'): ('50e1609b51aec86d', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/recover_source_vectors.py', 'apply', 'vector_method'): ('ac3396c6b62b160a', 'checked: calls a vector store method that runs _require_version_free'),
    ('scripts/recover_source_vectors.py', 'get_source', 'vector_sql'): ('0f875dee9b5a7264', 'untouched: connection setup, schema read or read snapshot statement'),
    ('scripts/recover_source_vectors.py', 'vector_identity', 'vector_sql'): ('0f875dee9b5a7264', 'untouched: connection setup, schema read or read snapshot statement'),
    ('scripts/repair_pgvector_legacy_none_owner.py', 'audit', 'vector_sql'): ('58cee781d1e14a52', 'untouched: PostgreSQL holds no version rows until S-13 is lifted'),
    ('scripts/repair_pgvector_legacy_none_owner.py', 'detect', 'vector_sql'): ('3731b425d76e8e50', 'untouched: PostgreSQL holds no version rows until S-13 is lifted'),
    ('scripts/repair_pgvector_legacy_none_owner.py', 'repair', 'vector_sql'): ('fb8aae5f15084ac6', 'untouched: PostgreSQL holds no version rows until S-13 is lifted'),
    ('scripts/repair_pgvector_legacy_none_owner.py', 'rollback', 'vector_sql'): ('d5ae22ad7b13cc22', 'untouched: PostgreSQL holds no version rows until S-13 is lifted'),
    ('scripts/repair_store_mismatch_499.py', '_distinct', 'vector_sql'): ('9c0896246c555c81', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/repair_store_mismatch_499.py', '_registry_delete', 'vector_sql'): ('5a85728cf8e77e74', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/repair_store_mismatch_499.py', 'execute_leg', 'vector_method'): ('fe3cfe61354e3a36', 'checked: calls a vector store method that runs _require_version_free; the tool refuses a single SQLite root'),
    ('scripts/repair_store_mismatch_499.py', 'open_reader', 'vector_sql'): ('dcd34ad0c0effc34', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/repair_store_mismatch_499.py', 'snapshot', 'vector_sql'): ('cc6349556ddb9831', 'untouched: the tool refuses a single SQLite root before it opens it; version rows exist only there (S-09)'),
    ('scripts/search_baseline.py', '_cmd_run_with_watchdog', 'vector_sql'): ('3f8c1957616c4f2a', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/search_baseline.py', '_create_users', 'vector_sql'): ('9d989753c1504806', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/search_baseline.py', 'cmd_load', 'vector_method'): ('927785b96b2fca1b', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/search_baseline.py', 'cmd_load', 'vector_sql'): ('0df22d4afc7496f8', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/search_baseline.py', 'locked_delete', 'vector_method'): ('4d8a9ebbc30a92f7', 'untouched: writes only its own temporary or synthetic database'),
    ('scripts/search_baseline.py', 'write_doc', 'vector_method'): ('5e48e1c29c94c710', 'untouched: writes only its own temporary or synthetic database'),
}


def _problems(sites) -> list[str]:
    out = []
    for key in sorted(sites):
        if key not in ALLOWED:
            out.append(f"unclassified {key}")
        elif ALLOWED[key][0] != fingerprint(sites[key]):
            out.append(f"changed {key} -> {fingerprint(sites[key])}")
    out.extend(f"stale {key}" for key in sorted(set(ALLOWED) - set(sites)))
    return out


def _regenerate(sites) -> str:  # pragma: no cover - 갱신 도구
    return "\n".join(f"    {key!r}: ({fingerprint(sites[key])!r}, ...)," for key in sorted(sites))


def test_every_vector_write_site_is_classified():
    problems = _problems(call_sites())
    assert not problems, "벡터 쓰기 위치를 다시 분류한다:\n" + "\n".join(problems)


def test_every_reason_is_one_of_the_two_classes():
    bad = [key for key, (_fp, reason) in ALLOWED.items()
           if not reason.startswith(("checked: ", "untouched: "))]
    assert not bad


def test_the_scan_covers_the_three_axes():
    sites = call_sites()
    assert ("opencrab/ontology/builder.py", "_write_node_legs", "vector_method") in sites
    assert ("opencrab/stores/sqlite_vec_store.py", "delete", "vector_sql") in sites
    assert ("opencrab/pack/load.py", "load_chunks_incremental", "vector_meta") in sites


@pytest.mark.parametrize(("sql", "kind"), [
    ("SELECT node_id FROM vec_items WHERE pack_id = ?", "read"),
    ("  -- note\n select count(*) from t", "read"),
    ("/* c */ SELECT 1", "read"),
    ("SELECT 1; DELETE FROM vec_items", "write"),
    ("WITH x AS (SELECT 1) SELECT * FROM x", "write"),
    ("WITH x AS (SELECT 1) UPDATE vec_items SET embedding = ?", "write"),
    ("WITH x AS (SELECT 1) DELETE FROM vec_items", "write"),
    ("PRAGMA table_info(vec_items)", "write"),
    ("INSERT INTO vec_items VALUES (?)", "write"),
])
def test_only_a_select_without_write_words_is_a_read(sql, kind):
    assert classify_sql([sql]) == kind


def test_dynamic_sql_is_a_write():
    assert classify_sql(None) == "write"


def _mutate_function(rel: str, func: str, statement: str) -> dict[str, str]:
    """``rel``의 함수 ``func`` 본문 끝에 문장을 더한 원문."""
    tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func:
            node.body.append(ast.parse(statement).body[0])
            return {rel: ast.unparse(tree)}
    raise AssertionError(func)


def _mutate_class(rel: str, cls: str, method: str) -> dict[str, str]:
    tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls:
            node.body.append(ast.parse(method).body[0])
            return {rel: ast.unparse(tree)}
    raise AssertionError(cls)


LOAD, MOVE, STORE = "opencrab/pack/load.py", "opencrab/pack/move.py", "opencrab/stores/sqlite_vec_store.py"

# 이름: (바꾼 원문, 실패해야 하는 위치 키).
MUTATIONS = {
    # 이미 허용된 함수 안의 검사 없는 직접 벡터 갱신.
    "unchecked_update_in_allowed_function": (_mutate_function(
        LOAD, "_vec_meta_update",
        "handle.execute(f'UPDATE {table} SET metadata = ? WHERE node_id = ?', (meta, chunk_id))"),
        (LOAD, "_vec_meta_update", "vector_sql")),
    # 새 모듈의 벡터 표 직접 SQL. 표지 주석 없이 기본 벡터 표 이름만 쓴다. pack과 scripts 밖 모듈이다.
    "new_module_direct_sql": (
        {"opencrab/ontology/vec_direct.py": "def purge(conn):\n    conn.execute('DELETE FROM vectors_kure')\n"},
        ("opencrab/ontology/vec_direct.py", "purge", "vector_sql")),
    # 같은 직접 SQL을 대문자 표 이름으로 쓴다. SQLite 표 이름은 대소문자를 구분하지 않는다.
    "new_module_direct_sql_upper_case": (
        {"opencrab/ontology/vec_upper.py": "def purge(conn):\n    conn.execute('DELETE FROM VECTORS_KURE')\n"},
        ("opencrab/ontology/vec_upper.py", "purge", "vector_sql")),
    # 도구 문맥 매핑의 벡터 저장소 연결을 별칭에 담고 동적 표 이름으로 임베딩을 UPDATE한다.
    "context_mapping_alias_dynamic_update": (
        {"opencrab/ontology/ctx_touch.py": (
            "def touch(ctx, table, blob, node_id):\n"
            "    c = ctx['chroma']._conn\n"
            "    c.execute(f'UPDATE {table} SET embedding = ? WHERE node_id = ?', (blob, node_id))\n")},
        ("opencrab/ontology/ctx_touch.py", "touch", "vector_handle_sql")),
    # 새 모듈이 설정의 벡터 표 이름으로 f-string DELETE를 만든다.
    "new_module_configured_table_delete": (
        {"opencrab/ops/vec_purge.py": (
            "def purge(conn, settings):\n"
            "    conn.execute(f'DELETE FROM {settings.vector_collection} WHERE pack_id = ?', ('p',))\n")},
        ("opencrab/ops/vec_purge.py", "purge", "vector_sql")),
    # 벡터 연결을 다른 이름에 담은 뒤 그 이름으로 UPDATE한다.
    "connection_alias_update": (
        {"opencrab/ontology/vec_alias.py": (
            "def touch(vec, blob, node_id):\n"
            "    c = vec._conn\n"
            "    cur = c.cursor()\n"
            "    cur.execute('UPDATE t SET embedding = ? WHERE node_id = ?', (blob, node_id))\n")},
        ("opencrab/ontology/vec_alias.py", "touch", "vector_handle_sql")),
    # ``with`` 문으로 받은 벡터 연결 별칭의 DELETE.
    "connection_with_alias_delete": (
        {"opencrab/ontology/vec_with.py": (
            "def drop(store):\n"
            "    with store.vector_conn() as h:\n"
            "        h.execute('DELETE FROM t')\n")},
        ("opencrab/ontology/vec_with.py", "drop", "vector_handle_sql")),
    # 벡터 저장소의 f-string 동적 표 이름 DELETE.
    "dynamic_table_delete_in_store": (_mutate_class(
        STORE, "SqliteVecStore", "def purge_all(self, conn):\n    conn.execute(f'DELETE FROM {self._table}')"),
        (STORE, "purge_all", "vector_sql")),
    # 다른 모듈에서 벡터 연결 핸들로 임베딩 열을 바꾸는 UPDATE.
    "handle_embedding_update_elsewhere": ({
        "opencrab/ontology/vec_touch.py": (
            "def touch(vec, blob, node_id):\n"
            "    vec._conn.execute('UPDATE vec_items SET embedding = ? WHERE node_id = ?', (blob, node_id))\n")},
        ("opencrab/ontology/vec_touch.py", "touch", "vector_handle_sql")),
    # 임베딩만 바꾸는 WITH ... UPDATE.
    "with_update_embedding": (_mutate_function(
        LOAD, "_live_vec_ids",
        "conn.execute('WITH s AS (SELECT 1) UPDATE vec_items SET embedding = ? WHERE node_id = ?', (b, i))"),
        (LOAD, "_live_vec_ids", "vector_sql")),
    # WITH ... DELETE.
    "with_delete": (_mutate_function(
        MOVE, "_write", "conn.execute('WITH s AS (SELECT 1) DELETE FROM vec_items WHERE node_id IN (SELECT 1)')"),
        (MOVE, "_write", "vector_sql")),
    # getattr로 얻은 벡터 쓰기 메서드의 간접 호출.
    "getattr_indirect_call": ({
        "opencrab/ontology/vec_indirect.py": "def run(vec, ids):\n    getattr(vec, 'upsert_precomputed')(ids)\n"},
        ("opencrab/ontology/vec_indirect.py", "run", "vector_getattr")),
}


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_each_mutation_fails_the_inventory(name):
    extra, key = MUTATIONS[name]
    problems = _problems(call_sites(extra))
    # 실패는 바꾼 위치 하나에서만 난다. 원문을 다시 찍은 것만으로는 다른 위치의 지문이 바뀌지 않는다.
    assert problems and all(repr(key) in problem for problem in problems), problems


@pytest.mark.parametrize("rel", [LOAD, MOVE, STORE])
def test_reprinting_a_module_keeps_its_fingerprints(rel):
    tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
    assert _problems(call_sites({rel: ast.unparse(tree)})) == []
