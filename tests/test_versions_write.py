"""판본 쓰기 함수의 계약 시험(#839, #808 계약 13.1절 W-T01~W-T07b, W-T11~W-T15, W-T22).

실제 저장소 클래스 위에서 ``record_versions``를 부른다. 합성 자료만 쓴다. 각 사례 뒤에 #807 모델
16.2절의 검증 질의가 모두 0인지 본다(픽스처 정리 단계).
"""

from __future__ import annotations

import threading
import time

import pytest

from opencrab.versions import write as vwrite
from opencrab.versions.errors import VersionWriteError
from tests._version_env import OTHER, PACK, VersionEnv, batch, event_item, law_item


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = VersionEnv(tmp_path / "store", monkeypatch)
    yield e
    assert e.violations() == {}
    e.close()


def _err(env, b) -> VersionWriteError:
    before = env.counts()
    with pytest.raises(VersionWriteError) as info:
        env.record(b)
    assert env.counts() == before
    return info.value


def _rec(env, *items, **kw):
    return env.record(batch(*items, **kw))


def _expected(env, version_id):
    state = env.conn.execute(
        "SELECT recorded_from_seq FROM version_states WHERE version_id = ? AND recorded_to_seq IS NULL",
        (version_id,)).fetchone()
    return {"epoch": env.scalar("SELECT epoch FROM record_clock"), "recorded_from_seq": state[0]}


def _states(env, version_id):
    return env.conn.execute(
        "SELECT recorded_from_seq, recorded_to_seq, valid_from_us, valid_to_us, content_id, event_us "
        "FROM version_states WHERE version_id = ? ORDER BY recorded_from_seq", (version_id,)).fetchall()


def _at(env, version_id, b):
    """순번 경계 ``b``에서 고른 상태(#807 모델 5.3절)."""
    return env.conn.execute(
        "SELECT valid_from_us, valid_to_us, event_us, content_id FROM version_states WHERE version_id = ? "
        "AND recorded_from_seq <= ? AND (recorded_to_seq IS NULL OR recorded_to_seq > ?)",
        (version_id, b, b)).fetchall()


A = {"version_key": "rev1", "valid_from": "2026-01-01", "valid_to": "2026-07-01"}
B = {"version_key": "rev2", "valid_from": "2026-07-01"}


def test_record_writes_version_rows(env):
    out = _rec(env, law_item(chunks=["c1", "c2"]))
    assert out["seq"] == 1 and out["items"][0]["result"] == "recorded"
    assert out["recorded_at"].endswith("Z") and out["epoch"] == env.scalar("SELECT epoch FROM record_clock")
    vid, cid = out["items"][0]["version_id"], out["items"][0]["content_id"]
    assert vid.startswith("ver:") and cid.startswith("vrev:")
    assert env.scalar("SELECT count(*) FROM content_sources WHERE content_id = ?", (cid,)) == 3
    assert env.scalar("SELECT pack_id FROM logical_targets") == PACK
    assert env.conn.execute("SELECT recorded_by, channel FROM record_tx WHERE seq = 1").fetchone()[:] == (
        env.user_id, "loader")
    # W-T18: 판본 구성 행에는 팩 이름 태그 source가 없다.
    for (meta,) in env.conn.execute("SELECT metadata FROM doc_sources WHERE source_id LIKE 'vrev:%'"):
        assert '"source"' not in meta and f'"pack_id": "{PACK}"' in meta.replace('":"', '": "')


def test_wt01_retry_of_two_versions_is_unchanged(env):
    first = _rec(env, law_item(**A))
    second = _rec(env, law_item(**B))
    assert (first["seq"], second["seq"]) == (1, 2)
    before = env.counts()
    retry_b = _rec(env, law_item(**B))
    retry_a = _rec(env, law_item(**A))
    assert [retry_b["seq"], retry_a["seq"]] == [None, None]
    assert retry_b["recorded_at"] is None
    assert [i["result"] for i in retry_b["items"] + retry_a["items"]] == ["unchanged", "unchanged"]
    assert env.counts() == before
    assert env.scalar("SELECT count(*) FROM version_states WHERE recorded_to_seq IS NULL") == 2


