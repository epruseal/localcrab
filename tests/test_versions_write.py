"""판본 쓰기 함수의 계약 시험(#839, #808 계약 13.1절 W-T01~W-T07b, W-T11~W-T15, W-T22).

실제 저장소 클래스 위에서 ``record_versions``를 부른다. 합성 자료만 쓴다. 각 사례 뒤에 #807 모델
16.2절의 검증 질의가 모두 0인지 본다(픽스처 정리 단계).

#848(18절 U2): 각 사례를 직접 호출과 네 입구(MCP, REST, CLI, 적재기)로 다시 돌린다
(``tests/_version_entry.py``). 경합 사례의 상대 작성자는 직접 호출이다.
"""

from __future__ import annotations

import threading

import pytest

from opencrab.stores._single_file import PackWriteRejectedError
from opencrab.stores.sql_store import shared_write_unit
from opencrab.versions import write as vwrite
from opencrab.versions.errors import VersionWriteError
from tests._version_entry import MASKING_ENTRIES, generate_entry_tests
from tests._version_env import OTHER, PACK, VersionEnv, batch, event_item, law_item

pytest_generate_tests = generate_entry_tests

@pytest.fixture
def env(tmp_path, monkeypatch, entry):
    e = VersionEnv(tmp_path / "store", monkeypatch, entry=entry)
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
        env.user_id, env.channel)
    # W-T18: 판본 구성 행에는 팩 이름 태그 source가 없다.
    for (meta,) in env.conn.execute("SELECT metadata FROM doc_sources WHERE source_id LIKE 'vrev:%'"):
        assert '"source"' not in meta and f'"pack_id": "{PACK}"' in meta.replace('":"', '": "')
    # 판본 쓰기가 만든 논리 대상과 개정본의 그래프 노드와 노드 문서에도 source가 없다.
    ids = ("law:L:art3", cid)
    for table in ("graph_nodes", "doc_nodes"):
        rows = env.conn.execute(f"SELECT properties FROM {table} WHERE node_id IN (?, ?)", ids).fetchall()  # noqa: S608
        assert len(rows) == 2 and all('"source"' not in r[0] for r in rows), table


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


def _us(text: str) -> int:
    from opencrab.versions.timevalue import parse, resolve

    return resolve(parse(text), source_zone=None, unit_zone="Asia/Seoul").us


def _selected(env, b: int, point: str) -> list[str]:
    """순번 경계 ``b``의 상태 가운데 확정 구간이 ``point``를 담는 판본(#806 E-03 시점 조회의 저장 행 대조)."""
    p = _us(point)
    return [r[0] for r in env.conn.execute(
        "SELECT version_id FROM version_states WHERE recorded_from_seq <= ? "
        "AND (recorded_to_seq IS NULL OR recorded_to_seq > ?) AND core_from_us <= ? AND ? < core_to_us",
        (b, b, p, p))]


def _history(env, b: int | None) -> list[tuple]:
    """전체 이력. ``b``가 있으면 그 경계까지 확정된 상태이고 경계 뒤의 종료는 무한(None)으로 가린다."""
    rows = env.conn.execute("SELECT version_id, recorded_from_seq, recorded_to_seq, core_from_us, core_to_us "
                            "FROM version_states ORDER BY version_id, recorded_from_seq").fetchall()
    out = []
    for vid, start, end, cf, ct in rows:
        if b is not None and start > b:
            continue
        out.append((vid, start, None if (b is not None and end is not None and end > b) else end, cf, ct))
    return out


