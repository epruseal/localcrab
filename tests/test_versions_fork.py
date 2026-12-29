"""판본 팩 fork(#844, #808 U4, #808 계약 11.3절, #807 모델 10.2절).

단일 SQLite의 실제 저장소 클래스 위에서 ``fork_pack``을 부른다. 합성 자료만 쓴다. 기대값은 위치와 상태로 적고,
각 사례 뒤에 #807 모델 16.2절의 검증 질의가 0인지 본다.
"""

from __future__ import annotations

import json
import re
import struct
import threading
import time

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack import fork as forkmod
from opencrab.pack import load as pack_load
from opencrab.pack.fork_remap import REMAP_SEP
from opencrab.pack.ownership import (
    begin_pack_creation,
    create_pack,
    delete_pack_row,
    mark_pack_partial,
)
from opencrab.stores.sql_store import shared_write_unit
from opencrab.versions import fork as vfork
from opencrab.versions import write as vwrite
from opencrab.versions.errors import VersionWriteError
from tests._version_env import OTHER, PACK, batch, event_item, law_item
from tests._version_read_env import ReadEnv

CURRENT = ("SELECT v.version_id, v.logical_id, v.jurisdiction, v.source_key, v.parallel_key, v.version_key, "
           "s.recorded_from_seq, s.content_id, s.attrs FROM versions v JOIN version_states s "
           "ON s.version_id = v.version_id AND s.recorded_to_seq IS NULL WHERE v.pack_id = ? ORDER BY v.version_id")


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = ReadEnv(tmp_path / "store", monkeypatch)
    yield e
    e.shutdown()


def fork(env, pack, builder=None, **kw):
    builder = builder or OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
    with principal_scope(env.principal):
        return forkmod.fork_pack(env.sql, env.graph, env.docs, env.vec, None, builder,
                                 principal=env.principal, src_pack_id=pack, **kw)


def delete(env, pack):
    with principal_scope(env.principal):
        pack_load.delete_pack(pack, env.graph, env.docs, env.vec, sql=env.sql)


def current(env, pack):
    return env.conn.execute(CURRENT, (pack,)).fetchall()


def seed_edge(env, frm, to, *, pack=PACK, relation="cites", props=None):
    """일반 엣지 하나를 기존 그래프 쓰기로 쓴다. 도착은 개정본일 수 있다."""
    with shared_write_unit(env.sql):
        env.shared.validate_pack_writes({pack: env.shared.pack_incarnation(pack)})
        env.shared._uow.requested_pack = pack
        env.graph.upsert_edge("Document", frm, relation, "Document", to, {"pack_id": pack, **(props or {})})
        env.sql.register_edge("resource", frm, relation, "resource", to)


def content_of(env, logical_id, version_key="rev1"):
    return env.scalar("SELECT s.content_id FROM version_states s JOIN versions v ON v.version_id = s.version_id "
                      "WHERE v.logical_id = ? AND v.version_key = ? AND s.recorded_to_seq IS NULL",
                      (logical_id, version_key))


def expected_of(env, version_id):
    epoch = env.scalar("SELECT epoch FROM record_clock")
    seq = env.scalar("SELECT recorded_from_seq FROM version_states WHERE version_id = ? AND recorded_to_seq IS NULL",
                     (version_id,))
    return {"epoch": epoch, "recorded_from_seq": seq}


def history(env, lid="law:A"):
    """현재 판본 둘(정정된 rev1, rev2)과 과거 개정본 하나. rev1은 청크를 가진다."""
    first = env.record(batch(law_item(lid, "rev1", body=f"{lid} first", chunks=["c-one", "c-two"],
                                      valid_from="2026-01-01", valid_to="2026-07-01")))
    vid = first["items"][0]["version_id"]
    env.record(batch(law_item(lid, "rev1", body=f"{lid} corrected", chunks=["c-one"], valid_from="2026-01-01",
                              valid_to="2026-07-01", expected=expected_of(env, vid))))
    env.record(batch(law_item(lid, "rev2", body=f"{lid} second", valid_from="2026-07-01")))
    return vid


def cite(env, lid, cited_lid):
    """``lid``의 상태가 ``cited_lid`` 현재 rev1 본문을 근거로 쓰고, 내용 엣지가 ``cited_lid``를 가리킨다."""
    source = content_of(env, cited_lid)
    return env.record(batch(law_item(lid, "rev1", body=f"{lid} cites", edges=[{"relation": "cites",
                                                                               "to_id": cited_lid}],
                                     evidence=[{"purpose": "basis", "source_id": source, "offset_bytes": 0,
                                                "length_bytes": 3}])))


def pack_rows(env, pack):
    """팩 소유 표시를 가진 일반 저장 행 수."""
    out = {}
    for table, col in (("graph_nodes", "properties"), ("graph_edges", "properties"), ("doc_sources", "metadata"),
                       ("doc_nodes", "properties")):
        out[table] = env.scalar(f"SELECT count(*) FROM {table} WHERE json_extract({col}, '$.pack_id') = ?",  # noqa: S608
                                (pack,))
    out["vectors"] = env.scalar(f"SELECT count(*) FROM {env.vec._table} WHERE pack_id = ?", (pack,))  # noqa: S608
    out["versions"] = env.scalar("SELECT count(*) FROM versions WHERE pack_id = ?", (pack,))
    out["logical_targets"] = env.scalar("SELECT count(*) FROM logical_targets WHERE pack_id = ?", (pack,))
    return out


def reingest_error(env, item, pack):
    with pytest.raises(VersionWriteError) as caught:
        env.record(batch(item, pack=pack))
    return caught.value.error


# --- W-F01 -------------------------------------------------------------------------------------


