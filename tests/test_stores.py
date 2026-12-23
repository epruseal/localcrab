"""
Tests for store adapters.

These tests run without any services.
"""

from __future__ import annotations

import pytest

# ---------------------------------------------------------------------------
# Vector metadata
# ---------------------------------------------------------------------------


class TestVectorMetadata:
    def test_sanitize_metadata(self):
        from opencrab.stores._vector_base import sanitize_metadata

        meta = {
            "str_val": "hello",
            "int_val": 42,
            "float_val": 3.14,
            "bool_val": True,
            "none_val": None,
            "list_val": [1, 2, 3],
            "dict_val": {"nested": "obj"},
        }
        cleaned = sanitize_metadata(meta)
        assert cleaned["str_val"] == "hello"
        assert cleaned["int_val"] == 42
        assert cleaned["float_val"] == 3.14
        assert cleaned["bool_val"] is True
        assert cleaned["none_val"] == ""
        assert cleaned["list_val"] == "[1, 2, 3]"
        assert cleaned["dict_val"] == "{'nested': 'obj'}"


# ---------------------------------------------------------------------------
# SQL store unit tests (uses SQLite in-memory)
# ---------------------------------------------------------------------------


class TestSQLStoreUnit:
    @pytest.fixture
    def sql_store(self):
        from opencrab.stores.sql_store import SQLStore

        return SQLStore("sqlite:///:memory:")

    def test_connects_with_sqlite(self, sql_store):
        assert sql_store.available is True

    def test_ping_returns_true_with_sqlite(self, sql_store):
        assert sql_store.ping() is True

    def test_register_node(self, sql_store):
        # Should not raise
        sql_store.register_node("subject", "User", "user-001")

    def test_register_node_idempotent(self, sql_store):
        sql_store.register_node("subject", "User", "user-002")
        sql_store.register_node("subject", "User", "user-002")  # duplicate OK

    def test_register_edge(self, sql_store):
        sql_store.register_node("subject", "User", "u1")
        sql_store.register_node("resource", "Project", "p1")
        sql_store.register_edge("subject", "u1", "owns", "resource", "p1")

    def test_register_edge_idempotent(self, sql_store):
        sql_store.register_node("subject", "User", "u2")
        sql_store.register_node("resource", "Project", "p2")
        sql_store.register_edge("subject", "u2", "owns", "resource", "p2")
        sql_store.register_edge("subject", "u2", "owns", "resource", "p2")  # duplicate OK

    def test_table_counts_returns_dict(self, sql_store):
        counts = sql_store.table_counts()
        assert isinstance(counts, dict)
        assert "ontology_nodes" in counts
        assert "rebac_policies" in counts
        # #144: users/api_tokens/packs tables added alongside rebac_policies.
        assert counts["users"] == 0
        assert counts["api_tokens"] == 0
        assert counts["packs"] == 0

    def test_table_counts_on_store_with_create_tables_false(self, tmp_path):
        """A store opened with create_tables=False (e.g.
        factory.make_billing_sql_store) has NO tables at all -- table_counts
        must not raise "no such table", just report an empty dict."""
        from opencrab.stores.sql_store import SQLStore

        store = SQLStore(f"sqlite:///{tmp_path / 'empty.db'}", create_tables=False)
        assert store.table_counts() == {}

    def test_table_counts_on_pre_144_database(self, tmp_path):
        """A database created before #144 has only the original five
        tables -- users/api_tokens/packs don't exist yet. table_counts must
        report counts for the five that exist and simply omit the rest,
        not raise."""
        from sqlalchemy import create_engine, text

        from opencrab.stores.sql_store import SQLStore

        db_path = tmp_path / "pre144.db"
        pre_144_tables = [
            """
            CREATE TABLE ontology_nodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, space TEXT NOT NULL,
                node_type TEXT NOT NULL, node_id TEXT NOT NULL
            )
            """,
            "CREATE TABLE ontology_edges (id INTEGER PRIMARY KEY AUTOINCREMENT)",
            "CREATE TABLE impact_records (id INTEGER PRIMARY KEY AUTOINCREMENT)",
            "CREATE TABLE lever_simulations (id INTEGER PRIMARY KEY AUTOINCREMENT)",
            "CREATE TABLE rebac_policies (id INTEGER PRIMARY KEY AUTOINCREMENT)",
        ]
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            for ddl in pre_144_tables:
                conn.execute(text(ddl))
        engine.dispose()

        store = SQLStore(f"sqlite:///{db_path}", create_tables=False)
        counts = store.table_counts()
        assert set(counts) == {
            "ontology_nodes", "ontology_edges", "impact_records",
            "lever_simulations", "rebac_policies",
        }
        assert "users" not in counts
        assert "api_tokens" not in counts
        assert "packs" not in counts

    def test_fresh_schema_rejects_is_local_out_of_domain(self, sql_store):
        from sqlalchemy import text
        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError):
            with sql_store._engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO users (user_id, display_name, is_local) "
                        "VALUES ('u1', 'Bad', 2)"
                    )
                )

    def test_fresh_schema_rejects_disabled_out_of_domain(self, sql_store):
        from sqlalchemy import text
        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError):
            with sql_store._engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO users (user_id, display_name, disabled) "
                        "VALUES ('u1', 'Bad', 2)"
                    )
                )

    def test_fresh_schema_rejects_second_local_user(self, sql_store):
        from sqlalchemy import text
        from sqlalchemy.exc import IntegrityError

        with sql_store._engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (user_id, display_name, is_local) "
                    "VALUES ('u1', 'Local One', 1)"
                )
            )
        with pytest.raises(IntegrityError):
            with sql_store._engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO users (user_id, display_name, is_local) "
                        "VALUES ('u2', 'Local Two', 1)"
                    )
                )

    def test_unavailable_store_raises(self):
        from opencrab.stores.sql_store import SQLStore

        store = SQLStore("postgresql://invalid:invalid@invalid-host:5432/invalid")
        assert store.available is False

    def test_ping_false_when_unavailable(self):
        from opencrab.stores.sql_store import SQLStore

        store = SQLStore("postgresql://invalid:invalid@invalid-host:5432/invalid")
        assert store.ping() is False


