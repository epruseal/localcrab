"""
Tests for the MCP server and tool dispatcher.

All tests mock the underlying stores so no live services are required.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

# #145: dispatch_tool()/the tool handlers now call current_principal()
# internally; bind a fixed test principal for every test in this module (see
# conftest.py's bind_test_principal for why this is opt-in per module, not
# autouse -- tests/test_auth.py needs a genuinely empty scope for its own
# "no principal bound" tests).
pytestmark = pytest.mark.usefixtures("bind_test_principal")

# ---------------------------------------------------------------------------
# Tool dispatcher tests
# ---------------------------------------------------------------------------


class TestToolDispatch:
    def test_dispatch_unknown_tool_raises(self):
        from opencrab.mcp.tools import dispatch_tool

        with pytest.raises(KeyError, match="Unknown tool"):
            dispatch_tool("nonexistent_tool", {})

    def test_tools_list_not_empty(self):
        from opencrab.mcp.tools import TOOLS

        # 23 exposed tools: 18 as before, plus #135's tool_search, plus
        # #407's pack_diagnose_residue, #516's ontology_get_source_range,
        # #840's ontology_versions and #848's ontology_record_versions.
        # 비노출(주석처리): query_bm25, rebac, workflow×2, approval, billing×2,
        #   identity×5, canonicalize×2, promotion×4, ontology_extract, ontology_ingest
        assert len(TOOLS) == 23
        names = [t["name"] for t in TOOLS]
        # Core exposed
        assert "ontology_manifest" in names
        assert "ontology_add_node" in names
        assert "ontology_add_edge" in names
        assert "ontology_query" in names
        assert "ontology_impact" in names
        assert "ontology_lever_simulate" in names
        assert "harness_promotion_apply" in names
        assert "pack_create" in names
        assert "pack_ingest" in names
        assert "pack_publish" in names
        assert "content_pack_list" in names
        # New READ tools
        assert "ontology_get_node" in names
        assert "ontology_list_nodes" in names
        assert "ontology_list_edges" in names
        # Soft-removed (비노출): functions importable but not dispatched
        assert "query_bm25" not in names
        assert "ontology_rebac_check" not in names
        assert "ontology_ingest" not in names
        assert "ontology_extract" not in names
        assert "identity_add_alias" not in names
        assert "promotion_promote" not in names
        assert "billing_get_usage" not in names
        assert "workflow_create_run" not in names
        assert "approval_request" not in names

    def test_tools_have_required_schema_keys(self):
        from opencrab.mcp.tools import TOOLS

        for tool in TOOLS:
            assert "name" in tool
            assert "description" in tool
            assert "inputSchema" in tool
            schema = tool["inputSchema"]
            assert "type" in schema
            assert "properties" in schema

    def test_ontology_manifest_returns_grammar(self):
        from opencrab.mcp.tools import dispatch_tool

        result = dispatch_tool("ontology_manifest", {})
        assert "spaces" in result
        assert "meta_edges" in result
        assert "impact_categories" in result
        assert "rebac" in result

    def test_ontology_add_node_validation_error(self):
        """Adding a node with invalid space returns an error dict (no exception)."""
        from opencrab.mcp.tools import _context, dispatch_tool

        # Clear context so it re-initialises with mocked stores
        _context.clear()

        from opencrab.stores.sql_store import SQLStore

        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "test-user")
        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            builder.add_node.side_effect = ValueError("Unknown space 'badspace'.")
            mock_ctx.return_value = {
                "builder": builder,
                "rebac": MagicMock(),
                "impact": MagicMock(),
                "hybrid": MagicMock(),
                "mongo": MagicMock(),
                "billing": MagicMock(),
                "sql": sql,
            }

            result = dispatch_tool("ontology_add_node", {
                "space": "badspace", "node_type": "User", "node_id": "u1"
            })
            assert "error" in result
            assert result.get("valid") is False

    def test_ontology_add_node_success(self):
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.stores.sql_store import SQLStore

        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "test-user")
        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            billing = MagicMock()
            builder.add_node.return_value = {
                "node_id": "u1", "space": "subject", "node_type": "User",
                "properties": {}, "stores": {"graph": "ok"}
            }
            mock_ctx.return_value = {
                "builder": builder, "rebac": MagicMock(),
                "impact": MagicMock(), "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": billing, "sql": sql,
            }
            result = dispatch_tool("ontology_add_node", {
                "space": "subject", "node_type": "User", "node_id": "u1",
                "properties": {"name": "Alice", "email": "alice@example.com", "role": "admin"}
            })
            assert result["node_id"] == "u1"
            assert "stores" in result
            # #66 codex re-review [8]: on_node_write is the sibling of
            # on_edge_write and had the same fail-open gap. Pin that a real
            # graph success ("graph": "ok") does bill. subject_id is the
            # bind_test_principal fixture's principal (#145: it can no
            # longer be a client argument -- see the rejection test below).
            billing.on_node_write.assert_called_once_with("default", "test-user", "subject", "User")

    def test_ontology_add_node_forwards_principal_to_builder_audit(self):
        """Issue #119 sibling check, inverted for #145: ontology_add_node
        already forwarded subject_id to builder.add_node (unlike
        ontology_add_edge, which did not). Pin that the SAME principal
        reaches both builder.add_node (audit) and on_node_write (billing) --
        now sourced from the caller's server-derived principal instead of a
        client-supplied argument.

        #148: builder.add_node no longer takes a `subject_id` kwarg at all
        (it derives the principal internally via current_principal()) --
        the channel this test can observe from outside the (mocked) builder
        is `pack_id`, which the handler resolves from the SAME principal via
        `resolve_write_pack`. Pinning that pack_id equals the principal's own
        resolved default pack is the #148-shaped equivalent of the old
        subject_id pin.
        """
        from opencrab.auth import Principal, principal_scope
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.pack.ownership import resolve_write_pack
        from opencrab.stores.sql_store import SQLStore

        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "actor-1")
        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            billing = MagicMock()
            builder.add_node.return_value = {"node_id": "u1", "stores": {"graph": "ok"}}
            mock_ctx.return_value = {
                "builder": builder, "rebac": MagicMock(),
                "impact": MagicMock(), "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": billing, "sql": sql,
            }
            actor = Principal(user_id="actor-1", is_local=True, disabled=False)
            with principal_scope(actor):
                dispatch_tool("ontology_add_node", {
                    "space": "subject", "node_type": "User", "node_id": "u1",
                })
                # resolve_write_pack is idempotent for the same owner -- this
                # recomputes, it does not just echo back the handler's own call.
                expected_pack_id = resolve_write_pack(sql, actor, None)
            assert builder.add_node.call_args.kwargs["pack_id"] == expected_pack_id
            billing.on_node_write.assert_called_once_with("default", "actor-1", "subject", "User")

    def test_ontology_add_node_rejects_client_subject_id(self):
        """#145, #143 invariant 2: a client-supplied subject_id in
        `arguments` is rejected outright, not silently ignored -- a
        silently-dropped value would make the caller believe it took
        effect. Was TestToolDispatch::
        test_ontology_add_node_forwards_subject_id_to_builder_audit before
        #145, which pinned the opposite (now-insecure) behaviour."""
        from opencrab.mcp.tools import ForbiddenArgumentError, dispatch_tool

        with pytest.raises(ForbiddenArgumentError):
            dispatch_tool("ontology_add_node", {
                "space": "subject", "node_type": "User", "node_id": "u1",
                "subject_id": "actor-1",
            })

    def test_ontology_add_node_graph_store_failure_does_not_bill(self):
        """#66 codex re-review, finding [8]: add_node() doesn't raise for a
        per-store failure — the exact same silent-failure shape already
        fixed on ontology_add_edge, just never applied to this sibling."""
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.stores.sql_store import SQLStore

        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "test-user")
        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            billing = MagicMock()
            builder.add_node.return_value = {
                "node_id": "u1", "stores": {"graph": "error: disk down"}
            }
            mock_ctx.return_value = {
                "builder": builder, "rebac": MagicMock(),
                "impact": MagicMock(), "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": billing, "sql": sql,
            }
            result = dispatch_tool("ontology_add_node", {
                "space": "subject", "node_type": "User", "node_id": "u1",
            })
            # #925: the receipt fields stay and a top-level error marks the failure.
            assert result["node_id"] == "u1"
            assert result["stores"] == {"graph": "error: disk down"}
            assert "did not confirm" in result["error"]
            billing.on_node_write.assert_not_called()

    def test_ontology_add_node_malformed_receipt_does_not_bill(self):
        """#66 codex re-review, finding [3] (applied here too since the same
        gate — graph_write_failed — is shared by add_node and add_edge):
        a "stores" map with no "graph" key at all is a receipt shape this
        code doesn't recognize, not a positive success signal. Fail-closed:
        unrecognized must not bill, only a literal "graph": "ok" does."""
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.stores.sql_store import SQLStore

        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "test-user")
        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            billing = MagicMock()
            builder.add_node.return_value = {"node_id": "u1", "stores": {"sql": "ok"}}
            mock_ctx.return_value = {
                "builder": builder, "rebac": MagicMock(),
                "impact": MagicMock(), "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": billing, "sql": sql,
            }
            dispatch_tool("ontology_add_node", {
                "space": "subject", "node_type": "User", "node_id": "u1",
            })
            billing.on_node_write.assert_not_called()

    def test_ontology_add_edge_success(self):
        from opencrab.auth import current_principal
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.pack.ownership import resolve_write_pack
        from opencrab.stores.sql_store import SQLStore

        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "test-user")
        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            billing = MagicMock()
            builder.add_edge.return_value = {
                "from": {"space": "subject", "id": "u1"},
                "relation": "owns",
                "to": {"space": "resource", "id": "doc1"},
                "stores": {"graph": "ok"},
            }
            mock_ctx.return_value = {
                "builder": builder, "rebac": MagicMock(),
                "impact": MagicMock(), "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": billing, "sql": sql,
            }
            result = dispatch_tool("ontology_add_edge", {
                "from_space": "subject", "from_id": "u1",
                "relation": "owns",
                "to_space": "resource", "to_id": "doc1",
            })
            assert result["relation"] == "owns"
            # #148: builder.add_edge no longer takes `subject_id` (the
            # principal is derived internally via current_principal()) --
            # the handler instead forwards `pack_id`, resolved from the
            # bind_test_principal fixture's principal ("test-user").
            expected_pack_id = resolve_write_pack(sql, current_principal(), None)
            builder.add_edge.assert_called_once_with(
                from_space="subject",
                from_id="u1",
                relation="owns",
                to_space="resource",
                to_id="doc1",
                properties={},
                pack_id=expected_pack_id,
            )
            # #66: on_edge_write had zero callers repo-wide before this fix —
            # every edge write went unbilled. Pin the call with the caller's
            # principal (tenant_id fixed at 'default') matching
            # ontology_add_node's on_node_write wiring pattern.
            billing.on_edge_write.assert_called_once_with("default", "test-user", "owns")

    def test_ontology_add_edge_forwards_principal_to_builder_audit(self):
        """Issue #119, inverted for #145: subject_id was billed via
        on_edge_write but never forwarded to builder.add_edge, so the edge's
        audit event (builder.py's mongo.log_event("edge_upsert",
        subject_id=...)) recorded a null actor even though the billing row
        named one. Pin that the SAME principal -- now the caller's
        server-derived principal, not a client-supplied argument -- reaches
        both builder.add_edge (audit) and on_edge_write (billing).

        #148: builder.add_edge no longer takes `subject_id` at all (the
        principal is derived internally via current_principal()) -- the
        observable channel from outside the (mocked) builder is `pack_id`,
        resolved from the same principal via `resolve_write_pack`.
        """
        from opencrab.auth import Principal, principal_scope
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.pack.ownership import resolve_write_pack
        from opencrab.stores.sql_store import SQLStore

        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "actor-1")
        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            billing = MagicMock()
            builder.add_edge.return_value = {"relation": "owns", "stores": {"graph": "ok"}}
            mock_ctx.return_value = {
                "builder": builder, "rebac": MagicMock(),
                "impact": MagicMock(), "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": billing, "sql": sql,
            }
            actor = Principal(user_id="actor-1", is_local=True, disabled=False)
            with principal_scope(actor):
                dispatch_tool("ontology_add_edge", {
                    "from_space": "subject", "from_id": "u1",
                    "relation": "owns",
                    "to_space": "resource", "to_id": "doc1",
                })
                expected_pack_id = resolve_write_pack(sql, actor, None)
            assert builder.add_edge.call_args.kwargs["pack_id"] == expected_pack_id
            billing.on_edge_write.assert_called_once_with("default", "actor-1", "owns")

    def test_ontology_add_edge_rejects_client_tenant_and_subject_id(self):
        """#145, #143 invariant 2: client-supplied tenant_id and/or
        subject_id in `arguments` are rejected outright, never silently
        accepted -- there is no more "explicit tenant" client capability at
        all (tenant_id is fixed server-side at 'default'). Was
        TestToolDispatch::test_ontology_add_edge_billing_uses_explicit_tenant_and_subject
        before #145, which pinned the opposite (now-insecure) behaviour."""
        from opencrab.mcp.tools import ForbiddenArgumentError, dispatch_tool

        with pytest.raises(ForbiddenArgumentError):
            dispatch_tool("ontology_add_edge", {
                "from_space": "subject", "from_id": "u1",
                "relation": "owns",
                "to_space": "resource", "to_id": "doc1",
                "tenant_id": "acme", "subject_id": "u1",
            })

    def test_ontology_add_edge_malformed_receipt_does_not_bill(self):
        """Fail-closed pin (finding [3], applies equally to add_edge): a
        "stores" map missing the "graph" key entirely must not bill — an
        unrecognized receipt shape is not a positive success signal."""
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.stores.sql_store import SQLStore

        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "test-user")
        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            billing = MagicMock()
            builder.add_edge.return_value = {"stores": {"docs": "ok"}}
            mock_ctx.return_value = {
                "builder": builder, "rebac": MagicMock(),
                "impact": MagicMock(), "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": billing, "sql": sql,
            }
            dispatch_tool("ontology_add_edge", {
                "from_space": "subject", "from_id": "u1",
                "relation": "owns",
                "to_space": "resource", "to_id": "doc1",
            })
            billing.on_edge_write.assert_not_called()

    def test_ontology_add_edge_billing_persist_failure_is_logged_but_write_still_succeeds(self, caplog):
        """#105: a failed billing emit() must not vanish silently and must not
        fail the (already-succeeded) edge write — this pins the observability
        fix made alongside #66's wiring: the handler now inspects
        on_edge_write's returned {"ok": ...} dict instead of discarding it."""
        import logging

        from opencrab.mcp.tools import dispatch_tool
        from opencrab.stores.sql_store import SQLStore

        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "test-user")
        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            billing = MagicMock()
            builder.add_edge.return_value = {"relation": "owns", "stores": {"graph": "ok"}}
            billing.on_edge_write.return_value = {"ok": False, "error": "database is locked"}
            mock_ctx.return_value = {
                "builder": builder, "rebac": MagicMock(),
                "impact": MagicMock(), "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": billing, "sql": sql,
            }
            with caplog.at_level(logging.WARNING):
                result = dispatch_tool("ontology_add_edge", {
                    "from_space": "subject", "from_id": "u1",
                    "relation": "owns",
                    "to_space": "resource", "to_id": "doc1",
                })
        assert result["relation"] == "owns"  # write itself still succeeded
        assert any("on_edge_write" in rec.message and "database is locked" in rec.message
                    for rec in caplog.records)

    def test_ontology_add_edge_failure_does_not_bill(self):
        """A grammar-invalid edge must not emit a billing event — mirrors
        ontology_add_node's on_node_write, which only fires after a
        successful builder.add_edge call."""
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.stores.sql_store import SQLStore

        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "test-user")
        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            billing = MagicMock()
            builder.add_edge.side_effect = ValueError("Relation 'mentions' is not valid")
            mock_ctx.return_value = {
                "builder": builder, "rebac": MagicMock(),
                "impact": MagicMock(), "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": billing, "sql": sql,
            }
            dispatch_tool("ontology_add_edge", {
                "from_space": "subject", "from_id": "u1",
                "relation": "mentions",
                "to_space": "resource", "to_id": "doc1",
            })
            billing.on_edge_write.assert_not_called()

    def test_ontology_add_edge_graph_store_failure_does_not_bill(self):
        """#66/#105 review: builder.add_edge() doesn't raise for a per-store
        failure — a missing endpoint or a down graph store comes back as a
        status STRING inside result["stores"]["graph"] (builder.py's module
        docstring), not an exception. The earlier failure-does-not-bill test
        only covered the raised-exception branch; this pins the (more
        common) silent-failure branch that codex's adversarial review
        flagged as still billing a write that never landed."""
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.stores.sql_store import SQLStore

        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "test-user")
        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            billing = MagicMock()
            builder.add_edge.return_value = {
                "relation": "owns",
                "stores": {"graph": "no match (missing node: resource/doc1)"},
            }
            mock_ctx.return_value = {
                "builder": builder, "rebac": MagicMock(),
                "impact": MagicMock(), "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": billing, "sql": sql,
            }
            result = dispatch_tool("ontology_add_edge", {
                "from_space": "subject", "from_id": "u1",
                "relation": "owns",
                "to_space": "resource", "to_id": "doc1",
            })
            # #925: the receipt fields stay and a top-level error marks the failure.
            assert result["relation"] == "owns"
            assert result["stores"] == {"graph": "no match (missing node: resource/doc1)"}
            assert "did not confirm" in result["error"]
            billing.on_edge_write.assert_not_called()

    def test_ontology_add_edge_optional_store_failure_still_bills(self):
        """Graph write succeeded; only an optional store (docs) failed. The
        edge exists and is queryable, so this must still bill — matching
        pack_create's own graph-is-system-of-record split."""
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.stores.sql_store import SQLStore
        from tests._pack_fixtures import ensure_test_user

        sql = SQLStore("sqlite:///:memory:")
        ensure_test_user(sql, "test-user")
        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            billing = MagicMock()
            builder.add_edge.return_value = {
                "relation": "owns",
                "stores": {"graph": "ok", "docs": "error: mongo down"},
            }
            mock_ctx.return_value = {
                "builder": builder, "rebac": MagicMock(),
                "impact": MagicMock(), "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": billing, "sql": sql,
            }
            dispatch_tool("ontology_add_edge", {
                "from_space": "subject", "from_id": "u1",
                "relation": "owns",
                "to_space": "resource", "to_id": "doc1",
            })
            billing.on_edge_write.assert_called_once_with("default", "test-user", "owns")

    def test_ontology_add_edge_invalid_relation(self):
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.stores.sql_store import SQLStore
        from tests._pack_fixtures import ensure_test_user

        sql = SQLStore("sqlite:///:memory:")
        ensure_test_user(sql, "test-user")
        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            builder.add_edge.side_effect = ValueError("Relation 'mentions' is not valid")
            mock_ctx.return_value = {
                "builder": builder, "rebac": MagicMock(),
                "impact": MagicMock(), "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": MagicMock(), "sql": sql,
            }
            result = dispatch_tool("ontology_add_edge", {
                "from_space": "subject", "from_id": "u1",
                "relation": "mentions",
                "to_space": "resource", "to_id": "doc1",
            })
            assert "error" in result
            assert result.get("valid") is False

    def test_ontology_query_returns_results(self):
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.ontology.query import QueryResult
        from opencrab.stores.sql_store import SQLStore

        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            from opencrab.ontology.query import QueryOutcome

            mock_result = QueryResult(
                source="vector", node_id="n1", score=0.9, text="Test text", metadata={}
            )
            hybrid = MagicMock()
            # #51: query() returns QueryOutcome(results, warnings), not a bare list.
            hybrid.query.return_value = QueryOutcome(results=[mock_result], warnings=[])
            # #147: ontology_query derives its read scope from ctx["sql"] via
            # current_principal() -- must be a real SQLStore, not a mock.
            # hybrid/impact are mocked here, so no pack needs to be registered:
            # the effective_pack_ids value that flows through them is opaque
            # to a MagicMock and does not affect the fixed return_value above.
            mock_ctx.return_value = {
                "builder": MagicMock(), "rebac": MagicMock(),
                "impact": MagicMock(), "hybrid": hybrid, "mongo": MagicMock(),
                "billing": MagicMock(), "sql": SQLStore("sqlite:///:memory:"),
            }
            result = dispatch_tool("ontology_query", {"question": "What is a lever?"})
            assert "results" in result
            assert result["total"] == 1
            assert result["results"][0]["node_id"] == "n1"

    def test_ontology_impact_returns_analysis(self):
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.ontology.impact import ImpactResult
        from opencrab.stores.sql_store import SQLStore

        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            mock_impact = ImpactResult(
                node_id="n1", change_type="update", space="concept", node_type="Concept",
                triggered=[{"id": "I1", "name": "Data impact"}],
                summary="Test summary",
            )
            impact_engine = MagicMock()
            impact_engine.analyse.return_value = mock_impact
            # #147: ontology_impact derives pack_ids from ctx["sql"]'s read
            # scope before calling impact_engine.analyse -- needs a real
            # SQLStore. impact_engine itself is mocked so no pack registration
            # is needed (the pack_ids value passed through is opaque to it).
            mock_ctx.return_value = {
                "builder": MagicMock(), "rebac": MagicMock(),
                "impact": impact_engine, "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": MagicMock(), "sql": SQLStore("sqlite:///:memory:"),
            }
            result = dispatch_tool("ontology_impact", {"node_id": "n1", "change_type": "update"})
            assert result["node_id"] == "n1"
            assert len(result["triggered_impacts"]) == 1

    def test_ontology_rebac_check_not_exposed_via_mcp(self):
        """ontology_rebac_check는 MCP 비노출 — 휴면 코드로 삭제됨(git history 보존)."""
        from opencrab.mcp.tools import dispatch_tool

        with pytest.raises(KeyError, match="Unknown tool"):
            dispatch_tool("ontology_rebac_check", {
                "subject_id": "u1", "permission": "view", "resource_id": "doc1"
            })

    def test_ontology_lever_simulate(self):
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.stores.sql_store import SQLStore

        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            impact_engine = MagicMock()
            impact_engine.lever_simulate.return_value = {
                "lever_id": "lev1", "direction": "raises", "magnitude": 0.8,
                "predicted_outcome_changes": [], "confidence": 0.86,
            }
            # #147: same read-scope derivation as ontology_impact above.
            mock_ctx.return_value = {
                "builder": MagicMock(), "rebac": MagicMock(),
                "impact": impact_engine, "hybrid": MagicMock(), "mongo": MagicMock(),
                "billing": MagicMock(), "sql": SQLStore("sqlite:///:memory:"),
            }
            result = dispatch_tool("ontology_lever_simulate", {
                "lever_id": "lev1", "direction": "raises", "magnitude": 0.8
            })
            assert result["lever_id"] == "lev1"
            assert result["confidence"] == 0.86

    def test_ontology_ingest_not_exposed_via_mcp(self):
        """ontology_ingest is no longer dispatched via MCP (pack_ingest로 일원화).
        Dormant code was deleted outright (git history preserves it)."""
        from opencrab.mcp.tools import dispatch_tool

        with pytest.raises(KeyError, match="Unknown tool"):
            dispatch_tool("ontology_ingest", {"text": "t", "source_id": "s"})

    def test_ontology_extract_not_exposed_via_mcp(self):
        """ontology_extract is no longer dispatched via MCP.
        Dormant code was deleted outright (git history preserves it)."""
        from opencrab.mcp.tools import dispatch_tool

        with pytest.raises(KeyError, match="Unknown tool"):
            dispatch_tool("ontology_extract", {"text": "t", "source_id": "s"})

    def test_pack_ingest_text_creates_evidence_node(self):
        """pack_ingest with text materialises an evidence/TextUnit node via builder.add_node."""
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.pack.ownership import create_pack as _register_pack
        from opencrab.stores.sql_store import SQLStore

        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "test-user")
        _register_pack(sql, "test-user", "test-pack")

        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            builder = MagicMock()
            hybrid = MagicMock()
            hybrid.invalidate_bm25_cache = MagicMock()
            mongo = MagicMock()
            mongo.available = False
            graph = MagicMock()
            graph.available = True
            # #146 P1(a): identity-ownership probes -- see _base_ctx's
            # comment in tests/test_tools_handlers_direct.py for why these
            # must be explicit ("no conflicting store" is this suite's
            # original implicit assumption). mongo.available is False above
            # so its own probe is already skipped; only graph needs it here.
            graph.get_node.return_value = None
            graph.get_node_by_id.return_value = None
            # #148: the by-id axis (write_gate._check_by_id_axis) calls
            # get_nodes_by_id, the plural, ALL-rows counterpart to
            # get_node_by_id above -- consistent with it: no row for this
            # id.
            graph.get_nodes_by_id.return_value = []
            mock_ctx.return_value = {
                "neo4j": graph,
                "sql": sql,
                "builder": builder,
                "hybrid": hybrid,
                "mongo": mongo,
                "rebac": MagicMock(),
                "impact": MagicMock(),
                "billing": MagicMock(),
            }

            result = dispatch_tool("pack_ingest", {
                "pack_id": "test-pack",
                "text": "대화 중 발생한 인사이트.",
                "title": "conv-2026-05-31",
            })

            assert result["status"] == "ok"
            assert result["evidence_node"] is not None
            assert result["added_nodes"] == 1

            # builder.add_node must have been called with evidence/TextUnit
            call_kwargs = builder.add_node.call_args
            assert call_kwargs is not None
            args = call_kwargs[1] if call_kwargs[1] else {}
            if not args:
                args = {
                    "space": call_kwargs[0][0],
                    "node_type": call_kwargs[0][1],
                    "node_id": call_kwargs[0][2],
                }
            assert builder.add_node.call_args.kwargs.get("space") == "evidence" or \
                   builder.add_node.call_args[0][0] == "evidence"
            assert builder.add_node.call_args.kwargs.get("node_type") == "TextUnit" or \
                   builder.add_node.call_args[0][1] == "TextUnit"

            # hybrid.ingest must NOT have been called (text_as_node=True skips vector-only path)
            hybrid.ingest.assert_not_called()

    def test_pack_ingest_text_as_node_false_legacy(self, tmp_path):
        """pack_ingest with text_as_node=False uses the legacy vector+doc path.

        #74: this legacy path now also runs write_source's graph leg
        (materialising an evidence/TextUnit node), so "neo4j" must be a REAL,
        available local graph store here, not a MagicMock. A MagicMock's
        ``get_node``/``get_nodes_by_id`` answer with an unconfigured
        MagicMock rather than None/[], which write_gate's identity probe
        reads as "cannot verify" and fails the whole call closed with a
        ValueError before anything is written -- that used to make this
        test's ``status`` come back "partial" once #74 landed. And even
        once stubbed to answer None/[], a MagicMock's ``upsert_node`` would
        still fake an "ok" graph write with no real store behind it -- the
        exact class of false-positive #74 exists to close.

        The old ``builder.add_node.assert_not_called()`` assertion is
        retired: it checked ``ctx["builder"]`` (this test's own outer
        MagicMock), but write_source's graph leg builds its OWN
        ``OntologyBuilder(graph, docs, sql, vec=vector)`` internally
        (opencrab/pack/source_writer.py's ``_graph_leg``) -- ``ctx["builder"]``
        was never going to be called either way, so the assertion was inert
        and would keep passing even if the legacy branch silently stopped
        writing a node at all. In its place: read the real graph store to
        confirm the legacy branch DOES now materialise the TextUnit node
        (#74's whole point), while still confirming hybrid.ingest (the
        vector leg) ran, exactly as before.
        """
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.pack.ownership import create_pack as _register_pack
        from opencrab.stores.local_graph_store import LocalGraphStore
        from opencrab.stores.sql_store import SQLStore

        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "test-user")
        _register_pack(sql, "test-user", "test-pack")

        graph = LocalGraphStore(db_path=str(tmp_path / "graph.db"))
        try:
            with patch("opencrab.mcp.tools._get_context") as mock_ctx:
                builder = MagicMock()
                hybrid = MagicMock()
                hybrid.ingest.return_value = {"stores": {"chromadb": "ok"}}
                hybrid.invalidate_bm25_cache = MagicMock()
                mongo = MagicMock()
                mongo.available = False
                # #148: the legacy text path now runs write_source's identity
                # guard, which probes vector.get_by_id(source_id) -- an
                # unconfigured MagicMock would answer with another MagicMock
                # (not None), which is unrecognised and fails closed
                # ("cannot verify"). Explicit None means the slot is empty.
                chroma = MagicMock()
                chroma.available = True
                chroma.get_by_id.return_value = None
                mock_ctx.return_value = {
                    "neo4j": graph,
                    "sql": sql,
                    "builder": builder,
                    "hybrid": hybrid,
                    "mongo": mongo,
                    "chroma": chroma,
                    "rebac": MagicMock(),
                    "impact": MagicMock(),
                    "billing": MagicMock(),
                }

                result = dispatch_tool("pack_ingest", {
                    "pack_id": "test-pack",
                    "text": "레거시 벡터 경로 테스트.",
                    "text_as_node": False,
                })
            # #74: the legacy branch now reports a real evidence_node once the
            # graph leg lands cleanly (see pack.py's _ingest_into_pack), so
            # this is no longer None -- it is the auto-generated source_id.
            assert result["status"] == "ok"
            assert result["evidence_node"] is not None
            node = graph.get_node("TextUnit", result["evidence_node"])
            assert node is not None, "legacy path must materialise the evidence/TextUnit node (#74)"
            assert node["text"] == "레거시 벡터 경로 테스트."
            assert node["pack_id"] == "test-pack"
            # legacy path: hybrid.ingest (the vector leg) still ran once
            hybrid.ingest.assert_called_once()
        finally:
            graph.close()


    def test_ontology_get_node_found(self):
        """ontology_get_node returns found=True when graph store returns a node."""
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.stores.sql_store import SQLStore

        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            graph = MagicMock()
            # #147: ontology_get_node now calls get_node_by_id_scoped(node_id,
            # sorted(scope)), not get_node_by_id. graph is a MagicMock, so the
            # scope value passed through is opaque to it -- no pack needs to
            # be registered for this fixed return_value to come back.
            graph.get_node_by_id_scoped.return_value = {
                "node_id": "dataset:test", "node_type": "Dataset",
                "space": "resource", "pack_id": "test",
            }
            mock_ctx.return_value = {
                "neo4j": graph, "builder": MagicMock(), "hybrid": MagicMock(),
                "mongo": MagicMock(), "rebac": MagicMock(),
                "impact": MagicMock(), "billing": MagicMock(),
                "sql": SQLStore("sqlite:///:memory:"),
            }
            result = dispatch_tool("ontology_get_node", {"node_id": "dataset:test"})
            assert result["found"] is True
            assert result["node_id"] == "dataset:test"
            assert "node" in result
            # #55: "properties" is a new field alongside the pre-existing
            # "node" key (added, not a replacement -- "node" stays for
            # backward compat), and both point at the SAME object.
            assert result["properties"] is result["node"]
            assert result["node_type"] == "Dataset"
            assert result["space"] == "resource"

    def test_ontology_get_node_not_found(self):
        """ontology_get_node returns found=False when node does not exist."""
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.stores.sql_store import SQLStore

        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            graph = MagicMock()
            graph.get_node_by_id_scoped.return_value = None
            mock_ctx.return_value = {
                "neo4j": graph, "builder": MagicMock(), "hybrid": MagicMock(),
                "mongo": MagicMock(), "rebac": MagicMock(),
                "impact": MagicMock(), "billing": MagicMock(),
                "sql": SQLStore("sqlite:///:memory:"),
            }
            result = dispatch_tool("ontology_get_node", {"node_id": "nonexistent"})
            assert result["found"] is False

    def test_ontology_list_nodes_pack_filter(self):
        """ontology_list_nodes filters by pack_id via the graph store."""
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.pack.ownership import create_pack
        from opencrab.stores.sql_store import SQLStore

        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            # #147: pack_id 있을 때는 graph.export_nodes_scoped(effective, ...)
            # 경로 사용 -- effective 는 narrow(read_scope(sql, principal), [pack_id])
            # 로 실제 계산되므로, "pack-a" 가 test-user 소유로 등록돼 있어야
            # narrow() 가 그 값을 살려 보낸다 (limit-before-filter 버그 회피용
            # 인덱스 쿼리, issue #54: space 도 서버 쪽에서 함께 걸린다 -- 아래
            # assert_called_once_with 의 space=None 이 그 계약을 검증한다).
            # total 은 별도로 count_exported_nodes_scoped 에서 온다.
            sql = SQLStore("sqlite:///:memory:")
            from tests._pack_fixtures import ensure_test_user
            ensure_test_user(sql, "test-user")
            create_pack(sql, "test-user", "pack-a")
            graph = MagicMock()
            graph.count_exported_nodes_scoped.return_value = 2
            graph.export_nodes_scoped.return_value = [
                {"props": {"node_id": "n1", "pack_id": "pack-a", "space": "evidence"}, "labels": ["TextUnit"]},
                {"props": {"node_id": "n3", "pack_id": "pack-a", "space": "concept"}, "labels": ["Entity"]},
            ]
            mongo = MagicMock()
            mock_ctx.return_value = {
                "neo4j": graph, "mongo": mongo, "builder": MagicMock(),
                "hybrid": MagicMock(), "rebac": MagicMock(),
                "impact": MagicMock(), "billing": MagicMock(), "sql": sql,
            }
            result = dispatch_tool("ontology_list_nodes", {"pack_id": "pack-a"})
            assert result["total"] == 2
            assert result["pack_id_filter"] == "pack-a"
            graph.export_nodes_scoped.assert_called_once_with(["pack-a"], limit=100, space=None)
            graph.count_exported_nodes_scoped.assert_called_once_with(["pack-a"], space=None)
            mongo.list_nodes.assert_not_called()  # doc store는 pack_id 있을 때 사용 안 함

    def test_ontology_list_nodes_pack_and_space_filter_pushes_space_kwarg(self):
        """issue #54 contract: when both pack_id and space are given,
        ontology_list_nodes MUST forward space= to export_nodes_scoped (and to
        count_exported_nodes_scoped) so the backend can push it into its native
        query ahead of limit — a regression that silently drops the kwarg
        (e.g. reverting to a Python-only post-filter) is caught here via
        assert_called_once_with, not just by the return value."""
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.pack.ownership import create_pack
        from opencrab.stores.sql_store import SQLStore

        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            sql = SQLStore("sqlite:///:memory:")
            from tests._pack_fixtures import ensure_test_user
            ensure_test_user(sql, "test-user")
            create_pack(sql, "test-user", "pack-a")
            graph = MagicMock()
            graph.count_exported_nodes_scoped.return_value = 1
            # Mock stands in for a backend that already pushed the space
            # filter server-side -- only matching rows come back.
            graph.export_nodes_scoped.return_value = [
                {"props": {"node_id": "n3", "pack_id": "pack-a", "space": "concept"}, "labels": ["Entity"]},
            ]
            mongo = MagicMock()
            mock_ctx.return_value = {
                "neo4j": graph, "mongo": mongo, "builder": MagicMock(),
                "hybrid": MagicMock(), "rebac": MagicMock(),
                "impact": MagicMock(), "billing": MagicMock(), "sql": sql,
            }
            result = dispatch_tool(
                "ontology_list_nodes", {"pack_id": "pack-a", "space": "concept", "limit": 10}
            )
            assert result["total"] == 1
            assert result["nodes"][0]["space"] == "concept"
            graph.export_nodes_scoped.assert_called_once_with(["pack-a"], limit=10, space="concept")
            graph.count_exported_nodes_scoped.assert_called_once_with(["pack-a"], space="concept")

    def test_ontology_list_nodes_total_not_capped_by_limit(self):
        """issue #54's actual complaint: `total` must report the TRUE match
        count even when it is larger than `limit` (i.e. more rows match than
        the page returned). Before this fix, total was len(nodes) -- capped
        at whatever page export_nodes_scoped(limit=...) returned, so this
        exact case (3000 real matches, only 10 returned) silently reported
        total=10 instead of 3000."""
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.pack.ownership import create_pack
        from opencrab.stores.sql_store import SQLStore

        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            sql = SQLStore("sqlite:///:memory:")
            from tests._pack_fixtures import ensure_test_user
            ensure_test_user(sql, "test-user")
            create_pack(sql, "test-user", "pack-a")
            graph = MagicMock()
            # count_exported_nodes_scoped (no LIMIT) sees the true total;
            # export_nodes_scoped (LIMIT 10) returns only a page of it -- the
            # two are intentionally different sizes here to prove `total` is
            # NOT derived from `nodes`.
            graph.count_exported_nodes_scoped.return_value = 3000
            graph.export_nodes_scoped.return_value = [
                {"props": {"node_id": f"n{i}", "pack_id": "pack-a", "space": "concept"}, "labels": ["Entity"]}
                for i in range(10)
            ]
            mock_ctx.return_value = {
                "neo4j": graph, "mongo": MagicMock(), "builder": MagicMock(),
                "hybrid": MagicMock(), "rebac": MagicMock(),
                "impact": MagicMock(), "billing": MagicMock(), "sql": sql,
            }
            result = dispatch_tool(
                "ontology_list_nodes", {"pack_id": "pack-a", "space": "concept", "limit": 10}
            )
            assert result["total"] == 3000
            assert len(result["nodes"]) == 10

    def test_ontology_list_edges_local_backend(self):
        """ontology_list_edges uses export_edges_scoped on Local/Kuzu backends."""
        from opencrab.mcp.tools import dispatch_tool
        from opencrab.pack.ownership import create_pack
        from opencrab.stores.sql_store import SQLStore

        with patch("opencrab.mcp.tools._get_context") as mock_ctx:
            sql = SQLStore("sqlite:///:memory:")
            from tests._pack_fixtures import ensure_test_user
            ensure_test_user(sql, "test-user")
            create_pack(sql, "test-user", "test-pack")
            graph = MagicMock()
            graph.export_edges_scoped.return_value = [
                {"from_id": "n1", "relation": "related_to", "to_id": "n2"},
            ]
            mock_ctx.return_value = {
                "neo4j": graph, "mongo": MagicMock(), "builder": MagicMock(),
                "hybrid": MagicMock(), "rebac": MagicMock(),
                "impact": MagicMock(), "billing": MagicMock(), "sql": sql,
            }
            result = dispatch_tool("ontology_list_edges", {"pack_id": "test-pack"})
            assert result["total"] == 1
            assert result["pack_id_filter"] == "test-pack"
            graph.export_edges_scoped.assert_called_once_with(["test-pack"], limit=200)


