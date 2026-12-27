"""판본 팩 이동 시험(#843, #808 계약 U3, 13.2절 W-M01~W-M08, #809 계약 Q-T10 이동, #811 I-T15, I-T18, I-T22).

실제 저장소 클래스 위에서 판본 쓰기 함수로 합성 자료를 넣고 ``MoveNodes``로 옮긴다. 각 사례 뒤에
검증 질의(``versions/verify.py``)가 모두 0인지 본다.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from opencrab.auth import principal_scope
from opencrab.pack.move import MoveConflictError, MoveNodes, _encode
from opencrab.pack.ownership import create_pack
from opencrab.stores import _node_bm25_sqlite as bm25
from opencrab.stores.sql_store import shared_write_unit
from opencrab.versions import move as vmove
from opencrab.versions import schema as vschema
from tests._version_env import OTHER, PACK, batch, event_item, law_item
from tests._version_read_env import ReadEnv

THIRD = "p3"


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = ReadEnv(tmp_path / "store", monkeypatch)
    e.tmp = tmp_path
    yield e
    assert e.violations() == {}
    e.shutdown()


@pytest.fixture
def no_backup(monkeypatch, tmp_path):
    monkeypatch.setattr("opencrab.pack.move.backup_single_root",
                        lambda *a, **k: SimpleNamespace(counts=lambda: {}, set_dir=tmp_path / "backup"))


def mover(env) -> MoveNodes:
    with env.shared.unit_of_work():
        while not bm25.is_ready(env.conn):
            bm25.backfill_step(env.conn, env.docs._row_to_node, 100)
        bm25.drain(env.conn, env.docs._row_to_node, 100)
    return MoveNodes(env.shared, env.graph, env.docs, env.vec, env.principal)


_RUN = {"n": 0}


def apply(env, plan, **kw):
    _RUN["n"] += 1
    return mover(env).apply(plan, manifest=env.tmp / f"move-{_RUN['n']}.json", backup_to=env.tmp / "backup", **kw)


def replay(env, result, *, reverse=False, **kw):
    return mover(env).resume(result["manifest"], manifest_sha256=result["manifest_sha256"],
                             backup_to=env.tmp / "backup", reverse=reverse, **kw)


def failed_manifest(exc_info):
    return {"manifest": exc_info.value.manifest_path, "manifest_sha256": exc_info.value.manifest_sha256}


def expected(env, version_id):
    state = env.conn.execute("SELECT recorded_from_seq FROM version_states WHERE version_id = ? "
                             "AND recorded_to_seq IS NULL", (version_id,)).fetchone()
    return {"epoch": env.scalar("SELECT epoch FROM record_clock"), "recorded_from_seq": state[0]}


def gen(env, pack):
    return env.scalar("SELECT member_gen FROM packs WHERE pack_id = ?", (pack,))


def target_pack(env, logical_id):
    return env.scalar("SELECT pack_id FROM logical_targets WHERE logical_id = ?", (logical_id,))


def composition(env):
    """판본 구성 행마다의 팩. 이동 전후와 되돌림을 비교한다."""
    out = {}
    conn = env.conn
    for lid, pack in conn.execute("SELECT logical_id, pack_id FROM logical_targets"):
        out[("target", lid)] = pack
    for vid, pack in conn.execute("SELECT version_id, pack_id FROM versions"):
        out[("version", vid)] = pack
    nodes = [r[0] for r in conn.execute("SELECT logical_id FROM logical_targets UNION "
                                        "SELECT content_id FROM content_revisions")]
    for nid in nodes:
        out[("node", nid)] = json.loads(env.scalar("SELECT properties FROM graph_nodes WHERE node_id = ?",
                                                   (nid,)))["pack_id"]
        for space, props in conn.execute("SELECT space, properties FROM doc_nodes WHERE node_id = ?", (nid,)):
            out[("doc_node", space, nid)] = json.loads(props)["pack_id"]
    for (sid,) in conn.execute("SELECT source_id FROM content_sources"):
        out[("source", sid)] = json.loads(env.scalar("SELECT metadata FROM doc_sources WHERE source_id = ?",
                                                     (sid,)))["pack_id"]
        row = conn.execute(f"SELECT pack_id, metadata FROM {env.vec._table} WHERE node_id = ?", (sid,)).fetchone()
        out[("vector", sid)] = (row[0], json.loads(row[1])["pack_id"])
    for f, rel, t, props in conn.execute(
            "SELECT from_id, relation, to_id, properties FROM graph_edges WHERE from_id IN "
            "(SELECT content_id FROM content_revisions)"):
        out[("edge", f, rel, t)] = json.loads(props)["pack_id"]
    return out


def vectors(env):
    return {r[0]: (bytes(r[1]), r[2]) for r in env.conn.execute(
        f"SELECT node_id, embedding, document FROM {env.vec._table} ORDER BY node_id")}


def unit_ids(rows):
    return [r["logical_id"] for r in rows if r["row"] == "unit"]


# --- 자료 ----------------------------------------------------------------------------------------


def law_with_history(env, lid="law:A", pack=PACK):
    """판본 둘, 정정으로 생긴 과거 개정본, 청크를 가진 유효 축 논리 대상."""
    first = env.record(batch(law_item(lid, "rev1", body=f"{lid} first", chunks=["c-one", "c-two"],
                                      valid_from="2026-01-01", valid_to="2026-07-01"), pack=pack))
    vid = first["items"][0]["version_id"]
    env.record(batch(law_item(lid, "rev1", body=f"{lid} corrected", chunks=["c-one"], valid_from="2026-01-01",
                              valid_to="2026-07-01", expected=expected(env, vid)), pack=pack))
    env.record(batch(law_item(lid, "rev2", body=f"{lid} second", valid_from="2026-07-01"), pack=pack))
    return vid


def cite(env, lid, cited_lid, *, edge=False, pack=PACK, version_key="rev1"):
    """``lid``의 상태가 ``cited_lid`` 현재 개정본의 본문을 근거로 가리킨다. ``edge``이면 내용 엣지도 단다."""
    source = env.scalar("SELECT s.content_id FROM version_states s JOIN versions v ON v.version_id = s.version_id "
                        "WHERE v.logical_id = ? AND s.recorded_to_seq IS NULL ORDER BY v.version_key LIMIT 1",
                        (cited_lid,))
    edges = [{"relation": "cites", "to_id": cited_lid}] if edge else []
    return env.record(batch(law_item(lid, version_key, body=f"{lid} cites", edges=edges,
                                     evidence=[{"purpose": "basis", "source_id": source, "offset_bytes": 0,
                                                "length_bytes": 3}]), pack=pack))


def event_target(env, key="e1", pack=PACK):
    env.record(batch(event_item(key, body=f"event {key}"), pack=pack))
    return env.scalar("SELECT logical_id FROM logical_targets WHERE axis_kind = 'event' ORDER BY "
                      "first_recorded_seq DESC LIMIT 1")


# --- W-M01 -------------------------------------------------------------------------------------


def test_wm01_moves_every_composition_row(env, no_backup):
    law_with_history(env, "law:A")
    cite(env, "law:B", "law:A", edge=True)
    evt = event_target(env)
    before = composition(env)
    vec_before = vectors(env)
    gens = gen(env, PACK), gen(env, OTHER)
    plan = mover(env).plan(PACK, OTHER, node_ids=["law:A", "law:B", evt])
    assert plan["logical_targets"] == 3 and plan["locators_invalidated"]
    assert plan["expanded"] > 0  # 개정본 노드가 묶음으로 더해졌다
    result = apply(env, plan)
    assert result["verified"] and result["logical_targets"] == 3
    after = composition(env)
    assert set(after) == set(before)
    assert all(v == (OTHER, OTHER) if k[0] == "vector" else v == OTHER for k, v in after.items()), after
    assert vectors(env) == vec_before
    assert (gen(env, PACK), gen(env, OTHER)) == (gens[0] + 1, gens[1] + 1)
    assert vmove.mismatches(env.conn, ["law:A", "law:B", evt], env.vec._table) == {}
    assert env.violations() == {}


def test_plain_move_in_version_store_keeps_member_gen(env, no_backup):
    """판본 표만 있고 판본 행이 없는 이동은 구성 세대를 바꾸지 않는다."""
    env.seed_node("n1")
    plan = mover(env).plan(PACK, OTHER, node_ids=["n1"])
    assert plan["logical_targets"] == 0 and not plan["locators_invalidated"]
    result = apply(env, plan)
    assert result["verified"] and result["logical_targets"] == 0
    assert (gen(env, PACK), gen(env, OTHER)) == (0, 0)


# --- W-M02 -------------------------------------------------------------------------------------


def _tagged(lid):
    item = law_item(lid, "rev1", body=f"{lid} body")
    item["content"]["properties"] = {"title": lid, "kind": "revision"}
    return item


def test_wm02_partial_selection(env):
    env.record(batch(_tagged("law:A")))
    content = env.scalar("SELECT content_id FROM content_revisions")
    before = composition(env)
    for kwargs in ({"node_ids": [content]}, {"node_ids": ["law:A", content]}, {"where": [("kind", "revision")]}):
        with pytest.raises(MoveConflictError, match="version_move_partial_selection"):
            mover(env).plan(PACK, OTHER, **kwargs)
    # 조건이 논리 대상과 개정본을 함께 고르면 받는다.
    plan = mover(env).plan(PACK, OTHER, where=[("title", "law:A")])
    assert set(plan["ids"]) == {"law:A", content}
    assert composition(env) == before


# --- W-M03 -------------------------------------------------------------------------------------


def _past_citation(env):
    """B의 과거 상태만 A의 원문을 근거로 가리킨다. B의 현재 상태는 근거가 없다."""
    law_with_history(env, "law:A")
    out = cite(env, "law:B", "law:A")
    vid = out["items"][0]["version_id"]
    env.record(batch(law_item("law:B", "rev1", body="law:B plain", expected=expected(env, vid))))
    assert env.scalar("SELECT count(*) FROM state_evidence e JOIN version_states s ON s.version_id = e.version_id "
                      "AND s.recorded_from_seq = e.recorded_from_seq WHERE s.recorded_to_seq IS NULL") == 0


def test_wm03_evidence_crossing_both_directions(env, no_backup):
    _past_citation(env)
    before = composition(env)
    for ids in (["law:A"], ["law:B"]):
        with pytest.raises(MoveConflictError, match="version_move_evidence_crossing"):
            mover(env).plan(PACK, OTHER, node_ids=ids)
    assert composition(env) == before
    result = apply(env, mover(env).plan(PACK, OTHER, node_ids=["law:A", "law:B"]))
    assert result["verified"] and target_pack(env, "law:A") == target_pack(env, "law:B") == OTHER


def test_wm03_new_crossing_after_plan_stops_the_batch(env, no_backup):
    law_with_history(env, "law:A")
    env.record(batch(law_item("law:B", "rev1", body="law:B body")))
    plan = mover(env).plan(PACK, OTHER, node_ids=["law:A"])
    # 계획 뒤 고르지 않은 B에 A의 원문을 근거로 가리키는 상태가 생긴다(같은 본문의 정정이라 개정본은 그대로다).
    vid = env.scalar("SELECT version_id FROM versions WHERE logical_id = 'law:B'")
    source = env.scalar("SELECT content_id FROM version_states s JOIN versions v ON v.version_id = s.version_id "
                        "WHERE v.logical_id = 'law:A' AND s.recorded_to_seq IS NULL LIMIT 1")
    revisions = env.scalar("SELECT count(*) FROM content_revisions")
    env.record(batch(law_item("law:B", "rev1", body="law:B body", expected=expected(env, vid),
                              evidence=[{"purpose": "basis", "source_id": source, "offset_bytes": 0,
                                         "length_bytes": 3}])))
    assert env.scalar("SELECT count(*) FROM content_revisions") == revisions
    before = composition(env)
    with pytest.raises(MoveConflictError, match="version_move_evidence_crossing"):
        apply(env, plan)
    assert composition(env) == before


# --- W-M04 -------------------------------------------------------------------------------------


def test_wm04_registration_on_plain_node_between_batches(env, no_backup):
    env.seed_node("n1")
    env.seed_node("n2")
    plan = mover(env).plan(PACK, OTHER, node_ids=["n1", "n2"], batch_rows=1)
    assert len(plan["batches"]) == 2

    def register(index):
        if index == 0:
            env.record(batch(law_item("n2", "rev1", body="n2 now versioned")))

    with pytest.raises(MoveConflictError, match="version_move_partial_selection"):
        apply(env, plan, after_batch=register)
    assert json.loads(env.scalar("SELECT properties FROM graph_nodes WHERE node_id='n1'"))["pack_id"] == OTHER
    assert target_pack(env, "n2") == PACK
    assert set(composition(env).values()) == {PACK, (PACK, PACK)}


def test_wm04_new_version_on_planned_target_between_batches(env, no_backup):
    law_with_history(env, "law:A")
    law_with_history(env, "law:C")
    plan = mover(env).plan(PACK, OTHER, node_ids=["law:A", "law:C"], batch_rows=1)
    assert len(plan["batches"]) == 2
    state = {}

    def register(index):
        if index == 0:
            state["left"] = next(t for t in ("law:A", "law:C") if target_pack(env, t) == PACK)
            env.record(batch(law_item(state["left"], "rev3", body="late version", source_key="src-late")))

    with pytest.raises(MoveConflictError, match="version_move_partial_selection"):
        apply(env, plan, after_batch=register)
    moved = ({"law:A", "law:C"} - {state["left"]}).pop()
    assert target_pack(env, moved) == OTHER and target_pack(env, state["left"]) == PACK
    assert env.violations() == {}


# --- W-M05 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(("change", "violation"), [
    ("target_doc", "target_doc_node_pack"),
    ("metadata", "source_vector_mismatch"),
    ("empty_metadata", "source_vector_mismatch"),
    ("partition", "source_vector_mismatch"),
    ("document", "source_vector_mismatch"),
    ("missing", "source_vector_missing"),
    ("edge", "content_edge_pack"),
])
def test_pack_checks_agree_on_one_bad_row(raw_env, change, violation):
    """한 행만 바꾼다. 전체 검증과 해당 묶음의 검증만 같은 위반을 세어야 한다."""
    env = raw_env
    env.record(batch(law_item("law:B")))
    env.record(batch(law_item("law:A", chunks=["part"], edges=[{"relation": "cites", "to_id": "law:B"}])))
    sid, content = env.conn.execute("SELECT source_id, content_id FROM content_sources WHERE role = 'chunk'").fetchone()
    guarded = {
        "target_doc": ("ver_trg_docnode_own", "UPDATE doc_nodes SET properties = json_set(properties, '$.pack_id', ?) "
                                              "WHERE node_id = ?", (OTHER, "law:A")),
        "edge": ("ver_trg_edge_own", "UPDATE graph_edges SET properties = json_set(properties, '$.pack_id', ?) "
                                     "WHERE from_id = ?", (OTHER, content)),
    }
    with shared_write_unit(env.sql) as conn:
        if change in guarded:
            trigger, sql, params = guarded[change]
            conn.execute(f"DROP TRIGGER {trigger}")
            assert conn.execute(sql, params).rowcount == 1
            conn.execute(vschema.expected_triggers()[trigger])
        elif change == "metadata":
            conn.execute(f"UPDATE {env.vec._table} SET metadata = json_set(metadata, '$.pack_id', ?) "
                         "WHERE node_id = ?", (OTHER, sid))
        elif change == "empty_metadata":
            conn.execute(f"UPDATE {env.vec._table} SET metadata = '' WHERE node_id = ?", (sid,))
        elif change == "partition":
            # vec0은 파티션 열을 고치지 못한다. 같은 행을 다른 파티션에 다시 넣는다.
            kept = "embedding, document, metadata"
            row = conn.execute(f"SELECT {kept} FROM {env.vec._table} WHERE node_id = ?", (sid,)).fetchone()
            conn.execute(f"DELETE FROM {env.vec._table} WHERE node_id = ?", (sid,))
            conn.execute(f"INSERT INTO {env.vec._table} (node_id, pack_id, {kept}) VALUES (?, ?, ?, ?, ?)",
                         (sid, OTHER, *row))
        elif change == "document":
            conn.execute(f"UPDATE {env.vec._table} SET document = 'changed' WHERE node_id = ?", (sid,))
        else:
            conn.execute(f"DELETE FROM {env.vec._table} WHERE node_id = ?", (sid,))
    full = env.violations()
    assert full == {violation: 1}
    assert vmove.mismatches(env.conn, ["law:A"], env.vec._table) == full
    assert vmove.mismatches(env.conn, ["law:B"], env.vec._table) == {}
    assert vmove.mismatches(env.conn, [], env.vec._table) == {}


def test_pack_checks_want_the_node_doc_of_a_revision_only(raw_env):
    """노드 문서는 논리 대상에는 없어도 되고, 개정본에는 있어야 한다."""
    env = raw_env
    env.record(batch(law_item("law:A")))
    with shared_write_unit(env.sql) as conn:
        assert conn.execute("DELETE FROM doc_nodes WHERE node_id = 'law:A'").rowcount == 1
    assert env.violations() == vmove.mismatches(env.conn, ["law:A"], env.vec._table) == {}
    with shared_write_unit(env.sql) as conn:
        conn.execute("DROP TRIGGER ver_trg_docnode_del")
        assert conn.execute("DELETE FROM doc_nodes").rowcount == 1
        conn.execute(vschema.expected_triggers()["ver_trg_docnode_del"])
    assert vmove.mismatches(env.conn, ["law:A"], env.vec._table) == {"content_doc_node_pack": 1}


def test_pack_checks_find_node_docs_in_every_space(env):
    """노드 문서의 공간이 대상마다 달라도 모두 찾는다. 찾지 못하면 정상 이동을 거부하게 된다."""
    note = law_item("note:B")
    note["target"].update(space="evidence", node_type="TextUnit")
    note["content"]["node_type"] = "TextUnit"
    env.record(batch(law_item("law:A"), note))
    assert env.scalar("SELECT count(DISTINCT space) FROM doc_nodes") == 2
    assert vmove.mismatches(env.conn, ["law:A", "note:B"], env.vec._table) == {}


def test_pack_checks_scope_both_ends_of_evidence(raw_env):
    """근거의 어느 쪽을 고르든 한 번 센다. 다른 대상의 구성 행은 세지 않는다."""
    env = raw_env
    env.record(batch(law_item("law:A"), law_item("law:C")))
    cite(env, "law:B", "law:A", edge=True)
    with shared_write_unit(env.sql) as conn:
        conn.execute("UPDATE logical_targets SET pack_id = ? WHERE logical_id = 'law:B'", (OTHER,))
    full = env.violations()
    assert full == {
        "target_node_pack": 1, "target_doc_node_pack": 1, "content_node_pack": 1,
        "content_doc_node_pack": 1, "content_source_pack": 1, "content_edge_pack": 1,
        "source_vector_mismatch": 1, "evidence_pack": 1,
    }
    assert vmove.mismatches(env.conn, ["law:B"], env.vec._table) == full
    assert vmove.mismatches(env.conn, ["law:A", "law:B"], env.vec._table) == full
    assert vmove.mismatches(env.conn, ["law:A"], env.vec._table) == {"evidence_pack": 1}
    assert vmove.mismatches(env.conn, ["law:C"], env.vec._table) == {}


def test_pack_checks_read_the_pack_of_the_edge_end(raw_env):
    """엣지 끝의 노드가 다른 팩이면, 그 엣지를 가진 대상의 검증이 센다."""
    env = raw_env
    env.record(batch(law_item("law:A")))
    cite(env, "law:B", "law:A", edge=True)
    with shared_write_unit(env.sql) as conn:
        conn.execute("DROP TRIGGER ver_trg_node_own")
        conn.execute("UPDATE graph_nodes SET properties = json_set(properties, '$.pack_id', ?) "
                     "WHERE node_id = 'law:A'", (OTHER,))
        conn.execute(vschema.expected_triggers()["ver_trg_node_own"])
    assert env.violations() == {"target_node_pack": 1, "content_edge_pack": 1}
    assert vmove.mismatches(env.conn, ["law:B"], env.vec._table) == {"content_edge_pack": 1}
    assert vmove.mismatches(env.conn, ["law:A"], env.vec._table) == {"target_node_pack": 1}


def test_wm05_targets_only_change_is_not_caught_by_triggers(env):
    """대조: 트리거는 logical_targets만 바뀐 상태를 막지 못한다. 그래서 확정 직전 검증이 필요하다."""
    law_with_history(env, "law:A")
    with shared_write_unit(env.sql) as conn:
        conn.execute("UPDATE logical_targets SET pack_id = ? WHERE logical_id = 'law:A'", (OTHER,))
    assert env.violations().get("target_node_pack") == 1
    assert vmove.mismatches(env.conn, ["law:A"], env.vec._table)
    with shared_write_unit(env.sql) as conn:
        conn.execute("UPDATE logical_targets SET pack_id = ? WHERE logical_id = 'law:A'", (PACK,))


def test_wm05_pre_commit_check_rolls_back_the_batch(env, no_backup, monkeypatch):
    law_with_history(env, "law:A")
    plan = mover(env).plan(PACK, OTHER, node_ids=["law:A"])
    before, counts, gens = composition(env), env.counts(), (gen(env, PACK), gen(env, OTHER))
    original = vmove.bump_member_gen

    def revert_targets(conn, packs):
        # 결함 주입: 구성 행은 원장대로 옮겨졌는데 logical_targets만 원래 팩으로 돌아간다.
        conn.execute("UPDATE logical_targets SET pack_id = ? WHERE logical_id = 'law:A'", (PACK,))
        original(conn, packs)

    monkeypatch.setattr(vmove, "bump_member_gen", revert_targets)
    with pytest.raises(MoveConflictError, match="version_move_pack_mismatch"):
        apply(env, plan)
    assert composition(env) == before and env.counts() == counts
    assert (gen(env, PACK), gen(env, OTHER)) == gens


# --- W-M06 -------------------------------------------------------------------------------------


def _reads(env):
    first_seq = 1
    return (env.call(mode="history", limit=1000),
            env.call(mode="as_of", limit=1000),
            env.call(mode="as_of", limit=1000, known_seq=first_seq, epoch=env.scalar("SELECT epoch FROM record_clock")))


def test_wm06_resume_and_reverse(env, no_backup):
    law_with_history(env, "law:A")
    law_with_history(env, "law:C")
    env.seed_node("n1")
    before, reads, vec_before = composition(env), _reads(env), vectors(env)
    plan = mover(env).plan(PACK, OTHER, node_ids=["law:A", "law:C", "n1"], batch_rows=1)
    assert len(plan["batches"]) == 3

    def stop(index):
        if index == 0:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt) as info:
        apply(env, plan, after_batch=stop)
    assert env.violations() == {}
    gens = gen(env, PACK), gen(env, OTHER)
    first_moved = sum(target_pack(env, t) == OTHER for t in ("law:A", "law:C"))
    receipt = failed_manifest(info)
    resumed = replay(env, receipt)
    assert resumed["verified"] and resumed["done"] > 0
    assert all(v == (OTHER, OTHER) if k[0] == "vector" else v == OTHER for k, v in composition(env).items())
    # 재개는 끝난 배치와 일반 노드만 옮긴 배치에서 구성 세대를 바꾸지 않는다.
    assert gen(env, PACK) - gens[0] == 2 - first_moved
    reversed_result = replay(env, receipt, reverse=True)
    assert reversed_result["verified"] and reversed_result["logical_targets"] == 2
    assert composition(env) == before and vectors(env) == vec_before
    assert _reads(env) == reads
    assert env.violations() == {}


# --- W-M07 -------------------------------------------------------------------------------------


def _rewrite_versions_ddl(env, old, new):
    env.close()
    conn = sqlite3.connect(env.path)
    try:
        conn.execute("PRAGMA writable_schema = ON")
        cur = conn.execute("UPDATE sqlite_master SET sql = replace(sql, ?, ?) WHERE type = 'table' "
                           "AND name = 'versions'", (old, new))
        assert cur.rowcount == 1
        conn.commit()
    finally:
        conn.close()
    env.open()


@pytest.mark.parametrize("old,new", [
    ("ON UPDATE CASCADE", "ON UPDATE CASCADE ON DELETE CASCADE"),
    ("REFERENCES result_units(logical_id, jurisdiction)",
     "REFERENCES result_units(logical_id, jurisdiction) ON UPDATE CASCADE"),
])
def test_wm07_other_cascade_on_versions_blocks_writes(env, old, new):
    law_with_history(env, "law:A")
    keys = [tuple(r) for r in env.conn.execute("PRAGMA foreign_key_list(versions)")]
    allowed = [k for k in keys if k[2] == "logical_targets"]
    assert vschema.is_allowed_cascade("versions", allowed)
    _rewrite_versions_ddl(env, old, new)
    try:
        with pytest.raises(Exception, match="partially installed|foreign key action"):
            env.seed_node("after-change")
        with pytest.raises(Exception, match="partially installed|foreign key action"):
            env.record(batch(law_item("law:Z", "rev1")))
    finally:
        _rewrite_versions_ddl(env, new, old)
    env.seed_node("after-restore")


# --- W-M08 -------------------------------------------------------------------------------------


def _range(env, locator):
    from opencrab.mcp import tools

    env.monkeypatch.setattr(tools, "_get_context", env.context)
    with principal_scope(env.principal):
        return tools.dispatch_tool("ontology_get_source_range",
                                   {"source_locator": locator, "offset_bytes": 0, "length_bytes": 3})


def test_wm08_old_locator_is_not_found(env, no_backup):
    law_with_history(env, "law:A")
    rows = env.call(mode="as_of", limit=1000)["items"]
    locator = next(r["body_locator"] for r in rows if r.get("body_locator"))
    assert "error" not in _range(env, locator)
    result = apply(env, mover(env).plan(PACK, OTHER, node_ids=["law:A"]))
    assert result["locators_invalidated"] and "source_not_found" in result["locator_notice"]
    assert _range(env, locator) == {"error": "source_not_found"}
    fresh = next(r["body_locator"] for r in env.call(mode="as_of", limit=1000)["items"] if r.get("body_locator"))
    assert fresh["pack_id"] == OTHER and "error" not in _range(env, fresh)


# --- Q-T10 이동 사례(#840 인계), I-T22 ------------------------------------------------------------


def _three(env):
    for lid in ("law:C:1", "law:C:2", "law:C:3"):
        env.record(batch(law_item(lid, "a")))
    env.record(batch(law_item("law:O:1", "a"), pack=OTHER))
    create_pack(env.sql, env.user_id, THIRD)
    for lid in ("law:T:1", "law:T:2"):
        env.record(batch(law_item(lid, "a"), pack=THIRD))


def _stale(env, first):
    return env.call(cursor=first["next_cursor"], limit=1)


def _move(env, ids, source=PACK, target=OTHER):
    return apply(env, mover(env).plan(source, target, node_ids=ids))


@pytest.mark.parametrize("column", ["member_gen", "MEMBER_GEN"])
@pytest.mark.parametrize("direction", ["out", "in", "revert"])
def test_qt10_move_invalidates_the_cursor(env, no_backup, direction, column):
    """대문자로 선언한 열(#866)도 같은 열이다. 이동 계획, 세대 증가, 커서 무효화가 같다."""
    _three(env)
    if column != "member_gen":
        gen_column = vschema.MEMBER_GEN_COLUMN
        _rewrite_packs(env, gen_column, gen_column.replace("member_gen", column))
        assert env.scalar("SELECT name FROM pragma_table_info('packs') WHERE name = 'member_gen' COLLATE NOCASE") \
            == column
    walked = [OTHER] if direction == "in" else [PACK]
    first = env.call(mode="as_of", limit=1, pack_ids=walked)
    gens = gen(env, PACK), gen(env, OTHER)
    result = _move(env, ["law:C:3"])
    if direction == "revert":
        replay(env, result, reverse=True)
    assert _stale(env, first) == {"error": "cursor_stale", "detail": "pack_changed"}
    steps = 2 if direction == "revert" else 1
    assert (gen(env, PACK), gen(env, OTHER)) == (gens[0] + steps, gens[1] + steps)
    reference = unit_ids(env.call(mode="as_of", limit=1000, pack_ids=walked)["items"])
    fresh, _ = env.walk(1, mode="as_of", pack_ids=walked)
    assert unit_ids(fresh) == reference
    expected_units = {"out": ["law:C:1", "law:C:2"], "in": ["law:C:3", "law:O:1"],
                      "revert": ["law:C:1", "law:C:2", "law:C:3"]}[direction]
    assert reference == expected_units


def test_qt10_unrelated_pack_walk_continues(env, no_backup):
    _three(env)
    reference = env.call(mode="as_of", limit=1000, pack_ids=[THIRD])
    first = env.call(mode="as_of", limit=1, pack_ids=[THIRD])
    _move(env, ["law:C:3"])
    pages = [first]
    while pages[-1]["next_cursor"]:
        pages.append(env.call(cursor=pages[-1]["next_cursor"], limit=1))
        assert "error" not in pages[-1], pages[-1]
    assert [r for p in pages for r in p["items"]] == reference["items"]


# --- I-T18: 멈춘 이동 -----------------------------------------------------------------------------


def _two_plain_then_register(env, register_on):
    """일반 노드 n1, n2를 옮기다가 첫 배치 뒤 ``register_on``에 판본을 등록한다."""
    env.seed_node("n1")
    env.seed_node("n2")
    before = composition(env)
    plan = mover(env).plan(PACK, OTHER, node_ids=["n1", "n2"], batch_rows=1)

    def register(index):
        if index == 0:
            env.record(batch(law_item(register_on, "rev1", body="registered mid-move"),
                             pack=PACK if register_on == "n2" else OTHER))

    with pytest.raises(MoveConflictError, match="version_move_partial_selection") as info:
        apply(env, plan, after_batch=register)
    return before, failed_manifest(info)


def _node_pack(env, nid):
    return json.loads(env.scalar("SELECT properties FROM graph_nodes WHERE node_id = ?", (nid,)))["pack_id"]


def test_it18_remaining_node_registered_reverse_restores_done_batch(env, no_backup):
    _before, receipt = _two_plain_then_register(env, "n2")
    assert _node_pack(env, "n1") == OTHER
    snapshot = env.counts()
    with pytest.raises(MoveConflictError, match="version_move_partial_selection"):
        replay(env, receipt)
    assert env.counts() == snapshot and _node_pack(env, "n1") == OTHER
    assert replay(env, receipt, reverse=True)["verified"]
    assert _node_pack(env, "n1") == PACK and _node_pack(env, "n2") == PACK and target_pack(env, "n2") == PACK


def test_it18_remaining_node_registered_new_plan(env, no_backup):
    _two_plain_then_register(env, "n2")
    result = apply(env, mover(env).plan(PACK, OTHER, node_ids=["n2"]))
    assert result["verified"] and result["logical_targets"] == 1
    assert _node_pack(env, "n1") == OTHER and target_pack(env, "n2") == OTHER


def test_it18_done_node_registered_blocks_reverse_then_new_plan(env, no_backup):
    # n1은 첫 배치에서 OTHER로 옮겨졌고, 그 뒤 OTHER에서 판본이 등록된다.
    env.seed_node("n1")
    env.seed_node("n2")
    plan = mover(env).plan(PACK, OTHER, node_ids=["n1", "n2"], batch_rows=1)
    first = plan["ids"][0]

    def register(index):
        if index == 0:
            env.record(batch(law_item(first, "rev1", body="registered after its batch"), pack=OTHER))

    result = apply(env, plan, after_batch=register)
    assert result["verified"] and target_pack(env, first) == OTHER
    snapshot = env.counts()
    with pytest.raises(MoveConflictError, match="version_move_partial_selection"):
        replay(env, result, reverse=True)
    assert env.counts() == snapshot
    back = apply(env, mover(env).plan(OTHER, PACK, node_ids=[first]))
    assert back["verified"] and target_pack(env, first) == PACK


def test_it18_interrupted_move_reverse(env, no_backup):
    law_with_history(env, "law:A")
    law_with_history(env, "law:C")
    before = composition(env)
    plan = mover(env).plan(PACK, OTHER, node_ids=["law:A", "law:C"], batch_rows=1)

    def stop(index):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt) as info:
        apply(env, plan, after_batch=stop)
    assert composition(env) != before
    assert replay(env, failed_manifest(info), reverse=True)["verified"]
    assert composition(env) == before


