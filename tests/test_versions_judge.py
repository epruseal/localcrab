"""판본 판정 순수 함수의 단위 시험(#840, #809 계약 6.1절, 6.2절, 6.5절, 7.3절, 8절).

정상, 경계, 오류를 본다. 두 형태의 동등(H-T18)은 ``test_versions_read_judge_sql.py``가 본다.
"""

from __future__ import annotations

import pytest

from opencrab.versions import judge
from opencrab.versions.judge import NEG_INF, Bound, Classified, Judged

Q0, Q1 = 100, 200


def v(us):
    return Bound("value", us)


def u(lo, hi):
    return Bound("uncertain", lo, hi)


UNB = Bound("unbounded")
UNK = Bound("unknown")


@pytest.mark.parametrize(("start", "end", "expected"), [
    (v(100), v(200), Classified("definite")),
    (v(50), v(300), Classified("definite")),
    (v(200), v(300), Classified("after")),
    (v(250), UNB, Classified("after")),
    (v(10), v(100), Classified("before")),
    (v(10), v(50), Classified("before")),
    (v(150), v(300), Classified("indeterminate", "coarse_value")),
    (v(10), v(150), Classified("indeterminate", "coarse_value")),
    (UNB, UNB, Classified("definite")),
    (UNK, UNB, Classified("indeterminate", "unknown_boundary")),
    (UNB, UNK, Classified("indeterminate", "unknown_boundary")),
    (u(10, 100), UNB, Classified("definite")),
    (u(10, 101), UNB, Classified("indeterminate", "uncertain_boundary")),
    (u(200, 300), UNB, Classified("after")),
    (UNB, u(200, 300), Classified("definite")),
    (UNB, u(50, 100), Classified("before")),
    (UNB, u(50, 101), Classified("indeterminate", "uncertain_boundary")),
    (UNK, u(50, 101), Classified("indeterminate", "unknown_boundary")),
    (v(150), u(50, 101), Classified("indeterminate", "uncertain_boundary")),
    # 반대편 확정 경계가 이미 배제하면 미상 경계가 있어도 제외한다(T-18).
    (UNK, v(100), Classified("before")),
    (v(200), UNK, Classified("after")),
])
def test_classify_table(start, end, expected):
    assert judge.classify(False, start, end, Q0, Q1) == expected


def test_classify_never_effective_wins():
    assert judge.classify(True, UNB, UNB, Q0, Q1) == Classified("never_effective")


def _j(vid, start, end, *, sk="s", pk="", digest="d", end_kind=None, never=False, cond=False):
    return Judged(vid, sk, pk, digest, start, end, end_kind, never, cond,
                  judge.classify(never, start, end, Q0, Q1))


def test_unit_status_selected_and_conflict():
    assert judge.unit_status([_j("a", v(0), UNB)]).status == "selected"
    over = judge.unit_status([_j("a", v(0), UNB), _j("b", v(50), UNB)])
    assert over.status == "conflict" and over.integrity_warning == "overlap_in_unit"
    par = judge.unit_status([_j("a", v(0), UNB, pk="x", digest="1"), _j("b", v(0), UNB, sk="t", pk="x", digest="2")])
    assert par.status == "conflict" and par.integrity_warning is None


def test_unit_status_indeterminate_and_conditional():
    st = judge.unit_status([_j("a", v(0), v(150)), _j("b", v(150), UNB, sk="t"), _j("c", UNK, UNB, sk="u")])
    assert st.status == "indeterminate" and st.reasons == ["coarse_value", "unknown_boundary"]
    assert [c.version_id for c in st.candidates] == ["a", "b", "c"]
    assert judge.unit_status([_j("a", v(0), UNB, pk="x"), _j("b", v(0), UNB, sk="t", pk="y")]).status == "conditional"
    assert judge.unit_status([_j("a", v(0), UNB, cond=True)]).status == "conditional"


def test_unit_status_without_candidates():
    assert judge.unit_status([]).status == "not_recorded"
    never = judge.unit_status([_j("b", None, None, never=True, end_kind="never_effective"),
                               _j("a", None, None, never=True, end_kind="never_effective")])
    assert never.status == "ended" and never.ended == {"at": None, "end_kinds": ["never_effective"]}
    assert never.ending_versions == ["a", "b"]
    gap = judge.unit_status([_j("a", v(0), v(50)), _j("b", v(300), UNB), _j("c", v(250), UNB, sk="t")])
    assert gap.status == "gap" and gap.gap == {"previous_end": v(50), "next_start": v(250)}
    nye = judge.unit_status([_j("a", v(300), UNB), _j("b", u(250, 400), UNB, sk="t")])
    assert nye.status == "not_yet_effective" and nye.not_yet_effective == {"next_start": u(250, 400)}


