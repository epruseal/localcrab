"""적재와 마감의 결과가 실패를 숨기지 않는다 (#161의 첫 단계, #749, #752, #334의 3번).

저장소 밖의 적재기는 반환값과 종료 코드만 본다. 그래서 끝나지 않은 정리, 확인하지 못한 수, 거부한 입력이
모두 반환값에 나타나는지 본다. 실제 저장소를 쓴다. 실패는 저장소의 공개 메서드 하나를 감싸 넣는다.
PostgreSQL은 ``tests/test_finalize_pg.py``가 같은 계약을 실제 서버로 본다.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from opencrab import locking
from opencrab.auth import principal_scope
from opencrab.pack import load as pack_load
from opencrab.pack.schema import PackSchemaError
from opencrab.stores import sql_store
from tests.test_pack_load_r22_finalize_protect import (
    _LAYOUTS,
    _doc_spaces,
    _finalize,
    _graph_ids,
    _live,
    _set_props,
    _source_ids,
    _vector_ids,
)
from tests.test_single_incremental_load import (
    _FIRST,
    OTHER,
    PACK,
    _chunk,
    _connection,
    _Env,
    _node,
    _seed_write,
    _write_jsonl,
)

_COUNTS = ("node_del", "chunk_del", "edge_del", "vec_orphan_del", "doc_orphan_del",
           "delete_failed", "delete_deferred")


@pytest.fixture(params=_LAYOUTS)
def env(request, tmp_path, monkeypatch):
    env = _Env(request.param, tmp_path / request.param, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        yield env
    finally:
        env.close()


@pytest.fixture
def five(tmp_path, monkeypatch):
    env = _Env("five", tmp_path / "five", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        yield env
    finally:
        env.close()


@pytest.fixture
def single(tmp_path, monkeypatch):
    env = _Env("single", tmp_path / "single", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        yield env
    finally:
        env.close()


def _fail_when(monkeypatch, store, name, hit):
    """`hit(args)`가 참인 호출만 실패시킨다. 나머지는 실제 메서드로 간다."""
    real = getattr(store, name)

    def wrapped(*args, **kwargs):
        if hit(args):
            raise RuntimeError("주입된 삭제 실패")
        return real(*args, **kwargs)

    monkeypatch.setattr(store, name, wrapped)


def _counts(res):
    return tuple(res[key] for key in _COUNTS)


# ───────────────────── 실패한 삭제와 미룬 삭제 ─────────────────────


# 축마다 (저장소, 메서드, 실패시킬 호출, 다섯 파일의 기대, 단일의 기대). 기대는 `_COUNTS` 순서다.
# 입력에서 노드 n6, n7과 청크 c6, c7과 엣지 n4-n5를 뺀다. n6, n7에는 엣지가 없다.
# 벡터와 원본은 배치로 지운다. 다섯 파일은 배치 실패에 재시도가 없어 배치의 id를 모두 센다.
_AXES = {
    "doc": ("docs", "delete_node_doc", lambda a: a[1] == "n6",
            (1, 2, 1, 4, 1, 1, 1), (1, 2, 1, 4, 1, 1, 1)),
    "vector": ("vec", "delete", lambda a: "n6" in a[0],
               (0, 0, 1, 0, 2, 4, 4), (1, 2, 1, 3, 2, 1, 1)),
    "node": ("graph", "delete_node", lambda a: a[1] == "n6",
             (1, 2, 1, 4, 2, 1, 0), (1, 2, 1, 4, 2, 1, 0)),
    "source": ("docs", "delete_sources_with_state", lambda a: "c6" in a[0],
               (2, 0, 1, 4, 2, 2, 0), (2, 1, 1, 4, 2, 1, 0)),
    "edge": ("graph", "delete_edge", lambda a: a[:3] == ("n4", "cites", "n5"),
             (2, 2, 0, 4, 2, 1, 0), (2, 2, 0, 4, 2, 1, 0)),
}


@pytest.mark.parametrize("axis", ["doc", "node", "edge"])
def test_finalize_retries_the_whole_batch(single, monkeypatch, caplog, axis):
    """둘째 행을 지운 직후 실패한다. 되돌린 첫 행도 다시 지우고 마지막 행까지 처리한다."""
    env = single
    live = _live(env)
    nodes = set(live["nodes"]) - {"n6", "n7", "n8"}
    store, name, *_ = _AXES[axis]
    real = getattr(getattr(env, store), name)
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(args)
        result = real(*args, **kwargs)
        if len(calls) >= 2 and args == calls[1]:
            raise RuntimeError("둘째 행 삭제 실패")
        return result

    monkeypatch.setattr(getattr(env, store), name, fail_second)
    # 새 입력에만 있는 관계가 하나다. 옛 관계 셋은 모두 삭제 대상이다.
    res = _finalize(env, live, nodes, live["chunks"], edges={("n4", "cites", "n1")})
    assert len(calls) == 5 and calls[:2] == calls[2:4] and len(set(calls)) == 3, calls
    assert caplog.text.count(f"reason={axis}_delete_failed") == 1
    assert _counts(res) == {
        "doc": (2, 0, 3, 3, 2, 1, 1),
        "node": (2, 0, 3, 3, 3, 1, 0),
        "edge": (3, 0, 2, 3, 3, 1, 0),
    }[axis]
    after = _live(env)
    kept = set() if axis == "edge" else {calls[1][1]}
    assert set(after["nodes"]) == nodes | kept
    assert set(after["doc_node_spaces"]) == (nodes | kept if axis == "doc" else nodes)
    assert after["edges"] == ({calls[1]} if axis == "edge" else set())


def test_finalize_skips_empty_delete_units(single):
    """삭제 후보가 없으면 진입 검사에 필요한 쓰기 단위만 연다."""
    live = _live(single)
    with (
        patch.object(pack_load, "_loader_write_unit", wraps=pack_load._loader_write_unit) as units,
        patch.object(pack_load, "sleep") as pause,
    ):
        res = _finalize(single, live, live["nodes"], live["chunks"])
    assert _counts(res) == (0, 0, 0, 0, 0, 0, 0)
    assert units.call_count == 1
    pause.assert_not_called()


@pytest.mark.parametrize("elapsed, outer, pauses", [
    ((0.5, 0.5, 0.5), False, [1, 2]),
    ((0.25, 0.25, 0.25), False, [2]),
    ((0.5, 0.125, 0.125), False, [1]),
    ((0.125, 0.125, 0.125), False, []),
    ((0.5, 0.5, 0.5), True, []),
])
def test_finalize_yields_between_units(env, monkeypatch, elapsed, outer, pauses):
    """잠금을 쥔 시간을 모은다. 다음 단위가 있고 잠금을 놓았을 때만 쉬고, 쉬면 처음부터 다시 모은다."""
    live = _live(env)
    now = 0.0
    deleted = 0
    sleeps = []
    delete = env.graph.delete_edge

    def timed_delete(*args, **kwargs):
        nonlocal now, deleted
        now += elapsed[deleted]
        deleted += 1
        return delete(*args, **kwargs)

    def pause(seconds):
        nonlocal now
        sleeps.append((deleted, seconds, locking.held_write_lock_dir()))
        now += seconds

    monkeypatch.setattr(pack_load, "_FINALIZE_BATCH", 1)
    monkeypatch.setattr(pack_load, "monotonic", lambda: now)
    monkeypatch.setattr(sql_store, "monotonic", lambda: now)
    monkeypatch.setattr(pack_load, "sleep", pause)
    monkeypatch.setattr(env.graph, "delete_edge", timed_delete)
    with locking.write_lock(str(env.d)) if outer else nullcontext():
        res = _finalize(env, live, live["nodes"], live["chunks"], edges={("n4", "cites", "n1")})
    assert res["edge_del"] == 3
    assert sleeps == ([(n, 0.12, None) for n in pauses] if env.shared is not None else [])


@pytest.mark.parametrize("cascaded", [False, True])
def test_finalize_records_time_once_per_changed_unit(single, monkeypatch, cascaded):
    """지운 묶음마다 팩의 변경 시각을 한 번 남긴다. 연쇄 삭제만 확인한 묶음은 건너뛴다."""
    live = _live(single)
    drop = {"n6", "n7", "n2" if cascaded else "n8"}
    write_unit = pack_load._loader_write_unit
    stamps = []

    @contextmanager
    def observe(*args, **kwargs):
        with write_unit(*args, **kwargs) as locked_at:
            before = record.call_count
            yield locked_at
            stamps.append(record.call_count - before)

    monkeypatch.setattr(pack_load, "_loader_write_unit", observe)
    monkeypatch.setattr(pack_load, "_FINALIZE_BATCH", 2)
    monkeypatch.setattr(pack_load, "_FINALIZE_SECONDS", float("inf"))
    with patch.object(pack_load, "record_pack_write", wraps=pack_load.record_pack_write) as record:
        res = _finalize(single, live, set(live["nodes"]) - drop, live["chunks"],
                        edges={("n4", "cites", "n5")})
    assert _counts(res) == (3, 0, 0 if cascaded else 2, 3, 3, 0, 0)
    assert all(call.args[1] == PACK for call in record.call_args_list)
    # 진입 검사, 문서 행 두 묶음, 벡터, 노드 두 묶음, 엣지 순서다.
    assert stamps == [0, 1, 1, 1, 1, 1, 0 if cascaded else 1]


@pytest.mark.parametrize("elapsed, checks, expected", [
    (0, 0, [3, 3]),
    (0.25, 0, [2, 2, 2]),
    (0.25, 0.25, [1] * 6),
])
def test_finalize_limits_units_by_count_and_time(single, monkeypatch, elapsed, checks, expected):
    """잠금을 잡은 뒤의 검사 시간도 묶음의 0.5초에 포함한다."""
    env = single
    live = _live(env)
    monkeypatch.setattr(pack_load, "_FINALIZE_BATCH", 3)
    now = 0.0
    monkeypatch.setattr(pack_load, "monotonic", lambda: now)
    monkeypatch.setattr(sql_store, "monotonic", lambda: now)
    monkeypatch.setattr(pack_load, "sleep", lambda seconds: None)
    layout = env.shared.require_write_layout

    def check_layout(**kwargs):
        nonlocal now
        now += checks
        return layout(**kwargs)

    monkeypatch.setattr(env.shared, "require_write_layout", check_layout)
    units = []
    pending = 0
    real = env.graph.delete_node

    def committed():
        nonlocal pending
        units.append(pending)
        pending = 0

    def observe(*args):
        nonlocal now, pending
        if not pending:
            env.shared.after_commit(committed)
        pending += 1
        now += elapsed
        return real(*args)

    monkeypatch.setattr(env.graph, "delete_node", observe)
    res = _finalize(env, live, {"n1", "n2"}, live["chunks"])
    assert res["node_del"] == 6
    assert units == expected


def test_finalize_resumes_after_interrupted_batch(single, monkeypatch):
    """첫 묶음은 남고 둘째 묶음은 전부 되돌아간다. 새 스냅숏으로 나머지를 지운다."""
    env = single
    live = _live(env)
    nodes = {"n1", "n2", "n3"}
    real = env.graph.delete_node
    calls = []

    def interrupt(kind, key):
        calls.append(key)
        result = real(kind, key)
        if len(calls) == 4:
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(pack_load, "_FINALIZE_BATCH", 2)
    monkeypatch.setattr(env.graph, "delete_node", interrupt)
    with pytest.raises(KeyboardInterrupt):
        _finalize(env, live, nodes, live["chunks"])
    after = _live(env)
    assert set(after["nodes"]) == set(live["nodes"]) - set(calls[:2])
    assert set(after["doc_node_spaces"]) == nodes
    assert _counts(_finalize(env, after, nodes, live["chunks"])) == (3, 0, 0, 0, 0, 0, 0)
    assert set(_live(env)["nodes"]) == nodes


@pytest.mark.parametrize("restore", [False, True])
def test_finalize_checks_cascades_together(single, monkeypatch, caplog, restore):
    """원문을 지울 때 되살아난 관계만 다시 지운다. 연쇄 삭제는 한 줄로 알린다."""
    env = single
    live = _live(env)
    conn = env.shared.connection()
    key = ("n1", "cites", "n2")
    row = conn.execute("SELECT * FROM graph_edges WHERE from_id=? AND relation=? AND to_id=?", key).fetchone()
    real_sources = env.docs.delete_sources_with_state

    def restore_edge(ids):
        result = real_sources(ids)
        conn.execute(f"INSERT INTO graph_edges VALUES ({','.join('?' * len(row))})", tuple(row))
        return result

    if restore:
        monkeypatch.setattr(env.docs, "delete_sources_with_state", restore_edge)
    calls = []
    real_edge = env.graph.delete_edge

    def observe(*args, **kwargs):
        calls.append(args)
        return real_edge(*args, **kwargs)

    monkeypatch.setattr(env.graph, "delete_edge", observe)
    caplog.set_level(logging.INFO, logger=pack_load.log.name)
    reads = []

    def trace(statement):
        if "FROM main.graph_edges" in statement and "IN (VALUES" in statement:
            reads.append((env.shared.in_unit_of_work, conn.in_transaction))

    conn.set_trace_callback(trace)
    try:
        res = _finalize(env, live, set(live["nodes"]) - {"n2"}, set(live["chunks"]) - {"c1"},
                        edges={("n4", "cites", "n5")})
    finally:
        conn.set_trace_callback(None)
    assert calls == ([key] if restore else [])
    assert reads == [(True, True)]
    assert res["edge_del"] == int(restore) and res["delete_failed"] == 0
    assert _live(env)["edges"] == {("n4", "cites", "n5")}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    messages = [r.getMessage() for r in caplog.records if "confirmed_node_cascade" in r.getMessage()]
    assert len(messages) == 1 and f"count={2 - int(restore)} " in messages[0]


def test_finalize_warns_for_missing_edges_and_records_one_removal(single, monkeypatch, caplog):
    """노드는 남는다. 이미 없는 엣지마다 경고하고 같은 묶음에서 지운 한 건의 시각을 남긴다."""
    live = _live(single)
    missing = {("n1", "cites", "n2"), ("n2", "cites", "n3")}

    def remove_edges():
        for edge in missing:
            assert single.graph.delete_edge(*edge, owner_pack_id=PACK)

    _seed_write(single, remove_edges)
    monkeypatch.setattr(pack_load, "_FINALIZE_SECONDS", float("inf"))
    with patch.object(pack_load, "record_pack_write", wraps=pack_load.record_pack_write) as record:
        res = _finalize(single, live, live["nodes"], live["chunks"], edges={("n4", "cites", "n1")})
    assert _counts(res) == (0, 0, 1, 0, 0, 0, 0)
    assert caplog.text.count("reason=missing_or_owner_conflict") == len(missing)
    for src, rel, dst in missing:
        assert f"{src}-{rel}->{dst} reason=missing_or_owner_conflict" in caplog.text
    record.assert_called_once()
    assert record.call_args.args[1] == PACK


def test_finalize_counts_false_edges_once_after_retry(single, monkeypatch, caplog, capsys):
    """한 건의 False가 다음 건을 막지 않는다. 되돌린 시도는 경고나 진행 건수에 넣지 않는다."""
    env = single
    live = _live(env)
    monkeypatch.setattr(pack_load, "_FINALIZE_PROGRESS", 4)
    real = env.graph.delete_edge
    calls = []

    def delete(*key, **kwargs):
        calls.append(key)
        if key == calls[0]:
            return False
        if len(calls) == 2:
            raise RuntimeError("한 번만 실패")
        return real(*key, **kwargs)

    monkeypatch.setattr(env.graph, "delete_edge", delete)
    res = _finalize(env, live, set(live["nodes"]) - {"n6", "n7", "n8"}, live["chunks"],
                    edges={("n4", "cites", "n1")})
    assert _counts(res) == (3, 0, 2, 3, 3, 0, 0)
    assert _live(env)["edges"] == {calls[0]}
    assert caplog.text.count("reason=missing_or_owner_conflict") == 1
    assert [line for line in capsys.readouterr().out.splitlines() if "…삭제" in line] == [
        "    …삭제(증분) 4", "    …삭제(증분) 8"]


def test_finalize_batch_preserves_version_rows(tmp_path, monkeypatch, caplog):
    """일반 노드만 묶어 지운다. 판본의 노드, 원문과 벡터는 모두 남는다."""
    from tests._version_env import VersionEnv, batch, event_item

    env = VersionEnv(tmp_path / "store", monkeypatch)
    try:
        for key in ("n1", "n2", "n3"):
            env.seed_node(key)
        env.record(batch(event_item("event")))
        live = _live(env)
        owned = live["version_owned"]
        assert owned["nodes"] and owned["sources"]
        caplog.set_level(logging.INFO, logger=pack_load.log.name)
        res = _finalize(env, live, {"n1"}, set())
        assert _counts(res) == (2, 0, 0, 0, 2, 0, 0)
        assert set(res["version_targets_absent"]) == owned["targets"]
        assert "reason=version_owned" in caplog.text
        assert _live(env)["version_owned"] == owned
        assert env.violations() == {}
    finally:
        env.close()


def _finalize_without(env, *, live=None, vec=None):
    live = _live(env) if live is None else live
    edges = {edge for edge in live["edges"] if edge[0] != "n4"}
    assert len(edges) == len(live["edges"]) - 1, "전제"
    return _finalize(env, live, set(live["nodes"]) - {"n6", "n7"}, set(live["chunks"]) - {"c6", "c7"},
                     vec=vec, edges=edges)


@pytest.mark.parametrize("axis", sorted(_AXES))
def test_a_failed_delete_is_counted_on_every_axis(env, monkeypatch, capsys, axis):
    store, name, hit, expected_five, expected_single = _AXES[axis]
    _fail_when(monkeypatch, getattr(env, store), name, hit)
    res = _finalize_without(env)
    expected = expected_five if env.layout == "five" else expected_single
    assert _counts(res) == expected, res
    assert f"/ 실패 {expected[5]} / 보류 {expected[6]}\n" in capsys.readouterr().out


def test_a_clean_finalize_reports_zero_failures(env):
    """대조군. 실패가 없으면 두 수가 0이고 키는 그대로 있다."""
    res = _finalize_without(env)
    assert _counts(res) == (2, 2, 1, 4, 2, 0, 0), res
    assert set(res) == set(_COUNTS)


def test_a_retried_batch_is_not_a_failure(tmp_path, monkeypatch):
    """단일 모드에서 배치가 실패하고 id별 재시도가 성공하면 실패로 세지 않고 지운 수를 센다."""
    env = _Env("single", tmp_path / "single", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        for store, name in ((env.vec, "delete"), (env.docs, "delete_sources_with_state")):
            _fail_when(monkeypatch, store, name, lambda a: len(a[0]) > 1)
        assert _counts(_finalize_without(env)) == (2, 2, 1, 4, 2, 0, 0)
    finally:
        env.close()


class _Unavailable:
    """모양은 있는데 가용하지 않은 벡터 저장소다(연결 실패와 같은 갈래)."""

    available = False

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_an_unverified_vector_backend_shows_up_as_deferred(five):
    """실패한 호출이 없어도 정리가 끝나지 않았다. 남긴 노드 둘, 원본 둘, 소유 행 없는 벡터 하나를 센다."""
    five.vec.upsert_texts(["고아"], [{"pack_id": PACK}], ["ownerless"])
    res = _finalize_without(five, vec=_Unavailable(five.vec))
    assert _counts(res) == (0, 0, 1, 0, 2, 0, 5), res
    assert {"n6", "n7"} <= _graph_ids(five) and {"c6", "c7"} <= _source_ids(five)
    assert {"n6", "n7", "c6", "c7", "ownerless"} <= _vector_ids(five)


def test_unverified_backend_counts_a_reclaimable_shared_slot_but_not_a_protected_one(five):
    """다른 팩 원본만 남은 id의 우리 슬롯은 회수 대상이라 센다. 앵커가 된 노드의 슬롯은 지우면 안 되므로 뺀다."""
    five.docs.upsert_source("shared", "다른 팩 본문", {"pack_id": OTHER})
    five.vec.upsert_texts(["우리 슬롯"], [{"pack_id": PACK}], ["shared"])
    live = _live(five)
    _set_props(five, "graph_nodes", "node_id='n6'", (), created_by="title-backfill")
    down = _Unavailable(five.vec)
    res = _finalize(five, live, set(live["nodes"]) - {"n6"}, set(live["chunks"]), vec=down)
    assert _counts(res) == (0, 0, 0, 0, 0, 0, 1), res
    res = _finalize(five, _live(five), set(live["nodes"]) - {"n6"}, set(live["chunks"]))
    assert res["vec_orphan_del"] == 1 and "shared" not in _vector_ids(five), "저장소가 돌아온 다음 실행은 회수한다"


def test_an_unreadable_vector_store_is_not_an_absent_one(tmp_path, monkeypatch):
    """확장을 적재할 수 없는 sqlite3에서 연 실제 저장소는 "벡터 저장소 없음"이 아니다. 소유 행을 남긴다."""
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    env = _Env("five", tmp_path / "five", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        before = _vector_ids(env)

        def no_extension(self, conn):
            raise AttributeError("enable_load_extension")

        with monkeypatch.context() as patch:
            patch.setattr(SqliteVecStore, "_configure_connection", no_extension)
            broken = SqliteVecStore(env.vec._db_path, env.vec._ef, dim=env.vec._dim)
            assert broken.available is False and not hasattr(broken, "_conn"), "전제"
            live = pack_load.live_pack_state(PACK, env.graph, env.docs, broken)
            assert live["vec_ids_confirmed"] is False
            res = _finalize_without(env, live=live, vec=broken)
        assert _counts(res) == (0, 0, 1, 0, 2, 0, None), res
        assert {"n6", "n7"} <= _graph_ids(env) and {"c6", "c7"} <= _source_ids(env)
        assert _vector_ids(env) == before
    finally:
        env.close()


def test_a_failed_shared_slot_delete_counts_only_the_requested_ids(five, monkeypatch):
    """다른 팩 노드와 id가 같은 원본 둘. 우리 슬롯 하나만 지우려다 실패하면 하나로 센다.

    다른 팩이 슬롯을 가진 원본은 벡터를 기다릴 까닭이 없으므로 지운다.
    """
    for ident, owner in (("o1", PACK), ("o2", OTHER)):
        five.docs.upsert_source(ident, ident, {"pack_id": PACK})
        five.vec.upsert_texts([ident], [{"pack_id": owner}], [ident])
    live = _live(five)
    calls = []

    def fail(ids, **kwargs):
        calls.append(list(ids))
        raise RuntimeError("주입된 삭제 실패")

    with monkeypatch.context() as patch:
        patch.setattr(five.vec, "delete", fail)
        res = _finalize(five, live, set(live["nodes"]), set(live["chunks"]) - {"o1", "o2"})
    assert calls == [["o1"]]
    assert (res["delete_failed"], res["delete_deferred"], res["chunk_del"]) == (1, 1, 1), res
    assert "o1" in _source_ids(five) and "o2" not in _source_ids(five)
    assert "o2" in _vector_ids(five, OTHER)


def test_an_unreadable_shared_slot_owner_counts_every_candidate(five, monkeypatch):
    """소유를 읽지 못하면 어느 슬롯이 우리 것인지 모른다. 후보를 모두 실패로 세고 원본을 남긴다."""
    for ident, owner in (("o1", PACK), ("o2", OTHER)):
        five.docs.upsert_source(ident, ident, {"pack_id": PACK})
        five.vec.upsert_texts([ident], [{"pack_id": owner}], [ident])
    live = _live(five)
    _fail_when(monkeypatch, five.vec, "_slot_owners", lambda a: True)
    res = _finalize(five, live, set(live["nodes"]), set(live["chunks"]) - {"o1", "o2"})
    assert (res["delete_failed"], res["delete_deferred"], res["chunk_del"]) == (2, 2, 0), res
    assert {"o1", "o2"} <= _source_ids(five)


def test_the_migration_early_return_carries_both_keys(env):
    """이관의 이른 반환도 같은 키를 낸다. 키가 없으면 옛 버전과 구별되지 않는다."""
    live = _live(env)
    with principal_scope(env.principal):
        res = pack_load.incremental_finalize(
            PACK, env.graph, env.docs, env.vec, live, set(live["nodes"]), set(live["chunks"]), set(live["edges"]),
            False, len(live["nodes"]), len(live["chunks"]), sql=env.sql, migration=True)
    assert _counts(res) == (0,) * 7


def test_unlisted_vectors_make_the_deferred_count_unknown(env, capsys):
    """스냅숏이 벡터 id를 열거하지 못했으면 남은 고아가 있는지 모른다. 0이 아니라 미확인이다.

    마감 때는 저장소가 돌아와 있다. 청크 벡터는 후보가 있으므로 지우지만 고아 후보는 없다.
    """
    with principal_scope(env.principal):
        live = pack_load.live_pack_state(PACK, env.graph, env.docs, _Unavailable(env.vec))
    assert live["vec_ids"] == set() and live["vec_ids_confirmed"] is False, "전제"
    res = _finalize(env, live, set(live["nodes"]), set(live["chunks"]))
    assert _counts(res) == (0, 0, 0, 0, 0, 0, None), res
    assert "/ 실패 0 / 보류 미확인\n" in capsys.readouterr().out
    assert _live(env)["vec_ids_confirmed"] is True


class _NoVectorStore:
    available = False


def test_a_missing_vector_store_is_not_unknown(five):
    """벡터 저장소가 아예 없는 구성은 지울 벡터가 없다. 미확인이 아니다."""
    with principal_scope(five.principal):
        live = pack_load.live_pack_state(PACK, five.graph, five.docs, _NoVectorStore())
    assert live["vec_ids_confirmed"] is False, "전제"
    res = _finalize_without(five, live=live, vec=_NoVectorStore())
    assert _counts(res) == (2, 2, 1, 0, 2, 0, 0), res


def test_skipped_edge_cleanup_shows_up_as_deferred(env):
    """반영 엣지가 0건이면 엣지 정리를 건너뛴다. 이번에 지운 노드에 걸린 엣지는 남지 않으므로 세지 않는다."""
    live = _live(env)
    res = _finalize(env, live, set(live["nodes"]) - {"n3"}, set(live["chunks"]), edges=set())
    assert _counts(res) == (1, 0, 0, 1, 1, 0, 2), res


def test_intended_protection_is_neither_failed_nor_deferred(env):
    """앵커가 된 후보와 다른 팩 원본이 된 후보는 지우면 안 되는 행이다. 남은 정리로 세지 않는다."""
    live = _live(env)
    _set_props(env, "graph_nodes", "node_id='n6'", (), created_by="title-backfill")
    res = _finalize(env, live, set(live["nodes"]) - {"n6"}, set(live["chunks"]))
    assert "n6" in _graph_ids(env) and _doc_spaces(env, "n6") == {"resource"}
    assert _counts(res) == (0, 0, 0, 0, 0, 0, 0), res


# ───────────────────── 벡터 삭제 수 ─────────────────────


def test_vector_count_excludes_ids_without_a_slot(env):
    """스냅숏 뒤 이미 없어진 슬롯은 요청해도 지운 수에 들지 않는다."""
    live = dict(_live(env))
    live["vec_ids"] = set(live["vec_ids"]) | {"gone1", "gone2"}
    res = _finalize(env, live, set(live["nodes"]) - {"n6"}, set(live["chunks"]))
    assert res["vec_orphan_del"] == 1 and res["delete_failed"] == 0, res


def test_unreported_vector_count_is_unknown(env, monkeypatch, capsys):
    """저장소가 행 수를 보고하지 않으면 0이나 요청 수로 바꾸지 않는다."""
    real = env.vec.delete

    def silent(ids, **kwargs):
        real(ids, **kwargs)

    monkeypatch.setattr(env.vec, "delete", silent)
    res = _finalize_without(env)
    assert res["vec_orphan_del"] is None and res["delete_failed"] == 0, res
    assert "/ 벡터고아 미확인 /" in capsys.readouterr().out


def test_store_delete_returns_the_number_of_removed_rows(env):
    def run(ids):
        return _seed_write(env, lambda: env.vec.delete(ids))

    assert run([]) == 0
    assert run(["c1", "c2", "없는 id"]) == 2
    assert run(["c1"]) == 0


# ───────────────────── 삭제 뒤의 대사 (#749) ─────────────────────


def _break_vector_shape(monkeypatch, env):
    monkeypatch.setattr(pack_load, "_vec_backend", _raise)


def _break_vector_query(monkeypatch, env):
    monkeypatch.setattr(pack_load, "_vec_backend",
                        lambda _vec: ("sql", SimpleNamespace(execute=_raise), "vectors_kure"))


def _break_graph_count(monkeypatch, env):
    monkeypatch.setattr(pack_load, "build_count_sql", _raise)


def _break_version_report(monkeypatch, env):
    monkeypatch.setattr(pack_load, "_finalize_version_report", _raise)


def _raise(*_args, **_kwargs):
    raise RuntimeError("주입된 읽기 실패")


_RECONCILE = {
    "shape": (_break_vector_shape, "vector_count_failed", {"vec"}),
    "query": (_break_vector_query, "vector_count_failed", {"vec"}),
    "graph": (_break_graph_count, "live_count_failed", {"graph", "doc", "vec"}),
    "version": (_break_version_report, "version_report_failed", set()),
}


@pytest.mark.parametrize("stage", sorted(_RECONCILE))
def test_reconciliation_failure_keeps_the_deletion_counts(env, monkeypatch, capsys, caplog, stage):
    breaker, reason, unknown = _RECONCILE[stage]
    live = _live(env)
    breaker(monkeypatch, env)
    capsys.readouterr()
    with caplog.at_level(logging.WARNING):
        res = _finalize_without(env, live=live)
    assert _counts(res) == (2, 2, 1, 4, 2, 0, 0), res
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and "3원 대사:" in lines[0] and "증분 삭제: 노드 2 / 청크 2 / 엣지 1" in lines[1], lines
    parts = lines[0].split("3원 대사: ")[1].split(" / ")
    assert {part.split(" ")[0] for part in parts if "미확인" in part} == unknown, parts
    warned = [r.getMessage() for r in caplog.records if f"reason={reason}" in r.getMessage()]
    assert len(warned) == 1 and "error=RuntimeError" in warned[0] and "주입된" not in warned[0], warned
    if stage == "version":
        assert (res["version_owned"], res["version_targets_absent"], res["versions_absent"]) == (None, None, None)
    else:
        assert "version_owned" not in res


@pytest.mark.parametrize("stage", sorted(_RECONCILE))
def test_reconciliation_failure_inside_a_postgres_unit_propagates(five, monkeypatch, stage):
    """바깥 PostgreSQL 작업 단위에서는 실패한 질의가 앞의 삭제까지 되돌린다. 성공한 dict를 내지 않는다.

    호출자가 그 예외를 잡아도 커밋하지 못하게 단위를 rollback 전용으로 표시한다.
    """
    marked = []
    live = _live(five)
    _RECONCILE[stage][0](monkeypatch, five)
    unit = SimpleNamespace(active=True, mark_rollback_only=lambda: marked.append(True))
    monkeypatch.setattr(five.vec, "_pg_uow", unit, raising=False)
    with pytest.raises(RuntimeError, match="주입된 읽기 실패"):
        _finalize_without(five, live=live)
    assert marked


@pytest.mark.parametrize("stage", sorted(_RECONCILE))
def test_reconciliation_failure_after_a_file_swap_propagates(tmp_path, monkeypatch, stage):
    """단일 파일이 바뀐 뒤의 읽기 실패는 미확인이 아니다. 동일성 검사의 예외를 그대로 낸다."""
    env = _Env("single", tmp_path / "single", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)

        def changed():
            raise ValueError("SQLite file identity changed")

        def swap_and_fail(*_args, **_kwargs):
            monkeypatch.setattr(env.shared, "connection", changed)
            raise RuntimeError("주입된 읽기 실패")

        monkeypatch.setattr(f"{__name__}._raise", swap_and_fail)
        _RECONCILE[stage][0](monkeypatch, env)
        with pytest.raises(ValueError, match="identity changed"):
            _finalize_without(env, live=live)
    finally:
        monkeypatch.undo()
        env.close()



# ───────────────────── 저장할 수 없는 청크 메타데이터 (#334의 3번) ─────────────────────


def _metadata(env, chunk_id):
    with _connection(env.paths["vec"]) as conn:
        vector = conn.execute("SELECT metadata FROM vectors_kure WHERE node_id=?", (chunk_id,)).fetchall()
    with _connection(env.paths["doc"]) as conn:
        source = conn.execute("SELECT metadata FROM doc_sources WHERE source_id=?", (chunk_id,)).fetchall()
    assert len(vector) == len(source) == 1
    return vector[0][0], source[0][0]


_NAN = float("nan")


@pytest.mark.parametrize("change", [{"metadata": {"score": _NAN}}, {"metadata": {"score": float("inf")}},
                                    {"metadata": {"score": float("-inf")}}, {"document_id": [_NAN]}],
                         ids=["nan", "inf", "-inf", "nested"])
def test_non_finite_chunk_metadata_is_an_error_and_changes_nothing(env, tmp_path, change):
    """메타데이터만 바뀐 청크의 비유한 수는 `err`다. 벡터와 원본이 모두 옛 값이고 옆 청크는 갱신된다.

    `nested`는 재임베딩으로 넘기면 틀리는 사례다. SQLite 벡터 저장소는 리스트를 문자열로 바꿔 받아들이므로
    벡터만 새 값이 되고 원본 쓰기가 실패한다.
    """
    before = _metadata(env, "c1")
    rows = [{**_chunk(1), **change}, {**_chunk(2), "metadata": {"score": 0.5}}]
    path = _write_jsonl(tmp_path / "chunks.jsonl", rows)
    with principal_scope(env.principal):
        res = pack_load.load_chunks_incremental(PACK, path, env.vec, env.docs, _live(env)["chunks"], sql=env.sql)
    assert (res[2], res[4]) == (1, 1), res
    assert _metadata(env, "c1") == before
    vector, source = (json.loads(raw) for raw in _metadata(env, "c2"))
    assert vector["score"] == source["score"] == 0.5


@pytest.mark.parametrize("meta", [{"score": float("nan")}, {1: "a", "1": "b"}])
def test_metadata_update_rejects_unstorable_json(five, meta):
    """거부는 False가 아니다. False는 재임베딩으로 넘어가라는 뜻이다."""
    before = _metadata(five, "c1")
    with pytest.raises(ValueError):
        pack_load._vec_meta_update(five.vec, "c1", {"pack_id": PACK, **meta}, PACK)
    assert _metadata(five, "c1") == before


# ───────────────────── 빈 유형과 빈 id의 노드 (#752) ─────────────────────


def _rows(env):
    with _connection(env.paths["graph"]) as conn:
        graph = conn.execute("SELECT node_type, node_id FROM graph_nodes").fetchall()
    with _connection(env.paths["doc"]) as conn:
        doc = conn.execute("SELECT node_type, node_id FROM doc_nodes").fetchall()
    return set(graph), set(doc), _vector_ids(env)


_EMPTY = {"type": ("", "x1"), "id": ("Document", "")}


@pytest.mark.parametrize("field", sorted(_EMPTY))
def test_graph_store_refuses_an_empty_identity(env, field):
    before = _rows(env)
    node_type, node_id = _EMPTY[field]
    with pytest.raises(ValueError, match="non-empty"):
        _seed_write(env, lambda: env.graph.upsert_node(node_type, node_id, {"pack_id": PACK}, "resource"))
    assert _rows(env) == before


@pytest.mark.parametrize("field", sorted(_EMPTY))
def test_graph_batch_with_an_empty_identity_writes_no_row(five, field):
    """묶음은 전부 검증한 뒤 쓴다. 정상 행도 남지 않는다. 단일 파일은 묶음 쓰기 자체를 거부한다."""
    before = _rows(five)
    node_type, node_id = _EMPTY[field]
    good = {"node_type": "Document", "node_id": "good", "properties": {"pack_id": PACK}, "space_id": "resource"}
    with pytest.raises(ValueError, match="non-empty"):
        five.graph.upsert_nodes_batch([good, {**good, "node_type": node_type, "node_id": node_id}])
    assert _rows(five) == before
    assert five.graph.upsert_nodes_batch([good]) == 1, "대조군"


@pytest.mark.parametrize("field", sorted(_EMPTY))
@pytest.mark.parametrize("path", ["full", "incremental"])
def test_loaders_never_store_an_empty_identity(env, tmp_path, field, path):
    """빈 id가 있는 파일은 쓰기 전에 거부한다(#1353). 빈 유형은 변환이 공간의 기본 유형으로 바꾼다."""
    graph, doc, vectors = _rows(env)
    node_type, node_id = _EMPTY[field]
    rows = [_node("good"), _node(node_id, node_type=node_type, label="빈 식별자")]
    nodes = _write_jsonl(tmp_path / "nodes.jsonl", rows)
    live = _live(env)
    refused = pytest.raises(PackSchemaError, match=r"nodes\.jsonl:2 id") if field == "id" else nullcontext()
    with principal_scope(env.principal), refused:
        if path == "full":
            res = pack_load.load_nodes(PACK, nodes, env.builder, {})[1:]
        else:
            res = pack_load.load_nodes_incremental(PACK, nodes, env.builder, {}, live["nodes"], env.graph, env.docs,
                                                   live["doc_node_spaces"], vec=env.vec, sql=env.sql)[3:5]
        assert res == (0, 0)
    stored = set() if field == "id" else {"good", node_id}
    after_graph, after_doc, after_vectors = _rows(env)
    assert after_graph - graph == after_doc - doc == {("Document", ident) for ident in stored}
    assert after_vectors - vectors == stored
