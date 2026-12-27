"""
Snapshot contract test for the MCP tool surface (opencrab/mcp/tools/).

This pins the exact set of tool names AND their order in ``TOOLS`` as of the
R9 package-decomposition (Stage 7). It must stay green for the ENTIRE
G-agent migration that follows: as handlers move out of
``opencrab/mcp/tools/__init__.py`` into query.py / pack.py / schema.py /
graph.py / harness.py and get re-registered via ``_registry.tool(...)``,
this file proves TOOLS/dispatch_tool/UnknownToolError are unchanged from the
caller's point of view. It asserts against whatever ``opencrab.mcp.tools``
currently exports — legacy implementation today, registry-built tomorrow —
never against internals of either.
"""

from __future__ import annotations

import pytest

from opencrab.mcp.tools import TOOLS, UnknownToolError, dispatch_tool

# #145: dispatch_tool() now calls current_principal() for every tool (read or
# write); bind a fixed test principal for every test in this module (see
# conftest.py's bind_test_principal). #150 v3 changed this to matter for the
# unknown-tool tests too: dispatch_tool now resolves the principal BEFORE
# looking the name up (see _registry.dispatch_tool's docstring), so calling
# it with no principal bound at all raises LookupError, not UnknownToolError
# -- this module's bind_test_principal keeps that a non-issue here.
pytestmark = pytest.mark.usefixtures("bind_test_principal")

# Golden contract: exact tool names, in exact order, snapshotted from the
# pre-migration TOOLS list. Any G-agent commit that changes this list
# (renames, reorders, adds, or removes a tool) must fail this test loudly.
GOLDEN_TOOL_NAMES = [
    "ontology_manifest",
    "ontology_add_node",
    "ontology_add_edge",
    "ontology_query",
    "ontology_get_node",
    "ontology_list_nodes",
    "ontology_list_edges",
    "ontology_impact",
    "ontology_lever_simulate",
    "content_pack_list",
    "schema_pack_list",
    "schema_pack_install",
    "schema_pack_uninstall",
    "pack_create",
    "pack_ingest",
    "harness_promotion_apply",
    "pack_publish",
    "pack_fork",
    "tool_search",
    "pack_diagnose_residue",
    "ontology_get_source_range",
    "ontology_versions",
    "ontology_record_versions",
    "ontology_set_claim_status",
    "ontology_update_edge",
    "ontology_update_node",
]


class TestToolsSnapshot:
    def test_tool_names_and_order_match_golden_snapshot(self):
        assert [t["name"] for t in TOOLS] == GOLDEN_TOOL_NAMES

    def test_tool_count_matches_golden_snapshot(self):
        assert len(TOOLS) == len(GOLDEN_TOOL_NAMES)

    def test_no_duplicate_tool_names(self):
        names = [t["name"] for t in TOOLS]
        assert len(names) == len(set(names))


class TestToolSchemaShape:
    @pytest.mark.parametrize("name", GOLDEN_TOOL_NAMES)
    def test_each_tool_has_name_description_input_schema(self, name):
        entry = next(t for t in TOOLS if t["name"] == name)
        assert entry["name"] == name
        assert isinstance(entry.get("description"), str) and entry["description"]
        schema = entry.get("inputSchema")
        assert isinstance(schema, dict)
        assert schema.get("type") == "object"
        assert "properties" in schema
        assert "required" in schema
        assert isinstance(schema["required"], list)
        # Every required field must actually be declared in properties.
        for field in schema["required"]:
            assert field in schema["properties"], (
                f"{name}: required field {field!r} missing from properties"
            )