def test_wf01_copies_only_the_current_states_with_a_new_seq(env):
    history(env, "law:A")
    cite(env, "law:B", "law:A")
    env.record(batch(event_item("e1")))
    src = current(env, PACK)
    epoch = env.scalar("SELECT epoch FROM record_clock")
    last_seq = env.scalar("SELECT last_seq FROM record_clock")
    before = pack_rows(env, PACK)
    out = fork(env, PACK)
    assert out["status"] == "ok", out
    dst = out["pack_id"]
    assert out["copied"]["versions"] == len(src)
    got = current(env, dst)
    assert len(got) == len(src)
    # 새 팩에는 현재 상태 하나씩만 있다. 과거 상태와 과거 개정본은 없다.
    assert env.scalar("SELECT count(*) FROM version_states s JOIN versions v ON v.version_id = s.version_id "
                      "WHERE v.pack_id = ?", (dst,)) == len(src)
    assert env.scalar("SELECT count(*) FROM content_revisions r JOIN versions v ON v.version_id = r.version_id "
                      "WHERE v.pack_id = ?", (dst,)) == len(src)
    targets = dict(env.conn.execute("SELECT logical_id, forked_from_id FROM logical_targets WHERE pack_id = ?",
                                    (dst,)).fetchall())
    by_parent = {}
    for row in got:
        attrs = json.loads(row[8])
        by_parent[attrs["forked_from"]["version_id"]] = (row, attrs)
    for old in src:
        new, attrs = by_parent[old[0]]
        # 판본 키는 그대로이고 논리 대상 id는 fork 접미사를 받는다.
        assert new[2:6] == old[2:6]
        assert new[1].startswith(old[1] + REMAP_SEP) and targets[new[1]] == old[1]
        assert new[6] > last_seq
        assert attrs["forked_from"] == {"version_id": old[0], "recorded_from_seq": old[6], "epoch": epoch,
                                        "boundary_seq": last_seq}
        old_text = env.scalar("SELECT text FROM doc_sources WHERE source_id = ?", (old[7],))
        assert env.scalar("SELECT text FROM doc_sources WHERE source_id = ?", (new[7],)) == old_text
        old_state = env.conn.execute("SELECT valid_from_us, valid_to_us, event_us, core_from_us, core_to_us "
                                     "FROM version_states WHERE version_id = ? AND recorded_to_seq IS NULL",
                                     (old[0],)).fetchone()
        new_state = env.conn.execute("SELECT valid_from_us, valid_to_us, event_us, core_from_us, core_to_us "
                                     "FROM version_states WHERE version_id = ? AND recorded_to_seq IS NULL",
                                     (new[0],)).fetchone()
        assert new_state == old_state
    # 근거와 내용 엣지가 새 팩 안의 행을 가리킨다.
    b_new = next(r for r in got if r[1].startswith("law:B" + REMAP_SEP))
    a_rev1 = next(r for r in got if r[1].startswith("law:A" + REMAP_SEP) and r[5] == "rev1")
    assert env.scalar("SELECT source_id FROM state_evidence WHERE version_id = ?", (b_new[0],)) == a_rev1[7]
    assert env.scalar("SELECT to_id FROM graph_edges WHERE from_id = ?", (b_new[7],)) == a_rev1[1]
    channels = {r[0] for r in env.conn.execute("SELECT channel FROM record_tx WHERE seq > ?", (last_seq,))}
    assert channels == {"mcp"}
    assert pack_rows(env, PACK) == before
    assert env.scalar("SELECT status FROM packs WHERE pack_id = ?", (dst,)) == "ready"
    assert env.violations() == {}


def test_general_edges_to_targets_and_current_revisions_are_remapped(env):
    env.record(batch(law_item("law:A", "rev1")))
    env.seed_node("g1", props={"title": "g1"})
    seed_edge(env, "g1", "law:A")
    seed_edge(env, "g1", content_of(env, "law:A"))
    out = fork(env, PACK)
    assert out["status"] == "ok", out
    dst = out["pack_id"]
    new_target = env.scalar("SELECT logical_id FROM logical_targets WHERE pack_id = ?", (dst,))
    new_content = current(env, dst)[0][7]
    new_g1 = env.scalar("SELECT node_id FROM graph_nodes WHERE node_id LIKE 'g1' || ? || '%'", (REMAP_SEP,))
    edges = {tuple(r) for r in env.conn.execute("SELECT relation, to_id FROM graph_edges WHERE from_id = ?",
                                                (new_g1,))}
    assert edges == {("cites", new_target), ("cites", new_content)}
    assert out["copied"]["edges"] == 2
    assert env.violations() == {}


# --- W-F02 -------------------------------------------------------------------------------------


def test_wf02_version_recorded_after_the_snapshot_is_not_copied(env, monkeypatch):
    env.record(batch(law_item("law:A", "rev1")))
    errors: list[BaseException] = []

    def concurrent_write():
        try:
            env.record(batch(law_item("law:LATE", "rev1")))
        except BaseException as exc:  # noqa: BLE001 -- the main thread reports it.
            errors.append(exc)

    def hook():
        worker = threading.Thread(target=concurrent_write)
        worker.start()
        worker.join()

    monkeypatch.setattr(forkmod, "_after_snapshot_hook", hook)
    out = fork(env, PACK)
    assert not errors, errors
    assert out["status"] == "ok", out
    dst = out["pack_id"]
    assert [r[1].split(REMAP_SEP)[0] for r in current(env, dst)] == ["law:A"]
    assert {r[1] for r in current(env, PACK)} == {"law:A", "law:LATE"}
    assert env.violations() == {}


# --- W-F03 -------------------------------------------------------------------------------------


def _refused_without_writes(env, out):
    assert out["error"] == vfork.UNRESOLVED, out
    assert "pack_id" not in out


def test_wf03_evidence_on_a_past_revision_writes_nothing(env):
    vid = env.record(batch(law_item("law:A", "rev1", body="law A first")))["items"][0]["version_id"]
    cite(env, "law:B", "law:A")
    env.record(batch(law_item("law:A", "rev1", body="law A corrected", expected=expected_of(env, vid))))
    packs = env.scalar("SELECT count(*) FROM packs")
    before = env.counts()
    out = fork(env, PACK)
    _refused_without_writes(env, out)
    assert env.counts() == before
    assert env.scalar("SELECT count(*) FROM packs") == packs


def test_wf03_general_edge_to_a_past_revision_writes_nothing(env):
    out = env.record(batch(law_item("law:A", "rev1", body="law A first")))
    past = out["items"][0]["content_id"]
    env.record(batch(law_item("law:A", "rev1", body="law A corrected",
                              expected=expected_of(env, out["items"][0]["version_id"]))))
    env.seed_node("g1", props={"title": "g1"})
    seed_edge(env, "g1", past)
    packs = env.scalar("SELECT count(*) FROM packs")
    before = env.counts()
    result = fork(env, PACK)
    _refused_without_writes(env, result)
    assert env.counts() == before
    assert env.scalar("SELECT count(*) FROM packs") == packs