def test_wt03_e03_correction_of_two_versions_in_one_batch(env):
    # t1(순번 1): A [2026-01-01, 2026-07-01), B [2026-07-01, 무한). t2(순번 2): 경계를 2026-08-01로 함께 옮긴다.
    first = _rec(env, law_item(**A), law_item(**B))
    a, b = (i["version_id"] for i in first["items"])
    assert first["seq"] == 1
    out = _rec(env,
               law_item(**{**A, "valid_to": "2026-08-01"}, expected=_expected(env, a)),
               law_item(**{**B, "valid_from": "2026-08-01"}, expected=_expected(env, b)))
    assert out["seq"] == 2 and [i["result"] for i in out["items"]] == ["corrected", "corrected"]
    # 시점 조회: t1 경계는 B, t2 경계와 생략(현재)은 A다.
    assert _selected(env, 1, "2026-07-15") == [b]
    assert _selected(env, 2, "2026-07-15") == [a]
    # 전체 이력(생략): 네 항목. 정정 전 상태의 기록 기간은 [1, 2)다.
    full = _history(env, None)
    assert len(full) == 4
    assert sorted((r[0], r[1], r[2]) for r in full) == sorted([(a, 1, 2), (a, 2, None), (b, 1, 2), (b, 2, None)])
    assert {(r[0], r[3], r[4]) for r in full if r[1] == 2} == {
        (a, _us("2026-01-01"), _us("2026-08-01")), (b, _us("2026-08-01"), 2 ** 63 - 1)}
    # 전체 이력(t1 경계): 정정 전 상태 두 항목이고 종료는 무한으로 보인다.
    assert sorted(_history(env, 1)) == sorted([
        (a, 1, None, _us("2026-01-01"), _us("2026-07-01")), (b, 1, None, _us("2026-07-01"), 2 ** 63 - 1)])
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
    # 미등록 칸의 나머지 둘.
    assert _err(env, batch(law_item("law:L:none", op="retract", expected="absent"))).error == "version_state_conflict"
    assert _err(env, batch(law_item("law:L:none", op="retract",
                                    expected={"epoch": epoch, "retracted_seq": 1}))).error == "version_state_conflict"
    # 현재 칸에서 순번이 다른 기대.
    assert _err(env, batch(law_item(op="retract", expected={"epoch": epoch, "recorded_from_seq": 9}))).error == (
        "version_state_conflict")
    _rec(env, law_item(body="v2", expected=_expected(env, vid)))
    # 정정으로 닫힌 옛 순번의 철회.
    assert _err(env, batch(law_item(op="retract", expected={"epoch": epoch, "recorded_from_seq": 1}))).error == (
        "version_state_conflict")
    _rec(env, law_item(op="retract", expected=_expected(env, vid)))
    for exp in ("absent", {"epoch": epoch, "retracted_seq": 3}, {"epoch": epoch, "recorded_from_seq": 1},
                {"epoch": "other", "recorded_from_seq": 2}):
        assert _err(env, batch(law_item(op="retract", expected=exp))).error == "version_state_conflict"
    # 철회 칸에서 기대 없음.
    assert _err(env, batch(law_item(op="retract"))).error == "version_precondition_required"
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
    """첫 작성자가 확정 직전에 멈춘 동안 둘째 작성자가 쓰기를 시작한다(W-T06).

    첫 작성자는 직접 호출이고 둘째 작성자가 시험 대상 입구다. REST는 요청을 다른 스레드에서 처리하므로
    멈춤 고리는 직접 호출의 스레드 객체로 고른다.
    """
    from contextlib import contextmanager

    from opencrab import locking

    holding, contended = threading.Event(), threading.Event()
    results = {}
    path = str(env.path.parent.resolve() / "write.lock")
    file_lock = locking.file_lock

    def hook(_conn):
        if threading.current_thread() is t1:
            assert path in locking._held.locks
            holding.set()
            assert contended.wait(10)

    @contextmanager
    def observe(filename, data_dir=None, **kwargs):
        # REST의 요청 스레드도 잡는다. 첫 확정 전에 같은 잠금의 대기 만료를 확인한다.
        if filename == "write.lock" and holding.is_set() and not contended.is_set():
            assert locking._lock_path(filename, data_dir) == path
            with pytest.raises(TimeoutError, match="in-process file lock"):
                with file_lock(filename, data_dir, timeout=0.05):
                    pytest.fail("첫 작성자의 확정 전에 둘째 작성자가 잠금을 얻었다")
            contended.set()
        with file_lock(filename, data_dir, **kwargs):
            yield

    monkeypatch.setattr(vwrite, "_before_commit_hook", hook)
    monkeypatch.setattr(locking, "file_lock", observe)

    def run(name, b):
        try:
            results[name] = (env.direct if name == "w1" else env.record)(b)["items"][0]["result"]
        except VersionWriteError as exc:
            results[name] = exc.error

    t1 = threading.Thread(target=run, args=("w1", first))
    t1.start()
    try:
        assert holding.wait(10)
        run("w2", second)
    finally:
        t1.join(15)
    assert not t1.is_alive() and contended.is_set()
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
    builds = env.loader_rows()
    # 중첩 거부: 쓰기 뒤에 난다.
    assert _err(env, batch(law_item("law:L:x"), law_item(version_key="r3", valid_from="2026-02-01"))).error == (
        "version_period_overlap")

    # 보호 트리거 거부: 확정 직전 주입 지점에서 보호 행을 바꾼다.
    def protect(conn):
        conn.execute("UPDATE record_tx SET recorded_by = 'x' WHERE seq = 1")

    monkeypatch.setattr(vwrite, "_before_commit_hook", protect)
    assert _err(env, batch(law_item("law:L:y"))).error == "version_history_immutable"
    monkeypatch.setattr(vwrite, "_before_commit_hook", None)
    assert env.loader_rows() == builds

    def boom(_texts):
        raise RuntimeError("embedding service down")

    monkeypatch.setattr(env.vec, "prepare_upsert_vectors", boom)
    before = env.counts()
    # 응답이 원문을 싣지 않는 입구는 형 이름만 낸다(관측 규칙).
    with pytest.raises(RuntimeError, match="RuntimeError" if env.entry in MASKING_ENTRIES else "embedding"):
        env.record(batch(law_item("law:L:z")))
    assert env.counts() == before and env.loader_rows() == builds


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
    before = env.counts(), env.loader_rows()
    with pytest.raises(Exception):  # noqa: B017 -- 색인 오류 형태는 저장소가 정한다.
        env.record(batch(law_item(body="findable zebra text")))
    assert (env.counts(), env.loader_rows()) == before
    monkeypatch.undo()
    # 개정본 노드 문서의 속성(제목)에 검색어를 둔다. 노드 BM25는 노드 문서를 색인한다.
    out = _rec(env, law_item("law:okapi", body="findable zebra text"))
    cid = out["items"][0]["content_id"]
    hits = env.docs.keyword_search("zebra", pack_ids=[PACK])
    assert cid in {h["source_id"] for h in hits}
    node_hits = env.docs.node_bm25_search("okapi", pack_ids=[PACK], limit=50)
    assert node_hits is not None
    assert cid in repr(node_hits[0])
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


