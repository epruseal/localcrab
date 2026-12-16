"""판본 읽기의 순회, 커서, 권한, 확장 시험(#840, #809 계약 Q-T07~Q-T11, Q-T13, Q-T14, Q-T17, Q-T22, Q-T23).

모든 사례는 실제 저장소 클래스 위에서 판본 쓰기 함수로 합성 자료를 넣고 ``dispatch_tool``로 도구를 부른다.
순회는 페이지 크기 1부터 전체까지 바꾸어 한 번에 읽은 대조 목록과 비교한다.
"""

from __future__ import annotations

import copy

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.pack import load as pack_load
from opencrab.pack.ownership import create_pack
from opencrab.services import result_caps
from opencrab.versions import cursor as vcursor
from opencrab.versions import read_args, read_tx
from opencrab.versions.write import record_versions
from tests import _version_read_cases as cases
from tests._version_env import OTHER, PACK, event_item, law_item
from tests._version_read_env import backend_params, open_env


def nosync() -> None:
    return None


@pytest.fixture(params=backend_params())
def env(request, tmp_path, monkeypatch):
    """두 백엔드(Q-T12). 쓰기는 SQLite에 하고 PostgreSQL 백엔드는 대역으로 옮겨 읽는다."""
    e = open_env(tmp_path, monkeypatch, request.param)
    yield e
    e.shutdown()


def keyed(rows):
    """행의 비교 형태. 페이지 합과 대조 목록을 비교한다."""
    return [(r["row"], r.get("logical_id"), r.get("jurisdiction"), r.get("version_id"), r.get("purpose"),
             r.get("ordinal"), r.get("to_id"), r.get("arrival_jurisdiction"), r.get("status"),
             (r.get("state") or {}).get("recorded", {}).get("from_seq")) for r in rows]


def check_walks(env, *, sizes=None, **args):
    """페이지 크기마다 끝까지 읽은 합이 한 번에 읽은 목록과 같다."""
    whole = env.call(limit=1000, **args)
    assert "error" not in whole, whole
    ref = keyed(whole["items"])
    for size in sizes or range(1, len(ref) + 1):
        rows, pages = env.walk(size, **args)
        assert keyed(rows) == ref, (size, args)
        assert all(p["total"] == whole["total"] for p in pages)
        assert all(len(p["items"]) <= size for p in pages)
    return whole


def _request_bytes(args):
    """5.1절의 요청 크기(정규 JSON의 UTF-8 바이트). 제품 함수와 따로 계산해 상한의 단위를 고정한다."""
    return len(vcursor.canonical(args).encode("utf-8"))


def states(resp):
    return [r for r in resp["items"] if r["row"] == "state"]


# ---------------------------------------------------------------------------
# Q-T07: E-12 세션 누적 기록
# ---------------------------------------------------------------------------


def test_qt07_e12_session_queries(env):
    info = cases.e12(env, nosync)
    ev = env.call(mode="timeline", axis="event")
    assert [r["state"]["event_at"]["original"][11:16] for r in ev["items"]] == ["09:50", "10:00", "10:05"]
    e1_row = ev["items"][1]
    assert e1_row["state_kind"] == "correction" and e1_row["logical_id"] == info["e1"]
    assert [r["state_kind"] for r in ev["items"]] == ["initial", "correction", "initial"]
    rec = env.call(mode="timeline", axis="recorded")
    assert [r["state"]["event_at"]["original"][11:16] for r in rec["items"]] == ["10:00", "10:05", "09:50"]
    assert rec["items"][0]["axis_value"]["seq"] == 1
    past = env.call(mode="timeline", axis="event", known_at=info["known_at"])
    assert [(r["state"]["event_at"]["original"][11:16], r["state_kind"]) for r in past["items"]] == [
        ("10:00", "initial"), ("10:05", "initial")]
    hist = env.call(mode="history", logical_ids=[info["e1"]])
    assert [s["state_kind"] for s in states(hist)] == ["initial", "correction"]
    assert states(hist)[0]["closed_by"] == "correction"
    # 새 사건 e3을 더해도 앞 사건은 남는다. 철회 뒤 다시 기록한 사건은 restoration이다.
    cases.rec(env, nosync, event_item("e3", event_at="2026-03-01T10:10:00+09:00", body="e3"))
    e2_vid = ev["items"][2]["version_id"]
    cases.rec(env, nosync, cases.retract(event_item("e2"), cases.expected(env, e2_vid)))
    retracted_seq = env.scalar("SELECT max(seq) FROM record_tx")
    cases.rec(env, nosync, event_item("e2", event_at="2026-03-01T10:05:00+09:00", body="e2",
                                      expected={"epoch": cases.epoch(env), "retracted_seq": retracted_seq}))
    after = env.call(mode="timeline", axis="event")
    assert [r["state"]["event_at"]["original"][11:16] for r in after["items"]] == ["09:50", "10:00", "10:05", "10:10"]
    assert after["items"][2]["state_kind"] == "restoration"