def _tables(conn):
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in vschema.TABLES}  # noqa: S608


def test_it18_restoring_the_move_backup_returns_the_pre_move_state(env, monkeypatch, tmp_path):
    """#811 10절 4번. 이동 실행은 첫 쓰기 전에 백업을 만든다. 그 백업으로 되돌리면 판본 표와 구성 행이 이동 전과 같다.

    실제 세트 생성과 복원 도구는 ``tests/test_single_backup.py``와 ``tests/test_single_restore.py``가 본다. 여기서는
    이동이 백업을 부른 시점의 파일을 SQLite 백업 API로 떠 두고, 멈춘 이동 뒤 그 사본으로 파일을 바꾼다.
    복원 뒤 ``epoch`` 갱신은 #845(V1)의 몫이다.
    """
    law_with_history(env, "law:A")
    law_with_history(env, "law:C")
    before, tables = composition(env), _tables(env.conn)
    copy = tmp_path / "taken.db"

    def take(*_a, **_k):
        target = sqlite3.connect(copy)
        try:
            env.conn.backup(target)
        finally:
            target.close()
        return SimpleNamespace(counts=lambda: {}, set_dir=tmp_path / "backup")

    monkeypatch.setattr("opencrab.pack.move.backup_single_root", take)
    plan = mover(env).plan(PACK, OTHER, node_ids=["law:A", "law:C"], batch_rows=1)

    def stop(index):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        apply(env, plan, after_batch=stop)
    assert composition(env) != before
    env.close()
    for suffix in ("-wal", "-shm"):
        Path(str(env.path) + suffix).unlink(missing_ok=True)
    Path(env.path).write_bytes(copy.read_bytes())
    env.open()
    assert composition(env) == before and _tables(env.conn) == tables


