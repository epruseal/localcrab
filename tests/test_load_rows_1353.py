"""모양이 틀린 행은 앞 묶음과 감사 행을 쓰기 전에 찾는다."""

import json
from contextlib import nullcontext

import pytest

from opencrab.auth import principal_scope
from opencrab.pack import load as loader
from opencrab.pack.gates.dangling import check_pack
from opencrab.pack.gates.grammar_fit import predict_grammar_fit
from opencrab.pack.gates.score import grade_pack
from opencrab.pack.jsonl_io import seal_jsonl
from opencrab.pack.normalize import RowError, row_error
from opencrab.pack.schema import PackSchemaError
from tests.test_issue1197_load_audit import _incremental, _load_rows
from tests.test_load_receipts import load, mode  # noqa: F401
from tests.test_pack_gates_score import _base, _ge
from tests.test_single_incremental_load import OTHER, PACK, _chunk, _edge, _node, _write_jsonl

EDGE = _edge("link", "a", "b")
CHUNK = dict(_chunk(11), document_id="a", metadata={"evidence_index": 1})
EMPTY = ([], "", 0, False)
BAD = {
    "nodes": [(None, "객체"), (["x"], "객체"), ({}, "id"), ({"id": []}, "id"),
              (_node("x", space=[]), "space"), (_node("x", node_type=[]), "node_type"),
              (_node("x", node_type=[], properties=["표식"]), "node_type"),
              (_node("x", properties=["표식"]), "properties")],
    "edges": [(None, "객체"), ([], "객체"), (dict(EDGE, label=7), "label"), (dict(EDGE, label=[]), "label"),
              (dict(EDGE, label=0), "label"), (dict(EDGE, label=["x"], properties=["표식"]), "label"),
              (dict(EDGE, source_id=["a"]), "source_id"), (dict(EDGE, target_id=""), "target_id"),
              (dict(EDGE, target_id=[], label=7, properties=["표식"]), "target_id"),
              ({"source_id": "a", "label": "CITES"}, "target_id"), (dict(EDGE, properties=["표식"]), "properties")],
    "chunks": [([], "객체"), ({}, "id"), (dict(CHUNK, id=3), "id"), ({"id": "x"}, "text"),
               (dict(CHUNK, metadata=["표식"]), "metadata")],
}


@pytest.mark.parametrize("kind", BAD)
def test_gates_find_each_bad_row(tmp_path, kind):
    rows = {"nodes": [_node("a"), _node("b"), _node("c11", space="evidence", node_type="Evidence")],
            "edges": [EDGE], "chunks": [CHUNK]}
    for name, group in rows.items():
        _write_jsonl(tmp_path / f"{name}.jsonl", group)
    assert check_pack(tmp_path)["ok"] and grade_pack(tmp_path)["sections"]["integrity"] == 15
    cases = BAD[kind].copy()
    if kind == "chunks":
        cases.extend((dict(CHUNK, text=value), "text") for value in (7, ["x"]))
    for bad, field in cases:
        changed = [*rows[kind], bad] if kind == "nodes" else [bad]
        _write_jsonl(tmp_path / f"{kind}.jsonl", changed)
        report = check_pack(tmp_path)
        assert not report["ok"] and not check_pack(tmp_path, ev_lt_ok=True)["ok"]
        score = grade_pack(tmp_path)
        assert score["sections"]["integrity"] < 15
        if field in ("properties", "label", "node_type", "space", "source_id", "target_id"):
            assert score["sections"]["integrity"] == 12
        if field in ("properties", "metadata", "label", "text"):
            for messages in (report["reasons"], score["gaps"]):
                assert any(field in line and f"{len(changed)}행" in line for line in messages)
        fit = predict_grammar_fit(changed if kind == "nodes" else rows["nodes"],
                                  changed if kind == "edges" else rows["edges"])
        assert fit["skipped_nodes"] == int(kind == "nodes" and field != "properties")
        if kind != "edges" or field == "properties":
            expected = (0, 0, 1, True)
        elif field in ("source_id", "target_id"):
            expected = (0, 1, 0, False)
        elif field == "label" and not bad["label"]:
            # 바탕은 0과 빈 목록을 빈 라벨로 읽어 문법 위반으로 센다.
            expected = (0, 0, 1, False)
        else:
            expected = (1, 0, 0, True)
        assert (fit["skipped_edges"], fit["missing_endpoint"], fit["total_edges"], fit["pass"]) == expected