def _santiago(**kw):
    item = law_item(**kw)
    item["version"]["jurisdiction_time_zone"] = "America/Santiago"
    return item


def test_wt13_date_whose_next_midnight_is_skipped(env):
    """America/Santiago는 2026-09-06 자정을 건너뛴다. 그 앞 날짜의 시작 값은 그날 자정만 판정한다."""
    out = _rec(env, _santiago(logical_id="law:S:1", valid_from="2026-09-05"))
    assert out["items"][0]["result"] == "recorded"
    # 시작 값 자체의 자정이 없는 날짜는 7.3절대로 거부한다.
    assert _err(env, batch(_santiago(logical_id="law:S:2", valid_from="2026-09-06"))).error == "time_nonexistent"
    # 포함 종료는 다음 자정을 저장하므로 그 자정이 없으면 거부한다.
    inclusive = _santiago(logical_id="law:S:3", valid_from="2026-09-01",
                          valid_to={"kind": "value", "value": "2026-09-05", "inclusive": True})
    assert _err(env, batch(inclusive)).error == "time_nonexistent"
    # 다음 자정이 없는 날짜를 배타 종료로 쓰면 그날 자정만 판정한다.
    exclusive = _santiago(logical_id="law:S:4", valid_from="2026-09-01", valid_to="2026-09-05")
    assert _rec(env, exclusive)["items"][0]["result"] == "recorded"
    # 불확정 경계의 lo와 hi도 시작 순간만 판정한다.
    uncertain = _santiago(logical_id="law:S:5",
                          valid_from={"kind": "uncertain", "lo": "2026-09-04", "hi": "2026-09-05"})
    assert _rec(env, uncertain)["items"][0]["result"] == "recorded"


def test_wt13_event_date_end_needs_the_next_unit_start(env):
    """사건 시각의 끝(다음 단위 시작)이 없는 날짜는 포함 종료와 같이 거부한다."""
    ev = event_item("e-s", event_at="2026-09-05")
    ev["version"]["jurisdiction_time_zone"] = "America/Santiago"
    assert _err(env, batch(ev)).error == "time_nonexistent"
    ok = event_item("e-s", event_at="2026-09-04")
    ok["version"]["jurisdiction_time_zone"] = "America/Santiago"
    assert _rec(env, ok)["items"][0]["result"] == "recorded"


