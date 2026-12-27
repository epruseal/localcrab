"""Every graph read function is classified for version rows (#809 10.1, Q-T19).

Version writes (#839) put revision nodes (``vrev:``) and their content edges
into the ordinary ``graph_nodes`` and ``graph_edges`` tables. A read that
lists those rows without a time condition shows past and future revisions
as if they were current (T-32). #809 10.1 makes the existing enumeration
reads drop them in SQL.

A hand-kept list of "the enumeration reads" misses the next one. So this
test derives the list from the source, the same way
``test_write_sink_inventory.py`` does for writes: walk the SQL graph store
modules, collect every function that reads ``graph_nodes`` or
``graph_edges`` with a ``SELECT`` and writes nothing, and require each one
to be classified below with a reason. A new read fails here until someone
classifies it.

Classes:

- ``exclude``: an enumeration read. It must drop revision nodes and every
  edge with a revision endpoint in SQL, ahead of ``LIMIT`` and counts. The
  test also checks that the function source calls the shared condition.
- ``direct``: a read of one id the caller names. #809 10.2 lets a direct
  read return a revision.
- ``search``: a search path. #810 adds the time condition (H-04, 6.7).
- ``maintenance``: an operator, integrity or whole-store path that must see
  every row, or a count that never lists rows. This class is not in #809
  10.1. The #841 design adds it, and each entry states why.

The general writers refuse reserved ids (#808 W-07).
"""

from __future__ import annotations

import ast
import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parent.parent

MODULES = (
    "opencrab/stores/_sql_graph_base.py",
    "opencrab/stores/local_graph_store.py",
    "opencrab/stores/pg_graph_store.py",
)

GRAPH_TABLES = frozenset({"graph_nodes", "graph_edges"})
EXCLUDE_HELPERS = frozenset({"not_content_sql", "is_content_id"})

_SELECT = re.compile(r"\bSELECT\b", re.I)

