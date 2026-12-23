"""Behavioral issue #80 graph-store qualification tests.

SQLite tests use real temporary databases.  PostgreSQL tests are enabled only
by the disposable service environment prepared by CI.
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from opencrab.common.graph_identity import (
    DryRunMigrationRequest,
    EdgeIdentityConflict,
    GraphMigrationFixtureOnlyError,
    GraphSchemaMigrationRequired,
    NodeIdentityConflict,
    canonical_edge_digest,
)
from opencrab.stores.local_graph_store import LocalGraphStore
from tests.issue80_migration import FixtureHandle

SCRIPTS_DIR = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
import migrate_sqlite_to_pg as fwd  # noqa: E402
import reconcile_doc_graph_nodes as recon  # noqa: E402


def _expect(exc_type: type[BaseException], callback: Callable[[], Any]) -> None:
    with pytest.raises(exc_type):
        callback()


def test_migrate_sqlite_to_pg_graph_apply_refuses_before_target_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Graph apply fails before constructing a target or probing credentials."""
    import sqlalchemy

    engine_calls: list[tuple[Any, ...]] = []
    auth_calls: list[tuple[Any, ...]] = []

    def _poison_engine(*args: Any, **kwargs: Any) -> Any:
        engine_calls.append((args, kwargs))
        raise AssertionError("create_engine must not run")

    def _poison_auth(engine: Any, sql_db_path: str) -> None:
        auth_calls.append((engine, sql_db_path))
        raise AssertionError("check_target_only_auth must not run")

    monkeypatch.setattr(sqlalchemy, "create_engine", _poison_engine)
    monkeypatch.setattr(fwd, "check_target_only_auth", _poison_auth)
    monkeypatch.setattr(sys, "argv", [
        "migrate_sqlite_to_pg.py",
        "--data-dir", str(tmp_path / "does-not-exist"),
        "--only", "graph,sql",
        "--pg-url", "postgresql://127.0.0.1:59999/issue80_test",
    ])

    with pytest.raises(GraphMigrationFixtureOnlyError, match="fixture-only"):
        fwd.main()
    assert engine_calls == []
    assert auth_calls == []


def test_sqlite_identity_and_edge_cas_actual() -> None:
    with tempfile.TemporaryDirectory(prefix="issue80-sqlite-") as tmp:
        store = LocalGraphStore(str(Path(tmp) / "graph.db"))
        try:
            first = store.upsert_node("Person", "n1", {"name": "one"})
            assert first["id"] == "n1"
            assert store.upsert_node("Person", "n1", {"name": "one"}) == first
            _expect(NodeIdentityConflict, lambda: store.upsert_node("Person", "n1", {"name": "two"}))
            _expect(NodeIdentityConflict, lambda: store.upsert_node("Agent", "n1", {"name": "one"}))
            store.upsert_node("Person", "n2", {"name": "two"})
            assert store.upsert_edge("Person", "n1", "knows", "Person", "n2", {"weight": 1})
            old_digest = store.get_node_digest("n1", node_type="Person")
            assert old_digest
            changed = store.reclassify_node(
                "n1", expected_current_digest=old_digest, new_type="Agent",
                new_space_id=None, new_properties={"name": "changed"},
                return_receipt=True,
            )
            assert changed.node_type == "Agent"
            assert store.get_node("Person", "n1") is None
            assert store.get_node("Agent", "n1")["name"] == "changed"
            assert store.get_edge("Agent", "n1", "knows", "Person", "n2") is not None
            _expect(NodeIdentityConflict, lambda: store.reclassify_node(
                "n1", expected_current_digest=old_digest, new_type="Entity",
                new_space_id=None, new_properties={"name": "stale"},
            ))
        finally:
            store.close()