# ---------------------------------------------------------------------------
# Q-T08: 전체 이력
# ---------------------------------------------------------------------------


def _history_data(env):
    a = law_item(**cases.A, evidence=[{"purpose": "basis", "ordinal": 0}, {"purpose": "basis", "ordinal": 1},
                                      {"purpose": "valid_from", "ordinal": 0}],
                 chunks=["chunk"], time_extra={"time_origin": {"valid_from": {"kind": "source_text"},
                                                               "valid_to": {"kind": "operator"}}})
    out = cases.rec(env, nosync, a)
    va = out["items"][0]["version_id"]
    vb = cases.rec(env, nosync, law_item(**cases.B))["items"][0]["version_id"]
    cases.rec(env, nosync, law_item(**cases.B, body="B corrected", expected=cases.expected(env, vb)))
    cases.rec(env, nosync, law_item(**cases.A, op="retract", expected=cases.expected(env, va)))
    cases.rec(env, nosync, {**a, "expected": {"epoch": cases.epoch(env), "retracted_seq": 4}})
    return va, vb


def test_qt08_history_groups_kinds_and_evidence(env, monkeypatch):
    va, vb = _history_data(env)
    resp = env.call(mode="history")
    st = states(resp)
    assert resp["total"] == len(st) == 4
    assert [(s["version_id"], s["state"]["recorded"]["from_seq"]) for s in st] == [(va, 1), (va, 5), (vb, 2),
                                                                                  (vb, 3)]
    assert [s["state_kind"] for s in st] == ["initial", "restoration", "initial", "correction"]
    assert [s["closed_by"] for s in st] == ["retraction", None, "correction", None]
    rows = resp["items"]
    first_ev = rows[1:4]
    assert [(r["row"], r["purpose"], r["ordinal"]) for r in first_ev] == [
        ("evidence", "basis", 0), ("evidence", "basis", 1), ("evidence", "valid_from", 0)]
    # 근거 행의 locator는 ontology_get_source_range가 읽는 원문과 같다.
    from opencrab.mcp import tools

    if env.backend == "postgres":
        # 대역의 sql 자리는 등록부 저장소가 아니다. 원문 도구의 읽기 범위만 시험 팩으로 고정한다.
        monkeypatch.setattr(tools, "_current_read_scope", lambda ctx: frozenset({PACK}))
    loc = first_ev[1]["source_locator"]
    with principal_scope(env.principal):
        got = tools.ontology_get_source_range(loc, 0, 5)
    assert got.get("text") == "chunk", got
    body = st[0]["body_locator"]
    with principal_scope(env.principal):
        assert tools.ontology_get_source_range(body, 0, 7)["text"] == "Article"


@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_qt08_history_resume_at_every_row(env, direction):
    _history_data(env)
    whole = check_walks(env, mode="history", direction=direction)
    st = states(whole)
    if direction == "desc":
        assert [s["state"]["recorded"]["from_seq"] for s in st] == [3, 2, 5, 1]
        assert whole["items"][-3]["row"] == "evidence"  # 근거 행은 상태 뒤에 오름차순으로 남는다


# ---------------------------------------------------------------------------
# Q-T09: 동률, 정밀도, 늦은 기록과 페이지 중간 추가
# ---------------------------------------------------------------------------


def _q09(env):
    cases.rec(env, nosync, event_item("t1", event_at="2026-03-01T10:00:00Z", body="t1"),
              event_item("t2", event_at="2026-03-01T10:00:00Z", body="t2"),
              event_item("t3", event_at="2026-03-01T10:00:00Z", body="t3"),
              event_item("m1", event_at="2026-03-01T10:00Z", body="m1"),
              event_item("u1", event_at={"kind": "unknown"}, body="u1"))
    cases.rec(env, nosync, law_item("law:V:1", "a", valid_from="2026-03-01"),
              law_item("law:V:2", "a", valid_from={"kind": "uncertain", "lo": "2026-02-01", "hi": "2026-04-01"}),
              law_item("law:V:3", "a", valid_from={"kind": "unbounded"}),
              law_item("law:V:4", "a", valid_from={"kind": "unknown"}),
              cases.never_item("law:V:5", "n", decided="2025-01-01", body="never v5"))


