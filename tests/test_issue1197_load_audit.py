"""적재는 행마다가 아니라 호출마다 감사 행을 남기고, 감사 행의 키는 시각 순서다 (#1197).

- 적재 함수의 호출 하나는 시작과 끝을 한 줄씩 남긴다. 수는 팩의 크기와 무관하다.
- 끊긴 호출은 시작한 줄만 남는다. 삭제 상한의 분모 외에는 기록이 실패해도 적재의 답은 같다.
- 도구와 REST가 쓰는 길은 지금처럼 행마다 남긴다.

합성 자료만 쓴다. 저장 모드는 다섯 파일, 단일 SQLite, PostgreSQL이다.
"""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
import threading
import uuid

import pytest

from opencrab.auth import Principal, principal_scope
from opencrab.common import ids
from opencrab.locking import write_lock
from opencrab.pack import load as pack_load
from opencrab.pack.ownership import PackNotFoundError
from opencrab.pack.schema import PackSchemaError
from tests.test_load_receipts import _open, load  # noqa: F401 -- fixture
from tests.test_single_incremental_load import OTHER, PACK, _edge, _node, _write_jsonl

_COUNTS = {
    "nodes": {"new", "changed", "same", "skipped", "failed"},
    "edges": {"stored", "replaced", "same", "skipped", "failed"},
    "chunks": {"new", "changed", "metadata", "same", "skipped", "failed"},
    "finalize": {"node_del", "chunk_del", "edge_del", "vec_orphan_del", "doc_orphan_del",
                 "delete_failed", "delete_deferred"},
}


def _audit(env):
    """오래된 것부터 (이벤트, 내용)."""
    rows = env.docs.get_audit_log(limit=100_000)
    rows.sort(key=lambda row: (str(row["timestamp"]), row["event_id"]))
    return [(row["event_type"], row["details"]) for row in rows]


def _load_rows(env, since=0):
    return [row for row in _audit(env) if row[0].startswith("pack_load_")][since:]


def _chunk(chunk_id, text="본문"):
    return {"id": chunk_id, "text": f"{text} {chunk_id}", "metadata": {}}


def _incremental(load, nodes, edges, chunks):  # noqa: F811
    """증분 적재 한 회의 네 답."""
    env, live, id_map, applied = load.env, load.live(), {}, set()
    with principal_scope(env.principal):
        stored = pack_load.load_nodes_incremental(
            PACK, load._file(nodes), env.builder, id_map, live["nodes"], env.graph, env.docs,
            live["doc_node_spaces"], vec=env.vec, sql=env.sql)
        linked = pack_load.load_edges(PACK, load._file(edges), env.builder, id_map, applied, replace_changed=True)
        texts = pack_load.load_chunks_incremental(
            PACK, load._file(chunks), env.vec, env.docs, live["chunks"], sql=env.sql)
        final = pack_load.incremental_finalize(
            PACK, env.graph, env.docs, env.vec, live, set(stored[5]), set(texts[5]), applied,
            True, len(nodes), len(chunks), sql=env.sql)
    return stored, linked, texts, final


# ───────────────────── 키 ─────────────────────


def test_the_id_is_a_uuid_version_7_with_the_time_first(monkeypatch):
    made = []
    for ms in (0, 1, 1_800_000_000_000, 1_800_000_000_001, (1 << 48) - 1):
        monkeypatch.setattr(ids.time, "time_ns", lambda ms=ms: ms * 1_000_000 + 999_999)
        value = uuid.UUID(ids.time_ordered_id())
        assert (value.version, value.variant, value.int >> 80) == (7, uuid.RFC_4122, ms)
        made.append(str(value))
    assert made == sorted(made)
    monkeypatch.undo()
    assert len({ids.time_ordered_id() for _ in range(10_000)}) == 10_000


def test_every_store_gives_the_audit_rows_ordered_keys(load, monkeypatch):  # noqa: F811
    clock = iter(range(1_800_000_000_000, 1_800_000_000_100))
    monkeypatch.setattr(ids.time, "time_ns", lambda: next(clock) * 1_000_000)
    made = [load.env.docs.log_event("query", "someone", {"n": n}) for n in range(20)]
    assert made == sorted(made) and {uuid.UUID(event_id).version for event_id in made} == {7}
    stored = [row["event_id"] for row in load.env.docs.get_audit_log(limit=100, event_type="query")]
    assert sorted(stored) == made


# ───────────────────── 적재가 남기는 줄 ─────────────────────