def test_wt02_lost_response_retry_and_rejected_item_rolls_back_batch(env):
    _rec(env, law_item(**A))
    before = env.counts()
    assert _rec(env, law_item(**A))["items"][0]["result"] == "unchanged"
    assert env.counts() == before
    # (나) 같은 묶음의 B 항목이 판정에서 거부되면 C도 쓰지 않는다.
    c = law_item("law:L:art4", "rev1")
    bad = law_item(**B, expected={"epoch": "x", "recorded_from_seq": 1})
    err = _err(env, batch(c, bad))
    assert (err.error, err.item) == ("version_state_conflict", 1)
    # 쓰기 뒤의 거부(중첩)도 묶음 전체를 되돌린다.
    overlap = law_item(version_key="rev9", valid_from="2026-03-01")
    err = _err(env, batch(c, overlap))
    assert err.error == "version_period_overlap"


def test_wt03_e03_correction_of_two_versions_in_one_batch(env):
    a = _rec(env, law_item(**A))["items"][0]["version_id"]
    b = _rec(env, law_item(**B))["items"][0]["version_id"]
    out = _rec(env,
               law_item(**{**A, "valid_to": "2026-08-01"}, expected=_expected(env, a)),
               law_item(**{**B, "valid_from": "2026-08-01"}, expected=_expected(env, b)))
    assert out["seq"] == 3 and {i["result"] for i in out["items"]} == {"corrected"}
    assert [s[1] for s in _states(env, a)] == [3, None]
    assert [s[1] for s in _states(env, b)] == [3, None]
    old_a, new_a = _at(env, a, 2)[0], _at(env, a, 3)[0]
    assert old_a[1] < new_a[1] and old_a[0] == new_a[0]
    vrow = env.conn.execute("SELECT first_recorded_seq FROM versions WHERE version_id = ?", (a,)).fetchone()
    assert vrow[0] == 1


def test_wt04_e02_retroactive_first_record_is_recorded(env):
    out = _rec(env, law_item(valid_from="2020-01-01"))
    vid = out["items"][0]["version_id"]
    assert out["items"][0]["result"] == "recorded"
    assert [s[:2] for s in _states(env, vid)] == [(1, None)]


def test_wt05_same_digest_rearrival_is_unchanged(env):
    item = law_item(expected="absent")
    vid = _rec(env, item)["items"][0]["version_id"]
    before = env.counts()
    assert _rec(env, item)["items"][0]["result"] == "unchanged"
    assert _rec(env, law_item())["items"][0]["result"] == "unchanged"
    old = _expected(env, vid)
    _rec(env, law_item(body="corrected text", expected=old))
    after = env.counts()
    assert after["record_tx"] == before["record_tx"] + 1
    assert _rec(env, law_item(body="corrected text", expected=old))["items"][0]["result"] == "unchanged"
    assert env.counts() == after


def test_wt05a_different_digest_rearrival_is_refused(env):
    vid = _rec(env, law_item())["items"][0]["version_id"]
    old = _expected(env, vid)
    _rec(env, law_item(body="second", expected=old))
    assert _err(env, batch(law_item())).error == "version_precondition_required"
    assert _err(env, batch(law_item(expected="absent"))).error == "version_state_conflict"
    err = _err(env, batch(law_item(body="third", expected=old)))
    assert err.error == "version_state_conflict"
    assert err.payload()["state"]["recorded_from_seq"] == 2
    assert _states(env, vid)[-1][1] is None and len(_states(env, vid)) == 2


def test_wt05b_retract_retry_restore(env):
    vid = _rec(env, law_item())["items"][0]["version_id"]
    exp = _expected(env, vid)
    retract = law_item(op="retract", expected=exp)
    out = _rec(env, retract)
    assert out["items"][0]["result"] == "retracted" and out["seq"] == 2
    before = env.counts()
    assert _rec(env, retract)["items"][0]["result"] == "unchanged"
    assert _err(env, batch(law_item())).error == "version_precondition_required"
    assert env.counts() == before
    assert env.scalar("SELECT count(*) FROM version_states WHERE version_id = ? AND recorded_to_seq IS NULL",
                      (vid,)) == 0
    epoch = env.scalar("SELECT epoch FROM record_clock")
    restored = _rec(env, law_item(expected={"epoch": epoch, "retracted_seq": 2}))
    assert restored["items"][0]["result"] == "recorded"
    assert [s[:2] for s in _states(env, vid)] == [(1, 2), (3, None)]


