"""팩 빌더가 라벨의 뜻을 바꾸지 않고 맞는 관계를 버리지 않는다 (#1167). 합성 자료만 쓴다."""

from __future__ import annotations

import pytest

from opencrab.pack.build import Pack
from opencrab.pack.jsonl_io import iter_jsonl
from opencrab.pack.normalize import resolve_edge
from tests.test_load_receipts import load as load  # noqa: F401 -- fixture
from tests.test_pack_labels_1114 import TYPES, _stored


@pytest.fixture
def pack(tmp_path):
    return _pack(tmp_path)


TYPE_SPACE = {"c": "claim", "p": "policy", "l": "lever", "o": "outcome", "d": "resource", "e": "evidence"}


def _pack(folder):
    made = Pack("synthetic", "합성 관계", out_root=str(folder))
    for key, space in list(TYPE_SPACE.items())[:-1]:
        made.node(key, key, TYPES[space], space)
    return made


def _written(pack) -> set[tuple[str, str, str]]:
    pack.validate()
    return {(e["source_id"], e["label"], e["target_id"]) for e in pack.edges} - {("d", "contains", "e"), ("d", "contains", "f")}


def _saved(pack, capsys) -> str:
    capsys.readouterr()
    pack.save()
    return capsys.readouterr().out


@pytest.mark.parametrize("label", ["contradicts", "CONTRADICTS", "Contradicts"])
@pytest.mark.parametrize("target", ["e", "d"])
@pytest.mark.parametrize("source", ["c", "p"])
def test_a_contradiction_is_stored_as_one(load, pack, label, target, source):  # noqa: F811
    pack.ev("e", "d", "근거", "본문")
    pack.edge(source, target, label)
    pack.validate(strict=True)
    assert _written(pack) == {("e", "contradicts", source)}
    assert load.nodes(pack.nodes) == (6, 0, 0) and load.edges(pack.edges) == (2, 0, 0)
    assert {key for key in _stored(load) if source in key} == {("e", "contradicts", source)}


@pytest.mark.parametrize("label", ["EVIDENCED_BY", "supports", "cites", "SUPPORTED_BY", "AUTHORED", "COMPLIES_WITH"])
def test_another_label_from_a_claim_keeps_its_result(load, pack, label):  # noqa: F811
    pack.ev("e", "d", "근거", "본문")
    pack.edge("c", "d", label)
    assert _written(pack) == {("c", "EVIDENCED_BY", "e")}
    assert load.nodes(pack.nodes) == (6, 0, 0) and load.edges(pack.edges) == (2, 0, 0)
    assert {key for key in _stored(load) if "c" in key} == {("e", "supports", "c")}


def test_a_contradiction_without_evidence_is_dropped_with_the_pair_of_the_caller(pack, capsys):
    pack.edge("c", "d", "contradicts")
    pack.edge("p", "d", "contradicts")
    pack.ev("f", "d2", "다른 자료의 근거", "본문")
    assert _written(pack) - {("d2", "contains", "f")} == set()
    assert "contradicts  claim→resource" in (out := _saved(pack, capsys)) and "contradicts  policy→resource" in out


# 정책이 자료를 가리키는 라벨과, 근거가 있을 때와 없을 때 파일에 적히는 관계.
POLICY = {
    "contradicts": (("e", "contradicts", "p"), None),
    "classifies": (("p", "classifies", "d"), ("p", "classifies", "d")),
    "restricts": (("p", "restricts", "d"), ("p", "restricts", "d")),
    "PROTECTS": (("p", "protects", "d"), ("p", "protects", "d")),
    "CONSTRAINS": (("p", "restricts", "d"), ("p", "restricts", "d")),
    "SCOPES": (("p", "classifies", "d"), ("p", "classifies", "d")),
    "CITES": (("p", "cites", "e"), ("p", "classifies", "d")),
    "SUPPORTS": (("p", "supports", "e"), None),
    "SUPPORTED_BY": (("p", "supports", "e"), None),
    "없는 라벨": (None, None),
}