def test_it18_version_one_manifest_is_refused(env, no_backup, tmp_path):
    env.seed_node("n1")
    plan = mover(env).plan(PACK, OTHER, node_ids=["n1"])
    plan["version"] = 1
    del plan["versions"]
    path = tmp_path / "old.json"
    path.write_bytes(json.dumps(_encode(plan)).encode())
    receipt = hashlib.sha256(path.read_bytes()).hexdigest()
    for reverse in (False, True):
        with pytest.raises(MoveConflictError, match="manifest_format"):
            mover(env).resume(path, manifest_sha256=receipt, backup_to=tmp_path / "backup", reverse=reverse)
    assert _node_pack(env, "n1") == PACK


def test_it18_cli_refuses_resume_with_reverse(env, tmp_path):
    from click.testing import CliRunner

    from opencrab.cli import main

    result = CliRunner().invoke(main, ["packs", "move-nodes", "--resume", "--reverse", "--manifest",
                                       str(tmp_path / "m.json"), "--manifest-sha256", "0" * 64,
                                       "--backup-to", str(tmp_path)])
    assert result.exit_code == 2 and "재개와 역방향" in result.output


# --- I-T15(회귀): 단일 SQLite fork ------------------------------------------------------------------


def test_it15_single_sqlite_fork_after_u4(env):
    """I-T15의 U4 뒤 기대(#811 9절): 판본 팩은 판본 인식 복사, 일반 팩은 성공. 재시작 전후가 같다."""
    from opencrab.auth import principal_scope
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.pack.fork import fork_pack

    law_with_history(env, "law:A")
    env.seed_node("plain", pack=OTHER, props={"title": "plain"})
    current = env.scalar("SELECT count(*) FROM versions v JOIN version_states s ON s.version_id = v.version_id "
                         "AND s.recorded_to_seq IS NULL WHERE v.pack_id = ?", (PACK,))
    for _ in range(2):
        builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
        with principal_scope(env.principal):
            versioned = fork_pack(env.sql, env.graph, env.docs, env.vec, None, builder,
                                  principal=env.principal, src_pack_id=PACK)
            plain = fork_pack(env.sql, env.graph, env.docs, env.vec, None, builder,
                              principal=env.principal, src_pack_id=OTHER)
        assert versioned["status"] == "ok" and versioned["copied"]["versions"] == current, versioned
        assert env.scalar("SELECT count(*) FROM versions WHERE pack_id = ?", (versioned["pack_id"],)) == current
        assert plain["status"] == "ok" and "versions" not in plain["copied"], plain
        assert env.scalar("SELECT count(*) FROM graph_nodes WHERE node_id LIKE 'plain~%' AND "
                          "json_extract(properties, '$.pack_id') = ?", (plain["pack_id"],)) == 1
        for pack in (versioned["pack_id"], plain["pack_id"]):
            assert env.scalar("SELECT status FROM packs WHERE pack_id = ?", (pack,)) == "ready"
        assert env.violations() == {}
        env.reopen()


