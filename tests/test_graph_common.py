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
# IDENT_RE
# ---------------------------------------------------------------------------


class TestIdentRe:
    def test_accepts_valid_identifiers(self):
        for ident in ["a", "_a", "abc123", "_", "A_b_C9", "public"]:
            assert IDENT_RE.match(ident), ident

    def test_rejects_invalid_identifiers(self):
        for ident in ["1abc", "a-b", "a.b", "a b", "", "a;drop table x", "a$b"]:
            assert not IDENT_RE.match(ident), ident