class TestInputSchemaMatchesHandlerSignature:
    """#627: ``dispatch_tool``은 인자 이름을 ``inputSchema``와 대조해 거른다.

    스키마와 도구 함수 시그니처가 어긋나면 두 결함 가운데 하나가 생긴다.
    스키마가 좁으면 함수가 받는 정상 호출을 검증이 거부한다. 스키마가 넓으면
    검증을 통과한 호출이 함수 바인딩에서 TypeError가 되어 ERROR와 Traceback으로
    돌아간다. 이 시험이 두 집합의 일치를 고정한다.
    """

    @pytest.mark.parametrize("name", GOLDEN_TOOL_NAMES)
    def test_properties_and_required_match_handler_parameters(self, name):
        import inspect

        from opencrab.mcp.tools._registry import _REGISTRY

        spec = _REGISTRY[name]
        schema = spec.schema["inputSchema"]
        params = list(inspect.signature(spec.fn).parameters.values())
        kinds = {p.kind for p in params}
        assert inspect.Parameter.VAR_KEYWORD not in kinds, name
        assert inspect.Parameter.VAR_POSITIONAL not in kinds, name
        assert inspect.Parameter.POSITIONAL_ONLY not in kinds, name
        assert set(schema["properties"]) == {p.name for p in params}, name
        assert set(schema["required"]) == {
            p.name for p in params if p.default is inspect.Parameter.empty
        }, name


class TestDispatchContract:
    def test_dispatch_known_tool_ontology_manifest(self):
        # ontology_manifest() takes no ctx/store dependencies — safe to call
        # directly, exercising the real dispatch path end-to-end.
        result = dispatch_tool("ontology_manifest", {})
        assert isinstance(result, dict)

    def test_dispatch_unknown_tool_raises_unknown_tool_error(self):
        with pytest.raises(UnknownToolError):
            dispatch_tool("this_tool_does_not_exist", {})

    def test_dispatch_unknown_tool_is_a_key_error(self):
        # UnknownToolError must stay a KeyError subclass so existing
        # `except KeyError` / `pytest.raises(KeyError)` call sites work.
        with pytest.raises(KeyError):
            dispatch_tool("this_tool_does_not_exist", {})

    def test_dispatch_unknown_tool_message_lists_available_tools(self):
        with pytest.raises(UnknownToolError) as exc_info:
            dispatch_tool("this_tool_does_not_exist", {})
        message = str(exc_info.value)
        assert "Unknown tool: 'this_tool_does_not_exist'" in message
        assert "Available:" in message
        for name in GOLDEN_TOOL_NAMES:
            assert name in message

    def test_dispatch_empty_arguments_on_no_arg_tool(self):
        # ontology_manifest and schema_pack_list take no required arguments;
        # dispatching with an empty arguments dict must not raise a
        # TypeError (missing-argument) or UnknownToolError.
        result = dispatch_tool("ontology_manifest", {})
        assert isinstance(result, dict)