def test_prediction_skips_bad_aliases_and_counts_missing_nodes_separately():
    edges = [{"from_id": "a", "to_id": "b", "relation": 7}, {"from_id": [], "to_id": "b"},
             EDGE, dict(EDGE, target_id="absent", label=7)]
    result = predict_grammar_fit([_node("a"), _node("b")], iter(edges))
    assert (result["skipped_edges"], result["total_edges"], result["missing_endpoint"]) == (1, 1, 2)
    assert not result["pass"] and result["detail"].endswith("엣지 건너뜀 1건")


def test_prediction_keeps_readable_rows_with_bad_properties():
    nodes = [_node("a", properties=["표식"]), _node("b")]
    edges = [dict(EDGE, properties=[1]), dict(EDGE, label="unknown", properties=[1])]
    result = predict_grammar_fit(nodes, edges)
    assert (result["skipped_nodes"], result["skipped_edges"], result["missing_endpoint"]) == (0, 0, 0)
    assert (result["total_edges"], result["violations"], result["pass"]) == (2, 1, False)


def test_empty_alias_cannot_hide_a_bad_label(load):  # noqa: F811
    nodes = [_node("a"), _node("b"), _node("c")]
    sibling = _edge("other", "a", "c")
    _incremental(load, nodes, [EDGE, sibling], [CHUNK])
    live = load.live()
    with pytest.raises(PackSchemaError, match="label"):
        _incremental(load, nodes, [dict(EDGE, label=[], relation=None), sibling], [CHUNK])
    for value in ([], {}, 0, False):
        for alias in ({}, {"relation": None}, {"relation": ""}):
            bad = dict(EDGE, label=value, **alias)
            assert row_error("edge", bad) == RowError.LABEL
            with pytest.raises(PackSchemaError, match="label"):
                load.edges([bad, sibling], replace_changed=True)
        for label in ("", None):
            assert row_error("edge", dict(EDGE, label=label, relation=value)) == RowError.LABEL
        assert load.edges([dict(EDGE, label=value, relation="CITES")]) == (1, 0, 0)
    assert load.live() == live


def test_absent_or_blank_labels_still_skip(load):  # noqa: F811
    assert load.nodes([_node("a"), _node("b")]) == (2, 0, 0)
    bare = {"source_id": "a", "target_id": "b"}
    edges = [{**bare, **label, **alias} for label in ({}, {"label": None}, {"label": ""})
             for alias in ({}, {"relation": None}, {"relation": ""})]
    assert load.edges(edges) == (0, len(edges), 0)


def test_present_endpoint_takes_precedence_over_alias(tmp_path):
    _write_jsonl(tmp_path / "nodes.jsonl", [_node("a"), _node("b")])
    path = tmp_path / "edges.jsonl"
    alias = {"from_id": "a", "to_id": "b", "label": "CITES"}
    _write_jsonl(path, [alias])
    assert check_pack(tmp_path)["ok"]
    for key in ("source_id", "target_id"):
        for value in ("", None, [], False, 0):
            _write_jsonl(path, [{**alias, key: value}])
            assert check_pack(tmp_path)["reasons"] == ["dangling>0"]
            assert grade_pack(tmp_path)["sections"]["integrity"] == 12


def test_empty_values_match_empty_objects_in_both_gates(tmp_path):
    nodes = _base(evidence=120)
    edges = [_ge(f"{space}{i}", f"{space}{i}", f"evidence{i}")
             for space in ("policy", "claim", "lever", "outcome") for i in range(4)]

    def score_for(value):
        nodes[0]["properties"] = edges[0]["properties"] = value
        chunks = [dict(CHUNK, id=f"evidence{i}", document_id=f"resource{i % 4}", metadata=value) for i in range(120)]
        for name, rows in (("nodes", nodes), ("edges", edges), ("chunks", chunks)):
            _write_jsonl(tmp_path / f"{name}.jsonl", rows)
        assert check_pack(tmp_path)["ok"]
        return grade_pack(tmp_path)

    # 빈 객체에도 evidence_index 미부여 감점은 있다.
    baseline = score_for({})
    assert baseline["total"] >= 90 and baseline["sections"]["integrity"] == 12
    for value in EMPTY:
        assert score_for(value) == baseline