def test_logical_id_too_long_after_the_remap_writes_nothing(env):
    from opencrab.versions.identity import LOGICAL_ID_LIMIT

    env.record(batch(law_item("x" * LOGICAL_ID_LIMIT, "rev1")))
    packs = env.scalar("SELECT count(*) FROM packs")
    out = fork(env, PACK)
    assert out["error"] == vfork.TOO_LONG, out
    assert env.scalar("SELECT count(*) FROM packs") == packs


# --- W-F04 -------------------------------------------------------------------------------------


def test_wf04_copies_refuse_reingest_in_every_lineage_state(env):
    env.record(batch(law_item("law:A", "rev1", chunks=["chunk one"]), event_item("e1")))
    evt = env.scalar("SELECT logical_id FROM logical_targets WHERE axis_kind = 'event'")
    f_out = fork(env, PACK)
    assert f_out["status"] == "ok", f_out
    f = f_out["pack_id"]
    # 청크와 본문의 벡터와 원문 메타데이터가 새 팩 개정본을 가리킨다.
    for _vid, _lid, *_rest, content_id, _attrs in current(env, f):
        sources = [r[0] for r in env.conn.execute("SELECT source_id FROM content_sources WHERE content_id = ?",
                                                  (content_id,))]
        assert sources
        for sid in sources:
            meta = json.loads(env.scalar(f"SELECT metadata FROM {env.vec._table} WHERE node_id = ?", (sid,)))  # noqa: S608
            doc = json.loads(env.scalar("SELECT metadata FROM doc_sources WHERE source_id = ?", (sid,)))
            assert meta["content_id"] == doc["content_id"] == content_id
            assert meta["pack_id"] == doc["pack_id"] == f
    targets_f = pack_rows(env, f)["logical_targets"]
    for item in (event_item("e1"), law_item("law:A", "rev1", chunks=["chunk one"])):
        assert reingest_error(env, item, f) == "fork_copy_reingest_forbidden"
    assert pack_rows(env, f)["logical_targets"] == targets_f
    # 재fork: G 사본의 forked_from_id는 최초 id, 상태의 직접 부모는 F의 판본이다.
    g_out = fork(env, f)
    assert g_out["status"] == "ok", g_out
    g = g_out["pack_id"]
    assert {r[0] for r in env.conn.execute("SELECT forked_from_id FROM logical_targets WHERE pack_id = ?", (g,))} \
        == {"law:A", evt}
    f_versions = {r[0] for r in current(env, f)}
    assert {json.loads(r[8])["forked_from"]["version_id"] for r in current(env, g)} == f_versions
    # 대조군: 원본 팩 자신의 재적재는 unchanged다.
    assert env.record(batch(event_item("e1")))["items"][0]["result"] == "unchanged"
    targets_g = pack_rows(env, g)["logical_targets"]
    assert reingest_error(env, event_item("e1"), g) == "fork_copy_reingest_forbidden"
    delete(env, f)
    assert reingest_error(env, event_item("e1"), g) == "fork_copy_reingest_forbidden"
    delete(env, PACK)
    assert reingest_error(env, event_item("e1"), g) == "fork_copy_reingest_forbidden"
    assert pack_rows(env, g)["logical_targets"] == targets_g
    # 대조군: 사본이 없는 다른 팩은 원본 삭제 뒤 같은 사건을 적재한다.
    assert env.record(batch(event_item("e1"), pack=OTHER))["items"][0]["result"] == "recorded"
    assert env.violations() == {}


# --- W-F05 -------------------------------------------------------------------------------------


def test_wf05_failed_batch_leaves_a_partial_pack_and_retry_is_a_new_fork(env, monkeypatch):
    items = [law_item("law:A", "rev1"), law_item("law:B", "rev1")]
    for item, other in zip(items, ("law:B", "law:A"), strict=True):
        item["target"]["properties"]["parent_id"] = item["content"]["properties"]["parent_id"] = other
    env.record(batch(*items))
    monkeypatch.setattr(vfork, "BATCH_VERSIONS", 1)
    calls = {"n": 0}

    def fail_second(conn):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("injected batch failure")

    monkeypatch.setattr(vwrite, "_before_commit_hook", fail_second)
    first = fork(env, PACK)
    assert first["status"] == "partial", first
    assert first["copied"]["versions"] == 1
    assert first["unverified_refs_by_property"] == {"parent_id": 2}, first  # 쓴 묶음만 센다(#1171).
    bad = first["pack_id"]
    assert env.scalar("SELECT status FROM packs WHERE pack_id = ?", (bad,)) == "partial"
    left = [r[1] for r in current(env, bad)]
    assert len(left) == 1
    resp = env.call(mode="history", logical_ids=left)
    assert "error" in resp or resp["items"] == [], resp
    # 응답을 잃은 호출자의 재호출은 새 대상 팩과 새 salt의 새 fork다.
    monkeypatch.setattr(vwrite, "_before_commit_hook", None)
    second = fork(env, PACK)
    assert second["status"] == "ok" and second["copied"]["versions"] == 2, second
    assert second["pack_id"] != bad and second["unverified_refs_by_property"] == {"parent_id": 4}, second
    salt = {r[1].split(REMAP_SEP)[1] for r in current(env, second["pack_id"])}
    assert len(salt) == 1 and salt.isdisjoint({lid.split(REMAP_SEP)[1] for lid in left})
    delete(env, bad)
    assert set(pack_rows(env, bad).values()) == {0}
    assert env.violations() == {}


# --- 세대 고정 --------------------------------------------------------------------------------


def test_fork_never_writes_into_a_pack_recreated_under_the_same_name(env):
    env.seed_node("plain", pack=OTHER, props={"title": "plain"})
    builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
    real = builder.add_node
    seen: dict[str, str] = {}

    def recreate_then_write(*args, **kw):
        if not seen:
            dst = kw["pack_id"]
            seen["dst"] = dst
            seen["old"] = env.shared.pack_incarnation(dst)
            assert delete_pack_row(env.sql, dst, env.user_id)
            create_pack(env.sql, env.user_id, dst)
            seen["new"] = env.shared.pack_incarnation(dst)
        return real(*args, **kw)

    builder.add_node = recreate_then_write
    out = fork(env, OTHER, builder)
    dst = seen["dst"]
    assert seen["new"] != seen["old"]
    assert out["status"] == "partial", out
    assert env.scalar("SELECT status FROM packs WHERE pack_id = ?", (dst,)) == "ready"
    assert env.shared.pack_incarnation(dst) == seen["new"]
    assert pack_rows(env, dst)["graph_nodes"] == 0


