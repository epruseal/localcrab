"""#1486: 검색하는 동안 다른 쓰기가 끝나도 요청한 공간 밖의 노드가 나오지 않는다."""

from __future__ import annotations

from collections import Counter

import pytest

from opencrab.ontology.query import _REFERENCE_MISSING, _ROWS_LIMIT
from tests._version_env import PACK
from tests.test_prepared_load import _outside, world  # noqa: F401
from tests.test_single_incremental_load import _node

WORD = "여과기"


@pytest.fixture
def loads(world):  # noqa: F811
    return world()


def _ask(dep, question=WORD, **options):
    answer = dep.mcp("ontology_query", question=question, **{"pack_ids": [PACK], "spaces": ["resource"], **options})
    assert "error" not in answer, answer
    return answer


def _told(answer):
    return {row["node_id"]: (row["text"], row["canonical"]["space"]) for row in answer["results"]}


def _during(loads, monkeypatch, name, write):
    """그 검색이 읽은 바로 뒤에 한 번 쓴다. 쓴 뒤에 받은 목록이 빈다."""
    real, waiting = getattr(loads.dep.hybrid, name), [write]

    def search(*args, **kw):
        found = real(*args, **kw)
        while waiting:
            _outside(loads, waiting.pop())
        return found
    monkeypatch.setattr(loads.dep.hybrid, name, search)
    return waiting


def _rows(space, *, chunk="", others=0):
    kind = {"resource": "Document", "evidence": "TextUnit", "claim": "Claim"}[space]
    text = f"{WORD} 뒤의 글" if space == "claim" else f"{WORD} 앞의 글"
    nodes = [_node("leaf", node_type=kind, space=space, label=text)]
    nodes += [_node(f"other{n}", node_type="Document", space="resource", label=f"{WORD} 다른 글 {n}") for n in range(others)]
    chunks = [{"id": "leaf", "text": f"{WORD} 원문 조각", "metadata": {"space": chunk, "node_id": "leaf"}}] if chunk else []
    return nodes, chunks


@pytest.mark.parametrize("rerank", [True, False])
@pytest.mark.parametrize("leg", ["_bm25_search_with_warnings", "_vector_search"])
def test_a_node_that_left_the_space_is_no_result(loads, monkeypatch, leg, rerank):
    loads(*_rows("resource", others=1), prepared=False)
    options = {"use_rerank": rerank, **({"use_bm25": False} if leg == "_vector_search" else {})}
    before = _ask(loads.dep, **options)
    assert {*_told(before)} == {"leaf", "other0"}
    waiting = _during(loads, monkeypatch, leg, lambda: loads(*_rows("claim", others=1), prepared=False))
    during = _ask(loads.dep, **options)
    assert not waiting and {*_told(during)} == {"other0"} and not during["results"][0].get("relations")
    assert _told(_ask(loads.dep, **options)) == _told(during)
    # 공간을 정하지 않은 질의는 지금의 노드를 보인다.
    text, space = _told(_ask(loads.dep, spaces=None, **options))["leaf"]
    assert text.startswith(f"{WORD} 뒤의 글") and space == "claim"


@pytest.mark.parametrize("space, found", [("resource", True), ("evidence", True), ("evidence", False)])
def test_the_source_row_in_the_space_stays(loads, monkeypatch, space, found):
    """노드가 준 제목은 빠지고 원문 조각만 남는다. 조각을 찾은 검색이 없어도 근거 노드의 원문은 남는다(#1149)."""
    loads(*_rows(space, chunk=space), prepared=False)
    waiting = _during(loads, monkeypatch, "_bm25_search_with_warnings", lambda: loads(*_rows("claim", chunk=space), prepared=False))
    if not found:
        monkeypatch.setattr(loads.dep.vec, "query", lambda **_kw: [])
    during = _ask(loads.dep, spaces=[space], use_fts=found)
    assert not waiting
    [row] = during["results"]
    assert row["text"] == f"{WORD} 원문 조각" and "뒤의 글" not in str(row) and "앞의 글" not in str(row)
    if found:
        assert _told(_ask(loads.dep, spaces=[space])) == _told(during)