# ---------------------------------------------------------------------------
# MCP Server protocol tests
# ---------------------------------------------------------------------------


class TestMCPServer:
    @pytest.fixture
    def server(self):
        from opencrab.mcp.server import MCPServer

        with patch("opencrab.mcp.server.get_settings") as mock_cfg:
            mock_cfg.return_value = MagicMock(
                mcp_server_name="opencrab-test",
                mcp_server_version="0.0.1",
            )
            return MCPServer()

    def test_handle_parse_error(self, server):
        response = server._handle_raw("not json {{{")
        assert response["error"]["code"] == -32700  # PARSE_ERROR

    def test_handle_missing_method(self, server):
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "params": {}})
        response = server._handle_raw(request)
        assert response["error"]["code"] == -32600  # INVALID_REQUEST

    def test_handle_unknown_method(self, server):
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "unknown/method"})
        response = server._handle_raw(request)
        assert response["error"]["code"] == -32601  # METHOD_NOT_FOUND

    def test_handle_initialize(self, server):
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        response = server._handle_raw(request)
        assert response["id"] == 1
        result = response["result"]
        assert "protocolVersion" in result
        assert "serverInfo" in result
        assert result["serverInfo"]["name"] == "opencrab-test"
        assert "capabilities" in result
        assert "tools" in result["capabilities"]

    def test_handle_tools_list(self, server):
        request = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        response = server._handle_raw(request)
        assert response["id"] == 2
        assert "tools" in response["result"]
        tools = response["result"]["tools"]
        assert len(tools) == 23  # 위 18개 + #135 tool_search + #407 pack_diagnose_residue + #516 ontology_get_source_range + #840 ontology_versions + #848 ontology_record_versions
        range_tool = next(t for t in tools if t["name"] == "ontology_get_source_range")
        assert range_tool["inputSchema"]["required"] == [
            "source_locator", "offset_bytes", "length_bytes",
        ]

    @pytest.mark.parametrize("modern", [False, True])
    def test_query_invalid_limit_error_envelope(self, server, modern):
        from opencrab.mcp import tools

        params = {"name": "ontology_query", "arguments": {"question": "q", "limit": 0}}
        with patch.object(tools, "_get_context") as context:
            result = server._modern_tools_call(params) if modern else server._handle_tools_call(params)
        assert json.loads(result["content"][0]["text"]) == {
            "error": "limit must be an integer >= 1"
        }
        assert result["isError"] is True  # #694: both eras mark the error dict
        context.assert_not_called()

    def test_handle_tools_call_manifest(self, server):
        request = json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "ontology_manifest",
                "arguments": {},
            },
        })
        response = server._handle_raw(request)
        assert response["id"] == 3
        assert "content" in response["result"]
        content = response["result"]["content"]
        assert len(content) == 1
        assert content[0]["type"] == "text"

        # The text should be valid JSON containing the grammar
        grammar = json.loads(content[0]["text"])
        assert "spaces" in grammar
        assert "meta_edges" in grammar

    def test_handle_tools_call_missing_name(self, server):
        request = json.dumps({
            "jsonrpc": "2.0", "id": 4,
            "method": "tools/call",
            "params": {"arguments": {}},
        })
        response = server._handle_raw(request)
        # Missing name → invalid params or internal error
        assert "error" in response

    def test_handle_tools_call_unknown_tool(self, server):
        request = json.dumps({
            "jsonrpc": "2.0", "id": 5,
            "method": "tools/call",
            "params": {"name": "unknown_tool", "arguments": {}},
        })
        response = server._handle_raw(request)
        # Should return method not found
        assert "error" in response

    def test_handle_ping(self, server):
        request = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"})
        response = server._handle_raw(request)
        assert response["result"]["status"] == "ok"

    def test_empty_line_returns_none(self, server):
        result = server._handle_raw("")
        assert result is None

    def test_response_id_matches_request(self, server):
        for req_id in [1, 42, "abc", None]:
            request = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": "unknown"})
            response = server._handle_raw(request)
            assert response["id"] == req_id