def test_sqlite_schema_classifier_and_public_gate_actual() -> None:
    with tempfile.TemporaryDirectory(prefix="issue80-schema-") as tmp:
        root = Path(tmp)
        fresh = LocalGraphStore(str(root / "fresh.db"))
        try:
            assert fresh.schema_state == "target"
            assert fresh.graph_fingerprint()
        finally:
            fresh.close()
    with FixtureHandle.create() as fixture:
        fixture.create_legacy()
        fixture.seed(nodes=(("Person", "legacy", None, {"name": "legacy"}),))
        legacy = LocalGraphStore(str(fixture.db_path))
        try:
            assert legacy.schema_state == "legacy_migration_required"
            _expect(GraphSchemaMigrationRequired, lambda: legacy.upsert_node("Person", "blocked", {}))
        finally:
            legacy.close()


def test_sqlite_graph_transaction_boundary_actual() -> None:
    with tempfile.TemporaryDirectory(prefix="issue80-graphtx-") as tmp:
        store = LocalGraphStore(str(Path(tmp) / "graph.db"))
        try:
            observed = store._run_graph_tx(
                lambda tx: (id(store._conn), store._conn.in_transaction, tx.fetchone("SELECT 1")[0]),
                exclusive=True,
            )
            assert observed == (id(store._conn), True, 1)
            with pytest.raises(RuntimeError, match="nested"):
                store._run_graph_tx(lambda _tx: store._run_graph_tx(lambda __tx: None))
            before = store.graph_fingerprint()
            def fail(tx: Any) -> None:
                tx.execute("CREATE TABLE issue80_rollback (value TEXT)")
                raise RuntimeError("injected")
            with pytest.raises(RuntimeError, match="injected"):
                store._run_graph_tx(fail, immediate=True)
            assert store.graph_fingerprint() == before
        finally:
            store.close()


def test_sqlite_writer_and_protocol_behavior_actual() -> None:
    with tempfile.TemporaryDirectory(prefix="issue80-writer-") as tmp:
        store = LocalGraphStore(str(Path(tmp) / "graph.db"))
        try:
            store.upsert_node("Person", "a", {"name": "a"})
            store.upsert_node("Person", "b", {"name": "b"})
            assert store.upsert_edge("Person", "a", "knows", "Person", "b", {"weight": 1})
            assert store.get_edge_digest("a", "knows", "b") == canonical_edge_digest(
                "a", "knows", "b", "Person", "Person",
                {"from_id": "a", "relation": "knows", "to_id": "b", "weight": 1},
            )
            _expect(EdgeIdentityConflict, lambda: store.upsert_edge(
                "Person", "a", "knows", "Person", "b", {"weight": 2}
            ))
        finally:
            store.close()


def _required_service_env(*names: str) -> dict[str, str]:
    # CI gives OPENCRAB_ISSUE80_SERVICE_APPLY=1, so a missing service there is a failure and not a skip (#699).
    if not os.environ.get("OPENCRAB_ISSUE80_SERVICE_APPLY"):
        pytest.skip(f"issue80 service tests need {', '.join(names)}")
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        pytest.fail(f"required issue80 service environment is missing: {', '.join(missing)}")
    return {name: os.environ[name] for name in names}


def _pg_service_guard() -> tuple[Any, str]:
    env = _required_service_env("OPENCRAB_PG_TEST_URL", "OPENCRAB_ISSUE80_SERVICE_APPLY")
    if env["OPENCRAB_ISSUE80_SERVICE_APPLY"] != "1":
        pytest.fail("OPENCRAB_ISSUE80_SERVICE_APPLY=1 is required for issue80 service tests")
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    url = make_url(env["OPENCRAB_PG_TEST_URL"])
    if not url.host or not url.database or not url.database.endswith("_test"):
        pytest.fail("issue80 PG service requires a loopback *_test database")
    try:
        addresses = {ipaddress.ip_address(url.host)}
    except ValueError:
        import socket
        try:
            addresses = {ipaddress.ip_address(socket.gethostbyname(url.host))}
        except (OSError, ValueError):
            pytest.fail("issue80 PG service host is not loopback")
    if not all(address.is_loopback for address in addresses):
        pytest.fail("issue80 PG service host is not loopback")
    engine = create_engine(env["OPENCRAB_PG_TEST_URL"])
    with engine.connect() as conn:
        if conn.execute(text("SELECT current_database()")).scalar_one() != url.database:
            engine.dispose()
            pytest.fail("issue80 PG connection database identity differs from DSN")
    return engine, f"issue80_{uuid.uuid4().hex}"