def test_wt05e_epoch_change_refuses_old_expected_and_mixed_batch(env):
    vid = _rec(env, law_item())["items"][0]["version_id"]
    gone = _rec(env, law_item("law:L:art5"))["items"][0]["version_id"]
    old_epoch = env.scalar("SELECT epoch FROM record_clock")
    _rec(env, law_item("law:L:art5", op="retract", expected=_expected(env, gone)))
    with env.shared.unit_of_work() as conn:
        conn.execute("UPDATE record_clock SET epoch = 'restored-line' WHERE id = 1")
    same = law_item(expected={"epoch": old_epoch, "recorded_from_seq": 1})
    assert _err(env, batch(same)).error == "version_state_conflict"
    retracted = law_item("law:L:art5", expected={"epoch": old_epoch, "retracted_seq": 3})
    assert _err(env, batch(retracted)).error == "version_state_conflict"
    err = _err(env, batch(law_item("law:L:new"), same))
    assert (err.error, err.item) == ("version_state_conflict", 1)
    assert env.scalar("SELECT count(*) FROM logical_targets WHERE logical_id = 'law:L:new'") == 0
    assert vid


@pytest.mark.parametrize("dry_run", [False, True])
def test_wt05f_duplicate_version_key_in_batch(env, dry_run):
    vid = _rec(env, law_item())["items"][0]["version_id"]
    exp = _expected(env, vid)
    pairs = [
        (law_item(body="x", expected=exp), law_item(op="retract", expected=exp)),
        (law_item(body="x", expected=exp), law_item(body="y", expected=exp)),
        (law_item(body="z"), law_item(body="z")),
    ]
    for one, two in pairs:
        for items in ((one, two), (two, one)):
            err = _err(env, batch(*items, dry_run=dry_run))
            assert err.error == "version_duplicate_in_batch"


def test_wt05d_retract_table(env):
    vid = _rec(env, law_item())["items"][0]["version_id"]
    epoch = env.scalar("SELECT epoch FROM record_clock")
    assert _err(env, batch(law_item("law:L:none", op="retract"))).error == "version_precondition_required"
    assert _err(env, batch(law_item("law:L:none", op="retract",
                                    expected={"epoch": epoch, "recorded_from_seq": 1}))).error == "version_state_conflict"
    assert _err(env, batch(law_item(op="retract"))).error == "version_precondition_required"
    assert _err(env, batch(law_item(op="retract", expected="absent"))).error == "version_state_conflict"
    assert _err(env, batch(law_item(op="retract", expected={"epoch": epoch, "retracted_seq": 1}))).error == (
        "version_state_conflict")
    assert _err(env, batch(law_item(op="retract", expected={"epoch": "other", "recorded_from_seq": 1}))).error == (
        "version_state_conflict")
    _rec(env, law_item(body="v2", expected=_expected(env, vid)))
    # 정정으로 닫힌 옛 순번의 철회.
    assert _err(env, batch(law_item(op="retract", expected={"epoch": epoch, "recorded_from_seq": 1}))).error == (
        "version_state_conflict")
    _rec(env, law_item(op="retract", expected=_expected(env, vid)))
    for exp in ("absent", {"epoch": epoch, "retracted_seq": 3}, {"epoch": epoch, "recorded_from_seq": 1}):
        assert _err(env, batch(law_item(op="retract", expected=exp))).error == "version_state_conflict"
    assert _rec(env, law_item(op="retract", expected={"epoch": epoch, "recorded_from_seq": 2}))["items"][0][
        "result"] == "unchanged"


def test_wt05c_expected_fields(env):
    vid = _rec(env, law_item())["items"][0]["version_id"]
    out = _rec(env, law_item(body="v2", expected=_expected(env, vid)))
    assert out["items"][0]["result"] == "corrected"
    bad = law_item(body="v3", expected=_expected(env, vid))
    bad["epoch"] = "x"
    assert _err(env, batch(bad)).error == "recorded_time_not_client_settable"
    exp = {**_expected(env, vid), "recorded_to_seq": 9}
    assert _err(env, batch(law_item(body="v3", expected=exp))).error == "recorded_time_not_client_settable"


def _race(env, first, second, monkeypatch):
    """첫 작성자가 확정 직전에 멈춘 동안 둘째 작성자가 쓰기를 시작한다(W-T06)."""
    started, results = threading.Event(), {}

    def hook(_conn):
        if threading.current_thread().name == "w1":
            started.wait(5)
            time.sleep(0.3)

    monkeypatch.setattr(vwrite, "_before_commit_hook", hook)

    def run(name, b):
        try:
            results[name] = env.record(b)["items"][0]["result"]
        except VersionWriteError as exc:
            results[name] = exc.error

    t1 = threading.Thread(target=run, args=("w1", first), name="w1")
    t1.start()
    time.sleep(0.2)
    t2 = threading.Thread(target=lambda: (started.set(), run("w2", second)), name="w2")
    t2.start()
    t1.join(10)
    t2.join(10)
    return results