# ---------------------------------------------------------------------------
# OntologyBuilder unit tests (with SQLite)
# ---------------------------------------------------------------------------


class TestOntologyBuilder:
    @pytest.fixture
    def sql(self):
        from opencrab.stores.sql_store import SQLStore

        return SQLStore("sqlite:///:memory:")

    @pytest.fixture
    def builder(self, fast_mongo_timeout, sql):
        # fast_mongo_timeout (tests/conftest.py) 는 이 fixture 재구성 시마다
        # MongoStore가 실제로 5s씩 기다리던 연결 실패를 ~100ms로 단축한다
        # (Neo4jStore는 DNS 실패로 이미 빠름, 병목이 아니었음).
        from opencrab.ontology.builder import OntologyBuilder
        from opencrab.stores.mongo_store import MongoStore
        from opencrab.stores.neo4j_store import Neo4jStore

        neo4j = Neo4jStore("bolt://invalid:7687", "neo4j", "pw")
        mongo = MongoStore("mongodb://invalid:27017", "db")
        return OntologyBuilder(neo4j, mongo, sql)

    @pytest.fixture
    def pack_id(self, sql):
        # #148: add_node/add_edge now call current_principal() and
        # authorize(sql, principal, pack_id) internally -- the pack must be
        # registered and owned by the module's bound principal ("test-user",
        # see the module-level bind_test_principal usefixtures mark) before
        # any write reaches grammar validation.
        from opencrab.pack.ownership import create_pack
        from tests._pack_fixtures import ensure_test_user

        ensure_test_user(sql, "test-user")
        return create_pack(sql, "test-user", "builder-test-pack")

    def test_add_node_valid(self, builder, pack_id):
        result = builder.add_node("subject", "User", "u1", {
            "name": "Alice", "email": "alice@example.com", "role": "admin"
        }, pack_id=pack_id)
        assert result["node_id"] == "u1"
        assert result["space"] == "subject"
        assert result["node_type"] == "User"
        assert "stores" in result
        # #148 point 6: neo4j (the graph store, system of record) is
        # unavailable, so the builder now refuses the whole fan-out instead
        # of still writing the SQL registry -- a doc/sql row with no graph
        # node would be invisible to every pack-scoped read.
        assert result["stores"] == {
            "graph": "unavailable",
            "docs": "skipped (graph unavailable)",
            "sql": "skipped (graph unavailable)",
            "vector": "skipped (graph unavailable)",
            "audit": "skipped (graph unavailable)",
        }

    def test_add_node_invalid_space(self, builder, pack_id):
        with pytest.raises(ValueError, match="badspace"):
            builder.add_node("badspace", "User", "u1", pack_id=pack_id)

    def test_add_node_invalid_type(self, builder, pack_id):
        with pytest.raises(ValueError, match="Document"):
            builder.add_node("subject", "Document", "u1", pack_id=pack_id)

    def test_add_edge_valid(self, builder, pack_id):
        builder.add_node(
            "subject", "User", "u1", {"name": "Alice", "email": "a@ex.com", "role": "admin"},
            pack_id=pack_id,
        )
        builder.add_node("resource", "Project", "p1", {"name": "Project X"}, pack_id=pack_id)
        result = builder.add_edge("subject", "u1", "owns", "resource", "p1", pack_id=pack_id)
        assert result["relation"] == "owns"
        # #148 point 6: same graph-unavailable refusal as add_node above --
        # the edge fan-out never reaches the SQL registry either.
        assert result["stores"] == {
            "graph": "unavailable",
            "docs": "skipped (graph unavailable)",
            "sql": "skipped (graph unavailable)",
        }

    def test_add_edge_invalid_relation(self, builder, pack_id):
        with pytest.raises(ValueError):
            builder.add_edge("subject", "u1", "mentions", "resource", "p1", pack_id=pack_id)

    def test_add_edge_invalid_space_pair(self, builder, pack_id):
        with pytest.raises(ValueError):
            builder.add_edge("outcome", "o1", "owns", "subject", "u1", pack_id=pack_id)