# ---------------------------------------------------------------------------
# Billing hooks unit tests
# ---------------------------------------------------------------------------


class TestBillingHooksUnit:
    def test_billing_emit_records_sqlite_event(self):
        from opencrab.billing.hooks import BillingHooks
        from opencrab.stores.sql_store import SQLStore

        store = SQLStore("sqlite:///:memory:")
        hooks = BillingHooks(store)
        event = hooks.emit("query", metadata={"question": "hello"})

        usage = hooks.get_usage()
        events = hooks.list_events()

        assert event["event_type"] == "query"
        assert usage["total"] == 1
        assert usage["by_type"] == {"query": 1}
        assert events[0]["event_id"] == event["event_id"]

    def test_postgres_billing_insert_sql_uses_cast_not_colon_cast(self):
        from sqlalchemy import text
        from sqlalchemy.dialects import postgresql

        from opencrab.billing.hooks import _insert_event_sql

        sql = _insert_event_sql(is_sqlite=False)
        compiled = str(text(sql).compile(dialect=postgresql.dialect()))

        assert "CAST(" in sql
        assert "::jsonb" not in sql.lower()
        assert "ON CONFLICT" in sql
        assert "%(meta)s" in compiled


# ---------------------------------------------------------------------------
# LocalGraphStore unit tests (uses on-disk SQLite under tmp_path)
# ---------------------------------------------------------------------------