class TestWriteLockCoverage:
    """Issue #65: WRITE_TOOLS used to be a hand-copied set in __init__.py that
    silently drifted from what handlers actually did — ontology_impact and
    ontology_lever_simulate wrote a row (until #1072) but were absent from the
    set, so dispatch_tool never locked around them.

    WRITE_TOOLS is now *derived* from each handler's `@tool(..., writes=True)`
    declaration (see opencrab/mcp/tools/_registry.py). These tests pin that
    invariant so a future write handler that forgets `writes=True` fails here
    instead of silently bypassing the cross-process write lock.
    """

    # NOTE on what "write" means here: this is a *needs write.lock* list, not a
    # *touches a store* list (see the `writes` field docstring in
    # _registry.py#tool for the full rule). ontology_query is deliberately
    # EXCLUDED even though it INSERTs into billing_events via
    # `ctx["billing"].on_query()` — NOT because that insert is idempotent
    # (issue #105: it isn't, each call mints a fresh event_id, so
    # UNIQUE(event_id) + INSERT OR IGNORE / ON CONFLICT DO NOTHING only
    # dedupes a literal double-send, never resurrects a failed insert), and
    # NOT because losing it under contention would be an acceptable trade
    # (protecting it IS the correctness goal #105 exists for). It's safe
    # because billing_events lives in its own SQLite file (`billing.db`,
    # local/kuzu mode — see opencrab.stores.factory.make_billing_sql_store),
    # so it structurally never contends with a write.lock'd writer's file
    # lock regardless of how long that writer runs — locking every query
    # would cost real latency on a high-frequency, read-shaped path for a
    # contention that doesn't happen. Decided in #65's review against #68
    # (E-4 lock ownership map).
    #
    # Yes, this is itself a hand-maintained list (codex's point in #65's
    # review) — its role is different from WRITE_TOOLS though: WRITE_TOOLS is
    # the derived *source of truth* dispatch_tool acts on (see
    # test_write_tools_is_derived_from_registry_writes_flag below); this list
    # is a reviewable regression pin that fails loudly if that source of truth
    # ever silently drifts (a tool's writes= flag changes without a human
    # reviewing whether it should have). Mirrors GOLDEN_TOOL_NAMES's role
    # above for the same reason.
    GOLDEN_WRITE_TOOL_NAMES = {
        "ontology_add_node",
        "ontology_add_edge",
        "schema_pack_install",
        "schema_pack_uninstall",
        "pack_create",
        "pack_ingest",
        "harness_promotion_apply",
        "pack_publish",
        "pack_fork",
        "ontology_record_versions",
        "ontology_set_claim_status",
        "ontology_update_edge",
        "ontology_update_node",
    }

    def test_write_tools_matches_golden_list(self):
        from opencrab.mcp.tools import WRITE_TOOLS

        assert WRITE_TOOLS == self.GOLDEN_WRITE_TOOL_NAMES

    def test_write_tools_is_derived_from_registry_writes_flag(self):
        """WRITE_TOOLS must equal {name for name, spec in _REGISTRY if spec.writes} —
        i.e. it is computed, not a second hand-maintained copy."""
        from opencrab.mcp.tools import WRITE_TOOLS
        from opencrab.mcp.tools._registry import _REGISTRY

        declared_writers = {name for name, spec in _REGISTRY.items() if spec.writes}
        assert WRITE_TOOLS == declared_writers

    def test_the_analysis_tools_are_read_tools(self):
        """#1072: they store nothing, so they must not wait for a writer."""
        from opencrab.mcp.tools._registry import _REGISTRY, AccessTier

        for name in ("ontology_impact", "ontology_lever_simulate"):
            assert (_REGISTRY[name].access, _REGISTRY[name].writes) == (AccessTier.READ, False)

    def test_dispatch_tool_holds_write_lock_iff_tool_declares_writes(self):
        """Behavioral: dispatch_tool must hold _write_lock while calling any
        handler registered with writes=True, and must NOT hold it otherwise.
        Uses throwaway probe tools (same pattern as
        TestRegistryDuplicateGuard) so this doesn't depend on any specific
        handler's store/context dependencies — it exercises dispatch_tool's
        actual locking behavior directly, which is what would catch a future
        write tool that forgets `writes=True`.
        """
        from unittest.mock import patch

        from opencrab.mcp.tools import dispatch_tool
        from opencrab.mcp.tools._registry import _REGISTRY, tool

        events: list[str] = []

        class _FakeLock:
            def __enter__(self):
                events.append("enter")

            def __exit__(self, *exc_info):
                events.append("exit")

        schema = {
            "description": "probe",
            "inputSchema": {"type": "object", "properties": {}, "required": []},
        }
        write_name = "__contract_test_write_probe__"
        read_name = "__contract_test_read_probe__"
        assert write_name not in _REGISTRY
        assert read_name not in _REGISTRY

        try:
            from opencrab.mcp.tools._registry import AccessTier

            @tool(write_name, schema, access=AccessTier.WRITE, writes=True)
            def _write_probe(**kwargs):
                return {"locked": events == ["enter"]}

            @tool(read_name, schema, access=AccessTier.READ)
            def _read_probe(**kwargs):
                return {"locked": events == ["enter"]}

            with patch("opencrab.mcp.tools._write_lock", return_value=_FakeLock()):
                result = dispatch_tool(write_name, {})
                assert events == ["enter", "exit"]
                assert result["locked"] is True

                events.clear()
                result = dispatch_tool(read_name, {})
                assert events == []
                assert result["locked"] is False
        finally:
            _REGISTRY.pop(write_name, None)
            _REGISTRY.pop(read_name, None)


class TestRegistryDuplicateGuard:
    def test_tool_decorator_raises_on_duplicate_registration(self):
        from opencrab.mcp.tools._registry import _REGISTRY, AccessTier, tool

        name = "__contract_test_duplicate_probe__"
        assert name not in _REGISTRY
        try:
            schema = {
                "description": "probe",
                "inputSchema": {"type": "object", "properties": {}, "required": []},
            }

            @tool(name, schema, access=AccessTier.READ)
            def _probe_one():
                return {"ok": True}

            with pytest.raises(ValueError, match="already registered"):

                @tool(name, schema, access=AccessTier.READ)
                def _probe_two():
                    return {"ok": True}
        finally:
            _REGISTRY.pop(name, None)