# (module, function) -> (class, reason)
CLASSIFIED: dict[tuple[str, str], tuple[str, str]] = {
    # --- exclude: enumeration reads (#809 10.1) ---
    ("opencrab/stores/_sql_graph_base.py", "export_nodes_scoped"): (
        "exclude", "ontology_list_nodes page, REST graph view, fork read-back, pack export",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_count_exported_nodes_scoped"): (
        "exclude", "ontology_list_nodes total and the residue diagnosis node axis",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_filtered_nodes"): (
        "exclude", "scope and property conditions of the three reads below (#583)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "select_nodes_scoped"): (
        "exclude", "ontology_list_nodes with where or order_by",
    ),
    ("opencrab/stores/_sql_graph_base.py", "list_node_keys_scoped"): (
        "exclude", "matches of ontology_list_nodes with order_by $updated_at",
    ),
    ("opencrab/stores/_sql_graph_base.py", "export_nodes_by_id_scoped"): (
        "exclude", "one page of ontology_list_nodes with order_by $updated_at",
    ),
    ("opencrab/stores/_sql_graph_base.py", "export_edges_scoped"): (
        "exclude", "ontology_list_edges, REST graph view, fork read-back, pack export",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_edge_source_ids"): (
        "exclude", "candidate sources of ontology_list_edges with a pack (#1297)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "count_exported_edges_scoped"): (
        "exclude", "edge count with the export_edges_scoped predicate",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_edge_groups"): (
        "exclude", "find_neighbors candidate edges (ontology_query graph context, impact)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "find_by_relations_scoped"): (
        "exclude", "ontology_lever_simulate and ontology_impact relation lookup",
    ),
    ("opencrab/stores/_sql_graph_base.py", "find_by_relations"): (
        "exclude", "unscoped relation lookup in the graph protocol; no product caller today",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_find_by_relations"): (
        "exclude", "body of find_by_relations_scoped and find_by_relations",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_relation_rows"): (
        "exclude", "statement of _find_by_relations",
    ),
    ("opencrab/stores/_sql_graph_base.py", "edges_among_scoped"): (
        "exclude", "edges between the results of one query (#1151)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_scope_id_pages"): (
        "exclude", "node ids of the scoped node and edge lists in key order (#995)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_edges_by_id_pages"): (
        "exclude", "edges of the sources that _scope_id_pages gave",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_edge_keys_of_node"): (
        "exclude", "edge keys of one node for ontology_list_edges (#1340)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_edge_rows"): (
        "exclude", "rows of the edge keys that the two readers above gave",
    ),
    ("opencrab/stores/_sql_graph_base.py", "find_path"): (
        "exclude", "path traversal, same family as find_neighbors",
    ),
    ("opencrab/stores/_sql_graph_base.py", "count_exported_nodes_scoped"): (
        "exclude", "public entry of _count_exported_nodes_scoped",
    ),
    ("opencrab/stores/_sql_graph_base.py", "find_neighbors"): (
        "exclude", "BFS expansion; refuses a revision anchor, edges filtered in _edge_groups",
    ),
    # --- direct: one id the caller names (#809 10.2) ---
    ("opencrab/stores/_sql_graph_base.py", "get_node"): ("direct", "one (node_type, node_id)"),
    ("opencrab/stores/_sql_graph_base.py", "lookup_node_type"): ("direct", "type of one node_id"),
    ("opencrab/stores/_sql_graph_base.py", "get_edge"): ("direct", "one edge key"),
    ("opencrab/stores/_sql_graph_base.py", "get_node_digest"): ("direct", "digest of one node_id"),
    ("opencrab/stores/_sql_graph_base.py", "node_write_conflict"): ("direct", "the refusal of a write to one node_id (#1170)"),
    ("opencrab/stores/_sql_graph_base.py", "get_edge_digest"): ("direct", "digest of one edge key"),
    ("opencrab/stores/_sql_graph_base.py", "get_node_identity_by_id"): ("direct", "identity of one node_id"),
    ("opencrab/stores/_sql_graph_base.py", "_fetch_node_props_by_id"): (
        "direct", "find_neighbors anchor lookup; a revision anchor is refused before it",
    ),
    ("opencrab/stores/_sql_graph_base.py", "get_node_by_id_scoped"): (
        "direct", "ontology_get_node; #809 10.2 returns a revision with version_ref",
    ),
    ("opencrab/stores/_sql_graph_base.py", "read_nodes_scoped"): (
        "direct", "the nodes of the results that a query already has (#1301)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "scoped_node_query"): (
        "direct", "the one-id query of get_node_by_id_scoped; the get_node version read runs it in its snapshot",
    ),
    ("opencrab/stores/_sql_graph_base.py", "get_node_by_id"): ("direct", "one node_id, unscoped"),
    ("opencrab/stores/_sql_graph_base.py", "pack_anchor_texts"): (
        "direct", "dataset: anchors of the named packs, never a revision id (#91)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "get_nodes_by_id"): (
        "direct", "every row of one node_id (legacy homonym diagnosis)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "get_edges_with_endpoints"): (
        "direct", "the edge keys of the loader input and their end nodes (#1078)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "related_nodes"): (
        "direct", "edges of one end node; the maximum check of the edge write drops revision nodes (#1093)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_nodes_by_id_pages"): (
        "direct", "rows of the node ids that _scope_id_pages gave",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_confirm_neighbors"): (
        "direct", "properties of the edge keys that _edge_groups returned",
    ),
    # --- search: #810 ---
    ("opencrab/stores/_sql_graph_base.py", "search_nodes"): (
        "search", "REST fallback keyword search; #810 6.7 adds the time condition",
    ),
    # --- maintenance: must see every row, or never lists rows ---
    ("opencrab/stores/_sql_graph_base.py", "inspect_graph_identity"): (
        "maintenance", "graph identity migration inventory over every row",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_inspect_graph_identity_tx"): (
        "maintenance", "body of inspect_graph_identity",
    ),
    ("opencrab/stores/_sql_graph_base.py", "iter_graph_node_identities"): (
        "maintenance", "graph identity migration iterator over every row",
    ),
    ("opencrab/stores/_sql_graph_base.py", "graph_fingerprint"): (
        "maintenance", "whole-store fingerprint; it must change when any row changes",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_graph_fingerprint_tx"): (
        "maintenance", "body of graph_fingerprint",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_target_graph_matches_plan"): (
        "maintenance", "graph identity migration verification over every row",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_in_one_snapshot"): (
        "maintenance", "takes the read snapshot of the key order lists; returns no row",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_node_keys_are_indexed"): (
        "maintenance", "schema and index check for the key order lists; reads no node row",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_pack_index_reads_exact"): (
        "maintenance", "schema and index gate of the #821 index-only reads; reads no node row",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_list_packs_index_only"): (
        "maintenance", "list_packs index-only body; counts all rows (#841)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "_list_packs_guarded"): (
        "maintenance", "list_packs guarded body; counts all rows (#841)",
    ),
    ("opencrab/stores/local_graph_store.py", "__init__"): ("maintenance", "store open and schema check"),
    ("opencrab/stores/local_graph_store.py", "_init_db"): ("maintenance", "schema creation and check"),
    ("opencrab/stores/local_graph_store.py", "_classify_schema"): ("maintenance", "schema state check"),
    ("opencrab/stores/local_graph_store.py", "_current_schema_state"): ("maintenance", "schema state check"),
    ("opencrab/stores/local_graph_store.py", "set_incoming_edge_index"): (
        "maintenance", "builds or drops an optional index; reads no graph row (#1033)",
    ),
    ("opencrab/stores/pg_graph_store.py", "__init__"): ("maintenance", "store open and schema check"),
    ("opencrab/stores/pg_graph_store.py", "_init_db"): ("maintenance", "schema creation and check"),
    ("opencrab/stores/pg_graph_store.py", "_classify_schema"): ("maintenance", "schema state check"),
    ("opencrab/stores/_sql_graph_base.py", "count_nodes"): (
        "maintenance", "whole-store node count for operator scripts (seed and benchmark)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "count_dangling_edges"): (
        "maintenance", "integrity count of edges without endpoint rows",
    ),
    ("opencrab/stores/_sql_graph_base.py", "list_pack_ids"): (
        "maintenance", "set of pack ids in the graph; lists no node rows",
    ),
    ("opencrab/stores/_sql_graph_base.py", "has_pack_rows"): (
        "maintenance", "existence of rows with one pack tag, asked before a creation (#776); lists none",
    ),
    ("opencrab/stores/_sql_graph_base.py", "list_packs"): (
        "maintenance", "pack sizes for content_pack_list; counts all rows the pack owns, lists none",
    ),
    ("opencrab/stores/_sql_graph_base.py", "export_nodes"): (
        "maintenance", "unscoped bulk export kept for operator pack builders (#147 3.4b)",
    ),
    ("opencrab/stores/_sql_graph_base.py", "count_exported_nodes"): (
        "maintenance", "count twin of the operator export_nodes",
    ),
    ("opencrab/stores/_sql_graph_base.py", "export_edges"): (
        "maintenance", "unscoped bulk export kept for operator pack builders (#147 3.4b)",
    ),
}