@pytest.mark.parametrize("label", POLICY)
@pytest.mark.parametrize("order", ["edge first second", "first edge second", "first second edge"])
def test_the_order_of_the_calls_does_not_matter(tmp_path, label, order):
    pack = _pack(tmp_path)
    calls = {"edge": lambda: pack.edge("p", "d", label), "first": lambda: pack.ev("e", "d", "가", "가"),
             "second": lambda: pack.ev("f", "d", "나", "나")}
    for name in order.split():
        calls[name]()
    want = POLICY[label][0]
    assert _written(pack) == ({want} if want else set())
    assert pack._eskip == ({} if want else {(label, "policy", "resource"): 1})
    assert len({e["id"] for e in pack.edges}) == len(pack.edges) == 2 + bool(want)


@pytest.mark.parametrize("label", POLICY)
def test_a_resource_without_evidence_is_the_target(tmp_path, label):
    pack = _pack(tmp_path)
    pack.edge("p", "d", label)
    want = POLICY[label][1]
    assert _written(pack) == ({want} if want else set())


def test_an_edge_that_moves_leaves_its_place_to_the_same_relation(pack):
    """CITES가 근거로 옮겨 가면, 그때까지 겹쳐서 빠졌던 classifies가 남는다."""
    pack.edge("p", "d", "CITES", {"note": "1"})
    pack.edge("p", "d", "classifies", {"note": "2"})
    pack.edge("p", "l", "constrains")
    assert _written(pack) == {("p", "classifies", "d"), ("p", "constrains", "l")}
    pack.ev("e", "d", "근거", "본문")
    pack.edge("p", "d", "CITES", {"note": "3"})
    assert _written(pack) == {("p", "cites", "e"), ("p", "classifies", "d"), ("p", "constrains", "l")}
    by = {e["label"]: e for e in pack.edges}
    assert by["cites"]["properties"] == {"note": "1", "source_label": "CITES"} and by["classifies"]["properties"] == {"note": "2"}
    assert by["cites"]["id"] == pack.uid("edge", "p", "cites", "e")


def test_two_moved_edges_with_one_target_become_one(pack):
    """옮겨 간 자리에 같은 엣지가 이미 있으면 하나만 남긴다."""
    pack.edge("p", "e", "cites")  # 아직 등록하지 않은 노드라 적은 그대로 남는다.
    pack.edge("p", "d", "CITES")
    pack.edge("p", "l", "constrains")
    pack.ev("e", "d", "근거", "본문")
    pack.validate()
    assert [(e["label"], e["target_id"]) for e in pack.edges] == [("cites", "e"), ("constrains", "l"), ("contains", "e")]
    assert not pack._eskip


def test_late_evidence_for_a_contradiction_leaves_the_first_citation_unchanged(pack):
    pack.edge("p", "e", "CITES")
    pack.edge("p", "d", "contradicts")
    pack.ev("e", "d", "근거", "본문")
    pack.save()
    first = next(iter_jsonl(pack.out / "edges.jsonl"))
    assert first["label"] == "CITES"


@pytest.mark.parametrize("source", ["p", "c"])
def test_contradiction_can_name_evidence_before_node_registration(pack, source):
    pack.edge(source, "e", "contradicts")
    pack.node("e", "근거", "Evidence", "evidence")
    assert _written(pack) == {("e", "contradicts", source)}


@pytest.mark.parametrize("source", ["p", "c"])
def test_late_contradictions_keep_only_the_first_call(pack, source):
    """같은 반박을 근거와 자료에 각각 적어도 첫 호출의 속성만 남는다."""
    pack.edge(source, "e", "CONTRADICTS", {"note": "첫째"})
    pack.edge(source, "d", "contradicts", {"note": "둘째"})
    pack.ev("e", "d", "근거", "본문")
    pack.validate(strict=True)
    [edge] = [e for e in pack.edges if e["label"] != "contains"]
    assert (edge["source_id"], edge["label"], edge["target_id"]) == ("e", "contradicts", source)
    assert edge["properties"] == {"note": "첫째", "source_label": "CONTRADICTS"}
    assert not pack._eskip


def _made(folder, calls, early):
    """근거를 먼저 만들거나 나중에 만들고 같은 엣지를 같은 순서로 적은 팩의 엣지."""
    pack = _pack(folder)
    if early:
        pack.ev("e", "d", "근거", "본문")
    for call in calls:
        pack.edge(*call)
    if not early:
        pack.ev("e", "d", "근거", "본문")
    pack.validate()
    pack.validate()  # 두 번 불러도 같다.
    return ([(e["source_id"], e["label"], e["target_id"], e["properties"]) for e in pack.edges if e["label"] != "contains"],
            pack._eskip)