def test_the_number_of_rows_does_not_depend_on_the_pack(load):  # noqa: F811
    env, before = load.env, len(_audit(load.env))
    for size in (2, 40):
        nodes = [_node(f"a{i}") for i in range(size)]
        edges = [_edge(f"e{i}", f"a{i}", f"a{i + 1}") for i in range(size - 1)]
        answers = _incremental(load, nodes, edges, [_chunk(f"c{i}") for i in range(size)])
        assert answers[1][1:] == (0, 0)
        rows = _audit(env)[before:]
        assert [(event, row["step"]) for event, row in rows] == [
            (event, step) for step in _COUNTS for event in ("pack_load_start", "pack_load_end")]
        assert all(row["pack_id"] == PACK for _event, row in rows)
        before += len(rows)


def test_the_end_says_what_the_loader_answered(load):  # noqa: F811
    env = load.env
    _incremental(load, [_node("a1"), _node("a2"), _node("a3")], [_edge("e1", "a1", "a2"), _edge("e2", "a2", "a1")],
                 [_chunk("c1"), _chunk("c2"), _chunk("c3")])
    before = len(_audit(env))
    changed_edge = dict(_edge("e1", "a1", "a2"), properties={"note": "new"})
    stored, linked, texts, final = _incremental(
        load, [_node("a1"), _node("a2", title="other"), _node("a4"), _node("bad", node_type="CrawlRun")],
        [changed_edge, _edge("e2", "a2", "a1"), _edge("e3", "a1", "a4"), _edge("e4", "a1", "gone")],
        [_chunk("c1"), _chunk("c2", "다른 글"), _chunk("c4")])
    rows = _audit(env)[before:]
    ends = {row["step"]: {key: value for key, value in row.items() if key not in ("pack_id", "step", "load_id")}
            for event, row in rows if event == "pack_load_end"}
    assert {step: set(counts) for step, counts in ends.items()} == _COUNTS
    assert ends["nodes"] == dict(zip(("new", "changed", "same", "skipped", "failed"), stored[:5]))
    assert stored[:5] == (1, 1, 1, 1, 0)
    assert ends["edges"] == {"stored": 2, "replaced": 1, "same": 1, "skipped": 1, "failed": 0}
    assert linked == (3, 1, 0)
    assert ends["chunks"] == dict(zip(("new", "changed", "metadata", "same"), texts[:4]), skipped=0, failed=texts[4])
    assert texts[:5] == (1, 1, 0, 1, 0)
    assert ends["finalize"] == {key: final[key] for key in _COUNTS["finalize"]}
    assert final["node_del"] >= 1 and final["chunk_del"] >= 1
    # 시작과 끝은 load_id로 짝을 짓는다. 호출마다 다르다.
    pairs = [(rows[i][1]["load_id"], rows[i + 1][1]["load_id"]) for i in range(0, len(rows), 2)]
    assert all(start == end for start, end in pairs) and len({start for start, _ in pairs}) == 4


def test_a_full_load_leaves_a_pair_for_each_step(load):  # noqa: F811
    env, before = load.env, len(_audit(load.env))
    assert load.nodes([_node("a1"), _node("a2"), _node("bad", node_type="CrawlRun")]) == (2, 1, 0)
    assert load.edges([_edge("e1", "a1", "a2")]) == (1, 0, 0)
    with principal_scope(env.principal):
        assert pack_load.load_chunks(PACK, load._file([_chunk("x1")]), env.vec, env.docs, sql=env.sql) == (1, 0)
    rows = _audit(env)[before:]
    assert [(event, row["step"]) for event, row in rows] == [
        (event, step) for step in ("nodes", "edges", "chunks") for event in ("pack_load_start", "pack_load_end")]
    assert {key: rows[1][1][key] for key in ("stored", "skipped", "failed")} == {"stored": 2, "skipped": 1, "failed": 0}
    assert (rows[5][1]["stored"], rows[5][1]["failed"]) == (1, 0)


def test_a_tool_write_still_leaves_one_row_each(load):  # noqa: F811
    env, before = load.env, len(_audit(load.env))
    with principal_scope(env.principal):
        for name in ("t1", "t2"):
            made = env.builder.add_node("resource", "Document", name, {"title": name}, pack_id=PACK)
            assert made["stores"]["audit"] == "ok"
        made = env.builder.add_edge("resource", "t1", "cites", "resource", "t2", pack_id=PACK)
        assert made["stores"]["docs"] == "audited"
    assert [event for event, _ in _audit(env)[before:]] == ["node_upsert", "node_upsert", "edge_upsert"]


