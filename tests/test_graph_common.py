"""
Contract tests for opencrab.stores._graph_common (pack-filter predicates,
JSONB coercion, identifier regex).
"""

from __future__ import annotations

import pytest

from opencrab.stores._graph_common import (
    IDENT_RE,
    _as_dict,
    _edge_passes,
    _node_pack_id,
    _node_passes,
    _normalize_space,
    decode_properties,
)

# ---------------------------------------------------------------------------
# Normal — pack-filter truth table
# ---------------------------------------------------------------------------


class TestNodePassesNormal:
    def test_no_pack_filter_always_passes(self):
        assert _node_passes({"pack_id": "p1"}, None, False) is True
        assert _node_passes({}, None, False) is True

    def test_pack_match_passes(self):
        assert _node_passes({"pack_id": "p1"}, {"p1", "p2"}, False) is True

    def test_pack_mismatch_excluded(self):
        assert _node_passes({"pack_id": "p3"}, {"p1", "p2"}, False) is False

    def test_unpackaged_included_when_flag_true(self):
        assert _node_passes({}, {"p1"}, True) is True

    def test_unpackaged_excluded_when_flag_false(self):
        assert _node_passes({}, {"p1"}, False) is False


class TestEdgePassesNormal:
    def test_no_pack_filter_always_passes(self):
        assert _edge_passes({"pack_id": "p1"}, False, False, None) is True

    def test_edge_pack_in_set_requires_both_endpoints(self):
        assert _edge_passes({"pack_id": "p1"}, True, True, {"p1"}) is True
        assert _edge_passes({"pack_id": "p1"}, True, False, {"p1"}) is False

    def test_edge_pack_not_in_set_always_excluded(self):
        assert _edge_passes({"pack_id": "p9"}, True, True, {"p1"}) is False

    def test_edge_no_pack_id_requires_both_endpoints(self):
        assert _edge_passes({}, True, True, {"p1"}) is True
        assert _edge_passes({}, True, False, {"p1"}) is False
        assert _edge_passes({}, False, False, {"p1"}) is False


# ---------------------------------------------------------------------------
# Error — malformed inputs
# ---------------------------------------------------------------------------


class TestPackFilterError:
    def test_node_pack_id_non_dict_props_returns_none(self):
        assert _node_pack_id("not-a-dict") is None  # type: ignore[arg-type]
        assert _node_pack_id(None) is None  # type: ignore[arg-type]

    def test_node_pack_id_falsy_pack_id_returns_none(self):
        assert _node_pack_id({"pack_id": ""}) is None
        assert _node_pack_id({"pack_id": None}) is None

    def test_node_passes_malformed_props_treated_as_unpackaged(self):
        # non-dict props -> _node_pack_id returns None -> include_unpackaged governs
        assert _node_passes("garbage", {"p1"}, True) is True  # type: ignore[arg-type]
        assert _node_passes("garbage", {"p1"}, False) is False  # type: ignore[arg-type]

    def test_edge_passes_malformed_edge_props(self):
        assert _edge_passes("garbage", True, True, {"p1"}) is True  # type: ignore[arg-type]
        assert _edge_passes("garbage", True, False, {"p1"}) is False  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestPackFilterEdge:
    def test_empty_pack_ids_set_treated_as_nothing_passes(self):
        # issue #147 §3.4(a): None ("no filter") and an empty set ("nothing
        # is visible") no longer collapse to the same "always passes"
        # behaviour -- an empty pack_set now excludes everything.
        assert _node_passes({"pack_id": "p1"}, set(), False) is False
        assert _edge_passes({"pack_id": "p1"}, False, False, set()) is False

    def test_none_props_node_passes(self):
        assert _node_passes({}, {"p1"}, True) is True

    def test_edge_endpoints_differ_in_pack(self):
        # src in pack_set, dst not, edge itself has no pack_id -> excluded
        assert _edge_passes({}, True, False, {"p1"}) is False
        # both endpoints pass, edge has no pack_id -> included
        assert _edge_passes({}, True, True, {"p1"}) is True


# ---------------------------------------------------------------------------
# _as_dict
# ---------------------------------------------------------------------------


class TestAsDict:
    def test_dict_passthrough(self):
        d = {"a": 1}
        assert _as_dict(d) is d

    def test_json_string_parsed(self):
        assert _as_dict('{"a": 1}') == {"a": 1}

    def test_none_returns_empty_dict(self):
        assert _as_dict(None) == {}

    def test_invalid_json_returns_empty_dict(self):
        assert _as_dict("not json") == {}

    def test_json_array_string_returns_empty_dict(self):
        assert _as_dict("[1, 2, 3]") == {}

    def test_other_types_return_empty_dict(self):
        assert _as_dict(42) == {}
        assert _as_dict([1, 2]) == {}