class TestLocalGraphStore:
    def _store(self, tmp_path):
        from opencrab.stores.local_graph_store import LocalGraphStore

        return LocalGraphStore(db_path=str(tmp_path / "graph.db"))

    def test_lookup_node_type_returns_actual_type(self, tmp_path):
        store = self._store(tmp_path)
        store.upsert_node("ChiefSupervisor", "kim_oo", {"name": "김OO"}, space_id="subject")
        assert store.lookup_node_type("kim_oo") == "ChiefSupervisor"

    def test_lookup_node_type_returns_none_for_missing(self, tmp_path):
        store = self._store(tmp_path)
        assert store.lookup_node_type("does_not_exist") is None

    def test_builder_edge_preserves_real_node_type_in_local_mode(self, tmp_path):
        """Regression: OntologyBuilder.add_edge used to flatten from_type/to_type
        to per-space defaults in sqlite mode, so edges between two
        Team nodes — or any subject-space pair other than the per-space
        default — would end up with the default label on both ends and
        graph traversal could not match the real types.

        With the lookup_node_type method on LocalGraphStore, the builder now resolves the actual node_type from the
        store and writes typed edges in either mode.
        """
        from opencrab.auth import Principal, principal_scope
        from opencrab.ontology.builder import OntologyBuilder
        from opencrab.pack.ownership import create_pack
        from opencrab.stores.local_graph_store import LocalGraphStore
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
        from opencrab.stores.sql_store import SQLStore

        graph = LocalGraphStore(db_path=str(tmp_path / "graph.db"))
        doc = LocalSQLDocStore(str(tmp_path / "doc_store.db"))
        sql = SQLStore(url=f"sqlite:///{tmp_path / 'registry.db'}")
        builder = OntologyBuilder(graph, doc, sql)

        # #148: add_node/add_edge now authorize the write via
        # current_principal() (assert_writable) -- a principal must be bound
        # and the target pack_id must exist in the packs registry first.
        principal = Principal(user_id="test-user", is_local=True, disabled=False)
        from tests._pack_fixtures import ensure_test_user

        ensure_test_user(sql, principal.user_id)
        create_pack(sql, principal.user_id, "pack-1")
        with principal_scope(principal):
            builder.add_node(
                space="subject", node_type="Team", node_id="team_alpha",
                properties={"name": "Team Alpha"}, pack_id="pack-1",
            )
            builder.add_node(
                space="resource", node_type="Document", node_id="doc_42",
                properties={"title": "Sample Doc"}, pack_id="pack-1",
            )
            builder.add_edge(
                from_space="subject", from_id="team_alpha", relation="owns",
                to_space="resource", to_id="doc_42", pack_id="pack-1",
            )

        # The edge should carry the real node_types (Team / Document),
        # not the per-space defaults (User / Project).
        import sqlite3
        conn = sqlite3.connect(str(tmp_path / "graph.db"))
        row = conn.execute(
            "SELECT from_type, to_type FROM graph_edges "
            "WHERE from_id='team_alpha' AND to_id='doc_42' AND relation='owns'"
        ).fetchone()
        conn.close()
        assert row == ("Team", "Document")


