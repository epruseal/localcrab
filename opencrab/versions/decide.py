"""기대 상태 판정(#808 계약 8.2절).

``state["kind"]``는 ``absent``, ``current``, ``retracted``다. 현재 상태는 ``epoch``, ``seq``(그 상태의
``recorded_from_seq``), ``digest``를 가진다. 철회 상태는 ``epoch``, ``last_seq``(마지막 상태의
``recorded_from_seq``), ``retracted_seq``(마지막 상태의 ``recorded_to_seq``)를 가진다.
판정 순서는 epoch 검사, 무쓰기 성공, 두 표다. 묶음 안 판본 키 중복은 호출자가 상태를 읽기 전에 거부한다.
"""

from __future__ import annotations

from typing import Any

CONFLICT = "version_state_conflict"
REQUIRED = "version_precondition_required"
DUPLICATE = "version_duplicate_in_batch"
REFUSALS = (CONFLICT, REQUIRED)


def decide(op: str, expected: Any, state: dict[str, Any], digest: str | None = None) -> str:
    kind = state["kind"]
    if isinstance(expected, dict) and expected.get("epoch") != state.get("epoch"):
        return CONFLICT
    if op == "record" and kind == "current" and digest == state["digest"]:
        return "unchanged"
    if expected is None:
        return "recorded" if op == "record" and kind == "absent" else REQUIRED
    if expected == "absent":
        return "recorded" if op == "record" and kind == "absent" else CONFLICT
    if op == "record":
        if "recorded_from_seq" in expected:
            ok = kind == "current" and expected["recorded_from_seq"] == state["seq"]
            return "corrected" if ok else CONFLICT
        ok = kind == "retracted" and expected.get("retracted_seq") == state["retracted_seq"]
        return "recorded" if ok else CONFLICT
    if "recorded_from_seq" not in expected:
        return CONFLICT
    n = expected["recorded_from_seq"]
    if kind == "current" and n == state["seq"]:
        return "retracted"
    if kind == "retracted" and n == state["last_seq"]:
        return "unchanged"
    return CONFLICT


def public_state(state: dict[str, Any]) -> dict[str, Any]:
    """``version_state_conflict`` 응답에 싣는 지금 저장 상태(14절)."""
    kind = state["kind"]
    if kind == "absent":
        return {"kind": "absent"}
    if kind == "current":
        return {"kind": "current", "epoch": state["epoch"], "recorded_from_seq": state["seq"],
                "state_digest": state["digest"]}
    return {"kind": "retracted", "epoch": state["epoch"], "retracted_seq": state["retracted_seq"]}
