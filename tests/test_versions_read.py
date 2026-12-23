"""판본 읽기 도구의 시점 조회 시험(#840, #809 계약 14.1절 Q-T01~Q-T06, Q-T20, Q-T21, Q-T22).

실제 저장소 클래스 위에서 판본 쓰기 함수로 합성 자료를 넣고 ``dispatch_tool``로 도구를 부른다.
기대값은 위치와 상태로 적는다. 자료는 ``tests/_version_read_cases.py``에 있고 등가 시험(Q-T12)이 같은
자료를 PostgreSQL에서 다시 읽는다.
"""

from __future__ import annotations

import pytest

from opencrab.versions import coords
from tests import _version_read_cases as cases
from tests._version_env import OTHER, event_item, law_item
from tests._version_read_env import FIXED_NOW_US, backend_params, open_env


def nosync() -> None:
    return None


@pytest.fixture(params=backend_params())
def env(request, tmp_path, monkeypatch):
    """두 백엔드(Q-T12). 쓰기는 SQLite에 하고 PostgreSQL 백엔드는 대역으로 옮겨 읽는다."""
    e = open_env(tmp_path, monkeypatch, request.param)
    yield e
    assert e.violations() == {}
    e.shutdown()


def run(env, case):
    return {name: env.call(**args) for name, args in case(env, nosync)}


def units(resp):
    return {(r["logical_id"], r["jurisdiction"]): r for r in resp["items"] if r["row"] == "unit"}


def cands(resp, logical_id=None):
    return [r for r in resp["items"] if r["row"] == "candidate" and (logical_id is None or r["logical_id"] == logical_id)]


def status(resp, logical_id, jurisdiction="KR"):
    return units(resp)[(logical_id, jurisdiction)]["status"]


def picked(resp, logical_id="law:L:art3"):
    return [c["state"]["valid_from"]["original"] if c["state"]["valid_from"] else None for c in cands(resp, logical_id)]


def day(text, zone="Asia/Seoul"):
    return coords.iso(coords.local_start_us(coords.parse_value(text).naive, zone))


# ---------------------------------------------------------------------------
# Q-T01: E-01 경계 직전, 당일, 직후
# ---------------------------------------------------------------------------


def test_qt01_e01_selects_exactly_one_version(env):
    got = run(env, cases.e01)
    expect = {"2026-06-30": "2026-01-01", "2026-06-30T23:59:59.999999+09:00": "2026-01-01",
              "2026-07-01": "2026-07-01", "2026-07-01T00:00:00+09:00": "2026-07-01",
              "2026-06-30T15:00:00Z": "2026-07-01", "2026-06-30T14:59:59Z": "2026-01-01"}
    for value, start in expect.items():
        resp = got[f"e01:{value}"]
        assert status(resp, "law:L:art3") == "selected", value
        assert picked(resp) == [start], value
        assert resp["total"] == 1 and resp["next_cursor"] is None and resp["page_truncated"] is False
    date = got["e01:2026-07-01"]
    assert date["valid_window"] == {"Asia/Seoul": {"from": day("2026-07-01"), "to": day("2026-07-02")}}
    assert date["tzdata_version"] and date["valid_at"]["precision"] == "day"
    assert date["valid_at_source"] == "given" and date["valid_at"]["original"] == "2026-07-01"
    instant = got["e01:2026-06-30T15:00:00Z"]
    assert list(instant["valid_window"]) == ["*"] and instant["tzdata_version"] is None
    assert instant["valid_window"]["*"]["from"] == "2026-06-30T15:00:00.000000Z"
    assert instant["valid_window"]["*"]["to"] == "2026-06-30T15:00:01.000000Z"


# ---------------------------------------------------------------------------
# Q-T02: E-11 조문별 시행일과 근거 종류
# ---------------------------------------------------------------------------


def test_qt02_e11_article_periods_and_basis(env):
    got = run(env, cases.e11)
    jun, aug = got["e11:jun"], got["e11:aug"]
    assert picked(jun, "law:L:art3") == ["2025-01-01"] and picked(jun, "law:L:art5") == ["2025-01-01"]
    assert status(jun, "law:L:art7") == "not_yet_effective"
    assert picked(aug, "law:L:art3") == ["2026-07-01"]
    assert picked(aug, "law:L:art5") == ["2025-01-01"]
    art7 = cands(aug, "law:L:art7")
    assert status(aug, "law:L:art7") == "selected" and art7[0]["state"]["basis_kind"] == "law_default_unchecked"
    assert cands(aug, "law:L:art3")[0]["state"]["basis_kind"] == "article_explicit"
    assert cands(aug, "law:L:art3")[0]["state"]["source_dates"] == {"promulgated": "2026-05-15"}