@pytest.mark.parametrize("calls", [
    [("p", "d", "CITES", {"n": 1}), ("p", "d", "classifies", {"n": 2}), ("p", "l", "constrains")],
    [("p", "d", "contradicts"), ("c", "d", "contradicts", {"n": 1}), ("c", "d", "cites"), ("p", "d", "restricts")],
    [("p", "d", "SUPPORTS", {"n": 1}), ("d", "p", "classifies"), ("p", "l", "constrains"), ("p", "d", "supports")],
    [("p", "d", "CITES", {"n": 1}), ("p", "e", "cites", {"n": 2})],
    [("l", "d", "없는 라벨"), ("o", "d", "EVIDENCED_BY", {"n": 1}), ("o", "d", "SUPPORTED_BY", {"n": 2})],
])
def test_late_evidence_gives_the_same_edges_in_the_same_order(tmp_path, calls):
    first, later = _made(tmp_path / "a", calls, True), _made(tmp_path / "b", calls, False)
    assert first == later and first[0]


def test_edges_that_the_caller_changed_stay_changed(pack):
    pack.edge("p", "l", "constrains")
    pack.edge("p", "d", "classifies")
    pack.edge("p", "d", "CITES", {"n": 1})
    pack.edges[0]["properties"]["note"] = "고침"
    own = {"source_id": "l", "label": "직접", "target_id": "o"}
    pack.edges.append(own)
    del pack.edges[1]
    pack.ev("e", "d", "근거", "본문")
    pack.validate()
    assert pack.edges[0]["properties"] == {"note": "고침"} and pack.edges[-1] is own
    assert _written(pack) == {("p", "constrains", "l"), ("p", "cites", "e"), ("l", "직접", "o")}


@pytest.mark.parametrize("label, target, counted", [
    ("AUTHORED", "e", "AUTHORED → EVIDENCED_BY"), ("COMPLIES_WITH", "d", "COMPLIES_WITH → EVIDENCED_BY"),
    ("supports", "e", None), ("cites", "e", None), ("SUPPORTED_BY", "e", None), ("HAS_EVIDENCE", "e", None),
    ("contradicts", "e", None),
])
def test_a_label_that_changed_its_meaning_is_counted(pack, capsys, label, target, counted):
    pack.ev("e", "d", "근거", "본문")
    pack.edge("c", target, label)
    for out in (_saved(pack, capsys), (pack.validate(), capsys.readouterr().out)[1]):
        assert ("뜻이 바뀐 라벨 1건" in out) is bool(counted), out
        assert counted is None or f"claim→evidence  {counted}" in out


def test_a_citation_of_a_resource_without_evidence_is_counted(pack, capsys):
    pack.edge("p", "d", "CITES")
    pack.edge("p", "l", "constrains")
    out = _saved(pack, capsys)
    # 같은 라벨은 정규화 목록에도 나오므로 이 목록의 머리도 본다.
    assert "뜻이 바뀐 라벨 1건" in out and "policy→resource  CITES → classifies" in out
    pack.ev("e", "d", "근거", "본문")
    assert "뜻이 바뀐 라벨" not in _saved(pack, capsys)


def test_the_tables_have_no_other_label_with_two_targets():
    """근거로 가도, 자료로 가도 문법에 맞는 라벨은 근거를 뜻하는 CITES뿐이다. 그래서 근거를 먼저 본다."""
    from opencrab.grammar.manifest import all_relations
    from opencrab.pack.normalize import LABEL_SPACE_OVERRIDE, REL_MAP

    labels = {*REL_MAP, *(key[0] for key in LABEL_SPACE_OVERRIDE), *(name.upper() for name in all_relations())}
    both = {(source, label) for source in "clop" for label in labels
            if all(Pack._fit(source, end, label, TYPE_SPACE[source], TYPE_SPACE[end]) for end in "ed")}
    assert both == {("p", "CITES")}
    assert resolve_edge("CITES", "policy", "resource")[1] == "classifies"