@pytest.mark.parametrize("axis", ["event", "valid_from", "recorded"])
@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_qt09_traversal_sum_equals_reference(env, axis, direction):
    _q09(env)
    whole = check_walks(env, mode="timeline", axis=axis, direction=direction)
    groups = [r["axis_group"] for r in whole["items"]]
    assert groups == sorted(groups, key=lambda g: g == "unknown")  # 미상은 두 방향 모두 맨 뒤다
    if axis == "event" and direction == "asc":
        ends = [r["axis_value"]["end_at"] for r in whole["items"] if r["axis_group"] == "known"]
        assert ends == sorted(ends) and ends[-1] > ends[0]  # 좁은 구간이 먼저다
    if axis == "valid_from":
        unknown = {r["logical_id"]: r["axis_state"] for r in whole["items"] if r["axis_group"] == "unknown"}
        assert unknown == {"law:V:4": "unknown", "law:V:5": "never_effective"}
        first = whole["items"][0 if direction == "asc" else 2]
        assert first["logical_id"] == "law:V:3"


@pytest.mark.parametrize("axis", ["event", "recorded", "valid_from"])
def test_qt09_late_records_after_first_page_do_not_change_traversal(env, axis):
    _q09(env)
    ref = env.call(mode="timeline", axis=axis, limit=1000)
    first = env.call(mode="timeline", axis=axis, limit=2)
    t1 = ref["items"][0]
    cases.rec(env, nosync, event_item("late", event_at="2026-02-01T00:00:00Z", body="late"),
              law_item("law:V:0", "a", valid_from="2020-01-01"))
    if axis == "event":
        cases.rec(env, nosync, event_item("t2", event_at="2026-01-01T00:00:00Z", body="t2 fixed",
                                          expected=cases.expected(env, ref["items"][1]["version_id"])))
    cases.rec(env, nosync, cases.retract(law_item("law:V:1", "a"), cases.expected(env, env.scalar(
        "SELECT version_id FROM versions WHERE logical_id = 'law:V:1'"))))
    pages = [first]
    while pages[-1]["next_cursor"]:
        pages.append(env.call(cursor=pages[-1]["next_cursor"], limit=2))
    assert keyed([r for p in pages for r in p["items"]]) == keyed(ref["items"])
    fresh = env.call(mode="timeline", axis=axis, limit=1000)
    assert keyed(fresh["items"]) != keyed(ref["items"]) and t1


# ---------------------------------------------------------------------------
# Q-T10: 커서 무효화와 대조
# ---------------------------------------------------------------------------


def _three(env):
    cases.rec(env, nosync, law_item("law:C:1", "a"), law_item("law:C:2", "a"), law_item("law:C:3", "a"))
    env.record(cases.batch(law_item("law:O:1", "a"), pack=OTHER))


def _stale(env, first):
    return env.call(cursor=first["next_cursor"], limit=1)


def test_qt10_pack_delete_and_same_name_recreate(env):
    _three(env)
    first = env.call(mode="as_of", limit=1, pack_ids=[OTHER, PACK])
    with principal_scope(env.principal):
        pack_load.delete_pack(OTHER, env.graph, env.docs, env.vec, sql=env.sql)
    assert _stale(env, first) == {"error": "cursor_stale", "detail": "pack_changed"}
    create_pack(env.sql, env.user_id, OTHER)
    assert _stale(env, first) == {"error": "cursor_stale", "detail": "pack_changed"}
    fresh, _ = env.walk(1, mode="as_of", pack_ids=[OTHER, PACK])
    assert [r["logical_id"] for r in fresh if r["row"] == "unit"] == ["law:C:1", "law:C:2", "law:C:3"]


def _other_user(env, visibility):
    uid = create_user(env.sql, "other-owner", is_local=False)
    create_pack(env.sql, uid, "shared-pack")
    with env.shared.unit_of_work() as conn:
        conn.execute("UPDATE packs SET visibility = ? WHERE pack_id = 'shared-pack'", (visibility,))
    owner = Principal(user_id=uid, is_local=False, disabled=False)
    record_versions(copy.deepcopy(cases.batch(law_item("law:S:1", "a"), pack="shared-pack")), graph=env.graph,
                    docs=env.docs, vec=env.vec, sql=env.sql, principal=owner, channel="loader")
    return owner


def test_qt10_private_switch_and_scope_growth(env):
    _three(env)
    _other_user(env, "public")
    first = env.call(mode="as_of", limit=1)
    assert first["total"] == 5
    with env.shared.unit_of_work() as conn:
        conn.execute("UPDATE packs SET visibility = 'private' WHERE pack_id = 'shared-pack'")
    assert _stale(env, first)["detail"] == "pack_changed"
    second = env.call(mode="as_of", limit=1)
    assert second["total"] == 4
    with env.shared.unit_of_work() as conn:
        conn.execute("UPDATE packs SET visibility = 'public' WHERE pack_id = 'shared-pack'")
    assert _stale(env, second)["detail"] == "pack_changed"


def test_qt10_epoch_change(env):
    _three(env)
    first = env.call(mode="history", limit=1)
    with env.shared.unit_of_work() as conn:
        conn.execute("UPDATE record_clock SET epoch = 'restored-line' WHERE id = 1")
    assert _stale(env, first) == {"error": "cursor_stale", "detail": "epoch_changed"}


