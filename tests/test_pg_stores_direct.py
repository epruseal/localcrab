"""PostgreSQL 저장소의 전용 경로를 확인한다.

그래프 탐색의 배치 처리와 가용성 검사, 벡터 필터의 SQL 변환과 차원 및 이름 검사를 다룬다.
문서 저장소의 한국어 키워드 검색도 확인한다.

실서버 설정이 없으면 건너뛴다. 각 시험은 고유한 스키마나 표를 쓰고 끝에 지운다.
"""

from __future__ import annotations

import json
import os
import threading
import uuid

import pytest

PG_URL = os.environ.get("OPENCRAB_PG_TEST_URL")
pytestmark = pytest.mark.skipif(
    not PG_URL, reason="OPENCRAB_PG_TEST_URL not set — PG store tests skipped"
)

if PG_URL:
    from sqlalchemy import create_engine, text

    from opencrab.common.graph_identity import GraphSchemaMigrationRequired
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore
    from opencrab.stores.pg_vector_store import PgVectorStore, _build_where_sql
    from opencrab.stores.sqlite_vec_store import VectorTableMismatchError


@pytest.fixture
def pg_engine():
    engine = create_engine(PG_URL)
    yield engine
    engine.dispose()


def _drop_schema(pg_engine, schema: str) -> None:
    with pg_engine.begin() as conn:
        conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))


def test_graph_partial_schema_remains_readable(pg_engine):
    """표 하나만 있으면 읽기는 허용하고 쓰기는 이행을 요구한다."""
    schema = f"t{uuid.uuid4().hex[:12]}_partial"
    try:
        with pg_engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            conn.execute(text(f'CREATE TABLE "{schema}".graph_nodes (node_id text)'))
        store = PGGraphStore(pg_engine, schema=schema)
        assert store.available
        assert store.graph_schema_state() == "partial"
        assert store.count_nodes() == 0
        with pytest.raises(GraphSchemaMigrationRequired):
            store.upsert_node("Item", "a", {})
    finally:
        _drop_schema(pg_engine, schema)


# ---------------------------------------------------------------------------
# PGGraphStore — wide-frontier batching of find_neighbors
# ---------------------------------------------------------------------------


class TestPgGraphBatchHelpers:
    def test_wide_frontier_batches_in_few_round_trips_and_respects_limit(self, pg_engine, monkeypatch):
        """The second hop expands 120 nodes. It reads their edges in one query
        per direction and confirms them in chunks, not in one query per node."""
        schema = f"t{uuid.uuid4().hex[:12]}_wf"
        store = PGGraphStore(pg_engine, schema=schema)
        try:
            store.upsert_node("Hub", "hub", {})
            for i in range(120):
                store.upsert_node("Person", f"p{i}", {})
                store.upsert_edge("Hub", "hub", "has", "Person", f"p{i}", {})
            for i in range(120):
                store.upsert_node("Leaf", f"leaf{i}", {})
                store.upsert_edge("Person", f"p{i}", "owns", "Leaf", f"leaf{i}", {})

            results = store.find_neighbors("hub", direction="out", depth=2, limit=30)
            assert len(results) == 30
            assert {r["depth"] for r in results} == {1}

            queries = []
            fetch_all = store._fetch_all
            monkeypatch.setattr(store, "_fetch_all", lambda sql, params: queries.append(sql) or fetch_all(sql, params))
            results = store.find_neighbors("hub", direction="out", depth=2, limit=150)
            assert [r["depth"] for r in results] == [1] * 120 + [2] * 30
            ids = [r["properties"]["id"] for r in results]
            assert len(ids) == len(set(ids)), "duplicate neighbour across batched levels"
            assert len(queries) == 4, "two hops, each with one key read and one confirmation"
        finally:
            store.close()
            _drop_schema(pg_engine, schema)

    def test_pack_filter_matches_node_passes_across_falsy_and_typed_pack_ids(self, pg_engine):
        """PG counterpart of test_sql_graph_base.py's same-named test — issue
        #62 follow-up. Confirms ``SqlDialect.json_truthy_text``'s PG branch
        (``jsonb_typeof`` + numeric-cast zero check, not text comparison)
        agrees with ``_node_passes`` on the same falsy/typed pack_id shapes.
        """
        from opencrab.stores._graph_common import _node_passes

        schema = f"t{uuid.uuid4().hex[:12]}_pf"
        store = PGGraphStore(pg_engine, schema=schema)
        try:
            variants: dict[str, dict] = {
                "n_null": {"pack_id": None},
                "n_missing": {},
                "n_empty": {"pack_id": ""},
                "n_zero": {"pack_id": 0},
                "n_real_zero": {"pack_id": 0.0},  # trap: text "0.0" != "0"
                "n_false": {"pack_id": False},
                "n_own_pack": {"pack_id": "A"},
                "n_foreign": {"pack_id": "B"},
                "n_number": {"pack_id": 5},
                "n_true": {"pack_id": True},
                "n_string_zero": {"pack_id": "0"},  # trap: truthy, not falsy 0
            }
            for node_id, props in variants.items():
                store.upsert_node("Item", node_id, props)

            for case, (pack_ids, include_unpackaged) in enumerate([
                (["A"], False),
                (["A"], True),
                (["5", "True"], False),
                (["0"], False),
            ]):
                pack_set = set(pack_ids)
                expected = {
                    node_id
                    for node_id, props in variants.items()
                    if _node_passes({**props, "id": node_id}, pack_set, include_unpackaged)
                }
                # The anchor must pass its own filter, so each case has a hub in its own pack.
                hub = f"hub{case}"
                store.upsert_node("Hub", hub, {"pack_id": pack_ids[0]})
                for node_id in variants:
                    store.upsert_edge("Hub", hub, "touches", "Item", node_id)
                rows = store.find_neighbors(hub, "out", 1, 50, pack_ids, include_unpackaged)
                actual = {row["to_id"] for row in rows}
                assert actual == expected, (pack_ids, include_unpackaged, actual, expected)
        finally:
            store.close()
            _drop_schema(pg_engine, schema)

    def test_corrupted_node_is_excluded_from_bfs_result(self, pg_engine):
        """PG counterpart of test_sql_graph_base.py's 6a
        (test_find_neighbors_corrupted_node_excluded_when_include_unpackaged_true),
        issue #402. The stored value is a JSON array, not malformed text: PG
        accepts it as jsonb and ``->>'pack_id'`` gives NULL, so the row passes
        the SQL filter and Python must reject it.
        """
        schema = f"t{uuid.uuid4().hex[:12]}_corrupt"
        store = PGGraphStore(pg_engine, schema=schema)
        try:
            store.upsert_node("Hub", "hub", {"pack_id": "p1"})
            store.upsert_node("Item", "corrupt", {}, space_id="s1")
            store.upsert_edge("Hub", "hub", "touches", "Item", "corrupt")
            with pg_engine.begin() as conn:
                conn.execute(
                    text(
                        f'UPDATE "{schema}".graph_nodes SET properties = CAST(:raw AS jsonb) '
                        "WHERE node_id = :id"
                    ),
                    {"raw": "[1, 2, 3]", "id": "corrupt"},
                )

            res = store.find_neighbors(
                "hub", direction="out", pack_ids=["p1"], include_unpackaged=True
            )
            to_ids = {r["to_id"] for r in res}
            assert "corrupt" not in to_ids
        finally:
            store.close()
            _drop_schema(pg_engine, schema)


# ---------------------------------------------------------------------------
# _require_available guard contract
# ---------------------------------------------------------------------------