# --- 원장 형식과 형제 경로 ---------------------------------------------------------------------------


def test_manifest_target_id_bytes_is_not_read_as_binary(env, no_backup):
    """논리 대상 id가 ``bytes``여도 원장의 재개와 역방향이 동작한다.

    원장 디코더는 키가 ``bytes`` 하나인 객체를 바이트 값으로 읽는다. 원장은 사용자 id를 객체 키로 쓰지 않는다.
    """
    env.record(batch(law_item("bytes", "rev1", body="bytes body")))
    env.seed_node("aaa")
    before = composition(env)
    plan = mover(env).plan(PACK, OTHER, node_ids=["aaa", "bytes"], batch_rows=1)
    assert [t for t, _ in plan["versions"]["contents"]] == ["bytes"]

    def stop(index):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt) as info:
        apply(env, plan, after_batch=stop)
    resumed = replay(env, failed_manifest(info))
    assert resumed["verified"] and target_pack(env, "bytes") == OTHER and _node_pack(env, "aaa") == OTHER
    back = replay(env, resumed, reverse=True)
    assert back["verified"] and composition(env) == before and _node_pack(env, "aaa") == PACK


@pytest.mark.parametrize("shape", ["object", "bad_pair", "unknown_revision", "duplicate_target"])
def test_manifest_versions_shape_is_checked(env, no_backup, tmp_path, shape):
    law_with_history(env, "law:A")
    plan = mover(env).plan(PACK, OTHER, node_ids=["law:A"])
    pairs = plan["versions"]["contents"]
    if shape == "object":
        plan["versions"]["contents"] = {t: cs for t, cs in pairs}
    elif shape == "bad_pair":
        plan["versions"]["contents"] = [[pairs[0][0]]]
    elif shape == "unknown_revision":
        plan["versions"]["contents"] = [[pairs[0][0], [*pairs[0][1], "vrev:absent"]]]
    else:
        plan["versions"]["contents"] = [pairs[0], pairs[0]]
    path = tmp_path / "shape.json"
    path.write_bytes(json.dumps(_encode(plan)).encode())
    receipt = hashlib.sha256(path.read_bytes()).hexdigest()
    before = composition(env)
    with pytest.raises(MoveConflictError, match="manifest_format"):
        mover(env).resume(path, manifest_sha256=receipt, backup_to=tmp_path / "backup")
    assert composition(env) == before