def test_qt10_controls_continue(env):
    """대조: 다른 팩의 새 판본, tzdata 판 변경은 거부하지 않고 첫 페이지 구간으로 끝까지 읽는다."""
    from datetime import timedelta, timezone

    from opencrab.versions.coords import DEFAULT_ZONES, ZoneProvider, set_zone_provider

    _three(env)
    ref = env.call(mode="as_of", valid_at="2026-08-01", pack_ids=[PACK], limit=1000)
    first = env.call(mode="as_of", valid_at="2026-08-01", pack_ids=[PACK], limit=1)
    env.record(cases.batch(law_item("law:O:2", "a"), pack=OTHER))
    cases.rec(env, nosync, law_item("law:C:0", "a"))
    set_zone_provider(ZoneProvider(lambda n: timezone(timedelta(hours=3)) if n == "Asia/Seoul"
                                   else DEFAULT_ZONES.get(n), lambda: "shifted"))
    try:
        pages = [first]
        while pages[-1]["next_cursor"]:
            pages.append(env.call(cursor=pages[-1]["next_cursor"], limit=1))
    finally:
        set_zone_provider(None)
    assert keyed([r for p in pages for r in p["items"]]) == keyed(ref["items"])
    assert all(p["valid_window"] == ref["valid_window"] and p["tzdata_version"] == ref["tzdata_version"]
               for p in pages)


# ---------------------------------------------------------------------------
# Q-T11: 범위 조건
# ---------------------------------------------------------------------------


def test_qt11_event_range(env):
    cases.rec(env, nosync, event_item("in", event_at="2026-03-01T10:00:00Z", body="in"),
              event_item("coarse", event_at="2026-03-01T09:59Z", body="coarse"),
              event_item("out", event_at="2026-03-01T12:00:00Z", body="out"),
              event_item("unk", event_at={"kind": "unknown"}, body="unk"))
    resp = env.call(mode="timeline", axis="event",
                    range={"from": "2026-03-01T09:59:30Z", "to": "2026-03-01T11:00:00Z"})
    assert [(r["state"]["event_at"]["original"], r["range_match"]) for r in resp["items"]] == [
        ("2026-03-01T09:59Z", "indeterminate"), ("2026-03-01T10:00:00Z", "definite")]
    assert resp["total"] == 2 and resp["unknown_total"] == 1
    opened = env.call(mode="timeline", axis="event", range={"from": "2026-03-01T10:30:00Z"})
    assert [r["state"]["event_at"]["original"] for r in opened["items"]] == ["2026-03-01T12:00:00Z"]
    assert env.call(mode="timeline", axis="event", range={"from": "2026-03-01"})["error"] == "time_zone_required"
    dated = env.call(mode="timeline", axis="event", range={"from": "2026-03-01", "to": "2026-03-02",
                                                            "time_zone": "Asia/Seoul"})
    assert dated["total"] == 3 and dated["tzdata_version"]
    for direction in ("asc", "desc"):
        check_walks(env, mode="timeline", axis="event", direction=direction,
                    range={"from": "2026-03-01T09:59:30Z"})


def test_qt11_valid_from_range(env):
    cases.rec(env, nosync, law_item("law:V:1", "a", valid_from="2026-03-01"),
              law_item("law:V:2", "a", valid_from={"kind": "uncertain", "lo": "2026-02-01", "hi": "2026-04-01"}),
              law_item("law:V:3", "a", valid_from={"kind": "unbounded"}),
              law_item("law:V:4", "a", valid_from={"kind": "unknown"}),
              cases.never_item("law:V:5", "n", decided="2025-01-01", body="never v5"))
    rng = {"from": "2026-03-01", "to": "2026-05-01", "time_zone": "Asia/Seoul"}
    resp = env.call(mode="timeline", axis="valid_from", range=rng)
    assert [(r["logical_id"], r["range_match"]) for r in resp["items"]] == [
        ("law:V:2", "indeterminate"), ("law:V:1", "definite")]
    assert resp["unknown_total"] == 2
    upto = env.call(mode="timeline", axis="valid_from", range={"to": "2026-05-01", "time_zone": "Asia/Seoul"})
    assert [r["logical_id"] for r in upto["items"]] == ["law:V:3", "law:V:2", "law:V:1"]
    assert upto["items"][0]["range_match"] == "definite"
    for direction in ("asc", "desc"):
        check_walks(env, mode="timeline", axis="valid_from", direction=direction, range=rng)


# ---------------------------------------------------------------------------
# Q-T13: 권한과 빈 범위
# ---------------------------------------------------------------------------