# ---------------------------------------------------------------------------
# decode_properties (#402 — explicit-return corruption signal)
# ---------------------------------------------------------------------------


class TestDecodeProperties:
    def test_dict_passthrough_not_corrupted(self):
        d = {"a": 1}
        props, corrupted = decode_properties(d)
        assert props is d
        assert corrupted is False

    def test_none_is_legitimate_absence_not_corrupted(self):
        props, corrupted = decode_properties(None)
        assert props == {}
        assert corrupted is False

    def test_valid_json_string_decodes_not_corrupted(self):
        props, corrupted = decode_properties('{"a": 1}')
        assert props == {"a": 1}
        assert corrupted is False

    def test_malformed_json_string_is_corrupted(self):
        props, corrupted = decode_properties("not json")
        assert props == {}
        assert corrupted is True

    def test_json_array_string_is_corrupted(self):
        # A JSON array is valid JSON but not an object -- #402's whole point
        # is that this must be distinguishable from "no properties", unlike
        # _as_dict's silent {} collapse.
        props, corrupted = decode_properties("[1, 2, 3]")
        assert props == {}
        assert corrupted is True

    def test_empty_string_is_corrupted(self):
        # Reclassification vs _as_dict (design.md §1.2): _as_dict("") also
        # collapsed to {} via the broad except, indistinguishable from a
        # real empty object -- decode_properties makes it explicit.
        props, corrupted = decode_properties("")
        assert props == {}
        assert corrupted is True

    def test_duplicate_json_keys_is_corrupted(self):
        props, corrupted = decode_properties('{"a": 1, "a": 2}')
        assert props == {}
        assert corrupted is True

    def test_nan_literal_is_corrupted(self):
        # Reclassification vs _as_dict (design.md §1.2): plain json.loads
        # accepts the NaN literal by default, so _as_dict("...NaN...")
        # previously returned a "normal" dict containing a NaN float.
        props, corrupted = decode_properties('{"a": NaN}')
        assert props == {}
        assert corrupted is True

    @pytest.mark.parametrize("stage", ["decoder", "validator"])
    def test_recursion_error_is_corrupted(self, monkeypatch, stage):
        from opencrab.common import graph_identity

        def fail(*_args, **_kwargs):
            raise RecursionError("depth")

        monkeypatch.setattr(
            graph_identity.json if stage == "decoder" else graph_identity,
            "loads" if stage == "decoder" else "_validate_json",
            fail,
        )
        assert decode_properties('{"pack_id":"fixture"}') == ({}, True)

    def test_unrelated_runtime_error_propagates(self, monkeypatch):
        from opencrab.common import graph_identity

        original = RuntimeError("unrelated")

        def fail(*_args, **_kwargs):
            raise original

        monkeypatch.setattr(graph_identity, "_validate_json", fail)
        with pytest.raises(RuntimeError) as caught:
            decode_properties("{}")
        assert caught.value is original

    @pytest.mark.parametrize("depth", [20, 995])
    def test_sqlite_graph_reads_preserve_good_row_with_nested_row(self, tmp_path, depth):
        from opencrab.common.graph_identity import GraphPropertyCorruptionError
        from opencrab.stores.local_graph_store import LocalGraphStore

        store = LocalGraphStore(str(tmp_path / "graph.db"))
        raw = '{"pack_id":"fixture","nested":' + "[" * depth + "0" + "]" * depth + "}"
        good = {"pack_id": "fixture", "name": "good"}
        try:
            store.upsert_node("Concept", "good", good)
            store.upsert_node("Concept", "nested", {"pack_id": "fixture"})
            assert store._conn.execute("SELECT json_valid(?)", (raw,)).fetchone()[0] == 1
            store._conn.execute(
                "UPDATE graph_nodes SET properties=? WHERE node_id=?", (raw, "nested")
            )
            store._conn.commit()
            for rows in (
                store.export_nodes(pack_id="fixture"),
                store.export_nodes_scoped(["fixture"], limit=10),
            ):
                assert len(rows) == 2
                good_row = next(row for row in rows if row["props"].get("id") == "good")
                assert good_row["props"] == {**good, "id": "good"}
                assert "property_decode_error" not in good_row
                other = next(row for row in rows if row is not good_row)
                if depth == 995:
                    assert other["props"] == {}
                    assert other["property_decode_error"] is True
                else:
                    assert "nested" in other["props"]
                    assert "property_decode_error" not in other
            if depth == 995:
                with pytest.raises(GraphPropertyCorruptionError):
                    store.get_node("Concept", "nested")
            else:
                assert "nested" in store.get_node("Concept", "nested")
        finally:
            store.close()

    def test_other_types_are_corrupted(self):
        props, corrupted = decode_properties(42)
        assert props == {}
        assert corrupted is True
        props, corrupted = decode_properties([1, 2])
        assert props == {}
        assert corrupted is True