@pytest.mark.parametrize(("change", "error"), [
    (lambda i: i["time"].update(valid_to={"kind": "value", "value": "9999", "inclusive": True}),
     "invalid_time_value"),
    (lambda i: i["time"].update(basis_kind=["article_explicit"]), "invalid_time_value"),
    (lambda i: i["time"].update(end_kind={"x": 1}), "invalid_time_value"),
    (lambda i: i["time"]["time_origin"].update(valid_from={"kind": ["operator"]}), "invalid_request"),
    (lambda i: i["time"].update(valid_to={"kind": "value", "value": "2027-01-01", "inclusive": 1}),
     "invalid_time_value"),
    (lambda i: i["time"].update(valid_from={"kind": "uncertain", "lo": "2026-03", "hi": "2026-04-15"}),
     "invalid_time_value"),
    (lambda i: i["version"].update(parallel_key=["region", "x"]), "invalid_request"),
    (lambda i: i["version"].update(parallel_key="region"), "invalid_request"),
    (lambda i: i["content"]["properties"].update(source="pack-name"), "invalid_request"),
    (lambda i: i["target"]["properties"].update(source="pack-name"), "invalid_request"),
    (lambda i: i["target"]["properties"].update(pack_id="p2"), "invalid_request"),
    (lambda i: i["content"].update(edges=[{"relation": "cites", "to_id": "law:L:art3",
                                           "properties": {"source": "x"}}]), "invalid_request"),
])
def test_input_types_and_reserved_properties_are_contract_errors(env, change, error):
    """자료형이 틀린 값과 예약 속성은 저장되거나 파이썬 예외로 새지 않고 계약 오류로 거부된다."""
    item = law_item()
    change(item)
    assert _err(env, batch(item)).error == error


@pytest.mark.parametrize("value", [0, 1, "true"])
def test_dry_run_must_be_a_boolean(env, value):
    b = batch(law_item())
    b["dry_run"] = value
    assert _err(env, b).error == "invalid_request"


@pytest.mark.parametrize("start", ["9999", "9999-12-31T23:59Z", "9999-12-31T23:59:59.999999Z",
                                   "9999-12-31T23:59:59"])
def test_year_9999_start_is_accepted(env, start):
    """시작 값은 다음 단위 시작을 풀지 않으므로 달력 끝의 일시도 받는다. 일시 사건 시각의 끝은 거부한다."""
    sources = {"src-a": {"time_zone": "UTC"}}
    assert _rec(env, law_item(valid_from=start), sources=sources)["items"][0]["result"] == "recorded"
    if "T" in start:
        assert _err(env, batch(event_item("e-end", event_at=start if start.endswith("Z") else start + "Z"))
                    ).error == "invalid_time_value"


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
    # 엣지 도착은 같은 팩의 논리 대상이다. "law:L"을 먼저 판본 대상으로 등록한다.
    _rec(env, law_item("law:L", version_key="base"))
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
    # 같은 팩의 일반 노드(논리 대상이 아님)도 도착이 될 수 없다(#807 모델 8절, #808 계약 7.7절).
    env.seed_node("plain")
    general = law_item("law:L:w", edges=[{"relation": "cites", "to_id": "plain"}])
    assert _err(env, batch(general)).error == "version_edge_endpoint_mismatch"
    # 다른 팩의 개정본도 받지 않는다.
    foreign_rev = env.record(batch(law_item("law:M:1"), pack=OTHER))["items"][0]["content_id"]
    assert _err(env, batch(law_item("law:L:w", edges=[{"relation": "cites", "to_id": foreign_rev}]))).error == (
        "version_edge_endpoint_mismatch")
    # 기존 개정본은 도착이 된다.
    out = _rec(env, law_item("law:L:v", edges=[{"relation": "cites", "to_id": a_out["content_id"]}]))
    assert out["items"][0]["result"] == "recorded"


def _content_id(env, item) -> str:
    return env.record(batch(item, dry_run=True))["items"][0]["content_id"]


@pytest.mark.parametrize("order", ["forward", "reverse"])
def test_same_batch_edge_endpoints_do_not_depend_on_order(env, order):
    """같은 묶음이 만드는 논리 대상과 개정본을 가리키는 엣지는 항목 순서와 id 순서에 무관하게 받는다."""
    target = law_item("law:T:new")
    rev = law_item("law:R:new", body="referenced revision")
    rev_cid = _content_id(env, rev)
    pointer = law_item("law:P:0", edges=[{"relation": "cites", "to_id": "law:T:new"},
                                         {"relation": "cites", "to_id": rev_cid}])
    pid = _content_id(env, pointer)
    items = [target, rev, pointer] if order == "forward" else [pointer, rev, target]
    out = _rec(env, *items)
    assert {i["result"] for i in out["items"]} == {"recorded"}
    assert {r[0] for r in env.conn.execute("SELECT to_id FROM graph_edges WHERE from_id = ?", (pid,))} == {
        "law:T:new", rev_cid}


