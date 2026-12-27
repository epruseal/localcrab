"""적재 요약이 쓰지 않은 행과 필드, 그 까닭을 이름과 함께 말한다 (#1168).

합성 자료만 쓴다. 저장 모드는 다섯 파일, 단일 SQLite, PostgreSQL이다.
"""

from __future__ import annotations

from collections import Counter

import pytest

from opencrab.auth import principal_scope
from opencrab.pack import load as pack_load
from opencrab.pack.gates.dangling import check_pack
from opencrab.pack.gates.grammar_fit import predict_grammar_fit
from opencrab.pack.gates.relations import count_rows
from tests.test_load_receipts import load, mode  # noqa: F401 -- fixture
from tests.test_single_incremental_load import PACK, _chunk, _edge, _node, _write_jsonl


def _incremental(load, rows):  # noqa: F811
    env, path, live = load.env, load._file(rows), load.live()
    with principal_scope(env.principal):
        return pack_load.load_nodes_incremental(
            PACK, path, env.builder, load.id_map, live["nodes"], env.graph, env.docs, live["doc_node_spaces"],
            vec=env.vec, sql=env.sql)


def _chunks(load, rows, mode):  # noqa: F811
    """(새로 쓰거나 바꾼 수, 그대로인 수, err)"""
    env, path = load.env, load._file(rows)
    live = load.live() if mode == "incremental" else None
    with principal_scope(env.principal):
        if live is None:
            ok, err = pack_load.load_chunks(PACK, path, env.vec, env.docs, sql=env.sql)
            return ok, 0, err
        new, text, meta, same, err, *_ = pack_load.load_chunks_incremental(
            PACK, path, env.vec, env.docs, live["chunks"], sql=env.sql)
        return new + text + meta, same, err


def _stored_node(load, node_id):  # noqa: F811
    return load.live()["nodes"][node_id][2]


# ───────────────────── 1. 버린 최상위 필드 ─────────────────────


def test_a_dropped_field_of_an_edge_is_named(load, capsys):  # noqa: F811
    assert load.nodes([_node("a1"), _node("a2"), _node("a3")]) == (3, 0, 0)
    counters: Counter = Counter()
    rows = [{**_edge("e1", "a1", "a2"), "confidence": 0.9}, {**_edge("e2", "a2", "a3"), "confidence": 0.5, "note": "x"}]
    assert load.edges(rows, counters=counters) == (2, 0, 0)
    assert "엣지 행의 최상위 필드를 저장하지 않았다(properties에 넣는다): confidence x2; note x1" in capsys.readouterr().out
    assert counters["unread_fields"] == 3


def test_a_dropped_field_of_a_chunk_is_named(load, mode, capsys):  # noqa: F811
    rows = [{**_chunk(11), "page": 3, "source_url": "https://example.org/a"}, {**_chunk(12), "page": 4}]
    assert _chunks(load, rows, mode) == (2, 0, 0)
    assert "청크 행의 최상위 필드를 저장하지 않았다(metadata에 넣는다): page x2; source_url x1" in capsys.readouterr().out


def test_another_name_of_a_key_is_dropped_only_when_the_key_says_otherwise(load, capsys):  # noqa: F811
    assert load.nodes([_node("a1"), _node("a2"), _node("a3")]) == (3, 0, 0)
    capsys.readouterr()
    rows = [{"id": "e1", "from_id": "a1", "to_id": "a2", "relation": "CITES"},
            {**_edge("e2", "a2", "a3"), "from_id": "a2", "relation": "CITES"}]
    assert load.edges(rows) == (2, 0, 0)
    out = capsys.readouterr().out
    assert "최상위 필드" not in out and "다른 이름" not in out
    assert load.edges([{**_edge("e2", "a2", "a3"), "relation": "SUPPORTS"}]) == (1, 0, 0)
    out = capsys.readouterr().out
    assert "엣지 행의 다른 이름을 읽지 않았다: relation(label의 값과 다르다) x1" in out and "properties에" not in out


def test_long_names_that_look_alike_are_all_counted(load, capsys):  # noqa: F811
    assert load.nodes([_node("a1"), _node("a2")]) == (2, 0, 0)
    assert load.edges([{**_edge("e1", "a1", "a2"), "x" * 90: 1, "x" * 91: 1}]) == (1, 0, 0)
    assert f"{'x' * 80} x2" in capsys.readouterr().out