def test_qt13_private_pack_of_other_owner(env):
    cases.rec(env, nosync, law_item("law:C:1", "a"))
    _other_user(env, "private")
    for mode, extra in (("as_of", {}), ("history", {}), ("timeline", {"axis": "valid_from"})):
        resp = env.call(mode=mode, **extra)
        assert {r["logical_id"] for r in resp["items"]} == {"law:C:1"} and resp["total"] == 1
    direct = env.call(mode="as_of", logical_ids=["law:S:1"])
    assert [(r["status"], r["jurisdiction"]) for r in direct["items"]] == [("not_found", None)]
    # 읽을 수 없는 id와 없는 id는 구별되지 않는다.
    none = env.call(mode="as_of", logical_ids=["law:none"])
    assert {k: v for k, v in none["items"][0].items() if k != "logical_id"} == {
        k: v for k, v in direct["items"][0].items() if k != "logical_id"}


def test_qt13_empty_family_and_empty_scope(env):
    cases.rec(env, nosync, law_item("law:C:1", "a"))
    empty = env.call(mode="as_of", pack_family="nomatch")
    assert empty["items"] == [] and empty["total"] == 0
    combo = env.call(mode="as_of", pack_family="nomatch", pack_ids=[PACK])
    assert combo["total"] == 1
    ids = ["law:C:1", "law:Z:9", "law:C:1"]
    for size in (1, 2, 5):
        rows, pages = env.walk(size, mode="as_of", pack_family="nomatch", logical_ids=ids)
        assert [(r["logical_id"], r["status"]) for r in rows] == [("law:C:1", "not_found"), ("law:Z:9", "not_found")]
        assert pages[0]["total"] == 2
    for mode, extra in (("history", {}), ("timeline", {"axis": "recorded"})):
        resp = env.call(mode=mode, pack_family="nomatch", logical_ids=ids, **extra)
        assert resp["items"] == [] and resp["total"] == 0


def test_qt13_private_switch_injected_between_scope_and_page(env):
    cases.rec(env, nosync, law_item("law:C:1", "a"))
    _other_user(env, "public")

    def inject(name):
        if name == "scope":
            import sqlite3

            conn = sqlite3.connect(env.path)
            conn.execute("UPDATE packs SET visibility = 'private' WHERE pack_id = 'shared-pack'")
            conn.commit()
            conn.close()
            env.synced()

    read_tx.phase_hook = inject
    try:
        resp = env.call(mode="as_of")
    finally:
        read_tx.phase_hook = None
    # 같은 호출은 전환 전 스냅숏을 본다. 전환은 확정되었고 다음 호출은 바뀐 권한을 본다.
    assert resp["total"] == 2 and {r["logical_id"] for r in resp["items"]} == {"law:C:1", "law:S:1"}
    assert env.scalar("SELECT visibility FROM packs WHERE pack_id = 'shared-pack'") == "private"
    assert env.call(mode="as_of")["total"] == 1


def test_qt17_pack_delete_between_total_and_page(env):
    _three(env)
    done = []

    def inject(name):
        if name == "total" and not done:
            done.append(True)
            with principal_scope(env.principal):
                pack_load.delete_pack(OTHER, env.graph, env.docs, env.vec, sql=env.sql)
            env.synced()

    read_tx.phase_hook = inject
    try:
        whole = env.call(mode="history", limit=1000, pack_ids=[OTHER, PACK])
    finally:
        read_tx.phase_hook = None
    # 같은 호출의 페이지 질의는 삭제 전 스냅숏을 읽는다. 지운 팩의 행도 페이지에 그대로 있다.
    assert whole["total"] == 4 and len(whole["items"]) == 4
    assert {r["pack_id"] for r in whole["items"]} == {OTHER, PACK}
    assert env.scalar("SELECT count(*) FROM versions WHERE pack_id = ?", (OTHER,)) == 0
    after = env.call(mode="history", limit=1000, pack_ids=[OTHER, PACK])
    assert after["total"] == 3 and {r["pack_id"] for r in after["items"]} == {PACK}


def test_qt17_cursor_after_delete_is_stale(env):
    _three(env)
    first = env.call(mode="history", limit=2)
    assert first["next_cursor"]
    with principal_scope(env.principal):
        pack_load.delete_pack(OTHER, env.graph, env.docs, env.vec, sql=env.sql)
    assert env.call(cursor=first["next_cursor"], limit=2) == {"error": "cursor_stale", "detail": "pack_changed"}


