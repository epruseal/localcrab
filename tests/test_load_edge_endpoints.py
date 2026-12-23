"""적재가 엣지의 끝점을 저장소에서 먼저 찾는가 (#1048).

- 노드 입력에 없지만 저장소에 있는 노드를 가리키는 입력 엣지는 저장되고, 마감이 지우지 않는다.
- 관계는 저장된 공간으로 정한다. 입력이 공간을 다르게 적거나 노드의 저장이 실패해도 바뀌지 않는다.
- 끝점 노드가 있는데 공간을 모르거나 조회가 실패하면 예외로 끝난다. 마감이 돌지 않는다.

합성 자료만 쓴다. 저장 모드는 다섯 파일, 단일 SQLite, PostgreSQL이다.
"""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from opencrab.auth import principal_scope
from opencrab.pack import load as pack_load
from opencrab.stores._pg_uow import RollbackOnlyError
from opencrab.stores.sql_store import shared_write_unit
from tests._version_env import law_item
from tests.test_load_receipts import _open, _record, five, load, versions  # noqa: F401 -- fixtures
from tests.test_single_incremental_load import OTHER, PACK, _edge, _node

ANCHOR = "dataset:extra"


def _round(load, nodes, edges):  # noqa: F811
    """증분 적재 한 회. 마감은 노드 적재가 돌려준 id로 한다. (엣지의 수, 남은 엣지)를 돌려준다."""
    env, live, id_map, applied = load.env, load.live(), {}, set()
    files = load._file(nodes), load._file(edges)
    with principal_scope(env.principal):
        stored = pack_load.load_nodes_incremental(
            PACK, files[0], env.builder, id_map, live["nodes"], env.graph, env.docs,
            live["doc_node_spaces"], vec=env.vec, sql=env.sql)
        counts = pack_load.load_edges(PACK, files[1], env.builder, id_map, applied)
        pack_load.incremental_finalize(
            PACK, env.graph, env.docs, env.vec, live, set(stored[5]), set(live["chunks"]), applied,
            True, len(nodes), len(live["chunks"]), sql=env.sql)
    return counts, load.live()["edges"]


# ───────────────────── 노드 입력에 없는 끝점 ─────────────────────


def test_an_input_edge_to_an_anchor_outside_the_node_input_is_kept(load):  # noqa: F811
    pair = [_node("a1"), _node("a2")]
    kept, dropped = _edge("e1", "a1", ANCHOR), _edge("e2", "a2", "a1")
    counts, _left = _round(load, [*pair, _node(ANCHOR, node_type="Dataset")], [kept, _edge("e0", "a1", "a2"), dropped])
    assert counts == (3, 0, 0)
    counts, left = _round(load, pair, [kept, _edge("e0", "a1", "a2")])
    assert counts == (2, 0, 0)
    assert ("a1", "cites", ANCHOR) in left and ("a2", "cites", "a1") not in left
    # 이번에 처음 나온 엣지도 저장된다.
    counts, left = _round(load, pair, [kept, _edge("e3", ANCHOR, "a2")])
    assert counts == (2, 0, 0)
    assert {("a1", "cites", ANCHOR), (ANCHOR, "cites", "a2")} <= set(left) and ("a1", "cites", "a2") not in left


def test_sqlite_keeps_an_edge_to_an_anchor_whose_id_has_a_nul(five):  # noqa: F811
    anchor, pair = "dataset:x\x00y", [_node("a1"), _node("a2")]
    edges = [_edge("e1", "a1", anchor), _edge("e2", "a1", "a2")]
    assert _round(five, [*pair, _node(anchor, node_type="Dataset")], edges)[0] == (2, 0, 0)
    counts, left = _round(five, pair, edges)
    assert counts == (2, 0, 0) and ("a1", "cites", anchor) in left


@pytest.mark.parametrize("target", ["revision", "logical"])
def test_an_input_edge_to_a_version_node_outside_the_node_input_is_kept(versions, target):  # noqa: F811
    revision = _record(versions.env, law_item())["items"][0]["content_id"]
    end = revision if target == "revision" else "law:L:art3"
    pair = [_node("a1"), _node("a2")]
    kept = _edge("e1", "a1", end)
    counts, left = _round(versions, pair, [kept, _edge("e2", "a1", "a2"), _edge("e3", "a2", "a1")])
    assert counts == (3, 0, 0) and ("a1", "cites", end) in left
    counts, left = _round(versions, pair, [kept, _edge("e2", "a1", "a2")])
    assert counts == (2, 0, 0)
    assert ("a1", "cites", end) in left and ("a2", "cites", "a1") not in left