@contextmanager
def _pg_runtime(*, legacy: bool = False) -> Iterator[Any]:
    engine, schema = _pg_service_guard()
    from sqlalchemy import text
    try:
        if legacy:
            with engine.begin() as conn:
                conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                conn.execute(text(f'''CREATE TABLE "{schema}".graph_nodes (
                    node_type TEXT NOT NULL, node_id TEXT NOT NULL, space_id TEXT,
                    properties JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    PRIMARY KEY (node_type,node_id))'''))
                conn.execute(text(f'''CREATE TABLE "{schema}".graph_edges (
                    from_type TEXT NOT NULL, from_id TEXT NOT NULL, relation TEXT NOT NULL,
                    to_type TEXT NOT NULL, to_id TEXT NOT NULL,
                    properties JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    PRIMARY KEY (from_type,from_id,relation,to_type,to_id))'''))
                for statement in (
                    f'''CREATE INDEX idx_nodes_pack ON "{schema}".graph_nodes ((properties->>'pack_id'))''',
                    f'''CREATE INDEX idx_nodes_space ON "{schema}".graph_nodes (space_id)''',
                    f'''CREATE INDEX idx_edges_from ON "{schema}".graph_edges (from_id)''',
                    f'''CREATE INDEX idx_edges_to ON "{schema}".graph_edges (to_id)''',
                ):
                    conn.execute(text(statement))
                conn.execute(
                    text(
                        f'''INSERT INTO "{schema}".graph_nodes
                            (node_type,node_id,space_id,properties)
                            VALUES (:node_type,:node_id,:space_id,
                                    CAST(:properties AS JSONB))'''
                    ),
                    [
                        {"node_type": "Person", "node_id": "pg-a", "space_id": None, "properties": '{"name":"same"}'},
                        {"node_type": "Entity", "node_id": "pg-a", "space_id": None, "properties": '{"name":"same"}'},
                    ],
                )
        from opencrab.stores.pg_graph_store import PGGraphStore
        store = PGGraphStore(engine, schema=schema)
        yield store
    finally:
        if "store" in locals():
            store.close()
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def test_pg_runtime_identity_and_incident_edge_cas() -> None:
    with _pg_runtime() as store:
        store.upsert_node("Person", "pg-a", {"name": "a"})
        store.upsert_node("Person", "pg-b", {"name": "b"})
        assert store.upsert_edge("Person", "pg-a", "knows", "Person", "pg-b", {"weight": 1})
        digest = store.get_node_digest("pg-a", node_type="Person")
        assert digest
        store.reclassify_node(
            "pg-a", expected_current_digest=digest, new_type="Agent",
            new_space_id=None, new_properties={"name": "updated"},
        )
        assert store.get_node("Agent", "pg-a") is not None
        assert store.get_edge("Agent", "pg-a", "knows", "Person", "pg-b") is not None


def test_pg_runtime_migration_and_replay() -> None:
    from opencrab.common.graph_identity import ApplyMigrationRequest, ExplicitMerge
    with _pg_runtime(legacy=True) as store:
        inventory = store.inspect_graph_identity()
        rows = sorted((row for row in inventory.nodes if row.key.node_id == "pg-a"), key=lambda row: row.key.node_type)
        merge = ExplicitMerge(tuple((row.key, row.digest) for row in rows), "pg-a", "Person", None, None)
        dry = store.migrate_graph_identity(DryRunMigrationRequest(inventory.source_fingerprint, (merge,)))
        with tempfile.NamedTemporaryFile(prefix="issue80-pg-backup-", delete=False) as handle:
            artifact = Path(handle.name)
            handle.write(b"backup")
        try:
            request = ApplyMigrationRequest(
                f"issue80-pg-{uuid.uuid4().hex}", inventory.source_fingerprint,
                dry.plan_bytes, dry.plan_sha256, artifact,
                hashlib.sha256(artifact.read_bytes()).hexdigest(),
            )
            receipt = store.migrate_graph_identity(request)
            assert receipt.phase == "apply"
            assert store.schema_state == "target"
            assert store.migrate_graph_identity(request).canonical_bytes == receipt.canonical_bytes
        finally:
            artifact.unlink(missing_ok=True)