@pytest.mark.parametrize("order", ["forward", "reverse"])
def test_cross_item_evidence_in_one_batch(env, order):
    """한 묶음 안에서 다른 항목의 새 청크 원문을 근거로 쓴다(두 순서)."""
    first = law_item("law:L:1", chunks=["c"])
    first_cid = _content_id(env, first)
    item = law_item("law:L:2", evidence=[{"purpose": "condition", "source_id": first_cid + "#1"}])
    out = _rec(env, *([first, item] if order == "forward" else [item, first]))
    assert {i["result"] for i in out["items"]} == {"recorded"}
    second = next(i for i in out["items"] if i["content_id"] != first_cid)
    assert [tuple(r) for r in env.conn.execute("SELECT purpose, source_id FROM state_evidence WHERE version_id = ?",
                                               (second["version_id"],))] == [("condition", first_cid + "#1")]


@pytest.mark.parametrize("order", ["ab", "ba"])
def test_new_target_declarations_must_agree_in_a_batch(env, order):
    """같은 새 논리 대상의 선언이 항목마다 다르면 순서와 무관하게 거부한다(7.1절)."""
    one = law_item("law:N:1", version_key="r1")
    two = law_item("law:N:1", version_key="r2", valid_from="2027-01-01")
    one["target"]["properties"] = {"title": "a"}
    two["target"]["properties"] = {"title": "b"}
    items = [one, two] if order == "ab" else [two, one]
    assert _err(env, batch(*items)).error == "logical_target_mismatch"
    two["target"]["properties"] = {"title": "a"}
    two["target"]["node_type"] = "Project"
    assert _err(env, batch(one, two)).error == "logical_target_mismatch"
    # JSON true와 1은 다른 값이다. 파이썬 비교로는 같아 보인다.
    two["target"]["node_type"] = "Document"
    one["target"]["properties"] = {"title": "a", "flag": True}
    two["target"]["properties"] = {"title": "a", "flag": 1}
    items = [one, two] if order == "ab" else [two, one]
    assert _err(env, batch(*items)).error == "logical_target_mismatch"
    assert env.scalar("SELECT count(*) FROM graph_nodes WHERE node_id = 'law:N:1'") == 0


@pytest.mark.parametrize("order", ["zoned_first", "zoned_last"])
def test_result_unit_time_zone_declared_on_one_item_does_not_depend_on_order(env, order):
    """새 결과 단위의 시간대를 한 항목에만 적어도 묶음 순서와 무관하게 같은 결과다(7.3절)."""
    zoned = law_item("law:Z:1", version_key="r1", valid_to="2027-01-01")
    bare = law_item("law:Z:1", version_key="r2", valid_from="2027-01-01")
    del bare["version"]["jurisdiction_time_zone"]
    out = _rec(env, *([zoned, bare] if order == "zoned_first" else [bare, zoned]))
    assert [i["result"] for i in out["items"]] == ["recorded", "recorded"]
    assert env.scalar("SELECT time_zone FROM result_units WHERE logical_id = 'law:Z:1'") == "Asia/Seoul"
    # 묶음 안에서 시간대가 서로 다르면 순서와 무관하게 거부한다.
    other = law_item("law:Z:2", version_key="r1", valid_to="2027-01-01")
    paris = law_item("law:Z:2", version_key="r2", valid_from="2027-01-01")
    paris["version"]["jurisdiction_time_zone"] = "Europe/Paris"
    items = [other, paris] if order == "zoned_first" else [paris, other]
    assert _err(env, batch(*items)).error == "result_unit_time_zone_conflict"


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


def test_dry_run_hides_the_state_of_another_packs_version(env):
    """다른 팩의 판본에는 상태를 내지 않는다. 소유 거부만 알린다(#807 모델 10.1절, #808 계약 14절)."""
    _rec(env, law_item())
    out = env.record(batch(law_item(), pack=OTHER, dry_run=True))
    entry = out["items"][0]
    assert entry["result"] == "version_owner_mismatch" and "state" not in entry
    assert "digest" not in repr(entry) and "recorded_from_seq" not in repr(entry)