def test_empty_values_load_and_survive_incremental_finalize(load):  # noqa: F811
    nodes = [_node("b")] + [_node(f"a{i}", properties=value) for i, value in enumerate(EMPTY)]
    edges = [dict(_edge(f"e{i}", f"a{i}", "b"), properties=value) for i, value in enumerate(EMPTY)]
    chunks = [dict(_chunk(i), metadata=value) for i, value in enumerate(EMPTY)]
    assert load.nodes(nodes) == (5, 0, 0)
    assert load.edges(edges) == (4, 0, 0)
    env = load.env
    with principal_scope(env.principal):
        assert loader.load_chunks(PACK, load._file(chunks), env.vec, env.docs, sql=env.sql) == (4, 0)
    # PostgreSQL의 준비 자료에는 이 파일에 없는 행이 있다. 첫 마감이 그 행만 지운다.
    stored, linked, texts, _ = _incremental(load, nodes, edges, chunks)
    assert stored[:5] == (0, 0, 5, 0, 0) and linked == (4, 0, 0)
    assert texts[:5] == (0, 0, 0, 4, 0)
    live = load.live()
    assert [len(live[name]) for name in ("nodes", "edges", "chunks")] == [5, 4, 4]
    final = _incremental(load, nodes, edges, chunks)[3]
    assert final["node_del"] == final["edge_del"] == final["chunk_del"] == 0
    assert load.live() == live


def test_invalid_text_does_not_hide_bad_metadata(load):  # noqa: F811
    env = load.env
    path, live = load._file([CHUNK, dict(_chunk(12), text=7, metadata=["표식"])]), load.live()
    with principal_scope(env.principal), pytest.raises(PackSchemaError, match=r"\.jsonl:2 metadata"):
        loader.load_chunks(PACK, path, env.vec, env.docs, batch_size=1, sql=env.sql)
    assert load.live() == live


@pytest.mark.parametrize("kind", BAD)
def test_no_write_before_the_last_shard(load, mode, kind, monkeypatch):  # noqa: F811
    env = load.env
    monkeypatch.setattr(loader, "EDGE_BATCH", 1)
    if kind == "edges":
        assert load.nodes([_node("a"), _node("b")]) == (2, 0, 0)

    def early_write(*args, **kwargs):
        pytest.fail("입력 거부 전에 쓰기를 준비했다.")

    # PostgreSQL은 디렉터리 식별자를 기록할 수 있다. 단일 SQLite는 쓰기 트랜잭션을 연다.
    monkeypatch.setattr(loader, "check_data_dir", early_write)
    monkeypatch.setattr(loader, "_loader_shared_entry", early_write)
    good = {"nodes": _node("first"), "edges": EDGE, "chunks": CHUNK}[kind]
    path = load.folder / f"{kind}.jsonl"
    _write_jsonl(load.folder / f"{kind}.00.jsonl", [good])
    last = load.folder / f"{kind}.01.jsonl"
    live, audit = load.live(), _load_rows(env)
    incremental = mode == "incremental"
    for bad, field in BAD[kind]:
        last.write_text("\n" + json.dumps(bad, ensure_ascii=False) + "\n" + json.dumps(good), encoding="utf-8")
        with principal_scope(env.principal), pytest.raises(PackSchemaError) as caught:
            if kind == "nodes" and incremental:
                loader.load_nodes_incremental(PACK, path, env.builder, load.id_map, live["nodes"], env.graph,
                                              env.docs, live["doc_node_spaces"], vec=env.vec, sql=env.sql)
            elif kind == "nodes":
                loader.load_nodes(PACK, path, env.builder, load.id_map)
            elif kind == "edges":
                loader.load_edges(PACK, path, env.builder, load.id_map, load.applied, replace_changed=incremental)
            elif incremental:
                loader.load_chunks_incremental(PACK, path, env.vec, env.docs, live["chunks"], batch_size=1, sql=env.sql)
            else:
                loader.load_chunks(PACK, path, env.vec, env.docs, batch_size=1, sql=env.sql)
        message = str(caught.value)
        assert f"{last.name}:2" in message and field in message and "표식" not in message
    assert not load.applied and "first" not in load.id_map
    assert load.live() == live and _load_rows(env) == audit


def test_unavailable_vector_store_still_checks_chunk_rows(load, monkeypatch):  # noqa: F811
    env = load.env
    if getattr(env, "shared", None) is not None:
        pytest.skip("단일 SQLite는 벡터 저장소가 필요하다.")
    monkeypatch.setattr(type(env.vec), "available", property(lambda _self: False))
    with principal_scope(env.principal), pytest.raises(PackSchemaError, match=r"\.jsonl:2 id"):
        loader.load_chunks(PACK, load._file([CHUNK, {}]), env.vec, env.docs, sql=env.sql)


def test_one_error_shows_only_the_first_five_locations(load):  # noqa: F811
    with pytest.raises(PackSchemaError) as caught:
        load.nodes([{}] * 7)
    message = str(caught.value)
    assert "총 7건" in message and ".jsonl:5" in message and ".jsonl:6" not in message


