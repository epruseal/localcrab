"""삭제 상한으로 멈춘 증분 적재를 다시 돌려도 멈춘 적재가 저장한 행이 분모를 늘리지 않는다(#1435).

지어낸 자료만 쓴다. 저장 모드는 다섯 파일, 단일 SQLite, PostgreSQL이다.
"""

from datetime import UTC, datetime, timedelta

import pytest

from opencrab.auth import principal_scope
from opencrab.pack import load
from opencrab.pack.ownership import create_pack
from tests._version_env import PACK
from tests.test_prepared_load import SECOND, world  # noqa: F401
from tests.test_single_incremental_load import _chunk, _node


def _live(loads, pack=PACK):
    return load.live_pack_state(pack, loads.dep.graph, loads.dep.docs, loads.dep.vec)


def _round(loads, nodes, chunks=(), *, force=False, prepared=False, pack=PACK):
    """노드 ``n<i>``와 청크 ``c<i>``로 적재 한 번을 끝까지 돌린다. 문자열은 노드 id 그대로다."""
    dep = loads.dep
    item = load.LoadInput(pack, loads.file([_node(i if isinstance(i, str) else f"n{i}") for i in nodes]),
                          loads.file([_chunk(i) for i in chunks]))
    with principal_scope(dep.principal):
        with load.prepared_load([item], builder=dep.builder, lock=loads.lock) if prepared else loads.lock():
            live = _live(loads, pack)
            n = load.load_nodes_incremental(pack, item.nodes_file, dep.builder, {}, live["nodes"], dep.graph, dep.docs,
                                            live["doc_node_spaces"], vec=dep.vec, sql=dep.sql)
            c = load.load_chunks_incremental(pack, item.chunks_file, dep.vec, dep.docs, live["chunks"], sql=dep.sql)
            return load.incremental_finalize(pack, dep.graph, dep.docs, dep.vec, live, n[5], c[5], set(), force,
                                             len(nodes), len(chunks), sql=dep.sql)


def _stopped(loads, match, *args, **options):
    with pytest.raises(SystemExit, match=match):
        _round(loads, *args, **options)


@pytest.mark.parametrize("prepared", [False, True])
def test_the_same_input_stops_again_and_deletes_nothing(world, prepared):  # noqa: F811
    loads = world()
    _round(loads, range(10), range(10))
    _stopped(loads, r"노드 4/10\(40.0%\) 청크 4/10\(40.0%\) — --force-delete 로 강행하십시오.$",
             range(4, 20), range(4, 20), prepared=prepared)
    before = loads.rows()
    assert len(before["nodes"]) == len(before["chunks"]) == 20
    for _ in range(2):
        _stopped(loads, "노드 4/10.*청크 4/10.*앞서 멈춘 마감.*지금은 노드 20, 청크 20, doc 20",
                 range(4, 20), range(4, 20), prepared=prepared)
        assert loads.rows() == before
    # 입력이 조금 달라져도 상한은 남는다.
    _stopped(loads, "노드 5/10.*청크 5/10", range(5, 21), range(5, 21), prepared=prepared)
    assert len(_live(loads)["nodes"]) == len(_live(loads)["chunks"]) == 21


@pytest.mark.parametrize("force", [False, True])
def test_an_accepted_round_ends_the_stop(world, force):  # noqa: F811
    """입력을 고쳐 정확히 30%가 되거나 강제로 지우면 다음 적재는 그때의 수로 센다."""
    loads = world()
    _round(loads, range(10), range(10))
    _stopped(loads, "노드 4/10", range(4, 20), range(4, 20))
    first = 4 if force else 3
    done = _round(loads, range(first, 20), range(first, 20), force=force)
    assert done["node_del"] == done["chunk_del"] == first
    done = _round(loads, range(first + 4, 20), range(first + 4, 20))
    assert done["node_del"] == done["chunk_del"] == 4


