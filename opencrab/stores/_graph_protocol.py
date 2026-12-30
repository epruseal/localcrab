"""
GraphStore Protocol - the uniform graph-store interface implemented by
LocalGraphStore (SQLite) and PGGraphStore (PostgreSQL).

This module is DECLARATION ONLY: it defines the Protocol and documents each
method's contract (params, return shape). Both implementations share the SQL
graph base (``_sql_graph_base.py``), so they have line-for-line parity. It
does not implement, patch, or monkeypatch anything on the store classes.

``search_nodes`` (issue #86) and ``count_dangling_edges`` (issue #84) are
implemented on the shared base but are not declared here. No consumer checks
for them by capability.

``@runtime_checkable`` is set so ``isinstance(store, GraphStore)`` works as
a drop-in replacement for capability checks.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from typing import Any, Protocol, runtime_checkable

from opencrab.common.graph_identity import (
    ApplyMigrationRequest,
    DryRunMigrationRequest,
    EdgeWriteReceipt,
    GraphInventory,
    LegacyNodeRow,
    MigrationReceipt,
    NodeIdentityConflict,
    NodeWriteReceipt,
    ProvenanceBatchReceipt,
)


@runtime_checkable
class GraphStore(Protocol):
    """Core graph-store surface."""

    @property
    def available(self) -> bool:
        """True once the backend finished its connection/schema bootstrap.

        Methods below raise RuntimeError (via each backend's
        ``_require_available``) when called while ``available`` is False,
        except where individually noted otherwise. ``ping`` degrades instead
        of raising; ``lookup_node_type``
        instead raises ``GraphReadCapabilityUnavailable`` (a RuntimeError
        subclass, #162) rather than degrading to ``None`` -- see its own
        docstring below for the full present/absent/unavailable contract.
        """
        ...

    def ping(self) -> bool:
        """Return True iff a trivial round-trip query succeeds right now.

        Never raises — swallows any backend exception and returns False.
        """
        ...

    def close(self) -> None:
        """Release backend-owned resources (connections/driver/engine).

        Idempotent; safe to call multiple times. PGGraphStore is a no-op
        when it was handed an externally-owned SQLAlchemy Engine rather than
        a DSN string (see its LIFECYCLE NOTE).
        """
        ...

    def upsert_node(
        self,
        node_type: str,
        node_id: str,
        properties: dict[str, Any],
        space_id: str | None = None,
        *,
        return_receipt: bool = False,
    ) -> dict[str, Any] | NodeWriteReceipt:
        """Create one node, or confirm that the same node is stored; returns its stored properties dict.

        A stored node with other content is refused with ``NodeIdentityConflict`` and does not change.

        The returned dict always contains at least ``{"id": node_id, **properties}``.
        The dedicated space column is merged into the returned shape.
        Raises an availability exception when the store is down.
        """
        ...

    def node_write_conflict(
        self, node_type: str, node_id: str, properties: dict[str, Any], space_id: str | None = None,
    ) -> NodeIdentityConflict | None:
        """The refusal that ``upsert_node`` gives for this node now, or None. Writes nothing."""
        ...

    def get_node(self, node_type: str, node_id: str) -> dict[str, Any] | None:
        """Fetch one node's properties by global node_id and type; None if absent.

        Requires the exact type — use ``get_node_by_id`` (extended surface)
        for a type-agnostic lookup by id alone.
        """
        ...

    def lookup_node_type(self, node_id: str) -> str | None:
        """Resolve a node_id's type by id alone. Three-state contract (#162):

        - present: the node exists; its type is returned.
        - absent: no node matches ``node_id`` -- returns ``None``. A
          legitimate query outcome, not a fault; callers may refuse a write
          that references it (missing endpoint) without treating the store
          as down.
        - unavailable: the store cannot answer at all (down, or a matched
          row came back with a null/malformed type) -- raises
          ``GraphReadCapabilityUnavailable``. Callers must not fall back to
          a default/guessed type on this path; #162 was exactly a caller
          (``OntologyBuilder.add_edge``) collapsing "absent" and
          "unavailable" into the same ``None`` and writing a wrong-typed
          edge as a result.
        """
        ...

    def delete_node(self, node_type: str, node_id: str) -> bool:
        """Delete one node and its incident edges.

        Returns True iff the node itself was deleted (i.e. it existed
        before the call). A node with
        zero incident edges still returns True. A nonexistent node returns
        False.
        """
        ...

    def upsert_edge(
        self,
        from_type: str,
        from_id: str,
        relation: str,
        to_type: str,
        to_id: str,
        properties: dict[str, Any] | None = None,
        *,
        return_receipt: bool = False,
    ) -> bool | EdgeWriteReceipt:
        """Create or update a directed (from)->(to) edge; True on success.

        Raises an availability or identity exception when unsupported.

        Endpoints must already exist, and must already carry the node_type
        this call names -- an id that resolves to a row of a DIFFERENT type
        is refused just like a missing one, since the edge's endpoint
        snapshot would not resolve either way. The writer reports that
        refusal as **False**, and writes nothing.

        Note the deliberate asymmetry with ``upsert_edges_batch``, which
        raises instead: a single call has one outcome the caller is already
        branching on, while a batch has to say WHICH row was bad, and a lower
        count would not distinguish "all written" from "some skipped".
        """
        ...

    def get_edge(
        self,
        from_type: str,
        from_id: str,
        relation: str,
        to_type: str,
        to_id: str,
    ) -> dict[str, Any] | None:
        """Fetch one edge's properties by the upsert conflict key; None if absent.

        There is no single-edge read among ``upsert_edge``/``export_edges``/
        ``upsert_edges_batch`` — ``export_edges`` is a full scan and
        ``find_neighbors`` truncates via ``limit``, neither an exact probe.
        This method exists for #146's identity-ownership check (a probe read
        before a write), not general traversal.

        The conflict key is the global edge key ``(from_id, relation, to_id)``.
        The read also verifies the endpoint type snapshots.

        Always returns a parsed ``dict``, never a raw JSON blob.
        """
        ...

    def update_node(
        self, node_id: str, expected_current_digest: str, new_type: str,
        new_properties: dict[str, Any], new_space_id: str | None = None,
        *, return_receipt: bool = False,
    ) -> dict[str, Any] | NodeWriteReceipt:
        ...

    def reclassify_node(
        self,
        node_id: str,
        *,
        expected_current_digest: str,
        new_type: str,
        new_space_id: str | None = None,
        new_properties: dict[str, Any],
        return_receipt: bool = False,
    ) -> dict[str, Any] | NodeWriteReceipt:
        """Atomically reclassify one global node by expected current digest.

        This CAS has no operation ledger. A second call with the old digest is
        a stale conflict after the first call succeeds.
        """
        ...

    def inspect_graph_identity(self) -> GraphInventory:
        """Return every typed legacy row and its source fingerprint read-only."""
        ...

    def graph_schema_state(self) -> str:
        """Return the graph schema state without loading any node/edge rows (#404)."""
        ...

    def iter_graph_node_identities(self, batch_size: int = 5000) -> Iterator[LegacyNodeRow]:
        """Stream graph node identities via node_id keyset pagination (#404)."""
        ...

    def get_node_identity_by_id(self, node_id: str) -> LegacyNodeRow | None:
        """Re-fetch one graph node's identity row without the get_node()/get_node_by_id() ``_as_dict()`` coercion (#404)."""
        ...

    def migrate_graph_identity(
        self,
        request: DryRunMigrationRequest | ApplyMigrationRequest,
    ) -> MigrationReceipt:
        """Plan or atomically apply the SQL graph identity migration."""
        ...

    def delete_edge(self, from_id: str, relation: str, to_id: str, *, owner_pack_id: str) -> bool:
        ...

    def update_edge(
        self, from_type: str, from_id: str, relation: str, to_type: str,
        to_id: str, properties: dict[str, Any] | None = None, *,
        expected_current_digest: str, owner_pack_id: str,
        return_receipt: bool = False,
    ) -> bool | EdgeWriteReceipt:
        """Replace all properties of one edge by expected current digest.

        Authorization contract: this layer checks the CAS digest, the endpoint
        types and that the stored and new ``pack_id`` equal ``owner_pack_id``.
        It does not read a principal and does not consult the pack registry,
        like ``upsert_edge`` and ``delete_edge``. A pack write reaches this
        method only through ``OntologyBuilder.add_edge(replace_own=True)``,
        which runs ``write_gate.authorize`` first. Any other caller must call
        ``write_gate.authorize`` for ``owner_pack_id`` first.
        ``tests/test_edge_update_gate_guard.py`` fails when production code
        outside the listed places references this method.
        """
        ...

    def get_node_digest(self, node_id: str, *, node_type: str | None = None) -> str | None:
        ...

    def get_node_with_digest(self, node_id: str, *, node_type: str | None = None) -> tuple[dict[str, Any], str] | None:
        ...

    def get_edge_digest(self, from_id: str, relation: str, to_id: str, *, from_type: str | None = None, to_type: str | None = None) -> str | None:
        ...

    def graph_fingerprint(self) -> str:
        ...

    def backfill_pack_provenance(self, records: list[dict[str, Any]]) -> ProvenanceBatchReceipt:
        ...

    def find_neighbors(
        self,
        node_id: str,
        direction: str = "both",
        depth: int = 1,
        limit: int = 50,
        pack_ids: list[str] | None = None,
        include_unpackaged: bool = False,
        spaces: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """BFS neighbour traversal up to ``depth`` hops from ``node_id``.

        Parameters
        ----------
        direction: "out", "in", or "both".
        depth: max hop count (0 returns no neighbours).
        limit: max results returned. ``limit <= 0`` or ``depth <= 0`` returns
            ``[]`` without a query (#347).
        pack_ids / include_unpackaged: the shared 3-rule pack filter policy
            (see opencrab/stores/_graph_common.py's ``_node_passes`` /
            ``_edge_passes``): nodes outside ``pack_ids`` (or unpackaged,
            unless ``include_unpackaged``) are dropped and do not expand
            traversal; an edge with a foreign ``pack_id`` is always
            dropped; an edge with no ``pack_id`` survives only when both
            endpoints pass the node filter. The anchor itself must also
            pass, or the whole call returns ``[]``.
        spaces: optional space allow-list (issue #52). Strict membership —
            unlike ``pack_ids`` there is no "include unspaced" mode. A node
            whose space is not in this list is dropped and does not expand
            traversal. The anchor must also have its space in this list, or
            the whole call returns ``[]``.

        Both filters apply before ``limit``, so an excluded neighbour never
        takes the place of a readable one (#62, #52).

        Returns a list of dicts, each shaped:
            {"properties": dict, "labels": [str], "relation_type": str,
             "relationship_types": [str], "depth": int,
             "from_id": str, "to_id": str}
        ``from_id``/``to_id`` are the canonical endpoints of the edge that
        reached this neighbour, in true edge direction (so with
        ``direction="both"`` the anchor may be either side, and at depth > 1
        neither endpoint is the anchor). Consumers must treat their absence
        as "unknown", never as "the anchor is the source".

        Selection and order (#937): nearer neighbours come first. Within one
        depth, the candidate edges form groups by (frontier node, direction,
        relation). Every group gives one neighbour in turn, until ``limit``.
        The first group of every frontier node comes before the second group of
        any node. The groups of one node alternate between outgoing and
        incoming, outgoing first, by relation name in each direction. Edges in
        a group go in the order of the neighbour id. Names and ids compare by
        code point. Only a group that gives a neighbour takes a turn, and an
        excluded candidate costs its group nothing. So rows outside
        ``pack_ids`` or ``spaces`` never change the result.

        A hub with more neighbours than ``limit`` thus returns both directions
        and its rare relations. The result does not depend on the storage
        order, on edge properties or on the backend. A neighbour that several
        edges reach appears once, with the edge selected first. So when two
        nodes are joined by one edge in each direction and the anchor has no
        other relation, the outgoing edge is the one reported (#92). With more
        relations, the incoming edge can have the earlier turn.
        Unknown ``node_id``: returns ``[]`` (there is nothing to expand from;
        this is NOT an error condition).
        """
        ...

    def find_path(
        self, from_id: str, to_id: str, max_depth: int = 4
    ) -> list[dict[str, Any]]:
        """Shortest path from ``from_id`` to ``to_id``; ``[]`` if none found.

        ``max_depth`` is the maximum number of HOPS (edges traversed), and
        traversal follows only OUTGOING edges (``from_id`` -> ... ->
        ``to_id``). A path requiring
        more than ``max_depth`` hops is not found, and a reverse-only edge
        (b->a) does not make ``a`` reachable from ``a`` to ``b``.

        Returns a list of hop dicts: ``[{"node": dict, "relation": str}, ...]``,
        one entry per edge traversed (the ``from_id`` node itself is never
        included as an entry; the final entry's ``"node"`` is ``to_id``).
        """
        ...

    def list_pack_ids(self) -> set[str]:
        """Every distinct pack_id present on graph data.

        Deliberately NOT ``{r["pack_id"] for r in list_packs(0)}``. That
        aggregation exists to report per-pack node counts and titles for a
        UI. The one caller that asks "which packs exist here" is #147's
        startup reconciliation: an under-report there means the guard stays
        silent while scoped reads hide the pack.

        Uses the same truthiness rule as ``_graph_common._node_pack_id`` and
        ``pack_provenance.scope_pack_id`` -- ``""``/``0``/``false`` are "no
        pack_id" -- so the set returned here is exactly the set of packs
        that scoped reads can resolve.
        """
        ...

    def has_pack_rows(self, pack_id: str) -> bool:
        """True when a node or an edge carries ``pack_id`` as its own tag.

        The single-id form of ``list_pack_ids``. A creation asks this before
        it takes an id that has no registry row (#776). It reads the edge tag
        without a condition on the endpoints, and it finds each tag that a
        read shows as ``pack_id``.
        """
        ...

    def count_nodes(self, node_type: str | None = None) -> int:
        """Count nodes, optionally filtered by exact node_type; 0 if empty."""
        ...


@runtime_checkable
class GraphStoreExtended(Protocol):
    """Lookup, listing, export and batch methods on top of ``GraphStore``.

    Both backends implement every member. ``test_graph_protocol_contract.py``
    checks that on real instances.
    """

    @staticmethod
    def stored_form(properties: dict[str, Any]) -> dict[str, Any]:
        """Return the properties as the store reads them back."""
        ...

    def get_edges_with_endpoints(
        self, keys: Iterable[tuple[str, str, str]], *, read_only: bool = False,
    ) -> tuple[dict[tuple[str, str, str], tuple[str, str, dict[str, Any]]], dict[str, tuple[str, dict[str, Any]]]]:
        """Read edges and their nodes in one query. Both modes require the current schema."""
        ...

    def get_node_by_id(self, node_id: str) -> dict[str, Any] | None:
        """Type-agnostic node lookup by id alone; None if not found.

        Returns the node's properties dict with ``"node_type"`` merged in
        (e.g. ``{"id": ..., "node_type": "Lever", ...}``).
        """
        ...

    def get_nodes_by_id(self, node_id: str) -> list[dict[str, Any]]:
        """Plural counterpart to ``get_node_by_id`` -- returns EVERY row for
        ``node_id``, not just whichever one ``get_node_by_id``'s unordered
        ``LIMIT 1`` happens to pick.

        The graph uses global node_id identity, so a valid
        target schema has at most one row for an id. The plural method remains
        available for inspecting legacy or externally corrupted data. Callers
        that need to reason about every matching row use this instead.
        Rows are ordered by node_type/label for a deterministic result;
        ``[]`` when nothing matches.
        """
        ...

    def list_packs(self, min_nodes: int = 1) -> list[dict[str, Any]]:
        """Aggregate node counts per ``pack_id``; packs below ``min_nodes`` omitted.

        Returns ``[{"pack_id": str, "node_count": int}, ...]`` ordered by
        node_count descending. The titles come from ``pack_anchor_texts`` (#1119).
        """
        ...

    def pack_anchor_texts(self, pack_ids: list[str]) -> dict[str, tuple[str, str]]:
        """``{pack_id: (title, description)}`` from the ``dataset:<pack_id>``
        anchor nodes of ``pack_ids``.

        An anchor that is not a row of the pack is not read. A pack without an
        anchor is absent. A missing text is ``""``. The lookup uses the
        ``node_id`` key, so each auto-pack query can call it. The legacy schema
        has no such key, and the lookup can scan the table there.
        """
        ...

    def find_by_relations_scoped(
        self,
        node_id: str,
        relations: list[str],
        pack_ids: list[str],
        direction: str = "out",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Authorization-scoped ``find_by_relations`` (#147).

        Same shape, but the anchor, the other endpoint AND the edge itself
        must all be in ``pack_ids``, and all three are constrained before
        ``LIMIT``, so a filter on the results cannot give the same rows. Each
        row has the properties of the edge in ``edge_properties`` (#1091). Empty ``pack_ids`` or ``relations`` -> ``[]``. The order is
        that of ``find_by_relations``.
        """
        ...

    def find_by_relations(
        self,
        node_id: str,
        relations: list[str],
        direction: str = "out",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Single-hop neighbours filtered to a relation-type allow-list.

        Unlike ``find_neighbors``, this is depth-1 only with no pack
        filter, but supports narrowing to specific relation types (e.g.
        lever_simulate's ``["raises", "lowers", "stabilizes", "optimizes"]``).
        Returns ``[]`` immediately when ``relations`` is empty. Result shape:
            {"properties": dict, "labels": [str], "relation_type": str}

        Order (#995): outgoing edges first, then relation, then the id of the
        other node, all by code point. So ``limit`` cuts the same rows on every
        backend, also after an update. A row whose stored properties do not
        decode is skipped and does not use up the limit: ``limit`` readable rows
        come back when that many exist.
        """
        ...

    def export_nodes(
        self, pack_id: str | None = None, limit: int = 500_000, space: str | None = None
    ) -> list[dict[str, Any]]:
        """Bulk node export for pack ingest/re-export tooling.

        ``pack_id=None`` exports everything (up to ``limit``); otherwise
        matches a node whose ``pack_id``, ``source``, or ``source_id``
        property equals ``pack_id``. ``space=None`` (default) applies no
        space filter; otherwise every implementation pushes the space
        equality check into its SQL WHERE
        ahead of ``limit``, not after -- filtering client-side post-limit
        silently undercounts and misreports ``total`` whenever the matching
        rows happen to sort past the limit boundary (issue #54). Result
        shape:
            {"props": dict, "labels": [str]}
        (the shape ``_normalise_node()`` in opencrab/pack/neo4j_export.py
        consumes).

        A caller that needs an accurate MATCH COUNT (e.g. to report
        ``total`` alongside a limited page of rows) must NOT use
        ``len(export_nodes(..., limit=N))`` -- that is still capped by
        ``limit`` even with the space/pack_id pushdown above. Use
        ``count_exported_nodes`` instead, which applies the identical
        predicate with no LIMIT.

        ``limit <= 0`` (issue #120): every implementation returns ``[]``
        immediately, without issuing a query. This is the pinned contract
        for both ``limit=0`` (0 rows requested -> 0 rows returned, checked
        BEFORE any row is collected) and negative ``limit`` (which has
        no natural "N rows" meaning; treating it as unbounded would be a
        footgun -- e.g. SQLite maps a bound ``LIMIT -1`` to "no limit").

        SCOPE OF "BACKEND-WIDE" (issue #120, round 3 -- this line exists
        because "every implementation" was declared twice before without
        saying what "every" enumerates, and a 5th and 6th implementation
        were found missing the guard each time it wasn't spelled out).
        DOMAIN of this enumeration: PUBLIC methods on the CONCRETE backend
        classes in ``opencrab/stores/*.py`` that take a parameter literally
        named ``limit``. Two exclusions from that domain, for DIFFERENT
        reasons -- do not collapse them:
          - the Protocol declarations in THIS file (``GraphStore``,
            ``GraphStoreExtended``) are excluded because there is nothing
            to guard: their bodies are ``...``. They state the interface;
            the guard lives in each implementation.
          - private helpers are excluded on entirely different grounds:
            they DO contain real executable code, and use their
            ``limit``. Production reaches them ONLY through
            ``find_neighbors``, which is itself classified below, so their
            status is decided there. A guard on a helper would be the
            wrong placement, not a missing one. If one of them ever gains
            a second public caller, it stops inheriting and needs its own
            row here.
        The ``limit <= 0 -> []`` contract is pinned on exactly the methods
        enumerated below, no more, no less --
          - ``GraphStoreExtended.export_nodes``, ``search_nodes`` (guarded by
            issue #86), ``find_by_relations`` and ``export_edges`` (issue
            #131) on ``_sql_graph_base.py`` (LocalGraphStore + PGGraphStore,
            shared).
          - ``list_nodes`` / ``list_sources`` / ``get_audit_log`` on
            ``_sql_doc_base.py`` (LocalSQLDocStore + PgDocStore, shared).
          - ``find_neighbors`` (issue #347) on ``_sql_graph_base.py``. The
            guard also covers ``depth <= 0``, and it runs before the anchor
            lookup, so a call with ``pack_ids`` or ``spaces`` runs no query
            either.
          - ``keyword_search`` (issue #139) on the 2 doc stores that
            implement it, separately (NOT shared via ``_sql_doc_base.py``):
            ``local_sql_doc_store.py`` and ``pg_doc_store.py``.
          - Five scope-authorized variants that already carry this exact
            guard, unrelated to this round's changes: ``export_nodes_scoped``,
            ``export_edges_scoped``, ``find_by_relations_scoped``
            (``_sql_graph_base.py``), and ``list_nodes_scoped`` /
            ``list_sources_scoped`` (``_sql_doc_base.py``).
            Listed here for completeness of the enumeration; no code
            change accompanies this bullet.
        Explicitly NOT covered, left as pre-existing/tracked-separately
        gaps rather than silently absorbed into this contract:
          - ``bm25_fingerprint`` on ``_sql_doc_base.py`` (no graph store
            implements it), which accepts a ``limit`` but never applies
            it: it is a whole-table ``COUNT(*)`` staleness probe and a
            capped count would pin forever once the corpus exceeds the cap
            (#63) -- so a ``limit <= 0 -> []`` guard there would be a
            regression, not a fix. See its own docstring.
        NOT in the domain at all, so not an exclusion: the vector stores.
        ``PgVectorStore`` and ``SqliteVecStore`` have no
        ``limit`` parameter anywhere -- they bound top-k with ``n_results``.
        That is a different parameter, so this contract says nothing about
        it either way; it is not an exclusion, it is out of scope.
        A future round extending this contract to one of those must add it
        to this enumeration, not just fix the code.
        """
        ...

    def count_exported_nodes(
        self, pack_id: str | None = None, space: str | None = None
    ) -> int:
        """Exact count of nodes matching the same ``pack_id``/``space``
        predicate ``export_nodes`` filters on, with no LIMIT applied
        (issue #54: a caller reporting ``total`` must not have it capped by
        whatever display ``limit`` it also passes to ``export_nodes`` --
        ``len(export_nodes(..., limit=N))`` silently truncates at ``N`` even
        after the space/pack_id pushdown fix).

        Every implementation runs a real ``COUNT(*)`` query. The count is
        exact and uncapped for every argument combination.
        """
        ...

    def export_edges(
        self, pack_id: str | None = None, limit: int = 1_000_000
    ) -> list[dict[str, Any]]:
        """Bulk edge export, joined with both endpoints' properties.

        ``pack_id`` matches if either endpoint's ``pack_id``/``source`` OR
        the edge's own ``pack_id`` equals it. Result shape:
            {"source_props": dict, "source_labels": [str],
             "target_props": dict, "target_labels": [str],
             "rel_props": dict, "relation": str}
        (the shape ``_normalise_edge()`` in opencrab/pack/neo4j_export.py
        consumes).
        """
        ...

    def upsert_nodes_batch(self, nodes: list[dict[str, Any]], *, return_receipt: bool = False) -> int | tuple[NodeWriteReceipt, ...]:
        """Bulk upsert; returns the count processed (``len(nodes)``, or 0
        for the given empty-list edge case — PG/Local short-circuit before
        touching the DB when ``nodes`` is empty).

        Each item: ``{"node_type": str, "node_id": str,
        "properties": dict, "space_id": str | None}``. Faster than N calls
        to ``upsert_node`` (single transaction/commit for the whole batch).
        """
        ...

    def upsert_edges_batch(self, edges: list[dict[str, Any]], *, return_receipt: bool = False) -> int | tuple[EdgeWriteReceipt, ...]:
        """Bulk upsert; returns the count processed.

        Each item: ``{"from_type": str, "from_id": str, "relation": str,
        "to_type": str, "to_id": str, "properties": dict | None}``. The
        count is ``len(edges)`` (or 0 for empty input).

        Every item's endpoints are validated (existence and node_type). A bad
        one raises ``ValueError`` naming the offending id. The batch is
        all-or-none: one bad row and none of the good ones are written
        either. That is why the count can be ``len(edges)`` -- the call
        either wrote them all or raised.

        Contrast ``upsert_edge``, which reports the same condition as False
        (see its note above).
        """
        ...

    def update_nodes_batch(self, nodes: list[dict[str, Any]], *, return_receipt: bool = False) -> int | tuple[NodeWriteReceipt, ...]:
        ...

    def update_edges_batch(self, edges: list[dict[str, Any]], *, return_receipt: bool = False) -> int | tuple[EdgeWriteReceipt, ...]:
        """Batch form of ``update_edge``; each item carries its own
        ``expected_current_digest`` and ``owner_pack_id``.

        Authorization contract: this layer checks the digest, the endpoint
        types and the pack ids of each item. It does not read a principal and
        does not consult the pack registry. No in-package pack write calls
        this method. A caller must call ``write_gate.authorize`` for every
        ``owner_pack_id`` in the batch first.
        ``tests/test_edge_update_gate_guard.py`` fails when production code
        outside the listed places references this method.
        """
        ...

    # ------------------------------------------------------------------
    # Scoped (authorization) surface — issue #147 read-path scoping.
    #
    # These 4 methods exist because the 4 above (``get_node_by_id``,
    # ``export_nodes``, ``count_exported_nodes``, ``export_edges``) are
    # deliberately broad surfaces rather than authorization predicates
    # (issue #147). The MCP and REST lists and counts, pack export and pack
    # fork go through the scoped methods. Nothing
    # under ``opencrab/`` or ``apps/`` calls the plain ``export_nodes``, ``export_edges`` and
    # ``count_exported_nodes``.
    # ------------------------------------------------------------------

    def export_nodes_scoped(
        self, pack_ids: list[str], limit: int, space: str | None = None, *, offset: int = 0
    ) -> list[dict[str, Any]]:
        """Authorization-scoped node export -- ``export_nodes``, but with
        ``pack_id`` REQUIRED (no "everything" mode) and matched STRICTLY
        (only a node's own ``pack_id`` property counts; never ``source``/
        ``source_id``). Return shape identical to ``export_nodes``.

        Empty ``pack_ids`` -> ``[]`` WITHOUT querying (nothing is in scope,
        so there is nothing to fetch). ``limit <= 0`` -> ``[]``, same
        contract as ``export_nodes`` (issue #120).

        ``labels`` is a single-element ``[node_type]``.

        Order (#995): ``node_id`` by code point, on every backend. The scope
        itself can differ between backends for a ``pack_id`` that is not a
        JSON string (see ``_scoped_node_where``). ``offset`` skips rows of
        that order (#583).
        """
        ...

    def select_nodes_scoped(
        self,
        pack_ids: list[str],
        limit: int,
        space: str | None = None,
        *,
        where: Mapping[str, Any] | None = None,
        order_by: str | None = None,
        descending: bool = True,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """The nodes of ``export_nodes_scoped`` that match ``where``, sorted by the
        property ``order_by``, as (page, number of all matches) (#583).

        ``where`` maps property names to a string, a number or a boolean. A node
        matches when every named property holds an equal value of the same JSON
        type: 1 equals 1.0, but not "1" or true. The name ``node_type`` means the
        type of the node, here and in ``order_by``. The caller validates names and
        values (``opencrab/services/node_listing.py``).

        Order: numbers by size, then strings by code point, then every other node.
        ``descending`` turns the order inside the first two groups, not the order
        of the groups. Equal values go by ``node_id``, then by ``node_type``,
        always ascending. A number outside [-2**63, 2**63) equals nothing and
        sorts with the other nodes. Without ``order_by``, the order is that of
        ``export_nodes_scoped``.

        ``limit`` and ``offset`` cut the sorted matches. The cost follows the
        size of the scope, not ``limit``.
        """
        ...

    def list_node_keys_scoped(
        self, pack_ids: list[str], space: str | None = None, *, where: Mapping[str, Any] | None = None
    ) -> list[tuple[str, str | None, str, str]]:
        """(pack_id, space, node_id, node_type) of every node that
        ``select_nodes_scoped`` counts for the same arguments, in no order."""
        ...

    def export_nodes_by_id_scoped(
        self, pack_ids: list[str], node_ids: list[str], space: str | None = None,
        *, where: Mapping[str, Any] | None = None,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """``export_nodes_scoped`` entries of the named nodes, by
        (node_id, node_type). A node that is outside the scope or does not
        match ``where`` is left out."""
        ...

    def count_exported_nodes_scoped(
        self, pack_ids: list[str], space: str | None = None, *, include_revisions: bool = False
    ) -> int:
        """Exact ``COUNT`` counterpart to ``export_nodes_scoped``, same
        predicate, unbounded by any LIMIT (issue #54's reasoning, applied
        to the scoped predicate). Empty ``pack_ids`` -> ``0`` without
        querying.

        #809 10.1: revision nodes (``vrev:``) are not counted, the same
        as ``export_nodes_scoped``. ``include_revisions=True`` counts
        them; only the residue diagnosis (#407) passes it.
        """
        ...

    def read_nodes_scoped(self, node_ids: list[str], pack_ids: list[str]) -> dict[str, dict[str, Any]]:
        """The nodes of ``node_ids`` in ``pack_ids`` by id, read in one statement (#1301).

        A value is what ``get_node_by_id_scoped`` returns for the id. An id without a
        readable node, an id of two nodes, and a node with corrupted properties have no entry.
        """
        ...

    def edges_among_scoped(
        self, node_ids: list[str], pack_ids: list[str], spaces: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """The edges with both ends in ``node_ids`` that a caller of ``pack_ids`` may read (#1151).

        Both nodes pass the pack and space rules of ``find_neighbors``, and so does the
        edge. An edge of a node to itself and an edge of a revision node are left out.
        Each entry has ``from_id``, ``relation``, ``to_id``, ``from_type`` and ``to_type``.
        """
        ...

    def export_edges_scoped(
        self, pack_ids: list[str], limit: int, *, include_revisions: bool = False,
        owner_packs: list[str] | None = None, node_id: str | None = None, offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Authorization-scoped edge export -- AND rule, the opposite of
        ``export_edges``' 5-way OR: BOTH endpoints' ``pack_id`` must be in
        ``pack_ids``, AND the edge's own ``pack_id`` (if it has one) must
        also be in ``pack_ids``. Required because ``export_edges``' OR would
        expose a node outside the caller's scope via the OTHER endpoint's
        membership -- the response embeds both endpoints' full properties,
        so an OR-across-endpoints predicate is a leak here, not just a
        looser filter (see ``_graph_common._edge_passes``, the same 3-rule
        policy this reproduces as SQL). Return shape identical to
        ``export_edges``.

        Empty ``pack_ids`` -> ``[]`` without querying. ``limit <= 0`` ->
        ``[]``, matching ``export_edges``' contract. Edges with a revision
        node at either end are left out unless ``include_revisions=True``
        (#841, #844).

        ``owner_packs`` (#1297) keeps only the edges that belong to these packs: the
        edge's own ``pack_id``, or the pack of its source when it has none. The other
        end can be in any pack of ``pack_ids``. ``[]`` -> ``[]``.

        ``node_id`` (#1340) keeps only the edges with this node at one end or at both, and
        only the edges of this node are read. ``offset`` skips edges of the order below.

        Order (#995): source id, relation, target id, each by code point.
        """
        ...

    def count_exported_edges_scoped(self, pack_ids: list[str], *, include_revisions: bool = False) -> int:
        """Exact ``COUNT`` counterpart to ``export_edges_scoped``, same AND
        predicate (both endpoints' ``pack_id`` in ``pack_ids``, AND the
        edge's own ``pack_id`` -- if any -- also in ``pack_ids``), unbounded
        by any LIMIT (#54's reasoning, applied to the scoped edge predicate;
        added for #407's per-pack edge-residue diagnostic, which needs a
        count, not a page of full edge rows). Empty ``pack_ids`` -> ``0``
        without querying.

        #809 10.1 (#841): an edge with a version revision (``vrev:``) at
        either end is not counted, same as ``export_edges_scoped``.
        ``include_revisions=True`` counts every stored edge; only the
        residue diagnosis (#407) uses it."""
        ...

    def get_node_by_id_scoped(self, node_id: str, pack_ids: list[str]) -> dict[str, Any] | None:
        """Type-agnostic, SCOPE-FILTERED node lookup -- ``get_node_by_id``,
        but with the pack predicate applied BEFORE any row-limiting
        operation (never a Python post-filter over a single already-picked
        row). Graph identity is global ``node_id``; duplicate legacy rows
        remain a migration condition and must not be hidden by an unscoped
        ``LIMIT 1``. The pack predicate is pushed into the SQL WHERE clause
        AHEAD of ``LIMIT 1``.

        A valid target cannot contain two node types for one id. A legacy
        duplicate is therefore a migration condition, not an in-scope
        authorization result.

        Empty ``pack_ids`` -> ``None`` without querying.
        """
        ...