def test_dry_run_reads_owner_and_state_in_one_snapshot(env, monkeypatch):
    """소유 조회와 상태 조회 사이에 다른 팩이 같은 판본을 등록해도 그 상태를 내지 않는다(8.3절)."""
    from contextlib import ExitStack, contextmanager

    from opencrab import locking

    control = env.record(batch(law_item(op="retract"), dry_run=True))["items"][0]
    real = vwrite.read_state
    errors: list[BaseException] = []
    attempted = threading.Event()
    serialized = env.entry in {"mcp", "rest", "cli"}
    path = str(env.path.parent.resolve() / "write.lock")
    events: list[str] = []
    file_lock, release = locking.file_lock, locking._release

    def register_elsewhere() -> None:
        try:
            env.direct(batch(law_item(), pack=OTHER))
            events.append("committed")
        except BaseException as exc:  # noqa: BLE001 -- 주 스레드에서 확인한다.
            errors.append(exc)

    worker = threading.Thread(target=register_elsewhere)

    @contextmanager
    def observe(filename, data_dir=None, **kwargs):
        if threading.current_thread() is not worker or filename != "write.lock":
            with file_lock(filename, data_dir, **kwargs):
                yield
            return
        assert locking._lock_path(filename, data_dir) == path
        # 경쟁 쓰기의 실제 잠금을 먼저 대기 없이 시도한다. 실패한 경우에만 원래 기한으로 다시 잡는다.
        with ExitStack() as stack:
            try:
                stack.enter_context(file_lock(filename, data_dir, timeout=0))
            except TimeoutError:
                events.append("busy")
                # 비차단 실패와 실제 대기 만료를 구분한다. 읽기는 두 시도가 끝나야 진행한다.
                with pytest.raises(TimeoutError, match="in-process file lock"):
                    with file_lock(filename, data_dir, timeout=0.05):
                        pytest.fail("경쟁 쓰기가 읽기 도중 잠금을 얻었다")
                events.append("wait_expired")
                attempted.set()
                stack.enter_context(file_lock(filename, data_dir, **kwargs))
            events.append("acquired")
            attempted.set()
            yield

    holder = None

    def observe_release(fh):
        release(fh)
        # 운영체제 잠금 해제 뒤, 같은 경로의 프로세스 내부 RLock을 놓기 전이다.
        if fh is holder:
            events.append("released")

    def race(conn, version_id, epoch):
        nonlocal holder
        monkeypatch.setattr(vwrite, "read_state", real)
        held = getattr(locking._held, "locks", {})
        assert (path in held) == serialized
        if serialized:
            holder = held[path][1]
        worker.start()
        assert attempted.wait(timeout=10)
        if serialized:
            assert events == ["busy", "wait_expired"]
        else:
            worker.join(timeout=60)
            assert events == ["acquired", "committed"]
        events.append("snapshot")
        return real(conn, version_id, epoch)

    monkeypatch.setattr(locking, "file_lock", observe)
    monkeypatch.setattr(locking, "_release", observe_release)
    monkeypatch.setattr(vwrite, "read_state", race)
    try:
        entry = env.record(batch(law_item(op="retract"), dry_run=True))["items"][0]
    finally:
        if worker.ident is not None:
            worker.join(timeout=60)
    assert not worker.is_alive() and errors == []
    if serialized:
        assert events == ["busy", "wait_expired", "snapshot", "released", "acquired", "committed"]
    else:
        assert events == ["acquired", "committed", "snapshot"]
    # 경쟁 쓰기는 실제로 확정됐다.
    assert env.scalar("SELECT pack_id FROM versions WHERE version_id = ?", (control["version_id"],)) == OTHER
    # 결과와 상태는 경쟁이 없던 대조군과 같다. 다른 팩 판본의 상태가 섞이지 않는다.
    assert entry == control and entry["result"] != "version_state_conflict"


def test_retract_validates_the_target_like_a_record(env):
    """철회도 대상의 공간, 유형, 축과 결과 단위 시간대를 검증한다(7.1절~7.3절)."""
    vid = _rec(env, law_item())["items"][0]["version_id"]
    exp = _expected(env, vid)
    wrong_type = law_item(op="retract", expected=exp)
    wrong_type["target"]["node_type"] = "Project"
    assert _err(env, batch(wrong_type)).error == "logical_target_mismatch"
    wrong_space = law_item(op="retract", expected=exp)
    wrong_space["target"]["space"] = "concept"
    assert _err(env, batch(wrong_space)).error == "logical_target_mismatch"
    wrong_zone = law_item(op="retract", expected=exp)
    wrong_zone["version"]["jurisdiction_time_zone"] = "Europe/Paris"
    assert _err(env, batch(wrong_zone)).error == "result_unit_time_zone_conflict"
    assert _rec(env, law_item(op="retract", expected=exp))["items"][0]["result"] == "retracted"