def test_a_stop_belongs_to_one_pack_and_not_to_its_successor(world):  # noqa: F811
    loads = world()
    create_pack(loads.dep.sql, loads.dep.user_id, SECOND)
    _round(loads, [], range(10))
    _stopped(loads, "청크 4/10", [], range(4, 20))
    _round(loads, [1], pack=SECOND)
    _stopped(loads, "청크 4/10", [], range(4, 20))
    loads.dep.recreate_pack(PACK)
    loads.dep.rows(f"UPDATE packs SET created_at = '2001-01-01 00:00:00' WHERE pack_id = '{PACK}'")
    assert _round(loads, [], range(4, 20))["chunk_del"] == 4


def test_the_smaller_of_the_two_counts_is_used(world):  # noqa: F811
    """문서 축은 노드 id로 센다. 멈춘 뒤 행이 줄면 지금의 수가 분모다."""
    loads = world()
    _round(loads, range(20))
    with loads.raw() as dep:
        for i in range(10, 20):
            dep.docs.delete_node_doc("resource", f"n{i}")
        dep.docs.upsert_node_doc("concept", "Concept", "n0", {"pack_id": PACK})
    for _ in range(2):  # 멈춘 적재가 빠진 문서 열을 다시 썼다.
        _stopped(loads, "doc 삭제 후보 비율 초과 — 4/10", range(4, 20))
    with loads.raw() as dep:
        for i in range(9, 20):
            dep.docs.delete_node_doc("resource", f"n{i}")
    _stopped(loads, "doc 삭제 후보 비율 초과 — 3/9", range(3, 20))


def test_a_stop_for_an_empty_input_keeps_the_counts(world):  # noqa: F811
    """청크 파일이 빠져 멈춘 뒤 채워서 다시 돌려도 멈춘 적재의 노드는 분모에 들지 않는다."""
    loads = world()
    _round(loads, range(10), [1])
    for force in (False, True):
        _stopped(loads, "by-pack 청크 0건", range(4, 20), [], force=force)
    _stopped(loads, "노드 4/10", range(4, 20), [1])
    assert len(_live(loads)["nodes"]) == 20


def test_a_stop_for_an_empty_input_does_not_raise_an_earlier_count(world):  # noqa: F811
    """앵커만 있는 팩은 노드 입력이 비어도 지울 후보가 없다."""
    loads = world()
    anchor = ["dataset:x"]
    _round(loads, anchor, range(10))
    _stopped(loads, "청크 4/10", anchor, range(4, 20))
    _stopped(loads, "by-pack 노드 0건", [], range(20))
    _stopped(loads, "청크 4/10", anchor, range(4, 20))
    assert len(_live(loads)["chunks"]) == 20


def test_the_doc_axis_alone_stops_again(world):  # noqa: F811
    """그래프 행 없이 문서 행만 남은 노드가 입력에 없다."""
    loads = world()
    _round(loads, range(10))
    with loads.raw() as dep:
        for i in range(4):
            dep.graph.delete_node("Document", f"n{i}")
    assert (len(_live(loads)["nodes"]), len(_live(loads)["doc_node_spaces"])) == (6, 10)
    for _ in range(2):
        _stopped(loads, "doc 삭제 후보 비율 초과 — 4/10", range(4, 20))
    assert len(_live(loads)["doc_node_spaces"]) == 20