def test_a_neighbour_that_left_the_space_is_no_result(loads, monkeypatch):
    """``bud``는 관계로만 찾는다. 그래프 확장 뒤에 옮겨져도 나오지 않는다."""
    def nodes(space, kind):
        return [_node("anchor", label="zz-near 온실"), _node("bud", node_type=kind, space=space, label="이웃")], []
    loads(*nodes("resource", "Document"), prepared=False)
    edge = loads.dep.mcp("ontology_add_edge", from_id="anchor", from_space="resource", relation="cites", to_id="bud",
                         to_space="resource", pack_id=PACK)
    assert "error" not in edge, edge
    real = loads.dep.vec.query
    monkeypatch.setattr(loads.dep.vec, "query", lambda **kw: [hit for hit in real(**kw) if hit["id"] == "anchor"])
    before = {row["node_id"]: row["source"] for row in _ask(loads.dep, "zz-near")["results"]}
    assert before.keys() == {"anchor", "bud"} and before["bud"] == "graph"
    waiting = _during(loads, monkeypatch, "_graph_expand", lambda: loads(*nodes("claim", "Claim"), prepared=False))
    assert {*_told(_ask(loads.dep, "zz-near"))} == {"anchor"} and not waiting


def test_the_answer_reads_each_node_once_and_adds_no_limit_line(loads, monkeypatch):
    loads(*_rows("resource", others=59), prepared=False)
    reads, real = Counter(), loads.dep.graph.get_node_by_id_scoped

    def read(key, *args, **kw):
        reads[key] += 1
        return real(key, *args, **kw)
    monkeypatch.setattr(loads.dep.graph, "get_node_by_id_scoped", read)
    options = {"include_canonical_ids": False, "limit": 60, "use_rerank": False}
    line = _ROWS_LIMIT.partition("{")[0]
    before = _ask(loads.dep, **options)
    assert len(before["results"]) == 60 and set(reads.values()) == {1}
    monkeypatch.setattr("opencrab.ontology.query._SAME_SEARCH", 100)  # 검색마다 60행에서 멈추게 한다.
    assert not [w for w in _ask(loads.dep, **options).get("warnings", []) if line in w]
    waiting = _during(loads, monkeypatch, "_bm25_search_with_warnings", lambda: loads(*_rows("claim", others=59), prepared=False))
    reads.clear()
    during = _ask(loads.dep, **options)
    assert not waiting and len(during["results"]) == 59 and set(reads.values()) == {1}
    assert not [w for w in during.get("warnings", []) if line in w]


@pytest.mark.parametrize("world", ["single"], indirect=True)
def test_a_query_at_a_time_keeps_what_the_search_found(loads, monkeypatch):
    """시각을 정한 질의는 지금의 노드로 바꾸지 않으므로 거르지도 않는다(#1371)."""
    loads(*_rows("resource"), prepared=False)
    waiting = _during(loads, monkeypatch, "_bm25_search_with_warnings", lambda: loads(*_rows("claim"), prepared=False))
    during = _ask(loads.dep, valid_at="2030-01-01")
    assert not waiting and [row["text"] for row in during["results"]] == [f"{WORD} 앞의 글"]


def _pair(first, second, chunk=""):
    """글이 같아 한 자리에 접히는 두 노드. 옮겨진 노드에만 제목이 새로 생긴다."""
    text = f"{WORD} 같은 글"
    kinds = {"resource": "Document", "evidence": "TextUnit", "claim": "Claim"}
    nodes = [_node(name, node_type=kinds[space], space=space, **({} if chunk else {"text": text}),
                   **({"title": f"{name} 새 제목"} if space == "claim" else {})) for name, space in (("a", first), ("b", second))]
    return nodes, [{"id": name, "text": text, "metadata": {"space": chunk, "node_id": name}} for name in "ab" if chunk]


@pytest.mark.parametrize("chunk", ["", "resource"])
@pytest.mark.parametrize("moved", ["first", "member"])
def test_a_folded_node_that_left_the_space_gives_nothing(loads, monkeypatch, moved, chunk):
    """대표가 빠지면 접힌 구성원이 그 자리에 선다. 구성원이 빠지면 제목도 나오지 않는다."""
    loads(*_pair("resource", "resource", chunk), prepared=False)
    [before] = _ask(loads.dep)["results"]
    [member] = before["metadata"]["folded_duplicates"]["members"]
    gone, left = (before, member) if moved == "first" else (member, before)
    spaces = ["claim" if name == gone["node_id"] else "resource" for name in "ab"]
    # 노드의 글이 아니라 벡터만 찾게 해, 결과를 만들 때 노드를 읽게 한다.
    waiting = _during(loads, monkeypatch, "_vector_search", lambda: loads(*_pair(*spaces, chunk), prepared=False))
    [during] = _ask(loads.dep, use_bm25=False)["results"]
    assert not waiting and "새 제목" not in str(during)
    if chunk:  # 원문 조각은 공간 안에 있으므로 둘 다 남는다.
        assert during["node_id"] == before["node_id"] and during["metadata"]["folded_duplicates"]["count"] == 1
    else:
        assert during["node_id"] == left["node_id"] and "folded_duplicates" not in during["metadata"]
        assert during["score"] == pytest.approx(before["score"], abs=0.05)


