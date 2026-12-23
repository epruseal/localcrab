"""판정과 시간 해석의 참조 구현이다. 제품 코드와 따로 적은 두 함수를 시험이 기준값으로 쓴다(#808 계약 7.3절과 8.2절)."""

from __future__ import annotations

CONFLICT = "version_state_conflict"
REQUIRED = "version_precondition_required"


def decide(op: str, expected, state: dict, digest: str | None = None) -> str:
    """Reference decision of section 8.2.

    state["kind"] is "absent", "current" or "retracted". A current state has
    "epoch", "seq" (recorded_from_seq) and "digest". A retracted state has
    "epoch", "last_seq" (recorded_from_seq of the last state) and
    "retracted_seq" (recorded_to_seq of the last state).
    """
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


def resolve_local(text: str, zone: str):
    """Return (result, attrs). The value takes zone only when it has no offset."""
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    value = datetime.fromisoformat(text)
    if value.tzinfo is not None:
        return "accepted", {"time_zone_source": {"kind": "value"}}
    tz = ZoneInfo(zone)
    instants = []
    back = []
    for fold in (0, 1):
        utc = value.replace(tzinfo=tz, fold=fold).astimezone(UTC)
        instants.append(utc)
        back.append(utc.astimezone(tz).replace(tzinfo=None) == value)
    if instants[0] == instants[1] and back[0]:
        return "accepted", {"time_zone_source": {"kind": "source_declaration", "name": tz.key}}
    if back[0] and back[1]:
        return "time_zone_ambiguous", None
    if not back[0] and not back[1]:
        return "time_nonexistent", None
    return "unexpected", None