def test_evidence_only_link_keeps_both_targets_in_one_batch(env, no_backup):
    """근거 연결만 있는 두 논리 대상은 ``batch_rows=1``에서도 한 배치에 든다."""
    law_with_history(env, "law:A")
    cite(env, "law:B", "law:A")
    plan = mover(env).plan(PACK, OTHER, node_ids=["law:A", "law:B"], batch_rows=1)
    assert len(plan["batches"]) == 1
    result = apply(env, plan)
    assert result["verified"] and target_pack(env, "law:A") == target_pack(env, "law:B") == OTHER


def test_neighbors_reaching_a_revision_take_the_whole_bundle(env, no_backup):
    """이웃 확장이 개정본 노드에 닿으면 그 논리 대상 묶음 전체를 더한다."""
    law_with_history(env, "law:A")
    env.record(batch(law_item("law:B", "rev1", body="law:B body", edges=[{"relation": "cites", "to_id": "law:A"}])))
    with pytest.raises(MoveConflictError, match="crossing_edge"):
        mover(env).plan(PACK, OTHER, node_ids=["law:A"])
    plan = mover(env).plan(PACK, OTHER, node_ids=["law:A"], with_neighbors=True)
    assert "law:B" in plan["ids"] and plan["logical_targets"] == 2
    result = apply(env, plan)
    assert result["verified"] and target_pack(env, "law:A") == target_pack(env, "law:B") == OTHER