def test_deep_json_counts_with_other_row_errors(load):  # noqa: F811
    live, audit = load.live(), _load_rows(load.env)
    path = load._file([_node("first")])
    depth = 10_000
    with path.open("a", encoding="utf-8") as stream:
        stream.write("[" * depth + "]" * depth + "\n{}\n")
    with principal_scope(load.env.principal), pytest.raises(PackSchemaError) as caught:
        loader.load_nodes(PACK, path, load.env.builder, {})
    message = str(caught.value)
    assert "총 2건" in message and f"{path.name}:2 JSON을 읽을 수 없다" in message
    assert f"{path.name}:3 id" in message
    assert load.live() == live and _load_rows(load.env) == audit


@pytest.mark.parametrize("changed", [True, False])
def test_prepared_load_checks_the_tail_and_changed_files(load, changed):  # noqa: F811
    good = [_node("first"), _node("last")]
    bad = [good[0], _node("last", properties=[1])]
    env, path = load.env, load._file(good if changed else bad)
    item = loader.LoadInput(PACK, path, incremental=False)
    with principal_scope(env.principal), pytest.raises(PackSchemaError, match="properties"):
        with loader.prepared_load([item], builder=env.builder, lock=nullcontext, max_bytes=100_000 if changed else 1):
            if changed:
                _write_jsonl(path, bad)
            loader.load_nodes(PACK, path, env.builder, {})
    assert "first" not in load.live()["nodes"]


def _load_nodes(load, item):  # noqa: F811
    env = load.env
    if not item.incremental:
        return loader.load_nodes(item.pack_name, item.nodes_file, env.builder, {})
    live = load.live()
    return loader.load_nodes_incremental(item.pack_name, item.nodes_file, env.builder, {}, live["nodes"],
                                         env.graph, env.docs, live["doc_node_spaces"], vec=env.vec, sql=env.sql)


@pytest.mark.parametrize("case", ["invalid", "changed", "interrupted"])
def test_prepared_load_rejects_bad_source_ids_before_nodes(load, mode, monkeypatch, case):  # noqa: F811
    env, live, audit = load.env, load.live(), _load_rows(load.env)
    part = load.folder / "chunks.00.jsonl"
    chunks = load.folder / "chunks.jsonl"
    _write_jsonl(part, [CHUNK] if case == "changed" else [CHUNK, {}])
    seal_jsonl(chunks)
    item = loader.LoadInput(PACK, load._file([_node("first")]), chunks, mode == "incremental")
    read = loader.numbered_lines
    calls = []

    def lines(path):
        if path == chunks:
            calls.append(path)
        for line in read(path):
            yield line
            if path == chunks and case == "interrupted" and len(calls) == 1:
                raise OSError("처음 읽기를 중단했다.")

    def early_write(*args, **kwargs):
        pytest.fail("짝인 청크를 검사하기 전에 쓰기를 준비했다.")

    monkeypatch.setattr(loader, "numbered_lines", lines)
    with principal_scope(env.principal), loader.prepared_load([item], builder=env.builder, lock=nullcontext):
        if case == "changed":
            _write_jsonl(part, [CHUNK, {}])
            seal_jsonl(chunks)
        monkeypatch.setattr(loader, "check_data_dir", early_write)
        monkeypatch.setattr(loader, "_loader_shared_entry", early_write)
        with pytest.raises(PackSchemaError, match=r"chunks\.00\.jsonl:2 id"):
            _load_nodes(load, item)
    assert len(calls) == (1 if case == "invalid" else 2)
    assert load.live() == live and _load_rows(env) == audit


def test_changed_pair_uses_new_source_ids(load, mode):  # noqa: F811
    env = load.env
    nodes = load._file([_node("c11"), _node("c12")])
    chunks = load._file([CHUNK])
    item = loader.LoadInput(PACK, nodes, chunks, mode == "incremental")
    with principal_scope(env.principal), loader.prepared_load([item], builder=env.builder, lock=nullcontext):
        _write_jsonl(chunks, [_chunk(12)])
        _load_nodes(load, item)
        assert env.vec.get_by_id("c11") is not None
        assert env.vec.get_by_id("c12") is None