# ---------------------------------------------------------------------------
# Q-T03: E-04, E-05, E-06
# ---------------------------------------------------------------------------


def test_qt03_e04_future_version_is_not_current(env):
    got = run(env, cases.e04)
    cur = got["e04:current"]
    assert cur["valid_at_source"] == "current" and cur["valid_at"]["at"] == coords.iso(FIXED_NOW_US)
    assert picked(cur) == ["2026-01-01"]
    nye = units(cur)[("law:L:art9", "KR")]
    assert nye["status"] == "not_yet_effective" and nye["not_yet_effective"]["next_start"]["original"] == "2031-01-01"
    assert picked(got["e04:future"]) == ["2031-01-01"]


def test_qt03_e05_ended_gap_and_never_effective(env):
    got = run(env, cases.e05)
    for value in ("2025-12-31", "2025-12-31T23:59:59.999999+09:00"):
        resp = got[f"e05:{value}"]
        assert [status(resp, f"law:D:{n}") for n in (1, 2, 3)] == ["selected"] * 3
    for value in ("2026-01-01", "2026-01-01T00:00:00+09:00"):
        resp = got[f"e05:{value}"]
        d1, d2, d3 = (units(resp)[(f"law:D:{n}", "KR")] for n in (1, 2, 3))
        assert d1["status"] == "ended" and d1["ended"]["end_kinds"] == ["repealed"]
        assert d1["ended"]["at"]["original"] == "2026-01-01"
        assert d2["status"] == "ended" and d2["ended"]["end_kinds"] == ["expired"]
        assert d3["status"] == "gap" and d3["gap"]["next_start"] is None
        # ended의 종료 근거는 결과 단위 행 바로 뒤의 단위 근거 행이다.
        rows = resp["items"]
        after = rows[rows.index(d1) + 1]
        assert after["row"] == "evidence" and after["purpose"] == "end" and after["end_kind"] == "repealed"
        assert after["decided"] == "2025-12-01"
    resp = got["e05:2026-01-01"]
    n1, n2 = units(resp)[("law:N:1", "KR")], units(resp)[("law:N:2", "KR")]
    assert n1["status"] == n2["status"] == "ended"
    assert n2["ended"] == {"at": None, "end_kinds": ["never_effective"]} and n2["candidate_count"] == 0
    # 시행 전 폐지 판본 둘은 판본마다 결정 원자료, 날짜, end_kind를 단위 근거 행으로 낸다.
    rows = resp["items"]
    start = rows.index(n2)
    n2_ev = []
    for r in rows[start + 1:]:
        if r["row"] != "evidence":
            break
        n2_ev.append(r)
    assert sorted((r["decided"], r["end_kind"], r["purpose"]) for r in n2_ev) == [
        ("2025-11-01", "never_effective", "end"), ("2025-12-01", "never_effective", "end")]
    assert all(r["source_locator"]["source_digest"] for r in n2_ev)


def test_qt03_e06_gap_bounds(env):
    got = run(env, cases.e06)
    gap = units(got["e06:gap"])[("law:L:art3", "KR")]
    assert gap["status"] == "gap"
    assert gap["gap"]["previous_end"]["original"] == "2026-03-01"
    assert gap["gap"]["next_start"]["original"] == "2026-04-01"
    assert picked(got["e06:b"]) == ["2026-04-01"]


# ---------------------------------------------------------------------------
# Q-T04: E-02, E-03, E-03b와 B = 0의 세 경로
# ---------------------------------------------------------------------------