def test_a_folded_member_adds_no_read(loads, monkeypatch):
    """낱말 검색이 찾은 구성원은 이미 속성이 있다. 대표 자리에 설 때만 노드를 읽는다."""
    loads(*_pair("resource", "resource"), prepared=False)
    reads, real = [], loads.dep.graph.get_node_by_id_scoped
    monkeypatch.setattr(loads.dep.graph, "get_node_by_id_scoped", lambda key, *args, **kw: reads.append(key) or real(key, *args, **kw))
    options = {"include_canonical_ids": False}
    [first] = _ask(loads.dep, **options)["results"]
    assert first["metadata"]["folded_duplicates"]["count"] == 1 and reads == [first["node_id"]]
    # 둘 다 옮겨지면 구성원도 읽고, 찾은 때의 글로 자리를 채우지 않는다.
    waiting = _during(loads, monkeypatch, "_bm25_search_with_warnings", lambda: loads(*_pair("claim", "claim"), prepared=False))
    assert _ask(loads.dep, **options)["results"] == [] and not waiting


def test_only_the_source_row_of_an_outside_node_speaks(loads):
    """쓰기가 없어도 행은 공간 안에, 노드는 밖에 있을 수 있다. 노드의 제목은 경고를 없애지 않고 관계도 붙지 않는다."""
    rows = [{"id": "leaf", "text": f"{WORD} 보관 원문", "metadata": {"space": "resource", "node_id": "leaf"}}]
    loads([_node("leaf", node_type="Claim", space="claim", title="제72조(보관)"),
           _node("far", node_type="Document", space="resource", label="먼 것")], rows, prepared=False)
    edge = loads.dep.mcp("ontology_add_edge", from_id="far", from_space="resource", relation="states", to_id="leaf",
                         to_space="claim", pack_id=PACK)
    assert "error" not in edge, edge
    answer = _ask(loads.dep, f"{WORD} 제72조 보관", limit=10)
    [row] = [row for row in answer["results"] if row["node_id"] == "leaf"]
    assert row["text"] == f"{WORD} 보관 원문" and not row.get("relations")
    line = _REFERENCE_MISSING.partition("{")[0]
    assert [w for w in answer["warnings"] if w.startswith(line) and "72" in w], answer.get("warnings")
    whole = _ask(loads.dep, f"{WORD} 제72조 보관", limit=10, spaces=None)
    assert not [w for w in whole.get("warnings", []) if w.startswith(line)]
    assert next(row for row in whole["results"] if row["node_id"] == "leaf")["relations"]


@pytest.mark.parametrize("member", [False, True])
@pytest.mark.parametrize("space, spaces, told", [("claim", ["resource"], True), ("resource", ["resource"], False), ("claim", None, False)])
def test_a_source_row_outside_the_space_does_not_answer_a_number(loads, monkeypatch, space, spaces, told, member):
    """번호가 그 원문에만 있고 결과는 원문을 보이지 못하면 경고가 나온다. 접힌 구성원의 원문도 같다(#1505)."""
    nodes = [_node(name, label=f"{WORD} 보관", text=f"{WORD} 보관") for name in ("leaf", "twin")[:1 + member]]
    row = {"id": "leaf", "text": "제72조(보관)", "metadata": {"space": space, "node_id": "leaf"}}
    loads(nodes, [row], prepared=False)
    monkeypatch.setattr(loads.dep.vec, "query", lambda **_kw: [])  # 노드만 찾고 원문은 찾지 못한 질의다.
    answer = _ask(loads.dep, f"{WORD} 제72조 보관", limit=10, spaces=spaces, use_fts=False)
    [shown] = answer["results"]
    assert "제72조" not in str(shown) and shown["metadata"].get("folded_duplicates", {}).get("count", 0) == member
    line = _REFERENCE_MISSING.partition("{")[0]
    assert bool([w for w in answer.get("warnings", []) if w.startswith(line) and "72" in w]) == told


@pytest.mark.parametrize("kind, stays", [("Claim", False), ("Document", True), ("Unknown", True), (None, True)])
def test_a_node_without_a_stored_space_has_the_one_of_its_type(loads, monkeypatch, kind, stays):
    """종류로도 공간을 알 수 없거나 노드를 읽지 못하면(``None``) 찾은 대로 둔다."""
    loads(*_rows("resource"), prepared=False)
    real = loads.dep.graph.get_node_by_id_scoped

    def read(key, *args, **kw):
        node = real(key, *args, **kw)
        return kind and {**{name: value for name, value in node.items() if name != "space"}, "node_type": kind}
    monkeypatch.setattr(loads.dep.graph, "get_node_by_id_scoped", read)
    assert bool(_ask(loads.dep)["results"]) is stays