def test_a_finalize_that_the_safety_pin_stops_leaves_one_row(load):  # noqa: F811
    """시작과 끝은 없다. 다음 마감이 쓸 분모만 남긴다(#1435)."""
    env = load.env
    assert load.nodes([_node("a1")]) == (1, 0, 0)
    before, live = _audit(env), load.live()
    with principal_scope(env.principal), pytest.raises(SystemExit):
        pack_load.incremental_finalize(
            PACK, env.graph, env.docs, env.vec, live, set(), set(live["chunks"]), set(), True, 0, 0, sql=env.sql)
    (event, details), = _audit(env)[len(before):]
    assert event == "pack_load_blocked" and set(details) == {"pack_id", "step", "pack_created_at", "bases"}
    assert details["bases"] == {"nodes": len(live["nodes"]), "chunks": len(live["chunks"]), "docs": len(live["doc_node_spaces"])}


def test_a_call_that_writes_nothing_leaves_no_row(load, monkeypatch):  # noqa: F811
    """벡터 저장소가 없어 건너뛴 청크, 판본 이관의 마감, 거부된 팩이다."""
    env = load.env
    assert load.nodes([_node("a1")]) == (1, 0, 0)
    before, live = _audit(env), load.live()
    with principal_scope(env.principal):
        final = pack_load.incremental_finalize(
            PACK, env.graph, env.docs, env.vec, live, set(live["nodes"]), set(live["chunks"]), set(live["edges"]),
            False, 0, 0, sql=env.sql, migration=True)
        assert set(final.values()) == {0}
        for pack in ("no-such-pack", OTHER):
            with principal_scope(Principal(user_id="stranger", is_local=False, disabled=False)), \
                    pytest.raises(PackNotFoundError):
                pack_load.load_nodes_incremental(
                    pack, load._file([_node("z1")]), env.builder, {}, {}, env.graph, env.docs, {}, vec=env.vec, sql=env.sql)
        if getattr(env, "shared", None) is None:
            monkeypatch.setattr(type(env.vec), "available", property(lambda _self: False))
            assert pack_load.load_chunks(PACK, load._file([_chunk("x1")]), env.vec, env.docs, sql=env.sql) == (0, 0)
    assert _audit(env) == before


def test_a_failed_cleanup_is_in_the_failed_count(load, monkeypatch):  # noqa: F811
    env = load.env
    assert load.nodes([_node("a1")]) == (1, 0, 0)

    def fail(*_args, **_kwargs):
        raise OSError("injected")

    monkeypatch.setattr(env.docs, "delete_node_doc", fail)
    moved = _node("a1", space="subject", node_type="Agent")
    failed = load.nodes([moved], "incremental")[2]
    event, row = _load_rows(env)[-1]
    assert failed >= 1 and (event, row["changed"], row["failed"]) == ("pack_load_end", 1, failed)


def test_the_audit_row_of_a_single_file_logs_no_exception_text(tmp_path, monkeypatch):
    """커밋 뒤의 체크포인트까지 원문을 가리는 로그 선택이 켜져 있다."""
    env = _open("single", tmp_path, monkeypatch)
    try:
        seen, keeper = [], env.shared._checkpointer
        monkeypatch.setattr(keeper, "_checkpoint_if_wal_large", lambda *_a, **_k: seen.append(env.shared.safe_log_active))
        env.docs.log_event("query", env.user_id, {})
        assert seen and all(seen)
        assert env.shared.safe_log_active is False
    finally:
        env.close()


# ───────────────────── 끊긴 적재 ─────────────────────


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit])
def test_an_interrupted_load_leaves_only_the_start(load, monkeypatch, error):  # noqa: F811
    env, before = load.env, len(_load_rows(load.env))
    real, seen = env.builder.add_node, []

    def add_node(space, node_type, node_id, *args, **kwargs):
        seen.append(node_id)
        if node_id == "a2":
            raise error
        return real(space, node_type, node_id, *args, **kwargs)

    with monkeypatch.context() as patch, pytest.raises(error):
        patch.setattr(env.builder, "add_node", add_node)
        load.nodes([_node("a1"), _node("a2"), _node("a3")])
    assert seen[0] == "a1" and seen[-1] == "a2" and "a3" not in seen
    (event, row), = _load_rows(env, before)
    assert (event, row["step"]) == ("pack_load_start", "nodes")
    # 다시 돌리면 새 짝이 남고 끊긴 줄은 그대로다.
    assert load.nodes([_node("a1"), _node("a2"), _node("a3")]) == (3, 0, 0)
    assert [event for event, _ in _load_rows(env, before)] == ["pack_load_start", "pack_load_start", "pack_load_end"]