def test_qt04_e02_known_at_paths(env):
    got = run(env, cases.e02)
    assert status(got["e02:current"], "law:L:art3") == "selected"
    before = got["e02:before"]
    assert before["known_seq"] == 0 and before["known_at_source"] == "given"
    assert before["known_at"] == "2026-03-05T03:00:00.000000Z"
    assert before["known_at_original"] == "2026-03-05T12:00:00+09:00"
    assert [(r["logical_id"], r["jurisdiction"], r["status"]) for r in before["items"]] == [
        ("law:L:art3", None, "not_recorded")]
    assert before["total"] == 1
    assert status(got["e02:at-record"], "law:L:art3") == "selected"
    assert got["e02:list-before"]["items"] == [] and got["e02:list-before"]["total"] == 0
    seq0 = got["e02:seq0"]
    assert seq0["known_at"] is None and seq0["known_at_source"] == "seq" and seq0["known_seq"] == 0
    assert [r["status"] for r in seq0["items"]] == ["not_recorded"]
    assert got["e02:seq0-list"]["items"] == []


def test_qt04_empty_store_current_and_errors(env):
    resp = env.call(mode="as_of")
    assert resp["known_seq"] == 0 and resp["known_at_source"] == "current"
    assert resp["known_at"] == coords.iso(FIXED_NOW_US) and resp["items"] == [] and resp["total"] == 0
    assert env.call(mode="as_of", known_seq=-1, epoch="x")["error"] == "invalid_known_seq"
    assert env.call(mode="as_of", known_seq=0, epoch="other")["error"] == "epoch_mismatch"
    assert env.call(mode="as_of", known_seq=5, epoch=resp["epoch"])["error"] == "known_seq_in_future"


def test_qt04_e03_correction_boundaries_and_masking(env):
    out = cases.rec(env, nosync, law_item(**cases.A), law_item(**cases.B))
    a, b = (i["version_id"] for i in out["items"])
    first = env.call(mode="as_of", valid_at="2026-07-15", known_seq=1, epoch=cases.epoch(env))
    hist1 = env.call(mode="history", known_seq=1, epoch=cases.epoch(env))
    cases.rec(env, nosync, law_item(**{**cases.A, "valid_to": "2026-08-01"}, expected=cases.expected(env, a)),
              law_item(**{**cases.B, "valid_from": "2026-08-01"}, expected=cases.expected(env, b)))
    again = env.call(mode="as_of", valid_at="2026-07-15", known_seq=1, epoch=cases.epoch(env))
    assert again == first and [c["version_id"] for c in cands(again)] == [b]
    assert env.call(mode="history", known_seq=1, epoch=cases.epoch(env)) == hist1
    assert [c["version_id"] for c in cands(env.call(mode="as_of", valid_at="2026-07-15"))] == [a]
    full = env.call(mode="history")
    states = [r for r in full["items"] if r["row"] == "state"]
    assert full["total"] == 4 and len(states) == 4
    old = [s for s in states if s["state"]["recorded"]["from_seq"] == 1]
    assert all(s["state"]["recorded"]["to_seq"] == 2 and s["closed_by"] == "correction" for s in old)
    assert all(s["state_kind"] == "initial" for s in old)
    assert [s["state_kind"] for s in states if s["state"]["recorded"]["from_seq"] == 2] == ["correction"] * 2
    masked = [r for r in hist1["items"] if r["row"] == "state"]
    assert len(masked) == 2 and all(s["state"]["recorded"]["to"] is None for s in masked)
    assert all(s["closed_by"] is None for s in masked)


def test_qt04_e03b_gap(env):
    got = run(env, cases.e03b)
    gap = units(got["e03b"])[("law:L:art3", "KR")]
    assert gap["status"] == "gap" and gap["gap"]["previous_end"]["original"] == "2026-07-01"
    assert gap["gap"]["next_start"]["original"] == "2026-08-01"


# ---------------------------------------------------------------------------
# Q-T05: E-07~E-10b
# ---------------------------------------------------------------------------


def test_qt05_e07_unknown_and_not_applicable(env):
    got = run(env, cases.e07)
    aug = units(got["e07:aug"])[("law:L:art3", "KR")]
    assert aug["status"] == "indeterminate" and aug["reasons"] == ["unknown_boundary"]
    assert [c["indeterminate_reason"] for c in cands(got["e07:aug"])] == ["unknown_boundary"]
    may = got["e07:may"]
    assert status(may, "law:L:art3") == "indeterminate" and len(cands(may)) == 2
    assert sorted(c["inclusion"] for c in cands(may)) == ["definite", "indeterminate"]
    plain = got["e07:plain"]
    rows = [(r["logical_id"], r["status"]) for r in plain["items"] if r["row"] == "unit"]
    assert rows == [("law:L:art3", "indeterminate"), ("nowhere", "not_found"), ("plain", "not_applicable")]
    assert plain["total"] == 3


