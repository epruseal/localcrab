from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from opencrab.pack import export_neo4j_opencrab_ingest


class FakeGraphStore:
    """Stands in for a graph store: export_nodes_scoped()/
    export_edges_scoped() are the GraphStoreExtended methods
    export_neo4j_opencrab_ingest() now calls directly (issue #147 §3.4(b):
    the plain export_nodes()/export_edges() pair's 3/5-way OR predicate is
    forgeable and is no longer used for authorization -- see
    opencrab/stores/_graph_protocol.py); this fake mirrors the ``_scoped``
    methods' return shape."""

    available = True

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str], int]] = []

    def export_nodes_scoped(self, pack_ids: list[str], limit: int):
        self.calls.append(("export_nodes_scoped", pack_ids, limit))
        return [
            {
                "props": {
                    "id": "node:fire-risk",
                    "label": "내화성능 미달 위험",
                    "space": "claim",
                    "node_type": "Claim",
                    "pack_id": "bench-pack",
                    "evidence_refs": ["evidence:1"],
                },
                "labels": ["Claim"],
            }
        ]

    def export_edges_scoped(self, pack_ids: list[str], limit: int):
        self.calls.append(("export_edges_scoped", pack_ids, limit))
        return [
            {
                "source_props": {"id": "node:material", "space": "concept", "node_type": "Entity"},
                "source_labels": ["Entity"],
                "target_props": {"id": "node:law", "space": "policy", "node_type": "Policy"},
                "target_labels": ["Policy"],
                "rel_props": {"confidence": 0.93, "evidence_refs": ["evidence:2"]},
                "relation": "CONSTRAINS",
            }
        ]


def test_export_neo4j_opencrab_ingest_writes_nodes_edges_and_status(tmp_path) -> None:
    output = tmp_path / "neo4j" / "opencrab_ingest.jsonl"
    status = export_neo4j_opencrab_ingest(
        FakeGraphStore(), output, pack_id="bench-pack", scope=frozenset({"bench-pack"}),
    )

    assert status["nodes"] == 1
    assert status["edges"] == 1
    assert (tmp_path / "neo4j" / "export_status.json").exists()

    lines = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["kind"] == "node"
    assert lines[0]["payload"]["id"] == "node:fire-risk"
    assert lines[1]["kind"] == "edge"
    assert lines[1]["payload"]["relation"] == "constrains"
    assert lines[1]["payload"]["evidence_refs"] == ["evidence:2"]


def test_export_neo4j_opencrab_ingest_requires_available_store(tmp_path) -> None:
    class Unavailable:
        available = False

    with pytest.raises(RuntimeError, match="Graph store is not available"):
        export_neo4j_opencrab_ingest(Unavailable(), tmp_path / "out.jsonl", scope=frozenset())


def test_requested_pack_outside_the_scope_exports_nothing(tmp_path) -> None:
    """#147: the `narrow()` intersection inside the exporter.

    Deleting it let `--pack-id <someone else's pack>` export that pack's
    nodes and edges: the scoped store methods trust the list they are given,
    so this intersection is the only thing between the caller's request and
    the data. The pre-existing wiring test asserts `scope=frozenset()` is
    passed through, which cannot catch this -- an empty scope narrows
    everything away no matter what the code does.
    """
    from opencrab.pack import export_neo4j_opencrab_ingest

    store = FakeGraphStore()
    out = tmp_path / "ingest.jsonl"

    export_neo4j_opencrab_ingest(
        store, out, pack_id="pack-theirs", scope=frozenset({"pack-mine"})
    )

    # The assertion is on what reached the store, not on the row count:
    # FakeGraphStore returns canned rows regardless of its argument, which
    # is exactly why the count cannot show whether the filter was applied.
    # A real store returns nothing for an empty list.
    assert store.calls, "the exporter did not call the store at all"
    for _name, pack_ids, _limit in store.calls:
        assert pack_ids == [], "the caller's pack_id was not intersected with the scope"


def test_neo4j_export_open_uses_lf_newline_argument(tmp_path) -> None:
    output = tmp_path / "ingest.jsonl"
    real_open = Path.open

    def _spy(*args, **kwargs):
        return real_open(*args, **kwargs)

    with patch.object(Path, "open", autospec=True, side_effect=_spy) as mock_open:
        export_neo4j_opencrab_ingest(FakeGraphStore(), output, scope=frozenset())

    assert any(
        call.args[:2] == (output, "w") and call.kwargs.get("newline") == "\n"
        for call in mock_open.call_args_list
    ), mock_open.call_args_list


def test_requested_pack_inside_the_scope_exports_it(tmp_path) -> None:
    """Positive control: the emptiness above is the intersection refusing."""
    from opencrab.pack import export_neo4j_opencrab_ingest

    store = FakeGraphStore()
    out = tmp_path / "ingest.jsonl"

    status = export_neo4j_opencrab_ingest(
        store, out, pack_id="pack-mine", scope=frozenset({"pack-mine"})
    )

    assert status["nodes"] > 0
    for _name, pack_ids, _limit in store.calls:
        assert pack_ids == ["pack-mine"]
    assert out.read_text(encoding="utf-8").strip()


def test_a_node_limit_keeps_only_the_edges_between_written_nodes(tmp_path) -> None:
    """#1008: the store shrinks after the rows are read. The later count must not hide the cut."""

    class Shrinking:
        available = True

        def export_nodes_scoped(self, _pack_ids: list[str], limit: int):
            return [{"props": {"id": node, "space": "concept", "node_type": "Entity"}, "labels": ["Entity"]}
                    for node in "abc"][:limit]

        def export_edges_scoped(self, _pack_ids: list[str], limit: int):
            return [{"source_props": {"id": "a"}, "source_labels": [], "target_props": {"id": to},
                     "target_labels": [], "rel_props": {}, "relation": "RELATED_TO"} for to in "bc"][:limit]

        def count_exported_nodes_scoped(self, _pack_ids: list[str]) -> int:
            return 2

        def count_exported_edges_scoped(self, _pack_ids: list[str]) -> int:
            return 1

    out = tmp_path / "x.jsonl"
    status = export_neo4j_opencrab_ingest(Shrinking(), out, scope=frozenset({"p"}), node_limit=2)

    rows = [json.loads(line)["payload"] for line in out.read_text(encoding="utf-8").splitlines()]
    assert [row["id"] for row in rows[:2]] == ["a", "b"]
    assert [(row["from_id"], row["to_id"]) for row in rows[2:]] == [("a", "b")]
    assert (status["truncated"], status["nodes"], status["edges"], status["edges_without_nodes"]) == (True, 2, 1, 1)

    whole = export_neo4j_opencrab_ingest(Shrinking(), out, scope=frozenset({"p"}), node_limit=3, edge_limit=2)
    assert "truncated" not in whole and (whole["nodes"], whole["edges"]) == (3, 2)