# --- write: a writer that reads before or while it writes. It returns no
# listed rows to a caller. The #839 triggers and store guards protect
# version rows on these paths (#808 W-17). ---
_WRITERS = {
    "opencrab/stores/_sql_graph_base.py": (
        "upsert_node", "upsert_edge", "_upsert_nodes_batch_impl", "_upsert_edges_batch_impl",
        "update_node", "update_edge", "update_nodes_batch", "update_edges_batch",
        "backfill_pack_provenance", "migrate_graph_identity", "_apply_migration",
        "delete_node", "delete_edge",
    ),
    "opencrab/stores/local_graph_store.py": (
        "upsert_node", "upsert_edge", "update_node", "_node_delete_owner_rows",
    ),
    "opencrab/stores/pg_graph_store.py": ("_lock_graph_rows",),
}
for _mod, _names_ in _WRITERS.items():
    for _fn in _names_:
        CLASSIFIED[(_mod, _fn)] = ("write", "store write path; lists no rows to a caller")

CLASSES = frozenset({"exclude", "direct", "search", "maintenance", "write"})


def _strings(node: ast.AST) -> list[str]:
    """Every string literal and the literal parts of every f-string, except
    docstrings and other bare string statements: prose that mentions a
    table is not a query."""
    bare = {id(sub.value) for sub in ast.walk(node) if isinstance(sub, ast.Expr)}
    out: list[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and id(sub) not in bare:
            out.append(sub.value)
    return out


def _names(node: ast.AST) -> set[str]:
    out: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            out.add(sub.id)
        elif isinstance(sub, ast.Attribute):
            out.add(sub.attr)
    return out


def _functions(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _own_body(func: ast.FunctionDef) -> ast.Module:
    """The function body without nested defs, so a nested ``build`` is read
    as part of the function that defines it and not twice."""
    return ast.Module(body=func.body, type_ignores=[])


def _is_super_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "super"


def _called(func: ast.AST) -> set[str]:
    """Names this function calls as ``self.X(...)``, ``cls.X(...)``,
    ``super().X(...)`` or ``X(...)``."""
    out: set[str] = set()
    for sub in ast.walk(func):
        if isinstance(sub, ast.Call):
            f = sub.func
            if isinstance(f, ast.Attribute) and (
                (isinstance(f.value, ast.Name) and f.value.id in ("self", "cls")) or _is_super_call(f.value)
            ):
                out.add(f.attr)
            elif isinstance(f, ast.Name):
                out.add(f.id)
    return out


def collect_graph_reads(modules=MODULES, *, sources: dict[str, str] | None = None) -> dict[tuple[str, str], ast.AST]:
    """(module, function) -> function node, for every function that reads a
    graph table.

    A function reads a graph table when it holds a ``SELECT`` on
    ``graph_nodes`` or ``graph_edges``, or when it calls (as ``self.X``,
    ``cls.X`` or ``super().X``) another function that reads one. The second
    rule catches a new method that only delegates, for example
    ``return self.export_nodes(...)``. Nested functions are part of the
    outermost function that contains them. Writers are collected too and
    are classified as ``write`` by name. A ``write`` entry does not pass
    "reads" on to its callers."""
    funcs: dict[tuple[str, str], ast.AST] = {}
    direct: set[tuple[str, str]] = set()
    for rel in modules:
        text = sources[rel] if sources and rel in sources else (REPO / rel).read_text(encoding="utf-8")
        tree = ast.parse(text)
        nested: set[int] = set()
        for func in _functions(tree):
            for inner in ast.walk(func):
                if inner is not func and isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    nested.add(id(inner))
        for func in _functions(tree):
            if id(func) in nested:
                continue
            key = (rel, func.name)
            funcs[key] = func
            joined = "\n".join(_strings(_own_body(func)))
            # A function that also writes is collected too. It must be
            # classified 'write' by name: a write word in a log message
            # must not hide a new read.
            if any(t in joined for t in GRAPH_TABLES) and _SELECT.search(joined):
                direct.add(key)
    found = set(direct)

    def reads(key: tuple[str, str]) -> bool:
        # A function classified as a writer does not pass "reads" on to
        # its callers. An unclassified one does, so the closure errs wide.
        return CLASSIFIED.get(key, ("?", ""))[0] != "write"

    names = {key[1] for key in found if reads(key)}
    changed = True
    while changed:
        changed = False
        for key, func in funcs.items():
            if key not in found and _called(func) & names:
                found.add(key)
                if reads(key):
                    names.add(key[1])
                changed = True
    return {key: funcs[key] for key in found}


def _unclassified(found) -> list[tuple[str, str]]:
    return sorted(k for k in found if k not in CLASSIFIED)


def test_every_graph_read_is_classified():
    found = collect_graph_reads()
    missing = _unclassified(found)
    assert not missing, (
        "these functions read graph_nodes/graph_edges and are not classified for "
        "version rows (#809 10.1). Add the revision exclusion and classify them "
        "as 'exclude', or classify them with a reason:\n"
        + "\n".join(f"  {m}::{fn}" for m, fn in missing)
    )


def test_classification_has_no_stale_entries():
    found = collect_graph_reads()
    stale = sorted(k for k in CLASSIFIED if k not in found)
    assert not stale, "classified functions that the collector no longer finds:\n" + "\n".join(
        f"  {m}::{fn}" for m, fn in stale
    )


def test_every_entry_has_a_known_class_and_a_reason():
    for key, (cls, reason) in CLASSIFIED.items():
        assert cls in CLASSES, key
        assert reason.strip(), key


def test_every_exclude_entry_uses_the_shared_condition():
    """An 'exclude' label without the condition in the code would read as
    coverage that is not there. An entry passes when it calls the shared
    condition itself or delegates to another 'exclude' entry."""
    found = collect_graph_reads()
    exclude_names = {fn for (_m, fn), (cls, _r) in CLASSIFIED.items() if cls == "exclude"}
    lacking = sorted(
        key for key, (cls, _reason) in CLASSIFIED.items()
        if cls == "exclude" and key in found
        and not (_names(found[key]) & EXCLUDE_HELPERS)
        and not ((_called(found[key]) - {key[1]}) & exclude_names)
    )
    assert not lacking, "exclude entries that do not call the shared revision condition:\n" + "\n".join(
        f"  {m}::{fn}" for m, fn in lacking
    )


def test_collector_detects_a_new_unclassified_enumeration_read():
    """Q-T19 mutation, in memory: add an enumeration method to the base
    source and the collector must report it as unclassified."""
    rel = "opencrab/stores/_sql_graph_base.py"
    text = (REPO / rel).read_text(encoding="utf-8")
    added = (
        "\n\nclass _Probe:\n"
        "    def list_every_node(self, limit):\n"
        "        table = self._table('graph_nodes')\n"
        "        return self._fetch_all(f'SELECT node_id FROM {table} LIMIT :lim', {'lim': limit})\n"
    )
    found = collect_graph_reads((rel,), sources={rel: text + added})
    assert (rel, "list_every_node") in _unclassified(found)


def test_collector_detects_a_new_method_that_delegates_to_an_enumeration():
    """Q-T19 mutation, in memory: a new method that only returns an
    existing whole-store enumeration lists revisions too. The collector must
    report it even though it holds no SQL."""
    rel = "opencrab/stores/_sql_graph_base.py"
    text = (REPO / rel).read_text(encoding="utf-8")
    added = (
        "\n\nclass _Probe:\n"
        "    def list_all_for_ui(self, limit):\n"
        "        return self.export_nodes(limit=limit)\n"
    )
    found = collect_graph_reads((rel,), sources={rel: text + added})
    assert (rel, "list_all_for_ui") in _unclassified(found)


def test_collector_detects_a_new_method_that_delegates_through_super():
    """Q-T19 mutation, in memory: a subclass method that returns the base
    enumeration through ``super()`` lists revisions too."""
    rel = "opencrab/stores/local_graph_store.py"
    text = (REPO / rel).read_text(encoding="utf-8")
    added = (
        "\n\nclass _Probe(LocalGraphStore):\n"
        "    def probe_list_super(self):\n"
        "        return super().export_nodes(limit=10)\n"
    )
    found = collect_graph_reads((rel, "opencrab/stores/_sql_graph_base.py"), sources={rel: text + added})
    assert (rel, "probe_list_super") in _unclassified(found)


def test_a_write_word_in_a_message_does_not_hide_a_new_read():
    """Q-T19 mutation, in memory: a new enumeration whose log text says
    "create" or "delete from" is still a read and must be classified."""
    rel = "opencrab/stores/_sql_graph_base.py"
    text = (REPO / rel).read_text(encoding="utf-8")
    added = (
        "\n\nclass _Probe:\n"
        "    def list_nodes_or_warn(self, limit):\n"
        "        t = self._table('graph_nodes')\n"
        "        rows = self._fetch_all(f'SELECT node_id FROM {t} LIMIT :lim', {'lim': limit})\n"
        "        if not rows:\n"
        "            logger.warning('create a pack first; DELETE FROM the old one')\n"
        "        return rows\n"
    )
    found = collect_graph_reads((rel,), sources={rel: text + added})
    assert (rel, "list_nodes_or_warn") in _unclassified(found)


def test_writers_are_collected_and_must_be_classified():
    """A new writer that reads a graph table is reported until it is
    classified 'write'. A classified writer does not make its callers reads."""
    rel = "opencrab/stores/_sql_graph_base.py"
    added = (
        "\n\nclass _Probe:\n"
        "    def write_one(self):\n"
        "        t = self._table('graph_nodes')\n"
        "        self._fetch_one(f'SELECT 1 FROM {t}', {})\n"
        "        self._execute(f'INSERT INTO {t} (node_id) VALUES (1)', {})\n"
        "    def calls_upsert(self):\n"
        "        return self.upsert_node('T', 'x', {}, 'resource')\n"
    )
    text = (REPO / rel).read_text(encoding="utf-8")
    found = collect_graph_reads((rel,), sources={rel: text + added})
    assert (rel, "write_one") in _unclassified(found)
    assert CLASSIFIED[(rel, "upsert_node")][0] == "write"
    assert (rel, "calls_upsert") not in found