def test_qt05_e08_conflict_and_source_filter(env, monkeypatch):
    got = run(env, cases.e08)
    conflict = units(got["e08:conflict"])[("law:L:art3", "KR")]
    assert conflict["status"] == "conflict" and conflict["integrity_warning"] is None
    assert sorted(c["source_key"] for c in cands(got["e08:conflict"], "law:L:art3")) == ["src-X", "src-Y"]
    same = got["e08:conflict"]
    assert status(same, "law:S:1") == "selected" and len(cands(same, "law:S:1")) == 2
    only = got["e08:source"]
    assert status(only, "law:L:art3") == "selected" and [c["source_key"] for c in cands(only)] == ["src-X"] * 2


def test_qt05_e08_overlap_seed_is_conflict_with_warning(env, monkeypatch):
    name, args = cases.e08_overlap(env, nosync, monkeypatch)[0]
    unit = units(env.call(**args))[("law:L:art3", "KR")]
    assert unit["status"] == "conflict" and unit["integrity_warning"] == "overlap_in_unit"


def test_qt05_e09_precision(env):
    got = run(env, cases.e09)
    mid = got["e09:2026-03-15"]
    m1 = units(mid)[("law:M:1", "KR")]
    assert m1["status"] == "indeterminate" and m1["reasons"] == ["uncertain_boundary"]
    assert status(mid, "law:M:2") == "selected"
    assert status(got["e09:2026-04-01"], "law:M:1") == "selected"
    p = units(got["e09:2026-07-01"])[("law:P:1", "KR")]
    assert p["status"] == "indeterminate" and p["reasons"] == ["coarse_value"] and p["candidate_count"] == 2
    assert picked(got["e09:2026-07-01T11:00:00+09:00"], "law:P:1") == ["2026-01-01"]
    assert env.call(mode="as_of", valid_at="2026-07-01T00:00:00")["error"] == "time_zone_required"
    assert env.call(mode="as_of", known_at="2099-01-01T00:00:00Z")["error"] == "known_at_in_future"
    assert env.call(mode="as_of", known_at="2026-03-05")["error"] == "invalid_time_value"


def test_qt05_e10_conditions_and_parallel_keys(env):
    got = run(env, cases.e10)
    aug = got["e10:aug"]
    assert status(aug, "law:L:art3") == "conditional"
    cand = cands(aug, "law:L:art3")
    assert len(cand) == 1 and cand[0]["legal_applicability"] == "not_determined"
    cond = [r for r in aug["items"] if r["row"] == "evidence" and r["purpose"] == "condition"]
    assert len(cond) == 1 and (cond[0]["offset_bytes"], cond[0]["length_bytes"]) == (0, 7)
    assert status(aug, "law:G:1") == "conditional"
    assert sorted(c["parallel_key"] for c in cands(aug, "law:G:1")) == ['{"target":"a"}', '{"target":"b"}']
    assert status(aug, "law:G:2") == "conflict" and len(cands(aug, "law:G:2")) == 3
    jun = got["e10:jun"]
    assert status(jun, "law:L:art3") == "selected" and "legal_applicability" not in cands(jun, "law:L:art3")[0]


# ---------------------------------------------------------------------------
# Q-T06: P-01~P-06
# ---------------------------------------------------------------------------


def test_qt06_latest_end_rules(env):
    resp = run(env, cases.p_cases)["p:2026-06-01"]
    u = units(resp)
    assert u[("law:P:01", "KR")]["status"] == "ended"
    assert u[("law:P:01", "KR")]["ended"]["end_kinds"] == ["repealed"]
    assert u[("law:P:02", "KR")]["status"] == "gap" and u[("law:P:02", "KR")]["gap"]["next_start"] is None
    assert u[("law:P:03", "KR")]["ended"]["end_kinds"] == ["expired", "repealed"]
    assert u[("law:P:04", "KR")]["status"] == "gap"
    p5 = u[("law:P:05", "KR")]
    assert p5["status"] == "gap" and p5["gap"]["next_start"]["original"] == "2027-01-01"
    assert u[("law:P:06", "KR")]["status"] == "selected"