@pytest.mark.parametrize("kind", ["nodes", "chunks", "paired"])
@pytest.mark.parametrize("budget", [1, 100_000])
def test_prepared_errors_belong_to_one_pack(load, kind, budget):  # noqa: F811
    env, live = load.env, load.live()
    good = loader.LoadInput(OTHER, load._file([_node("good")]), incremental=False)
    nodes = None if kind == "chunks" else load._file([_node("bad")] + ([{}] if kind == "nodes" else []))
    chunks = None if kind == "nodes" else load._file([CHUNK, {}])
    bad = loader.LoadInput(PACK, nodes, chunks, False)
    with principal_scope(env.principal), loader.prepared_load(
            [good, bad], builder=env.builder, lock=nullcontext, max_bytes=budget):
        assert _load_nodes(load, good) == (1, 0, 0)
        audit = _load_rows(env)
        with pytest.raises(PackSchemaError, match=r"\.jsonl:2 id"):
            if nodes is None:
                loader.load_chunks(PACK, chunks, env.vec, env.docs, sql=env.sql)
            else:
                _load_nodes(load, bad)
    assert "good" in loader.live_pack_state(OTHER, env.graph, env.docs, env.vec)["nodes"]
    assert load.live() == live and _load_rows(env) == audit


def test_unreadable_pair_fails_at_chunk_load(load):  # noqa: F811
    env = load.env
    chunks = load._file([CHUNK])
    seal_jsonl(chunks)
    chunks.write_text("", encoding="utf-8")
    item = loader.LoadInput(PACK, load._file([_node("first")]), chunks, False)
    with principal_scope(env.principal), loader.prepared_load([item], builder=env.builder, lock=nullcontext):
        assert _load_nodes(load, item) == (1, 0, 0)
        with pytest.raises(RuntimeError, match="완결 표지와 파일이 다르다"):
            loader.load_chunks(PACK, chunks, env.vec, env.docs, sql=env.sql)
    assert "first" in load.live()["nodes"]


def test_preparation_checks_each_unchanged_file_once(load, monkeypatch):  # noqa: F811
    env, calls = load.env, []
    nodes, chunks = load._file([_node("a")]), load._file([CHUNK])
    read = loader.numbered_lines

    def record(path):
        calls.append(path)
        yield from read(path)

    monkeypatch.setattr(loader, "numbered_lines", record)
    item = loader.LoadInput(PACK, nodes, chunks, incremental=False)
    with principal_scope(env.principal), loader.prepared_load([item], builder=env.builder, lock=nullcontext):
        assert loader.load_nodes(PACK, nodes, env.builder, {}) == (1, 0, 0)
        assert loader.load_chunks(PACK, chunks, env.vec, env.docs, sql=env.sql) == (1, 0)
    assert sorted(calls) == sorted([nodes, chunks])


def test_incremental_finalize_keeps_old_text_and_the_resolved_edge(load):  # noqa: F811
    nodes = [_node("a"), _node("b")]
    _incremental(load, nodes, [EDGE], [CHUNK, _chunk(12)])
    bad = [dict(CHUNK, text=7), dict(_chunk(12), text=["x"])]
    _, edges, chunks, final = _incremental(
        load, nodes, [EDGE, _edge("missing", "a", "absent")], [_chunk(13), *bad, _chunk(14)])
    assert edges == (1, 1, 0) and chunks[:5] == (2, 0, 0, 0, 2)
    assert {"c11", "c12"} <= chunks[5]
    assert final["chunk_del"] == final["edge_del"] == 0
    live = load.live()
    assert ("a", "cites", "b") in live["edges"]
    assert [live["chunks"][key][0] for key in ("c11", "c12")] == ["본문 11", "본문 12"]
    env = load.env
    with principal_scope(env.principal):
        path = load._file([_chunk(15), *bad, _chunk(16)])
        assert loader.load_chunks(PACK, path, env.vec, env.docs, sql=env.sql) == (2, 2)


def test_missing_endpoint_id_cannot_erase_a_live_edge(load, monkeypatch):  # noqa: F811
    nodes, other = [_node("a"), _node("b"), _node("c")], _edge("other", "a", "c")
    _incremental(load, nodes, [EDGE, other], [CHUNK])
    # 끝점을 정한 뒤 저장할 때만 노드를 찾지 못하면 키가 남는다.
    graph = load.env.graph
    lookup = graph.lookup_node_type
    with monkeypatch.context() as patch:
        patch.setattr(graph, "lookup_node_type", lambda key: None if key == "b" else lookup(key))
        changed = dict(EDGE, properties={"note": "수정"})
        _, edges, _, final = _incremental(load, nodes, [changed, other], [CHUNK])
    assert edges == (1, 0, 1) and final["edge_del"] == 0
    assert ("a", "cites", "b") in load.live()["edges"]
    # 키를 만들 수 없으면 다른 엣지가 있어도 마감까지 가지 않는다.
    damaged = dict(EDGE)
    del damaged["target_id"]
    with pytest.raises(PackSchemaError, match="target_id"):
        _incremental(load, nodes, [damaged, other], [CHUNK])
    assert ("a", "cites", "b") in load.live()["edges"]