def test_missing_member_gen_refuses_then_install_adds_it(env, no_backup):
    """``member_gen``이 없는 옛 설치(#843 전 설치, #845의 설치 명령이 먼저 만든 파일).

    판본 객체는 다 있으므로 ``schema_state``는 INSTALLED다. ``member_gen``은 판본 객체가 아니라 ``packs``의
    열이다. 판본 쓰기와 읽기는 이 열 없이 동작한다. 판본 행 이동만 ``version_move_unsupported``로 거부한다.
    설치를 다시 부르면 INSTALLED 조기 반환 앞에서 열을 더하고 기존 행을 바꾸지 않는다.
    """
    law_with_history(env, "law:A")
    planned = mover(env).plan(PACK, OTHER, node_ids=["law:A"])
    with shared_write_unit(env.sql) as conn:
        conn.execute("ALTER TABLE packs DROP COLUMN member_gen")
    assert not vschema.has_member_gen(env.conn)
    assert vschema.schema_state(env.conn) == vschema.VersionSchemaState.INSTALLED
    env.record(batch(law_item("law:B", "rev1", body="written without member_gen")))
    assert target_pack(env, "law:B") == PACK
    with pytest.raises(MoveConflictError, match="version_move_unsupported"):
        mover(env).plan(PACK, OTHER, node_ids=["law:A"])
    # 열이 있을 때 만든 원장도 배치 검사에서 같은 이름으로 멈춘다(원시 SQLite 오류가 아니다).
    before = composition(env)
    with pytest.raises(MoveConflictError, match="version_move_unsupported"):
        apply(env, planned)
    assert composition(env) == before
    counts = env.counts()
    env.install()
    assert vschema.has_member_gen(env.conn) and env.counts() == counts
    assert vschema.schema_state(env.conn) == vschema.VersionSchemaState.INSTALLED
    assert (gen(env, PACK), gen(env, OTHER)) == (0, 0)
    assert mover(env).plan(PACK, OTHER, node_ids=["law:A"])["logical_targets"] == 1