def test_qt17_read_transaction_settings(env, monkeypatch):
    """9.4절. SQLite는 읽기 전용 연결의 트랜잭션 안에서, PostgreSQL은 REPEATABLE READ READ ONLY로 읽는다."""
    _three(env)
    seen: list[tuple] = []
    original = read_tx.Reader.rows

    def rows(self, tag, sql, params=None):
        if not seen:
            if self.dialect == "postgres":
                from sqlalchemy import text

                seen.append((self.conn.execute(text("SHOW transaction_isolation")).scalar(),
                             self.conn.execute(text("SHOW transaction_read_only")).scalar()))
            else:
                seen.append((self.conn.in_transaction, _readonly(self.conn)))
        return original(self, tag, sql, params)

    monkeypatch.setattr(read_tx.Reader, "rows", rows)
    assert "error" not in env.call(mode="history")
    if env.backend == "postgres":
        assert seen == [("repeatable read", "on")]
    else:
        assert seen == [(True, True)]


def _readonly(conn) -> bool:
    import sqlite3

    # 트랜잭션 안의 쓰기 시도다. 쓰기가 되면 읽기 끝의 ROLLBACK이 되돌린다.
    try:
        conn.execute("CREATE TABLE main._probe_ro (x)")
    except sqlite3.OperationalError:
        return True
    return False


# ---------------------------------------------------------------------------
# Q-T14: 시간 조건이 있는 확장
# ---------------------------------------------------------------------------


def test_qt14_expand_rows_and_resume(env):
    name, args = cases.expand_case(env, nosync)[0]
    whole = check_walks(env, **args)
    rows = whole["items"]
    assert [r["row"] for r in rows][:2] == ["unit", "candidate"]
    unit = rows[0]
    assert unit["status"] == "indeterminate" and unit["candidate_count"] == 2
    edges = [r for r in rows if r["row"] == "edge"]
    by = {}
    for e in edges:
        by.setdefault((e["version_id"], e["to_id"]), []).append(e)
    x_vid = rows[1]["version_id"]
    two = by[(x_vid, "law:T:2")]
    assert [(e["arrival_jurisdiction"], e["status"], e["time_zone"]) for e in two] == [
        ("FR", "selected", "Europe/Paris"), ("KR", "selected", "Asia/Seoul")]
    assert {"Europe/Paris", "Asia/Seoul"} <= set(whole["valid_window"])
    pins = {e["version_ref"]["logical_id"]: e for e in edges if e["arrival"] == "revision"}
    assert pins["law:R:in"]["in_period"] == "definite" and pins["law:R:in"]["pinned"] is True
    assert pins["law:R:before"]["in_period"] == "before"
    assert pins["law:R:after"]["in_period"] == "after"
    assert pins["law:R:never"]["in_period"] == "never_effective"
    assert pins["law:R:fix"]["content_current"] is False and pins["law:R:fix"]["in_period"] == "definite"
    assert pins["law:R:gone"]["in_period"] == "not_recorded"
    event_pins = [e for e in edges if e["arrival"] == "revision" and e["in_period"] == "not_applicable"]
    assert len(event_pins) == 1
    others = sorted((e["arrival"], e["status"]) for e in edges if e["arrival"] in ("node", "logical_target")
                    and e["to_id"] != "law:T:2")
    assert others == [("logical_target", "not_applicable"), ("node", "not_applicable")]
    ev = [r for r in rows if r["row"] == "evidence"]
    assert [(r["purpose"], r["ordinal"]) for r in ev] == [("basis", 0), ("basis", 1), ("valid_from", 0)]


# ---------------------------------------------------------------------------
# Q-T22: 시계열 날짜 범위 순회 중 tzdata 변경
# ---------------------------------------------------------------------------


def test_qt22_timeline_date_range_survives_tzdata_change(env):
    from datetime import timedelta, timezone

    from opencrab.versions.coords import DEFAULT_ZONES, ZoneProvider, set_zone_provider

    cases.rec(env, nosync, *(event_item(f"d{i}", event_at=f"2026-03-01T0{i}:00:00+09:00", body=f"d{i}")
                             for i in range(4)))
    rng = {"from": "2026-03-01", "to": "2026-03-02", "time_zone": "Asia/Seoul"}
    ref = env.call(mode="timeline", axis="event", range=rng, limit=1000)
    first = env.call(mode="timeline", axis="event", range=rng, limit=1)
    set_zone_provider(ZoneProvider(lambda n: timezone(timedelta(hours=2)) if n == "Asia/Seoul"
                                   else DEFAULT_ZONES.get(n), lambda: "shifted"))
    try:
        pages = [first]
        while pages[-1]["next_cursor"]:
            pages.append(env.call(cursor=pages[-1]["next_cursor"], limit=1))
        moved = env.call(mode="timeline", axis="event", range=rng, limit=1000)
    finally:
        set_zone_provider(None)
    assert keyed([r for p in pages for r in p["items"]]) == keyed(ref["items"])
    assert all(p["total"] == ref["total"] == 4 for p in pages)
    assert moved["total"] != ref["total"]


# ---------------------------------------------------------------------------
# Q-T23: 응답 크기
# ---------------------------------------------------------------------------


