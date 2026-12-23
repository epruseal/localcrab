"""팩 적재가 링크, 첨부, 주장의 주제를 저장하고 의존과 영향의 뜻을 지킨다 (#1114).

합성 자료만 쓴다. 저장 모드는 다섯 파일, 단일 SQLite, PostgreSQL이다.
"""

from __future__ import annotations

import json
from collections import Counter
from itertools import permutations, product

import pytest

from opencrab.auth import principal_scope
from opencrab.grammar.manifest import SPACES, all_relations
from opencrab.ontology.impact import ImpactEngine
from opencrab.pack import normalize
from opencrab.pack.build import Pack
from opencrab.pack.gates.grammar_fit import predict_grammar_fit
from opencrab.versions.migration_build import Build
from tests.test_load_receipts import load  # noqa: F401 -- fixture
from tests.test_single_incremental_load import PACK
from tests.test_unchanged_edges import _edges

# (라벨, 시작, 끝, 저장되는 관계, kind)
LABELS = [
    ("LINKS_TO", "evidence", "resource", "cites", "link"),
    ("HAS_ATTACHMENT", "evidence", "resource", "cites", "attachment"),
    ("SUPPORTED_BY", "policy", "evidence", "supports", None),
    ("ABOUT", "claim", "concept", "describes", None),
    ("HAS_SESSION", "community", "resource", "clusters", None),
    ("SUMMARIZES", "community", "resource", "summarizes", None),
    ("DEPENDS_ON", "concept", "concept", "depends_on", None),
    ("SUPPORTS", "policy", "evidence", "supports", None),
    ("AFFECTS", "lever", "outcome", "affects", None),
    ("INFLUENCES", "lever", "outcome", "affects", None),
]
TYPES = {"evidence": "Evidence", "resource": "Document", "policy": "Policy", "claim": "Claim", "concept": "Concept",
         "community": "Community", "lever": "Lever", "outcome": "Outcome", "subject": "Org"}


def _node(node_id, space):
    return {"id": node_id, "label": f"노드 {node_id}", "space": space, "node_type": TYPES[space]}


def _edge(source, target, label, **props):
    return {"source_id": source, "target_id": target, "label": label, "properties": props}


def _stored(load):  # noqa: F811
    """(시작, 관계, 끝) → 속성. 저장소 fixture가 넣어 둔 엣지는 뺀다. 이 파일의 노드 id는 한 글자다."""
    return {(row[1], row[2], row[4]): json.loads(row[-1]) for row in _edges(load.env) if len(row[1]) == len(row[4]) == 1}


@pytest.mark.parametrize("label,source,target,relation,kind", LABELS)
def test_a_label_keeps_its_meaning(load, label, source, target, relation, kind):  # noqa: F811
    nodes = [_node("a", source), _node("b", target)]
    edges = [_edge("a", "b", label)]
    assert predict_grammar_fit(nodes, edges)["pass"]
    assert load.nodes(nodes) == (2, 0, 0) and load.edges(edges) == (1, 0, 0)
    [(key, props)] = _stored(load).items()
    assert key == ("a", relation, "b")
    assert (props["source_label"], props.get("kind")) == (label, kind)
    # 두 끝을 바꿔 적으면 문법에 자리가 없다. 두 끝의 공간이 같은 의존만 예외다.
    assert predict_grammar_fit(nodes, [_edge("b", "a", label)])["pass"] is (source == target)


def test_the_twin_of_evidence_for_is_still_skipped(load):  # noqa: F811
    nodes = [_node("c", "claim"), _node("e", "evidence")]
    edges = [_edge("c", "e", "SUPPORTED_BY"), _edge("e", "c", "EVIDENCE_FOR")]
    assert predict_grammar_fit(nodes, edges)["violations"] == 1
    assert load.nodes(nodes) == (2, 0, 0) and load.edges(edges) == (1, 1, 0)
    assert set(_stored(load)) == {("e", "supports", "c")}


def test_the_labels_keep_their_result_between_other_spaces():
    changed = {(label, source, target) for label, source, target, *_ in LABELS}
    before = {"LINKS_TO": "links_to", "HAS_ATTACHMENT": "has_attachment", "SUPPORTED_BY": "supported_by",
              "ABOUT": "about", "HAS_SESSION": "contains", "SUMMARIZES": "summarizes", "DEPENDS_ON": "related_to",
              "AFFECTS": "optimizes", "INFLUENCES": "influences"}
    older = {("ABOUT", "resource", "concept"): "mentions", ("AFFECTS", "lever", "concept"): "affects"}
    for label, relation in before.items():
        for source, target in permutations(SPACES, 2):
            if (label, source, target) not in changed:
                want = older.get((label, source, target), relation)
                assert normalize.resolve_edge(label, source, target) == (source, want, target, False)