def test_wt06_concurrent_corrections_with_different_content(env, monkeypatch):
    vid = _rec(env, law_item())["items"][0]["version_id"]
    exp = _expected(env, vid)
    results = _race(env, batch(law_item(body="w1", expected=exp)), batch(law_item(body="w2", expected=exp)),
                    monkeypatch)
    assert results == {"w1": "corrected", "w2": "version_state_conflict"}


def test_wt06b_concurrent_corrections_with_same_content(env, monkeypatch):
    vid = _rec(env, law_item())["items"][0]["version_id"]
    exp = _expected(env, vid)
    same = batch(law_item(body="same", expected=exp))
    results = _race(env, same, same, monkeypatch)
    assert results == {"w1": "corrected", "w2": "unchanged"}
    assert len(_states(env, vid)) == 2


def test_wt07_e12_events(env):
    e1 = _rec(env, event_item("e1", event_at="2026-03-01T10:00:00Z"))["items"][0]["version_id"]
    _rec(env, event_item("e2", event_at="2026-03-01T11:00:00Z"))
    _rec(env, event_item("e0", event_at="2026-03-01T09:00:00Z"))
    before = {r[0]: r[1:] for r in env.conn.execute(
        "SELECT version_id, recorded_from_seq, content_id FROM version_states WHERE version_id <> ?", (e1,))}
    out = _rec(env, event_item("e1", body="edited", event_at="2026-03-01T10:00:00Z", expected=_expected(env, e1)))
    assert out["items"][0]["result"] == "corrected"
    _rec(env, event_item("e3"))
    assert env.scalar("SELECT count(*) FROM logical_targets WHERE axis_kind = 'event'") == 4
    assert len(_states(env, e1)) == 2
    assert env.scalar("SELECT count(*) FROM content_revisions WHERE version_id = ?", (e1,)) == 2
    after = {r[0]: r[1:] for r in env.conn.execute(
        "SELECT version_id, recorded_from_seq, content_id FROM version_states WHERE version_id <> ?", (e1,))}
    assert {k: after[k] for k in before} == before
    assert all(t.startswith("evt:") for (t,) in env.conn.execute("SELECT logical_id FROM logical_targets"))


def test_wt07b_event_time_correction_and_forbidden_fields(env):
    _rec(env, event_item("e0", event_at="2026-03-01T09:00:00Z"))
    e2 = _rec(env, event_item("e2", event_at="2026-03-01T11:00:00Z"))["items"][0]["version_id"]
    out = _rec(env, event_item("e2", event_at="2026-03-01T08:00:00Z", expected=_expected(env, e2)))
    seq = out["seq"]
    old, new = _at(env, e2, seq - 1)[0][2], _at(env, e2, seq)[0][2]
    assert new < old
    assert env.scalar("SELECT first_recorded_seq FROM versions WHERE version_id = ?", (e2,)) == 2
    for field_ in ("parallel_key", "version_key", "jurisdiction"):
        item = event_item("e5")
        item["version"][field_] = "x"
        assert _err(env, batch(item)).error == "event_version_fields_forbidden"
    item = event_item("e5")
    del item["target"]["event_key"]
    assert _err(env, batch(item)).error == "event_key_required"


def test_wt11_failures_leave_no_rows(env, monkeypatch):
    _rec(env, law_item(**A))
    # 중첩 거부: 쓰기 뒤에 난다.
    assert _err(env, batch(law_item("law:L:x"), law_item(version_key="r3", valid_from="2026-02-01"))).error == (
        "version_period_overlap")

    # 보호 트리거 거부: 확정 직전 주입 지점에서 보호 행을 바꾼다.
    def protect(conn):
        conn.execute("UPDATE record_tx SET recorded_by = 'x' WHERE seq = 1")

    monkeypatch.setattr(vwrite, "_before_commit_hook", protect)
    assert _err(env, batch(law_item("law:L:y"))).error == "version_history_immutable"
    monkeypatch.setattr(vwrite, "_before_commit_hook", None)

    def boom(_texts):
        raise RuntimeError("embedding service down")

    monkeypatch.setattr(env.vec, "prepare_upsert_vectors", boom)
    before = env.counts()
    with pytest.raises(RuntimeError, match="embedding"):
        env.record(batch(law_item("law:L:z")))
    assert env.counts() == before