class TestBuilderSubjectIdAudit:
    """Issue #119: the caller's identity must reach the doc store's audit log
    (log_event), not just billing.

    #148 changed how that identity gets to the builder: ``subject_id`` is no
    longer an ``add_node``/``add_edge`` keyword argument -- the builder now
    derives it internally from the BOUND PRINCIPAL
    (``opencrab.auth.current_principal()``, via ``write_gate.stamp``) and
    always logs ``principal.user_id`` as ``subject_id``. It can no longer be
    ``None``: a principal is now mandatory (``add_node``/``add_edge`` raise
    ``LookupError`` with none bound), so the old "omitted subject_id keeps
    existing behaviour (None)" case no longer exists as a callable shape.
    These tests replace it with "a different bound principal's writes are
    attributed to THAT principal, not the first" -- the same non-hardcoded
    plumbing guarantee the old pair of tests gave, adapted to the new
    mechanism. They exercise the REAL LocalSQLDocStore (not a mock) so the
    audit trail is checked end to end: bound principal -> builder call ->
    log_event -> get_audit_log.
    """

    def _builder(self, tmp_path):
        from opencrab.ontology.builder import OntologyBuilder
        from opencrab.pack.ownership import create_pack
        from opencrab.stores.local_graph_store import LocalGraphStore
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
        from opencrab.stores.sql_store import SQLStore

        graph = LocalGraphStore(db_path=str(tmp_path / "graph.db"))
        doc = LocalSQLDocStore(str(tmp_path / "doc_store.db"))
        sql = SQLStore(url=f"sqlite:///{tmp_path / 'registry.db'}")
        # Each principal below needs its own owned pack to write into
        # (add_node/add_edge authorize via assert_writable, #148).
        from tests._pack_fixtures import ensure_test_user

        ensure_test_user(sql, "actor-1")
        ensure_test_user(sql, "actor-2")
        create_pack(sql, "actor-1", "pack-1")
        create_pack(sql, "actor-2", "pack-2")
        return OntologyBuilder(graph, doc, sql), doc

    def test_add_node_subject_id_is_the_bound_principals_user_id(self, tmp_path):
        from opencrab.auth import Principal, principal_scope

        builder, doc = self._builder(tmp_path)
        with principal_scope(Principal(user_id="actor-1", is_local=True, disabled=False)):
            builder.add_node(
                space="subject", node_type="User", node_id="u1",
                properties={"name": "Alice", "email": "alice@example.com", "role": "admin"},
                pack_id="pack-1",
            )
        entries = doc.get_audit_log(event_type="node_upsert")
        assert len(entries) == 1
        assert entries[0]["subject_id"] == "actor-1"

    def test_add_node_subject_id_follows_a_different_bound_principal(self, tmp_path):
        from opencrab.auth import Principal, principal_scope

        builder, doc = self._builder(tmp_path)
        with principal_scope(Principal(user_id="actor-2", is_local=True, disabled=False)):
            builder.add_node(
                space="subject", node_type="User", node_id="u1",
                properties={"name": "Alice", "email": "alice@example.com", "role": "admin"},
                pack_id="pack-2",
            )
        entries = doc.get_audit_log(event_type="node_upsert")
        assert len(entries) == 1
        assert entries[0]["subject_id"] == "actor-2"

    def test_add_edge_subject_id_is_the_bound_principals_user_id(self, tmp_path):
        from opencrab.auth import Principal, principal_scope

        builder, doc = self._builder(tmp_path)
        with principal_scope(Principal(user_id="actor-1", is_local=True, disabled=False)):
            builder.add_node(
                space="subject", node_type="Team", node_id="team_alpha",
                properties={"name": "Alpha"}, pack_id="pack-1",
            )
            builder.add_node(
                space="resource", node_type="Document", node_id="doc_42",
                properties={"title": "Doc"}, pack_id="pack-1",
            )
            builder.add_edge(
                from_space="subject", from_id="team_alpha", relation="owns",
                to_space="resource", to_id="doc_42", pack_id="pack-1",
            )
        entries = doc.get_audit_log(event_type="edge_upsert")
        assert len(entries) == 1
        assert entries[0]["subject_id"] == "actor-1"

    def test_add_edge_subject_id_follows_a_different_bound_principal(self, tmp_path):
        from opencrab.auth import Principal, principal_scope

        builder, doc = self._builder(tmp_path)
        with principal_scope(Principal(user_id="actor-2", is_local=True, disabled=False)):
            builder.add_node(
                space="subject", node_type="Team", node_id="team_alpha",
                properties={"name": "Alpha"}, pack_id="pack-2",
            )
            builder.add_node(
                space="resource", node_type="Document", node_id="doc_42",
                properties={"title": "Doc"}, pack_id="pack-2",
            )
            builder.add_edge(
                from_space="subject", from_id="team_alpha", relation="owns",
                to_space="resource", to_id="doc_42", pack_id="pack-2",
            )
        entries = doc.get_audit_log(event_type="edge_upsert")
        assert len(entries) == 1
        assert entries[0]["subject_id"] == "actor-2"
