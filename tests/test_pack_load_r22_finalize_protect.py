"""증분 마감의 쓰기 전 보호 (#724, #725, #728, #653).

- #724: 청크 벡터 삭제는 재판정 시점에 남는 그래프 노드(앵커 포함)의 슬롯을 지우지 않는다.
- #725: 단일 모드에서 그래프 노드 삭제가 소유 충돌로 거부될 후보는 쓰기 전에 알리고,
  그 후보의 문서와 벡터도 지우지 않는다.
- #728: 상태 스냅샷 뒤 앵커가 되거나 타입이 바뀐 후보는 지우지 않는다.
- #653: 마감 끝 대사의 가용성 읽기가 실패해도 반환 dict 를 돌려주고 벡터 칸을 미확인으로 낸다.

같은 합성 상태를 다섯 파일 모드와 단일 SQLite 모드에서 만든다(`_Env`). 스냅샷 뒤의 다른
쓰기 주체는 저장소 API 를 거치지 않는 원시 SQL 로 흉내 낸다.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

import tests.test_single_incremental_load as base
from opencrab.auth import principal_scope
from opencrab.pack import load as pack_load
from tests._document_indexes import drop_document_indexes
from tests.test_single_incremental_load import (
    _FIRST,
    OTHER,
    PACK,
    _Env,
    _other_rows,
    _seed_write,
)

_LAYOUTS = ["five", "single"]


def _live(env):
    with principal_scope(env.principal):
        return pack_load.live_pack_state(PACK, env.graph, env.docs, env.vec)


def _finalize(env, live, nodes, chunks, *, vec=None, edges=None):
    with principal_scope(env.principal):
        return pack_load.incremental_finalize(
            PACK, env.graph, env.docs, env.vec if vec is None else vec, live,
            set(nodes), set(chunks), set(live["edges"] if edges is None else edges),
            True, len(nodes), len(chunks), sql=env.sql)


def _vector_ids(env, pack=PACK):
    from tests.test_single_incremental_load import _connection

    with _connection(env.paths["vec"]) as conn:
        return {row[0] for row in conn.execute(
            "SELECT node_id FROM vectors_kure WHERE pack_id=?", (pack,))}


def _graph_ids(env):
    with sqlite3.connect(env.paths["graph"]) as conn:
        return {row[0] for row in conn.execute("SELECT node_id FROM graph_nodes")}


def _source_ids(env):
    with sqlite3.connect(env.paths["doc"]) as conn:
        return {row[0] for row in conn.execute("SELECT source_id FROM doc_sources")}


def _doc_spaces(env, node_id):
    with sqlite3.connect(env.paths["doc"]) as conn:
        return {row[0] for row in conn.execute(
            "SELECT space FROM doc_nodes WHERE node_id=?", (node_id,))}


def _ownerless(env):
    return _vector_ids(env) - _graph_ids(env) - _source_ids(env)


def _set_props(env, table, where, params, **changes):
    """저장소 API 를 거치지 않고 속성을 바꾼다. 스냅샷 뒤의 다른 쓰기 주체를 흉내 낸다."""
    with sqlite3.connect(env.paths["graph"]) as conn:
        rows = conn.execute(f"SELECT rowid, properties FROM {table} WHERE {where}", params).fetchall()
        assert rows, f"전제: {table} 행이 있다"
        for rowid, raw in rows:
            props = json.loads(raw)
            props.update(changes)
            for key in [k for k, v in props.items() if v is None]:
                del props[key]
            conn.execute(f"UPDATE {table} SET properties=? WHERE rowid=?", (json.dumps(props), rowid))


def _raw(env, statement, params=()):
    """그래프 저장소 파일에 원시 SQL 한 문장을 실행한다."""
    with sqlite3.connect(env.paths["graph"]) as conn:
        assert conn.execute(statement, params).rowcount >= 1, f"전제: {statement}"


def _capture(env, monkeypatch=None):
    """경고 로그와 (주어지면) 데이터 삭제 호출을 한 목록에 순서대로 모은다."""
    events: list = []
    if monkeypatch is not None:
        _record_writes(env, monkeypatch, events)
    return events, _Events(events)


def _run_logged(env, live, nodes, chunks, events, handler):
    logging.getLogger().addHandler(handler)
    try:
        return _finalize(env, live, nodes, chunks)
    finally:
        logging.getLogger().removeHandler(handler)


_PROTECT = {"anchor", "type_changed", "props_unreadable", "owner_conflict", "owner_unreadable",
            "added_after_snapshot", "input_node_missing", "input_chunk_missing"}


def _take_node_row(env, node_id):
    """그래프 노드 행 하나를 원시 SQL 로 떼어 낸다. 되돌릴 수 있게 열 이름과 값을 돌려준다."""
    with sqlite3.connect(env.paths["graph"]) as conn:
        cursor = conn.execute("SELECT * FROM graph_nodes WHERE node_id=?", (node_id,))
        columns = [d[0] for d in cursor.description]
        row = cursor.fetchone()
        assert row is not None, f"전제: {node_id} 그래프 행이 있다"
        conn.execute("DELETE FROM graph_nodes WHERE node_id=?", (node_id,))
    return columns, row


def _put_node_row(env, taken):
    columns, row = taken
    with sqlite3.connect(env.paths["graph"]) as conn:
        conn.execute(f"INSERT INTO graph_nodes ({', '.join(columns)}) "
                     f"VALUES ({', '.join('?' for _ in columns)})", row)


def _edge_row(env, from_id, to_id):
    with sqlite3.connect(env.paths["graph"]) as conn:
        return conn.execute("SELECT * FROM graph_edges WHERE from_id=? AND to_id=?",
                            (from_id, to_id)).fetchall()


_DUPLICATE = f'{{"pack_id": "{PACK}", "pack_id": "{PACK}"}}'


def _assert_warning_precedes_writes(events, node_id, reason, deleted):
    """정상 후보 `deleted` 의 삭제 호출이 실제로 있었고, 그 실행의 첫 쓰기보다 경고가 먼저다."""
    writes = [i for i, e in enumerate(events) if e[0] == "write"]
    assert any(deleted in repr(events[i][2]) for i in writes), f"정상 후보 {deleted} 의 삭제 호출이 없다: {events}"
    warned = [i for i, e in enumerate(events)
              if e[0] == "log" and e[1].endswith(f"/{node_id} reason={reason}")]
    assert warned and warned[0] < writes[0], f"경고가 첫 쓰기보다 늦다: {events}"


def _reasons(events, node_id):
    """보호 경고의 사유 코드를 순서대로 낸다. 삭제 실패 경고와 엣지 경고는 빼낸다."""
    pattern = re.compile(rf"/{re.escape(node_id)} reason=(\w+)$")
    found = []
    for kind, message, _ in events:
        match = pattern.search(message) if kind == "log" else None
        if match and match.group(1) in _PROTECT:
            found.append(match.group(1))
    return found


# ───────────────────────── #724 ─────────────────────────


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_chunk_vector_delete_keeps_the_slot_of_a_remaining_anchor_node(tmp_path, monkeypatch, layout):
    """앵커 노드와 id 를 함께 쓰는 청크가 입력에서 빠지면 원본만 지우고 슬롯은 남긴다.

    앵커 노드가 없는 `dataset:` 접두 청크와 일반 청크는 종전대로 원본과 슬롯을 함께 지운다.
    """
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        anchor, bare = f"dataset:{PACK}", "dataset:no-node"
        _seed_write(env, lambda: env.graph.upsert_node(
            "Dataset", anchor, {"pack_id": PACK, "created_by": "title-backfill"}, "resource"))
        for sid in (anchor, bare):
            _seed_write(env, lambda sid=sid: env.docs.upsert_source(sid, f"본문 {sid}", {"pack_id": PACK}))
            _seed_write(env, lambda sid=sid: env.vec.upsert_texts([f"본문 {sid}"], [{"pack_id": PACK}], [sid]))
        live = _live(env)
        assert {anchor, bare} <= set(live["chunks"]) and {anchor, bare} <= live["vec_ids"], "전제"
        other = _other_rows(env)

        res = _finalize(env, live, set(live["nodes"]) - {anchor},
                        set(live["chunks"]) - {anchor, bare, "c8"})

        assert anchor in _vector_ids(env), "남는 앵커 노드의 슬롯을 지웠다"
        assert anchor in _graph_ids(env), "앵커 노드를 지웠다"
        assert anchor not in _source_ids(env), "입력에서 빠진 앵커 id 청크의 원본을 지우지 않았다"
        assert not ({bare, "c8"} & (_vector_ids(env) | _source_ids(env))), "일반 청크를 지우지 않았다"
        assert _ownerless(env) == set(), f"소유 행 없는 벡터가 생겼다: {_ownerless(env)}"
        assert res["chunk_del"] == 3, res
        assert _other_rows(env) == other
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_property_only_anchor_keeps_its_slot_and_doc_rows(tmp_path, monkeypatch, layout):
    """접두 없이 `created_by` 로만 앵커인 노드도 같은 id 청크가 빠질 때 슬롯이 남는다.

    그래프 행만 앵커가 되고 doc 행 속성은 그대로이므로 doc 축 후보에도 든다. 그 doc 행도 남는다.
    """
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _set_props(env, "graph_nodes", "node_id='n4'", (), created_by="title-backfill")
        _seed_write(env, lambda: env.docs.upsert_source("n4", "본문 n4", {"pack_id": PACK}))
        live = _live(env)
        assert "n4" in live["chunks"] and "n4" in live["vec_ids"] and "n4" in live["doc_node_spaces"], "전제"

        _finalize(env, live, set(live["nodes"]) - {"n4"}, set(live["chunks"]) - {"n4"})

        assert "n4" in _vector_ids(env), "남는 속성 앵커 노드의 슬롯을 지웠다"
        assert "n4" in _graph_ids(env)
        assert _doc_spaces(env, "n4") == {"resource"}, "그래프에서 앵커인 노드의 doc 행을 지웠다"
        assert "n4" not in _source_ids(env), "입력에서 빠진 청크 원본을 지우지 않았다"
        assert _ownerless(env) == set()
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_anchor_row_that_vanished_after_the_snapshot_does_not_keep_the_slot(tmp_path, monkeypatch, layout):
    """대조군. 스냅샷의 앵커 노드 행이 마감 전에 사라지면 같은 id 청크의 슬롯도 지운다."""
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        anchor = f"dataset:{PACK}"
        _seed_write(env, lambda: env.graph.upsert_node(
            "Dataset", anchor, {"pack_id": PACK, "created_by": "title-backfill"}, "resource"))
        _seed_write(env, lambda: env.docs.upsert_source(anchor, "본문 앵커", {"pack_id": PACK}))
        _seed_write(env, lambda: env.vec.upsert_texts(["본문 앵커"], [{"pack_id": PACK}], [anchor]))
        live = _live(env)
        assert anchor in live["nodes"], "전제"
        _raw(env, "DELETE FROM graph_nodes WHERE node_id=?", (anchor,))

        _finalize(env, live, set(live["nodes"]) - {anchor}, set(live["chunks"]) - {anchor})

        assert anchor not in (_vector_ids(env) | _source_ids(env) | _graph_ids(env))
        assert _ownerless(env) == set()
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
@pytest.mark.parametrize("late", ["dataset:late", "late1"])
def test_anchor_created_after_the_snapshot_keeps_the_slot(tmp_path, monkeypatch, layout, late):
    """스냅샷 뒤 같은 id 의 앵커 노드가 생기면 그 id 청크가 빠져도 슬롯이 남는다.

    스냅샷에는 그 id 의 그래프 행과 doc 행이 없다. `dataset:` 접두 id 는 종전에도 고아 정리에서
    빠졌고 청크 벡터 삭제만 슬롯을 지웠다. 접두 없는 `late1` 은 두 벡터 삭제가 모두 슬롯을 지웠다.
    그 id 는 보호 집합이 아니라 남는 id 집합에만 들므로 보호 경고가 없다. 보호 경고가 없다는 점에서
    A3 대조군(보호 집합과 남는 id 집합이 모두 비는 실행)과 구분된다.
    """
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _seed_write(env, lambda: env.docs.upsert_source(late, "본문 늦은 앵커", {"pack_id": PACK}))
        _seed_write(env, lambda: env.vec.upsert_texts(["본문 늦은 앵커"], [{"pack_id": PACK}], [late]))
        live = _live(env)
        assert late not in live["nodes"] and late not in live["doc_node_spaces"], "전제"
        assert late in live["chunks"] and late in live["vec_ids"], "전제"
        _seed_write(env, lambda: env.graph.upsert_node(
            "Dataset", late, {"pack_id": PACK, "created_by": "title-backfill"}, "resource"))

        events, handler = _capture(env)
        _run_logged(env, live, set(live["nodes"]), set(live["chunks"]) - {late}, events, handler)

        assert late in _vector_ids(env), "스냅샷 뒤 생긴 앵커 노드의 슬롯을 지웠다"
        assert late in _graph_ids(env)
        assert late not in _source_ids(env)
        assert _ownerless(env) == set()
        assert _reasons(events, late) == [], events
    finally:
        env.close()


# ───────────────────────── #725 ─────────────────────────


def _record_writes(env, monkeypatch, events):
    for store, name in (("docs", "delete_node_doc"), ("vec", "delete"), ("graph", "delete_node"),
                        ("docs", "delete_sources_with_state"), ("graph", "delete_edge")):
        obj = getattr(env, store)
        real = getattr(obj, name)

        def wrapped(*args, _real=real, _name=f"{store}.{name}", **kwargs):
            events.append(("write", _name, args))
            return _real(*args, **kwargs)

        monkeypatch.setattr(obj, name, wrapped)


class _Events(logging.Handler):
    def __init__(self, events):
        super().__init__(logging.WARNING)
        self.events = events

    def emit(self, record):
        self.events.append(("log", record.getMessage(), ()))


@pytest.mark.parametrize("clean", [False, True])
def test_owner_conflict_candidate_is_reported_before_writes_and_left_untouched(
        tmp_path, monkeypatch, clean):
    """다른 팩 엣지가 걸린 후보는 쓰기 전에 사유가 나오고 어느 저장소에서도 바뀌지 않는다.

    `clean` 이면 충돌 없는 후보 하나를 더한다. 그 후보는 종전대로 지운다.
    """
    env = _Env("single", tmp_path / "single", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        _set_props(env, "graph_edges", "from_id='n2' AND to_id='n3'", (), pack_id=OTHER)
        before = env.snapshot()
        drop = {"n3", "n7"} if clean else {"n3"}
        events, handler = _capture(env, monkeypatch)
        res = _run_logged(env, live, set(live["nodes"]) - drop, set(live["chunks"]), events, handler)

        assert env.graph.get_node("Document", "n3") is not None
        assert _doc_spaces(env, "n3") == {"resource"}, "거부될 후보의 문서를 지웠다"
        assert "n3" in _vector_ids(env), "거부될 후보의 벡터를 지웠다"
        reported = [i for i, e in enumerate(events)
                    if e[0] == "log" and re.search(r"/n3 reason=owner_conflict$", e[1])]
        assert reported, f"쓰기 전 사유가 보이지 않는다: {events}"
        writes = [i for i, e in enumerate(events) if e[0] == "write"]
        assert not writes or reported[0] < writes[0], f"사유보다 쓰기가 먼저다: {events}"
        assert not [e for e in events if e[0] == "write" and "n3" in repr(e[2])], (
            f"거부될 후보에 쓰기를 시도했다: {events}")
        if clean:
            assert env.graph.get_node("Document", "n7") is None and "n7" not in _vector_ids(env)
            assert res["node_del"] == 1, res
        else:
            assert env.snapshot() == before, "충돌 후보만 있는데 저장소가 바뀌었다"
            assert res["node_del"] == 0, res

        # 같은 입력의 다음 실행도 같은 사유로 남긴다.
        again, handler = _capture(env)
        _run_logged(env, _live(env), set(live["nodes"]) - drop, set(live["chunks"]), again, handler)
        assert _reasons(again, "n3") == ["owner_conflict"], again
        assert env.graph.get_node("Document", "n3") is not None
        assert _doc_spaces(env, "n3") == {"resource"} and "n3" in _vector_ids(env)
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_candidate_whose_node_row_moved_to_another_pack_is_kept_on_both_runs(tmp_path, monkeypatch, layout):
    """스냅샷 뒤 노드 행의 소유가 다른 팩으로 바뀐 후보는 그래프 행, doc 행, 슬롯이 남는다.

    다음 실행의 `live_pack_state` 는 그 노드를 읽지 않으므로 그 id 는 doc 축 후보와 벡터 고아 후보로 들어온다.
    그 실행도 같은 사유로 doc 행과 슬롯을 남긴다.
    """
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        _set_props(env, "graph_nodes", "node_id='n6'", (), pack_id=OTHER)
        nodes = set(live["nodes"]) - {"n6"}
        events, handler = _capture(env)
        _run_logged(env, live, nodes, set(live["chunks"]), events, handler)
        assert _reasons(events, "n6") == ["owner_conflict"], events
        assert "n6" in _graph_ids(env)
        assert _doc_spaces(env, "n6") == {"resource"} and "n6" in _vector_ids(env)

        again = _live(env)
        assert "n6" not in again["nodes"] and "n6" in again["doc_node_spaces"], "전제"
        events, handler = _capture(env)
        _run_logged(env, again, nodes, set(live["chunks"]), events, handler)
        assert _reasons(events, "n6") == ["owner_conflict"], events
        assert _doc_spaces(env, "n6") == {"resource"}, "다음 실행이 소유가 바뀐 노드의 문서를 지웠다"
        assert "n6" in _vector_ids(env), "다음 실행이 소유가 바뀐 노드의 슬롯을 지웠다"
        assert "n6" in _graph_ids(env)
    finally:
        env.close()


def _set_doc_props(env, node_id, **changes):
    with sqlite3.connect(env.paths["doc"]) as conn:
        rows = conn.execute("SELECT rowid, properties FROM doc_nodes WHERE node_id=?", (node_id,)).fetchall()
        assert rows, "전제: doc 행이 있다"
        for rowid, raw in rows:
            props = json.loads(raw)
            props.update(changes)
            conn.execute("UPDATE doc_nodes SET properties=? WHERE rowid=?", (json.dumps(props), rowid))


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_moved_node_whose_doc_row_is_an_anchor_is_kept_without_a_second_warning(tmp_path, monkeypatch, layout):
    """소유가 바뀐 노드의 doc 행이 doc 속성으로 앵커면 다음 실행은 그 id 를 벡터 고아 후보로만 읽는다.

    그 id 는 남는 id 집합에 들어 경고 없이 그래프 행, doc 행, 슬롯이 남는다.
    """
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        _set_props(env, "graph_nodes", "node_id='n6'", (), pack_id=OTHER)
        _set_doc_props(env, "n6", created_by="title-backfill")
        nodes = set(live["nodes"]) - {"n6"}
        events, handler = _capture(env)
        _run_logged(env, live, nodes, set(live["chunks"]), events, handler)
        assert _reasons(events, "n6") == ["owner_conflict"], events

        again = _live(env)
        assert "n6" not in again["nodes"] and "n6" not in again["doc_node_spaces"], "전제"
        assert "n6" in again["vec_ids"], "전제"
        events, handler = _capture(env)
        _run_logged(env, again, nodes, set(live["chunks"]), events, handler)
        assert _reasons(events, "n6") == [], events
        assert "n6" in _graph_ids(env)
        assert _doc_spaces(env, "n6") == {"resource"} and "n6" in _vector_ids(env)
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_vanished_node_row_keeps_the_slot_of_a_remaining_input_chunk(tmp_path, monkeypatch, layout):
    """노드 행이 사라지고 다른 팩 엣지만 남은 후보라도 같은 id 청크가 입력에 남으면 슬롯은 청크를 따라 남는다.

    사유는 없다. doc 행은 지우고 청크 원본과 슬롯은 남긴다.
    """
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _seed_write(env, lambda: env.docs.upsert_source("n3", "본문 n3", {"pack_id": PACK}))
        live = _live(env)
        assert "n3" in live["chunks"] and "n3" in live["vec_ids"], "전제"
        _set_props(env, "graph_edges", "from_id='n2' AND to_id='n3'", (), pack_id=OTHER)
        _raw(env, "DELETE FROM graph_nodes WHERE node_id='n3'")
        events, handler = _capture(env)
        _run_logged(env, live, set(live["nodes"]) - {"n3"}, set(live["chunks"]), events, handler)

        assert _reasons(events, "n3") == [], events
        assert _doc_spaces(env, "n3") == set()
        assert "n3" in _vector_ids(env) and "n3" in _source_ids(env)
        assert _ownerless(env) == set()
    finally:
        env.close()


def test_overlapping_reasons_report_only_the_first_reason(tmp_path, monkeypatch):
    """스냅샷 뒤 앵커가 되고 다른 팩 엣지도 걸린 후보는 `anchor` 하나로 경고되고 세 가지가 남는다."""
    env = _Env("single", tmp_path / "single", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        _set_props(env, "graph_nodes", "node_id='n3'", (), created_by="title-backfill")
        _set_props(env, "graph_edges", "from_id='n2' AND to_id='n3'", (), pack_id=OTHER)
        events, handler = _capture(env)
        _run_logged(env, live, set(live["nodes"]) - {"n3"}, set(live["chunks"]), events, handler)
        assert _reasons(events, "n3") == ["anchor"], events
        assert "n3" in _graph_ids(env)
        assert _doc_spaces(env, "n3") == {"resource"} and "n3" in _vector_ids(env)
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
@pytest.mark.parametrize("change,expected", [("anchor_owner", "anchor"), ("type_owner", "type_changed")])
def test_owner_change_combined_with_a_higher_reason_reports_the_higher_reason(
        tmp_path, monkeypatch, layout, change, expected):
    """소유 변경이 앵커 변경이나 타입 변경과 겹치면 앞선 사유 하나로 경고하고 세 가지가 남는다."""
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        if change == "anchor_owner":
            _set_props(env, "graph_nodes", "node_id='n6'", (), pack_id=OTHER, created_by="title-backfill")
        else:
            _set_props(env, "graph_nodes", "node_id='n6'", (), pack_id=OTHER)
            _raw(env, "UPDATE graph_nodes SET node_type='Concept' WHERE node_id='n6'")
        events, handler = _capture(env)
        _run_logged(env, live, set(live["nodes"]) - {"n6"}, set(live["chunks"]), events, handler)
        assert _reasons(events, "n6") == [expected], events
        assert "n6" in _graph_ids(env)
        assert _doc_spaces(env, "n6") == {"resource"} and "n6" in _vector_ids(env)
    finally:
        env.close()


def test_candidate_whose_node_row_vanished_is_not_protected_by_a_foreign_edge(tmp_path, monkeypatch):
    """대조군. 노드 행이 사라지고 다른 팩 엣지만 남은 후보는 보호하지 않는다.

    doc 행과 슬롯을 지우고 소유 행 없는 이 팩 벡터를 만들지 않는다.
    """
    env = _Env("single", tmp_path / "single", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        _set_props(env, "graph_edges", "from_id='n2' AND to_id='n3'", (), pack_id=OTHER)
        _raw(env, "DELETE FROM graph_nodes WHERE node_id='n3'")
        events, handler = _capture(env)
        _run_logged(env, live, set(live["nodes"]) - {"n3"}, set(live["chunks"]), events, handler)

        assert _reasons(events, "n3") == [], events
        assert _doc_spaces(env, "n3") == set()
        assert "n3" not in _vector_ids(env)
        assert _ownerless(env) == set()
    finally:
        env.close()


def _strip_pack_id(env, table, where):
    with sqlite3.connect(env.paths["graph"]) as conn:
        for rowid, raw in conn.execute(f"SELECT rowid, properties FROM {table} WHERE {where}").fetchall():
            props = json.loads(raw)
            props.pop("pack_id", None)
            conn.execute(f"UPDATE {table} SET properties=? WHERE rowid=?", (json.dumps(props), rowid))


def test_owner_precheck_agrees_with_the_delete_guard(tmp_path, monkeypatch):
    """사전 소유 판정과 인가된 쓰기 단위 안의 그래프 삭제 가드는 같은 상태에서 같은 결과를 낸다."""
    env = _Env("single", tmp_path / "single", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _set_props(env, "graph_nodes", "node_id='n7'", (), pack_id=OTHER)
        _set_props(env, "graph_edges", "from_id='n2' AND to_id='n3'", (), pack_id=OTHER)
        _strip_pack_id(env, "graph_edges", "from_id='n4' AND to_id='n5'")
        # 중복 키 객체는 SQLite JSON 검사를 통과하고 그래프 속성 해석기는 거부한다.
        _raw(env, "UPDATE graph_nodes SET properties=? WHERE node_id='n8'",
             (f'{{"pack_id": "{PACK}", "pack_id": "{PACK}"}}',))
        # n2 에는 다른 팩 엣지(n2-n3)와 엄격 해석이 거부하는 엣지(n1-n2)가 함께 걸린다. 가드는
        # 어느 행을 먼저 만나도 거부한다. 사전 판정은 행 순서와 무관하게 해석 실패를 앞세운다.
        _raw(env, "UPDATE graph_edges SET properties=? WHERE from_id='n1' AND to_id='n2'",
             (f'{{"pack_id": "{PACK}", "pack_id": "{PACK}"}}',))
        expected = {"n6": None, "n7": "owner_conflict", "n3": "owner_conflict",
                    "n4": "owner_conflict", "n8": "owner_unreadable", "n2": "owner_unreadable"}
        for node_id, reason in expected.items():
            assert env.graph.node_delete_refusal("Document", node_id, PACK) == reason, node_id
            delete = lambda node_id=node_id: _seed_write(  # noqa: E731
                env, lambda: env.graph.delete_node("Document", node_id))
            if reason is None:
                assert delete() is True, node_id
            else:
                # 소유 가드의 거부(소유 불일치, 소유 해석 실패)만 일치로 센다. 다른 실패는 시험 실패다.
                with pytest.raises(RuntimeError,
                                   match=r"^graph (owner is not validated|ownership cannot be decoded)$"):
                    delete()
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_no_conflict_means_no_precheck_output(tmp_path, monkeypatch, layout):
    """대조군. 충돌이 없으면 보호 경고가 없고 후보를 종전대로 지운다."""
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        events, handler = _capture(env)
        res = _run_logged(env, live, set(live["nodes"]) - {"n3"}, set(live["chunks"]) - {"c3"}, events, handler)
        assert [e for e in events if any(f"reason={code}" in e[1] for code in _PROTECT)] == [], events
        assert env.graph.get_node("Document", "n3") is None
        assert _doc_spaces(env, "n3") == set() and "n3" not in _vector_ids(env)
        assert "c3" not in (_vector_ids(env) | _source_ids(env))
        assert res == {"node_del": 1, "chunk_del": 1, "edge_del": 0,
                       "vec_orphan_del": 2, "doc_orphan_del": 1,
                       "delete_failed": 0, "delete_deferred": 0}, res
    finally:
        env.close()


# ───────────────────────── #728 ─────────────────────────


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_candidate_that_became_an_anchor_after_the_snapshot_is_kept(tmp_path, monkeypatch, layout):
    """스냅샷 뒤 `title-backfill` 앵커가 된 후보는 그래프, 문서, 벡터가 모두 남는다.

    같은 입력의 다음 실행은 그 노드를 그래프 앵커로 읽어 노드 후보에서 빼지만 doc 행은 doc
    속성으로 판정하므로 doc 축 후보에 든다. 그 실행에서도 doc 행이 남는다.
    """
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        _set_props(env, "graph_nodes", "node_id='n3'", (), created_by="title-backfill")
        other = _other_rows(env)
        nodes = set(live["nodes"]) - {"n3", "n7"}
        events, handler = _capture(env)
        res = _run_logged(env, live, nodes, set(live["chunks"]), events, handler)
        assert env.graph.get_node("Document", "n3") is not None, "앵커가 된 후보를 지웠다"
        assert _doc_spaces(env, "n3") == {"resource"}, "앵커가 된 후보의 문서를 지웠다"
        assert "n3" in _vector_ids(env), "앵커가 된 후보의 벡터를 지웠다"
        assert env.graph.get_node("Document", "n7") is None, "일반 후보를 지우지 않았다"
        assert _reasons(events, "n3") == ["anchor"], events
        assert res["node_del"] == 1, res
        assert _other_rows(env) == other

        again = _live(env)
        assert "n3" in again["doc_node_spaces"], "전제: 다음 실행의 doc 축 후보에 든다"
        events, handler = _capture(env)
        _run_logged(env, again, nodes, set(live["chunks"]), events, handler)
        assert _reasons(events, "n3") == ["anchor"], events
        assert _doc_spaces(env, "n3") == {"resource"}, "다음 실행이 앵커의 문서를 지웠다"
        assert "n3" in _vector_ids(env) and "n3" in _graph_ids(env)
        assert _other_rows(env) == other
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_candidate_whose_properties_became_unreadable_is_kept(tmp_path, monkeypatch, layout):
    """스냅샷 뒤 속성이 객체가 아닌 값이 된 후보는 `props_unreadable` 로 세 가지가 남는다."""
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        _raw(env, "UPDATE graph_nodes SET properties='[]' WHERE node_id='n6'")
        events, handler = _capture(env)
        _run_logged(env, live, set(live["nodes"]) - {"n6", "n7"}, set(live["chunks"]), events, handler)
        assert _reasons(events, "n6") == ["props_unreadable"], events
        assert "n6" in _graph_ids(env)
        assert _doc_spaces(env, "n6") == {"resource"} and "n6" in _vector_ids(env)
        assert "n7" not in _graph_ids(env), "사유 없는 후보를 지우지 않았다"
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_candidate_whose_type_changed_after_the_snapshot_is_kept(tmp_path, monkeypatch, layout):
    """스냅샷 뒤 타입만 바뀐 후보는 그래프 행, 문서, 벡터가 모두 남는다."""
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        _raw(env, "UPDATE graph_nodes SET node_type='Concept' WHERE node_id='n6'")
        events, handler = _capture(env)
        res = _run_logged(env, live, set(live["nodes"]) - {"n6", "n7"}, set(live["chunks"]), events, handler)
        assert _reasons(events, "n6") == ["type_changed"], events
        assert "n6" in _graph_ids(env), "타입이 바뀐 후보를 지웠다"
        assert _doc_spaces(env, "n6") == {"resource"}, "타입이 바뀐 후보의 문서를 지웠다"
        assert "n6" in _vector_ids(env), "타입이 바뀐 후보의 벡터를 지웠다"
        assert "n7" not in _graph_ids(env), "일반 후보를 지우지 않았다"
        assert res["node_del"] == 1, res
    finally:
        env.close()


# ───────────────────── 입력 노드 id 의 보류(#724 A9, A1) ─────────────────────


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_input_node_without_a_graph_row_holds_its_chunk_source_and_slot(tmp_path, monkeypatch, layout):
    """노드는 입력에 남고 같은 id 청크만 빠졌는데 재판정 전에 그래프 행이 사라지면 원본과 슬롯을 남긴다.

    원본을 지우고 슬롯만 남기면 소유 행 없는 슬롯이 된다. 그래프 행이 돌아온 다음 실행은 원본만 지우고
    슬롯을 남긴다.
    """
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _seed_write(env, lambda: env.docs.upsert_source("n4", "본문 n4", {"pack_id": PACK}))
        live = _live(env)
        assert "n4" in live["chunks"] and "n4" in live["vec_ids"] and "n4" in live["nodes"], "전제"
        taken = _take_node_row(env, "n4")
        # 정상 청크 c8 과 정상 노드 n7 도 같은 실행에서 지워 경고와 첫 쓰기의 순서를 비교한다. n7 의 doc 행
        # 삭제가 첫 쓰기이므로, 경고가 doc 축 뒤 벡터 단계 앞으로 밀려도 드러난다(#747).
        nodes, chunks = set(live["nodes"]) - {"n7"}, set(live["chunks"]) - {"n4", "c8"}

        events, handler = _capture(env, monkeypatch)
        res = _run_logged(env, live, nodes, chunks, events, handler)
        assert _reasons(events, "n4") == ["input_node_missing"], events
        first_write = next(e for e in events if e[0] == "write")
        assert first_write[1] == "docs.delete_node_doc" and "n7" in first_write[2], events
        _assert_warning_precedes_writes(events, "n4", "input_node_missing", "c8")
        assert "n4" in _source_ids(env), "그래프 행 없는 입력 노드 id 의 원본을 지웠다"
        assert "n4" in _vector_ids(env), "입력 노드 id 의 슬롯을 지웠다"
        assert "c8" not in (_source_ids(env) | _vector_ids(env)), "정상 청크를 지우지 않았다"
        assert _ownerless(env) == set(), f"소유 행 없는 벡터가 생겼다: {_ownerless(env)}"
        assert res["chunk_del"] == 1, res

        _put_node_row(env, taken)
        events, handler = _capture(env)
        res = _run_logged(env, _live(env), nodes, chunks, events, handler)
        assert _reasons(events, "n4") == [], events
        assert "n4" not in _source_ids(env), "그래프 행이 돌아온 뒤 원본을 지우지 않았다"
        assert "n4" in _vector_ids(env) and "n4" in _graph_ids(env)
        assert _ownerless(env) == set()
        assert res["chunk_del"] == 1, res
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_vanished_anchor_that_stays_in_the_node_input_is_held(tmp_path, monkeypatch, layout):
    """앵커 id 가 노드 입력에 남고 그래프 행만 사라지면 보류를 따른다(원본과 슬롯이 남는다).

    사라진 앵커의 원본과 슬롯을 지우는 것은 그 id 가 노드 입력에도 없을 때다(앞의 대조군 시험).
    """
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        anchor = f"dataset:{PACK}"
        _seed_write(env, lambda: env.graph.upsert_node(
            "Dataset", anchor, {"pack_id": PACK, "created_by": "title-backfill"}, "resource"))
        _seed_write(env, lambda: env.docs.upsert_source(anchor, "본문 앵커", {"pack_id": PACK}))
        _seed_write(env, lambda: env.vec.upsert_texts(["본문 앵커"], [{"pack_id": PACK}], [anchor]))
        live = _live(env)
        assert anchor in live["nodes"], "전제"
        _raw(env, "DELETE FROM graph_nodes WHERE node_id=?", (anchor,))

        events, handler = _capture(env)
        _run_logged(env, live, set(live["nodes"]), set(live["chunks"]) - {anchor}, events, handler)

        assert _reasons(events, anchor) == ["input_node_missing"], events
        assert anchor in _source_ids(env) and anchor in _vector_ids(env)
        assert _ownerless(env) == set()
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_node_candidate_whose_input_chunk_source_vanished_is_kept(tmp_path, monkeypatch, layout):
    """청크는 입력에 남고 같은 id 노드만 빠졌는데 재판정 전에 원본이 사라지면 그래프 노드와 슬롯을 남긴다.

    그 슬롯은 입력 청크 id 라서 두 벡터 삭제에서 빠진다. 그래프 노드까지 지우면 소유 행 없이 남는다.
    원본이 돌아온 다음 실행은 doc 행과 그래프 노드를 지우고 원본과 슬롯을 남긴다.
    """
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _seed_write(env, lambda: env.docs.upsert_source("n4", "본문 n4", {"pack_id": PACK}))
        live = _live(env)
        assert "n4" in live["chunks"] and "n4" in live["vec_ids"] and "n4" in live["nodes"], "전제"
        _seed_write(env, lambda: env.docs.delete_sources_with_state(["n4"]))
        assert "n4" not in _source_ids(env) and "n4" in _vector_ids(env), "전제"
        # 정상 후보 n7 도 같은 실행에서 지워 경고와 첫 쓰기의 순서를 비교한다.
        nodes, chunks = set(live["nodes"]) - {"n4", "n7"}, set(live["chunks"])

        events, handler = _capture(env, monkeypatch)
        _run_logged(env, live, nodes, chunks, events, handler)
        assert _reasons(events, "n4") == ["input_chunk_missing"], events
        _assert_warning_precedes_writes(events, "n4", "input_chunk_missing", "n7")
        assert "n4" in _graph_ids(env), "원본이 사라진 입력 청크 id 의 그래프 노드를 지웠다"
        assert _doc_spaces(env, "n4") == {"resource"} and "n4" in _vector_ids(env)
        assert "n7" not in _graph_ids(env), "정상 후보를 지우지 않았다"
        assert _ownerless(env) == set(), f"소유 행 없는 벡터가 생겼다: {_ownerless(env)}"

        _seed_write(env, lambda: env.docs.upsert_source("n4", "본문 n4", {"pack_id": PACK}))
        events, handler = _capture(env)
        _run_logged(env, _live(env), nodes, chunks, events, handler)
        assert _reasons(events, "n4") == [], events
        assert "n4" not in _graph_ids(env), "원본이 돌아온 뒤 그래프 노드를 지우지 않았다"
        assert _doc_spaces(env, "n4") == set()
        assert "n4" in _source_ids(env) and "n4" in _vector_ids(env)
        assert _ownerless(env) == set()
    finally:
        env.close()


# ───────────────────── 해석기와 인접 엣지(#725, #728 A10, A11) ─────────────────────


def test_recheck_parser_rejects_what_the_graph_delete_rejects():
    """재판정 해석기는 그래프 삭제와 같이 중복 키, 객체가 아닌 값, 디코딩된 리스트를 해석 실패로 본다."""
    assert pack_load._readable_props(_DUPLICATE) is None
    assert pack_load._readable_props('[["pack_id", "p1"]]') is None
    assert pack_load._readable_props([["pack_id", "p1"]]) is None
    assert pack_load._readable_props("[]") is None
    assert pack_load._readable_props('{"pack_id": "p1"}') == {"pack_id": "p1"}
    assert pack_load._readable_props({"pack_id": "p1"}) == {"pack_id": "p1"}


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_candidate_with_duplicate_key_properties_is_kept(tmp_path, monkeypatch, layout):
    """스냅샷 뒤 속성이 같은 팩의 중복 키 객체가 된 후보는 `props_unreadable` 로 세 가지가 남는다."""
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        _raw(env, "UPDATE graph_nodes SET properties=? WHERE node_id='n6'", (_DUPLICATE,))
        events, handler = _capture(env)
        _run_logged(env, live, set(live["nodes"]) - {"n6", "n7"}, set(live["chunks"]), events, handler)
        assert _reasons(events, "n6") == ["props_unreadable"], events
        assert "n6" in _graph_ids(env)
        assert _doc_spaces(env, "n6") == {"resource"} and "n6" in _vector_ids(env)
        assert "n7" not in _graph_ids(env), "사유 없는 후보를 지우지 않았다"
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_candidate_with_an_unreadable_incident_edge_is_kept(tmp_path, monkeypatch, layout):
    """인접 엣지 속성을 해석하지 못하는 후보는 `owner_unreadable` 로 doc 행, 슬롯, 그래프 행, 그 엣지가 남는다.

    다섯 파일 모드의 그래프 삭제도 그런 엣지가 있으면 노드 삭제를 거부한다.
    """
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        _raw(env, "UPDATE graph_edges SET properties=? WHERE from_id='n4' AND to_id='n5'", (_DUPLICATE,))
        edge = _edge_row(env, "n4", "n5")
        events, handler = _capture(env, monkeypatch)
        # 정상 후보 n7 도 같은 실행에서 지워 경고와 첫 쓰기의 순서를 비교한다.
        _run_logged(env, live, set(live["nodes"]) - {"n5", "n7"}, set(live["chunks"]), events, handler)
        assert _reasons(events, "n5") == ["owner_unreadable"], events
        _assert_warning_precedes_writes(events, "n5", "owner_unreadable", "n7")
        assert "n5" in _graph_ids(env)
        assert _doc_spaces(env, "n5") == {"resource"} and "n5" in _vector_ids(env)
        assert _edge_row(env, "n4", "n5") == edge
        assert not [e for e in events if e[0] == "write" and "n5" in repr(e[2])], events
        assert "n7" not in _graph_ids(env), "정상 후보를 지우지 않았다"
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_unreadable_edge_wins_over_a_vanished_input_chunk(tmp_path, monkeypatch, layout):
    """인접 엣지 해석 실패와 입력 청크 원본 소실이 겹치면 첫 사유 `owner_unreadable` 만 알린다(#747)."""
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _seed_write(env, lambda: env.docs.upsert_source("n5", "본문 n5", {"pack_id": PACK}))
        live = _live(env)
        _seed_write(env, lambda: env.docs.delete_sources_with_state(["n5"]))
        assert "n5" in live["chunks"] and "n5" not in _source_ids(env), "전제"
        _raw(env, "UPDATE graph_edges SET properties=? WHERE from_id='n4' AND to_id='n5'", (_DUPLICATE,))
        events, handler = _capture(env)
        _run_logged(env, live, set(live["nodes"]) - {"n5"}, set(live["chunks"]), events, handler)
        assert _reasons(events, "n5") == ["owner_unreadable"], events
        assert "n5" in _graph_ids(env) and _doc_spaces(env, "n5") == {"resource"} and "n5" in _vector_ids(env)
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
@pytest.mark.parametrize("change,expected", [("anchor", "anchor"), ("type", "type_changed")])
def test_foreign_edge_on_a_protected_candidate_is_unchanged(tmp_path, monkeypatch, layout, change, expected):
    """보호 후보에 실제로 걸린 다른 팩 엣지는 마감 전후로 같다(A4)."""
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        _set_props(env, "graph_edges", "from_id='n2' AND to_id='n3'", (), pack_id=OTHER)
        if change == "anchor":
            _set_props(env, "graph_nodes", "node_id='n3'", (), created_by="title-backfill")
        else:
            _raw(env, "UPDATE graph_nodes SET node_type='Concept' WHERE node_id='n3'")
        edge = _edge_row(env, "n2", "n3")
        assert edge, "전제"
        events, handler = _capture(env)
        _run_logged(env, live, set(live["nodes"]) - {"n3"}, set(live["chunks"]), events, handler)
        assert _reasons(events, "n3") == [expected], events
        assert _edge_row(env, "n2", "n3") == edge, "보호 후보에 걸린 다른 팩 엣지가 바뀌었다"
        assert "n3" in _graph_ids(env)
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_doc_only_candidate_with_a_graph_row_added_after_the_snapshot_is_kept(tmp_path, monkeypatch, layout):
    """스냅샷에 doc 행만 있던 id 에 스냅샷 뒤 같은 팩 그래프 행이 생기면 `added_after_snapshot` 로 남긴다."""
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        taken = _take_node_row(env, "n6")
        live = _live(env)
        assert "n6" not in live["nodes"] and "n6" in live["doc_node_spaces"], "전제"
        _put_node_row(env, taken)
        events, handler = _capture(env)
        _run_logged(env, live, set(live["nodes"]), set(live["chunks"]), events, handler)
        assert _reasons(events, "n6") == ["added_after_snapshot"], events
        assert _doc_spaces(env, "n6") == {"resource"}, "스냅샷 뒤 그래프 행이 생긴 id 의 doc 행을 지웠다"
        assert "n6" in _graph_ids(env) and "n6" in _vector_ids(env)
    finally:
        env.close()


# ───────────────────────── #653 ─────────────────────────


class _AvailableOnce:
    """첫 `available` 읽기는 참, 뒤 읽기는 예외를 내는 감싸개다. 나머지는 감싼 저장소로 넘긴다."""

    def __init__(self, inner):
        self._inner = inner
        self.reads = 0

    @property
    def available(self):
        self.reads += 1
        if self.reads > 1:
            raise RuntimeError("available read failed")
        return True

    def __getattr__(self, name):
        return getattr(self._inner, name)


@pytest.mark.parametrize("stateful", [False, True])
def test_reconciliation_survives_a_second_available_read_failure(tmp_path, monkeypatch, capsys, stateful):
    """두 번째 가용성 읽기가 실패해도 반환 dict 를 돌려주고 벡터 칸을 미확인으로 낸다.

    `stateful=False` 는 대조군이다. 반환 dict 와 출력이 종전과 같다.
    """
    env = _Env("five", tmp_path / "five", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        vec = _AvailableOnce(env.vec) if stateful else env.vec
        capsys.readouterr()
        res = _finalize(env, live, set(live["nodes"]) - {"n8"}, set(live["chunks"]) - {"c8"}, vec=vec)
        out = capsys.readouterr().out
        # 입력에서 빠진 노드와 청크의 벡터는 둘 다 고아 정리가 지운다.
        assert res == {"node_del": 1, "chunk_del": 1, "edge_del": 0,
                       "vec_orphan_del": 2, "doc_orphan_del": 1,
                       "delete_failed": 0, "delete_deferred": 0}, res
        assert "n8" not in _vector_ids(env) and "c8" not in _vector_ids(env)
        c = pack_load.pack_live_counts(PACK, env.graph, env.docs, env.vec)
        vec_part = ("vec ? (기대 14, 미확인)" if stateful
                    else f"vec {c['vectors']} (기대 14 {c['vectors'] - 14:+d})")
        assert out == (
            f"  [{PACK}] 3원 대사: graph {c['nodes']} (by-pack 7 {c['nodes'] - 7:+d}) / "
            f"doc {c['docs']} (by-pack 7 {c['docs'] - 7:+d}) / {vec_part}\n"
            f"  [{PACK}] 증분 삭제: 노드 1 / 청크 1 / 엣지 0 / 벡터고아 2 / doc고아 1 / "
            f"실패 0 / 보류 0\n"
        ), out
    finally:
        env.close()


def test_pack_live_counts_folds_an_available_read_failure_into_unknown(tmp_path, monkeypatch):
    """가용성 읽기 실패는 벡터 칸만 `None` 으로 접고 나머지 축은 그대로 센다."""
    env = _Env("five", tmp_path / "five", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        normal = pack_load.pack_live_counts(PACK, env.graph, env.docs, env.vec)
        failing = _AvailableOnce(env.vec)
        failing.reads = 1
        counts = pack_load.pack_live_counts(PACK, env.graph, env.docs, failing)
        assert counts == dict(normal, vectors=None), (normal, counts)
        assert isinstance(normal["vectors"], int)
    finally:
        env.close()


# ───────────────────── 속성 깊이 경계(#750, A13) ─────────────────────

# 시험 안에서 재귀 한도를 "지금 스택 깊이 + 이 값" 으로 낮춘다. 마감 내부 호출과 탐색할
# 중첩 깊이가 함께 들어갈 만큼 잡는다.
_LOW_LIMIT_SPAN = 400
_GONE, _KEPT = (False, False, False), (True, True, True)


def _nested_list(depth):
    """중첩 깊이가 `depth` 인 빈 리스트를 반복문으로 만든다."""
    value: list = []
    for _ in range(depth - 1):
        value = [value]
    return value


def _stack_now():
    frame, depth = sys._getframe(1), 0
    while frame is not None:
        depth += 1
        frame = frame.f_back
    return depth


def _run_with_low_limit(env, live, nodes, events, handler):
    """재귀 한도를 지금 스택 깊이 + `_LOW_LIMIT_SPAN` 으로 낮춘 채 마감하고 한도를 되돌린다."""
    saved = sys.getrecursionlimit()
    sys.setrecursionlimit(_stack_now() + _LOW_LIMIT_SPAN)
    try:
        _run_logged(env, live, nodes, set(live["chunks"]), events, handler)
    finally:
        sys.setrecursionlimit(saved)


def _initial_template(tmp_path, monkeypatch, layout):
    """첫 적재까지 마친 저장소를 만들고 닫는다. 깊이마다 이 파일들의 사본에서 시작한다."""
    env = _Env(layout, tmp_path / f"{layout}-template", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
    finally:
        env.close()
    return env


def _reopen(template, d, monkeypatch):
    """닫은 템플릿의 저장소 파일을 `d` 로 복사하고 `_Env` 와 같은 구성으로 다시 연다."""
    shutil.copytree(template.d, d)
    monkeypatch.setenv("LOCAL_DATA_DIR", str(d))
    paths = {role: d / Path(path).relative_to(template.d) for role, path in template.paths.items()}
    env = _Env.__new__(_Env)
    env.layout, env.d, env.user_id, env.paths = template.layout, d, template.user_id, paths
    env.shared, kw = None, {}
    if template.layout == "single":
        env.path = paths["graph"]
        env.shared = base.SharedSqliteFile(str(env.path))
        kw = {"shared": env.shared}
    env.graph = base.LocalGraphStore(str(paths["graph"]), **kw)
    env.docs = base.LocalSQLDocStore(str(paths["doc"]), **kw)
    env.vec = base.SqliteVecStore(str(paths["vec"]), embedding_function=base._embed, dim=base.DIM, **kw)
    env.sql = base.SQLStore(f"sqlite:///{paths['registry']}", **kw)
    env.builder = base.OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
    return env


def _finalize_with_deep_edge(tmp_path, monkeypatch, template, depth):
    """n4-n5 엣지 속성의 중첩 깊이를 `depth` 로 만들고 n5 와 정상 후보 n7 을 입력에서 빼 마감한다.

    반환: (n5 의 (그래프 행, doc 행, 슬롯) 존재 여부, 사건 목록).
    """
    env = _reopen(template, tmp_path / f"{template.layout}-edge-{depth}", monkeypatch)
    try:
        live = _live(env)
        _set_props(env, "graph_edges", "from_id=? AND to_id=?", ("n4", "n5"), deep=_nested_list(depth - 1))
        events, handler = _capture(env, monkeypatch)
        _run_with_low_limit(env, live, set(live["nodes"]) - {"n5", "n7"}, events, handler)
        state = ("n5" in _graph_ids(env), bool(_doc_spaces(env, "n5")), "n5" in _vector_ids(env))
        assert "n7" not in _graph_ids(env), "정상 후보를 지우지 않았다"
        return state, events
    finally:
        env.close()


def _finalize_with_deep_node(tmp_path, monkeypatch, template, depth):
    """n6 속성 객체의 중첩 깊이를 `depth` 로 만들고 n6 과 정상 후보 n7 을 입력에서 빼 마감한다.

    `template` 저장소의 사본에서 시작한다. 마감에 넘기는 반영 엣지는 스냅샷 엣지 전부라
    독립 엣지 정리는 아무 엣지도 지우지 않는다.
    반환: (n6 의 (그래프 행, doc 행, 슬롯) 존재 여부, 사건 목록).
    """
    env = _reopen(template, tmp_path / f"{template.layout}-{depth}", monkeypatch)
    try:
        live = _live(env)
        # `depth` 는 속성 객체 깊이(`_nesting_depth` 기준)다. 객체가 한 단이므로 리스트는 한 단 얕다.
        _set_props(env, "graph_nodes", "node_id=?", ("n6",), deep=_nested_list(depth - 1))
        events, handler = _capture(env, monkeypatch)
        _run_with_low_limit(env, live, set(live["nodes"]) - {"n6", "n7"}, events, handler)
        state = ("n6" in _graph_ids(env), bool(_doc_spaces(env, "n6")), "n6" in _vector_ids(env))
        assert "n7" not in _graph_ids(env), "정상 후보를 지우지 않았다"
        return state, events
    finally:
        env.close()


def _assert_consistent(state, events, depth):
    """그래프 행만 남는 혼합 상태가 없다. 남으면 첫 쓰기 전에 `props_unreadable` 로 알렸다."""
    assert state in (_GONE, _KEPT), f"깊이 {depth}: 혼합 상태 {state}, {events}"
    if state == _KEPT:
        assert _reasons(events, "n6") == ["props_unreadable"], (depth, events)
        _assert_warning_precedes_writes(events, "n6", "props_unreadable", "n7")
    else:
        assert _reasons(events, "n6") == [], (depth, events)


def test_nesting_depth_is_counted_without_recursion():
    """깊이 세기는 재귀 한도보다 깊은 값도 반복문으로 센다."""
    assert pack_load._nesting_depth({"a": 1}) == 1
    assert pack_load._nesting_depth({"a": [1, {"b": "x"}]}) == 3
    assert pack_load._nesting_depth({"a": [1, {"b": []}]}) == 4, "빈 컨테이너도 한 단이다"
    assert pack_load._nesting_depth("text") == 0
    deep = _nested_list(sys.getrecursionlimit() + 50)
    assert pack_load._nesting_depth({"v": deep}) == sys.getrecursionlimit() + 51


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_shallow_nested_properties_are_deleted_normally(tmp_path, monkeypatch, layout):
    """정상: 몇 단 중첩된 속성의 후보는 그래프 행, doc 행, 슬롯이 모두 지워진다."""
    template = _initial_template(tmp_path, monkeypatch, layout)
    state, events = _finalize_with_deep_node(tmp_path, monkeypatch, template, 3)
    assert state == _GONE, events
    _assert_consistent(state, events, 3)


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_properties_deeper_than_the_recursion_limit_are_kept(tmp_path, monkeypatch, layout):
    """오류: 재귀 한도를 넘는 깊이는 해석부터 실패해 `props_unreadable` 로 세 가지가 남는다."""
    depth = _LOW_LIMIT_SPAN + 50
    template = _initial_template(tmp_path, monkeypatch, layout)
    state, events = _finalize_with_deep_node(tmp_path, monkeypatch, template, depth)
    assert state == _KEPT, events
    _assert_consistent(state, events, depth)


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_candidate_kept_for_its_depth_is_deleted_under_a_higher_limit(tmp_path, monkeypatch, layout):
    """회수: 깊이 때문에 보호된 후보는 재귀 한도가 더 높은 다음 실행이 지운다(#758)."""
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        nodes = set(live["nodes"]) - {"n6"}
        _set_props(env, "graph_nodes", "node_id=?", ("n6",), deep=_nested_list(_LOW_LIMIT_SPAN + 50))
        events, handler = _capture(env)
        _run_with_low_limit(env, live, nodes, events, handler)
        assert _reasons(events, "n6") == ["props_unreadable"] and "n6" in _graph_ids(env), events
        _finalize(env, _live(env), nodes, set(live["chunks"]))
        assert "n6" not in _graph_ids(env) | _vector_ids(env) and _doc_spaces(env, "n6") == set()
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_no_depth_leaves_a_graph_row_without_its_doc_rows_and_slot(tmp_path, monkeypatch, layout):
    """경계: 깊이 3부터 `_LOW_LIMIT_SPAN` 까지 어느 깊이에서도 그래프 행만 남지 않는다(#750).

    낮춘 재귀 한도에서 모든 깊이를 차례로 검사한다. 깊이 사이의 단조성은 가정하지 않는다.
    구간에 지워진 깊이와 보호된 깊이가 모두 있어 구간이 보호 경계를 지난다.
    """
    template = _initial_template(tmp_path, monkeypatch, layout)
    seen = {}
    for depth in range(3, _LOW_LIMIT_SPAN + 1):
        state, events = _finalize_with_deep_node(tmp_path, monkeypatch, template, depth)
        _assert_consistent(state, events, depth)
        seen[depth] = state
    assert set(seen.values()) == {_GONE, _KEPT}, seen


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_no_edge_depth_leaves_a_graph_row_without_its_doc_rows_and_slot(tmp_path, monkeypatch, layout):
    """경계: 인접 엣지의 깊이도 노드 속성과 같다. 어느 깊이에서도 그래프 행만 남지 않는다(#758).

    보호 경계를 이분 탐색으로 찾고 그 둘레를 차례로 검사한다. 노드 쪽 전수 시험이 단조성을 보인다.
    """
    template = _initial_template(tmp_path, monkeypatch, layout)
    seen = {}

    def probe(depth):
        if depth not in seen:
            state, events = _finalize_with_deep_edge(tmp_path, monkeypatch, template, depth)
            assert state in (_GONE, _KEPT), f"깊이 {depth}: 혼합 상태 {state}, {events}"
            assert _reasons(events, "n5") == (["owner_unreadable"] if state == _KEPT else []), (depth, events)
            seen[depth] = state
        return seen[depth]

    low, high = 3, _LOW_LIMIT_SPAN
    assert (probe(low), probe(high)) == (_GONE, _KEPT)
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (middle, high) if probe(middle) == _GONE else (low, middle)
    for depth in range(max(3, low - 8), high + 9):
        probe(depth)


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_deep_incident_edge_keeps_the_candidate(tmp_path, monkeypatch, layout):
    """엣지: 인접 엣지 속성만 깊은 후보는 `owner_unreadable` 로 노드 행, doc 행, 슬롯, 그 엣지가 남는다.

    그 엣지는 이번 입력의 엣지에 남아 독립 엣지 정리 후보가 아니다.
    """
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        _set_props(env, "graph_edges", "from_id=? AND to_id=?", ("n4", "n5"),
                   deep=_nested_list(_LOW_LIMIT_SPAN + 50))
        edge = _edge_row(env, "n4", "n5")
        events, handler = _capture(env, monkeypatch)
        _run_with_low_limit(env, live, set(live["nodes"]) - {"n5", "n7"}, events, handler)
        assert _reasons(events, "n5") == ["owner_unreadable"], events
        _assert_warning_precedes_writes(events, "n5", "owner_unreadable", "n7")
        assert "n5" in _graph_ids(env)
        assert _doc_spaces(env, "n5") == {"resource"} and "n5" in _vector_ids(env)
        assert _edge_row(env, "n4", "n5") == edge
        assert "n7" not in _graph_ids(env), "정상 후보를 지우지 않았다"
    finally:
        env.close()


# 청크 원본의 현재 소유 재판정(#762)


def _set_source_metadata(env, source_id, raw):
    """저장소 API 를 거치지 않고 청크 원본의 메타데이터 문자열을 바꾼다. 다른 쓰기 주체를 흉내 낸다."""
    with sqlite3.connect(env.paths["doc"]) as conn:
        assert conn.execute("UPDATE doc_sources SET metadata=? WHERE source_id=?",
                            (raw, source_id)).rowcount == 1, f"전제: {source_id} 원본 행이 있다"


def _source_and_slot(env, source_id):
    """원본과 슬롯의 전 열을 낸다. 실행 전후 내용이 같은지 비교한다."""
    from tests.test_single_incremental_load import _connection

    with sqlite3.connect(env.paths["doc"]) as conn:
        source = conn.execute("SELECT * FROM doc_sources WHERE source_id=?",
                              (source_id,)).fetchall()
    with _connection(env.paths["vec"]) as conn:
        slot = conn.execute("SELECT * FROM vectors_kure WHERE node_id=?", (source_id,)).fetchall()
    return source, slot


def _hold_warnings(events, source_id):
    """`chunk/<id>` 보류 경고 원문 목록."""
    return [message for kind, message, _ in events
            if kind == "log" and message.startswith("마감 보류(") and f" chunk/{source_id} " in message]


# SQLite 의 json_extract 는 중복 키의 첫 값을 읽으므로 이 행은 팩 술어로는 요청 팩 소유로 읽힌다.
_SOURCE_CHANGES = {
    "foreign": (json.dumps({"pack_id": OTHER}), "owner_conflict", []),
    "duplicate": (f'{{"pack_id": "{PACK}", "pack_id": "{OTHER}"}}', "owner_unreadable",
                  ["owner_unreadable"]),
}


@pytest.mark.parametrize("change", sorted(_SOURCE_CHANGES))
@pytest.mark.parametrize("layout", _LAYOUTS)
def test_chunk_source_whose_owner_changed_after_the_snapshot_keeps_source_and_slot(
        tmp_path, monkeypatch, layout, change):
    """소유가 바뀐 원본은 보존한다. 정상 다른 팩 원본이면 요청 팩 슬롯만 회수한다.

    해석 불명 원본은 슬롯도 보존한다. 원본 소유가 돌아오면 다음 마감이 원본을 지운다.
    """
    raw, reason, again_reasons = _SOURCE_CHANGES[change]
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        live = _live(env)
        assert "c3" in live["chunks"] and "c3" in live["vec_ids"], "전제"
        _set_source_metadata(env, "c3", raw)
        kept = _source_and_slot(env, "c3")
        assert kept[0] and kept[1], "전제"
        # 정상 청크 c8 도 같은 실행에서 지워 경고와 첫 쓰기의 순서를 비교한다.
        nodes, chunks = set(live["nodes"]), set(live["chunks"]) - {"c3", "c8"}

        events, handler = _capture(env, monkeypatch)
        res = _run_logged(env, live, nodes, chunks, events, handler)
        assert _hold_warnings(events, "c3") == [f"마감 보류({PACK}) chunk/c3 reason={reason}"], events
        assert _reasons(events, "c3") == [reason], events
        _assert_warning_precedes_writes(events, "c3", reason, "c8")
        assert not [e for e in events if e[0] == "write" and e[1] == "docs.delete_sources_with_state"
                    and "c3" in repr(e[2])], f"보류한 원본에 쓰기를 시도했다: {events}"
        expected = (kept[0], []) if change == "foreign" else kept
        assert _source_and_slot(env, "c3") == expected, "원본 보존이나 슬롯 소유 판정이 어긋났다"
        assert "c8" not in (_source_ids(env) | _vector_ids(env)), "정상 청크를 지우지 않았다"
        assert _ownerless(env) == set(), f"소유 행 없는 벡터가 생겼다: {_ownerless(env)}"
        assert (res["chunk_del"], res["vec_orphan_del"]) == (1, 2 if change == "foreign" else 1), res

        events, handler = _capture(env)
        _run_logged(env, _live(env), nodes, chunks, events, handler)
        assert _reasons(events, "c3") == again_reasons, events
        assert _source_and_slot(env, "c3") == expected, "다음 실행이 원본이나 슬롯을 바꿨다"

        _set_source_metadata(env, "c3", json.dumps({"pack_id": PACK}))
        events, handler = _capture(env)
        res = _run_logged(env, _live(env), nodes, chunks, events, handler)
        assert _reasons(events, "c3") == [], events
        assert "c3" not in (_source_ids(env) | _vector_ids(env)), "소유가 돌아온 청크를 지우지 않았다"
        assert res["chunk_del"] == 1, res
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_shared_id_node_and_owned_slot_are_deleted_while_foreign_source_is_kept(tmp_path, monkeypatch, layout):
    """다른 팩 원본은 남기고 입력에서 빠진 요청 팩 노드와 슬롯은 지운다."""
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _seed_write(env, lambda: env.docs.upsert_source("n4", "본문 n4", {"pack_id": PACK}))
        live = _live(env)
        assert "n4" in live["chunks"] and "n4" in live["vec_ids"] and "n4" in live["nodes"], "전제"
        _set_source_metadata(env, "n4", json.dumps({"pack_id": OTHER}))
        kept = _source_and_slot(env, "n4")

        events, handler = _capture(env)
        _run_logged(env, live, set(live["nodes"]) - {"n4"}, set(live["chunks"]) - {"n4"}, events, handler)
        assert _hold_warnings(events, "n4") == [f"마감 보류({PACK}) chunk/n4 reason=owner_conflict"], events
        assert _reasons(events, "n4") == ["owner_conflict"], events
        assert "n4" not in _graph_ids(env) and _doc_spaces(env, "n4") == set(), "빠진 노드를 지우지 않았다"
        assert _source_and_slot(env, "n4") == (kept[0], []), "다른 팩 원본 보존이나 요청 팩 슬롯 회수가 어긋났다"
        assert _ownerless(env) == set(), f"소유 행 없는 벡터가 생겼다: {_ownerless(env)}"
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_input_node_hold_takes_precedence_over_the_source_owner_hold(tmp_path, monkeypatch, layout):
    """입력 노드 보류 id 는 원본 소유가 바뀌어도 `input_node_missing` 경고 하나만 받고 원본과 슬롯이 남는다."""
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _seed_write(env, lambda: env.docs.upsert_source("n4", "본문 n4", {"pack_id": PACK}))
        live = _live(env)
        assert "n4" in live["chunks"] and "n4" in live["vec_ids"] and "n4" in live["nodes"], "전제"
        _take_node_row(env, "n4")
        _set_source_metadata(env, "n4", json.dumps({"pack_id": OTHER}))
        kept = _source_and_slot(env, "n4")

        events, handler = _capture(env)
        _run_logged(env, live, set(live["nodes"]), set(live["chunks"]) - {"n4"}, events, handler)
        assert _reasons(events, "n4") == ["input_node_missing"], events
        assert _source_and_slot(env, "n4") == kept, "입력 노드 보류 id 의 원본이나 슬롯이 바뀌었다"
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_malformed_json_sources_do_not_stop_the_finalize(tmp_path, monkeypatch, layout):
    """유효하지 않은 JSON 메타데이터의 원본이 있어도 마감은 예외 없이 끝나고 그 원본과 슬롯을 바꾸지 않는다.

    c3 은 스냅샷 뒤 손상된 청크 후보라 `owner_unreadable` 로 보류한다. c5 는 스냅샷 전에 손상돼 청크 후보가
    아니고 벡터 고아 후보로만 들어온다. 현재 원본 행이 있으므로 경고 없이 슬롯이 남는다.
    """
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        drop_document_indexes(env.paths["doc"])
        _set_source_metadata(env, "c5", "{bad")
        live = _live(env)
        assert "c5" not in live["chunks"] and "c5" in live["vec_ids"] and "c3" in live["chunks"], "전제"
        _set_source_metadata(env, "c3", "{bad")
        kept = {i: _source_and_slot(env, i) for i in ("c3", "c5")}
        nodes, chunks = set(live["nodes"]), set(live["chunks"]) - {"c3", "c8"}

        events, handler = _capture(env)
        res = _run_logged(env, live, nodes, chunks, events, handler)
        assert _hold_warnings(events, "c3") == [f"마감 보류({PACK}) chunk/c3 reason=owner_unreadable"], events
        assert _reasons(events, "c5") == [], events
        assert {i: _source_and_slot(env, i) for i in ("c3", "c5")} == kept, "손상 원본이나 그 슬롯이 바뀌었다"
        assert "c8" not in (_source_ids(env) | _vector_ids(env)), "정상 청크를 지우지 않았다"
        assert res["chunk_del"] == 1, res
    finally:
        env.close()


def test_deep_owned_source_metadata_is_not_held(tmp_path, monkeypatch):
    """원본 판정은 그래프 판정의 깊이 여유를 쓰지 않는다. 가드와 같은 해석기가 읽는 깊은 정상 원본은 지운다."""
    env = _Env("five", tmp_path / "five", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        saved = sys.getrecursionlimit()
        limit = _stack_now() + _LOW_LIMIT_SPAN
        raw = json.dumps({"pack_id": PACK, "deep": _nested_list(_LOW_LIMIT_SPAN - 60)})
        _set_source_metadata(env, "c3", raw)
        sys.setrecursionlimit(limit)
        try:
            assert pack_load._readable_props(raw) is None, "전제: 깊이 여유를 쓰면 해석 실패로 본다"
            hold, kept = pack_load._finalize_source_hold(env.docs, PACK, {"c3"}, set())
        finally:
            sys.setrecursionlimit(saved)
        assert (hold, kept) == ({}, set())
    finally:
        env.close()


def test_source_hold_reads_pg_jsonb_types_with_the_owner_predicate():
    """실제 PostgreSQL 에서 해석기와 SQL 술어가 갈리는 메타데이터는 보류하고 정상 소유 행은 지운다.

    JSONB 문자열 스칼라는 드라이버가 `str` 로 넘겨 해석기는 객체로 읽지만 술어는 비소유로 본다.
    `1e-400` 은 드라이버 값이 0.0 이라 해석기는 `source` 로 대체하지만 술어는 0 이 아닌 수로 본다.
    JSONB `null` 은 손상이라 소유를 읽을 수 없다(#760).
    """
    import os
    import uuid

    url = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not url:
        pytest.skip("OPENCRAB_PG_TEST_URL not set; PG store tests skipped")
    from sqlalchemy import create_engine, text

    from opencrab.stores.pg_doc_store import PgDocStore

    engine = create_engine(url)
    schema = f"t{uuid.uuid4().hex[:12]}_762"
    store = PgDocStore(engine, schema=schema)
    rows = {
        "s_ok": f'{{"pack_id": "{PACK}"}}',
        "s_str": json.dumps(json.dumps({"pack_id": PACK})),
        "s_num": f'{{"pack_id": 1e-400, "source": "{PACK}"}}',
        "s_null": "null",
        "s_other": f'{{"pack_id": "{OTHER}"}}',
    }
    try:
        with engine.begin() as conn:
            for source_id, metadata in rows.items():
                conn.execute(text(
                    f'INSERT INTO "{schema}".doc_sources(source_id, text, metadata, ingested_at) '
                    "VALUES (:sid, '', CAST(:meta AS jsonb), now())"), {"sid": source_id, "meta": metadata})
        hold, kept = pack_load._finalize_source_hold(store, PACK, set(rows), {"s_ok", "s_other"})
        assert hold == {"s_str": "owner_unreadable", "s_num": "owner_unreadable",
                        "s_null": "owner_unreadable", "s_other": "owner_conflict"}
        assert kept == set(hold)
    finally:
        store.close()
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


@pytest.mark.parametrize("layout", _LAYOUTS)
@pytest.mark.parametrize("slot", ["owned", "foreign", "mismatch", "lookup_failed", "delete_failed", "crash"])
def test_foreign_graph_does_not_keep_owned_stale_chunk_slot(tmp_path, monkeypatch, layout, slot):
    """다른 팩 그래프를 보존하고 현재 요청 팩 소유 슬롯만 회수한다."""
    from tests.test_single_incremental_load import _connection

    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _seed_write(env, lambda: env.docs.upsert_source("o1", "shared chunk", {"pack_id": PACK}))
        _seed_write(env, lambda: env.vec.upsert_texts(["shared chunk"], [{"pack_id": PACK}], ["o1"]))
        live = _live(env)
        nodes, chunks = set(live["nodes"]), set(live["chunks"]) - {"o1"}
        if slot in ("foreign", "mismatch"):
            with _connection(env.paths["vec"]) as conn:
                metadata = {"pack_id": OTHER if slot == "foreign" else PACK}
                row = conn.execute(
                    "SELECT embedding, document FROM vectors_kure WHERE node_id='o1'").fetchone()
                conn.execute("DELETE FROM vectors_kure WHERE node_id='o1'")
                conn.execute(
                    "INSERT INTO vectors_kure(node_id,pack_id,embedding,document,metadata) VALUES(?,?,?,?,?)",
                    ("o1", OTHER, row[0], row[1], json.dumps(metadata)))
                conn.commit()
        with sqlite3.connect(env.paths["graph"]) as conn:
            graph_before = conn.execute("SELECT * FROM graph_nodes WHERE node_id='o1'").fetchall()
        before = _source_and_slot(env, "o1")
        owners, delete = env.vec._slot_owners, env.vec.delete
        class Interrupted(BaseException):
            pass
        def lookup(conn, ids):
            if slot == "lookup_failed" and "o1" in ids:
                raise RuntimeError("injected owner lookup failure")
            return owners(conn, ids)
        def remove(ids, **kwargs):
            if "o1" in ids and slot == "delete_failed":
                raise RuntimeError("injected vector delete failure")
            result = delete(ids, **kwargs)
            if "o1" in ids and slot == "crash":
                raise Interrupted()
            return result
        with monkeypatch.context() as inject:
            inject.setattr(env.vec, "_slot_owners", lookup)
            inject.setattr(env.vec, "delete", remove)
            if slot == "crash":
                with pytest.raises(Interrupted):
                    _finalize(env, live, nodes, chunks)
            else:
                _finalize(env, live, nodes, chunks)
        with sqlite3.connect(env.paths["graph"]) as conn:
            assert conn.execute("SELECT * FROM graph_nodes WHERE node_id='o1'").fetchall() == graph_before
        after = _source_and_slot(env, "o1")
        if slot in ("lookup_failed", "delete_failed", "crash"):
            assert after[0] == before[0], "미확인 벡터의 원본을 지웠다"
        else:
            assert after[0] == [], "지울 청크 원본이 남았다"
        if slot in ("foreign", "mismatch"):
            assert after[1] == before[1], "다른 팩 슬롯을 지웠다"
        elif slot in ("lookup_failed", "delete_failed"):
            assert after[1] == before[1], "실패한 슬롯이 바뀌었다"
        elif slot == "owned":
            assert after[1] == [], "요청 팩 낡은 슬롯이 남았다"
        _finalize(env, _live(env), nodes, chunks)
        final = _source_and_slot(env, "o1")
        assert final[0] == []
        assert final[1] == (before[1] if slot in ("foreign", "mismatch") else [])
    finally:
        env.close()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_foreign_source_without_graph_keeps_a_remaining_doc_anchor_slot(tmp_path, monkeypatch, layout):
    """그래프가 없어도 요청 팩 doc 앵커는 슬롯을 보호한다."""
    env = _Env(layout, tmp_path / layout, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _set_doc_props(env, "n4", created_by="title-backfill")
        _take_node_row(env, "n4")
        _seed_write(env, lambda: env.docs.upsert_source("n4", "foreign source", {"pack_id": PACK}))
        _set_source_metadata(env, "n4", json.dumps({"pack_id": OTHER}))
        kept = _source_and_slot(env, "n4")
        live = _live(env)
        _finalize(env, live, set(live["nodes"]), set(live["chunks"]))
        assert _source_and_slot(env, "n4") == kept
        assert _doc_spaces(env, "n4") == {"resource"}
    finally:
        env.close()


def test_shared_vector_pg_distinguishes_foreign_objects_from_string_scalars():
    """PG 정상 다른 팩 객체만 슬롯 회수를 허용한다."""
    import os
    import uuid

    from sqlalchemy import create_engine, text

    from opencrab.stores._pg_url import normalize_pg_url
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore

    url = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not url:
        pytest.skip("OPENCRAB_PG_TEST_URL not set; PG store tests skipped")
    engine = create_engine(normalize_pg_url(url))
    schema = f"t{uuid.uuid4().hex[:12]}_744"
    graph, docs = PGGraphStore(engine, schema=schema), PgDocStore(engine, schema=schema)
    objects = {"object": {"pack_id": OTHER}, "string": json.dumps({"pack_id": OTHER}), "unowned": {}}
    try:
        with engine.begin() as conn:
            for suffix, props in objects.items():
                for prefix in ("g", "s"):
                    node_id = prefix + suffix
                    if prefix == "g":
                        conn.execute(text(
                            f'INSERT INTO "{schema}".graph_nodes(node_type,node_id,space_id,properties) '
                            "VALUES ('Document',:id,'resource',CAST(:raw AS jsonb))"),
                            {"id": node_id, "raw": json.dumps(props)})
                    else:
                        conn.execute(text(
                            f'INSERT INTO "{schema}".doc_sources(source_id,text,metadata,ingested_at) '
                            "VALUES (:id,'',CAST(:raw AS jsonb),now())"),
                            {"id": node_id, "raw": json.dumps(props)})
        ids = {prefix + suffix for prefix in ("g", "s") for suffix in objects}
        reclaim = pack_load._finalize_shared_vector_ids(graph, docs, PACK, ids, set(),
                                                       {"s" + suffix for suffix in objects})
        assert reclaim == {"gobject", "sobject"}
    finally:
        graph.close()
        docs.close()
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def test_shared_vector_pg_deletes_normal_target_and_keeps_scalar_target(tmp_path, monkeypatch):
    """실제 PG 삭제 단계는 정상 객체 슬롯만 지우고 문자열 스칼라 슬롯은 남긴다."""
    import os
    from contextlib import nullcontext

    from sqlalchemy import create_engine, text

    from opencrab.stores._pg_url import normalize_pg_url
    from opencrab.stores._sql_dialect import POSTGRES
    from opencrab.stores.pg_vector_store import PgVectorStore

    url = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not url:
        pytest.skip("OPENCRAB_PG_TEST_URL not set; PG store tests skipped")
    engine = create_engine(normalize_pg_url(url))
    env = _Env("five", tmp_path / "registry", monkeypatch)
    class EndVectorStage(BaseException):
        pass
    with engine.connect() as conn:
        class Reader:
            _dialect = POSTGRES
            _table = staticmethod(lambda name: "pg_temp." + name)
            _row_get = staticmethod(lambda row, key: row._mapping[key])
            def _fetch_all(self, statement, params):
                return conn.execute(text(statement), params).all()
            def _fetch_one(self, statement, params):
                return conn.execute(text(statement), params).first()
            def _exec_write(self, *args):
                raise AssertionError("unexpected document write")
            def delete_node(self, *args):
                raise EndVectorStage()
            delete_edge = _exec_write
        class Vector(PgVectorStore):
            def __init__(self):
                self._engine, self._available, self._table = engine, True, "pg_temp.slots"
            def _pg_connection(self, *, write=False):
                return nullcontext(conn)
        keys = {"ordinary", "scalar_target", "scalar_control"}
        targets = keys - {"scalar_control"}
        try:
            for definition in (
                "slots(node_id text, pack_id text)",
                "graph_nodes(node_id text, node_type text, properties jsonb)",
                "graph_edges(from_id text, to_id text, properties jsonb)",
                "doc_sources(source_id text, metadata jsonb)",
                "doc_nodes(node_id text, properties jsonb)",
                "audit_log(event_type text, details jsonb, timestamp timestamptz)",
            ):
                conn.exec_driver_sql("CREATE TEMP TABLE " + definition)
            for key in keys:
                values = {"id": key, "pack": PACK, "foreign": OTHER}
                conn.execute(text("INSERT INTO pg_temp.slots VALUES (:id,:pack)"), values)
                conn.execute(text("INSERT INTO pg_temp.doc_sources VALUES "
                                  "(:id,jsonb_build_object('pack_id',CAST(:foreign AS text)))"), values)
                obj = "jsonb_build_object('pack_id',CAST(:pack AS text))"
                props = obj if key == "ordinary" else "to_jsonb(CAST(" + obj + " AS text))"
                conn.execute(text("INSERT INTO pg_temp.graph_nodes VALUES (:id,'Document'," + props + ")"), values)
            state = {"nodes": {key: ("Document", "resource", {"pack_id": PACK}) for key in targets},
                     "chunks": {}, "edges": set(), "vec_ids": keys, "doc_node_spaces": {}}
            before = conn.exec_driver_sql("SELECT * FROM pg_temp.doc_sources ORDER BY source_id").all()
            with principal_scope(env.principal), pytest.raises(EndVectorStage):
                reader = Reader()
                pack_load.incremental_finalize(PACK, reader, reader, Vector(), state,
                                               {"input"}, set(), set(), True, 1, 0, sql=env.sql)
            assert set(conn.exec_driver_sql("SELECT node_id FROM pg_temp.slots").scalars()) == {
                "scalar_target", "scalar_control"}
            assert conn.exec_driver_sql("SELECT * FROM pg_temp.doc_sources ORDER BY source_id").all() == before
        finally:
            conn.rollback()
            env.close()
            engine.dispose()