def test_qt23_budget_drops_tail_rows_and_resumes(env, monkeypatch):
    cases.rec(env, nosync, *(law_item(f"law:B:{i}", "a", body="b" * 50) for i in range(6)))
    ref = env.call(mode="history", limit=1000)
    one = result_caps._wire_length(env.call(mode="history", limit=1))
    monkeypatch.setattr(result_caps, "QUERY_RESPONSE_CHAR_BUDGET", one + 600)
    rows, pages = env.walk(1000, mode="history")
    assert keyed(rows) == keyed(ref["items"])
    assert any(p["page_truncated"] for p in pages) and len(pages) > 1
    assert all(result_caps._wire_length(p) <= one + 600 for p in pages)
    monkeypatch.setattr(result_caps, "QUERY_RESPONSE_CHAR_BUDGET", 50)
    assert env.call(mode="history")["error"] == "response_too_large"


def test_qt23_long_strings_are_cut_with_truncation(env):
    long_original = "x" * (result_caps.QUERY_FIELD_CHAR_LIMIT + 10)
    cases.rec(env, nosync, law_item("law:L:1", "a", source_dates={"written": "2026-01-01"}))
    resp = env.call(mode="history")
    assert "truncation" not in resp["items"][0]
    from opencrab.versions import read as vread

    row = vread._cap_row({"row": "state", "version_id": "v" * 5000, "state": {"source_dates": {"x": long_original}}})
    assert row["version_id"] == "v" * 5000
    assert row["truncation"] == {"limit_chars": result_caps.QUERY_FIELD_CHAR_LIMIT,
                                 "fields": [{"path": ["state", "source_dates", "x"],
                                             "original_chars": len(long_original)}]}
    assert len(row["state"]["source_dates"]["x"]) == result_caps.QUERY_FIELD_CHAR_LIMIT