def _rewrite_packs(env, old, new):
    env.close()
    conn = sqlite3.connect(env.path)
    try:
        conn.execute("PRAGMA writable_schema = ON")
        cur = conn.execute("UPDATE sqlite_master SET sql = replace(sql, ?, ?) WHERE type = 'table' "
                           "AND name = 'packs'", (old, new))
        assert cur.rowcount == 1
        conn.commit()
    finally:
        conn.close()
    env.open()


@pytest.mark.parametrize("change", ["none", "dropped", "extra", "gen_type", "gen_default", "gen_upper"])
def test_packs_layout_accepts_only_the_member_gen_shapes(env, change):
    """쓰기 배치 대조는 ``member_gen``이 없거나 정의대로 있는 ``packs``만 받는다."""
    gen_column = vschema.MEMBER_GEN_COLUMN
    if change == "dropped":
        with shared_write_unit(env.sql) as conn:
            conn.execute("ALTER TABLE packs DROP COLUMN member_gen")
    elif change == "extra":
        with shared_write_unit(env.sql) as conn:
            conn.execute("ALTER TABLE packs ADD COLUMN extra TEXT")
    elif change == "gen_type":
        _rewrite_packs(env, gen_column, gen_column.replace("INTEGER", "TEXT"))
    elif change == "gen_default":
        _rewrite_packs(env, gen_column, "member_gen INTEGER")
    elif change == "gen_upper":
        _rewrite_packs(env, gen_column, gen_column.replace("member_gen", "MEMBER_GEN"))

    def layout():
        with env.shared.unit_of_work():
            env.shared.require_write_layout(node_indexes=True, docs=env.docs, graph=env.graph, vec=env.vec)

    if change in ("none", "dropped", "gen_upper"):
        layout()
    else:
        with pytest.raises(Exception, match="unsupported single SQLite object: packs"):
            layout()


# --- W-M09 fork 계보(#870)와 검증 질의(#869) ---------------------------------------------------------


LINEAGE = "version_move_fork_lineage_conflict"


@pytest.fixture
def raw_env(tmp_path, monkeypatch):
    """위반 상태를 일부러 만드는 시험의 환경. 끝의 검증 질의 0 단언이 없다."""
    e = ReadEnv(tmp_path / "store", monkeypatch)
    e.tmp = tmp_path
    yield e
    e.shutdown()


def fork_of(env, pack):
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.pack.fork import fork_pack

    builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
    with principal_scope(env.principal):
        out = fork_pack(env.sql, env.graph, env.docs, env.vec, None, builder,
                        principal=env.principal, src_pack_id=pack)
    assert out["status"] == "ok", out
    return out["pack_id"]


def copy_of(env, origin, pack):
    return env.scalar("SELECT logical_id FROM logical_targets WHERE pack_id = ? AND forked_from_id = ?",
                      (pack, origin))


def test_wm09_origin_into_its_copy_pack_is_refused(env, no_backup):
    law_with_history(env, "law:A")
    fork = fork_of(env, PACK)
    assert copy_of(env, "law:A", fork) is not None
    before = composition(env)
    with pytest.raises(MoveConflictError, match=LINEAGE):
        mover(env).plan(PACK, fork, node_ids=["law:A"])
    # 조건 선택이 원본을 골라도 같다.
    with pytest.raises(MoveConflictError, match=LINEAGE):
        mover(env).plan(PACK, fork, where=[("title", "law:A")])
    assert composition(env) == before
    # 대조군: 사본이 없는 팩으로는 옮긴다.
    result = apply(env, mover(env).plan(PACK, OTHER, node_ids=["law:A"]))
    assert result["verified"] and target_pack(env, "law:A") == OTHER


def test_wm09_neighbor_expansion_reaching_the_origin_is_refused(env, no_backup):
    """이웃 확장이 원본을 끌어오면 확장이 끝난 묶음으로 판정한다."""
    law_with_history(env, "law:A")
    fork = fork_of(env, PACK)
    env.record(batch(law_item("law:B", "rev1", body="law:B body", edges=[{"relation": "cites", "to_id": "law:A"}])))
    before = composition(env)
    with pytest.raises(MoveConflictError, match="crossing_edge"):
        mover(env).plan(PACK, fork, node_ids=["law:B"])
    with pytest.raises(MoveConflictError, match=LINEAGE):
        mover(env).plan(PACK, fork, node_ids=["law:B"], with_neighbors=True)
    assert composition(env) == before


def test_wm09_copy_into_its_origin_pack_is_refused(env, no_backup):
    law_with_history(env, "law:A")
    fork = fork_of(env, PACK)
    copy = copy_of(env, "law:A", fork)
    before = composition(env)
    with pytest.raises(MoveConflictError, match=LINEAGE):
        mover(env).plan(fork, PACK, node_ids=[copy])
    assert composition(env) == before and target_pack(env, copy) == fork


def test_wm09_refork_lineage_refuses_the_origin_and_accepts_a_sibling_copy(env, no_backup):
    """A에서 F, F에서 G로 fork한다. G 사본의 ``forked_from_id``도 원본 id다."""
    law_with_history(env, "law:A")
    first = fork_of(env, PACK)
    second = fork_of(env, first)
    with pytest.raises(MoveConflictError, match=LINEAGE):
        mover(env).plan(PACK, second, node_ids=["law:A"])
    copy = copy_of(env, "law:A", first)
    # 같은 원자료의 사본 둘은 id가 달라 재입력 거부의 기준(원본 id)과 겹치지 않는다.
    result = apply(env, mover(env).plan(first, second, node_ids=[copy]))
    assert result["verified"] and target_pack(env, copy) == second
    assert env.scalar("SELECT count(*) FROM logical_targets WHERE pack_id = ? AND forked_from_id = 'law:A'",
                      (second,)) == 2