class TestAccessTierRequired:
    """#150 acceptance criterion: a tool registered with no access tier must
    fail at IMPORT time (like the duplicate-name / order-collision guards
    above), not silently default to some tier."""

    def test_tool_without_access_raises_type_error(self):
        from opencrab.mcp.tools._registry import _REGISTRY, tool

        name = "__contract_test_missing_access_probe__"
        assert name not in _REGISTRY
        schema = {
            "description": "probe",
            "inputSchema": {"type": "object", "properties": {}, "required": []},
        }
        with pytest.raises(TypeError):

            @tool(name, schema)
            def _probe(**kwargs):
                return {"ok": True}

        # The decorator call must fail before `deco` runs at all -- nothing
        # should land in the registry.
        assert name not in _REGISTRY


class TestAccessTierClassification:
    """#150: pins each golden tool's access tier so a future PR that changes
    one without review fails loudly here, plus the two specific claims the
    issue makes -- ADMIN is exactly the three host-mutating tools, and
    ontology_query (writes=False) is WRITE-tier, not the "side-effect-free
    read" its writes=False flag might suggest (billing insert)."""

    GOLDEN_ADMIN_TOOL_NAMES = {
        "schema_pack_install",
        "schema_pack_uninstall",
        "harness_promotion_apply",
    }

    def test_admin_tier_matches_golden_list(self):
        from opencrab.mcp.tools._registry import _REGISTRY, AccessTier

        admin = {name for name, spec in _REGISTRY.items() if spec.access is AccessTier.ADMIN}
        assert admin == self.GOLDEN_ADMIN_TOOL_NAMES

    def test_ontology_query_is_not_classified_as_side_effect_free_read(self):
        """#150 issue body: ontology_query must NOT be classified as a
        side-effect-free read -- it INSERTs a billing_events row despite
        writes=False (see WRITE_TOOLS's docstring in __init__.py)."""
        from opencrab.mcp.tools._registry import _REGISTRY, AccessTier

        spec = _REGISTRY["ontology_query"]
        assert spec.access is not AccessTier.READ
        assert spec.access is AccessTier.WRITE
        assert spec.writes is False  # unchanged from #65/#105 -- separate axis

    def test_every_golden_tool_has_an_access_tier(self):
        """Belt-and-suspenders: every tool actually reachable from TOOLS has
        gone through `tool()`'s required `access` kwarg (a tool that somehow
        landed in the registry without one couldn't exist -- `tool()` would
        have raised -- but this pins the observable property directly)."""
        from opencrab.mcp.tools._registry import _REGISTRY, AccessTier

        for name in GOLDEN_TOOL_NAMES:
            assert isinstance(_REGISTRY[name].access, AccessTier), name


def test_every_registered_tool_is_importable_from_the_package():
    """PR #177 review round 12: `pack_publish` was registered (so MCP dispatch
    worked, and every dispatch test passed) but never re-exported from
    `opencrab.mcp.tools`, so `from opencrab.mcp.tools import pack_publish`
    raised ImportError. Pin the invariant for ALL handlers rather than that one
    name -- the next new tool would regress the same way, and dispatch tests
    structurally cannot catch it (importing the module runs the decorator)."""
    import opencrab.mcp.tools as tools_pkg
    from opencrab.mcp.tools._registry import _REGISTRY

    missing_attr = sorted(name for name in _REGISTRY if not hasattr(tools_pkg, name))
    assert missing_attr == [], (
        f"registered tools not importable from opencrab.mcp.tools: {missing_attr}"
    )

    missing_all = sorted(name for name in _REGISTRY if name not in tools_pkg.__all__)
    assert missing_all == [], (
        f"registered tools missing from opencrab.mcp.tools.__all__: {missing_all}"
    )

    # hasattr alone would pass if some unrelated object were re-exported under
    # the tool's name; pin that the exported object IS the registered handler.
    wrong_object = sorted(
        name for name in _REGISTRY if getattr(tools_pkg, name) is not _REGISTRY[name].fn
    )
    assert wrong_object == [], (
        f"package exports a different object than the registered handler: {wrong_object}"
    )
