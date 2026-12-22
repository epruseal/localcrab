"""Every store mutation is either a gated writer or a declared exception (#148).

This test exists because a hand-maintained list of "places that write" missed
one every single time in this work -- and the miss that reached a review was
exactly this shape: `write_source` was added as "the second writer" and shipped
without the authorization call, with the whole suite green, because nothing
asserted which functions are allowed to touch a store at all.

So the list is derived, not written: walk the source, find every call to a
store mutation method, and require each call site to appear below with a
reason. A new sink fails here until someone classifies it.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent

# Mutating methods on the store classes. Read methods are deliberately absent:
# this guards writes, and #143's read scoping is a separate contract.
WATCHED_METHODS = frozenset({
    "upsert_node",
    "reclassify_node",
    "upsert_node_doc",
    "upsert_edge",
    "upsert_nodes_batch",
    "upsert_edges_batch",
    "upsert_source",
    "add_texts",
    "upsert_texts",
    "register_node",
    "register_edge",
    "migrate_graph_identity",
    "create_node_doc_if_absent",
})

SCANNED_ROOTS = ("opencrab", "apps", "scripts", "crabharness")

# (module path, enclosing function) -> why this is allowed to write directly.
# Keyed at function granularity on purpose: a module-level allowlist would let
# a new direct write slip into an already-blessed file.
ALLOWED: dict[tuple[str, str], str] = {
    # --- writer 1: the ontology builder ---
    ("opencrab/ontology/builder.py", "add_node"): "writer 1 -- gate runs here",
    ("opencrab/ontology/builder.py", "add_edge"): "writer 1 -- gate runs here",
    ("scripts/migrate_graph_identity.py", "main"): "operator migration tool; explicit apply request",
    ("opencrab/stores/neo4j_store.py", "write"): (
        "store-owned transaction callback; the public batch writer already holds the graph gate"
    ),
    # --- writer 2: the source writer, and the vector leg it drives ---
    ("opencrab/pack/source_writer.py", "write_source"): "writer 2 -- gate runs here",
    ("opencrab/ontology/query.py", "ingest"): (
        "vector leg of writer 2; reachable only through write_source, which "
        "authorizes and stamps before calling it"
    ),
    ("opencrab/pack/repair.py", "_write"): (
        "operator repair of mismatched rows; _apply_one authorizes every affected pack under the write lock first"
    ),
    # --- writer 3: the bulk chunk loader ---
    # These write to the stores directly rather than through write_source: the
    # loader batches one embedding call per `batch_size` chunks, and
    # write_source is one `hybrid.ingest` per source. What #205 closed is the
    # authorization, not the direct write -- `load_chunks` and
    # `load_chunks_incremental` call the gate's `authorize` on entry, before
    # the first store call, so the nested flush/flush_single below run inside
    # an already-authorized call. Reproduce: the parametrized
    # `test_each_writer_authorizes` covers both loaders, and
    # tests/test_pack_load_chunk_authz.py refuses a non-owner behaviourally.
    ("opencrab/pack/load.py", "flush"): "writer 3 -- gate runs at loader entry",
    ("opencrab/pack/load.py", "flush_single"): "writer 3 -- gate runs at loader entry",
    # --- writer 4: the version write function (#839, #808 contract 9.1) ---
    # record_versions authorizes the pack at entry and runs every write in one
    # shared unit of work. These two helpers run only inside that call.
    ("opencrab/versions/write.py", "_write_target"): "writer 4 -- gate runs at record_versions entry",
    ("opencrab/versions/write.py", "_write_content"): "writer 4 -- gate runs at record_versions entry",
    ("opencrab/versions/write.py", "_write_content_node"): "writer 4 -- gate runs at record_versions entry",
    # --- explicitly out of scope (issue #148 acceptance narrowed to pack
    #     content writes; these are operator tools run locally, not client
    #     surfaces) ---
    ("scripts/migrate_to_local.py", "migrate_docs"): "migration tool, --apply gated",
    ("scripts/build_nemotron_personas_korea_pack.py", "insert_many"): (
        "operator pack builder; the target graph writer enforces its schema contract"
    ),
    ("scripts/import_pack_graph_to_neo4j.py", "import_edges"): (
        "operator import tool; Neo4jStore owns the graph write capability"
    ),
    ("scripts/import_pack_graph_to_neo4j.py", "import_nodes"): (
        "operator import tool; Neo4jStore owns the graph write capability"
    ),
    ("scripts/migrate_pack_ownership.py", "_backfill_vector"): (
        "migration tool, --apply gated"
    ),
    ("scripts/reconcile_doc_graph_nodes.py", "_promote_one"): (
        "reconciliation tool (#317); --apply --promote-doc-only gated, and "
        "prepare_node() validates the row immediately before this call"
    ),
    ("scripts/reconcile_doc_graph_nodes.py", "_backfill_one"): (
        "reconciliation tool (#317); --apply gated, and the call is an "
        "additive insert-if-absent (SQL: ON CONFLICT DO NOTHING; Mongo: "
        "unique-index insert) that never overwrites an existing doc row"
    ),
    ("scripts/repair_store_mismatch_499.py", "execute_leg"): (
        "one-off repair tool (#499) run offline: --apply gated, the guard holds "
        "write.lock and refuses while another process holds the stores, P4 "
        "deletes need an operator approval line, and every write is a "
        "compare-and-set against the recorded candidate state"
    ),
    ("scripts/recover_source_vectors.py", "apply"): (
        "approved local recovery writer; explicit apply requires verified backup, "
        "principal and ready-pack authorize, manifest-bound approved IDs, "
        "write.lock rechecks, and source-vector readback verification"
    ),
    ("scripts/bench_graph_backends.py", "ingest_to_store"): "developer benchmark",
    ("scripts/bench_single_db.py", "writer_loop"): (
        "#671 benchmark; writes synthetic rows (id prefix bench-w-) into its own test copy only"
    ),
    # #542: the harness writes synthetic rows into its own isolated work dir.
    # tests/test_search_baseline.py pins those rows to the real writers' rows.
    ("scripts/search_baseline.py", "cmd_load"): "search baseline harness, isolated work dir",
    ("scripts/search_baseline.py", "write_doc"): "search baseline harness, isolated run dir",
    # #542 fault injection: the harness and its child processes write
    # synthetic rows into copies of the isolated load dir only.
    ("scripts/search_faults.py", "_actor_open"): "fault injection harness, isolated scenario copy",
    ("scripts/search_faults.py", "_actor_writer"): "fault injection harness, isolated scenario copy",
    ("scripts/search_faults.py", "sc_d2"): "fault injection harness, isolated scenario copy",
    ("scripts/search_faults.py", "sc_r1"): "fault injection harness, isolated scenario copy",
    # #585: the latency benchmark builds a synthetic DB in a directory it creates
    # (build refuses an existing directory) and never opens the live stores.
    ("scripts/qa/bench_pack_family.py", "_write_nodes"): (
        "#585 benchmark; writes synthetic rows into its own new temporary DB only"
    ),
    # #842: the version search benchmark builds a synthetic single file in a
    # directory it creates (build refuses an existing directory). It never opens
    # the live stores.
    ("scripts/qa/bench_versioned_search.py", "_write_plain"): (
        "#842 benchmark; writes synthetic rows into its own new temporary DB only"
    ),
    # #811 probe (G7, G8): compares graph writes of a real PGGraphStore that
    # connected before the trigger install with one that connected after it,
    # so it must call the store directly. The store
    # opens a new probe811g_ schema in the --pg-url database and the probe
    # drops that schema at the end.
    ("scripts/probe_time_migration.py", "write"): (
        "#811 probe; writes one synthetic node into its own new probe schema, dropped at exit"
    ),
    ("scripts/seed_ontology.py", "seed"): "operator seeding tool, binds a principal",
    ("scripts/import_obsidian_vault.py", "_import_vault_unlocked"): (
        "operator import tool, binds a principal"
    ),
}


def _call_sites() -> dict[tuple[str, str], set[str]]:
    """(module, function) -> the watched methods it calls."""
    sites: dict[tuple[str, str], set[str]] = {}
    for root in SCANNED_ROOTS:
        for path in sorted((REPO / root).rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:  # pragma: no cover -- would fail collection anyway
                continue
            enclosing: list[str] = []

            class Visitor(ast.NodeVisitor):
                def visit_FunctionDef(self, node):
                    enclosing.append(node.name)
                    self.generic_visit(node)
                    enclosing.pop()

                visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815

                def visit_Call(self, node):
                    func = node.func
                    if isinstance(func, ast.Attribute) and func.attr in WATCHED_METHODS:
                        here = enclosing[-1] if enclosing else "<module>"
                        # A store implementing `upsert_node` may delegate to a
                        # peer's `upsert_node`; that is the sink itself, not a
                        # call site. Exempting by function name rather than by
                        # file path keeps a NEW call site inside a store module
                        # visible (an earlier draft skipped `stores/` wholesale
                        # and a mutation test walked right through it).
                        if here not in WATCHED_METHODS:
                            sites.setdefault((rel, here), set()).add(func.attr)
                    self.generic_visit(node)

            Visitor().visit(tree)
    return sites


def test_every_store_mutation_is_declared():
    sites = _call_sites()
    undeclared = sorted(k for k in sites if k not in ALLOWED)
    assert not undeclared, (
        "these call a store mutation method directly and are not declared in "
        "ALLOWED. Route them through a writer, or add an entry with the reason "
        "they are exempt (see issue #148's scope table):\n"
        + "\n".join(f"  {m}::{fn} -> {sorted(sites[(m, fn)])}" for m, fn in undeclared)
    )


def test_allowlist_has_no_stale_entries():
    """A dead entry is worse than none: it reads as coverage that is gone."""
    sites = _call_sites()
    stale = sorted(k for k in ALLOWED if k not in sites)
    assert not stale, (
        "these ALLOWED entries no longer call any watched method -- remove "
        f"them: {stale}"
    )


def test_the_scan_actually_finds_the_writers():
    """Guards the guard: a broken walk would make both tests above vacuous."""
    sites = _call_sites()
    assert ("opencrab/ontology/builder.py", "add_node") in sites
    assert ("opencrab/pack/source_writer.py", "write_source") in sites


@pytest.mark.parametrize("writer", [
    ("opencrab/ontology/builder.py", "add_node"),
    ("opencrab/ontology/builder.py", "add_edge"),
    ("opencrab/pack/source_writer.py", "write_source"),
    ("opencrab/pack/load.py", "load_chunks"),
    ("opencrab/pack/load.py", "load_chunks_incremental"),
    ("opencrab/versions/write.py", "record_versions"),
])
def test_each_writer_authorizes(writer):
    """The writers must call the gate's authorize, not merely stamp.

    Pinned because the shipped-and-reviewed version of write_source stamped
    without authorizing, and no test noticed.

    This is a name-presence check, so a dead ``authorize`` reference would slip
    past it -- deliberately left that way rather than made clever. The guard
    against that is behavioural, and it has to exist for EVERY writer listed
    here: tests/test_builder_gate.py, tests/test_source_writer.py and
    tests/test_pack_load_chunk_authz.py each assert a non-owner is actually
    refused. Measured: neutering `authorize` inside the builder while keeping
    the name kills 6 tests in the first file. An earlier version of this
    docstring claimed the source-writer tests covered the builder too; they did
    not, and the mutation walked through.
    """
    module, func = writer
    tree = ast.parse((REPO / module).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func:
            called = {
                n.func.id
                for n in ast.walk(node)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            }
            assert "authorize" in called, f"{module}::{func} does not call authorize()"
            return
    pytest.fail(f"{func} not found in {module}")


def test_the_packs_migration_uses_a_savepoint():
    """Weak guard, deliberately: a name-presence pin on a fix CI cannot reach.

    The `is_default` ALTER runs inside `conn.begin_nested()` because on
    PostgreSQL a failed statement aborts the whole transaction -- catching the
    loser's duplicate-column error is not enough, the following CREATE INDEX
    then dies with InFailedSqlTransaction and the store is marked unavailable.
    SQLite does not need the savepoint and passes either way, so no behavioural
    test in this environment can hold the line; this at least fails loudly if
    someone deletes it. A real PG-marked test would supersede this.
    """
    src = (REPO / "opencrab/stores/sql_store.py").read_text(encoding="utf-8")
    migration = src[src.index("def _migrate_packs_is_default"):]
    migration = migration[: migration.index("\n    def ")]
    assert "begin_nested()" in migration, (
        "the ALTER must run in a savepoint; see this test's docstring"
    )