@pytest.mark.parametrize("target", ["source_fts", "node_bm25"])
def test_wt11b_index_failure_rolls_back_batch(env, monkeypatch, target):
    from opencrab.stores import _node_bm25_sqlite as nbm
    from opencrab.stores import _source_fts_sqlite as sfts

    def fail(*_a, **_k):
        raise RuntimeError("index write failed")

    if target == "source_fts":
        monkeypatch.setattr(sfts, "insert_protected", fail)
    else:
        monkeypatch.setattr(nbm, "reindex_key", fail)
    before = env.counts()
    with pytest.raises(Exception):  # noqa: B017 -- 색인 오류 형태는 저장소가 정한다.
        env.record(batch(law_item(body="findable zebra text")))
    assert env.counts() == before
    monkeypatch.undo()
    out = _rec(env, law_item(body="findable zebra text"))
    cid = out["items"][0]["content_id"]
    hits = env.docs.keyword_search("zebra", pack_ids=[PACK])
    assert cid in {h["source_id"] for h in hits}
    node_hits = env.docs.node_bm25_search("Document", pack_ids=[PACK], limit=50)
    assert node_hits is not None
    assert env.scalar("SELECT count(*) FROM doc_nodes_bm25_pending") == 0
    assert env.scalar("SELECT count(*) FROM doc_nodes_bm25_docs WHERE node_id = ?", (cid,)) == 1


def test_wt12_overlap_unit(env):
    _rec(env, law_item(**A))
    assert _err(env, batch(law_item(version_key="r2", valid_from="2026-06-01"))).error == "version_period_overlap"
    assert _rec(env, law_item(version_key="r2", valid_from="2026-06-01", source_key="src-b"))["seq"]
    assert _rec(env, law_item(version_key="r2", valid_from="2026-06-01", parallel_key={"region": "x"}))["seq"]
    # 경계가 맞닿으면 중첩이 아니다.
    assert _rec(env, law_item(**B))["items"][0]["result"] == "recorded"


def _boundary_row(env, out):
    return env.conn.execute(
        "SELECT valid_from_kind, valid_from_us, valid_from_precision, valid_from_original, valid_to_us, "
        "valid_to_original, attrs, core_from_us FROM version_states WHERE version_id = ?",
        (out["items"][0]["version_id"],)).fetchone()


@pytest.mark.parametrize(("value", "precision"), [
    ("2026", "year"), ("2026-03", "month"), ("2026-03-05", "day"), ("2026-03-05T10:00Z", "minute"),
    ("2026-03-05T10:00:30+09:00", "second"), ("2026-03-05T10:00:30.123456-05:00", "microsecond"),
])
def test_wt13_value_forms(env, value, precision):
    row = _boundary_row(env, _rec(env, law_item(valid_from=value)))
    assert (row[0], row[2], row[3]) == ("value", precision, value)


@pytest.mark.parametrize(("value", "error"), [
    ("T10:00", "invalid_time_value"), ("2026-W10", "invalid_time_value"), ("2026-064", "invalid_time_value"),
    ("2026-03-05T24:00Z", "invalid_time_value"), ("2026-03-05T10:00:60Z", "invalid_time_value"),
    ("2026-03-05T10:00:00.1234567Z", "invalid_time_value"), ("2026-07-01T00:00:00", "time_zone_required"),
    ("2026-13", "invalid_time_value"),
])
def test_wt13_value_errors(env, value, error):
    assert _err(env, batch(law_item(valid_from=value))).error == error


def test_wt13_zones_and_dst(env):
    src = {"src-a": {"time_zone": "America/New_York"}}
    assert _err(env, batch(law_item(valid_from="2026-11-01T01:30"), sources=src)).error == "time_zone_ambiguous"
    assert _err(env, batch(law_item(valid_from="2026-03-08T02:30"), sources=src)).error == "time_nonexistent"
    assert _err(env, batch(law_item(), sources={"src-a": {"time_zone": "Mars/Base"}})).error == "invalid_time_zone"
    ok = _rec(env, law_item(valid_from="2026-03-08T12:00"), sources=src)
    row = _boundary_row(env, ok)
    assert '"name":"America/New_York"' in row[6] and '"source_declaration"' in row[6]
    ok2 = _rec(env, law_item("law:L:o", valid_from="2026-11-01T01:30-04:00"), sources=src)
    assert '"kind":"value"' in _boundary_row(env, ok2)[6]
    day = _boundary_row(env, _rec(env, law_item("law:L:d", valid_from="2026-01-01")))
    assert '"result_unit"' in day[6] and '"Asia/Seoul"' in day[6]