# --- I-T15: MCP 경로와 재시작 ---------------------------------------------------------------------


def test_it15_mcp_pack_fork_before_and_after_restart(env):
    from opencrab.mcp import tools

    env.record(batch(law_item("law:A", "rev1"), event_item("e1")))
    env.seed_node("plain", pack=OTHER, props={"title": "plain"})
    for _ in range(2):
        builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
        context = {**env.context(), "hybrid": None, "builder": builder}
        env.monkeypatch.setattr(tools, "_get_context", lambda context=context: context)
        with principal_scope(env.principal):
            versioned = tools.dispatch_tool("pack_fork", {"pack_id": PACK})
            plain = tools.dispatch_tool("pack_fork", {"pack_id": OTHER})
        assert versioned["status"] == "ok" and versioned["copied"]["versions"] == 2, versioned
        assert plain["status"] == "ok" and "versions" not in plain["copied"], plain
        resp = env.call(mode="history", pack_ids=[versioned["pack_id"]])
        assert "error" not in resp, resp
        assert len(resp["items"]) >= 2
        assert env.violations() == {}
        env.reopen()


# --- 실패 주입: 원본 불변, 실패한 단위의 완전 되돌림, partial 대상의 회수 ------------------------------


def source_state(env, pack):
    """원본 팩의 구성 행 전체. 실패한 fork 전후로 같아야 한다."""
    conn = env.conn
    return {
        "rows": pack_rows(env, pack),
        "nodes": conn.execute("SELECT node_id, node_type, properties FROM graph_nodes WHERE "
                              "json_extract(properties, '$.pack_id') = ? ORDER BY node_id", (pack,)).fetchall(),
        "edges": conn.execute("SELECT from_id, relation, to_id, properties FROM graph_edges WHERE "
                              "json_extract(properties, '$.pack_id') = ? ORDER BY from_id, relation, to_id",
                              (pack,)).fetchall(),
        "sources": conn.execute("SELECT source_id, text, metadata FROM doc_sources WHERE "
                                "json_extract(metadata, '$.pack_id') = ? ORDER BY source_id", (pack,)).fetchall(),
        "vectors": conn.execute(f"SELECT node_id, embedding FROM {env.vec._table} WHERE pack_id = ? "  # noqa: S608
                                "ORDER BY node_id", (pack,)).fetchall(),
        "states": conn.execute("SELECT s.version_id, s.recorded_from_seq, s.recorded_to_seq, s.state_digest "
                               "FROM version_states s JOIN versions v ON v.version_id = s.version_id "
                               "WHERE v.pack_id = ? ORDER BY 1, 2", (pack,)).fetchall(),
    }


def plain_pack_with_source(env, pack):
    from opencrab.ontology.query import HybridQuery
    from opencrab.pack.source_writer import write_source

    builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
    hybrid = HybridQuery(env.vec, env.graph, doc_store=env.docs)
    with principal_scope(env.principal):
        for i in range(2):
            builder.add_node(space="resource", node_type="Document", node_id=f"{pack}-n{i}",
                             properties={"title": f"doc {i}"}, pack_id=pack)
        builder.add_edge("resource", f"{pack}-n0", "cites", "resource", f"{pack}-n1", pack_id=pack)
        write_source(env.sql, hybrid, env.docs, env.vec, graph=env.graph, text="plain source text",
                     source_id=f"{pack}-s0", pack_id=pack)
    return hybrid


def test_plain_fork_vector_import_failure_lands_no_vector(env):
    hybrid = plain_pack_with_source(env, OTHER)
    try:
        before = source_state(env, OTHER)
        real = env.vec.import_vectors
        landed: list[list[str]] = []

        def import_then_fail(records, *, pack_id):
            landed.append(real(records, pack_id=pack_id))
            raise RuntimeError("injected failure after the vector rows were inserted")

        env.vec.import_vectors = import_then_fail
        out = fork(env, OTHER)
        dst = out["pack_id"]
        # 주입은 행을 넣은 뒤에 실패했다. 쓰기 단위 하나가 그 행을 모두 되돌린다.
        assert landed and landed[0]
        assert out["status"] == "partial" and out["error"] == "vector import failed (RuntimeError)", out
        table = env.vec._table
        ids = landed[0]
        marks = ",".join("?" * len(ids))
        assert env.scalar(f"SELECT count(*) FROM {table} WHERE node_id IN ({marks})", tuple(ids)) == 0  # noqa: S608
        # 대상 팩에 남은 벡터는 앵커 자신의 벡터뿐이다.
        assert [r[0] for r in env.conn.execute(f"SELECT node_id FROM {table} WHERE pack_id = ?",  # noqa: S608
                                                (dst,))] == [f"dataset:{dst}"]
        assert env.scalar("SELECT status FROM packs WHERE pack_id = ?", (dst,)) == "partial"
        assert source_state(env, OTHER) == before
        delete(env, dst)
        assert set(pack_rows(env, dst).values()) == {0}
        assert env.scalar("SELECT count(*) FROM packs WHERE pack_id = ?", (dst,)) == 0
        assert env.violations() == {}
    finally:
        hybrid.shutdown_bm25()