def test_an_edge_to_an_ordinary_node_that_left_the_input_goes_with_the_node(load):  # noqa: F811
    assert _round(load, [_node("a1"), _node("a2"), _node("gone")], [_edge("e1", "a1", "gone")])[0] == (1, 0, 0)
    counts, left = _round(load, [_node("a1"), _node("a2")], [_edge("e1", "a1", "gone"), _edge("e2", "a1", "a2")])
    assert counts == (2, 0, 0)
    assert ("a1", "cites", "a2") in left and ("a1", "cites", "gone") not in left
    assert "gone" not in load.live()["nodes"]


@pytest.mark.parametrize("target", ["absent", "", "x\x00y"])
def test_an_edge_to_a_node_that_is_nowhere_is_skipped(load, target):  # noqa: F811
    assert load.nodes([_node("a1"), _node("a2")]) == (2, 0, 0)
    assert load.edges([_edge("e1", "a1", target), _edge("e2", "a1", "a2")]) == (1, 1, 0)
    assert list(load.reasons) == [("endpoint 미존재", "CITES", "tgt", "")]
    assert load.applied == {("a1", "cites", "a2")}


# ───────────────────── 저장된 공간이 먼저다 ─────────────────────


def test_the_space_that_the_input_gives_a_revision_does_not_change_the_relation(versions):  # noqa: F811
    revision = _record(versions.env, law_item())["items"][0]["content_id"]
    pair, kept = [_node("a1"), _node("a2")], _edge("e1", "a1", revision)
    assert _round(versions, pair, [kept, _edge("e2", "a1", "a2")])[0] == (2, 0, 0)
    wrong = _node(revision, space="evidence", node_type="Evidence")
    counts, left = _round(versions, [*pair, wrong], [kept, _edge("e3", "a2", "a1")])
    assert counts == (2, 0, 0)
    assert ("a1", "cites", revision) in left and ("a1", "cites", "a2") not in left
    assert ("a1", "derived_from", revision) not in left


def test_a_node_whose_new_space_was_not_stored_keeps_its_edges(load, monkeypatch):  # noqa: F811
    assert _round(load, [_node("a1"), _node("a2"), _node("moved")],
                  [_edge("e1", "a1", "moved"), _edge("e2", "a1", "a2")])[0] == (2, 0, 0)
    real = load.env.builder.add_node

    def add_node(space, node_type, node_id, *args, **kwargs):
        if node_id == "moved":
            raise OSError("injected")
        return real(space, node_type, node_id, *args, **kwargs)

    nodes = [_node("a1"), _node("a2"), _node("moved", space="evidence", node_type="Evidence")]
    edges = [_edge("e1", "a1", "moved"), _edge("e3", "a2", "a1")]
    monkeypatch.setattr(load.env.builder, "add_node", add_node)
    counts, left = _round(load, nodes, edges)
    assert counts == (2, 0, 0)
    assert ("a1", "cites", "moved") in left and ("a1", "cites", "a2") not in left


def test_a_node_that_moved_takes_its_edges_to_the_new_relation(load):  # noqa: F811
    edges = [_edge("e1", "a1", "moved"), _edge("e2", "a1", "a2")]
    assert _round(load, [_node("a1"), _node("a2"), _node("moved")], edges)[0] == (2, 0, 0)
    nodes = [_node("a1"), _node("a2"), _node("moved", space="evidence", node_type="Evidence")]
    counts, left = _round(load, nodes, edges)
    assert counts == (2, 0, 0)
    assert ("a1", "derived_from", "moved") in left and ("a1", "cites", "moved") not in left


def test_the_direction_follows_the_stored_spaces(load):  # noqa: F811
    """`SUPPORTS`는 claim에서 evidence로 가면 뒤집힌다."""
    ends = [_node("dataset:claim", space="claim", node_type="Claim"),
            _node("dataset:proof", space="evidence", node_type="Evidence")]
    pair = [_node("a1"), _node("a2")]
    kept = dict(_edge("e1", "dataset:claim", "dataset:proof"), label="SUPPORTS")
    assert _round(load, [*pair, *ends], [kept, _edge("e2", "a1", "a2")])[0] == (2, 0, 0)
    counts, left = _round(load, pair, [kept, _edge("e3", "a2", "a1")])
    assert counts == (2, 0, 0)
    assert ("dataset:proof", "supports", "dataset:claim") in left and ("a1", "cites", "a2") not in left


def test_an_old_edge_to_a_node_of_another_pack_is_kept_and_a_new_one_is_refused(five):  # noqa: F811
    pair = [_node("a1"), _node("a2")]
    assert _round(five, pair, [_edge("e1", "a1", "a2")])[0] == (1, 0, 0)
    five.env.graph.upsert_edge("Document", "a1", "cites", "Document", "o1", {"pack_id": PACK})
    counts, left = _round(five, pair, [_edge("e2", "a1", "o1"), _edge("e3", "a2", "o1"), _edge("e4", "a2", "a1")])
    assert counts == (1, 2, 0)
    assert ("a1", "cites", "o1") in left and ("a2", "cites", "o1") not in left and ("a1", "cites", "a2") not in left
    assert five.env.graph.get_nodes_by_id("o1")[0]["pack_id"] == OTHER