def test_wt13_inclusive_end_and_periods(env):
    out = _rec(env, law_item(valid_from="2026-01-01",
                             valid_to={"kind": "value", "value": "2026-06-30", "inclusive": True}))
    row = _boundary_row(env, out)
    exclusive = _boundary_row(env, _rec(env, law_item("law:L:e", valid_from="2026-01-01", valid_to="2026-07-01")))
    assert row[4] == exclusive[4] and row[5] == "2026-06-30" and '"valid_to_inclusive":true' in row[6]
    cases = [
        (law_item("law:L:q", valid_from="2026-07-01",
                  valid_to={"kind": "value", "value": "2026-06-30", "inclusive": True}), "invalid_period_empty"),
        (law_item("law:L:q", valid_from="2026-07-01", valid_to="2026-06-01"), "invalid_period_reversed"),
        (law_item("law:L:q", valid_from="2026-07-01", valid_to="2026-07-01"), "invalid_period_empty"),
        (law_item("law:L:q", valid_from=None), "time_boundary_required"),
        (law_item("law:L:q", valid_from={"kind": "value", "value": "2026-01-01", "inclusive": True}),
         "inclusive_end_requires_date"),
        (law_item("law:L:q", valid_to={"kind": "value", "value": "2026-08-01T10:00Z", "inclusive": True}),
         "inclusive_end_requires_date"),
        (law_item("law:L:q", valid_to={"kind": "unknown", "inclusive": True}), "inclusive_end_requires_date"),
        (law_item("law:L:q", valid_from={"kind": "uncertain", "lo": "2026-04-01", "hi": "2026-03-01"}),
         "invalid_time_value"),
        (law_item("law:L:q", time_extra={"end_kind": "repealed"}), "end_kind_requires_end"),
        (law_item("law:L:q", valid_to="2026-09-01", time_extra={"end_kind": "repealed"}), "end_evidence_required"),
        (law_item("law:L:q", time_extra={"time_origin": {}}), "time_boundary_required"),
        (law_item("law:L:q", time_extra={"time_origin": {"valid_from": {"kind": "source_text"}}}),
         "time_evidence_required"),
        (law_item("law:L:q", time_extra={"time_origin": {"valid_from": {"kind": "guess"}}}), "invalid_request"),
    ]
    for item, error in cases:
        assert _err(env, batch(item)).error == error, error


def test_wt13_uncertain_start_without_core_is_accepted(env):
    out = _rec(env, law_item(valid_from={"kind": "uncertain", "lo": "2026-03-01", "hi": "2026-04-01"},
                             valid_to="2026-03-15"))
    row = _boundary_row(env, out)
    assert row[0] == "uncertain" and row[7] is None


def test_wt13_result_unit_time_zone(env):
    item = law_item()
    del item["version"]["jurisdiction_time_zone"]
    assert _err(env, batch(item)).error == "time_zone_required"
    _rec(env, law_item())
    later = law_item(version_key="r2", valid_from="2026-09-01")
    later["version"]["jurisdiction_time_zone"] = "Europe/Paris"
    assert _err(env, batch(later)).error == "result_unit_time_zone_conflict"
    del later["version"]["jurisdiction_time_zone"]
    assert _rec(env, law_item(**A, logical_id="law:L:z"))["seq"]


def test_wt13_never_effective(env):
    item = law_item(valid_from=None, time_extra={"never_effective": True, "time_origin": {}})
    del item["time"]["valid_to"]
    assert _err(env, batch(item)).error == "end_evidence_required"
    item["source_dates"] = {"decided": "2026-02-01"}
    item["evidence"] = [{"purpose": "end", "ordinal": 0}]
    out = _rec(env, item)
    row = env.conn.execute("SELECT never_effective, end_kind, valid_from_kind, core_from_us FROM version_states "
                           "WHERE version_id = ?", (out["items"][0]["version_id"],)).fetchone()
    assert tuple(row) == (1, "never_effective", None, None)