def test_the_gate_refuses_a_field_that_the_loader_drops(tmp_path):
    def judge(edge=None, chunk=None):
        folder = tmp_path / f"p{len(list(tmp_path.iterdir()))}"
        folder.mkdir()
        _write_jsonl(folder / "nodes.jsonl", [_node("a1"), _node("c1", space="evidence", node_type="Evidence")])
        _write_jsonl(folder / "edges.jsonl", [{**_edge("e1", "c1", "a1"), **(edge or {})}])
        _write_jsonl(folder / "chunks.jsonl", [{**_chunk(1), **(chunk or {})}])
        return check_pack(folder)["reasons"]

    assert judge() == []
    assert judge(edge={"properties": {"confidence": 0.9}}, chunk={"metadata": {"page": 3}}) == []
    [reason] = judge(edge={"confidence": 0.9})
    assert "엣지 행 1줄" in reason and "'confidence'" in reason
    [reason] = judge(edge={"relation": "SUPPORTS"})
    assert "'relation'" in reason and "'label'의 값과 다르다" in reason
    [reason] = judge(chunk={"page": 3})
    assert "청크 행 1줄" in reason and "'page'" in reason


# ───────────────────── 2. 값의 거부 ─────────────────────


@pytest.mark.parametrize("name,value", [("id", "other"), ("node_id", "other"), ("node_type", "Concept"),
                                        ("space", 3)])
def test_a_node_with_a_reserved_property_names_it(load, mode, capsys, name, value):  # noqa: F811
    assert load.nodes([_node("a1"), _node("bad", properties={name: value})], mode) == (1, 1, 0)
    out = capsys.readouterr().out
    assert f"노드 거부 1건: 예약된 속성 이름 `{name}` x1" in out
    assert "grammar" not in out


def test_an_edge_with_a_reserved_property_is_not_a_grammar_violation(load, capsys):  # noqa: F811
    assert load.nodes([_node("a1"), _node("a2"), _node("k1", space="concept", node_type="Concept")]) == (3, 0, 0)
    rows = [{**_edge("e1", "a1", "a2"), "properties": {"relation": "인용"}}, _edge("e2", "k1", "a1")]
    assert load.edges(rows) == (0, 2, 0)
    assert Counter(key[0] for key in load.reasons.elements()) == {"예약된 속성 이름 `relation`": 1, "grammar 위반": 1}
    assert "예약된 속성 이름 `relation` CITES" in capsys.readouterr().out


def test_a_row_of_another_pack_is_an_identity_conflict_in_every_mode(load, mode, capsys):  # noqa: F811
    """다른 팩의 노드 id를 쓰는 노드와, 그 노드로 가는 엣지. 저장소 fixture가 다른 팩의 노드를 넣어 둔다."""
    env = load.env
    row = env.graph.get_nodes_by_id("o1")
    assert row, "fixture의 다른 팩 노드"
    assert load.nodes([_node("a1"), _node("o1")], mode) == (1, 1, 0)
    assert "노드 거부 1건: 신원 충돌 x1" in capsys.readouterr().out
    assert load.edges([_edge("e1", "a1", "o1")]) == (0, 1, 0)
    assert {key[0] for key in load.reasons} == {"신원 충돌"}


# ───────────────────── 3. id가 같은 노드 행 ─────────────────────


def test_the_first_node_row_stays_however_often_it_is_loaded(load, capsys):  # noqa: F811
    rows = [_node("a1", properties={"note": "첫째"}), _node("a1", properties={"note": "둘째"}), _node("a2")]
    results = []
    for _ in range(4):
        results.append(_incremental(load, rows))
        assert _stored_node(load, "a1")["note"] == "첫째"
        assert "id가 같고 내용이 다른 노드 행 1건을 쓰지 않았다(id마다 첫 행만 쓴다): a1" in capsys.readouterr().out
    assert results[0][:5] == (2, 0, 0, 0, 1)
    assert [tuple(result[:5]) for result in results[1:]] == [(0, 0, 2, 0, 1)] * 3
    assert {(r.repeated_same, r.repeated_other, r.ingest_err) for r in results} == {(0, 1, 1)}