def test_wm09_copy_arriving_after_the_plan_stops_the_batch(env, no_backup):
    law_with_history(env, "law:A")
    fork = fork_of(env, PACK)
    plan = mover(env).plan(PACK, OTHER, node_ids=["law:A"])
    # 계획 뒤 다른 이동이 사본을 도착 팩에 들인다. 그때 도착 팩에는 원본이 없으므로 받는다.
    assert apply(env, mover(env).plan(fork, OTHER, node_ids=[copy_of(env, "law:A", fork)]))["verified"]
    before = composition(env)
    with pytest.raises(MoveConflictError, match=LINEAGE):
        apply(env, plan)
    assert composition(env) == before and target_pack(env, "law:A") == PACK


def test_wm09_reverse_into_a_pack_that_received_the_copy_stops(env, no_backup):
    law_with_history(env, "law:A")
    fork = fork_of(env, PACK)
    result = apply(env, mover(env).plan(PACK, OTHER, node_ids=["law:A"]))
    # 원본이 떠난 팩에 사본을 들인다. 역방향은 그 팩으로 원본을 되돌리려 한다.
    assert apply(env, mover(env).plan(fork, PACK, node_ids=[copy_of(env, "law:A", fork)]))["verified"]
    before = composition(env)
    with pytest.raises(MoveConflictError, match=LINEAGE):
        replay(env, result, reverse=True)
    assert composition(env) == before and target_pack(env, "law:A") == OTHER


def test_wm09_resume_into_a_pack_that_received_the_copy_stops(env, no_backup):
    law_with_history(env, "law:A")
    law_with_history(env, "law:C")
    fork = fork_of(env, PACK)
    plan = mover(env).plan(PACK, OTHER, node_ids=["law:A", "law:C"], batch_rows=1)
    assert len(plan["batches"]) == 2

    def stop(index):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt) as info:
        apply(env, plan, after_batch=stop)
    remaining = [t for t in ("law:A", "law:C") if target_pack(env, t) == PACK]
    assert len(remaining) == 1
    assert apply(env, mover(env).plan(fork, OTHER, node_ids=[copy_of(env, remaining[0], fork)]))["verified"]
    before = composition(env)
    with pytest.raises(MoveConflictError, match=LINEAGE):
        replay(env, failed_manifest(info))
    assert composition(env) == before and target_pack(env, remaining[0]) == PACK


def _origin_forced_into_copy_pack(env, monkeypatch):
    """검사를 끈 이동으로 #870의 상태를 만든다. 원본과 그 사본이 fork 팩에 함께 있다."""
    law_with_history(env, "law:A")
    fork = fork_of(env, PACK)
    with monkeypatch.context() as m:
        # raising=False: 검사가 없는 코드에서도 같은 상태를 만들어 검증 질의 단언이 실패하게 한다.
        m.setattr(vmove, "require_no_fork_lineage", lambda *a, **k: None, raising=False)
        assert apply(env, mover(env).plan(PACK, fork, node_ids=["law:A"]))["verified"]
    return fork, copy_of(env, "law:A", fork)


def test_verify_counts_an_origin_and_its_copy_in_one_pack(raw_env, no_backup, monkeypatch):
    from opencrab.versions.errors import VersionWriteError

    fork, _copy = _origin_forced_into_copy_pack(raw_env, monkeypatch)
    assert raw_env.violations() == {"fork_copy_with_origin": 1}
    # 이 상태에서 원본 대상은 자기 팩에서 새 판본을 받지 못한다(#870 재현 5번).
    with pytest.raises(VersionWriteError, match="fork_copy_reingest_forbidden"):
        raw_env.record(batch(law_item("law:A", "rev3", body="law:A third", valid_from="2027-01-01"), pack=fork))


def test_wm09_existing_violation_refuses_the_pair_and_accepts_other_moves(raw_env, no_backup, monkeypatch):
    fork, copy = _origin_forced_into_copy_pack(raw_env, monkeypatch)
    raw_env.record(batch(law_item("law:B", "rev1", body="law:B body")))
    before = composition(raw_env)
    # 원본과 사본을 함께 옮기면 도착 팩에 같은 쌍이 생기므로 거부한다.
    with pytest.raises(MoveConflictError, match=LINEAGE):
        mover(raw_env).plan(fork, OTHER, node_ids=["law:A", copy])
    assert composition(raw_env) == before
    # 기존 위반과 무관한 대상은 그 팩으로 옮긴다.
    assert apply(raw_env, mover(raw_env).plan(PACK, fork, node_ids=["law:B"]))["verified"]
    assert target_pack(raw_env, "law:B") == fork
    # 사본을 꺼내는 복구 이동은 받는다. 그 뒤 위반이 없다.
    assert apply(raw_env, mover(raw_env).plan(fork, OTHER, node_ids=[copy]))["verified"]
    assert raw_env.violations() == {}


def _wrong_predecessor(monkeypatch, version_id):
    """쓰기 함수의 검사 뒤 상태 행의 선행 판본만 바꾼다. 검증 질의가 잡아야 할 결함 주입이다."""
    from opencrab.versions import write as vwrite

    original = vwrite._state_row

    def state_row(item, *args, **kwargs):
        row, attrs = original(item, *args, **kwargs)
        row["predecessor_version_id"] = version_id
        return row, attrs

    monkeypatch.setattr(vwrite, "_state_row", state_row)


def test_verify_counts_a_cross_pack_predecessor_in_a_past_state(raw_env, monkeypatch):
    first = raw_env.record(batch(law_item("law:A", "rev1", body="law:A body")))
    with monkeypatch.context() as m:
        _wrong_predecessor(m, first["items"][0]["version_id"])
        out = raw_env.record(batch(law_item("law:B", "rev1", body="law:B body"), pack=OTHER))
    assert raw_env.violations() == {"predecessor_pack": 1, "predecessor_target": 1}
    # 정정으로 그 상태를 닫아도 닫힌 기록 상태의 참조를 센다.
    vid = out["items"][0]["version_id"]
    raw_env.record(batch(law_item("law:B", "rev1", body="law:B corrected", expected=expected(raw_env, vid)),
                         pack=OTHER))
    assert raw_env.scalar("SELECT count(*) FROM version_states WHERE version_id = ? AND recorded_to_seq IS NULL "
                          "AND predecessor_version_id IS NULL", (vid,)) == 1
    assert raw_env.violations() == {"predecessor_pack": 1, "predecessor_target": 1}


def test_verify_counts_a_same_pack_predecessor_of_another_target(raw_env, monkeypatch):
    first = raw_env.record(batch(law_item("law:A", "rev1", body="law:A body", valid_to="2026-07-01")))
    # 대조군: 같은 논리 대상의 정상 선행 판본은 위반이 아니다.
    raw_env.record(batch(law_item("law:A", "rev2", body="law:A second", valid_from="2026-07-01",
                                  predecessor={"jurisdiction": "KR", "source_key": "src-a", "version_key": "rev1"})))
    assert raw_env.scalar("SELECT count(*) FROM version_states WHERE predecessor_version_id = ?",
                          (first["items"][0]["version_id"],)) == 1
    assert raw_env.violations() == {}
    with monkeypatch.context() as m:
        _wrong_predecessor(m, first["items"][0]["version_id"])
        raw_env.record(batch(law_item("law:B", "rev1", body="law:B body")))
    assert raw_env.violations() == {"predecessor_target": 1}