def test_unit_status_latest_end_decides_ended_or_gap():
    # P-01: 가장 늦은 종료가 표식을 가지면 ended다. 더 이른 표식 없는 종료는 상태를 바꾸지 않는다.
    p1 = judge.unit_status([_j("a", v(0), v(80), end_kind="repealed"), _j("b", v(0), v(60), sk="t")])
    assert p1.status == "ended" and p1.ended == {"at": v(80), "end_kinds": ["repealed"]}
    assert p1.ending_versions == ["a"]
    # P-02: 가장 늦은 종료에 표식이 없으면 gap이고 뒤 경계는 null이다.
    p2 = judge.unit_status([_j("a", v(0), v(60), end_kind="repealed"), _j("b", v(0), v(80), sk="t")])
    assert p2.status == "gap" and p2.gap == {"previous_end": v(80), "next_start": None}
    # P-03: 같은 시각 동률에 표식 없는 판본이 있으면 gap이다. 경계는 version_id 바이트 순서의 첫 판본이다.
    p3 = judge.unit_status([_j("b", v(0), v(80), end_kind="repealed"), _j("a", v(0), u(70, 80), sk="t")])
    assert p3.status == "gap" and p3.gap["previous_end"] == u(70, 80)
    # P-04: 같은 시각 두 표식이면 사유 둘이다.
    p4 = judge.unit_status([_j("a", v(0), v(80), end_kind="repealed"),
                            _j("b", v(0), v(80), sk="t", end_kind="expired")])
    assert p4.status == "ended" and p4.ended["end_kinds"] == ["expired", "repealed"]
    assert p4.ending_versions == ["a", "b"]


def test_unit_status_tie_uses_utf8_byte_order():
    # 비ASCII 판본 id. UTF-16 순서와 UTF-8 바이트 순서가 다른 두 문자다.
    a, b = "｡", "\U0001f600"
    st = judge.unit_status([_j(a, v(300), UNB, digest="1"), _j(b, u(300, 400), UNB, sk="t")])
    assert st.not_yet_effective == {"next_start": v(300) if a.encode() < b.encode() else u(300, 400)}


@pytest.mark.parametrize(("args", "expected"), [
    (("event", True, False, UNB, UNB), ("not_applicable", None)),
    (("valid", False, False, UNB, UNB), ("not_recorded", None)),
    (("valid", True, True, Bound(None), Bound(None)), ("never_effective", None)),
    (("valid", True, False, v(0), UNB), ("definite", None)),
    (("valid", True, False, v(0), v(50)), ("before", None)),
    (("valid", True, False, v(300), UNB), ("after", None)),
    (("valid", True, False, v(150), UNB), ("indeterminate", "coarse_value")),
])
def test_in_period(args, expected):
    assert judge.in_period(*args, Q0, Q1) == expected


@pytest.mark.parametrize(("a", "r", "expected"), [
    ((100, 200), (100, 200), "definite"),
    ((100, 200), (None, None), "definite"),
    ((100, 200), (150, None), "indeterminate"),
    ((100, 200), (None, 150), "indeterminate"),
    ((100, 200), (200, None), None),
    ((100, 200), (None, 100), None),
    ((NEG_INF, NEG_INF + 1), (None, 5), "definite"),
    ((NEG_INF, NEG_INF + 1), (0, None), None),
])
def test_range_match(a, r, expected):
    assert judge.range_match(a[0], a[1], r[0], r[1]) == expected


def test_valid_from_keys_and_interval():
    assert judge.valid_from_keys("unbounded", None, None) == (NEG_INF, NEG_INF)
    assert judge.valid_from_keys("value", 5, None) == (5, 5)
    assert judge.valid_from_keys("uncertain", 5, 9) == (5, 9)
    assert judge.valid_from_keys("unknown", None, None) is None
    assert judge.valid_from_keys(None, None, None) is None
    assert judge.valid_from_interval("value", 5, None) == (5, 6)
    assert judge.valid_from_interval("uncertain", 5, 9) == (5, 9)
    assert judge.valid_from_interval("unbounded", None, None) == (NEG_INF, NEG_INF + 1)


def test_state_kind():
    assert judge.state_kind(1, 1, False) == "initial"
    assert judge.state_kind(3, 1, True) == "correction"
    assert judge.state_kind(3, 1, False) == "restoration"


def test_accepts_python_form():
    window = {"*": (Q0, Q1)}
    state = {"never_effective": 0, "valid_from_kind": "value", "valid_from_us": 0, "valid_to_kind": "unbounded"}
    assert judge.accepts("doc:1", None, None, None, None, window)
    assert not judge.accepts("vrev:x", None, None, "valid", "Asia/Seoul", window)
    assert not judge.accepts("vrev:x", "vrev:x", None, "valid", "Asia/Seoul", window)
    assert judge.accepts("vrev:x", "vrev:x", {"never_effective": 0}, "event", None, window)
    assert judge.accepts("vrev:x", "vrev:x", state, "valid", "Asia/Seoul", window)
    assert not judge.accepts("vrev:x", "vrev:x", {**state, "valid_from_us": 300}, "valid", "Asia/Seoul", window)
    assert not judge.accepts("vrev:x", "vrev:x", state, "valid", "Asia/Seoul", {"Europe/Paris": (Q0, Q1)})
    with pytest.raises(ValueError):
        judge.acceptance_condition("x", "edge", b_param=":b", window_sql="SELECT 1")