# ───────────────────── 정하지 못하면 멈춘다 ─────────────────────


def _without_space(load, node_id, node_type, label="CITES"):  # noqa: F811
    """공간 없는 노드와 그 노드로 가는 엣지를 적재기를 거치지 않고 둔다."""
    env, shared = load.env, getattr(load.env, "shared", None)
    with nullcontext() if shared is None else shared_write_unit(env.sql):
        if shared is not None:
            shared.validate_pack_writes({PACK: shared.pack_incarnation(PACK)})
            shared._uow.requested_pack = PACK
        env.graph.upsert_node(node_type, node_id, {"pack_id": PACK, "title": "t"})
        env.graph.upsert_edge("Document", "a1", "cites", node_type, node_id, {"pack_id": PACK, "source_label": label})
    assert not env.graph.get_nodes_by_id(node_id)[0].get("space")


def _fail_to_store(load, monkeypatch, failing):  # noqa: F811
    """`failing` 노드의 저장만 실패하게 한다. 저장된 공간이 빈 채로 남는다."""
    real = load.env.builder.add_node

    def add_node(space, node_type, node_id, *args, **kwargs):
        if node_id == failing:
            raise OSError("injected")
        return real(space, node_type, node_id, *args, **kwargs)

    monkeypatch.setattr(load.env.builder, "add_node", add_node)


@pytest.mark.parametrize(("stored", "given"), [
    ("Unlisted", None),
    # 입력을 따르면 관계가 바뀌어 옛 `cites`를 잃는 경우와 유형을 따르면 잃는 경우(#1103)
    ("Dataset", {"space": "evidence", "node_type": "Evidence"}),
    ("Evidence", {"space": "resource", "node_type": "Document"}),
])
def test_an_endpoint_whose_space_is_not_known_stops_the_load(load, monkeypatch, stored, given):  # noqa: F811
    pair = [_node("a1"), _node("a2")]
    assert load.nodes(pair) == (2, 0, 0)
    _without_space(load, ANCHOR, stored)
    _fail_to_store(load, monkeypatch, ANCHOR)
    nodes = pair if given is None else [*pair, _node(ANCHOR, **given)]
    with pytest.raises(pack_load.EdgeEndpointUnresolvedError, match=ANCHOR):
        _round(load, nodes, [_edge("e1", "a1", "a2"), _edge("e2", "a1", ANCHOR)])
    assert ("a1", "cites", ANCHOR) in load.live()["edges"]


@pytest.mark.parametrize("stores", [True, False])
@pytest.mark.parametrize("given", [None, "Dataset"])
def test_the_space_of_the_stored_type_finishes_the_load(load, monkeypatch, given, stores):  # noqa: F811
    """입력에 없거나 입력이 유형과 같은 공간을 말하면 적재가 끝까지 가고 옛 엣지가 남는다."""
    pair = [_node("a1"), _node("a2")]
    assert load.nodes(pair) == (2, 0, 0)
    _without_space(load, ANCHOR, "Dataset")
    if not stores:
        _fail_to_store(load, monkeypatch, ANCHOR)
    nodes = pair if given is None else [*pair, _node(ANCHOR, node_type=given)]
    counts, left = _round(load, nodes, [_edge("e1", "a1", "a2"), _edge("e2", "a1", ANCHOR)])
    assert counts == (2, 0, 0)
    assert {key for key in left if ANCHOR in key} == {("a1", "cites", ANCHOR)}


@pytest.mark.parametrize("space", ["", None, "nowhere"])
def test_an_input_that_gives_no_real_space_stops_the_load_too(five, space):  # noqa: F811
    """빈 공간으로 관계를 풀면 `MENTIONS`가 다른 관계가 되어 마감이 저장된 `cites`를 지운다."""
    pair = [_node("a1"), _node("a2")]
    assert five.nodes(pair) == (2, 0, 0)
    _without_space(five, ANCHOR, "Unlisted", "MENTIONS")
    edges = [dict(_edge("e1", "a1", ANCHOR), label="MENTIONS"), _edge("e2", "a1", "a2")]
    with pytest.raises(pack_load.EdgeEndpointUnresolvedError):
        _round(five, [*pair, _node(ANCHOR, node_type="Dataset", space=space)], edges)
    assert ("a1", "cites", ANCHOR) in five.live()["edges"]