# ---------------------------------------------------------------------------
# _normalize_space (issue #118)
# ---------------------------------------------------------------------------


class TestNormalizeSpace:
    """Precedence (issue #118 codex review [2]): the explicit ``space_id``
    ARGUMENT wins over a conflicting ``properties["space"]`` key -- matches
    what neo4j_store.py's upsert_node already did, and is now shared by all
    three backends via this one function (see its docstring)."""

    def test_truthy_space_id_wins_and_overwrites_props_space(self):
        props, space_id = _normalize_space({"space": "claim"}, "evidence")
        assert props["space"] == "evidence"
        assert space_id == "evidence"

    def test_no_space_id_but_truthy_props_space_is_promoted_to_space_id(self):
        """The column must get populated even when the caller only supplied
        properties["space"] and no explicit space_id -- otherwise the
        SQL/Kuzu space_id predicates could never match this node at all."""
        props, space_id = _normalize_space({"space": "concept"}, None)
        assert props["space"] == "concept"
        assert space_id == "concept"

    def test_falsy_props_space_is_overwritten_by_space_id(self):
        props, space_id = _normalize_space({"space": ""}, "evidence")
        assert props["space"] == "evidence"
        assert space_id == "evidence"

    def test_missing_props_space_is_filled_from_space_id(self):
        props, space_id = _normalize_space({"text": "body"}, "evidence")
        assert props["space"] == "evidence"
        assert space_id == "evidence"

    def test_no_space_id_and_no_props_space_leaves_both_absent(self):
        props, space_id = _normalize_space({"text": "body"}, None)
        assert "space" not in props
        assert space_id is None

    def test_input_dict_not_mutated_when_value_folded_in(self):
        original = {"text": "body"}
        props, _space_id = _normalize_space(original, "evidence")
        assert "space" not in original
        assert props is not original

    def test_input_dict_returned_unchanged_when_nothing_to_fold(self):
        """Nothing to fold means the two ALREADY agree (or space_id wins but
        props["space"] already equals it) -- not merely "props has a
        space", since with this precedence a differing props["space"] is
        always overwritten."""
        original = {"space": "evidence"}
        props, space_id = _normalize_space(original, "evidence")
        assert props is original
        assert space_id == "evidence"

    # -- codex review [3]: type contract must match _merge_space/_valid_space --

    def test_non_string_props_space_is_not_a_valid_value(self):
        """An int/dict truthy properties["space"] is not a usable space
        identifier (see _valid_space) -- ignored, same as if absent."""
        props, space_id = _normalize_space({"space": 5}, None)
        assert space_id is None
        assert props["space"] == 5  # untouched, not promoted into space_id

    def test_non_string_space_id_argument_is_not_promoted(self):
        """A caller passing a non-string space_id (misuse) must never end up
        written into the space_id column -- avoids the PG bind-type-error
        risk codex review [7] flagged."""
        props, space_id = _normalize_space({"text": "body"}, 5)  # type: ignore[arg-type]
        assert space_id is None
        assert "space" not in props

    def test_non_string_space_id_falls_back_to_valid_props_space(self):
        props, space_id = _normalize_space({"space": "concept"}, 5)  # type: ignore[arg-type]
        assert space_id == "concept"
        assert props["space"] == "concept"

    # -- codex review [2]: conflicts are logged, not silently dropped --

    def test_conflicting_values_logs_a_warning(self, caplog):
        import logging

        with caplog.at_level(logging.WARNING):
            _normalize_space({"space": "claim", "id": "n1"}, "evidence")
        assert any(
            "claim" in r.message and "evidence" in r.message and "n1" in r.message
            for r in caplog.records
        )

    def test_no_conflict_does_not_log(self, caplog):
        import logging

        with caplog.at_level(logging.WARNING):
            _normalize_space({"space": "evidence"}, "evidence")
            _normalize_space({}, "evidence")
            _normalize_space({"space": "concept"}, None)
        assert caplog.records == []


# ---------------------------------------------------------------------------
# IDENT_RE
# ---------------------------------------------------------------------------


class TestIdentRe:
    def test_accepts_valid_identifiers(self):
        for ident in ["a", "_a", "abc123", "_", "A_b_C9", "public"]:
            assert IDENT_RE.match(ident), ident

    def test_rejects_invalid_identifiers(self):
        for ident in ["1abc", "a-b", "a.b", "a b", "", "a;drop table x", "a$b"]:
            assert not IDENT_RE.match(ident), ident