def test_new_target_does_not_take_a_foreign_vector_slot(env):
    """새 논리 대상도 다른 팩이 같은 id로 쥔 벡터 슬롯을 받지 않는다."""
    with shared_write_unit(env.sql):
        env.shared.validate_pack_writes({OTHER: env.shared.pack_incarnation(OTHER)})
        env.shared._uow.requested_pack = OTHER
        env.vec.upsert_precomputed(["t"], [{"pack_id": OTHER}], ["law:V:1"], [[0.3] * 4])
    assert _err(env, batch(law_item("law:V:1"))).error == "version_owner_mismatch"


def test_target_bm25_failure_rolls_back_the_batch(env, monkeypatch):
    """새 논리 대상의 노드 BM25 재색인 실패도 묶음 전체를 되돌린다(9.1절). 대기 키가 남지 않는다."""
    from opencrab.stores import _node_bm25_sqlite as nbm

    real = nbm.reindex_key

    def fail_target(conn, row_to_node, space, node_id, **kw):
        if node_id == "law:B:1":
            raise RuntimeError("index write failed")
        return real(conn, row_to_node, space, node_id, **kw)

    monkeypatch.setattr(nbm, "reindex_key", fail_target)
    with pytest.raises(Exception):  # noqa: B017 -- 색인 오류 형태는 저장소가 정한다.
        env.record(batch(law_item("law:B:1")))
    assert env.scalar("SELECT count(*) FROM graph_nodes WHERE node_id = 'law:B:1'") == 0
    assert env.scalar("SELECT count(*) FROM doc_nodes_bm25_pending") == 0
    monkeypatch.undo()
    assert _rec(env, law_item("law:B:1"))["items"][0]["result"] == "recorded"
    assert env.scalar("SELECT count(*) FROM doc_nodes_bm25_pending") == 0


def test_pack_recreated_during_embedding_is_refused(env, monkeypatch):
    """임베딩 중에 팩이 지워지고 같은 이름으로 다른 소유자에게 다시 생기면 쓰지 않는다(9.2절)."""
    from opencrab.auth import create_user, principal_scope
    from opencrab.pack import load as pack_load
    from opencrab.pack.ownership import create_pack

    real = env.vec.prepare_upsert_vectors

    before = env.shared.pack_incarnation(PACK)
    swapped: list[str] = []

    def swap(texts):
        monkeypatch.setattr(env.vec, "prepare_upsert_vectors", real)
        with principal_scope(env.principal):
            pack_load.delete_pack(PACK, env.graph, env.docs, env.vec, sql=env.sql)
        other_user = create_user(env.sql, "intruder")
        create_pack(env.sql, other_user, PACK)
        swapped.append(other_user)
        return real(texts)

    monkeypatch.setattr(env.vec, "prepare_upsert_vectors", swap)
    # 입구는 고정 문장을 낸다. 저장소의 원문은 직접 호출에서만 본다.
    with pytest.raises(PackWriteRejectedError, match="incarnation changed" if env.entry == "direct" else None):
        env.record(batch(law_item("law:I:1")))
    # 재생성이 실제로 일어났다. 새 세대의 팩은 다른 소유자의 것이다.
    assert swapped and env.shared.pack_incarnation(PACK) not in (None, before)
    assert env.scalar("SELECT owner_id FROM packs WHERE pack_id = ?", (PACK,)) == swapped[0]
    assert env.scalar("SELECT count(*) FROM logical_targets") == 0
    assert env.scalar("SELECT count(*) FROM graph_nodes WHERE node_id = 'law:I:1'") == 0