def test_the_new_grammar_lets_no_other_label_in():
    """문법에 더한 네 자리로 저장되는 라벨 전부. 표의 라벨과, 관계 이름을 그대로 적은 라벨뿐이다."""
    added = {("claim", "concept", "describes"), ("community", "resource", "clusters"),
             ("community", "resource", "summarizes"), ("lever", "outcome", "affects")}
    labels = {*normalize.REL_MAP, *(key[0] for key in normalize.LABEL_SPACE_OVERRIDE),
              *(name.upper() for name in all_relations()), *(row[0] for row in LABELS)}
    into = set()
    for label, source, target in product(labels, SPACES, SPACES):
        start, relation, end, _reverse = normalize.resolve_edge(label, source, target)
        if (start, end, relation) in added:
            into.add((label, source, target))
    assert into == {(label, source, target) for label, source, target, relation, _kind in LABELS
                    if (source, target, relation) in added} | {
        ("DESCRIBES", "claim", "concept"), ("CLUSTERS", "community", "resource")}


# --- 링크와 첨부 ---------------------------------------------------------------------------------


def _pointing(load):  # noqa: F811
    assert load.nodes([_node("e", "evidence"), _node("r", "resource"), _node("s", "resource")]) == (3, 0, 0)


@pytest.mark.parametrize("given,want", [
    ("footnote", "footnote"), (["link", "footnote"], ["link", "footnote"]), ("", ""), (None, ""), ([], []), (False, False),
])
def test_the_kind_that_the_pack_states_stays(load, given, want):  # noqa: F811
    _pointing(load)
    assert load.edges([_edge("e", "r", "LINKS_TO", kind=given)]) == (1, 0, 0)
    assert _stored(load)["e", "cites", "r"]["kind"] == want


def test_a_second_load_changes_nothing(load):  # noqa: F811
    _pointing(load)
    rows = [_edge("e", "r", "LINKS_TO"), _edge("e", "s", "HAS_ATTACHMENT")]
    for same in (0, 2):
        counters: Counter = Counter()
        assert load.edges(rows, replace_changed=True, counters=counters) == (2, 0, 0)
        assert (counters["replaced"], counters["same"]) == (0, same)
    assert {key[2]: props["kind"] for key, props in _stored(load).items()} == {"r": "link", "s": "attachment"}


def test_a_link_and_an_attachment_in_two_rows_are_reported(load):  # noqa: F811
    _pointing(load)
    rows = [_edge("e", "r", "LINKS_TO"), _edge("e", "r", "HAS_ATTACHMENT")]
    for replaced in ({}, {"replace_changed": True}):
        ok, skip, err = load.edges(rows, **replaced)
        assert (ok, skip + err) == (1, 1) and sum(load.reasons.values()) == 1
        assert _stored(load)["e", "cites", "r"]["kind"] == "link"
    # 한 행에 둘을 적으면 둘 다 남는다.
    both = [_edge("e", "s", "CITES", kind=["attachment", "link"])]
    assert load.edges(both) == (1, 0, 0)
    assert _stored(load)["e", "cites", "s"]["kind"] == ["attachment", "link"]