def test_wt14_promulgation_date_only(env):
    item = law_item(valid_from={"kind": "unknown"}, source_dates={"promulgated": "2026-02-01"})
    out = _rec(env, item)
    row = _boundary_row(env, out)
    assert row[0] == "unknown" and row[1] is None and '"promulgated":"2026-02-01"' in row[6]


@pytest.mark.parametrize("where", ["batch", "item", "content", "target", "evidence"])
def test_wt15_recorded_keys_are_refused(env, where):
    b = batch(law_item())
    for key in ("recorded_at", "seq", "known_at", "recorded_by", "recorded_us"):
        bb = batch(law_item())
        {"batch": bb, "item": bb["items"][0], "content": bb["items"][0]["content"]["properties"],
         "target": bb["items"][0]["target"], "evidence": bb["items"][0]["time"]}[where][key] = 1
        assert _err(env, bb).error == "recorded_time_not_client_settable"
    assert b


def test_wt22_basis_kind_stored_and_in_digest(env):
    vid = _rec(env, law_item(time_extra={"basis_kind": "law_default_unchecked"}))["items"][0]["version_id"]
    assert env.scalar("SELECT basis_kind FROM version_states WHERE version_id = ?", (vid,)) == "law_default_unchecked"
    assert _err(env, batch(law_item(time_extra={"basis_kind": "law_default_checked"}))).error == (
        "version_precondition_required")
    out = _rec(env, law_item(time_extra={"basis_kind": "law_default_checked"}, expected=_expected(env, vid)))
    assert out["items"][0]["result"] == "corrected"
    assert _err(env, batch(law_item("law:L:b", time_extra={"basis_kind": "guessed"}))).error == "invalid_time_value"


def test_content_reference_time_only_correction(env):
    out = _rec(env, law_item(chunks=["a", "b"]))
    vid, cid = out["items"][0]["version_id"], out["items"][0]["content_id"]
    before = env.counts()
    item = law_item(valid_from="2026-02-01", expected=_expected(env, vid))
    item["content"] = {"content_id": cid}
    assert _rec(env, item)["items"][0]["result"] == "corrected"
    after = env.counts()
    assert after["doc_sources"] == before["doc_sources"] and after["vectors"] == before["vectors"]
    assert after["version_states"] == before["version_states"] + 1
    other = law_item("law:L:other")
    other["content"] = {"content_id": cid}
    assert _err(env, batch(other)).error == "version_reference_invalid"
    item["content"] = {"content_id": cid, "body": "x"}
    assert _err(env, batch(item)).error == "invalid_request"


def test_reverting_content_reuses_revision(env):
    vid = _rec(env, law_item(body="one"))["items"][0]["version_id"]
    first = env.scalar("SELECT content_id FROM version_states WHERE version_id = ?", (vid,))
    _rec(env, law_item(body="two", expected=_expected(env, vid)))
    out = _rec(env, law_item(body="one", expected=_expected(env, vid)))
    assert out["items"][0]["content_id"] == first
    assert env.scalar("SELECT count(*) FROM content_revisions WHERE version_id = ?", (vid,)) == 2


def test_edges_evidence_and_predecessor(env):
    env.seed_node("law:L")
    a = law_item(**A, edges=[{"relation": "cites", "to_id": "law:L", "properties": {"n": 1}}])
    a_out = _rec(env, a)["items"][0]
    b = law_item(**B, predecessor={"jurisdiction": "KR", "source_key": "src-a", "version_key": "rev1"},
                 evidence=[{"purpose": "valid_from", "source_id": a_out["content_id"], "offset_bytes": 0,
                            "length_bytes": 4}],
                 time_extra={"time_origin": {"valid_from": {"kind": "source_text"}}})
    out = _rec(env, b)["items"][0]
    row = env.conn.execute("SELECT predecessor_version_id FROM version_states WHERE version_id = ?",
                           (out["version_id"],)).fetchone()
    assert row[0] == a_out["version_id"]
    assert env.scalar("SELECT count(*) FROM state_evidence WHERE version_id = ?", (out["version_id"],)) == 1
    bad_pred = law_item("law:L:w", predecessor={"jurisdiction": "KR", "source_key": "src-a", "version_key": "nope"})
    assert _err(env, batch(bad_pred)).error == "version_reference_invalid"
    far = law_item("law:L:w", evidence=[{"purpose": "basis", "source_id": a_out["content_id"], "offset_bytes": 0,
                                         "length_bytes": 999}])
    assert _err(env, batch(far)).error == "version_reference_invalid"
    plain = law_item("law:L:w", evidence=[{"purpose": "basis", "source_id": "law:L"}])
    assert _err(env, batch(plain)).error == "version_reference_invalid"
    env.seed_node("foreign", pack=OTHER)
    cross = law_item("law:L:w", edges=[{"relation": "cites", "to_id": "foreign"}])
    assert _err(env, batch(cross)).error == "version_edge_endpoint_mismatch"
    missing = law_item("law:L:w", edges=[{"relation": "cites", "to_id": "nowhere"}])
    assert _err(env, batch(missing)).error == "version_edge_endpoint_mismatch"