def test_a_full_load_writes_the_first_node_row_only(load, capsys):  # noqa: F811
    rows = [_node("a1", properties={"note": "첫째"}), _node("a1", space="concept", node_type="Concept"), _node("a2")]
    assert load.nodes(rows) == (2, 0, 1)
    assert _stored_node(load, "a1")["note"] == "첫째" and load.id_map["a1"] == ("resource", "Document")
    out = capsys.readouterr().out
    assert "내용이 다른 노드 행 1건" in out and "저장된 노드와 내용이 다르다" not in out


def test_a_node_row_that_repeats_the_first_is_passed_over(load, mode, capsys):  # noqa: F811
    rows = [_node("a1", properties={"x": 1, "y": 2}), _node("a1", properties={"y": 2, "x": 1})]
    assert load.nodes(rows, mode) == (1, 0, 0)
    out = capsys.readouterr().out
    assert "앞 행과 같은 노드 행 1건을 넘어갔다" in out and "쓰지 않았다" not in out


@pytest.mark.parametrize("second", [{"owner_id": "someone-else"}, {"space": "resource"}, {"id": "a1"}])
def test_a_value_that_the_server_sets_does_not_make_another_row(load, mode, second):  # noqa: F811
    assert load.nodes([_node("a1"), _node("a1", properties=second)], mode) == (1, 0, 0)


@pytest.mark.parametrize("reserved", ["ver:x"])
def test_a_repeated_reserved_id_is_judged_like_another_id(load, mode, reserved):  # noqa: F811
    rows = [_node(reserved), _node(reserved), _node(reserved, space="concept", node_type="Concept")]
    assert load.nodes(rows, mode) == (0, 1, 1)
    assert load.id_map[reserved] == ("resource", "Document")


def test_a_repeated_row_does_not_make_the_finalizer_delete_the_first(load):  # noqa: F811
    env, chunks = load.env, [_chunk(11), _chunk(11, "나중 글"), _chunk(12)]
    nodes = [_node("a1"), _node("a1", label="다른 이름"), _node("a2")]
    for _ in range(2):
        live = load.live()
        result = _incremental(load, nodes)
        load.edges([_edge("e1", "a1", "a2")])
        with principal_scope(env.principal):
            loaded = pack_load.load_chunks_incremental(
                PACK, load._file(chunks), env.vec, env.docs, live["chunks"], sql=env.sql)
            pack_load.incremental_finalize(
                PACK, env.graph, env.docs, env.vec, live, result[5], loaded[5], load.applied, True, 2, 2, sql=env.sql)
        stored = load.live()
        assert {"a1", "a2"} <= set(stored["nodes"]) and {"c11", "c12"} <= set(stored["chunks"])
        assert stored["chunks"]["c11"][0] == "본문 11"


def test_the_grammar_gate_takes_the_first_row_too():
    nodes = [_node("a1"), _node("a2"), _node("a2", space="concept", node_type="Concept")]
    assert predict_grammar_fit(nodes, [_edge("e1", "a1", "a2")])["pass"]


@pytest.mark.parametrize("space", [[], {}])
def test_the_gate_keeps_evidence_that_the_loader_reclassifies(load, space):  # noqa: F811
    nodes = [_node("e", space=space, node_type="TextEvidence"), _node("c", space="claim", node_type="Claim")]
    edges = [_edge("link", "e", "c") | {"label": "supports"}]
    fit = predict_grammar_fit(nodes, edges)
    assert load.nodes(nodes) == (2, 0, 0)
    assert load.edges(edges) == (1, 0, 0)
    assert (fit["pass"], fit["skipped_nodes"], fit["missing_endpoint"]) == (True, 0, 0)


@pytest.mark.parametrize("space", [[], {}])
def test_a_reclassified_first_row_still_decides_the_edge(load, space):  # noqa: F811
    nodes = [_node("e", space=space, node_type="TextEvidence"), _node("e", space="concept", node_type="Concept"),
             _node("k", space="concept", node_type="Concept")]
    edges = [_edge("link", "e", "k") | {"label": "related_to"}]
    fit = predict_grammar_fit(nodes, edges)
    assert load.nodes(nodes) == (2, 0, 1)
    assert load.edges(edges) == (0, 1, 0)
    assert (fit["pass"], fit["skipped_nodes"], fit["violations"]) == (False, 0, 1)
    assert fit["violations_detail"][0]["from_space"] == "evidence"