# ---------------------------------------------------------------------------
# ReBACEngine unit tests (with SQLite)
# ---------------------------------------------------------------------------


class TestReBACEngine:
    @pytest.fixture
    def engine(self):
        from opencrab.ontology.rebac import ReBACEngine
        from opencrab.stores.neo4j_store import Neo4jStore
        from opencrab.stores.sql_store import SQLStore

        neo4j = Neo4jStore("bolt://invalid:7687", "neo4j", "pw")
        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "test-user")
        return ReBACEngine(neo4j, sql)

    def test_check_denied_when_no_policy_no_graph(self, engine):
        decision = engine.check("u1", "view", "doc1")
        assert decision.granted is False
        assert "Default deny" in decision.reason

    def test_explicit_grant(self, engine):
        engine.grant("u1", "view", "doc1")
        decision = engine.check("u1", "view", "doc1")
        assert decision.granted is True

    def test_explicit_deny(self, engine):
        engine.grant("u1", "edit", "doc2")
        engine.deny("u1", "edit", "doc2")
        decision = engine.check("u1", "edit", "doc2")
        assert decision.granted is False
        assert "DENY" in decision.reason

    def test_invalid_permission_returns_deny(self, engine):
        decision = engine.check("u1", "delete", "doc1")
        assert decision.granted is False
        # The reason should contain either "Invalid permission" or "Unknown permission"
        assert "permission" in decision.reason.lower()

    def test_list_policies(self, engine):
        engine.grant("u2", "view", "r1")
        engine.grant("u2", "edit", "r2")
        policies = engine.list_subject_policies("u2")
        assert len(policies) == 2

    def test_list_policies_raises_when_sql_store_is_unavailable(self, engine):
        engine._sql._available = False

        with pytest.raises(RuntimeError, match="SQL policy store is unavailable"):
            engine.list_subject_policies("u2")

    def test_list_policies_preserves_a_genuine_empty_result(self, engine):
        assert engine.list_subject_policies("no-policies") == []