def _fail_reads_of(monkeypatch, graph, node_id):
    real = graph.get_nodes_by_id

    def get_nodes_by_id(wanted):
        if wanted == node_id:
            raise OSError("injected")
        return real(wanted)

    monkeypatch.setattr(graph, "get_nodes_by_id", get_nodes_by_id)


def test_a_failed_read_of_an_endpoint_stops_the_load(load, monkeypatch):  # noqa: F811
    assert load.nodes([_node("a1"), _node("a2"), _node("a3")]) == (3, 0, 0)
    rows = [_edge("e1", "a1", "a2"), _edge("e2", "a1", "a3")]
    with monkeypatch.context() as patch:
        _fail_reads_of(patch, load.env.graph, "a3")
        with pytest.raises(OSError, match="injected"):
            load.edges(rows)
    assert ("a1", "cites", "a2") not in load.live()["edges"]
    assert load.edges(rows) == (2, 0, 0)


@pytest.mark.parametrize(("why", "error"), [("read", OSError), ("space", pack_load.EdgeEndpointUnresolvedError)])
def test_a_stopped_load_spoils_the_unit_that_the_caller_opened(load, monkeypatch, why, error):  # noqa: F811
    """호출자가 예외를 잡아도 앞선 엣지만 커밋되지 않는다."""
    if getattr(load.env, "uow", None) is None:
        pytest.skip("PostgreSQL only")
    assert load.nodes([_node("a1"), _node("a2")]) == (2, 0, 0)
    _without_space(load, ANCHOR, "Unlisted")
    if why == "read":
        _fail_reads_of(monkeypatch, load.env.graph, ANCHOR)
    monkeypatch.setattr(pack_load, "EDGE_BATCH", 1)  # 앞선 엣지를 먼저 쓴다.
    with pytest.raises(RollbackOnlyError), load.env.uow.unit_of_work():
        with pytest.raises(error):
            load.edges([_edge("e1", "a1", "a2"), _edge("e2", "a1", ANCHOR)])
    assert ("a1", "cites", "a2") not in load.live()["edges"]


# ───────────────────── 끝점을 읽는 규칙 ─────────────────────


class _Rows:
    def __init__(self, dialect="sqlite", **rows):
        self._dialect, self.rows, self.asked = SimpleNamespace(name=dialect), rows, []

    def get_nodes_by_id(self, node_id):
        self.asked.append(node_id)
        return self.rows.get(node_id, [])


_STORED, _BLANK = {"space": "resource", "node_type": "Document"}, {"node_type": "Document"}
_UNLISTED = {"node_type": "Unlisted"}


@pytest.mark.parametrize(("rows", "given", "expected"), [
    ([_STORED], None, ("resource", "Document")),
    ([_STORED], ("evidence", "TextUnit"), ("resource", "Document")),
    ([], ("evidence", "TextUnit"), ("evidence", "TextUnit")),
    ([], None, None),
    ([_BLANK], None, ("resource", "Document")),
    ([_BLANK], ("nowhere", "TextUnit"), ("resource", "Document")),
    ([_BLANK], ("resource", "Dataset"), ("resource", "Document")),
    ([_UNLISTED], ("evidence", "TextUnit"), ("evidence", "TextUnit")),
    ([_STORED, _STORED], ("evidence", "TextUnit"), ("evidence", "TextUnit")),
    ([dict(_BLANK, space=5)], ("resource", "Document"), ("resource", "Document")),
])
def test_which_space_an_endpoint_gets(rows, given, expected):
    id_map = {} if given is None else {"n": given}
    graph = _Rows(n=rows)
    endpoint = pack_load._endpoint_reader(graph, id_map)
    assert [endpoint("n"), endpoint("n")] == [expected, expected]
    assert graph.asked == ["n"]
    assert id_map == ({} if given is None else {"n": given})


@pytest.mark.parametrize("rows", [[_UNLISTED], [dict(_UNLISTED, space="")], [_STORED, _STORED]])
def test_a_stored_endpoint_that_gives_no_space_is_an_error(rows):
    with pytest.raises(pack_load.EdgeEndpointUnresolvedError):
        pack_load._endpoint_reader(_Rows(n=rows), {})("n")


def test_a_declared_space_that_the_stored_type_denies_is_an_error():
    with pytest.raises(pack_load.EdgeEndpointUnresolvedError):
        pack_load._endpoint_reader(_Rows(n=[_BLANK]), {"n": ("evidence", "TextUnit")})("n")


@pytest.mark.parametrize("node_id", ["", "a\x00", "\ud800", 5, None])
def test_an_id_that_no_store_can_hold_is_not_asked_for(node_id):
    graph = _Rows("postgres")
    assert pack_load._endpoint_reader(graph, {})(node_id) is None
    assert pack_load._endpoint_reader(graph, {node_id: ("resource", "Document")})(node_id) == ("resource", "Document")
    assert graph.asked == []