def test_pack_recreated_by_the_same_owner_after_authorization_is_refused(env, monkeypatch):
    """인가 뒤 세대 조회 전에 같은 소유자가 팩을 다시 만들면 새 세대에 쓰지 않는다(9.2절)."""
    from opencrab.auth import principal_scope
    from opencrab.pack import load as pack_load
    from opencrab.pack import write_gate
    from opencrab.pack.ownership import create_pack

    real = write_gate.authorize
    before = env.shared.pack_incarnation(PACK)
    calls: list[str] = []

    def authorize_then_recreate(sql, principal, pack_id, **kw):
        out = real(sql, principal, pack_id, **kw)
        if not calls:
            calls.append(pack_id)
            with principal_scope(env.principal):
                pack_load.delete_pack(PACK, env.graph, env.docs, env.vec, sql=env.sql)
            create_pack(env.sql, env.user_id, PACK)
        return out

    monkeypatch.setattr(write_gate, "authorize", authorize_then_recreate)
    with pytest.raises(PackWriteRejectedError,
                       match="changed during authorization" if env.entry == "direct" else None):
        env.record(batch(law_item("law:I:2")))
    after = env.shared.pack_incarnation(PACK)
    assert calls == [PACK] and after not in (None, before)
    assert env.scalar("SELECT owner_id FROM packs WHERE pack_id = ?", (PACK,)) == env.user_id
    assert env.scalar("SELECT count(*) FROM logical_targets") == 0
    assert env.scalar("SELECT count(*) FROM graph_nodes WHERE node_id = 'law:I:2'") == 0
    # 대조군: 재생성 뒤에 온 요청은 새 세대에 그대로 쓴다.
    monkeypatch.setattr(write_gate, "authorize", real)
    assert _rec(env, law_item("law:I:2"))["items"][0]["result"] == "recorded"


def test_unavailable_without_install_or_shared_unit(tmp_path, monkeypatch, entry):
    env = VersionEnv(tmp_path / "store", monkeypatch, install=False, entry=entry)
    try:
        assert _err(env, batch(law_item())).error == "version_write_unavailable"
    finally:
        env.close()


def test_foreign_keys_off_is_unavailable(env, monkeypatch):
    # REST 요청 스레드는 별도의 SQLite 연결을 연다.
    if env.entry == "rest":
        monkeypatch.setattr(env.shared, "_hooks", [*env.shared._hooks, lambda c: c.execute("PRAGMA foreign_keys = OFF")])
    env.conn.execute("PRAGMA foreign_keys = OFF")
    try:
        assert _err(env, batch(law_item())).error == "version_write_unavailable"
    finally:
        env.conn.execute("PRAGMA foreign_keys = ON")


def test_pack_ownership_contract(env):
    from opencrab.pack.ownership import PackNotFoundError

    with pytest.raises(PackNotFoundError):
        env.record(batch(law_item(), pack="no-such-pack"))


@pytest.mark.parametrize("field", ["content.body", "content.chunks", "target.properties", "content.properties"])
def test_nul_revision_reports_the_field_before_embedding(tmp_path, monkeypatch, field):
    """계획과 쓰기가 같은 항목과 인자를 알린다."""
    from opencrab.versions.entry import plan_versions

    env = VersionEnv(tmp_path / "store", monkeypatch)
    try:
        monkeypatch.setattr(env.vec, "refuses_nul", True, raising=False)
        monkeypatch.setattr(env.vec, "_ef", lambda _: pytest.fail("거부할 개정본을 임베딩했다"))
        item = law_item()
        section, name = field.split(".")
        item[section][name] = {"body": "a\x00", "chunks": ["a\x00"], "properties": {"x\x00": 1}}[name]
        data = batch(item)
        before = env.counts()
        for call in (lambda: plan_versions(data, graph=env.graph, docs=env.docs, vector=env.vec,
                                           sql=env.sql, principal=env.principal), lambda: env.direct(data)):
            with pytest.raises(VersionWriteError) as info:
                call()
            assert info.value.error == "invalid_request" and info.value.item == 0
            assert info.value.detail == f"{field} must not contain U+0000: PostgreSQL cannot store it"
            assert env.counts() == before
    finally:
        env.close()


def test_target_declarations_compare_stored_numbers(tmp_path, monkeypatch):
    """새 대상의 선언과 기존 대상의 경고를 같은 표기로 견준다."""
    from opencrab.stores.pg_graph_store import PGGraphStore

    env = VersionEnv(tmp_path / "store", monkeypatch)
    try:
        a, b = law_item(**A), law_item(**B)
        a["target"]["properties"]["x"] = 1e23
        b["target"]["properties"]["x"] = 10**23
        assert _err(env, batch(a, b)).error == "logical_target_mismatch"
        monkeypatch.setattr(env.graph, "stored_form", PGGraphStore.stored_form)
        assert not _rec(env, a, b).get("warnings")
        assert not _rec(env, a).get("warnings")
    finally:
        env.close()