def test_the_row_after_a_refused_row_is_not_written(load, mode):  # noqa: F811
    """첫 행이 거부되면 관계 게이트와 적재기 모두 같은 id의 다음 행을 쓰지 않는다."""
    rows = [_node("a1", node_type="CrawlRun"), _node("a2"), _node("a1")]
    _, stored = count_rows(rows, [])
    before = set(load.live()["nodes"])
    assert load.nodes(rows, mode) == (1, 1, 1)
    assert set(stored) == set(load.live()["nodes"]) - before == {"a2"}


# ───────────────────── 4. id가 같은 청크 행 ─────────────────────


@pytest.mark.parametrize("second", [_chunk(11, "나중 글"), {**_chunk(11), "metadata": {"page": 2}}],
                         ids=["text", "metadata"])
def test_another_chunk_of_the_same_id_is_an_error_with_its_id(load, mode, capsys, second):  # noqa: F811
    assert _chunks(load, [_chunk(11), second, _chunk(12)], mode) == (2, 0, 1)
    assert "id가 같고 내용이 다른 청크 행 1건을 쓰지 않았다(id마다 첫 행만 쓴다): c11" in capsys.readouterr().out
    assert load.live()["chunks"]["c11"][0] == "본문 11"
    if mode == "incremental":
        assert _chunks(load, [_chunk(11), second, _chunk(12)], mode) == (0, 2, 1)


def test_a_chunk_that_says_the_default_space_is_the_same_row(load, mode):  # noqa: F811
    assert _chunks(load, [_chunk(11), {**_chunk(11), "metadata": {"space": "evidence"}}], mode) == (1, 0, 0)


def test_a_repeated_reserved_chunk_with_another_text_is_not_called_the_same(load, mode, capsys):  # noqa: F811
    rows = [{**_chunk(11), "id": "ver:x"}, {**_chunk(11, "다른 글"), "id": "ver:x"}]
    assert _chunks(load, rows, mode)[0] == 0
    out = capsys.readouterr().out
    assert "내용이 다른 청크 행 1건" in out and "앞 행과 같은" not in out


def test_a_chunk_row_that_repeats_the_first_is_passed_over(load, mode, capsys):  # noqa: F811
    assert _chunks(load, [_chunk(11), _chunk(11), _chunk(12)], mode) == (2, 0, 0)
    out = capsys.readouterr().out
    assert "앞 행과 같은 청크 행 1건을 넘어갔다" in out and "쓰지 않았다" not in out


# ───────────────────── 5. 전량 적재가 바꾸지 않는 노드 ─────────────────────


def test_a_full_load_says_that_it_does_not_change_a_stored_node(load, capsys):  # noqa: F811
    assert load.nodes([_node("a1"), _node("a2")]) == (2, 0, 0)
    changed = [_node("a1", label="바뀐 이름"), _node("a2")]
    capsys.readouterr()
    assert load.nodes(changed) == (1, 0, 1)
    assert ("저장된 노드와 내용이 다르다 1건. 전량 적재는 저장된 노드를 바꾸지 않는다. 증분으로 적재한다"
            in capsys.readouterr().out)
    assert _stored_node(load, "a1")["title"] == "노드 a1"
    assert _incremental(load, changed)[:5] == (0, 1, 1, 0, 0)
    assert _stored_node(load, "a1")["title"] == "바뀐 이름"


# ───────────────────── 바른 팩 ─────────────────────


def test_a_sound_pack_has_no_new_line_in_its_summary(load, mode, capsys):  # noqa: F811
    for _ in range(2):
        assert load.nodes([_node("a1", properties={"note": "x"}), _node("a2")], mode) == (2, 0, 0)
        assert load.edges([_edge("e1", "a1", "a2")]) == (1, 0, 0)
        assert _chunks(load, [_chunk(11), _chunk(12)], mode)[2] == 0
    out = capsys.readouterr().out
    for text in ("거부", "최상위", "다른 이름", "앞 행", "내용이 다", "skip/err"):
        assert text not in out