def test_version_batch_rejected_by_the_reserved_id_trigger_leaves_no_row(env, monkeypatch, caplog):
    env.record(batch(law_item("law:A", "rev1"), law_item("law:B", "rev1")))
    monkeypatch.setattr(vfork, "BATCH_VERSIONS", 1)
    before = source_state(env, PACK)
    real = env.graph.upsert_node
    seen = {"vrev": 0}

    def close_marker_then_write(*args, **kw):
        node_id = kw.get("node_id", args[1] if len(args) > 1 else "")
        if node_id.startswith("vrev:"):
            seen["vrev"] += 1
            if seen["vrev"] == 2:
                # 판본 쓰기 표식을 닫는다. 같은 단위의 예약 id 삽입을 W-07 트리거가 거부한다.
                last = env.scalar("SELECT last_seq FROM record_clock")
                last_us = env.scalar("SELECT max(recorded_us) FROM record_tx")
                env.conn.execute("INSERT INTO record_tx (seq, recorded_us, recorded_by, channel) "
                                 "VALUES (?, ?, NULL, NULL)", (last, max(last_us + 1, time.time_ns() // 1000)))
        return real(*args, **kw)

    env.graph.upsert_node = close_marker_then_write
    out = fork(env, PACK)
    dst = out["pack_id"]
    assert out["status"] == "partial" and out["error"] == "version write failed (reserved_id)", out
    assert f"version write failed for dst pack_id={dst} reason=reserved_id" in caplog.text
    assert out["copied"]["versions"] == 1
    kept = [r[1] for r in current(env, dst)]
    assert len(kept) == 1
    # 거부된 묶음의 논리 대상, 개정본, 원문, 벡터, 상태 행이 하나도 없다.
    rejected = "law:B" if kept[0].startswith("law:A" + REMAP_SEP) else "law:A"
    like = rejected + REMAP_SEP + "%"
    assert env.scalar("SELECT count(*) FROM logical_targets WHERE logical_id LIKE ?", (like,)) == 0
    assert env.scalar("SELECT count(*) FROM graph_nodes WHERE node_id LIKE ?", (like,)) == 0
    rows = pack_rows(env, dst)
    assert rows["versions"] == rows["logical_targets"] == 1
    assert rows["doc_sources"] == env.scalar(
        "SELECT count(*) FROM content_sources cs JOIN content_revisions r ON r.content_id = cs.content_id "
        "JOIN versions v ON v.version_id = r.version_id WHERE v.pack_id = ?", (dst,))
    content_vectors = env.scalar(
        f"SELECT count(*) FROM {env.vec._table} WHERE pack_id = ? AND node_id IN "  # noqa: S608
        "(SELECT source_id FROM content_sources)", (dst,))
    assert content_vectors == rows["doc_sources"]
    assert rows["vectors"] == rows["doc_sources"] + 1  # 나머지 하나는 앵커 벡터다
    assert env.scalar("SELECT status FROM packs WHERE pack_id = ?", (dst,)) == "partial"
    resp = env.call(mode="history", logical_ids=kept)
    assert "error" in resp or resp["items"] == [], resp
    assert source_state(env, PACK) == before
    env.graph.upsert_node = real
    delete(env, dst)
    assert set(pack_rows(env, dst).values()) == {0}
    assert env.violations() == {}


def anchor_only(env, dst):
    """대상 팩의 벡터가 앵커 자신의 벡터 하나뿐인지 본다."""
    return [r[0] for r in env.conn.execute(f"SELECT node_id FROM {env.vec._table} WHERE pack_id = ?",  # noqa: S608
                                           (dst,))] == [f"dataset:{dst}"]


def test_plain_fork_vector_import_with_missing_ids_lands_no_vector(env):
    hybrid = plain_pack_with_source(env, OTHER)
    try:
        before = source_state(env, OTHER)
        real = env.vec.import_vectors

        def report_one_less(records, *, pack_id):
            return real(records, pack_id=pack_id)[:-1]

        env.vec.import_vectors = report_one_less
        out = fork(env, OTHER)
        dst = out["pack_id"]
        assert out["status"] == "partial", out
        found = re.fullmatch(r"vector import landed only (\d+)/(\d+) records", out["error"])
        assert found and int(found[1]) < int(found[2]), out
        # 저장소가 모든 행을 넣었어도 목록이 모자라면 단위 전체를 되돌린다.
        assert anchor_only(env, dst)
        assert source_state(env, OTHER) == before
        assert env.scalar("SELECT status FROM packs WHERE pack_id = ?", (dst,)) == "partial"
    finally:
        hybrid.shutdown_bm25()


def test_plain_fork_vector_import_authorizes_again_in_its_unit(env, monkeypatch):
    hybrid = plain_pack_with_source(env, OTHER)
    try:
        real = forkmod.remap_vector_metadata
        moved: list[str] = []

        def demote_then_remap(meta, mapping, **kw):
            if not moved:
                # 다른 행위자가 예약을 creating 밖으로 옮긴다. 세대는 그대로다.
                assert mark_pack_partial(env.sql, kw["dst_pack"], env.user_id)
                moved.append(kw["dst_pack"])
            return real(meta, mapping, **kw)

        monkeypatch.setattr(forkmod, "remap_vector_metadata", demote_then_remap)
        out = fork(env, OTHER)
        dst = out["pack_id"]
        assert moved == [dst]
        assert out["status"] == "partial" and out["error"].startswith("vector import failed ("), out
        assert anchor_only(env, dst)
    finally:
        hybrid.shutdown_bm25()


# --- 예약 세대 -----------------------------------------------------------------------------------


def test_reservation_recreated_before_the_pin_gets_no_write(env, monkeypatch):
    env.record(batch(law_item("law:A", "rev1")))
    real = forkmod.begin_pack_creation
    seen: dict[str, str] = {}

    def reserve_then_recreate(sql, owner_id, slug, **kw):
        dst = real(sql, owner_id, slug, **kw)
        seen["old"] = env.shared.pack_incarnation(dst)
        assert delete_pack_row(env.sql, dst, owner_id)
        # 같은 소유자, 같은 원본, creating인 다른 세대의 행이다.
        assert begin_pack_creation(env.sql, owner_id, dst, forked_from=PACK) == dst
        seen["dst"], seen["new"] = dst, env.shared.pack_incarnation(dst)
        return dst

    monkeypatch.setattr(forkmod, "begin_pack_creation", reserve_then_recreate)
    out = fork(env, PACK)
    dst = seen["dst"]
    assert seen["new"] != seen["old"]
    # 그 행은 이 예약이 아니므로 지우지 않고, 상태도 알리지 않는다.
    assert "pack_id" not in out, out
    assert out["error"] == ("pack registry state inconsistent after reservation; reservation cleanup could not "
                            "be confirmed; operator inspection required"), out
    assert env.scalar("SELECT status FROM packs WHERE pack_id = ?", (dst,)) == "creating"
    assert env.shared.pack_incarnation(dst) == seen["new"]
    assert set(pack_rows(env, dst).values()) == {0}


def test_pack_recreated_before_promotion_is_not_reported_as_ours(env, monkeypatch):
    env.seed_node("plain", pack=OTHER, props={"title": "plain"})
    real = forkmod.mark_pack_ready
    seen: dict[str, str] = {}

    def recreate_then_promote(sql, dst, owner_id, **kw):
        seen["dst"] = dst
        assert delete_pack_row(env.sql, dst, owner_id)
        # 같은 소유자, 같은 원본의 ready 행이다. 이 fork의 행이 아니다.
        assert create_pack(env.sql, owner_id, dst, forked_from=OTHER) == dst
        seen["new"] = env.shared.pack_incarnation(dst)
        return real(sql, dst, owner_id, **kw)

    monkeypatch.setattr(forkmod, "mark_pack_ready", recreate_then_promote)
    out = fork(env, OTHER)
    dst = seen["dst"]
    assert out["status"] == "partial", out
    assert out["registry_status_observed"] == "unknown" and out["registry_transition_confirmed"] is False, out
    assert env.scalar("SELECT status FROM packs WHERE pack_id = ?", (dst,)) == "ready"
    assert env.shared.pack_incarnation(dst) == seen["new"]


def test_demote_does_not_report_a_same_owner_creating_row_of_another_incarnation(env):
    env.seed_node("plain", pack=OTHER, props={"title": "plain"})
    builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
    real = builder.add_node
    seen: dict[str, str] = {}

    def recreate_then_write(*args, **kw):
        if not seen:
            dst = kw["pack_id"]
            seen["dst"], seen["old"] = dst, env.shared.pack_incarnation(dst)
            assert delete_pack_row(env.sql, dst, env.user_id)
            assert begin_pack_creation(env.sql, env.user_id, dst, forked_from=OTHER) == dst
            seen["new"] = env.shared.pack_incarnation(dst)
        return real(*args, **kw)

    builder.add_node = recreate_then_write
    out = fork(env, OTHER, builder)
    assert seen["new"] != seen["old"]
    assert out["status"] == "partial", out
    assert out["registry_status_observed"] == "unknown" and out["registry_transition_confirmed"] is False, out
    assert env.scalar("SELECT status FROM packs WHERE pack_id = ?", (seen["dst"],)) == "creating"
    assert set(pack_rows(env, seen["dst"]).values()) == {0}


def test_promotion_whose_response_is_lost_reads_back_as_ok(env, monkeypatch):
    env.record(batch(law_item("law:A", "rev1")))
    real = forkmod.mark_pack_ready

    def promote_then_lose_the_response(*args, **kw):
        assert real(*args, **kw)
        raise RuntimeError("injected lost response")

    monkeypatch.setattr(forkmod, "mark_pack_ready", promote_then_lose_the_response)
    out = fork(env, PACK)
    assert out["status"] == "ok", out
    assert out["registry_status_observed"] == "ready" and out["registry_transition_confirmed"] is True
    assert env.scalar("SELECT status FROM packs WHERE pack_id = ?", (out["pack_id"],)) == "ready"


# --- 스냅숏 -------------------------------------------------------------------------------------


def test_snapshot_setup_failure_closes_its_transaction(env, monkeypatch):
    env.record(batch(law_item("law:A", "rev1")))

    def fail():
        raise RuntimeError("injected failure after BEGIN")

    monkeypatch.setattr(forkmod, "_after_snapshot_hook", fail)
    packs = env.scalar("SELECT count(*) FROM packs")
    with pytest.raises(RuntimeError, match="injected failure after BEGIN"):
        fork(env, PACK)
    assert env.conn.in_transaction is False
    assert env.scalar("SELECT count(*) FROM packs") == packs
    monkeypatch.setattr(forkmod, "_after_snapshot_hook", None)
    env.record(batch(law_item("law:B", "rev1")))
    assert fork(env, PACK)["status"] == "ok"


def test_source_row_changed_before_the_snapshot_is_not_found(env, monkeypatch):
    env.record(batch(law_item("law:A", "rev1")))
    real = forkmod.get_pack

    def read_then_change(sql, pack_id):
        row = real(sql, pack_id)
        with shared_write_unit(env.sql) as conn:
            env.shared.validate_pack_writes({pack_id: env.shared.pack_incarnation(pack_id)})
            conn.execute("UPDATE packs SET visibility = 'public-read' WHERE pack_id = ?", (pack_id,))
        return row

    monkeypatch.setattr(forkmod, "get_pack", read_then_change)
    packs = env.scalar("SELECT count(*) FROM packs")
    out = fork(env, PACK)
    assert out == {"error": "pack not found", "pack_id": PACK}, out
    assert env.scalar("SELECT count(*) FROM packs") == packs
    assert env.conn.in_transaction is False


def test_default_title_and_description_come_from_the_snapshot(env, monkeypatch):
    env.record(batch(law_item("law:A", "rev1")))
    real = forkmod.get_pack
    changed: list[str] = []

    def read_then_rename(sql, pack_id):
        row = real(sql, pack_id)
        if not changed:
            with shared_write_unit(env.sql) as conn:
                env.shared.validate_pack_writes({pack_id: env.shared.pack_incarnation(pack_id)})
                conn.execute("UPDATE packs SET title = 'renamed', description = 'redescribed' WHERE pack_id = ?",
                             (pack_id,))
            changed.append(pack_id)
        return row

    monkeypatch.setattr(forkmod, "get_pack", read_then_rename)
    out = fork(env, PACK)
    assert out["status"] == "ok", out
    assert tuple(env.conn.execute("SELECT title, description FROM packs WHERE pack_id = ?",
                                  (out["pack_id"],)).fetchone()) == ("renamed", "redescribed")


def test_logical_targets_over_the_node_cap_are_refused_before_the_collection(env, monkeypatch):
    env.record(batch(law_item("law:A", "rev1"), law_item("law:B", "rev1")))
    monkeypatch.setattr(forkmod, "FORK_MAX_NODES", 1)

    def never(*_args):
        raise AssertionError("collect ran over the node cap")

    monkeypatch.setattr(vfork, "collect", never)
    packs = env.scalar("SELECT count(*) FROM packs")
    out = fork(env, PACK)
    assert out == {"error": "pack too large to fork: more than 1 nodes"}, out
    assert env.scalar("SELECT count(*) FROM packs") == packs


# --- 6c 이름 공간 경계 ----------------------------------------------------------------------------


def test_logical_target_id_equal_to_the_pack_id_is_refused(env):
    env.record(batch(law_item(PACK, "rev1")))
    env.seed_node("g1", props={"title": "g1", "document_id": PACK})
    packs = env.scalar("SELECT count(*) FROM packs")
    before = env.counts()
    out = fork(env, PACK)
    assert "pack_id" not in out and f"id {PACK!r} is identical to the pack's own id" in out["error"], out
    assert env.counts() == before
    assert env.scalar("SELECT count(*) FROM packs") == packs


# --- W-F01, W-F03 보강 ---------------------------------------------------------------------------


def refused(env, out, packs, before):
    _refused_without_writes(env, out)
    assert env.counts() == before
    assert env.scalar("SELECT count(*) FROM packs") == packs


def test_wf03_revision_edge_to_a_past_revision_writes_nothing(env):
    a = env.record(batch(law_item("law:A", "rev1", body="law A first")))["items"][0]
    env.record(batch(law_item("law:B", "rev1", body="law B", edges=[{"relation": "cites",
                                                                      "to_id": a["content_id"]}])))
    env.record(batch(law_item("law:A", "rev1", body="law A corrected", expected=expected_of(env, a["version_id"]))))
    packs, before = env.scalar("SELECT count(*) FROM packs"), env.counts()
    refused(env, fork(env, PACK), packs, before)


def test_wf03_predecessor_of_a_retracted_version_writes_nothing(env):
    first = env.record(batch(law_item("law:A", "rev1", valid_from="2026-01-01", valid_to="2026-07-01")))["items"][0]
    env.record(batch(law_item("law:A", "rev2", valid_from="2026-07-01",
                              predecessor={"jurisdiction": "KR", "source_key": "src-a", "version_key": "rev1"})))
    env.record(batch(law_item("law:A", "rev1", op="retract", expected=expected_of(env, first["version_id"]))))
    packs, before = env.scalar("SELECT count(*) FROM packs"), env.counts()
    refused(env, fork(env, PACK), packs, before)


def test_wf03_evidence_on_a_retracted_version_writes_nothing(env):
    a = env.record(batch(law_item("law:A", "rev1", body="law A first")))["items"][0]
    env.record(batch(law_item("law:B", "rev1", body="law B", evidence=[
        {"purpose": "basis", "source_id": a["content_id"], "offset_bytes": 0, "length_bytes": 3}])))
    env.record(batch(law_item("law:A", "rev1", op="retract", expected=expected_of(env, a["version_id"]))))
    packs, before = env.scalar("SELECT count(*) FROM packs"), env.counts()
    refused(env, fork(env, PACK), packs, before)


def copied_states(env, pack):
    return env.conn.execute(
        "SELECT v.version_id, v.logical_id, v.version_key, s.predecessor_version_id, v.first_recorded_seq "
        "FROM versions v JOIN version_states s ON s.version_id = v.version_id AND s.recorded_to_seq IS NULL "
        "WHERE v.pack_id = ? ORDER BY v.logical_id, v.version_key", (pack,)).fetchall()


def test_wf01_retracted_version_is_not_copied_and_the_predecessor_is_remapped(env):
    env.record(batch(law_item("law:A", "rev1", valid_from="2026-01-01", valid_to="2026-07-01")))
    env.record(batch(law_item("law:A", "rev2", valid_from="2026-07-01",
                              predecessor={"jurisdiction": "KR", "source_key": "src-a", "version_key": "rev1"})))
    gone = env.record(batch(law_item("law:C", "rev1")))["items"][0]
    env.record(batch(law_item("law:C", "rev1", op="retract", expected=expected_of(env, gone["version_id"]))))
    out = fork(env, PACK)
    assert out["status"] == "ok", out
    dst = out["pack_id"]
    rows = copied_states(env, dst)
    assert [(r[1].split(REMAP_SEP)[0], r[2]) for r in rows] == [("law:A", "rev1"), ("law:A", "rev2")]
    # 사본 rev2의 선행 판본은 원본 rev1이 아니라 사본 rev1이다.
    assert rows[0][3] is None and rows[1][3] == rows[0][0]
    # 철회된 판본은 복사하지 않는다. 논리 대상은 판본 없이 복사한다.
    c_new = env.scalar("SELECT logical_id FROM logical_targets WHERE pack_id = ? AND forked_from_id = 'law:C'",
                       (dst,))
    assert c_new is not None
    assert env.scalar("SELECT count(*) FROM versions WHERE logical_id = ?", (c_new,)) == 0
    assert env.violations() == {}
    # 원본 팩 삭제가 사본의 선행 판본 참조에 막히지 않는다.
    delete(env, PACK)
    assert env.scalar("SELECT count(*) FROM versions WHERE pack_id = ?", (PACK,)) == 0
    assert copied_states(env, dst) == rows
    assert env.violations() == {}


def test_revision_edge_to_a_current_revision_is_remapped(env):
    a = env.record(batch(law_item("law:A", "rev1", body="law A")))["items"][0]
    env.record(batch(law_item("law:B", "rev1", body="law B", edges=[{"relation": "cites",
                                                                      "to_id": a["content_id"]}])))
    out = fork(env, PACK)
    assert out["status"] == "ok", out
    rows = {r[1].split(REMAP_SEP)[0]: r[7] for r in current(env, out["pack_id"])}
    assert env.scalar("SELECT to_id FROM graph_edges WHERE from_id = ?", (rows["law:B"],)) == rows["law:A"]
    assert env.violations() == {}


def test_reference_key_in_target_props_is_kept_and_counted(env):
    env.seed_node("g1", props={"title": "g1"})
    item = law_item("law:A", "rev1")
    item["target"]["properties"]["document_id"] = "g1"
    env.record(batch(item))
    out = fork(env, PACK)
    assert out["status"] == "ok", out
    lid = env.scalar("SELECT logical_id FROM logical_targets WHERE pack_id = ?", (out["pack_id"],))
    assert json.loads(env.scalar("SELECT properties FROM graph_nodes WHERE node_id = ?", (lid,)))["document_id"] \
        == "g1"
    assert out["unverified_refs_by_property"] == {"document_id": 1}, out


def test_version_vectors_are_copied_without_re_embedding(env):
    env.record(batch(law_item("law:A", "rev1", chunks=["chunk one"])))
    table = env.vec._table
    src = sorted(bytes(r[0]) for r in env.conn.execute(
        f"SELECT embedding FROM {table} WHERE pack_id = ? AND node_id IN "  # noqa: S608
        "(SELECT source_id FROM content_sources)", (PACK,)))
    assert src
    # fork 안의 재임베딩은 이 벡터를 낸다.
    env.vec._ef = lambda texts: [[9.0, 9.0, 9.0, 9.0] for _ in texts]
    out = fork(env, PACK)
    assert out["status"] == "ok", out
    got = sorted(bytes(r[0]) for r in env.conn.execute(
        f"SELECT embedding FROM {table} WHERE pack_id = ? AND node_id IN "  # noqa: S608
        "(SELECT source_id FROM content_sources)", (out["pack_id"],)))
    assert got == src
    assert struct.pack("4f", 9.0, 9.0, 9.0, 9.0) not in got


def test_batches_keep_each_component_whole(env, monkeypatch):
    history(env, "law:A")
    b = env.record(batch(law_item("law:B", "rev1", body="law B body")))["items"][0]
    env.record(batch(law_item("law:D", "rev1", body="law D", edges=[{"relation": "cites", "to_id": "law:B"}],
                              evidence=[{"purpose": "basis", "source_id": b["content_id"], "offset_bytes": 0,
                                         "length_bytes": 3}])))
    env.record(batch(law_item("law:C", "rev1")))
    monkeypatch.setattr(vfork, "BATCH_VERSIONS", 1)
    out = fork(env, PACK)
    assert out["status"] == "ok", out
    seqs: dict[str, set[int]] = {}
    for row in copied_states(env, out["pack_id"]):
        seqs.setdefault(row[1].split(REMAP_SEP)[0], set()).add(row[4])
    # 상한을 넘는 성분(law:A의 판본 둘)도 묶음 하나다. 근거로 이어진 law:B와 law:D는 같은 묶음이다.
    assert len(seqs["law:A"]) == 1
    assert seqs["law:B"] == seqs["law:D"]
    assert len(set.union(*seqs.values())) == 3
    assert env.violations() == {}


def test_valid_axis_copy_refuses_reingest_after_the_source_pack_is_deleted(env):
    env.record(batch(law_item("law:A", "rev1")))
    out = fork(env, PACK)
    assert out["status"] == "ok", out
    copy = out["pack_id"]
    delete(env, PACK)
    targets = pack_rows(env, copy)["logical_targets"]
    assert reingest_error(env, law_item("law:A", "rev1"), copy) == "fork_copy_reingest_forbidden"
    assert pack_rows(env, copy)["logical_targets"] == targets
    # 대조군: 사본이 없는 다른 팩은 같은 판본을 적재한다.
    assert env.record(batch(law_item("law:A", "rev1"), pack=OTHER))["items"][0]["result"] == "recorded"


def test_plain_pack_fork_copies_all_four_axes(env):
    hybrid = plain_pack_with_source(env, OTHER)
    try:
        table = env.vec._table
        src_ids = {r[0] for r in env.conn.execute(f"SELECT node_id FROM {table} WHERE pack_id = ?",  # noqa: S608
                                                  (OTHER,))}
        out = fork(env, OTHER)
        assert out["status"] == "ok", out
        dst = out["pack_id"]
        copied = out["copied"]
        assert "versions" not in copied
        assert copied["edges"] == 1 and copied["sources"] == 1 and copied["vectors"] >= 1 and copied["nodes"] >= 2
        assert env.scalar("SELECT status FROM packs WHERE pack_id = ?", (dst,)) == "ready"
        dst_ids = {r[0] for r in env.conn.execute(f"SELECT node_id FROM {table} WHERE pack_id = ?",  # noqa: S608
                                                  (dst,))}
        # 원본 벡터마다 대응 id의 사본이 있다. 나머지 하나는 새 앵커의 벡터다.
        assert f"dataset:{dst}" in dst_ids
        assert {i.split(REMAP_SEP)[0] for i in dst_ids - {f"dataset:{dst}"}} == src_ids - {f"dataset:{OTHER}"}
        assert env.scalar(f"SELECT count(*) FROM {table} WHERE pack_id = ?", (dst,)) == len(dst_ids)  # noqa: S608
        assert env.violations() == {}
    finally:
        hybrid.shutdown_bm25()


def test_h4_reads_general_edges_to_revisions_again(env, monkeypatch):
    env.record(batch(law_item("law:A", "rev1")))
    env.seed_node("g1", props={"title": "g1"})
    seed_edge(env, "g1", content_of(env, "law:A"), props={"probe": "yes"})
    real = forkmod.remap_props

    def leave_one_reference(props, mapping, **kw):
        out = real(props, mapping, **kw)
        if props.get("probe") == "yes":
            out["node_id"] = "g1"
        return out

    monkeypatch.setattr(forkmod, "remap_props", leave_one_reference)
    out = fork(env, PACK)
    assert out["status"] == "partial", out
    assert out["error"].startswith("H4 post-write verification found leaked references"), out
    assert "node_id='g1'" in out["error"]


def test_a_version_target_keeps_its_node_id_property(env):
    """#1462: 원본에 적힌 대상에만 사본의 id로 바꿔 싣는다."""
    builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
    with principal_scope(env.principal):
        for lid, extra in (("law:A", {"node_id": "law:A"}), ("law:B", {})):
            builder.add_node("resource", "Document", lid, {"title": f"{lid} title", **extra}, pack_id=PACK)
            history(env, lid)
    assert fork(env, PACK, new_pack_id="copy")["status"] == "ok"
    made = {row["props"]["title"]: row["props"] for row in env.graph.export_nodes_scoped(["copy"], 100)
            if row["props"].get("title", "").startswith("law:")}
    assert made["law:A title"]["node_id"] == made["law:A title"]["id"] != "law:A"
    assert "node_id" not in made["law:B title"]