def test_an_input_that_ends_in_the_middle_leaves_no_start(load):  # noqa: F811
    env, before = load.env, len(_load_rows(load.env))
    path = load._file([_edge("e1", "a1", "a2")])
    path.write_text(path.read_text(encoding="utf-8") + "{\n", encoding="utf-8")
    with principal_scope(env.principal), pytest.raises(PackSchemaError, match=r"\.jsonl:2 .*JSON"):
        pack_load.load_edges(PACK, path, env.builder, {})
    assert _load_rows(env, before) == []


def _die(paths, single, user_id, nodes):
    """자식 프로세스. 둘째 노드를 쓰기 전에 정리 없이 끝난다."""
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.stores._single_file import SharedSqliteFile
    from opencrab.stores.local_graph_store import LocalGraphStore
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
    from opencrab.stores.sql_store import SQLStore

    kw = {"shared": SharedSqliteFile(paths["graph"])} if single else {}
    builder = OntologyBuilder(LocalGraphStore(paths["graph"], **kw), LocalSQLDocStore(paths["doc"], **kw),
                              SQLStore(f"sqlite:///{paths['registry']}", **kw))
    real = builder.add_node

    def add_node(space, node_type, node_id, *args, **kwargs):
        if node_id == "a2":
            os._exit(9)
        return real(space, node_type, node_id, *args, **kwargs)

    builder.add_node = add_node
    with principal_scope(Principal(user_id=user_id, is_local=True, disabled=False)):
        pack_load.load_nodes(PACK, nodes, builder, {})


@pytest.mark.parametrize("layout", ["five", "single"])
def test_a_killed_process_leaves_only_the_start(layout, tmp_path, monkeypatch):
    env = _open(layout, tmp_path, monkeypatch)
    try:
        before, path = len(_load_rows(env)), _write_jsonl(tmp_path / "in.jsonl", [_node("a1"), _node("a2")])
        child = multiprocessing.get_context("spawn").Process(target=_die, args=(
            {name: str(path) for name, path in env.paths.items()}, layout == "single", env.user_id, path))
        child.start()
        child.join(120)
        assert child.exitcode == 9
        assert env.graph.get_node("Document", "a1") is not None
        assert [(event, row["step"]) for event, row in _load_rows(env, before)] == [("pack_load_start", "nodes")]
    finally:
        env.close()


# ───────────────────── 감사 행을 쓰지 못할 때 ─────────────────────


def _answers(load, folder):  # noqa: F811
    """전량과 증분의 답. 결과를 견주기 위한 것이다."""
    env, nodes = load.env, [_node("a1"), _node("a2")]
    out = [load.nodes(nodes), load.edges([_edge("e1", "a1", "a2")])]
    with principal_scope(env.principal):
        out.append(pack_load.load_chunks(PACK, load._file([_chunk("x1")]), env.vec, env.docs, sql=env.sql))
    out.append(_incremental(load, [*nodes, _node("a3")], [_edge("e2", "a2", "a3")], [_chunk("x1"), _chunk("x2")]))
    return out


def test_only_the_delete_bases_are_required(load, monkeypatch, caplog, tmp_path):  # noqa: F811
    env, before = load.env, _audit(load.env)
    live = load.live()
    write = env.docs.log_event

    def fail(event, *args, **kwargs):
        if event == "pack_load_start" and "bases" in kwargs["details"]:
            return write(event, *args, **kwargs)
        raise OSError("sentinel-in-the-error-text")

    with monkeypatch.context() as patch:
        patch.setattr(env.docs, "log_event", fail)
        lost = _answers(load, tmp_path)
    assert lost[:3] == [(2, 0, 0), (1, 0, 0), (1, 0)]
    stored, linked, texts, final = lost[3]
    assert (tuple(stored[:5]), linked, texts[:5]) == ((1, 0, 2, 0, 0), (1, 0, 0), (1, 0, 0, 1, 0))
    assert (final["delete_failed"], final["edge_del"] >= 1) == (0, True)
    rows = _audit(env)[len(before):]
    assert [(event, row["step"]) for event, row in rows] == [
        ("pack_load_start", "nodes"), ("pack_load_start", "chunks")]
    nodes = {"nodes": len(live["nodes"]) + 2, "docs": len(live["doc_node_spaces"]) + 2}
    chunks = {"chunks": len(live["chunks"]) + 1}
    assert rows[0][1]["bases"] == nodes
    assert rows[1][1]["bases"] == {**nodes, **chunks}
    warned = [record.getMessage() for record in caplog.records if "reason=audit_write_failed" in record.getMessage()]
    assert len(warned) == 12 and all("error=OSError" in text for text in warned)
    assert "sentinel-in-the-error-text" not in caplog.text


