"""그대로인 엣지를 다시 쓰지 않고, 저장하지 않은 엣지를 저장했다고 적지 않는다 (#1078, #946).

- 저장된 것과 같은 엣지는 적재가 `add_edge`로 보내지 않는다. 행마다의 감사는 적재가 남기지 않는다(#1197).
- 건너뛰기를 켠 적재와 끈 적재는 저장된 행, 반환값, 사유가 같다.
- `edge_upsert` 감사 행은 그래프가 이번에 저장한 엣지에만 남는다.

합성 자료만 쓴다. 저장 모드는 다섯 파일, 단일 SQLite, PostgreSQL이다.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from contextlib import nullcontext

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.common.pack_tags import apply_pack_tag
from opencrab.ontology import builder as builder_module
from opencrab.pack import load as pack_load
from opencrab.pack.write_gate import EdgeSpaceMismatchError
from opencrab.stores._single_file import RollbackOnlyError
from opencrab.stores.sql_store import shared_write_unit
from tests.test_load_edge_endpoints import _round
from tests.test_load_receipts import _LAYOUTS, _Load, _open, five, load  # noqa: F401 -- fixtures
from tests.test_single_incremental_load import OTHER, PACK, _edge, _node


def _raw(env, sql, **params):
    """제품 코드를 거치지 않는 질의 하나. 손상된 행을 만들고 저장된 행을 읽는다."""
    if hasattr(env, "q"):
        return env.q(sql, **params)
    with sqlite3.connect(env.paths["graph"]) as conn:
        return conn.execute(sql, params).fetchall()


def _set_props(env, table, change, **key):
    """저장된 속성을 바꾼다. `change`가 dict를 받아 새 값을 돌려준다."""
    where = " AND ".join(f"{name} = :{name}" for name in key)
    (raw,), = _raw(env, f"SELECT properties FROM {table} WHERE {where}", **key)
    new = json.dumps(change(json.loads(raw) if isinstance(raw, str) else raw))
    value = "CAST(:new AS JSONB)" if hasattr(env, "q") else ":new"
    _raw(env, f"UPDATE {table} SET properties = {value} WHERE {where}", new=new, **key)


def _direct(env):
    """그래프 저장소에 바로 쓰는 단위. 단일 SQLite만 연 단위를 요구한다."""
    shared = getattr(env, "shared", None)
    if shared is None:
        return nullcontext()

    class Unit:
        def __enter__(self):
            self.unit = shared_write_unit(env.sql)
            self.unit.__enter__()
            shared.validate_pack_writes({PACK: shared.pack_incarnation(PACK)})
            shared._uow.requested_pack = PACK

        def __exit__(self, *error):
            return self.unit.__exit__(*error)

    return Unit()


def _audit(env, event="edge_upsert"):
    rows = env.docs.get_audit_log(limit=100_000, event_type=event)
    return sorted(json.dumps(row["details"], sort_keys=True) for row in rows)


def _edges(env):
    rows = []
    for *key, props in _raw(env, "SELECT from_type, from_id, relation, to_type, to_id, properties FROM graph_edges"):
        props = json.loads(props) if isinstance(props, str) else props
        rows.append((*key, json.dumps(props, sort_keys=True)))
    return sorted(rows)


def _calls(monkeypatch, target, name):
    """메서드를 부른 횟수를 센다. 하는 일은 그대로다."""
    real, seen = getattr(target, name), []
    monkeypatch.setattr(target, name, lambda *args, **kwargs: seen.append(args) or real(*args, **kwargs))
    return seen


# ───────────────────── 그대로인 팩 ─────────────────────


def test_an_unchanged_pack_writes_no_edge_and_no_audit_row(load, monkeypatch, capsys):  # noqa: F811
    nodes = [_node(f"a{i}") for i in range(20)]
    edges = [_edge(f"e{i}-{j}", f"a{i}", f"a{j}") for i in range(20) for j in range(20) if i != j]
    assert len(edges) > pack_load.EDGE_BATCH
    counts, first = _round(load, nodes, edges)
    assert counts == (len(edges), 0, 0)
    env = load.env
    before = _audit(env), _audit(env, "node_upsert"), _edges(env)
    assert before[:2] == ([], [])
    sent = _calls(monkeypatch, env.builder, "add_edge")
    units = _calls(monkeypatch, env.builder, "_edge_write_unit")
    capsys.readouterr()
    counts, second = _round(load, nodes, edges)
    assert counts == (len(edges), 0, 0) and set(second) == set(first)
    assert (_audit(env), _audit(env, "node_upsert"), _edges(env)) == before
    assert sent == [] and len(units) == 2
    assert f"엣지 그대로 {len(edges)}건" in capsys.readouterr().out


# ───────────────────── 건너뛰기를 끈 적재와 같다 ─────────────────────


def _row(source, target, label="CITES", **props):
    return dict(_edge(f"{source}-{target}", source, target), label=label, properties=props)


def _store_edge(env, from_type, source, relation, to_type, target, label):
    """적재기가 만드는 것과 같은 속성으로 엣지를 바로 저장한다."""
    props = {"source_label": label}
    apply_pack_tag(props, PACK)
    env.graph.upsert_edge(from_type, source, relation, to_type, target, props)


def _mixed(layout, folder, monkeypatch, *, skip, replace, batch):
    """그대로인 엣지, 바뀐 엣지와 `add_edge`가 거부하는 엣지를 섞어 다시 적재한다."""
    folder.mkdir()
    env = _open(layout, folder, monkeypatch)
    load = _Load(env, folder)  # noqa: F811
    try:
        ends = ["badtype", "badprops", "marked", "theirs", "retyped"]
        assert load.nodes([_node(name) for name in [*(f"a{i}" for i in range(1, 7)), *ends]])[1:] == (0, 0)
        first = [_row("a1", "a2"), _row("a2", "a3"), _row("a1", "a3", note="old"), _row("a3", "a1"),
                 _row("a1", "a4", note="x"), _row("a1", "a5", note="x"),
                 _row("a2", "a4"), _row("a2", "a5"), _row("a2", "a6"), *(_row("a1", name) for name in ends)]
        assert load.edges(first) == (len(first), 0, 0)
        _set_props(env, "graph_edges", lambda _props: [], from_id="a2", to_id="a4")
        _set_props(env, "graph_edges", lambda props: {**props, "property_decode_error": True}, from_id="a2", to_id="a5")
        _set_props(env, "graph_edges", lambda props: {**props, "pack_id": OTHER}, from_id="a2", to_id="a6")
        _raw(env, "UPDATE graph_nodes SET node_type = 'Bad-Type' WHERE node_id = 'badtype'")
        _raw(env, "UPDATE graph_edges SET to_type = 'Bad-Type' WHERE to_id = 'badtype'")
        _set_props(env, "graph_nodes", lambda _props: [], node_id="badprops")
        _set_props(env, "graph_nodes", lambda props: {**props, "property_decode_error": True}, node_id="marked")
        _set_props(env, "graph_nodes", lambda props: {**props, "pack_id": OTHER}, node_id="theirs")
        _raw(env, "UPDATE graph_edges SET to_type = 'Concept' WHERE to_id = 'retyped'")
        with _direct(env):
            env.graph.upsert_node("Document", "evt:x", {"pack_id": PACK, "title": "t"}, "resource")
            _store_edge(env, "Document", "evt:x", "cites", "Document", "a1", "CITES")
            _store_edge(env, "Document", "a1", "nosuch", "Document", "a2", "NOSUCH")

        counters = Counter()
        if not skip:
            monkeypatch.setattr(env.builder, "unchanged_edges", lambda edges, **_kw: [False] * len(edges))
        monkeypatch.setattr(pack_load, "EDGE_BATCH", batch)
        rows = [_row("a1", "a2"), _row("a1", "a3", note="new"), _row("a3", "a2"),
                _row("a1", "a4", note="x"), _row("a1", "a4", note="y"), _row("a1", "a5", note="y"),
                _row("a1", "a5", note="x"),
                _row("a2", "a4"), _row("a2", "a5", property_decode_error=True), _row("a2", "a6"),
                *(_row("a1", name) for name in ends),
                _row("evt:x", "a1"), _row("a1", "a2", label="NOSUCH"), _row("a1", "gone"),
                _row("a2", "a3"), _row("a1", "a2")]
        counts = load.edges(rows, replace_changed=replace, counters=counters)
        assert sum(counts) == len(rows)
        same = counters.pop("same", 0)
        assert _audit(env) == []
        return (counts, dict(load.reasons), dict(counters), load.applied, _edges(env)), same
    finally:
        env.close()


@pytest.mark.parametrize("batch", [256, 3])
@pytest.mark.parametrize("replace", [True, False], ids=["replace", "keep"])
@pytest.mark.parametrize("layout", _LAYOUTS)
def test_skipping_changes_no_result(layout, tmp_path, monkeypatch, replace, batch):
    """그대로인 행은 넷이다. 교체를 끄고 묶음을 나누면 충돌로 남은 a1-a5의 뒤 행도 다음 묶음에서 그대로다."""
    results = {}
    for skip in (True, False):
        with monkeypatch.context() as patch:
            results[skip] = _mixed(layout, tmp_path / f"skip-{skip}", patch, skip=skip, replace=replace, batch=batch)
    assert results[True][0] == results[False][0]
    assert results[True][1] == (5 if batch == 3 and not replace else 4)
    assert results[False][1] == 0


def test_a_change_between_two_batches_is_seen(load, monkeypatch):  # noqa: F811
    """앞 묶음을 끝낸 뒤 다른 쓰기가 지운 엣지는 다시 저장된다."""
    rows = [_edge("e1", "a1", "a2"), _edge("e2", "a2", "a1")]
    _round(load, [_node("a1"), _node("a2")], rows)
    env, real = load.env, load.env.builder.unchanged_edges
    asked = []

    def unchanged_edges(edges, **kwargs):
        if len(asked) == 1:
            _raw(env, "DELETE FROM graph_edges WHERE from_id = 'a2'")
        asked.append(edges)
        return real(edges, **kwargs)

    monkeypatch.setattr(env.builder, "unchanged_edges", unchanged_edges)
    monkeypatch.setattr(pack_load, "EDGE_BATCH", 1)
    counters = Counter()
    assert load.edges(rows, counters=counters) == (2, 0, 0) and counters["same"] == 1
    assert ("a2", "cites", "a1") in load.live()["edges"]


# ───────────────────── 확인하지 못하면 add_edge로 보낸다 ─────────────────────


def _stored_pair(load):  # noqa: F811
    assert load.nodes([_node("a1"), _node("a2"), _node("a3")]) == (3, 0, 0)
    rows = [_edge("e1", "a1", "a2"), _edge("e2", "a2", "a1")]
    assert load.edges(rows) == (2, 0, 0)
    return rows


def _fail(*_args, **_kwargs):
    raise OSError("injected")


def test_a_failed_batch_read_sends_every_row(load, monkeypatch):  # noqa: F811
    rows, counters = _stored_pair(load), Counter()
    monkeypatch.setattr(load.env.graph, "get_edges_with_endpoints", _fail)
    sent = _calls(monkeypatch, load.env.builder, "add_edge")
    assert load.edges(rows, counters=counters) == (2, 0, 0)
    assert counters == {} and len({call[1] for call in sent}) == 2


def test_a_failed_batch_read_spoils_the_unit_that_the_caller_opened(load, monkeypatch):  # noqa: F811
    env, rows = load.env, _stored_pair(load)
    pg = getattr(env, "uow", None)
    if pg is None and env.shared is None:
        pytest.skip("five files have no shared unit")
    with pytest.raises(RollbackOnlyError):
        with pg.unit_of_work() if pg is not None else shared_write_unit(env.sql):
            assert load.edges([_edge("e3", "a1", "a3")]) == (1, 0, 0)
            with monkeypatch.context() as patch, pytest.raises(OSError, match="injected"):
                patch.setattr(env.graph, "get_edges_with_endpoints", _fail)
                load.edges(rows)
    assert ("a1", "cites", "a3") not in load.live()["edges"]


def test_a_row_with_an_id_that_no_store_takes_does_not_send_the_others(load, monkeypatch):  # noqa: F811
    """조회할 수 없는 id 하나가 묶음 전체를 `add_edge`로 돌려보내지 않는다."""
    rows = _stored_pair(load)
    path = load._file(rows)
    bad = json.dumps(_edge("e4", "a1", "\ud800"))  # 짝이 없는 대리 문자는 \\u 표기로만 파일에 든다.
    path.write_text(path.read_text(encoding="utf-8") + bad + "\n", encoding="utf-8")
    counters, sent = Counter(), _calls(monkeypatch, load.env.builder, "add_edge")
    with principal_scope(load.env.principal):
        counts = pack_load.load_edges(PACK, path, load.env.builder,
                                      {**load.id_map, "\ud800": ("resource", "Document")}, counters=counters)
    assert counts[0] == 2 and sum(counts) == 3 and counters["same"] == 2
    assert {call[4] for call in sent} == {"\ud800"}


def test_a_relation_that_no_store_takes_does_not_stop_the_others(load):  # noqa: F811
    """PostgreSQL은 NUL이 든 글을 받지 못한다. 문법이 먼저 거부하므로 호출자가 연 단위도 커밋된다."""
    env, rows, counters = load.env, _stored_pair(load), Counter()
    pg, shared = getattr(env, "uow", None), getattr(env, "shared", None)
    bad = dict(_edge("e4", "a1", "a3"), label="CI\x00TES")
    with pg.unit_of_work() if pg else shared_write_unit(env.sql) if shared else nullcontext():
        assert load.edges([_edge("e3", "a1", "a3")]) == (1, 0, 0)
        assert load.edges([*rows, bad], counters=counters) == (2, 1, 0)
    assert counters["same"] == 2 and ("a1", "cites", "a3") in load.live()["edges"]


def test_an_edge_of_a_pack_of_another_user_is_not_ok(load):  # noqa: F811
    env, rows = load.env, _stored_pair(load)
    if getattr(env, "shared", None) is not None:
        pytest.skip("single SQLite refuses the pack before the first row")
    other = Principal(user_id=create_user(env.sql, "other", is_local=False), is_local=False, disabled=False)
    with principal_scope(other):
        assert pack_load.load_edges(PACK, load._file(rows), env.builder, dict(load.id_map)) == (0, 0, 2)


def test_a_corrupt_edge_is_not_in_the_batch_read(load):  # noqa: F811
    env = load.env
    _stored_pair(load)
    keys = [("a1", "cites", "a2"), ("a2", "cites", "a1"), ("a1", "cites", "absent")]
    with _direct(env):
        assert set(env.graph.get_edges_with_endpoints(keys)[0]) == set(keys[:2])
    _set_props(env, "graph_edges", lambda _props: [], from_id="a2", to_id="a1")
    with _direct(env):
        edges, nodes = env.graph.get_edges_with_endpoints(keys)
    assert set(edges) == {keys[0]} and set(nodes) == {"a1", "a2"}


def test_a_read_only_graph_file_is_not_ok(five):  # noqa: F811
    """읽기는 되고 쓰기는 실패하는 그래프다."""
    rows, conn = _stored_pair(five), five.env.graph._conn
    conn.execute("PRAGMA query_only=ON")
    try:
        assert five.edges(rows) == (0, 0, 2)
    finally:
        conn.execute("PRAGMA query_only=OFF")


def test_a_graph_that_refuses_writes_is_not_ok(load):  # noqa: F811
    """읽을 수 있지만 쓸 수 없는 그래프에서 그대로인 엣지를 성공으로 세지 않는다."""
    rows = _stored_pair(load)
    load.env.graph._schema_state = "legacy"
    assert load.edges(rows)[0] == 0


def test_a_graph_without_the_batch_read_gets_every_row(load, monkeypatch):  # noqa: F811
    rows = _stored_pair(load)
    monkeypatch.setattr(load.env.graph, "get_edges_with_endpoints", None)
    sent = _calls(monkeypatch, load.env.builder, "add_edge")
    assert load.edges(rows) == (2, 0, 0) and sent


# ───────────────────── 감사 행은 저장한 쓰기에만 남는다 ─────────────────────


def _add(env, target, **kwargs):
    with principal_scope(env.principal):
        return env.builder.add_edge("resource", "a1", "cites", "resource", target, {"note": kwargs.pop("note", "x")},
                                    pack_id=PACK, origin="server", **kwargs)["stores"]


def test_an_edge_with_a_space_that_the_node_does_not_have_changes_no_row(load):  # noqa: F811
    """거부는 PostgreSQL에서도 저장보다 앞선다(#1103)."""
    env = load.env
    assert load.nodes([_node("a1"), _node("a2")])[1:] == (0, 0)
    before = _edges(env), _audit(env)
    with principal_scope(env.principal), pytest.raises(EdgeSpaceMismatchError, match="space 'resource'"):
        env.builder.add_edge("evidence", "a1", "mentions", "subject", "a2", {}, pack_id=PACK, origin="server")
    assert (_edges(env), _audit(env)) == before


def test_an_edge_gets_an_audit_row_only_when_it_is_stored(load, monkeypatch):  # noqa: F811
    env = load.env
    assert load.nodes([_node("a1"), _node("a2")]) == (2, 0, 0)
    base = len(_audit(env))

    def rows():
        return len(_audit(env)) - base

    assert _add(env, "absent")["docs"] == builder_module.AUDIT_MISSING_NODE and rows() == 0
    with monkeypatch.context() as patch:
        patch.setattr(env.graph, "upsert_edge", _fail)
        stores = _add(env, "a2")
    assert stores["graph"] == "error: OSError"
    assert stores["docs"] == builder_module.AUDIT_GRAPH_UNCONFIRMED and rows() == 0
    # 저장되지 않은 엣지를 다시 보내면 그때 한 줄이 남는다.
    assert _add(env, "a2")["docs"] == "audited" and rows() == 1
    assert _add(env, "a2")["docs"] == builder_module.AUDIT_EDGE_UNCHANGED and rows() == 1
    assert _add(env, "a2", note="y", replace_own=True)["docs"] == "audited" and rows() == 2


def test_a_graph_that_matched_nothing_leaves_no_audit_row(five, monkeypatch):  # noqa: F811
    assert five.nodes([_node("a1"), _node("a2")]) == (2, 0, 0)
    monkeypatch.setattr(five.env.graph, "upsert_edge", lambda *_args, **_kwargs: False)
    stores = _add(five.env, "a2")
    assert (stores["graph"], stores["docs"]) == ("no match", builder_module.AUDIT_GRAPH_UNCONFIRMED)
    assert _audit(five.env) == []


def test_a_node_whose_graph_write_failed_leaves_no_audit_row(five, monkeypatch):  # noqa: F811
    """그래프에 같은 노드가 있으면 문서 쓰기는 이어진다. 감사 행만 남기지 않는다."""
    env = five.env

    def add():
        with principal_scope(env.principal):
            return env.builder.add_node("resource", "Document", "a1", {"title": "t"}, pack_id=PACK)["stores"]

    assert add()["audit"] == "ok" and len(_audit(env, "node_upsert")) == 1
    with monkeypatch.context() as patch:
        patch.setattr(env.graph, "upsert_node", _fail)
        stores = add()
    assert stores["graph"] == "error: OSError" and stores["docs"].startswith("ok (")
    assert stores["audit"] == builder_module.AUDIT_GRAPH_UNCONFIRMED
    assert len(_audit(env, "node_upsert")) == 1
    assert add()["audit"] == "ok" and len(_audit(env, "node_upsert")) == 2


def test_numeric_edges_are_not_sent_again(load, monkeypatch):  # noqa: F811
    """새 엣지와 교체한 엣지 모두 두 번째 적재에서는 쓰기를 건너뛴다."""
    assert load.nodes([_node("left"), _node("right")]) == (2, 0, 0)
    assert load.edges([_row("left", "right", v="old")]) == (1, 0, 0)
    values = [1e22, 1e16, -0.0, 1e23]
    rows = [_row(a, b, large=1e22, boundary=1e16, zero=-0.0, v=values)
            for a, b in (("left", "right"), ("right", "left"))]
    counters = Counter()
    assert load.edges(rows, replace_changed=True, counters=counters) == (2, 0, 0)
    assert counters["replaced"] == 1
    before = _edges(load.env)
    sent = _calls(monkeypatch, load.env.builder, "add_edge")
    counters.clear()
    assert load.edges(rows, replace_changed=True, counters=counters) == (2, 0, 0)
    assert counters["same"] == 2 and counters["replaced"] == 0 and not sent
    assert _edges(load.env) == before


def test_numeric_node_is_not_sent_again(load, monkeypatch):  # noqa: F811
    """십진 표기의 정수와 이진 실수가 다른 경우에도 같은 노드를 다시 쓰지 않는다."""
    rows = [_node("decimal", properties={"v": [1e23, 1e300, -0.0]})]
    assert load.nodes(rows) == (1, 0, 0)
    sent = _calls(monkeypatch, load.env.builder, "add_node")
    assert load.nodes(rows, mode="incremental") == (1, 0, 0)
    assert sent == []
