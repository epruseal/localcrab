"""판본 팩 fork(#844, #808 U4, #808 계약 11.3절, #807 모델 10.2절).

단일 SQLite의 실제 저장소 클래스 위에서 ``fork_pack``을 부른다. 합성 자료만 쓴다. 기대값은 위치와 상태로 적고,
각 사례 뒤에 #807 모델 16.2절의 검증 질의가 0인지 본다.
"""

from __future__ import annotations

import json
import threading
import time

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack import fork as forkmod
from opencrab.pack import load as pack_load
from opencrab.pack.fork_remap import REMAP_SEP
from opencrab.pack.ownership import create_pack, delete_pack_row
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


def seed_edge(env, frm, to, *, pack=PACK, relation="cites"):
    """일반 엣지 하나를 기존 그래프 쓰기로 쓴다. 도착은 개정본일 수 있다."""
    with shared_write_unit(env.sql):
        env.shared.validate_pack_writes({pack: env.shared.pack_incarnation(pack)})
        env.shared._uow.requested_pack = pack
        env.graph.upsert_edge("Document", frm, relation, "Document", to, {"pack_id": pack})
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
    env.record(batch(law_item("law:A", "rev1"), law_item("law:B", "rev1")))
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
    assert second["pack_id"] != bad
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


def test_version_batch_rejected_by_the_reserved_id_trigger_leaves_no_row(env, monkeypatch):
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