# ---------------------------------------------------------------------------
# Q-T20: 분과 초 정밀도
# ---------------------------------------------------------------------------


def test_qt20_minute_and_second_precision(env):
    got = run(env, cases.qt20)
    minute = units(got["qt20:2026-07-01T10:20+09:00"])[("law:L:art3", "KR")]
    assert minute["status"] == "indeterminate" and minute["reasons"] == ["coarse_value"]
    assert minute["candidate_count"] == 2
    assert picked(got["qt20:2026-07-01T10:20:30+09:00"]) == ["2026-07-01T10:20:30+09:00"]
    assert picked(got["qt20:2026-07-01T10:19+09:00"]) == ["2026-01-01"]
    assert picked(got["qt20:2026-07-01T10:20:29.999999+09:00"]) == ["2026-01-01"]
    assert picked(got["qt20:2026-07-01T10:20:30.000000+09:00"]) == ["2026-07-01T10:20:30+09:00"]


# ---------------------------------------------------------------------------
# Q-T21: 결과 단위 고정
# ---------------------------------------------------------------------------


def test_qt21_units_are_fixed_at_b(env):
    got = run(env, cases.qt21)
    lst = got["qt21:list"]
    assert list(units(lst)) == [("law:U:1", "KR")] and lst["total"] == 1
    direct = got["qt21:direct"]
    assert [(r["logical_id"], r["jurisdiction"], r["status"]) for r in direct["items"] if r["row"] == "unit"] == [
        ("law:U:1", "KR", "selected"), ("law:U:2", None, "not_recorded")]
    assert direct["total"] == 2


def test_qt21_traversal_keeps_first_page_units(env):
    cases.rec(env, nosync, law_item("law:U:1", "a"), law_item("law:U:3", "a"))
    ep = cases.epoch(env)
    first = env.call(mode="as_of", valid_at="2026-08-01", known_seq=1, epoch=ep, limit=1)
    cases.rec(env, nosync, law_item("law:U:1", "b", jurisdiction="AA"), law_item("law:U:2", "a"))
    pages = [first]
    while pages[-1]["next_cursor"]:
        pages.append(env.call(cursor=pages[-1]["next_cursor"], limit=1))
    got = [(r["logical_id"], r["jurisdiction"], r["row"]) for p in pages for r in p["items"]]
    assert [g for g in got if g[2] == "unit"] == [("law:U:1", "KR", "unit"), ("law:U:3", "KR", "unit")]
    assert all(p["total"] == 2 for p in pages)


# ---------------------------------------------------------------------------
# Q-T22: 여러 관할의 날짜 질의 재현
# ---------------------------------------------------------------------------


def test_qt22_two_zones_window_and_replay(env):
    from opencrab.versions.coords import DEFAULT_ZONES, ZoneProvider, set_zone_provider

    resp = run(env, cases.qt22)["qt22:list"]
    assert set(resp["valid_window"]) == {"America/New_York", "Asia/Seoul"}
    assert units(resp)[("law:Z:2", "US-NY")]["time_zone"] == "America/New_York"
    assert resp["valid_window"]["America/New_York"]["from"] == day("2026-03-01", "America/New_York")
    replay = {"mode": "as_of", "valid_window": resp["valid_window"], "known_seq": resp["known_seq"],
              "epoch": resp["epoch"]}
    again = env.call(**replay)
    assert [r.get("status") for r in again["items"]] == [r.get("status") for r in resp["items"]]
    assert again["valid_window"] == resp["valid_window"]
    # 시험 공급자로 서울 규칙을 바꾼다(9시간 대신 10시간). 사전 재질의는 같은 응답, 날짜 재질의는 다르다.
    from datetime import timedelta, timezone

    shifted = ZoneProvider(lambda n: timezone(timedelta(hours=10)) if n == "Asia/Seoul" else DEFAULT_ZONES.get(n),
                           lambda: "test-shifted")
    set_zone_provider(shifted)
    try:
        assert env.call(**replay)["items"] == again["items"]
        moved = env.call(mode="as_of", valid_at="2026-03-01")
        assert moved["valid_window"]["Asia/Seoul"] != resp["valid_window"]["Asia/Seoul"]
        assert moved["tzdata_version"] == "test-shifted"
    finally:
        set_zone_provider(None)
    missing = {k: v for k, v in resp["valid_window"].items() if k != "America/New_York"}
    assert env.call(mode="as_of", valid_window=missing)["error"] == "valid_window_zone_missing"