def test_qt23_request_limit_and_largest_parts_fit_budget(env):
    import zoneinfo

    from opencrab.versions.identity import (
        JURISDICTION_LIMIT,
        KEY_LIMIT,
        LOGICAL_ID_LIMIT,
        PARALLEL_KEY_LIMIT,
    )

    # 상한 위의 요청은 거부한다. 상한 바로 아래 요청은 받고 그 커서를 다시 보낼 수 있다.
    cases.rec(env, nosync, law_item("law:L:1", "a"), law_item("law:L:2", "a"))
    pad = "p" * 200
    n = 0
    ids: list[str] = []
    while _request_bytes({"mode": "history", "pack_ids": sorted(ids + [f"{pad}{n:06d}"])}) <= (
            read_args.REQUEST_CHAR_LIMIT - 30):
        ids.append(f"{pad}{n:06d}")
        n += 1
    under = env.call(mode="history", pack_ids=ids + [PACK], limit=1)
    assert "error" not in under, under
    assert env.call(cursor=under["next_cursor"], limit=1)["total"] == under["total"]
    over = env.call(mode="history", pack_ids=ids + [PACK] + [f"{pad}{i:06d}x" for i in range(30)], limit=1)
    assert over["error"] == "request_too_large"
    # 상한 값으로 만든 가장 큰 공통 필드, 커서, 행 하나가 예산 안에 든다.
    zones = sorted(zoneinfo.available_timezones())
    window = {z: [0, 1] for z in zones}
    # 전체 IANA 시간대를 담은 valid_window 재질의는 상한 안에 든다.
    full_window = {"mode": "as_of", "valid_window": {z: {"from": "x" * 27, "to": "x" * 27} for z in zones}}
    assert _request_bytes(full_window) < read_args.REQUEST_CHAR_LIMIT
    # 가장 큰 요청: 4바이트 문자 id로 바이트 상한을 채우고 전체 시간대 valid_window를 함께 준다.
    big_args = {"mode": "as_of", "known_at": "2026-01-01T00:00:00.000000+09:00",
                "valid_window": full_window["valid_window"], "logical_ids": []}
    n = 0
    while _request_bytes({**big_args, "logical_ids": big_args["logical_ids"] + ["\U0010ffff" * 200 + f"{n:06d}"]}) \
            <= read_args.REQUEST_CHAR_LIMIT:
        big_args["logical_ids"].append("\U0010ffff" * 200 + f"{n:06d}")
        n += 1
    # 상한까지 채웠다: 지금 요청은 상한 안이고 id 하나를 더하면 상한 밖이다. 개수 하한은 계약에 없으므로 두지 않는다.
    one_more = {**big_args, "logical_ids": big_args["logical_ids"] + ["\U0010ffff" * 200 + f"{n:06d}"]}
    assert big_args["logical_ids"] and _request_bytes(big_args) <= read_args.REQUEST_CHAR_LIMIT < _request_bytes(one_more)
    last = ["\U0010ffff" * LOGICAL_ID_LIMIT, "\U0010ffff" * JURISDICTION_LIMIT, 2, "v" * 64, 2,
            "\U0010ffff" * 64, "\U0010ffff" * LOGICAL_ID_LIMIT, "\U0010ffff" * JURISDICTION_LIMIT]
    payload = {"mode": "as_of", "args": big_args, "epoch": "e" * 32, "known_seq": 2 ** 62,
               "known_at": "x" * 27, "known_at_source": "given", "query_started_us": 2 ** 62,
               "valid_at": {"original": "x" * 40, "precision": "microsecond", "at": "x" * 27, "source": "given"},
               "window": window, "tzdata_version": "x" * 32, "range": [2 ** 62, 2 ** 62], "digest": "d" * 64,
               "total": 2 ** 62, "unknown_total": 2 ** 62, "last": last}
    token = vcursor.encode(payload)
    lim = result_caps.QUERY_FIELD_CHAR_LIMIT
    big = "\U0010ffff" * lim
    row = {"row": "candidate", "version_id": "v" * 64, "logical_id": "\U0010ffff" * LOGICAL_ID_LIMIT,
           "pack_id": "\U0010ffff" * LOGICAL_ID_LIMIT, "jurisdiction": "\U0010ffff" * JURISDICTION_LIMIT,
           "source_key": "\U0010ffff" * KEY_LIMIT, "parallel_key": "\U0010ffff" * PARALLEL_KEY_LIMIT,
           "version_key": "\U0010ffff" * KEY_LIMIT, "content_id": "v" * 70, "body_digest": "d" * 64,
           "node_type": "\U0010ffff" * 64,
           "body_locator": {"version": "1", "source_id": "s" * 80, "pack_id": "\U0010ffff" * LOGICAL_ID_LIMIT,
                            "source_digest": "d" * 64},
           "state": {"valid_from": {"original": big}, "valid_to": {"original": big}, "event_at": {"original": big},
                     "source_dates": {k: big for k in ("promulgated", "published", "written", "modified", "decided")},
                     "time_origin": {k: {"kind": "source_field", "field": big} for k in ("valid_from", "valid_to")}},
           "truncation": {"limit_chars": lim,
                          "fields": [{"path": ["state", "x", "y"], "original_chars": 10 ** 9}] * 10}}
    common = {"mode": "as_of", "epoch": "e" * 32, "known_seq": 2 ** 62, "known_at": "x" * 27,
              "known_at_source": "given", "known_at_original": big_args["known_at"], "query_started_at": "x" * 27,
              "valid_at": {"original": big, "precision": "microsecond", "at": "x" * 27},
              "valid_at_source": "given",
              "valid_window": {z: {"from": "x" * 27, "to": "x" * 27} for z in zones},
              "tzdata_version": "x" * 32, "total": 2 ** 62, "next_cursor": token, "page_truncated": True,
              "items": [row]}
    assert result_caps._wire_length(common) <= result_caps.QUERY_RESPONSE_CHAR_BUDGET


def test_qt23_non_ascii_request_at_limit_returns_first_row(env):
    """5.1절. 받은 요청은 늘 첫 행을 낸다. 요청 상한은 UTF-8 바이트라 비ASCII 요청도 같다."""
    cases.rec(env, nosync, law_item("law:L:1", "a"))
    for ch in ("\uac00", "\U0010ffff"):
        ids: list[str] = []
        n = 0
        while _request_bytes({"mode": "as_of", "logical_ids": ids + [ch * 200 + f"{n:06d}"]}) <= (
                read_args.REQUEST_CHAR_LIMIT):
            ids.append(ch * 200 + f"{n:06d}")
            n += 1
        first = env.call(mode="as_of", logical_ids=ids, limit=1)
        assert "error" not in first, (ch, first.get("error"))
        assert len(first["items"]) == 1 and first["next_cursor"]
        nxt = env.call(cursor=first["next_cursor"], limit=1)
        assert "error" not in nxt and nxt["items"][0]["logical_id"] > first["items"][0]["logical_id"]
        # 문자 수로만 상한 안인 요청(바이트로는 상한 밖)은 거부되거나 첫 행을 낸다. 응답 예산 초과는 없다.
        wide = list(ids)
        while len(vcursor.canonical({"mode": "as_of", "logical_ids": wide})) <= read_args.REQUEST_CHAR_LIMIT - 300:
            wide.append(ch * 200 + f"{len(wide):06d}")
        resp = env.call(mode="as_of", logical_ids=wide, limit=1)
        assert resp.get("error") in (None, "request_too_large"), resp.get("error")


def test_qt23_request_size_unit_is_utf8_bytes():
    sample = {"mode": "history", "logical_ids": ["\uac00" * 10]}
    assert read_args.request_bytes(sample) == _request_bytes(sample)