# ---------------------------------------------------------------------------
# ImpactEngine unit tests (with SQLite, no Neo4j)
# ---------------------------------------------------------------------------


class TestImpactEngine:
    @pytest.fixture
    def engine(self):
        from opencrab.ontology.impact import ImpactEngine
        from opencrab.stores.neo4j_store import Neo4jStore
        from opencrab.stores.sql_store import SQLStore

        neo4j = Neo4jStore("bolt://invalid:7687", "neo4j", "pw")
        sql = SQLStore("sqlite:///:memory:")
        from tests._pack_fixtures import ensure_test_user
        ensure_test_user(sql, "test-user")
        return ImpactEngine(neo4j, sql)

    # #147: pack_ids is now a required keyword-only argument on both
    # analyse() and lever_simulate(). Every test in this class builds its
    # ImpactEngine on a Neo4jStore pointed at "bolt://invalid:7687"
    # (self._neo4j.available is False), so the pack-scoped branches inside
    # analyse()/lever_simulate() (anchor lookup, neighbour traversal) never
    # execute -- pack_ids=[] is passed for call-shape only and does not
    # change any of these tests' observed behaviour.
    def test_analyse_returns_impact_result(self, engine):
        from opencrab.ontology.impact import ImpactResult

        result = engine.analyse("n1", "update", pack_ids=[])
        assert isinstance(result, ImpactResult)
        assert result.node_id == "n1"
        assert result.change_type == "update"
        assert len(result.triggered) > 0

    def test_analyse_always_triggers_i1(self, engine):
        result = engine.analyse("n2", "create", pack_ids=[])
        triggered_ids = {t["id"] for t in result.triggered}
        assert "I1" in triggered_ids

    def test_analyse_delete_triggers_multiple(self, engine):
        result = engine.analyse("n3", "delete", pack_ids=[])
        triggered_ids = {t["id"] for t in result.triggered}
        # Delete should trigger data, relation, and logic impacts
        assert len(triggered_ids) >= 3

    def test_analyse_persists_to_sql(self, engine):

        engine.analyse("n4", "update", pack_ids=[])
        records = engine._sql.get_impacts("n4")
        assert len(records) >= 1

    def test_lever_simulate_invalid_direction(self, engine):
        with pytest.raises(ValueError, match="invalid_dir"):
            engine.lever_simulate("lev1", "invalid_dir", 0.5, pack_ids=[])

    def test_lever_simulate_returns_dict(self, engine):
        result = engine.lever_simulate("lev1", "raises", 0.7, pack_ids=[])
        assert result["lever_id"] == "lev1"
        assert result["direction"] == "raises"
        assert result["magnitude"] == 0.7
        assert "confidence" in result
        assert result["confidence"] > 0