def test_stored_zone_missing_from_the_package_is_an_error_response(env, monkeypatch):
    """전에는 시스템 자료에만 있는 이름도 저장됐다. 날짜 질의는 예외가 아니라 오류 응답을 낸다(#982)."""
    from opencrab.versions import timevalue

    first = run(env, cases.qt22)["qt22:list"]
    names = timevalue._zone_names() - {"America/New_York"}
    monkeypatch.setattr(timevalue, "_zone_names", lambda: names)
    assert env.call(mode="as_of", valid_at="2026-03-01")["error"] == "invalid_time_zone"
    replay = env.call(mode="as_of", valid_window=first["valid_window"])
    assert replay["error"] == "invalid_time_zone"
    assert env.call(mode="as_of", valid_at="2026-03-01T00:00:00Z")["total"] == first["total"]


def test_qt22_second_zone_first_met_on_later_page(env):
    cases.rec(env, nosync, cases.zone_item("law:Z:1", "Asia/Seoul", version_key="a", valid_from="2026-03-01"),
              cases.zone_item("law:Z:2", "Europe/Paris", version_key="a", valid_from="2026-03-01",
                              jurisdiction="FR"))
    rows, pages = env.walk(1, mode="as_of", valid_at="2026-03-01")
    assert set(pages[0]["valid_window"]) == {"Asia/Seoul", "Europe/Paris"}
    assert all(p["valid_window"] == pages[0]["valid_window"] for p in pages)
    assert [r["status"] for r in rows if r["row"] == "unit"] == ["selected", "selected"]


@pytest.mark.parametrize(("zone", "value", "error"), [
    ("Pacific/Apia", "2011-12-30", "time_nonexistent"),
    ("America/Havana", "2020-11-01", "time_zone_ambiguous"),
])
def test_qt22_nonexistent_and_ambiguous_midnight(env, zone, value, error):
    cases.rec(env, nosync, cases.zone_item("law:Z:9", zone, version_key="a", valid_from="2010-01-01T00:00:00Z"))
    assert env.call(mode="as_of", valid_at=value)["error"] == error
    assert env.call(mode="timeline", axis="valid_from", range={"from": value, "time_zone": zone})["error"] == error


# ---------------------------------------------------------------------------
# 구현 판정 지적의 재현 시험
# ---------------------------------------------------------------------------


def test_withdrawn_jurisdiction_is_not_recorded_on_direct_and_absent_from_list(env):
    """6.4절. 철회된 판본만 가진 관할은 목록에서 빠지고 직접 지정이면 그 관할의 ``not_recorded``다."""
    cases.rec(env, nosync, law_item("law:W:1", "a", jurisdiction="KR"), law_item("law:W:1", "a", jurisdiction="US"))
    kr = env.scalar("SELECT version_id FROM versions WHERE logical_id = 'law:W:1' AND jurisdiction = 'KR'")
    cases.rec(env, nosync, cases.retract(law_item("law:W:1", "a", jurisdiction="KR"), cases.expected(env, kr)))
    direct = env.call(mode="as_of", logical_ids=["law:W:1"])
    assert [(r["jurisdiction"], r["status"]) for r in direct["items"] if r["row"] == "unit"] == [
        ("KR", "not_recorded"), ("US", "selected")]
    assert direct["total"] == 2
    listed = env.call(mode="as_of")
    assert [(r["jurisdiction"], r["status"]) for r in listed["items"] if r["row"] == "unit"] == [("US", "selected")]
    assert listed["total"] == 1


def test_query_start_time_is_fixed_before_scope(env, monkeypatch):
    """5.3절 1번. 질의 시작 시각은 트랜잭션을 연 뒤 다른 조회보다 먼저 정한다."""
    from opencrab.versions import read_tx

    cases.rec(env, nosync, law_item("law:T:1", "a", valid_from="2030-01-01T00:00:01Z"))
    clock = [FIXED_NOW_US]
    monkeypatch.setattr(coords, "now_us", lambda: clock[0])

    def tick(name):
        if name == "scope":
            clock[0] += 2_000_000

    read_tx.phase_hook = tick
    try:
        resp = env.call(mode="as_of")
    finally:
        read_tx.phase_hook = None
    assert resp["query_started_at"] == "2030-01-01T00:00:00.000000Z"
    assert status(resp, "law:T:1") == "not_yet_effective"