class TestRequireAvailableGuard:
    """`Engine.dispose()` alone does not break a SQLAlchemy engine — it
    transparently rebuilds the connection pool on the next checkout — so the
    real availability gate each store exposes is its own `_available` flag,
    flipped by whatever detects a lost connection upstream. These tests pin
    that guard's contract directly: once `_available` is False, every public
    method raises a clean, identifiable RuntimeError instead of a raw
    DBAPI/SQLAlchemy exception."""

    def test_graph_store_raises_after_marked_unavailable(self, pg_engine):
        schema = f"t{uuid.uuid4().hex[:12]}_ra"
        store = PGGraphStore(pg_engine, schema=schema)
        try:
            store._available = False
            with pytest.raises(RuntimeError, match="PGGraphStore is not available"):
                store.get_node("X", "n1")
            with pytest.raises(RuntimeError, match="PGGraphStore is not available"):
                store.find_neighbors("n1")
            with pytest.raises(RuntimeError, match="PGGraphStore is not available"):
                store.upsert_node("X", "n1", {})
        finally:
            store._available = True
            store.close()
            _drop_schema(pg_engine, schema)

    def test_doc_store_raises_after_marked_unavailable(self, pg_engine):
        schema = f"t{uuid.uuid4().hex[:12]}_rad"
        store = PgDocStore(pg_engine, schema=schema)
        try:
            store._available = False
            with pytest.raises(RuntimeError, match="PgDocStore is not available"):
                store.get_node_doc("s1", "n1")
            with pytest.raises(RuntimeError, match="PgDocStore is not available"):
                store.upsert_node_doc("s1", "Doc", "n1", {})
        finally:
            store._available = True
            store.close()
            _drop_schema(pg_engine, schema)


# ---------------------------------------------------------------------------
# _build_where_sql이 각 필드 조건을 SQL로 바꾸는지 확인한다.
# ---------------------------------------------------------------------------


class TestBuildWhereSqlOperators:
    def test_none_or_empty_where_returns_no_filter(self) -> None:
        assert _build_where_sql(None) == (None, {})
        assert _build_where_sql({}) == (None, {})

    def test_scalar_equality_pack_id_uses_dedicated_column(self) -> None:
        sql, params = _build_where_sql({"pack_id": "packA"})
        assert sql == "pack_id = :w1"
        assert params == {"w1": "packA"}

    def test_scalar_equality_metadata_key_uses_jsonb_arrow(self) -> None:
        sql, params = _build_where_sql({"status": "active"})
        assert sql == "(metadata ->> :w1) = :w2"
        assert params == {"w1": "status", "w2": "active"}

    @pytest.mark.parametrize("op", ["$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$nin", "$regex"])
    def test_unsupported_operator_raises(self, op) -> None:
        with pytest.raises(ValueError):
            _build_where_sql({"score": {op: "5"}})

    def test_in_with_values_binds_one_array_not_one_bind_per_value(self) -> None:
        """#147 (contract flip): pack_id membership is ONE array bind.

        It used to expand to ``IN (:w1, :w2)``, a bind per value. Read
        scoping now hands this the caller's entire readable pack set, which
        can exceed PostgreSQL's parameter limit and, on the SQLite side of
        the same change, SQLite's much lower one -- so every pack predicate
        in the tree binds a single array instead.
        """
        sql, params = _build_where_sql({"pack_id": {"$in": ["a", "b"]}})
        assert sql == "pack_id = ANY(CAST(:w1 AS text[]))"
        assert params == {"w1": ["a", "b"]}

    def test_in_empty_list_is_conservative_false(self) -> None:
        sql, params = _build_where_sql({"pack_id": {"$in": []}})
        assert sql == "FALSE"
        assert params == {}

    def test_and_binds_pack_and_metadata(self) -> None:
        where = {"$and": [{"pack_id": {"$in": ["a"]}}, {"status": {"$in": ["x", "y"]}}]}
        sql, params = _build_where_sql(where)
        assert sql == "pack_id = ANY(CAST(:w1 AS text[])) AND (metadata ->> :w2) IN (:w3, :w4)"
        assert params == {"w1": ["a"], "w2": "status", "w3": "x", "w4": "y"}


# ---------------------------------------------------------------------------
# PgVectorStore — end-to-end guards and where-filter execution against real PG
# ---------------------------------------------------------------------------


def _fake_embed(dim: int):
    def embed(texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            seed = sum(ord(c) for c in t) % 1000
            out.append([float((seed + i) % 97) / 97.0 for i in range(dim)])
        return out

    return embed


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True])
@pytest.mark.parametrize("method", ["add", "upsert", "precomputed"])
def test_pg_vector_value_contract(pg_engine, value, method) -> None:
    table = f"t{uuid.uuid4().hex[:8]}_value"
    vector = [value, 0.0, 0.0, 0.0]
    store = PgVectorStore(
        pg_engine, embedding_function=lambda texts: [vector for _ in texts],
        dim=4, collection_name=table,
    )
    try:
        def write():
            if method == "add":
                return store.add_texts(["a"], [{"pack_id": "p"}], ["x"])
            if method == "upsert":
                return store.upsert_texts(["a"], [{"pack_id": "p"}], ["x"])
            return store.upsert_precomputed(["a"], [{"pack_id": "p"}], ["x"], [vector])

        if isinstance(value, bool):
            assert write() == ["x"]
        else:
            with pytest.raises(ValueError, match="float32"):
                write()
    finally:
        store.close()
        with pg_engine.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))


def test_pg_shared_uow_commit_and_rollback(pg_engine, monkeypatch) -> None:
    from sqlalchemy.exc import DBAPIError

    from opencrab.auth import Principal, create_user, principal_scope
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.pack.ownership import create_pack
    from opencrab.stores._pg_uow import PgUnitOfWork
    from opencrab.stores._single_file import RollbackOnlyError
    from opencrab.stores.sql_store import SQLStore

    suffix = uuid.uuid4().hex[:8]
    schema = f"t{suffix}_uow"
    table = f"t{suffix}_vectors"
    uow = PgUnitOfWork(pg_engine)
    graph = PGGraphStore(pg_engine, schema=schema, pg_uow=uow)
    docs = PgDocStore(pg_engine, schema=schema, pg_uow=uow)
    vector = PgVectorStore(
        pg_engine, embedding_function=_fake_embed(4), dim=4,
        collection_name=table, pg_uow=uow,
    )
    sql = SQLStore(pg_engine.url.render_as_string(hide_password=False), engine=pg_engine, pg_uow=uow)
    owner = None
    pack = f"p{suffix}"
    try:
        assert graph.available and docs.available and vector.available and sql.available
        owner = create_user(sql, f"owner-{suffix}")
        pack = create_pack(sql, owner, pack)
        with principal_scope(Principal(user_id=owner, is_local=False, disabled=False)):
            with monkeypatch.context() as patch:
                patch.setattr(docs, "upsert_node_doc", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("doc failure")))
                receipt = OntologyBuilder(graph, docs, sql, vec=vector).add_node(
                    "subject", "User", f"b{suffix}", {"name": "t", "email": "t@example.com", "role": "admin"}, pack_id=pack
                )
            assert receipt["stores"]["graph"] == "error: rolled back"
        assert graph.get_node("User", f"b{suffix}") is None
        assert vector.get_by_id(f"b{suffix}") is None
        with pg_engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM ontology_nodes WHERE node_id=:id"), {"id": f"b{suffix}"}).scalar_one() == 0
            assert conn.execute(text(f'SELECT count(*) FROM "{schema}".doc_nodes WHERE node_id=:id'), {"id": f"b{suffix}"}).scalar_one() == 0
        with uow.unit_of_work():
            with uow.connection(write=True) as conn:
                conn.execute(text("SELECT 1"))
            with pytest.raises(DBAPIError):
                with uow.connection(write=True) as conn:
                    conn.execute(text("SELECT 1 / 0"))
            with uow.connection() as conn:
                assert conn.execute(text("SELECT 2")).scalar_one() == 2
        with uow.unit_of_work():
            graph.upsert_node("Type", f"n{suffix}", {"pack_id": "p"})
            docs.upsert_node_doc("space", "Type", f"n{suffix}", {"pack_id": "p"})
            vector.upsert_precomputed(["a"], [{"pack_id": "p"}], [f"n{suffix}"], [[0.0, 1.0, 0.0, 0.0]])
            sql.register_node("space", "Type", f"n{suffix}")
            assert graph.get_node("Type", f"n{suffix}") is not None
            assert vector.get_by_id(f"n{suffix}") is not None
            with uow.connection() as conn:
                assert conn.execute(text(f'SELECT count(*) FROM "{schema}".doc_nodes WHERE node_id=:id'), {"id": f"n{suffix}"}).scalar_one() == 1
                assert conn.execute(text("SELECT count(*) FROM ontology_nodes WHERE node_id=:id"), {"id": f"n{suffix}"}).scalar_one() == 1
        with pytest.raises(RollbackOnlyError):
            with uow.unit_of_work():
                graph.upsert_node("Type", f"r{suffix}", {"pack_id": "p"})
                docs.upsert_node_doc("space", "Type", f"r{suffix}", {"pack_id": "p"})
                vector.upsert_precomputed(["b"], [{"pack_id": "p"}], [f"r{suffix}"], [[0.0, 1.0, 0.0, 0.0]])
                sql.register_node("space", "Type", f"r{suffix}")
                uow.mark_rollback_only()
        assert graph.get_node("Type", f"n{suffix}") is not None
        assert vector.get_by_id(f"n{suffix}") is not None
        assert graph.get_node("Type", f"r{suffix}") is None
        assert vector.get_by_id(f"r{suffix}") is None
        with pg_engine.connect() as conn:
            assert conn.execute(text(f'SELECT count(*) FROM "{schema}".doc_nodes WHERE node_id=:id'), {"id": f"n{suffix}"}).scalar_one() == 1
            assert conn.execute(text("SELECT count(*) FROM ontology_nodes WHERE node_id=:id"), {"id": f"n{suffix}"}).scalar_one() == 1
            assert conn.execute(text(f'SELECT count(*) FROM "{schema}".doc_nodes WHERE node_id=:id'), {"id": f"r{suffix}"}).scalar_one() == 0
            assert conn.execute(text("SELECT count(*) FROM ontology_nodes WHERE node_id=:id"), {"id": f"r{suffix}"}).scalar_one() == 0
    finally:
        with pg_engine.begin() as conn:
            conn.execute(text("DELETE FROM ontology_nodes WHERE node_id IN (:a, :b, :c)"), {"a": f"n{suffix}", "b": f"r{suffix}", "c": f"b{suffix}"})
            if owner is not None:
                conn.execute(text("DELETE FROM packs WHERE owner_id=:owner"), {"owner": owner})
                conn.execute(text("DELETE FROM users WHERE user_id=:owner"), {"owner": owner})
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
        _drop_schema(pg_engine, schema)
        sql.close()
        vector.close()
        docs.close()
        graph.close()


