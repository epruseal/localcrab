"""마감 전이나 삭제 상한에서 멈춘 증분 적재의 새 행은 재실행의 분모를 늘리지 않는다(#1435, #1446).

지어낸 자료만 쓴다. 저장 모드는 다섯 파일, 단일 SQLite, PostgreSQL이다.
"""

from datetime import UTC, datetime, timedelta

import pytest

from opencrab.auth import principal_scope
from opencrab.common.timefmt import utc_seconds
from opencrab.pack import load
from opencrab.pack.ownership import create_pack, get_pack
from tests._version_env import PACK, batch, law_item
from tests.test_prepared_load import SECOND, world  # noqa: F401
from tests.test_single_incremental_load import _chunk, _edge, _node


def _live(loads, pack=PACK):
    return load.live_pack_state(pack, loads.dep.graph, loads.dep.docs, loads.dep.vec)


def _round(loads, nodes, chunks=(), *, force=False, prepared=False, pack=PACK, edges=False, append_only=False):
    """노드 ``n<i>``와 청크 ``c<i>``를 적재한다. 문자열은 노드 id 그대로다."""
    dep = loads.dep
    item = load.LoadInput(pack, loads.file([_node(i if isinstance(i, str) else f"n{i}") for i in nodes]),
                          loads.file([_chunk(i) for i in chunks]))
    with principal_scope(dep.principal):
        with load.prepared_load([item], builder=dep.builder, lock=loads.lock) if prepared else loads.lock():
            live, ids, applied = _live(loads, pack), {}, set()
            options = {"append_only": True} if append_only else {}
            n = load.load_nodes_incremental(pack, item.nodes_file, dep.builder, ids, live["nodes"], dep.graph, dep.docs,
                                            live["doc_node_spaces"], vec=dep.vec, sql=dep.sql, **options)
            if edges:
                path = loads.file([_edge("e", "n4", "n5")])
                assert load.load_edges(pack, path, dep.builder, ids, applied) == (1, 0, 0)
            c = load.load_chunks_incremental(pack, item.chunks_file, dep.vec, dep.docs, live["chunks"],
                                             batch_size=4, sql=dep.sql, **options)
            if append_only:
                return
            return load.incremental_finalize(pack, dep.graph, dep.docs, dep.vec, live, n[5], c[5], applied, force,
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
        _stopped(loads, "노드 4/10.*청크 4/10.*앞서 끊기거나 멈춘 적재.*지금은 노드 20, 청크 20, doc 20",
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
    _stopped(loads, "노드 4/10.*앞서 끊기거나 멈춘 적재.*지금은 노드 16", range(8, 20))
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
    _stopped(loads, "노드 4/10", range(4, 20))
    dep, live = loads.dep, _live(loads)
    with principal_scope(dep.principal), loads.lock(), monkeypatch.context() as patch:
        patch.setattr(docs, "_fetch_one", fail)
        with pytest.raises(OSError, match="injected"):
            load.incremental_finalize(PACK, dep.graph, docs, dep.vec, live, {f"n{i}" for i in range(4, 20)},
                                      set(), set(), False, 16, 0, sql=dep.sql)
    assert len(_live(loads)["nodes"]) == 20


@pytest.mark.parametrize("stop", ["node", "nodes", "edges", "chunk", "chunks"])
@pytest.mark.parametrize("prepared", [False, True])
def test_retry_before_finalize(world, monkeypatch, stop, prepared):  # noqa: F811
    """첫 묶음이나 단계 끝에서 끊어도 새 행이 분모에 들지 않는다."""
    loads = world()
    _round(loads, range(10), range(10))
    incoming = [*range(10, 20), *range(4, 10)]
    # 청크를 쓴 뒤에는 청크 축만 상한을 넘는다.
    chunks_only = stop in ("chunk", "chunks")
    nodes, chunks = (range(20), incoming) if chunks_only else (incoming, range(10))
    read = load._iter_input

    def interrupted(path, kind):
        for number, row in enumerate(read(path, kind), 1):
            yield row
            if kind == stop and number == (1 if kind == "node" else 4):
                raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(load, "_iter_input", interrupted)
        if stop in ("nodes", "edges", "chunks"):
            next_step = {"nodes": "load_edges", "edges": "load_chunks_incremental", "chunks": "incremental_finalize"}
            patch.setattr(load, next_step[stop], _interrupt)
        _round(loads, nodes, chunks, prepared=prepared, edges=True)
    live = _live(loads)
    assert len(live["nodes"]) == (11 if stop == "node" else 20)
    assert len(live["chunks"]) == {"chunk": 14, "chunks": 20}.get(stop, 10)
    assert bool(live["edges"]) == (stop not in ("node", "nodes"))
    match = "노드 0/10.*청크 4/10" if chunks_only else "노드 4/10.*청크 0/10"
    _stopped(loads, match, nodes, chunks, prepared=prepared, edges=True)
    after = _live(loads)
    for axis in ("nodes", "doc_node_spaces", "chunks", "vec_ids", "edges"):
        assert set(live[axis]) <= set(after[axis])


def test_retry_with_only_document_candidates(world, monkeypatch):  # noqa: F811
    loads = world()
    _round(loads, range(10))
    with loads.raw() as dep:
        for i in range(4):
            dep.graph.delete_node("Document", f"n{i}")
    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(load, "load_chunks_incremental", _interrupt)
        _round(loads, range(4, 20))
    _stopped(loads, "doc 삭제 후보 비율 초과 .*4/10", range(4, 20))
    assert len(_live(loads)["doc_node_spaces"]) == 20


def test_append_only_does_not_limit_a_later_finalize(world):  # noqa: F811
    """더하기만 한 호출은 뒤의 첫 마감에 옛 분모를 남기지 않는다."""
    loads = world()
    for start in (0, 10):
        _round(loads, range(start, start + 10), range(start, start + 10), append_only=True)
    done = _round(loads, range(4, 20), range(4, 20))
    assert done["node_del"] == done["chunk_del"] == 4


def test_append_only_does_not_clear_an_interrupted_start(world, monkeypatch):  # noqa: F811
    """더하기 전용 호출을 사이에 끼워도 끊긴 적재의 분모를 지킨다."""
    loads = world()
    _round(loads, range(10), range(10))
    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(load, "incremental_finalize", _interrupt)
        _round(loads, range(4, 20), range(4, 20))
    _round(loads, [20], [20], append_only=True)
    _stopped(loads, "노드 4/10.*청크 4/10", range(4, 21), range(4, 21))


def test_retry_after_clock_reversal(world, monkeypatch):  # noqa: F811
    """미래 시각의 마감 다음에 끊긴 시작을 읽는다. 다시 끊겨도 가장 작은 수를 지킨다."""
    loads = world()
    docs = loads.dep.docs
    write = docs.log_event
    with monkeypatch.context() as patch:
        patch.setattr(docs, "log_event", lambda *args, **kwargs: write(
            *args, **{**kwargs, "timestamp": datetime.now(UTC) + timedelta(hours=1)}))
        _round(loads, range(10), range(10))
    with monkeypatch.context() as patch:
        patch.setattr(load, "incremental_finalize", _interrupt)
        for end in (20, 21):
            with pytest.raises(KeyboardInterrupt):
                _round(loads, range(4, end), range(4, end))
    _stopped(loads, "노드 4/10.*청크 4/10", range(4, 21), range(4, 21))
    assert _round(loads, range(21), range(21))["node_del"] == 0
    assert _round(loads, range(4, 21), range(4, 21))["node_del"] == 4


@pytest.mark.parametrize("step", ["nodes", "chunks"])
def test_missing_start_prevents_writes(world, monkeypatch, step):  # noqa: F811
    """분모를 남기지 못한 단계는 새 행을 쓰지 않는다."""
    loads = world()
    docs = loads.dep.docs
    write = docs.log_event

    def lose(event, *args, **kwargs):
        if event == "pack_load_start" and kwargs["details"]["step"] == step:
            raise OSError("injected")
        return write(event, *args, **kwargs)

    monkeypatch.setattr(docs, "log_event", lose)
    with pytest.raises(OSError, match="injected"):
        _round(loads, range(2), range(2))
    live = _live(loads)
    assert not live[step]
    assert live["vec_ids"] == set(live["nodes"])


def test_rows_of_the_earlier_version(world):  # noqa: F811
    """앞선 판이 남긴 멈춤은 듣는다. 분모가 없는 앞선 판의 시작은 그 멈춤을 가리지 않는다."""
    loads = world()
    dep = loads.dep
    _round(loads, range(20), range(20))
    dep.docs.log_event("pack_load_blocked", dep.user_id, {
        "pack_id": PACK, "step": "finalize", "pack_created_at": utc_seconds(get_pack(dep.sql, PACK)["created_at"]),
        "bases": {"nodes": 10, "docs": 10, "chunks": 10}})
    dep.docs.log_event("pack_load_start", dep.user_id, {"pack_id": PACK, "step": "nodes", "load_id": "x"})
    _stopped(loads, "노드 4/10.*청크 4/10", range(4, 20), range(4, 20))


def test_a_first_load_that_broke_off_does_not_limit_the_corrected_input(world, monkeypatch):  # noqa: F811
    """빈 팩에는 지킬 행이 없었다. 고친 입력은 지금 수로 센 상한만 지킨다. 멈춤을 기록하지 못해도 그 수가 남는다."""
    loads = world()
    docs = loads.dep.docs
    write = docs.log_event

    def lose(event, *args, **kwargs):
        if event == "pack_load_blocked":
            raise OSError("injected")
        return write(event, *args, **kwargs)

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(load, "incremental_finalize", _interrupt)
        _round(loads, range(20), range(20))
    with monkeypatch.context() as patch:
        patch.setattr(docs, "log_event", lose)
        for _ in range(2):
            _stopped(loads, "노드 7/20.*청크 7/20", range(7, 40), range(7, 40))
    done = _round(loads, range(6, 40), range(6, 40))
    assert done["node_del"] == done["chunk_del"] == 6


def test_an_empty_axis_of_a_stop_stays_empty(world):  # noqa: F811
    """멈춘 마감이 남긴 0은 그대로다. 그 적재가 더한 원문은 다음 분모에 들지 않는다."""
    loads = world()
    _round(loads, range(10))
    _stopped(loads, "노드 4/10", range(4, 20), range(10))
    _stopped(loads, "청크 1/0", range(20), range(9))
    assert len(_live(loads)["chunks"]) == 10


@pytest.mark.parametrize("known", [True, False])
def test_version_targets_stay_out_of_the_counts(world, monkeypatch, known):  # noqa: F811
    """판본의 논리 대상과 id가 같은 노드, 문서, 원문은 끊긴 적재가 남긴 수에 들지 않는다. 끊긴 뒤 새 노드가 대상이 되어도 그 수는 같다."""
    loads = world()
    if loads.dep.mode == "five":
        pytest.skip("다섯 파일에는 판본이 없다")
    target = "c9" if known else "c19"
    _round(loads, [*range(9), "c9"], range(10))
    if known:
        loads.dep.env.record(batch(law_item(target)))
    nodes = [*range(3, 9), "c9", *range(10, 19), "c19"]
    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(load, "incremental_finalize", _interrupt)
        _round(loads, nodes, range(3, 20))
    if known:
        _stopped(loads, "노드 3/9.*청크 3/9", nodes, range(3, 20))
        blocked, = loads.dep.docs.get_audit_log(event_type="pack_load_blocked")
        assert blocked["details"]["bases"] == {"nodes": 9, "docs": 9, "chunks": 9}
    else:
        loads.dep.env.record(batch(law_item(target)))
        done = _round(loads, nodes, range(3, 20))
        assert done["node_del"] == done["chunk_del"] == 3