def test_calendar_edges_round_trip(env):
    """연도 네 자리 출력과 달력 범위. 응답의 valid_window를 다시 주면 같은 결과다."""
    cases.rec(env, nosync, law_item("law:Y:1", "a", valid_from={"kind": "unbounded"}))
    old = env.call(mode="as_of", valid_at="0999-12-31T10:00:00Z")
    assert old["valid_at"]["at"] == "0999-12-31T10:00:00.000000Z"
    assert old["valid_window"]["*"]["from"] == "0999-12-31T10:00:00.000000Z"
    again = env.call(mode="as_of", valid_window=old["valid_window"])
    assert "error" not in again and again["items"] == old["items"]


def test_expand_needs_only_zones_it_reads(env):
    """5.3절 3번. 읽지 않는 관할의 시간대는 valid_window에 없어도 된다."""
    cases.rec(env, nosync, cases.zone_item("law:Z:1", "Asia/Seoul", version_key="a", valid_from="2026-03-01"),
              cases.zone_item("law:Z:2", "America/New_York", version_key="a", valid_from="2026-03-01",
                              jurisdiction="US-NY"))
    seoul = {"Asia/Seoul": {"from": "2026-03-31T15:00:00.000000Z", "to": "2026-04-01T15:00:00.000000Z"}}
    plain = env.call(mode="as_of", logical_ids=["law:Z:1"], valid_window=seoul)
    expanded = env.call(mode="as_of", logical_ids=["law:Z:1"], valid_window=seoul, expand="content_edges")
    assert "error" not in plain and "error" not in expanded, expanded
    assert expanded["items"] == plain["items"]
    # 목록은 두 관할을 모두 읽으므로 없는 시간대를 거부한다.
    assert env.call(mode="as_of", valid_window=seoul)["error"] == "valid_window_zone_missing"


def test_range_match_reasons_and_open_boundary(env):
    """7.3절. 부분 교차의 사유와 반열린 구간의 끝."""
    cases.rec(env, nosync, event_item("coarse", event_at="2026-03-01T09:59Z", body="c"),
              law_item("law:U:1", "a", valid_from={"kind": "uncertain", "lo": "2026-03-01", "hi": "2026-04-01"}))
    part = env.call(mode="timeline", axis="event", range={"from": "2026-03-01T09:59:30Z"})
    assert [(r["range_match"], r.get("range_match_reason")) for r in part["items"]] == [
        ("indeterminate", "coarse_value")]
    edge = env.call(mode="timeline", axis="event", range={"from": "2026-03-01T10:00:00Z"})
    assert edge["items"] == [] and edge["total"] == 0
    inside = env.call(mode="timeline", axis="event", range={"from": "2026-03-01T09:59:00Z"})
    assert [(r["range_match"], r.get("range_match_reason")) for r in inside["items"]] == [("definite", None)]
    unc = env.call(mode="timeline", axis="valid_from", range={"from": "2026-03-15T00:00:00Z"})
    assert [(r["range_match"], r.get("range_match_reason")) for r in unc["items"]] == [
        ("indeterminate", "uncertain_boundary")]


def test_pack_not_ready_is_out_of_scope(env):
    """5.4절. 준비가 끝나지 않은 팩은 읽기 범위 밖이다."""
    cases.rec(env, nosync, law_item("law:R:1", "a"))
    env.record(cases.batch(law_item("law:R:2", "a"), pack=OTHER))
    assert env.call(mode="as_of")["total"] == 2
    with env.shared.unit_of_work() as conn:
        conn.execute("UPDATE packs SET status = 'partial' WHERE pack_id = ?", (OTHER,))
    resp = env.call(mode="as_of")
    assert resp["total"] == 1 and {r["logical_id"] for r in resp["items"]} == {"law:R:1"}
    direct = env.call(mode="as_of", logical_ids=["law:R:2"])
    assert [r["status"] for r in direct["items"]] == ["not_found"]