def test_pg_runtime_provenance_cas() -> None:
    with _pg_runtime() as store:
        node = store.upsert_node("Entity", "pg-prov", {"name": "node"}, return_receipt=True)
        target = store.graph_fingerprint()
        record = {
            "kind": "node", "target_fingerprint": target,
            "expected_current_digest": node.digest, "proposed_pack_id": "issue80-pack",
            "node_id": "pg-prov", "node_type": "Entity", "reason": "inferred",
            "dry_run_evidence_digest": hashlib.sha256(b"evidence").hexdigest(),
            "allowed_properties_delta": {"set": {"pack_id": "issue80-pack"}, "remove": []},
        }
        receipt = store.backfill_pack_provenance([record])
        assert receipt.target_fingerprint_before == target
        assert store.get_node("Entity", "pg-prov")["pack_id"] == "issue80-pack"


def test_pg_runtime_jsonb_string_scalar_property_is_rejected_not_reparsed() -> None:
    """Issue #317, issue80 dual-verification round-1 counterexample 2.

    A live PG JSONB column can hold a string scalar whose text happens to
    look like a JSON object (e.g. corruption, or a legacy write path that
    stored the properties document twice-encoded).  ``decode_raw_properties``
    must reject that value on sight -- the fact that ``json.loads()`` would
    parse it successfully is not evidence that the column ever held an
    object, and the pre-fix code treated a successful re-parse as proof of
    validity.  This exercises the real driver round-trip that the unit-level
    test (``tests/test_issue80_migration.py``) cannot: psycopg already
    decodes JSONB before ``_node_inventory_row``/``_edge_inventory_row`` ever
    see the value, so only a live PG connection proves what actually arrives
    at that boundary.
    """
    with _pg_runtime() as store:
        store.upsert_node("Person", "pg-scalar-node", {"name": "ok"})
        store.upsert_edge("Person", "pg-scalar-node", "knows", "Person", "pg-scalar-node", {"weight": 1})
        nodes_table = store._table("graph_nodes")
        edges_table = store._table("graph_edges")
        with store._conn(write=True) as conn:
            conn.execute(
                store._text(f"UPDATE {nodes_table} SET properties = CAST(:val AS JSONB) WHERE node_id = :nid"),
                {"val": '"{}"', "nid": "pg-scalar-node"},
            )
            conn.execute(
                store._text(
                    f"UPDATE {edges_table} SET properties = CAST(:val AS JSONB) "
                    "WHERE from_id = :nid AND relation = :rel AND to_id = :nid"
                ),
                {"val": '"{}"', "nid": "pg-scalar-node", "rel": "knows"},
            )

        inventory = store.inspect_graph_identity()
        node_row = next(row for row in inventory.nodes if row.key.node_id == "pg-scalar-node")
        assert node_row.raw_properties == "{}"
        assert node_row.property_error == "jsonb_non_object_scalar"
        assert node_row.digest == ""

        edge_row = next(
            row for row in inventory.edges
            if row.from_key.node_id == "pg-scalar-node" and row.relation == "knows"
        )
        assert edge_row.raw_properties == "{}"
        assert edge_row.property_error == "jsonb_non_object_scalar"
        assert edge_row.digest == ""

        report = recon.DiagnosisReport(schema_state=inventory.schema_state)
        recon._classify_graph_only("pg-scalar-node", node_row, report)
        classified = report.graph_only[0]
        assert classified.healable is False
        assert classified.reason == recon.REASON_PROPERTY_ERROR