class TestPgVectorStoreDirect:
    @pytest.mark.parametrize(("column", "key", "actual"), [
        ("embedding vector(3)", ", PRIMARY KEY (node_id)", "vector(3)"),
        ("embedding vector", ", PRIMARY KEY (node_id)", "vector"),
        ("embedding text", ", PRIMARY KEY (node_id)", "text"),
        ("embedding bit(4)", ", PRIMARY KEY (node_id)", "bit"),
        ("document text", ", PRIMARY KEY (node_id)", "없음"),
        ("embedding vector(4)", "", "vector(4)"),
        ("embedding vector(4)", ", PRIMARY KEY (pack_id)", "vector(4)"),
        ("embedding vector(4)", ", PRIMARY KEY (node_id, pack_id)", "vector(4)"),
        ("embedding vector(4)", ", UNIQUE (node_id)", "vector(4)"),
    ])
    def test_rejects_wrong_table(self, pg_engine, column, key, actual):
        """기본 키나 차원이 다르면 표를 열지 않는다."""
        table = f"t{uuid.uuid4().hex[:12]}_wrong"
        try:
            with pg_engine.begin() as conn:
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                conn.execute(text(f"CREATE TABLE {table} (node_id text, pack_id text, {column}{key})"))
            with pytest.raises(VectorTableMismatchError) as caught:
                PgVectorStore(pg_engine, _fake_embed(4), dim=4, collection_name=table)
            message = str(caught.value)
            assert table in message and f"embedding={actual}." in message and "EMBED_DIM=4" in message
            if actual == "vector(4)":
                assert "PRIMARY KEY (node_id)" in message
        finally:
            with pg_engine.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS {table}"))

    def test_rejects_vector_type_of_another_extension(self, pg_engine):
        """다른 확장이 만든 같은 이름의 형은 차원이 같아도 받지 않는다."""
        name = f"t{uuid.uuid4().hex[:12]}"
        with pg_engine.connect() as conn:
            if not conn.execute(text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")).scalar():
                pytest.skip("C 함수로 형을 만들려면 슈퍼유저가 필요하다.")
        try:
            with pg_engine.begin() as conn:
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                conn.execute(text(f"CREATE SCHEMA {name}"))
                conn.execute(text(f"CREATE TYPE {name}.vector"))
                for args, result, call in (
                    ("cstring, oid, integer", f"{name}.vector", "vector_in"),
                    (f"{name}.vector", "cstring", "vector_out"),
                    ("cstring[]", "integer", "vector_typmod_in"),
                ):
                    conn.execute(text(f"CREATE FUNCTION {name}.{call}({args}) RETURNS {result} "
                                      f"AS '$libdir/vector', '{call}' LANGUAGE C IMMUTABLE STRICT"))
                conn.execute(text(f"CREATE TYPE {name}.vector (INPUT={name}.vector_in, OUTPUT={name}.vector_out, "
                                  f"TYPMOD_IN={name}.vector_typmod_in, STORAGE=external)"))
                conn.execute(text(f"CREATE TABLE {name} (node_id text PRIMARY KEY, embedding {name}.vector(4))"))
            with pytest.raises(VectorTableMismatchError) as caught:
                PgVectorStore(pg_engine, _fake_embed(4), dim=4, collection_name=name)
            assert caught.value.reason == "kind" and f"embedding={name}.vector." in str(caught.value)
        finally:
            with pg_engine.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS {name}"))
                conn.execute(text(f"DROP SCHEMA IF EXISTS {name} CASCADE"))

    def test_reopens_mixed_case_collection(self, pg_engine):
        """제품이 만든 표를 다시 연다. 설정 이름의 대문자는 SQL의 소문자 규칙을 따른다."""
        table = f"Samples_{uuid.uuid4().hex[:12]}"
        try:
            for _ in range(2):
                store = PgVectorStore(pg_engine, _fake_embed(4), dim=4, collection_name=table)
                assert store.available
                store.close()
        finally:
            with pg_engine.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS {table}"))

    def test_migration_checks_before_copy(self, pg_engine, monkeypatch):
        """차원이 없는 표에는 첫 배치도 쓰지 않는다."""
        import sqlite3
        from contextlib import closing
        from pathlib import Path

        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
        from scripts import migrate_sqlite_to_pg as migration

        table = f"t{uuid.uuid4().hex[:12]}_copy"
        try:
            with pg_engine.begin() as conn:
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                conn.execute(text(f"CREATE TABLE {table} (node_id text PRIMARY KEY, pack_id text, "
                                  "embedding vector, document text, metadata jsonb)"))
            with closing(sqlite3.connect(":memory:")) as src:
                src.row_factory = sqlite3.Row
                src.execute("CREATE TABLE samples (node_id, pack_id, embedding, document, metadata)")
                src.execute("INSERT INTO samples VALUES ('a', 'p', zeroblob(16), 'text', '{}')")
                with pytest.raises(VectorTableMismatchError):
                    migration._migrate_vector(src, pg_engine, "samples", table, 4, 10, 1, None, False)
            with pg_engine.connect() as conn:
                assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0
        finally:
            with pg_engine.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS {table}"))

    def test_invalid_collection_name_rejected(self, pg_engine) -> None:
        with pytest.raises(ValueError, match="Unsafe collection_name"):
            PgVectorStore(
                pg_engine,
                embedding_function=_fake_embed(4),
                dim=4,
                collection_name="bad; drop table x",
            )

    def test_dim_mismatch_raises_runtime_error(self, pg_engine) -> None:
        table = f"t{uuid.uuid4().hex[:8]}_dimcheck"

        def wrong_dim_embed(texts: list[str]) -> list[list[float]]:
            return [[0.1, 0.2, 0.3] for _ in texts]  # 3 dims, table declares 4

        store = PgVectorStore(
            pg_engine, embedding_function=wrong_dim_embed, dim=4, collection_name=table
        )
        try:
            with pytest.raises(RuntimeError, match=r"Embedding dim 3 != table dim 4"):
                store.add_texts(["hello"])
        finally:
            with pg_engine.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS {table}"))

    @pytest.mark.parametrize("stored", ["null", "[]", "0", "false", "[1]"])
    def test_metadata_that_is_not_an_object_has_no_readable_owner(self, pg_engine, stored) -> None:
        from opencrab.pack.write_gate import CONFLICT_UNVERIFIABLE, source_identity_conflict

        table = f"t{uuid.uuid4().hex[:8]}_damaged"
        store = PgVectorStore(
            pg_engine, embedding_function=_fake_embed(4), dim=4, collection_name=table
        )
        try:
            store.upsert_texts(["doc"], [{"pack_id": "packA"}], ["v1"])
            assert source_identity_conflict(None, store, source_id="v1", pack_id="packA") is None
            with pg_engine.begin() as conn:
                conn.execute(text(f"UPDATE {table} SET metadata = CAST(:value AS jsonb)"), {"value": stored})
            verdict = source_identity_conflict(None, store, source_id="v1", pack_id="packB")
            assert verdict == CONFLICT_UNVERIFIABLE
        finally:
            with pg_engine.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS {table}"))

    def test_where_filter_matches_and_excludes(self, pg_engine) -> None:
        table = f"t{uuid.uuid4().hex[:8]}_wheretest"
        store = PgVectorStore(
            pg_engine, embedding_function=_fake_embed(4), dim=4, collection_name=table
        )
        try:
            store.upsert_texts(
                texts=["alpha doc", "beta doc"],
                metadatas=[
                    {"pack_id": "packA", "status": "active"},
                    {"pack_id": "packB", "status": "inactive"},
                ],
                ids=["v1", "v2"],
            )
            hits_match = store.query("alpha doc", n_results=10, where={"pack_id": "packA"})
            assert {h["id"] for h in hits_match} == {"v1"}

            hits_none = store.query(
                "alpha doc", n_results=10, where={"pack_id": "no-such-pack"}
            )
            assert hits_none == []

            hits_op = store.query(
                "alpha doc", n_results=10, where={"status": {"$in": ["active"]}}
            )
            assert {h["id"] for h in hits_op} == {"v1"}
        finally:
            with pg_engine.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS {table}"))


# ---------------------------------------------------------------------------
# PgDocStore — Korean-text keyword_search (tsvector + pg_trgm fallback)
# ---------------------------------------------------------------------------


class TestPgDocKoreanKeywordSearch:
    def test_normal_korean_multiword_query_matches(self, pg_engine) -> None:
        schema = f"t{uuid.uuid4().hex[:12]}_krn"
        store = PgDocStore(pg_engine, schema=schema)
        try:
            # #147: rows must belong to a pack to be reachable, and the
            # caller must name the scope they are reading.
            store.upsert_source("kr1", "인공지능 기계학습 연구 문서", {"node_id": "d1", "pack_id": "p"})
            store.upsert_source("kr2", "데이터베이스 트랜잭션 설명", {"node_id": "d2", "pack_id": "p"})
            hits = store.keyword_search("인공지능 연구", pack_ids=["p"], limit=10)
            assert {h["source_id"] for h in hits} == {"kr1"}
        finally:
            store.close()
            _drop_schema(pg_engine, schema)

    def test_error_keyword_unsupported_degrades_to_empty_list(self, pg_engine) -> None:
        schema = f"t{uuid.uuid4().hex[:12]}_kre"
        store = PgDocStore(pg_engine, schema=schema)
        try:
            store.upsert_source("kr1", "인공지능 연구", {"node_id": "d1", "pack_id": "p"})
            store._kw_ok = False  # simulate pg_trgm/index unavailable
            assert store.keyword_search("인공지능", pack_ids=["p"], limit=10) == []
        finally:
            store.close()
            _drop_schema(pg_engine, schema)

    def test_edge_short_korean_token_forces_trigram_fallback(self, pg_engine) -> None:
        """A token under 3 chars ('AI') cannot match a whole tsvector lexeme,
        forcing the ILIKE + pg_trgm similarity() leg — same contract as the
        ASCII short-token case in test_pg_graph_doc_parity.py, exercised here
        with a Korean corpus to confirm the fallback isn't ASCII-only."""
        schema = f"t{uuid.uuid4().hex[:12]}_krs"
        store = PgDocStore(pg_engine, schema=schema)
        try:
            store.upsert_source("kr1", "AI 인공지능 연구 문서입니다", {"node_id": "d1", "pack_id": "p"})
            store.upsert_source("kr2", "무관한 다른 내용입니다", {"node_id": "d2", "pack_id": "p"})
            hits = store.keyword_search("AI", pack_ids=["p"], limit=10)
            assert {h["source_id"] for h in hits} == {"kr1"}
        finally:
            store.close()
            _drop_schema(pg_engine, schema)


class TestPgDocKeywordSearchCorruptedMetadataReachability:
    """issue #402, design.md §2 item 33 (``pg_doc_store.py::keyword_search``,
    Cluster C). Unlike every other Cluster C site in this issue, marking a
    non-object ``metadata`` value with ``property_decode_error`` (this
    issue's target corruption shape, design.md §12 -- a syntactically valid
    JSON array/scalar, not malformed text, which is #415's separate concern)
    is **architecturally unreachable through the public API** here: the
    method's own docstring documents that its mandatory pack-filter
    predicate (``json_truthy_text(metadata,'pack_id') = ANY(...)``, issue
    #147 §3.6) evaluates to SQL NULL for a non-object ``metadata`` value,
    and NULL never satisfies ``= ANY(...)`` -- so a row whose metadata would
    decode to ``corrupted=True`` is excluded from the result set by the SQL
    WHERE clause itself, before Python's ``decode_properties()`` call ever
    sees it.

    This is confirmed live below (no crash, no leak -- the corrupted row is
    silently absent from a query that would otherwise match its text), not
    just reasoned about: unlike items 12/13/32 (BFS), there is no RED/GREEN
    pair to demonstrate here, because the pre-#402 code (``_as_dict``) hits
    the exact same SQL exclusion for the exact same reason -- the bug this
    issue fixes (silent ``{}`` coercion reads as "a normal empty object")
    never had a chance to manifest through this call path either, since the
    row carrying it never reached that Python line in old code or new. Per
    that finding, ``pg_doc_store.py::keyword_search`` deliberately does NOT
    add a ``property_decode_error`` marking branch (removed after this test
    proved it would be dead code) -- this is now a CHARACTERISTIC test of
    the pre-existing SQL predicate, not a #402 RED/GREEN regression test."""

    def test_corrupted_metadata_row_is_excluded_not_marked_or_leaked(self, pg_engine) -> None:
        schema = f"t{uuid.uuid4().hex[:12]}_kwreach"
        store = PgDocStore(pg_engine, schema=schema)
        try:
            store.upsert_source("normal", "인공지능 연구 문서", {"node_id": "d1", "pack_id": "p"})
            store.upsert_source("corrupt", "인공지능 연구 손상", {"node_id": "d2", "pack_id": "p"})
            with pg_engine.begin() as conn:
                conn.execute(
                    text(
                        f'UPDATE "{schema}".doc_sources SET metadata = CAST(:raw AS jsonb) '
                        "WHERE source_id = :id"
                    ),
                    {"raw": "[1, 2, 3]", "id": "corrupt"},
                )

            hits = store.keyword_search("인공지능 연구", pack_ids=["p"], limit=10)
            ids = {h["source_id"] for h in hits}
            assert ids == {"normal"}, (
                "corrupted row must not appear at all (no crash, no leak) -- "
                f"got {ids}"
            )
            assert all(not h.get("property_decode_error") for h in hits)
        finally:
            store.close()
            _drop_schema(pg_engine, schema)


class TestPgDocKeywordSearchLimitContract:
    """issue #139: ``PgDocStore.keyword_search``'s ``limit <= 0 -> []``
    guard, same contract as ``_graph_protocol.py``'s ``export_nodes``
    (issue #120). Instrumented via SQLAlchemy's ``before_cursor_execute``
    engine event (precedent: ``test_sql_store_upsert_parity.py``'s
    ``test_executed_sql_uses_on_conflict_do_update``) rather than
    monkeypatching a connection method directly -- unlike the SQLite leg
    (``test_local_sql_doc_store.py``'s ``TestKeywordSearchLimitContract``,
    which spies on ``_new_conn`` because ``sqlite3.Connection`` is an
    immutable C type), ``PgDocStore`` shares one long-lived SQLAlchemy
    ``Engine`` (``store._engine is pg_engine``, per this file's own
    ``PgDocStore(pg_engine, schema=schema)`` construction), so the event
    fires for every statement any connection checked out of that engine
    executes -- the natural interception point for this store shape."""

    def test_limit_zero_returns_empty_list(self, pg_engine) -> None:
        schema = f"t{uuid.uuid4().hex[:12]}_klz"
        store = PgDocStore(pg_engine, schema=schema)
        try:
            store.upsert_source("s1", "인공지능 연구", {"node_id": "d1", "pack_id": "p"})
            assert store.keyword_search("인공지능", pack_ids=["p"], limit=0) == []
        finally:
            store.close()
            _drop_schema(pg_engine, schema)

    def test_negative_limit_returns_empty_list(self, pg_engine) -> None:
        schema = f"t{uuid.uuid4().hex[:12]}_kln"
        store = PgDocStore(pg_engine, schema=schema)
        try:
            store.upsert_source("s1", "인공지능 연구", {"node_id": "d1", "pack_id": "p"})
            assert store.keyword_search("인공지능", pack_ids=["p"], limit=-1) == []
        finally:
            store.close()
            _drop_schema(pg_engine, schema)

    def test_limit_zero_never_issues_a_query(self, pg_engine) -> None:
        from sqlalchemy import event

        schema = f"t{uuid.uuid4().hex[:12]}_klq0"
        store = PgDocStore(pg_engine, schema=schema)
        captured: list[str] = []

        def _capture(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
            captured.append(statement)

        try:
            store.upsert_source("s1", "인공지능 연구", {"node_id": "d1", "pack_id": "p"})
            captured.clear()
            event.listen(pg_engine, "before_cursor_execute", _capture)
            try:
                assert store.keyword_search("인공지능", pack_ids=["p"], limit=0) == []
            finally:
                event.remove(pg_engine, "before_cursor_execute", _capture)
            assert captured == [], f"limit=0 인데도 쿼리가 발행됐다: {captured}"
        finally:
            store.close()
            _drop_schema(pg_engine, schema)

    def test_negative_limit_never_issues_a_query(self, pg_engine) -> None:
        from sqlalchemy import event

        schema = f"t{uuid.uuid4().hex[:12]}_klqn"
        store = PgDocStore(pg_engine, schema=schema)
        captured: list[str] = []

        def _capture(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
            captured.append(statement)

        try:
            store.upsert_source("s1", "인공지능 연구", {"node_id": "d1", "pack_id": "p"})
            captured.clear()
            event.listen(pg_engine, "before_cursor_execute", _capture)
            try:
                assert store.keyword_search("인공지능", pack_ids=["p"], limit=-1) == []
            finally:
                event.remove(pg_engine, "before_cursor_execute", _capture)
            assert captured == [], f"limit=-1 인데도 쿼리가 발행됐다: {captured}"
        finally:
            store.close()
            _drop_schema(pg_engine, schema)

    def test_the_spy_is_not_a_dead_mock_a_real_call_does_issue_a_query(self, pg_engine) -> None:
        """음성 대조군: 위 두 무쿼리 단언이 항상 통과하는 죽은 스파이가 아님을
        증명한다 -- 같은 스파이가 유효한 양의 limit 호출에서는 실제로 발화한다."""
        from sqlalchemy import event

        schema = f"t{uuid.uuid4().hex[:12]}_klok"
        store = PgDocStore(pg_engine, schema=schema)
        captured: list[str] = []

        def _capture(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
            captured.append(statement)

        try:
            store.upsert_source("s1", "인공지능 연구", {"node_id": "d1", "pack_id": "p"})
            captured.clear()
            event.listen(pg_engine, "before_cursor_execute", _capture)
            try:
                hits = store.keyword_search("인공지능", pack_ids=["p"], limit=10)
            finally:
                event.remove(pg_engine, "before_cursor_execute", _capture)
            assert {h["source_id"] for h in hits} == {"s1"}
            assert captured != [], "양의 limit 호출인데도 스파이가 한 번도 안 울렸다"
        finally:
            store.close()
            _drop_schema(pg_engine, schema)


# ---------------------------------------------------------------------------
# issue #82: NaN/Infinity in properties/metadata reached PostgreSQL's
# ::jsonb CAST unguarded, surfacing as a raw psycopg2.errors.
# InvalidTextRepresentation at INSERT time instead of a clean ValueError at
# the Python API boundary. Every write method on PgDocStore/PgVectorStore
# must reject a non-finite float before issuing SQL.
# ---------------------------------------------------------------------------


class TestPgNonFiniteJsonRejection:
    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_doc_store_upsert_node_doc_rejects_non_finite(self, pg_engine, bad_value) -> None:
        schema = f"t{uuid.uuid4().hex[:12]}_nf1"
        store = PgDocStore(pg_engine, schema=schema)
        try:
            with pytest.raises(ValueError):
                store.upsert_node_doc("s1", "T", "n1", {"score": bad_value})
            assert store.get_node_doc("s1", "n1") is None
        finally:
            store.close()
            _drop_schema(pg_engine, schema)

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_doc_store_upsert_source_rejects_non_finite(self, pg_engine, bad_value) -> None:
        schema = f"t{uuid.uuid4().hex[:12]}_nf2"
        store = PgDocStore(pg_engine, schema=schema)
        try:
            with pytest.raises(ValueError):
                store.upsert_source("src1", "text", {"score": bad_value})
            assert store.get_source("src1") is None
        finally:
            store.close()
            _drop_schema(pg_engine, schema)

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_doc_store_log_event_rejects_non_finite(self, pg_engine, bad_value) -> None:
        schema = f"t{uuid.uuid4().hex[:12]}_nf3"
        store = PgDocStore(pg_engine, schema=schema)
        try:
            with pytest.raises(ValueError):
                store.log_event("create", "u1", {"score": bad_value})
            assert store.get_audit_log(limit=10) == []
        finally:
            store.close()
            _drop_schema(pg_engine, schema)

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_vector_store_add_texts_rejects_non_finite(self, pg_engine, bad_value) -> None:
        table = f"t{uuid.uuid4().hex[:8]}_nfadd"
        store = PgVectorStore(pg_engine, embedding_function=_fake_embed(4), dim=4, collection_name=table)
        try:
            with pytest.raises(ValueError):
                store.add_texts(["hello"], metadatas=[{"score": bad_value}], ids=["v1"])
        finally:
            with pg_engine.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS {table}"))

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_vector_store_upsert_texts_rejects_non_finite(self, pg_engine, bad_value) -> None:
        table = f"t{uuid.uuid4().hex[:8]}_nfups"
        store = PgVectorStore(pg_engine, embedding_function=_fake_embed(4), dim=4, collection_name=table)
        try:
            with pytest.raises(ValueError):
                store.upsert_texts(["hello"], metadatas=[{"score": bad_value}], ids=["v1"])
        finally:
            with pg_engine.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS {table}"))

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_vector_store_import_vectors_rejects_non_finite(self, pg_engine, bad_value) -> None:
        table = f"t{uuid.uuid4().hex[:8]}_nfimp"
        store = PgVectorStore(pg_engine, embedding_function=_fake_embed(4), dim=4, collection_name=table)
        try:
            with pytest.raises(ValueError):
                store.import_vectors(
                    [{"id": "v1", "document": "doc", "metadata": {"score": bad_value}, "embedding": [0.1, 0.2, 0.3, 0.4]}],
                    pack_id="packA",
                )
        finally:
            with pg_engine.begin() as conn:
                conn.execute(text(f"DROP TABLE IF EXISTS {table}"))


# ---------------------------------------------------------------------------
# #516 G2/G4/G8: source and helper state under concurrent writers (needs a real
# PostgreSQL; implemented-unrun without OPENCRAB_PG_TEST_URL)
# ---------------------------------------------------------------------------


def _stop_threads(started, events, timeout=5):
    """Release every event, join the started threads with a bound, return the live ones."""
    for event in events:
        event.set()
    for thread in started:
        thread.join(timeout)
    return [thread for thread in started if thread.is_alive()]


def _lock_waiter_seen(pg_engine, schema: str) -> bool:
    """True while some backend waits on a lock in a FOR UPDATE statement of this schema."""
    with pg_engine.connect() as conn:
        count = conn.execute(
            text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE wait_event_type='Lock' AND pid <> pg_backend_pid() "
                "AND query ILIKE :pattern"
            ),
            {"pattern": f"%{schema}%doc_sources%FOR UPDATE%"},
        ).scalar_one()
    return count > 0


def _stored_rows(pg_engine, schema: str, ids: list[str], with_time: bool = False) -> dict:
    """Read the stored source and helper rows of ``ids`` directly, without any store reader.

    A missing helper row stays missing here. The store readers would read it as legacy complete.
    The driver already decodes jsonb values. A second json.loads would make a JSON string scalar
    equal to the object that it spells. So the test compares the values as the driver returns them."""
    time_column = ", ingested_at" if with_time else ""
    with pg_engine.connect() as conn:
        sources = conn.execute(
            text(
                f'SELECT source_id, text, metadata{time_column} FROM "{schema}".doc_sources '
                "WHERE source_id = ANY(:ids) ORDER BY source_id"
            ),
            {"ids": ids},
        ).fetchall()
        helpers = conn.execute(
            text(
                f'SELECT source_id, source_integrity FROM "{schema}".doc_source_integrity '
                "WHERE source_id = ANY(:ids) ORDER BY source_id"
            ),
            {"ids": ids},
        ).fetchall()
    return {
        "sources": [tuple(row) for row in sources],
        "helpers": [tuple(row) for row in helpers],
    }


def _complete_helper(text_value: str) -> dict:
    import hashlib

    return {"version": 1, "state": "complete", "text_digest": hashlib.sha256(text_value.encode("utf-8")).hexdigest()}


def _lock_waiter_on(pg_engine, schema: str, table: str) -> bool:
    """True while some backend waits on a lock in a statement that names this schema and table."""
    with pg_engine.connect() as conn:
        count = conn.execute(
            text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE wait_event_type='Lock' AND pid <> pg_backend_pid() "
                "AND query ILIKE :pattern"
            ),
            {"pattern": f"%{schema}%{table}%"},
        ).scalar_one()
    return count > 0


class TestPgDocSourceIntegrityLifecycle:
    def test_locked_metadata_rewrite_rejects_concurrent_state_change(self, pg_engine):
        """RW-PG-01. The writer and the rewrite run in two threads with two
        connections. The rewrite lock attempt is taken from the statement hook of
        the rewrite thread only. The main thread then observes the waiting backend in
        pg_stat_activity, so the block is seen and not inferred from elapsed time."""
        from sqlalchemy import event

        schema = f"t{uuid.uuid4().hex[:12]}_rw"
        store = PgDocStore(pg_engine, schema=schema)
        writer_locked = threading.Event()
        rewrite_lock_attempted = threading.Event()
        writer_committed = threading.Event()
        rewrite_done = threading.Event()
        release_writer = threading.Event()
        errors: list[BaseException] = []
        thread_ids: dict[str, int] = {}
        hook_seen: list[tuple[str, bool]] = []
        started: list[threading.Thread] = []
        listening = False

        def observe_lock(_conn, _cursor, statement, _params, _context, _many):
            if "FOR UPDATE" in statement and "doc_sources" in statement:
                from_rewrite = threading.get_ident() == thread_ids.get("rewrite")
                hook_seen.append((statement[:40], from_rewrite))
                if from_rewrite:
                    rewrite_lock_attempted.set()

        try:
            store.upsert_source("source", "body", {"pack_id": "pack"})
            stale = store.read_source_state_exact("source")
            assert stale is not None and stale.complete
            event.listen(pg_engine, "before_cursor_execute", observe_lock)
            listening = True

            def writer():
                thread_ids["writer"] = threading.get_ident()
                try:
                    with pg_engine.begin() as conn:
                        conn.execute(text(f'SELECT source_id FROM "{schema}".doc_sources WHERE source_id=\'source\' FOR UPDATE'))
                        writer_locked.set()
                        assert release_writer.wait(10)
                        conn.execute(
                            text(f'UPDATE "{schema}".doc_source_integrity SET source_integrity=CAST(:state AS jsonb) WHERE source_id=\'source\''),
                            {"state": json.dumps({"version": 1, "state": "unknown"})},
                        )
                except BaseException as exc:  # pragma: no cover - asserted below
                    errors.append(exc)
                finally:
                    writer_committed.set()

            def rewrite():
                thread_ids["rewrite"] = threading.get_ident()
                try:
                    with pytest.raises(ValueError, match="source state changed"):
                        store.rewrite_source_metadata("source", {"pack_id": "rewrite"}, stale)
                except BaseException as exc:  # pragma: no cover - asserted below
                    errors.append(exc)
                finally:
                    rewrite_done.set()

            writer_thread = threading.Thread(target=writer)
            writer_thread.start()
            started.append(writer_thread)
            assert writer_locked.wait(10)
            rewrite_thread = threading.Thread(target=rewrite)
            rewrite_thread.start()
            started.append(rewrite_thread)
            assert rewrite_lock_attempted.wait(10), hook_seen
            poll = threading.Event()
            for _ in range(1000):
                if _lock_waiter_seen(pg_engine, schema):
                    break
                poll.wait(0.01)
            else:
                pytest.fail("no backend was seen waiting on the writer's row lock")
            assert not rewrite_done.is_set(), "the rewrite must wait on the writer's row lock"
            release_writer.set()
            assert writer_committed.wait(10)
            assert rewrite_done.wait(10)
            assert not errors
            assert thread_ids["writer"] != thread_ids["rewrite"]
            assert any(not from_rewrite for _statement, from_rewrite in hook_seen), "the writer lock was seen"
            current = store.read_source_state_exact("source")
            assert current is not None and current.complete is False
            assert store.get_source("source")["metadata"]["pack_id"] == "pack"
        finally:
            alive = _stop_threads(started, [release_writer])
            if listening:
                event.remove(pg_engine, "before_cursor_execute", observe_lock)
            if not alive:
                _drop_schema(pg_engine, schema)
        assert not alive, "a test thread is still alive; the schema was kept"

    # ------------------------------------------------------------------
    # #516 PG-DEL-01..03: PgDocStore.delete_sources_with_state
    #
    # These cases need a real PostgreSQL. They stay skipped without
    # OPENCRAB_PG_TEST_URL. Each case names its threads, keeps every wait
    # bounded, releases every event in ``finally`` and keeps the schema when a
    # thread is still alive.
    # ------------------------------------------------------------------

    def test_source_delete_writer_same_id_has_no_orphan_helper(self, pg_engine):
        """PG-DEL-01. The deleter removes the source row first and pauses before it
        removes the helper row. A writer for the same ID starts then. The writer INSERT waits on the deleted row. So the old helper cannot be removed after the writer stored a new helper. The final source and helper
        are the writer's whole new state and no helper row lacks a source row."""
        import hashlib

        from sqlalchemy import event

        schema = f"t{uuid.uuid4().hex[:12]}_dw"
        store = PgDocStore(pg_engine, schema=schema)
        deleter_paused = threading.Event()
        release_deleter = threading.Event()
        deleter_done = threading.Event()
        writer_done = threading.Event()
        errors: list[BaseException] = []
        thread_ids: dict[str, int] = {}
        deleted: list[int] = []
        started: list[threading.Thread] = []
        listening = False
        new_text = "new body"

        def pause_before_helper_delete(_conn, _cursor, statement, _params, _context, _many):
            if (
                threading.get_ident() == thread_ids.get("deleter")
                and statement.lstrip().upper().startswith("DELETE")
                and "doc_source_integrity" in statement
            ):
                deleter_paused.set()
                assert release_deleter.wait(10), "the deleter was never released"

        try:
            store.upsert_source("source", "old body", {"pack_id": "pack"})
            event.listen(pg_engine, "before_cursor_execute", pause_before_helper_delete)
            listening = True

            def deleter():
                thread_ids["deleter"] = threading.get_ident()
                try:
                    deleted.append(store.delete_sources_with_state(["source"]))
                except BaseException as exc:  # pragma: no cover - asserted below
                    errors.append(exc)
                finally:
                    deleter_done.set()

            def writer():
                thread_ids["writer"] = threading.get_ident()
                try:
                    store.upsert_source("source", new_text, {"pack_id": "pack"})
                except BaseException as exc:  # pragma: no cover - asserted below
                    errors.append(exc)
                finally:
                    writer_done.set()

            deleter_thread = threading.Thread(target=deleter, name="pgdel01-deleter")
            deleter_thread.start()
            started.append(deleter_thread)
            assert deleter_paused.wait(10), "the deleter never reached the helper delete"
            writer_thread = threading.Thread(target=writer, name="pgdel01-writer")
            writer_thread.start()
            started.append(writer_thread)
            poll = threading.Event()
            for _ in range(1000):
                if _lock_waiter_on(pg_engine, schema, "doc_sources"):
                    break
                poll.wait(0.01)
            else:
                pytest.fail("the writer was not seen waiting on the deleted source row")
            assert not writer_done.is_set(), "the writer must wait for the delete to finish"
            release_deleter.set()
            assert deleter_done.wait(10) and writer_done.wait(10)
            assert not errors, errors
            assert thread_ids["deleter"] != thread_ids["writer"]
            assert deleted == [1]
            assert _stored_rows(pg_engine, schema, ["source"]) == {
                "sources": [("source", new_text, {"pack_id": "pack"})],
                "helpers": [("source", _complete_helper(new_text))],
            }
            with pg_engine.connect() as conn:
                source_text = conn.execute(
                    text(f'SELECT text FROM "{schema}".doc_sources WHERE source_id=\'source\'')
                ).scalar_one()
                orphans = conn.execute(
                    text(
                        f'SELECT count(*) FROM "{schema}".doc_source_integrity i '
                        f'LEFT JOIN "{schema}".doc_sources s ON s.source_id = i.source_id '
                        "WHERE s.source_id IS NULL"
                    )
                ).scalar_one()
            assert source_text == new_text
            assert orphans == 0
            state = store.read_source_state_exact("source")
            assert state is not None and state.complete is True
            assert state.text == new_text
            assert state.text_digest == hashlib.sha256(new_text.encode("utf-8")).hexdigest()
        finally:
            alive = _stop_threads(started, [release_deleter])
            if listening:
                event.remove(pg_engine, "before_cursor_execute", pause_before_helper_delete)
            if not alive:
                _drop_schema(pg_engine, schema)
        assert not alive, "a test thread is still alive; the schema was kept"

    def test_absent_delete_does_not_remove_new_helper(self, pg_engine):
        """PG-DEL-02. The ID has no source row. The deleter's source DELETE removes
        nothing and the deleter pauses. A writer then stores a new source and helper
        for that ID. When the deleter continues it must not touch the helper, because
        it deleted no source row."""
        from sqlalchemy import event

        schema = f"t{uuid.uuid4().hex[:12]}_ad"
        store = PgDocStore(pg_engine, schema=schema)
        source_delete_done = threading.Event()
        release_deleter = threading.Event()
        deleter_done = threading.Event()
        errors: list[BaseException] = []
        thread_ids: dict[str, int] = {}
        deleted: list[int] = []
        started: list[threading.Thread] = []
        listening = False

        def pause_after_source_delete(_conn, _cursor, statement, _params, _context, _many):
            if (
                threading.get_ident() == thread_ids.get("deleter")
                and statement.lstrip().upper().startswith("DELETE")
                and "doc_sources" in statement
            ):
                source_delete_done.set()
                assert release_deleter.wait(10), "the deleter was never released"

        try:
            event.listen(pg_engine, "after_cursor_execute", pause_after_source_delete)
            listening = True

            def deleter():
                thread_ids["deleter"] = threading.get_ident()
                try:
                    deleted.append(store.delete_sources_with_state(["fresh"]))
                except BaseException as exc:  # pragma: no cover - asserted below
                    errors.append(exc)
                finally:
                    deleter_done.set()

            deleter_thread = threading.Thread(target=deleter, name="pgdel02-deleter")
            deleter_thread.start()
            started.append(deleter_thread)
            assert source_delete_done.wait(10), "the deleter never ran its source DELETE"
            store.upsert_source("fresh", "fresh body", {"pack_id": "pack"})
            release_deleter.set()
            assert deleter_done.wait(10)
            assert not errors, errors
            assert deleted == [0]
            with pg_engine.connect() as conn:
                helper_rows = conn.execute(
                    text(f'SELECT count(*) FROM "{schema}".doc_source_integrity WHERE source_id=\'fresh\'')
                ).scalar_one()
                source_rows = conn.execute(
                    text(f'SELECT count(*) FROM "{schema}".doc_sources WHERE source_id=\'fresh\'')
                ).scalar_one()
            assert (source_rows, helper_rows) == (1, 1)
            assert _stored_rows(pg_engine, schema, ["fresh"]) == {
                "sources": [("fresh", "fresh body", {"pack_id": "pack"})],
                "helpers": [("fresh", _complete_helper("fresh body"))],
            }
            state = store.read_source_state_exact("fresh")
            assert state is not None and state.complete is True
        finally:
            alive = _stop_threads(started, [release_deleter])
            if listening:
                event.remove(pg_engine, "after_cursor_execute", pause_after_source_delete)
            if not alive:
                _drop_schema(pg_engine, schema)
        assert not alive, "a test thread is still alive; the schema was kept"

    @pytest.mark.parametrize("failure", ["deadlock", "serialization"])
    def test_source_helper_deadlock_or_serialization_rolls_back_and_raises(self, pg_engine, failure):
        """PG-DEL-03. The product deletes the source before the helper, so the real
        deadlock cannot arise from this store alone. The case injects the PostgreSQL
        error at the helper DELETE of the second ID. It checks that the error reaches
        the caller and that the transaction restores every row of both IDs."""
        import psycopg2.errors as pg_errors
        from sqlalchemy import event
        from sqlalchemy.exc import OperationalError

        error_type = {
            "deadlock": pg_errors.DeadlockDetected,
            "serialization": pg_errors.SerializationFailure,
        }[failure]
        schema = f"t{uuid.uuid4().hex[:12]}_df"
        store = PgDocStore(pg_engine, schema=schema)
        injected: list[str] = []
        listening = False

        def fail_second_helper_delete(_conn, _cursor, statement, params, _context, _many):
            if (
                statement.lstrip().upper().startswith("DELETE")
                and "doc_source_integrity" in statement
                and isinstance(params, dict)
                and params.get("source_id") == "b"
            ):
                injected.append(failure)
                raise OperationalError(statement, params, error_type(f"injected {failure}"))

        def counts():
            with pg_engine.connect() as conn:
                return tuple(
                    conn.execute(
                        text(f'SELECT count(*) FROM "{schema}".{table} WHERE source_id IN (\'a\', \'b\')')
                    ).scalar_one()
                    for table in ("doc_sources", "doc_source_integrity")
                )

        try:
            store.upsert_source("a", "text a", {"pack_id": "pack"})
            store.upsert_source("b", "text b", {"pack_id": "pack"})
            assert counts() == (2, 2)
            before = _stored_rows(pg_engine, schema, ["a", "b"], with_time=True)
            assert [row[0] for row in before["helpers"]] == ["a", "b"]
            event.listen(pg_engine, "before_cursor_execute", fail_second_helper_delete)
            listening = True
            with pytest.raises(OperationalError) as raised:
                store.delete_sources_with_state(["a", "b"])
            assert isinstance(raised.value.orig, error_type)
            assert injected == [failure]
            # The first ID's source and helper deletes were in the same transaction.
            assert counts() == (2, 2)
            assert _stored_rows(pg_engine, schema, ["a", "b"], with_time=True) == before, (
                "rollback must restore every stored value, the ingestion time included"
            )
            for source_id in ("a", "b"):
                state = store.read_source_state_exact(source_id)
                assert state is not None and state.complete is True
            event.remove(pg_engine, "before_cursor_execute", fail_second_helper_delete)
            listening = False
            # The store stays usable: the same call now succeeds and removes everything.
            assert store.delete_sources_with_state(["a", "b"]) == 2
            assert counts() == (0, 0)
        finally:
            if listening:
                event.remove(pg_engine, "before_cursor_execute", fail_second_helper_delete)
            _drop_schema(pg_engine, schema)


class TestPgDocSourceIntegrityBootstrap:
    def test_legacy_doc_sources_adds_integrity_before_source_state_reads(self, pg_engine):
        """FIX-PG-01. A schema that holds only the pre-helper tables gets the helper
        table when the store opens. A legacy row without a helper row reads as the
        backend legacy state, and a new write creates its helper row."""
        from opencrab.stores._sql_dialect import POSTGRES
        from opencrab.stores._sql_doc_base import DOC_STORE_SCHEMA

        schema = f"t{uuid.uuid4().hex[:12]}_bs"
        try:
            with pg_engine.begin() as conn:
                conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                for ddl in POSTGRES.render_ddl(DOC_STORE_SCHEMA, schema_name=schema):
                    if "doc_source_integrity" not in ddl:
                        conn.execute(text(ddl))
                conn.execute(
                    text(
                        f'INSERT INTO "{schema}".doc_sources (source_id, text, metadata, ingested_at) '
                        "VALUES ('legacy', 'old text', CAST(:metadata AS jsonb), now())"
                    ),
                    {"metadata": json.dumps({"pack_id": "pack"})},
                )
                before = conn.execute(
                    text("SELECT to_regclass(:name)"), {"name": f'"{schema}".doc_source_integrity'}
                ).scalar_one()
            assert before is None, "the fixture must start without the helper table"

            store = PgDocStore(pg_engine, schema=schema)
            assert store.available
            with pg_engine.connect() as conn:
                after = conn.execute(
                    text("SELECT to_regclass(:name)"), {"name": f'"{schema}".doc_source_integrity'}
                ).scalar_one()
            assert after is not None, "opening the store must create the helper table"

            def helper_ids():
                with pg_engine.connect() as conn:
                    return {
                        row[0]
                        for row in conn.execute(
                            text(f'SELECT source_id FROM "{schema}".doc_source_integrity')
                        ).fetchall()
                    }

            assert helper_ids() == set()
            state = store.read_source_state_exact("legacy")
            assert state is not None and state.text == "old text"
            assert state.complete is True, "helper absence is the SQL legacy complete state"
            store.upsert_source("fresh", "fresh text", {"pack_id": "pack"})
            assert helper_ids() == {"fresh"}
            assert store.read_source_state_exact("legacy").complete is True
        finally:
            _drop_schema(pg_engine, schema)


class TestPgDocSourceIntegritySnapshot:
    @staticmethod
    def _unknown_copy_state():
        from opencrab.stores._source_integrity import SourceCopyState

        return SourceCopyState("postgresql", "source", "body", None, False)

    def test_same_text_different_pack_unknown_to_complete_has_no_mixed_reader_version(self, pg_engine):
        """PG-SNAP-01. The reader thread calls the product reader. The statement hook
        of the reader thread waits after the first source or helper SELECT until the
        writer has committed the new pack and the complete state. A reader that is
        split into two SELECTs would read the new helper in the second SELECT and
        return a mixed tuple. The one-statement reader returns the whole old version,
        and the statement count of the reader thread is one."""
        import hashlib

        from sqlalchemy import event

        schema = f"t{uuid.uuid4().hex[:12]}_snap"
        store = PgDocStore(pg_engine, schema=schema)
        first_select_done = threading.Event()
        writer_committed = threading.Event()
        reader_ids: dict[str, int] = {}
        reader_statements: list[str] = []
        results: dict[str, object] = {}
        errors: list[BaseException] = []
        started: list[threading.Thread] = []
        listening = False

        def observe(_conn, _cursor, statement, _params, _context, _many):
            if threading.get_ident() != reader_ids.get("reader"):
                return
            if "doc_sources" not in statement and "doc_source_integrity" not in statement:
                return
            reader_statements.append(statement)
            if len(reader_statements) == 1:
                first_select_done.set()
                assert writer_committed.wait(10), "the writer did not commit"

        try:
            store.write_source_copy("source", "body", {"pack_id": "old-pack"}, self._unknown_copy_state())
            event.listen(pg_engine, "after_cursor_execute", observe)
            listening = True

            def reader():
                reader_ids["reader"] = threading.get_ident()
                try:
                    results["old"] = store.get_source_scoped_exact("source", ["old-pack", "new-pack"])
                except BaseException as exc:  # pragma: no cover - asserted below
                    errors.append(exc)
                    first_select_done.set()

            def writer():
                try:
                    assert first_select_done.wait(10)
                    with pg_engine.begin() as conn:
                        conn.execute(
                            text(f'UPDATE "{schema}".doc_sources SET metadata=CAST(:metadata AS jsonb) WHERE source_id=\'source\''),
                            {"metadata": json.dumps({"pack_id": "new-pack"})},
                        )
                        conn.execute(
                            text(f'UPDATE "{schema}".doc_source_integrity SET source_integrity=CAST(:state AS jsonb) WHERE source_id=\'source\''),
                            {"state": json.dumps({"version": 1, "state": "complete", "text_digest": hashlib.sha256(b"body").hexdigest()})},
                        )
                except BaseException as exc:  # pragma: no cover - asserted below
                    errors.append(exc)
                finally:
                    writer_committed.set()

            for target in (writer, reader):
                thread = threading.Thread(target=target)
                thread.start()
                started.append(thread)
            for thread in started:
                thread.join(15)
            assert not errors, errors
            assert len(reader_statements) == 1, reader_statements
            old = results["old"]
            assert old is not None
            assert (old["metadata"]["pack_id"], old["_source_classification"]["complete"]) == ("old-pack", False)
            new = store.get_source_scoped_exact("source", ["old-pack", "new-pack"])
            assert new is not None
            assert (new["metadata"]["pack_id"], new["_source_classification"]["complete"]) == ("new-pack", True)
        finally:
            alive = _stop_threads(started, [first_select_done, writer_committed])
            if listening:
                event.remove(pg_engine, "after_cursor_execute", observe)
            if not alive:
                _drop_schema(pg_engine, schema)
        assert not alive, "a test thread is still alive; the schema was kept"

    def test_two_statement_read_can_mix_versions_premise(self, pg_engine):
        """Premise check, not a product check. Under READ COMMITTED, a reader that reads
        the source row and the helper row in two statements can see a tuple that no
        writer ever committed. The product reader is checked by the test above."""
        import hashlib

        schema = f"t{uuid.uuid4().hex[:12]}_split"
        store = PgDocStore(pg_engine, schema=schema)
        try:
            store.write_source_copy("source", "body", {"pack_id": "old-pack"}, self._unknown_copy_state())
            with pg_engine.connect() as reader:
                pack_before = reader.execute(
                    text(f'SELECT metadata->>\'pack_id\' FROM "{schema}".doc_sources WHERE source_id=\'source\'')
                ).scalar_one()
                with pg_engine.begin() as writer:
                    writer.execute(
                        text(f'UPDATE "{schema}".doc_sources SET metadata=CAST(:metadata AS jsonb) WHERE source_id=\'source\''),
                        {"metadata": json.dumps({"pack_id": "new-pack"})},
                    )
                    writer.execute(
                        text(f'UPDATE "{schema}".doc_source_integrity SET source_integrity=CAST(:state AS jsonb) WHERE source_id=\'source\''),
                        {"state": json.dumps({"version": 1, "state": "complete", "text_digest": hashlib.sha256(b"body").hexdigest()})},
                    )
                state_after = reader.execute(
                    text(f'SELECT source_integrity->>\'state\' FROM "{schema}".doc_source_integrity WHERE source_id=\'source\'')
                ).scalar_one()
            # Mixed tuple: the old pack with the new complete state. No commit ever had it.
            assert (pack_before, state_after) == ("old-pack", "complete")
            whole = store.get_source_scoped_exact("source", ["old-pack", "new-pack"])
            assert (whole["metadata"]["pack_id"], whole["_source_classification"]["complete"]) == ("new-pack", True)
            assert store.get_source_scoped_exact("source", ["old-pack"]) is None
        finally:
            _drop_schema(pg_engine, schema)


@pytest.mark.parametrize("raw", ["null", "[]", '"broken"'])
def test_pg_corrupt_nearest_does_not_take_a_scoped_place(pg_engine, raw):
    """팩 열이 일치하는 손상 행이 정상 행을 밀어내지 않는다."""
    table = f"t{uuid.uuid4().hex[:8]}_rank"
    store = PgVectorStore(pg_engine, embedding_function=_fake_embed(4), dim=4, collection_name=table)
    try:
        store.upsert_precomputed(
            ["A", "B", "C"], [{"pack_id": "one", "space": "resource"}] * 3, ["bad", "near", "far"],
            [_fake_embed(4)(["A"])[0], [1, 0, 0, 0], [-1, 0, 0, 0]],
        )
        with pg_engine.begin() as conn:
            conn.execute(text(f"UPDATE {table} SET metadata=CAST(:raw AS jsonb) WHERE node_id='bad'"), {"raw": raw})
        assert store.get_by_id("bad")["property_decode_error"] is True
        for where in ({"pack_id": "one"}, {"pack_id": {"$in": ["one", "two"]}}, {"space": "resource"}):
            assert [hit["id"] for hit in store.query("A", 2, where)] == ["near", "far"]
    finally:
        store.close()
        with pg_engine.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