@pytest.mark.parametrize("late", ["pack_load_end", "pack_load_blocked"])
def test_the_order_does_not_depend_on_a_clock_that_went_back(world, monkeypatch, late):  # noqa: F811
    """앞선 마감의 시각이 지금보다 늦어도 뒤의 멈춤과 강제 삭제가 그 다음이다."""
    loads = world()
    docs = loads.dep.docs
    write = docs.log_event

    def ahead(event, *args, **kwargs):
        if event == late:
            kwargs["timestamp"] = datetime.now(UTC) + timedelta(hours=1)
        return write(event, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(docs, "log_event", ahead)
        _round(loads, range(10))
        if late == "pack_load_blocked":
            _stopped(loads, "노드 4/10", range(4, 20))
    for _ in range(2):
        _stopped(loads, "노드 4/10", range(4, 20))
    assert _round(loads, range(4, 20), force=True)["node_del"] == 4
    assert _round(loads, range(8, 20))["node_del"] == 4


def test_a_round_without_deletions_ends_a_stop_of_a_later_time(world, monkeypatch):  # noqa: F811
    """지울 후보가 없는 마감도 시계가 뒤로 간 뒤에 앞선 멈춤을 끝낸다."""
    loads = world()
    docs = loads.dep.docs
    write = docs.log_event
    _round(loads, range(10))
    with monkeypatch.context() as patch:
        patch.setattr(docs, "log_event", lambda *args, **kwargs: write(
            *args, **{**kwargs, "timestamp": datetime.now(UTC) + timedelta(hours=1)}))
        _stopped(loads, "노드 4/10", range(4, 20))
    assert _round(loads, range(20))["node_del"] == 0
    assert _round(loads, range(4, 20))["node_del"] == 4


def test_a_forced_deletion_whose_end_is_lost_leaves_the_stop(world, monkeypatch):  # noqa: F811
    """끝 기록이 없으면 다음 적재는 옛 분모로 세어 멈춘다. 지우지 않는 쪽이다. 다시 강제하면 풀린다."""
    loads = world()
    docs = loads.dep.docs
    _round(loads, range(10))
    _stopped(loads, "노드 4/10", range(4, 20))
    write = docs.log_event

    def lose(event, *args, **kwargs):
        if event == "pack_load_end":
            raise OSError("injected")
        return write(event, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(docs, "log_event", lose)
        assert _round(loads, range(4, 20), force=True)["node_del"] == 4
    _stopped(loads, "노드 4/10.*앞서 멈춘 마감.*지금은 노드 16", range(8, 20))
    assert _round(loads, range(8, 20), force=True)["node_del"] == 4
    assert _round(loads, range(11, 20))["node_del"] == 3


def _interrupt(*_args, **_kwargs):
    raise KeyboardInterrupt


def test_a_deletion_that_was_interrupted_goes_on(world, monkeypatch):  # noqa: F811
    """상한을 지난 마감이 끊겨도 멈춤은 남는다. 같은 입력은 이어서 지우고, 멈췄던 입력은 다시 멈춘다."""
    loads = world()
    _round(loads, range(10))
    _stopped(loads, "노드 4/10", range(4, 20))
    for place, name, docs in ((load, "_current_graph_rows", 20), (loads.dep.vec, "delete", 17)):
        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(place, name, _interrupt)
            _round(loads, range(3, 20))
        assert len(_live(loads)["doc_node_spaces"]) == docs
        _stopped(loads, "노드 4/10", range(4, 20))
    assert _round(loads, range(3, 20))["node_del"] == 3
    assert _round(loads, range(7, 20))["node_del"] == 4


def test_a_stop_that_cannot_be_recorded_says_so(world, monkeypatch, caplog):  # noqa: F811
    """기록하지 못해도 이번 마감은 멈춘다. 기록을 읽지 못하면 지우지 않는다."""
    loads = world()
    docs = loads.dep.docs
    _round(loads, range(10))
    write, read = docs.log_event, docs._fetch_one

    def lose(event, *args, **kwargs):
        if event == "pack_load_blocked":
            raise OSError("injected")
        return write(event, *args, **kwargs)

    def fail(query, params):
        if "audit_log" in query:
            raise OSError("injected")
        return read(query, params)

    with monkeypatch.context() as patch:
        patch.setattr(docs, "log_event", lose)
        _stopped(loads, "노드 4/10.*기록하지 못했다.*자동 재실행을 멈춘다", range(4, 20))
    assert "reason=audit_write_failed" in caplog.text and "injected" not in caplog.text
    with monkeypatch.context() as patch, pytest.raises(OSError, match="injected"):
        patch.setattr(docs, "_fetch_one", fail)
        _round(loads, range(4, 20))
    assert len(_live(loads)["nodes"]) == 20