def test_cross_item_evidence_in_one_batch(env):
    first = law_item("law:L:1", chunks=["c"])
    out = _rec(env, first)
    second_cid = out["items"][0]["content_id"]
    item = law_item("law:L:2", evidence=[{"purpose": "condition", "source_id": second_cid + "#1"}])
    assert _rec(env, item)["items"][0]["result"] == "recorded"


def test_target_rules(env):
    env.seed_node("doc:plain")
    out = _rec(env, law_item("doc:plain"))
    assert out["items"][0]["result"] == "recorded"
    assert env.scalar("SELECT pack_id FROM logical_targets WHERE logical_id = 'doc:plain'") == PACK
    mismatch = law_item("doc:plain", version_key="r2", valid_from="2027-01-01")
    mismatch["target"]["node_type"] = "Project"
    assert _err(env, batch(mismatch)).error == "logical_target_mismatch"
    env.seed_node("doc:foreign", pack=OTHER)
    assert _err(env, batch(law_item("doc:foreign"))).error == "version_owner_mismatch"
    assert _err(env, batch(law_item("vrev:abc"))).error == "reserved_id"
    assert _err(env, batch(law_item("x" * 244))).error == "version_identifier_too_long"
    assert _err(env, batch(law_item(jurisdiction="J" * 65))).error == "version_identifier_too_long"
    assert _err(env, batch(law_item(version_key="k" * 257))).error == "version_identifier_too_long"
    assert _err(env, batch(law_item(parallel_key={"k": "v" * 1100}))).error == "version_identifier_too_long"
    assert _err(env, batch(law_item(version_key=""))).error == "version_key_required"
    bad_id = law_item()
    bad_id["version"]["version_id"] = "ver:" + "0" * 32
    assert _err(env, batch(bad_id)).error == "version_identity_conflict"
    bad_cid = law_item()
    bad_cid["content"]["content_id"] = "vrev:" + "0" * 32
    assert _err(env, batch(bad_cid)).error == "version_identity_conflict"


def test_other_pack_cannot_write_into_versioned_target(env):
    _rec(env, law_item())
    err = _err(env, batch(law_item(version_key="r2", valid_from="2027-01-01"), pack=OTHER))
    assert err.error == "version_owner_mismatch"


def test_dry_run_reports_without_writing(env):
    vid = _rec(env, law_item())["items"][0]["version_id"]
    before = env.counts()
    out = env.record(batch(law_item(), law_item("law:L:new"), law_item("law:L:3", op="retract"), dry_run=True))
    assert env.counts() == before
    assert [i["result"] for i in out["items"]] == ["unchanged", "recorded", "version_precondition_required"]
    assert out["items"][0]["state"]["recorded_from_seq"] == 1 and out["items"][0]["version_id"] == vid
    assert out["items"][1]["state"] == {"kind": "absent"}


def test_unavailable_without_install_or_shared_unit(tmp_path, monkeypatch):
    env = VersionEnv(tmp_path / "store", monkeypatch, install=False)
    try:
        assert _err(env, batch(law_item())).error == "version_write_unavailable"
    finally:
        env.close()


def test_foreign_keys_off_is_unavailable(env):
    env.conn.execute("PRAGMA foreign_keys = OFF")
    try:
        assert _err(env, batch(law_item())).error == "version_write_unavailable"
    finally:
        env.conn.execute("PRAGMA foreign_keys = ON")


def test_pack_ownership_contract(env):
    from opencrab.pack.ownership import PackNotFoundError

    with pytest.raises(PackNotFoundError):
        env.record(batch(law_item(), pack="no-such-pack"))