def test_a_failed_audit_row_does_not_spoil_the_unit_that_the_caller_opened(load, monkeypatch, caplog):  # noqa: F811
    """PostgreSQL은 실패한 문장 하나가 트랜잭션을 막는다. 감사 행만 되돌리고 단위는 커밋된다."""
    env = load.env
    if getattr(env, "uow", None) is None:
        pytest.skip("only PostgreSQL stops a transaction at the first error")
    assert load.nodes([_node("a1"), _node("a2")]) == (2, 0, 0)
    before = _audit(env)
    env.q("ALTER TABLE audit_log ADD CONSTRAINT no_more CHECK (event_type = 'x') NOT VALID")
    with env.uow.unit_of_work():
        assert load.edges([_edge("e1", "a1", "a2")]) == (1, 0, 0)
    assert ("a1", "cites", "a2") in load.live()["edges"] and _audit(env) == before
    assert caplog.text.count("reason=audit_write_failed") == 2


class _Held:
    """다른 스레드가 write.lock을 쥔 동안."""

    def __init__(self, folder):
        self.folder, self.taken, self.done = folder, threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._hold)

    def _hold(self):
        with write_lock(str(self.folder)):
            self.taken.set()
            self.done.wait(60)

    def __enter__(self):
        self.thread.start()
        assert self.taken.wait(60)

    def __exit__(self, *_error):
        self.done.set()
        self.thread.join(60)


@pytest.fixture
def short_wait(monkeypatch):
    from opencrab.config import get_settings

    monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "0.2")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("held_from", ["the start", "the first row"])
def test_a_load_that_loses_the_lock_leaves_no_end(tmp_path, monkeypatch, short_wait, held_from):
    """단일 파일의 감사 행은 write.lock을 기다린다. 처음부터 못 얻으면 줄이 없고, 도중부터면 시작만 남는다."""
    env = _open("single", tmp_path, monkeypatch)
    try:
        before, held = len(_load_rows(env)), _Held(env.d)
        path = _write_jsonl(tmp_path / "in.jsonl", [_node("a1"), _node("a2")])
        real = env.builder.add_node

        def add_node(*args, **kwargs):
            if held_from == "the first row" and not held.taken.is_set():
                held.__enter__()
            return real(*args, **kwargs)

        monkeypatch.setattr(env.builder, "add_node", add_node)
        if held_from == "the start":
            held.__enter__()
        try:
            with principal_scope(env.principal):
                assert pack_load.load_nodes(PACK, path, env.builder, {}) == (0, 0, 2)
        finally:
            held.__exit__()
        left = [event for event, _ in _load_rows(env, before)]
        assert left == ([] if held_from == "the start" else ["pack_load_start"])
        with principal_scope(env.principal):
            assert pack_load.load_nodes(PACK, path, env.builder, {}) == (2, 0, 0)
        assert [event for event, _ in _load_rows(env, before)] == [*left, "pack_load_start", "pack_load_end"]
    finally:
        env.close()


# ───────────────────── 읽는 곳 ─────────────────────


def test_the_usage_screen_reads_the_new_events(load):  # noqa: F811
    from apps.api import main as api

    env = load.env
    env.docs.log_event("query", env.user_id, {"question": "q"})
    queries = api._count_user_queries(env.docs, env.user_id).to_dict()
    assert load.nodes([_node(f"a{i}") for i in range(12)]) == (12, 0, 0)
    assert api._count_user_queries(env.docs, env.user_id).to_dict() == queries
    recent = api._recent_activity(env.docs, env.user_id)
    assert [row["event_type"] for row in recent[:3]] == ["pack_load_end", "pack_load_start", "query"]
    assert recent[0]["details"]["stored"] == 12
    assert env.docs.collection_stats()["audit_log"] == len(_audit(env))


def test_the_rows_are_plain_json_in_the_table(tmp_path, monkeypatch):
    env = _open("five", tmp_path, monkeypatch)
    try:
        with principal_scope(env.principal):
            pack_load.load_nodes(PACK, _write_jsonl(tmp_path / "in.jsonl", [_node("a1")]), env.builder, {})
        with sqlite3.connect(env.paths["doc"]) as conn:
            rows = conn.execute(
                "SELECT subject_id, json_extract(details, '$.pack_id') FROM audit_log "
                "WHERE event_type LIKE 'pack_load_%'").fetchall()
        assert rows == [(env.user_id, PACK)] * 2
    finally:
        env.close()