def test_a_migration_builds_the_same_edges(load, tmp_path):  # noqa: F811
    nodes = [_node("e", "evidence"), _node("r", "resource"), _node("s", "resource")]
    edges = [_edge("e", "r", "LINKS_TO"), _edge("e", "s", "CITES", kind=["attachment", "link"])]
    item = {"build": {"id": "t", "built_at": "2026-12-01T00:00:00Z"}, "items": [_version("s")]}
    for name, rows in (("nodes", nodes), ("edges", edges), ("chunks", []), ("versions", [item])):
        (tmp_path / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    built = Build(PACK, tmp_path).edges
    _pointing(load)
    assert load.edges(edges) == (2, 0, 0)
    server = {"owner_id", "user_id"}
    assert built == {key: {k: v for k, v in props.items() if k not in server} for key, props in _stored(load).items()}


def _version(key):
    from tests._version_env import law_item

    return law_item(key)


def test_the_pack_builder_writes_the_kind(tmp_path):
    pack = Pack("synthetic", "합성 관찰", out_root=str(tmp_path))
    pack.node("e", "e", "Evidence", "evidence")
    for name in ("r", "s", "t"):
        pack.node(name, name, "Document", "resource")
    pack.edge("e", "r", "LINKS_TO")
    pack.edge("e", "s", "HAS_ATTACHMENT", {"kind": "footnote"})
    pack.edge("e", "t", "CITES")
    assert [(edge["label"], edge["properties"]) for edge in pack.edges] == [
        ("cites", {"kind": "link", "source_label": "LINKS_TO"}),
        ("cites", {"kind": "footnote", "source_label": "HAS_ATTACHMENT"}), ("cites", {"source_label": "CITES"})]


# --- 이미 적재한 팩과 모의실험 ---------------------------------------------------------------------


def test_an_incremental_load_replaces_the_old_relation(load, monkeypatch):  # noqa: F811
    nodes = [_node("l", "lever"), _node("o", "outcome"), _node("c", "concept"), _node("d", "concept")]
    edges = [_edge("l", "o", "AFFECTS"), _edge("c", "d", "DEPENDS_ON")]
    assert load.nodes(nodes) == (4, 0, 0)
    with monkeypatch.context() as old:
        old.setattr(normalize, "LABEL_SPACE_OVERRIDE", {})
        assert load.edges(edges) == (2, 0, 0)
    assert set(_stored(load)) == {("l", "optimizes", "o"), ("c", "related_to", "d")}
    live = load.live()
    assert load.edges(edges, replace_changed=True) == (2, 0, 0)
    load.finalize(live)
    assert set(_stored(load)) == {("l", "affects", "o"), ("c", "depends_on", "d")}


# (라벨, 시작, 끝, 옛 관계, 새 관계)
RENAMED = [
    ("DEPENDS_ON", "concept", "concept", "related_to", "depends_on"),
    ("SUPPORTS", "policy", "evidence", "cites", "supports"),
    ("AFFECTS", "lever", "outcome", "optimizes", "affects"),
]
renamed = pytest.mark.parametrize("label,source,target,old,new", RENAMED)


def _loaded_with_the_old_names(load, monkeypatch, edges, source, target, old):  # noqa: F811
    """이름을 바꾸기 전의 표로 적재한다. SUPPORTS는 전에도 표에 있었다."""
    assert load.nodes([_node("a", source), _node("b", target)]) == (2, 0, 0)
    before = {("SUPPORTS", "policy", "evidence"): ("cites", False)}
    with monkeypatch.context() as patch:
        patch.setattr(normalize, "LABEL_SPACE_OVERRIDE", before)
        load.edges(edges)
    assert set(_stored(load)) == {("a", old, "b")}


def _incremental(load, edges):  # noqa: F811
    live = load.live()
    ok, skip, err = load.edges(edges, replace_changed=True)
    assert sum(load.reasons.values()) == skip + err
    load.finalize(live)
    return ok, skip + err


def test_the_table_of_former_relations_is_complete():
    assert {(label, source, target): old for label, source, target, old, _new in RENAMED} == normalize.FORMER_RELATION


@renamed
def test_the_old_edge_stays_until_the_new_one_is_stored(load, monkeypatch, label, source, target, old, new):  # noqa: F811
    edges = [_edge("a", "b", label)]
    _loaded_with_the_old_names(load, monkeypatch, edges, source, target, old)
    with monkeypatch.context() as broken:
        def fail(*_args, **_kwargs):
            raise RuntimeError("합성 저장 실패")
        broken.setattr(load.env.builder, "add_edge", fail)
        assert _incremental(load, edges) == (0, 1)
    assert set(_stored(load)) == {("a", old, "b")}
    # 다음 적재가 새 이름으로 저장하고 옛 이름을 지운다.
    assert _incremental(load, edges) == (1, 0)
    assert set(_stored(load)) == {("a", new, "b")}


@renamed
def test_a_load_without_a_cleanup_is_finished_by_the_next_one(load, monkeypatch, label, source, target, old, new):  # noqa: F811
    edges = [_edge("a", "b", label)]
    _loaded_with_the_old_names(load, monkeypatch, edges, source, target, old)
    assert load.edges(edges, replace_changed=True) == (1, 0, 0)
    assert set(_stored(load)) == {("a", old, "b"), ("a", new, "b")}
    counters: Counter = Counter()
    live = load.live()
    assert load.edges(edges, replace_changed=True, counters=counters) == (1, 0, 0) and counters["same"] == 1
    load.finalize(live)
    assert set(_stored(load)) == {("a", new, "b")}


@renamed
def test_a_row_that_copies_the_old_name_is_reported_and_keeps_its_edge(load, monkeypatch, label, source, target,  # noqa: F811
                                                                       old, new):
    edges = [_edge("a", "b", label, relation=old)]
    _loaded_with_the_old_names(load, monkeypatch, edges, source, target, old)
    assert _incremental(load, edges) == (0, 1)
    assert set(_stored(load)) == {("a", old, "b")}


@pytest.mark.parametrize("first,label,source,target,old,new", [
    ("SUPPORTED_BY", *RENAMED[1]), ("INFLUENCES", *RENAMED[2]),
])
def test_another_label_that_takes_the_new_edge_does_not_drop_the_old_one(load, monkeypatch, first, label, source,  # noqa: F811
                                                                         target, old, new):
    """둘째 행의 속성은 옛 엣지에만 있다. 첫 행이 새 엣지를 차지해도, 이미 저장되어 있어도 지우지 않는다."""
    edges = [_edge("a", "b", first), _edge("a", "b", label, note="둘째 행의 값")]
    _loaded_with_the_old_names(load, monkeypatch, edges[1:], source, target, old)
    for _ in range(2):
        assert _incremental(load, edges) == (1, 1)
        stored = _stored(load)
        assert set(stored) == {("a", old, "b"), ("a", new, "b")}
        assert stored["a", old, "b"]["note"] == "둘째 행의 값"
    # 두 행을 하나로 합치면 옛 엣지를 지운다.
    assert _incremental(load, edges[1:]) == (1, 0)
    assert {key: props["note"] for key, props in _stored(load).items()} == {("a", new, "b"): "둘째 행의 값"}


def test_a_refused_second_row_of_the_same_label_does_not_keep_the_old_edge(load, monkeypatch):  # noqa: F811
    label, source, target, old, new = RENAMED[0]
    edges = [_edge("a", "b", label)]
    _loaded_with_the_old_names(load, monkeypatch, edges, source, target, old)
    assert _incremental(load, [*edges, _edge("a", "b", label, note="둘째")]) == (1, 1)
    assert set(_stored(load)) == {("a", new, "b")}


@pytest.mark.parametrize("source,relation,target", [
    ("claim", "describes", "concept"), ("community", "clusters", "resource"),
    ("community", "summarizes", "resource"), ("lever", "affects", "outcome"),
])
def test_a_direct_write_takes_the_new_pair_in_one_direction(load, source, relation, target):  # noqa: F811
    assert load.nodes([_node("a", source), _node("b", target)]) == (2, 0, 0)
    with principal_scope(load.env.principal):
        with pytest.raises(ValueError, match=target):
            load.env.builder.add_edge(target, "b", relation, source, "a", pack_id=PACK)
        assert _stored(load) == {}
        load.env.builder.add_edge(source, "a", relation, target, "b", pack_id=PACK)
    assert set(_stored(load)) == {("a", relation, "b")}


def test_a_simulation_gives_no_direction_for_an_effect_without_one(load):  # noqa: F811
    nodes = [_node("l", "lever"), _node("o", "outcome"), _node("p", "outcome"), _node("c", "concept")]
    edges = [_edge("l", "o", "AFFECTS"), _edge("l", "c", "AFFECTS"), _edge("l", "p", "RAISES")]
    assert load.nodes(nodes) == (4, 0, 0) and load.edges(edges) == (3, 0, 0)
    with principal_scope(load.env.principal):
        got = ImpactEngine(load.env.graph).lever_simulate("l", "raises", 0.5, pack_ids=[PACK])
    assert got["affected_outcomes"] == [{"node_id": "o", "node_type": "Outcome", "name": "노드 o",
                                         "basis_missing": ["method", "evidence_ids"]}]
    assert [c["node_id"] for c in got["affected_concepts"]] == ["c"]
    assert [(o["node_id"], o["predicted_delta"]) for o in got["predicted_outcome_changes"]] == [("p", 0.5)]
