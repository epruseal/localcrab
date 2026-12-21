"""Reduced probe for the #809 read contract (docs/issue-809-point-in-time-query.md).

Part A checks the reference status rule of section 6 of the design. It is a
pure function over version periods. It runs the #806 examples and the new
#809 examples (several no-overlap units in one result unit) with
counterexamples. It also checks minute and second valid_at as the whole
unit (T-19) and the response for the sequence bound 0.

Part B checks the timeline read of section 7 on stand-in tables. It runs the
same keyset query on SQLite and, with --pg-url, on PostgreSQL. It checks that
a paged walk at a fixed sequence bound B returns the full control list with
no gap and no duplicate, also when rows are added, corrected and retracted
between pages. It checks the range filter, the unknown tail group, the total,
the pack scope and the byte order of text tie keys. It also checks the
bound 0, a pack move between pages, result units fixed at B and the
permission join. The two backends must give the same rows.

Part C prints query plans for the keyset query at a synthetic size. It does
not judge the plans.

The probe does not open a product store. SQLite runs in a new temporary
directory. PostgreSQL runs in a new schema that the probe drops at the end.
Each case prints "ok" or "MISMATCH". Any MISMATCH gives exit code 1.
"""

# The upper-case names follow the version names of the #806 examples (A, B, E-03 t1, ...).
# ruff: noqa: N802, N806

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

SEOUL = ZoneInfo("Asia/Seoul")
MIN_US = -(2**63)
# Sort sentinel for an unbounded start. It stays inside both integer types as a literal.
UNBOUNDED_SORT = -(2**62)


def us(dt: datetime) -> int:
    delta = dt.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def day(text: str) -> int:
    """Start of a calendar day in Asia/Seoul, as UTC microseconds (T-13)."""
    y, m, d = (int(p) for p in text.split("-"))
    return us(datetime(y, m, d, tzinfo=SEOUL))


def day_window(text: str) -> tuple[int, int]:
    y, m, d = (int(p) for p in text.split("-"))
    start = datetime(y, m, d, tzinfo=SEOUL)
    return us(start), us(start + timedelta(days=1))


def instant(text: str) -> tuple[int, int]:
    """An instant query value is the one-microsecond window [q, q + 1)."""
    q = us(datetime.fromisoformat(text))
    return q, q + 1


def report(tag: str, rows) -> int:
    bad = 0
    for name, observed, expected in rows:
        status = "ok" if observed == expected else "MISMATCH"
        bad += status != "ok"
        print(f"[{tag}] {status} {name}: {observed}" + ("" if status == "ok" else f" (expected {expected})"))
    return bad


# --- Part A: status rule ------------------------------------------------------


def V(name, start, end, *, source="src-X", parallel="", body=None, end_kind=None,
      never=False, condition=False):
    """A version state at the resolved bound B.

    start and end are ("value", us), ("uncertain", lo, hi), ("unknown",) or
    ("unbounded",). Dates use day().
    """
    return {
        "name": name, "start": start, "end": end, "source": source, "parallel": parallel,
        "body": body if body is not None else name, "end_kind": end_kind,
        "never": never, "condition": condition,
    }


def val(text):
    return ("value", day(text))


UNB = ("unbounded",)
UNK = ("unknown",)


def _start_side(b, q0, q1):
    kind = b[0]
    if kind == "unbounded":
        return "in"
    if kind == "unknown":
        return "unknown"
    if kind == "value":
        f = b[1]
        return "in" if f <= q0 else ("after" if f >= q1 else "partial")
    lo, hi = b[1], b[2]
    return "in" if hi <= q0 else ("after" if lo >= q1 else "uncertain")


def _end_side(b, q0, q1):
    kind = b[0]
    if kind == "unbounded":
        return "in"
    if kind == "unknown":
        return "unknown"
    if kind == "value":
        t = b[1]
        return "in" if t >= q1 else ("before" if t <= q0 else "partial")
    lo, hi = b[1], b[2]
    return "in" if lo >= q1 else ("before" if hi <= q0 else "uncertain")


REASON = {"unknown": "unknown_boundary", "uncertain": "uncertain_boundary", "partial": "coarse_value"}


def classify(versions, window, *, source=None):
    """Reference status rule (design section 6). Returns a comparable tuple."""
    q0, q1 = window
    rows = [v for v in versions if source is None or v["source"] == source]
    if not rows:
        return ("not_recorded",)
    live = [v for v in rows if not v["never"]]
    if not live:
        return ("ended", "never_effective")
    definite, indeterminate, before, after = [], [], [], []
    for v in live:
        s, e = _start_side(v["start"], q0, q1), _end_side(v["end"], q0, q1)
        if s == "after":
            after.append(v)
        elif e == "before":
            before.append(v)
        elif s == "in" and e == "in":
            definite.append(v)
        else:
            sides = {s, e}
            reason = next(REASON[k] for k in ("unknown", "uncertain", "partial") if k in sides)
            indeterminate.append((v, reason))
    candidates = definite + [v for v, _ in indeterminate]
    if candidates:
        by_unit: dict = {}
        for v in definite:
            by_unit.setdefault((v["source"], v["parallel"]), []).append(v["name"])
        integrity = any(len(names) > 1 for names in by_unit.values())
        by_key: dict = {}
        for v in definite:
            by_key.setdefault(v["parallel"], set()).add(v["body"])
        names = tuple(sorted(v["name"] for v in candidates))
        if integrity or any(len(bodies) > 1 for bodies in by_key.values()):
            return ("conflict", names) + (("integrity_warning",) if integrity else ())
        if indeterminate:
            return ("indeterminate", names, tuple(sorted({r for _, r in indeterminate})))
        if len(by_key) > 1 or any(v["condition"] for v in candidates):
            return ("conditional", names)
        return ("selected", names, tuple(sorted({v["source"] for v in definite})))

    def upper(b):
        return b[1] if b[0] == "value" else b[2]

    def lower(b):
        return b[1]

    if before and after:
        return ("gap", max(upper(v["end"]) for v in before), min(lower(v["start"]) for v in after))
    if after:
        return ("not_yet_effective", min(lower(v["start"]) for v in after))
    last = max(upper(v["end"]) for v in before)
    tied = [v for v in before if upper(v["end"]) == last]
    if all(v["end_kind"] for v in tied):
        return ("ended", last, tuple(sorted({v["end_kind"] for v in tied})))
    return ("gap", last, None)


def part_a() -> int:
    rows = []
    A = V("A", val("2026-01-01"), val("2026-07-01"))
    B = V("B", val("2026-07-01"), UNB)
    # E-01
    for q, exp in [
        (day_window("2026-06-30"), "A"), (instant("2026-06-30T23:59:59.999999+09:00"), "A"),
        (day_window("2026-07-01"), "B"), (instant("2026-07-01T00:00:00+09:00"), "B"),
        (instant("2026-06-30T15:00:00+00:00"), "B"), (instant("2026-06-30T14:59:59+00:00"), "A"),
    ]:
        rows.append((f"E-01 {q}", classify([A, B], q), ("selected", (exp,), ("src-X",))))
    # E-03 and E-03b: the state sets at two bounds are given directly.
    A2 = V("A", val("2026-01-01"), val("2026-08-01"))
    B2 = V("B", val("2026-08-01"), UNB)
    rows.append(("E-03 known t1", classify([A, B], day_window("2026-07-15")), ("selected", ("B",), ("src-X",))))
    rows.append(("E-03 known t2", classify([A2, B2], day_window("2026-07-15")), ("selected", ("A",), ("src-X",))))
    rows.append(("E-03b only B corrected", classify([A, B2], day_window("2026-07-15")),
                 ("gap", day("2026-07-01"), day("2026-08-01"))))
    # E-04
    A4 = V("A", val("2026-01-01"), val("2027-01-01"))
    C4 = V("C", val("2027-01-01"), UNB)
    rows.append(("E-04 now in 2026", classify([A4, C4], instant("2026-12-15T12:00:00+09:00")),
                 ("selected", ("A",), ("src-X",))))
    rows.append(("E-04 2027-01-02", classify([A4, C4], day_window("2027-01-02")), ("selected", ("C",), ("src-X",))))
    rows.append(("E-04 L-9 only future", classify([C4], instant("2026-12-15T12:00:00+09:00")),
                 ("not_yet_effective", day("2027-01-01"))))
    # E-05
    D = V("D", val("2025-01-01"), val("2026-01-01"), end_kind="repealed")
    rows.append(("E-05 2025-12-31", classify([D], day_window("2025-12-31")), ("selected", ("D",), ("src-X",))))
    rows.append(("E-05 2026-01-01", classify([D], day_window("2026-01-01")),
                 ("ended", day("2026-01-01"), ("repealed",))))
    rows.append(("E-05 end instant", classify([D], instant("2026-01-01T00:00:00+09:00")),
                 ("ended", day("2026-01-01"), ("repealed",))))
    De = dict(D, end_kind="expired")
    rows.append(("E-05 expired", classify([De], day_window("2026-01-01")), ("ended", day("2026-01-01"), ("expired",))))
    Dn = dict(D, end_kind=None)
    rows.append(("E-05 no marker", classify([Dn], day_window("2026-01-01")), ("gap", day("2026-01-01"), None)))
    N = V("N", None, None, never=True)
    rows.append(("E-05 never_effective only", classify([N], day_window("2026-05-01")), ("ended", "never_effective")))
    # E-06
    A6 = V("A", val("2026-01-01"), val("2026-03-01"))
    B6 = V("B", val("2026-04-01"), UNB)
    rows.append(("E-06 gap", classify([A6, B6], day_window("2026-03-15")),
                 ("gap", day("2026-03-01"), day("2026-04-01"))))
    rows.append(("E-06 B start", classify([A6, B6], day_window("2026-04-01")), ("selected", ("B",), ("src-X",))))
    # E-07
    U = V("U", UNK, UNB)
    rows.append(("E-07 08-01", classify([U, A], day_window("2026-08-01")),
                 ("indeterminate", ("U",), ("unknown_boundary",))))
    rows.append(("E-07 05-01", classify([U, A], day_window("2026-05-01")),
                 ("indeterminate", ("A", "U"), ("unknown_boundary",))))
    # E-08
    A8 = V("A", val("2026-01-01"), UNB, source="src-X", body="x")
    A8y = V("A'", val("2026-01-01"), UNB, source="src-Y", body="y")
    A8s = V("A'", val("2026-01-01"), UNB, source="src-Y", body="x")
    rows.append(("E-08 body differs", classify([A8, A8y], day_window("2026-02-01")), ("conflict", ("A", "A'"))))
    rows.append(("E-08 source src-X", classify([A8, A8y], day_window("2026-02-01"), source="src-X"),
                 ("selected", ("A",), ("src-X",))))
    rows.append(("E-08 same body", classify([A8, A8s], day_window("2026-02-01")),
                 ("selected", ("A", "A'"), ("src-X", "src-Y"))))
    A8o = V("A2", val("2026-01-15"), UNB, source="src-X", body="x")
    rows.append(("E-08 same unit overlap read", classify([A8, A8o], day_window("2026-02-01")),
                 ("conflict", ("A", "A2"), "integrity_warning")))
    # E-09
    M = V("M", ("uncertain", day("2026-03-01"), day("2026-04-01")), UNB)
    rows.append(("E-09 M 03-15", classify([M], day_window("2026-03-15")),
                 ("indeterminate", ("M",), ("uncertain_boundary",))))
    rows.append(("E-09 M 04-01", classify([M], day_window("2026-04-01")), ("selected", ("M",), ("src-X",))))
    M2 = V("M2", ("value", day("2026-03-01")), UNB)
    rows.append(("E-09 M2 03-15", classify([M2], day_window("2026-03-15")), ("selected", ("M2",), ("src-X",))))
    noon = us(datetime(2026, 7, 1, 12, tzinfo=SEOUL))
    P = V("P", val("2026-01-01"), ("value", noon))
    Q = V("Q", ("value", noon), UNB)
    rows.append(("E-09 P Q day", classify([P, Q], day_window("2026-07-01")),
                 ("indeterminate", ("P", "Q"), ("coarse_value",))))
    rows.append(("E-09 P Q 11:00", classify([P, Q], instant("2026-07-01T11:00:00+09:00")),
                 ("selected", ("P",), ("src-X",))))
    # T-25: uncertain start, value end
    T25 = V("T", ("uncertain", day("2026-03-01"), day("2026-04-01")), val("2026-03-15"))
    rows.append(("T-25 03-20 excluded", classify([T25], day_window("2026-03-20")), ("gap", day("2026-03-15"), None)))
    rows.append(("T-25 03-10", classify([T25], day_window("2026-03-10")),
                 ("indeterminate", ("T",), ("uncertain_boundary",))))
    # E-10, E-10b
    Bc = dict(B, condition=True)
    rows.append(("E-10 08-01", classify([A, Bc], day_window("2026-08-01")), ("conditional", ("B",))))
    rows.append(("E-10 06-01", classify([A, Bc], day_window("2026-06-01")), ("selected", ("A",), ("src-X",))))
    G = V("G", val("2026-07-01"), UNB, parallel="k=a", body="g")
    H = V("H", val("2026-07-01"), UNB, parallel="k=b", body="h")
    G2 = V("G'", val("2026-07-01"), UNB, parallel="k=a", body="g2", source="src-Y")
    rows.append(("E-10b G H", classify([G, H], day_window("2026-08-01")), ("conditional", ("G", "H"))))
    rows.append(("E-10b G H G'", classify([G, H, G2], day_window("2026-08-01")), ("conflict", ("G", "G'", "H"))))
    # E-11
    A3 = V("A3", val("2025-01-01"), val("2026-07-01"))
    B3 = V("B3", val("2026-07-01"), UNB)
    A5 = V("A5", val("2025-01-01"), val("2027-01-01"))
    B5 = V("B5", val("2027-01-01"), UNB)
    rows.append(("E-11 art3 06-01", classify([A3, B3], day_window("2026-06-01")), ("selected", ("A3",), ("src-X",))))
    rows.append(("E-11 art3 08-01", classify([A3, B3], day_window("2026-08-01")), ("selected", ("B3",), ("src-X",))))
    rows.append(("E-11 art5 08-01", classify([A5, B5], day_window("2026-08-01")), ("selected", ("A5",), ("src-X",))))
    # #809 examples: several no-overlap units in one result unit (P-01..P-05)
    X = V("X", val("2025-01-01"), val("2026-01-01"), end_kind="repealed")
    Y = V("Y", val("2025-01-01"), val("2025-06-01"), source="src-Y")
    rows.append(("P-01 latest end has marker", classify([X, Y], day_window("2026-02-01")),
                 ("ended", day("2026-01-01"), ("repealed",))))
    Yl = V("Y", val("2025-01-01"), val("2026-03-01"), source="src-Y")
    rows.append(("P-02 latest end has no marker", classify([X, Yl], day_window("2026-04-01")),
                 ("gap", day("2026-03-01"), None)))
    Yt = V("Y", val("2025-01-01"), val("2026-01-01"), source="src-Y", end_kind="expired")
    rows.append(("P-03 tie with two markers", classify([X, Yt], day_window("2026-02-01")),
                 ("ended", day("2026-01-01"), ("expired", "repealed"))))
    Yu = dict(Yt, end_kind=None)
    rows.append(("P-04 tie with one unmarked", classify([X, Yu], day_window("2026-02-01")),
                 ("gap", day("2026-01-01"), None)))
    Gx = V("G", val("2025-01-01"), val("2026-01-01"), parallel="k=a", end_kind="repealed")
    Hx = V("H", val("2026-07-01"), UNB, parallel="k=b")
    rows.append(("P-05 ended key and future key", classify([Gx, Hx], day_window("2026-03-01")),
                 ("gap", day("2026-01-01"), day("2026-07-01"))))
    rows.append(("P-06 never plus live", classify([N, A], day_window("2026-03-01")), ("selected", ("A",), ("src-X",))))
    # Round 2, finding 1: minute and second valid_at are the whole unit (T-19).
    switch = us(datetime(2026, 7, 1, 10, 20, 30, tzinfo=SEOUL))
    Am = V("A", val("2026-01-01"), ("value", switch))
    Bm = V("B", ("value", switch), UNB)
    rows.append(("minute valid_at with a switch inside the minute",
                 classify([Am, Bm], unit_window("2026-07-01T10:20+09:00")),
                 ("indeterminate", ("A", "B"), ("coarse_value",))))
    rows.append(("second valid_at with the switch at its start",
                 classify([Am, Bm], unit_window("2026-07-01T10:20:30+09:00")), ("selected", ("B",), ("src-X",))))
    rows.append(("control: minute valid_at before the switch minute",
                 classify([Am, Bm], unit_window("2026-07-01T10:19+09:00")), ("selected", ("A",), ("src-X",))))
    rows.append(("control: microsecond valid_at is one instant",
                 classify([Am, Bm], unit_window("2026-07-01T10:20:29.999999+09:00")),
                 ("selected", ("A",), ("src-X",))))
    rows.append(("counterexample: round 1 one-microsecond rule on the minute value",
                 classify([Am, Bm], instant("2026-07-01T10:20:00+09:00")), ("selected", ("A",), ("src-X",))))
    # Round 2, finding 11: "latest loaded" counterexample with different record sequences.
    # A first recorded at seq 1, B at seq 2, both corrected at seq 3 (E-03 t2 shape).
    first_seq = {"A": 1, "B": 2}
    latest_loaded = max(first_seq, key=first_seq.get)
    rows.append(("reference on corrected A and B picks", classify([A2, B2], day_window("2026-07-15"))[1], ("A",)))
    rows.append(("counterexample: latest first-recorded version picks", latest_loaded, "B"))
    # Round 2 and 3, finding 7: the response known_at on the three paths to B = 0.
    given = "2026-01-01T00:00:00+09:00"
    now = us(datetime(2026, 12, 15, 9, 0, tzinfo=SEOUL))
    rows.append(("known_seq 0 renders known_at", render_known("seq", 0, MIN_US), (None, "seq")))
    rows.append(("given known_at before the first record keeps the given value",
                 render_known("given", 0, MIN_US, given=given), (given, "given")))
    rows.append(("omitted known_at on an empty store keeps now_r",
                 render_known("current", 0, MIN_US, now=now), (plain_render(now), "current")))
    rows.append(("control: known_seq 1 renders known_at", render_known("seq", 1, day("2026-03-01")),
                 ("2026-02-28T15:00:00+00:00", "seq")))
    rows.append(("negative known_seq", check_known_seq(-1), "invalid_known_seq"))
    rows.append(("counterexample: plain conversion of the seq 0 time", plain_render(MIN_US), "OverflowError"))
    # Round 3, finding 3: as_of row keys resume at every boundary.
    rows += row_key_cases()
    # Round 3, finding 10: the boundary object of tied ends comes from the first version id.
    Ta = V("T-b", val("2026-01-01"), ("value", day("2026-03-01")), end_kind="repealed")
    Tb = V("T-a", val("2026-01-01"), ("uncertain", day("2026-02-01"), day("2026-03-01")), end_kind="repealed")
    rows.append(("tied ends report the boundary of the first version id", tie_representative([Ta, Tb]), "T-a"))
    # v4: findings 1 to 4 of round 3.
    rows += request_size_cases() + direct_id_cases() + never_effective_cases() + version_ref_cases()
    return report("status", rows)


# Stand-in for QUERY_RESPONSE_CHAR_BUDGET (#511) and an example REQUEST_CHAR_LIMIT below it (design 5.1).
RESPONSE_BUDGET = 500_000
REQUEST_CHAR_LIMIT = 100_000
ROW_MAX = 20_000  # a generous stand-in for the largest bounded row


def cursor_chars(request: dict) -> int:
    body = json.dumps({"v": 1, "request": request, "B": 2**62, "epoch": "e" * 64, "digest": "d" * 64,
                       "key": ["k" * 400] * 8}, separators=(",", ":"))
    return len(base64.urlsafe_b64encode(body.encode()))


def check_request(request: dict) -> str:
    size = len(json.dumps(request, separators=(",", ":")))
    return "request_too_large" if size > REQUEST_CHAR_LIMIT else "ok"


def request_size_cases():
    many = {"mode": "timeline", "axis": "event", "pack_ids": [f"{i:04d}" + "p" * 196 for i in range(2000)]}
    under = {"mode": "timeline", "axis": "event", "pack_ids": [f"{i:04d}" + "p" * 196 for i in range(480)]}
    return [
        ("counterexample: 2000 long pack_ids make the cursor larger than the budget",
         cursor_chars(many) > RESPONSE_BUDGET, True),
        ("request over REQUEST_CHAR_LIMIT is rejected", check_request(many), "request_too_large"),
        ("control: request under the limit is accepted", check_request(under), "ok"),
        ("request under the limit, its cursor and one row fit the budget",
         2 * cursor_chars(under) + ROW_MAX <= RESPONSE_BUDGET, True),
    ]


def direct_rows(mode: str, ids, *, dedupe=True):
    """Rows for direct ids in an empty scope (design 5.4 and 6.4)."""
    keys = sorted(set(ids)) if dedupe else sorted(ids)
    return [((x, ""), 0) for x in keys] if mode == "as_of" else []


def direct_id_cases():
    ids = ["law:X", "law:X", "law:Y"]

    def walk_keys(rows):
        out, last = [], None
        while True:
            page = [r for r in rows if last is None or r > last][:1]
            if not page:
                return out
            out += page
            last = page[-1]

    dup = direct_rows("as_of", ids, dedupe=False)
    return [
        ("as_of direct ids are a set", [r[0][0] for r in direct_rows("as_of", ids)], ["law:X", "law:Y"]),
        ("as_of page size 1 walk over the set keeps every row", len(walk_keys(direct_rows("as_of", ids))), 2),
        ("counterexample: duplicate ids lose a row on a strict key resume", len(walk_keys(dup)) < len(dup), True),
        ("history gives no stand-in rows", direct_rows("history", ids), []),
        ("timeline gives no stand-in rows", direct_rows("timeline", ids), []),
    ]


def never_effective_cases():
    # Two versions repealed before effect by different sources and dates (#806 section 6 condition b).
    versions = [("ver:n1", "src-A", "2026-02-01", "repealed"), ("ver:n2", "src-B", "2026-03-01", "withdrawn")]
    end_rows = [((vid, "end", 0), {"source": src, "source_date": d, "end_kind": k}) for vid, src, d, k in versions]
    kept = sorted((r[1]["source"], r[1]["source_date"], r[1]["end_kind"]) for r in end_rows)
    # Round 3 shape: one source_dates value on the unit row, from the first version id.
    unit_dates = [min(versions, key=lambda v: v[0].encode())[2]]
    return [
        ("end evidence rows keep each source, date and end_kind", kept,
         [("src-A", "2026-02-01", "repealed"), ("src-B", "2026-03-01", "withdrawn")]),
        ("counterexample: one unit-level date drops the other decision date", unit_dates, ["2026-02-01"]),
    ]


def version_ref(states, content: str, bound: int):
    """Design 10.2: the latest state up to B that pointed to the content, with current use.

    states: (recorded_from_seq, recorded_to_seq or None, content_id).
    """
    seen = [s for s in states if s[2] == content and s[0] <= bound]
    if not seen:
        return None
    latest = max(seen, key=lambda s: s[0])
    open_at_b = latest[1] is None or latest[1] > bound
    return latest[0], (latest[1] if not open_at_b else None), open_at_b


def version_ref_cases():
    corrected = [(1, 3, "vrev:C1"), (3, None, "vrev:C2")]
    retracted = [(1, 4, "vrev:C1")]
    reused = [(1, 3, "vrev:C1"), (3, 5, "vrev:C2"), (5, None, "vrev:C1")]
    open_at_b = [s for s in corrected if s[2] == "vrev:C1" and s[0] <= 6 and (s[1] is None or s[1] > 6)]
    return [
        ("corrected content: latest state and not in current use", version_ref(corrected, "vrev:C1", 6), (1, 3, False)),
        ("counterexample: open states at B for corrected content are empty", open_at_b, []),
        ("retracted content: latest state and not in current use", version_ref(retracted, "vrev:C1", 6), (1, 4, False)),
        ("reused content: the newest state is in current use", version_ref(reused, "vrev:C1", 6), (5, None, True)),
        ("before the correction the end is masked", version_ref(corrected, "vrev:C1", 2), (1, None, True)),
        ("content not pointed to before B", version_ref(corrected, "vrev:C2", 2), None),
    ]


def as_of_rows(units):
    """Rows of one as_of page in output order, each with its design 6.3 key.

    units: list of (unit_key, unit_evidence, candidates); candidates are
    (version_id, evidence, edges) and edges are (relation, to_id, jurisdictions).
    """
    rows = []
    for unit, unit_ev, cands in units:
        rows.append(((unit, 0), ("unit", unit)))
        for vid, purpose, ordinal in unit_ev:
            rows.append(((unit, 1, vid, purpose, ordinal), ("unit_evidence", vid, purpose, ordinal)))
        for vid, evidence, edges in cands:
            rows.append(((unit, 2, vid, 0), ("candidate", vid)))
            for purpose, ordinal in evidence:
                rows.append(((unit, 2, vid, 1, purpose, ordinal), ("evidence", vid, purpose, ordinal)))
            for relation, to_id, jurisdictions in edges:
                for j in jurisdictions:
                    rows.append(((unit, 2, vid, 2, relation, to_id, j), ("edge", vid, relation, to_id, j)))
    return rows


def resume_all(rows, key_of, limit=1):
    """Page through rows in output order. Each page starts after the last cursor key."""
    out, last = [], None
    while True:
        page = [r for r in rows if last is None or key_of(r) > last][:limit]
        if not page:
            return [r[1] for r in out]
        out += page
        last = key_of(page[-1])


def row_key_cases():
    units = [
        (("law:1", "kr"), [("ver:x", "end", 0)], [
            ("ver:a", [("basis", 0), ("condition", 0)], [("cites", "law:9", ["kr", "us"])]),
            ("ver:b", [("basis", 0)], [("cites", "law:8", ["kr"]), ("refers", "vrev:1", [None])]),
        ]),
        (("law:2", "kr"), [], [("ver:c", [], [])]),
    ]
    rows = as_of_rows(units)
    expected = [r[1] for r in rows]

    def fixed(r):
        return tuple("" if p is None else p for p in r[0])

    def kind_first(r):
        # Round 2 cursor key: unit key, then the row kind, then the row's own key.
        kind = {"unit": 0, "unit_evidence": 1, "candidate": 2, "evidence": 3, "edge": 4}[r[1][0]]
        return (r[0][0], kind) + tuple("" if p is None else p for p in r[1][1:])

    lost = [r for r in expected if r not in resume_all(rows, kind_first)]
    return [
        ("as_of output order equals the row key order", [r[1] for r in sorted(rows, key=fixed)], expected),
        ("as_of resume at every row boundary equals one read", resume_all(rows, fixed), expected),
        ("as_of resume with page size 3 equals one read", resume_all(rows, fixed, limit=3), expected),
        ("counterexample: unit key then row kind loses the second candidate", ("candidate", "ver:b") in lost, True),
    ]


def tie_representative(ended):
    def upper(b):
        return b[1] if b[0] == "value" else b[2]

    last = max(upper(v["end"]) for v in ended)
    tied = [v for v in ended if upper(v["end"]) == last]
    return min(tied, key=lambda v: v["name"].encode())["name"]


def unit_window(text: str) -> tuple[int, int]:
    """A minute, second or microsecond valid_at as its precision unit (T-19)."""
    dt = datetime.fromisoformat(text)
    clock = text.split("T", 1)[1]
    if "." in clock:
        step = timedelta(microseconds=1)
    elif clock[:8].count(":") == 2:
        step = timedelta(seconds=1)
    else:
        step = timedelta(minutes=1)
    return us(dt), us(dt + step)


def render_known(path: str, seq: int, recorded_us: int, *, given=None, now=None):
    """Response known_at and its source on the three paths (design 5.3 step 2)."""
    if path == "given":
        return given, "given"
    if path == "current":
        return plain_render(now), "current"
    if seq == 0:
        return None, "seq"
    return plain_render(recorded_us), "seq"


def plain_render(value_us: int) -> str:
    try:
        return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=value_us)).isoformat()
    except OverflowError:
        return "OverflowError"


def check_known_seq(seq: int) -> str:
    return "invalid_known_seq" if seq < 0 else "ok"


# --- Part B: timeline keyset on stand-in tables --------------------------------


DDL = [
    "CREATE TABLE {s}record_tx (seq BIGINT PRIMARY KEY, recorded_us BIGINT NOT NULL UNIQUE)",
    "CREATE TABLE {s}versions (version_id TEXT PRIMARY KEY, logical_id TEXT NOT NULL, pack_id TEXT NOT NULL,"
    " axis_kind TEXT NOT NULL, first_recorded_seq BIGINT NOT NULL, jurisdiction TEXT)",
    "CREATE TABLE {s}packs (pack_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, visibility TEXT NOT NULL,"
    " status TEXT NOT NULL, incarnation BIGINT NOT NULL, member_gen BIGINT NOT NULL)",
    "CREATE TABLE {s}logical_targets (logical_id TEXT PRIMARY KEY, pack_id TEXT NOT NULL, axis_kind TEXT NOT NULL,"
    " first_recorded_seq BIGINT NOT NULL)",
    "CREATE TABLE {s}graph_nodes (node_id TEXT PRIMARY KEY, pack_id TEXT NOT NULL)",
    "CREATE TABLE {s}result_units (logical_id TEXT NOT NULL, jurisdiction TEXT NOT NULL,"
    " PRIMARY KEY (logical_id, jurisdiction))",
    "CREATE TABLE {s}version_states (version_id TEXT NOT NULL, recorded_from_seq BIGINT NOT NULL,"
    " recorded_to_seq BIGINT, event_kind TEXT, event_us BIGINT, event_end_us BIGINT,"
    " valid_from_kind TEXT, valid_from_us BIGINT, valid_from_hi_us BIGINT,"
    " PRIMARY KEY (version_id, recorded_from_seq))",
    "CREATE INDEX {s}ix_states_event ON {s2}version_states (event_us, event_end_us, version_id{c})",
    "CREATE INDEX {s}ix_versions_first ON {s2}versions (first_recorded_seq, version_id)",
    "CREATE INDEX {s}ix_states_valid ON {s2}version_states (valid_from_us, version_id{c})",
]


INSERT_VERSION = ("INSERT INTO {p}versions (version_id, logical_id, pack_id, axis_kind, first_recorded_seq,"
                  " jurisdiction) VALUES (?, ?, ?, ?, ?, ?)")


class DB:
    """Thin wrapper over one connection with the dialect differences."""

    def __init__(self, conn, kind: str, prefix: str):
        self.conn, self.kind, self.p = conn, kind, prefix
        self.ph = "?" if kind == "sqlite" else "%s"
        self.coll = "BINARY" if kind == "sqlite" else '"C"'

    def q(self, sql: str) -> str:
        return sql.replace("?", self.ph).replace("{p}", self.p)

    def run(self, sql: str, args=()):
        cur = self.conn.cursor()
        cur.execute(self.q(sql), args)
        try:
            return cur.fetchall()
        except Exception:
            return []

    def begin(self):
        if self.kind == "sqlite":
            self.conn.execute("BEGIN")

    def commit(self):
        self.conn.commit()


class Writer:
    """Stand-in version writer: one sequence and one record time per call."""

    def __init__(self, db: DB, start_us: int):
        self.db, self.seq, self.clock = db, 0, start_us
        db.run("INSERT INTO {p}record_tx VALUES (?, ?)", (0, MIN_US))

    def tx(self):
        self.seq += 1
        self.clock += 60_000_000
        self.db.run("INSERT INTO {p}record_tx VALUES (?, ?)", (self.seq, self.clock))
        return self.seq

    def event(self, seq, vid, logical, pack, ev_from, ev_to, kind="value", jurisdiction="kr"):
        self.db.run(INSERT_VERSION, (vid, logical, pack, "event", seq, jurisdiction))
        self.db.run(
            "INSERT INTO {p}version_states (version_id, recorded_from_seq, event_kind, event_us, event_end_us)"
            " VALUES (?, ?, ?, ?, ?)", (vid, seq, kind, ev_from, ev_to))

    def valid(self, seq, vid, logical, pack, kind, f, hi=None, jurisdiction="kr"):
        self.db.run(INSERT_VERSION, (vid, logical, pack, "valid", seq, jurisdiction))
        self.db.run(
            "INSERT INTO {p}version_states (version_id, recorded_from_seq, valid_from_kind, valid_from_us,"
            " valid_from_hi_us) VALUES (?, ?, ?, ?, ?)", (vid, seq, kind, f, hi))

    def correct_event(self, seq, vid, ev_from, ev_to):
        self.db.run("UPDATE {p}version_states SET recorded_to_seq = ? WHERE version_id = ?"
                    " AND recorded_to_seq IS NULL", (seq, vid))
        self.db.run(
            "INSERT INTO {p}version_states (version_id, recorded_from_seq, event_kind, event_us, event_end_us)"
            " VALUES (?, ?, 'value', ?, ?)", (vid, seq, ev_from, ev_to))

    def retract(self, seq, vid):
        self.db.run("UPDATE {p}version_states SET recorded_to_seq = ? WHERE version_id = ?"
                    " AND recorded_to_seq IS NULL", (seq, vid))


def axis_sql(axis: str):
    """Group, sort keys and the axis filter for one timeline axis (design 7.2)."""
    if axis == "event":
        grp = "CASE WHEN s.event_kind = 'value' THEN 0 ELSE 1 END"
        k1, k2 = "COALESCE(s.event_us, 0)", "COALESCE(s.event_end_us, 0)"
        return grp, k1, k2, "v.axis_kind = 'event'"
    if axis == "valid":
        grp = "CASE WHEN s.valid_from_kind IN ('value', 'uncertain', 'unbounded') THEN 0 ELSE 1 END"
        k1 = f"CASE WHEN s.valid_from_kind = 'unbounded' THEN {UNBOUNDED_SORT} ELSE COALESCE(s.valid_from_us, 0) END"
        k2 = (f"CASE WHEN s.valid_from_kind = 'unbounded' THEN {UNBOUNDED_SORT} "
              "WHEN s.valid_from_kind = 'uncertain' THEN s.valid_from_hi_us ELSE COALESCE(s.valid_from_us, 0) END")
        return grp, k1, k2, "v.axis_kind = 'valid'"
    # A bare integer in ORDER BY is a column position, so the constant keys are expressions.
    zero = "(v.first_recorded_seq * 0)"
    return zero, "v.first_recorded_seq", zero, "1 = 1"


def timeline_where(db: DB, axis: str, bound: int, packs, rng):
    grp, k1, k2, axis_pred = axis_sql(axis)
    marks = ",".join(db.ph for _ in packs) or "NULL"
    where = [
        f"v.pack_id IN ({marks})", axis_pred,
        f"s.recorded_from_seq <= {db.ph}",
        f"(s.recorded_to_seq IS NULL OR s.recorded_to_seq > {db.ph})",
    ]
    args = list(packs) + [bound, bound]
    match, match_args = "'definite'", []
    if rng is not None:
        r0, r1 = rng
        if axis == "event":
            where.append(f"({grp}) = 0 AND s.event_us < {db.ph} AND s.event_end_us > {db.ph}")
            args += [r1, r0]
            match = (f"CASE WHEN s.event_us >= {db.ph} AND s.event_end_us <= {db.ph} "
                     "THEN 'definite' ELSE 'indeterminate' END")
            match_args = [r0, r1]
        elif axis == "recorded":
            where.append(f"(SELECT t.recorded_us FROM {db.p}record_tx t WHERE t.seq = v.first_recorded_seq)"
                         f" >= {db.ph} AND (SELECT t.recorded_us FROM {db.p}record_tx t"
                         f" WHERE t.seq = v.first_recorded_seq) < {db.ph}")
            args += [r0, r1]
        else:
            # Design 7.3: the start interval [a0, a1); unbounded is a point at minus infinity.
            a0 = f"CASE WHEN s.valid_from_kind = 'unbounded' THEN {UNBOUNDED_SORT} ELSE s.valid_from_us END"
            a1 = (f"CASE WHEN s.valid_from_kind = 'unbounded' THEN {UNBOUNDED_SORT + 1}"
                  " WHEN s.valid_from_kind = 'uncertain' THEN s.valid_from_hi_us ELSE s.valid_from_us + 1 END")
            where.append(f"({grp}) = 0 AND ({a0}) < {db.ph}")
            args.append(r1)
            if r0 is not None:
                where.append(f"({a1}) > {db.ph}")
                args.append(r0)
                match = f"CASE WHEN ({a0}) >= {db.ph} AND ({a1}) <= {db.ph} THEN 'definite' ELSE 'indeterminate' END"
                match_args = [r0, r1]
            else:
                match = f"CASE WHEN ({a1}) <= {db.ph} THEN 'definite' ELSE 'indeterminate' END"
                match_args = [r1]
    return grp, k1, k2, " AND ".join(where), args, match, match_args


def timeline_page(db: DB, axis: str, bound: int, packs, *, desc=False, after=None, limit=2, rng=None):
    grp, k1, k2, where, args, match, match_args = timeline_where(db, axis, bound, packs, rng)
    # Sort key (design 7.2): group, two axis keys, then the version id in UTF-8 byte order.
    vid = f"s.version_id COLLATE {db.coll}"
    key = f"({grp}), ({k1}), ({k2}), {vid}"
    if after is not None:
        g, a1, a2, a3 = after
        op = "<" if desc else ">"
        where += (f" AND (({grp}) > {db.ph} OR (({grp}) = {db.ph} AND "
                  f"(({k1}), ({k2}), {vid}) {op} ({db.ph}, {db.ph}, {db.ph})))")
        args += [g, g, a1, a2, a3]
    d = " DESC" if desc else ""
    order = f"({grp}), ({k1}){d}, ({k2}){d}, {vid}{d}"
    sql = (f"SELECT v.version_id, {key}, {match} FROM {db.p}versions v JOIN {db.p}version_states s"
           f" ON s.version_id = v.version_id WHERE {where} ORDER BY {order} LIMIT {limit}")
    return db.run(sql, match_args + args)


def timeline_total(db: DB, axis: str, bound: int, packs, rng=None):
    _, _, _, where, args, _, _ = timeline_where(db, axis, bound, packs, rng)
    sql = (f"SELECT count(*) FROM {db.p}versions v JOIN {db.p}version_states s"
           f" ON s.version_id = v.version_id WHERE {where}")
    return db.run(sql, args)[0][0]


def unknown_total(db: DB, bound: int, packs):
    marks = ",".join(db.ph for _ in packs)
    sql = (f"SELECT count(*) FROM {db.p}versions v JOIN {db.p}version_states s ON s.version_id = v.version_id"
           f" WHERE v.pack_id IN ({marks}) AND v.axis_kind = 'event' AND s.event_kind = 'unknown'"
           f" AND s.recorded_from_seq <= {db.ph} AND (s.recorded_to_seq IS NULL OR s.recorded_to_seq > {db.ph})")
    return db.run(sql, list(packs) + [bound, bound])[0][0]


def valid_unknown_total(db: DB, bound: int, packs):
    grp, _, _, axis_pred = axis_sql("valid")
    marks = ",".join(db.ph for _ in packs)
    sql = (f"SELECT count(*) FROM {db.p}versions v JOIN {db.p}version_states s ON s.version_id = v.version_id"
           f" WHERE v.pack_id IN ({marks}) AND {axis_pred} AND ({grp}) = 1"
           f" AND s.recorded_from_seq <= {db.ph} AND (s.recorded_to_seq IS NULL OR s.recorded_to_seq > {db.ph})")
    return db.run(sql, list(packs) + [bound, bound])[0][0]


def walk(db, axis, bound, packs, *, desc=False, limit=2, between=None, rng=None):
    out, after, pages = [], None, 0
    while True:
        page = timeline_page(db, axis, bound, packs, desc=desc, after=after, limit=limit, rng=rng)
        pages += 1
        if not page:
            return out
        out += [(r[0], r[-1]) if rng is not None else r[0] for r in page]
        last = page[-1]
        after = tuple(last[1:5])
        if between and pages == 1:
            between()


def seed(db: DB):
    """E-12 events, ties, an unknown event, coarse events, other pack rows."""
    t = lambda hm: us(datetime(2026, 3, 1, int(hm[:2]), int(hm[3:]), tzinfo=SEOUL))  # noqa: E731
    minute = 60_000_000
    w = Writer(db, us(datetime(2026, 3, 1, 9, 0, tzinfo=SEOUL)))
    db.begin()
    s1 = w.tx()
    w.event(s1, "ver:e1", "evt:e1", "pk", t("10:00"), t("10:00") + minute)
    s2 = w.tx()
    w.event(s2, "ver:e2", "evt:e2", "pk", t("10:05"), t("10:05") + minute)
    s3 = w.tx()
    w.event(s3, "ver:e0", "evt:e0", "pk", t("09:50"), t("09:50") + minute)
    s4 = w.tx()
    # Tie: two events at the same minute, one at second precision inside it.
    w.event(s4, "ver:t2", "evt:t2", "pk", t("10:05"), t("10:05") + minute)
    w.event(s4, "ver:t1", "evt:t1", "pk", t("10:05"), t("10:05") + minute)
    w.event(s4, "ver:ts", "evt:ts", "pk", t("10:05"), t("10:05") + 1_000_000)
    # Coarse event: the whole day.
    d0, d1 = day_window("2026-03-01")
    w.event(s4, "ver:cd", "evt:cd", "pk", d0, d1)
    # Unknown event time.
    w.event(s4, "ver:un", "evt:un", "pk", None, None, kind="unknown")
    # Another pack that the reader may not read.
    w.event(s4, "ver:o1", "evt:o1", "other", t("09:00"), t("09:00") + minute)
    # Valid axis rows.
    w.valid(s4, "ver:va", "law:3", "pk", "value", day("2026-07-01"))
    w.valid(s4, "ver:vb", "law:3", "pk", "uncertain", day("2026-03-01"), day("2026-04-01"))
    w.valid(s4, "ver:vc", "law:4", "pk", "unbounded", None)
    w.valid(s4, "ver:vd", "law:5", "pk", "unknown", None)
    w.valid(s4, "ver:ve", "law:6", "pk", "never_effective", None)
    s5 = w.tx()
    # Event time correction of e1 to 09:45, before e0 (W-T07b analogue).
    w.correct_event(s5, "ver:e1", t("09:45"), t("09:45") + minute)
    db.commit()
    return w, t, minute


def part_b(db: DB, tag: str):
    rows, outputs = [], {}
    w, t, minute = seed(db)
    B1 = w.seq
    packs = ["pk"]
    ev_asc = walk(db, "event", B1, packs)
    outputs["ev_asc"] = ev_asc
    rows.append(("event asc order", ev_asc,
                 ["ver:cd", "ver:e1", "ver:e0", "ver:ts", "ver:e2", "ver:t1", "ver:t2", "ver:un"]))
    ev_desc = walk(db, "event", B1, packs, desc=True)
    outputs["ev_desc"] = ev_desc
    rows.append(("event desc keeps unknown last", ev_desc,
                 ["ver:t2", "ver:t1", "ver:e2", "ver:ts", "ver:e0", "ver:e1", "ver:cd", "ver:un"]))
    rows.append(("event total equals walk", timeline_total(db, "event", B1, packs), len(ev_asc)))
    rows.append(("other pack never appears", "ver:o1" in ev_asc + ev_desc, False))
    rec = walk(db, "recorded", B1, packs)
    outputs["rec"] = rec
    rows.append(("recorded asc keeps first record slot of corrected e1", rec[:3], ["ver:e1", "ver:e2", "ver:e0"]))
    val_asc = walk(db, "valid", B1, packs)
    outputs["val"] = val_asc
    rows.append(("valid asc: unbounded, uncertain, value, then unknown and never_effective", val_asc,
                 ["ver:vc", "ver:vb", "ver:va", "ver:vd", "ver:ve"]))
    val_desc = walk(db, "valid", B1, packs, desc=True)
    outputs["val_desc"] = val_desc
    rows.append(("valid desc keeps the unknown group last", val_desc,
                 ["ver:va", "ver:vb", "ver:vc", "ver:ve", "ver:vd"]))
    # v4, finding 8: valid_from range [03-15, 07-01) and an open lower end, both directions, page size 1.
    vr = (day("2026-03-15"), day("2026-07-01"))
    for desc in (False, True):
        got = walk(db, "valid", B1, packs, rng=vr, limit=1, desc=desc)
        rows.append((f"valid range keeps the crossing uncertain start only (desc={desc})", got,
                     [("ver:vb", "indeterminate")]))
    open_lo = (None, day("2026-07-02"))
    vo = walk(db, "valid", B1, packs, rng=open_lo, limit=1)
    outputs["valid_open"] = vo
    rows.append(("valid range with an open lower end includes the unbounded start", vo,
                 [("ver:vc", "definite"), ("ver:vb", "definite"), ("ver:va", "definite")]))
    rows.append(("valid range desc with an open lower end", walk(db, "valid", B1, packs, rng=open_lo, limit=1, desc=True),
                 [("ver:va", "definite"), ("ver:vb", "definite"), ("ver:vc", "definite")]))
    rows.append(("valid range total", timeline_total(db, "valid", B1, packs, open_lo), 3))
    rows.append(("valid unknown_total counts unknown and never_effective", valid_unknown_total(db, B1, packs), 2))
    rec_desc = walk(db, "recorded", B1, packs, desc=True)
    outputs["rec_desc"] = rec_desc
    rows.append(("recorded desc is the reverse of asc", rec_desc, list(reversed(rec))))
    clock = dict(db.run("SELECT seq, recorded_us FROM {p}record_tx"))
    rec_rng = walk(db, "recorded", B1, packs, rng=(clock[2], clock[4]))
    outputs["rec_rng"] = rec_rng
    rows.append(("recorded range [seq 2 time, seq 4 time)", rec_rng,
                 [("ver:e2", "definite"), ("ver:e0", "definite")]))
    rows.append(("recorded range total", timeline_total(db, "recorded", B1, packs, (clock[2], clock[4])), 2))
    # Past bound: before the e1 correction (E-12 known_at 10:20 analogue).
    B_before = B1 - 1
    past = walk(db, "event", B_before, packs)
    rows.append(("bound before correction keeps e1 at its old slot after e0",
                 past.index("ver:e1") > past.index("ver:e0"), True))
    rows.append(("bound after correction puts e1 before e0", ev_asc.index("ver:e1") < ev_asc.index("ver:e0"), True))
    # Range filter on the event axis: [09:40, 10:05).
    rng = (t("09:40"), t("10:05"))
    ranged = walk(db, "event", B1, packs, rng=rng, limit=2)
    outputs["ranged"] = ranged
    rows.append(("event range keeps coarse day as indeterminate", ranged,
                 [("ver:cd", "indeterminate"), ("ver:e1", "definite"), ("ver:e0", "definite")]))
    rows.append(("range total", timeline_total(db, "event", B1, packs, rng), 3))
    rows.append(("unknown excluded from range and counted", unknown_total(db, B1, packs), 1))
    # Mid-walk changes: a late event, a correction and a retraction after page 1.
    control = walk(db, "event", B1, packs, limit=100)

    def between():
        db.begin()
        s = w.tx()
        w.event(s, "ver:late", "evt:late", "pk", t("09:40"), t("09:40") + minute)
        w.correct_event(s, "ver:e2", t("09:30"), t("09:30") + minute)
        w.retract(s, "ver:t1")
        db.commit()

    paged = walk(db, "event", B1, packs, limit=2, between=between)
    rows.append(("paged walk at fixed B equals control", paged, control))
    rows.append(("paged walk has no duplicate", len(paged) == len(set(paged)), True))
    B2 = w.seq
    fresh = walk(db, "event", B2, packs)
    outputs["fresh"] = fresh
    rows.append(("fresh walk sees corrected e2 and the late event first", fresh[:4],
                 ["ver:cd", "ver:e2", "ver:late", "ver:e1"]))
    rows.append(("fresh walk drops retracted t1", "ver:t1" in fresh, False))
    rows.append(("total at B1 unchanged after later writes", timeline_total(db, "event", B1, packs), len(control)))
    rewalk = walk(db, "event", B1, packs, limit=2)
    rows.append(("re-walk at B1 after later writes equals control", rewalk, control))
    # Counterexample: page 1 at B1, the rest at the newest bound B2.
    first = timeline_page(db, "event", B1, packs, limit=2)
    late_bound = [r[0] for r in first] + walk_from(db, "event", B2, packs, tuple(first[-1][1:5]))
    rows.append(("counterexample: moving B between pages differs from both snapshots",
                 late_bound in (control, fresh), False))
    # Byte order of text tie keys: version ids that differ only by non-ASCII bytes.
    db.begin()
    s = w.tx()
    for vid in ("ver:Z", "ver:a", "ver:é", "ver:가"):
        w.event(s, vid, "evt:" + vid, "pk", t("11:00"), t("11:00") + minute)
    db.commit()
    ties = [v for v in walk(db, "event", w.seq, packs, limit=100) if v in ("ver:Z", "ver:a", "ver:é", "ver:가")]
    outputs["ties"] = ties
    rows.append(("text tie order is UTF-8 byte order", ties,
                 sorted(["ver:Z", "ver:a", "ver:é", "ver:가"], key=lambda x: x.encode())))
    rows += scope_checks(db, w, t, minute, outputs)
    return report(tag, rows), outputs


# --- Part B, round 2: bound 0, pack moves, result units, scope -----------------


def resolve_bound(db: DB, known_us: int) -> int:
    """B for a known_at value: the last sequence recorded at or before it (#807 S-03)."""
    return db.run("SELECT max(seq) FROM {p}record_tx WHERE recorded_us <= ?", (known_us,))[0][0]


def pack_gens(db: DB, packs):
    marks = ",".join(db.ph for _ in packs)
    sql = f"SELECT pack_id, incarnation, member_gen FROM {db.p}packs WHERE pack_id IN ({marks}) ORDER BY pack_id"
    return [tuple(r) for r in db.run(sql, list(packs))]


def move(db: DB, w: Writer, vid: str, src: str, dst: str):
    """Stand-in U3 move: one transaction moves the row and bumps both pack generations."""
    db.begin()
    w.tx()
    db.run("UPDATE {p}versions SET pack_id = ? WHERE version_id = ?", (dst, vid))
    db.run("UPDATE {p}packs SET member_gen = member_gen + 1 WHERE pack_id IN (?, ?)", (src, dst))
    db.commit()


FAMILIES = {"fam-ab": ["pa", "pb"], "fam-none": []}


def readable(db: DB, caller: str):
    sql = ("SELECT pack_id FROM {p}packs WHERE status = 'ready' AND (owner_id = ? OR visibility <> 'private')"
           " ORDER BY pack_id")
    return [r[0] for r in db.run(sql, (caller,))]


def resolve_scope(db: DB, caller: str, pack_ids=None, family=None):
    """Design 5.4: the pack_selection union rule, then the permission predicate in the same transaction."""
    members = FAMILIES[family] if family is not None else []
    requested = list(pack_ids or []) + members
    if family is not None and not requested:
        return []
    scope = readable(db, caller)
    return scope if not requested else [p for p in scope if p in requested]


def scope_digest(db: DB, packs) -> str:
    """Cursor value for the pack set (design 9.1): one digest, not the list."""
    return hashlib.sha256(repr(pack_gens(db, packs) if packs else []).encode()).hexdigest()


def checked_walk(db: DB, bound: int, caller: str, *, pack_ids=None, family=None, check=True, between=None):
    """Event walk whose cursor stores the scope digest and rebuilds the scope on each page (design 9.2)."""
    packs = resolve_scope(db, caller, pack_ids, family)
    digest = scope_digest(db, packs)
    out, after, pages = [], None, 0
    while True:
        if check and scope_digest(db, resolve_scope(db, caller, pack_ids, family)) != digest:
            return "cursor_stale:pack_changed"
        page = timeline_page(db, "event", bound, packs, after=after, limit=2) if packs else []
        pages += 1
        if not page:
            return out
        out += [r[0] for r in page]
        after = tuple(page[-1][1:5])
        if between and pages == 1:
            between()


def units_at(db: DB, logical: str, bound: int, packs):
    """Result units of a logical id at B, from versions first recorded at or before B (design 6.3)."""
    marks = ",".join(db.ph for _ in packs)
    sql = (f"SELECT DISTINCT v.jurisdiction FROM {db.p}versions v WHERE v.logical_id = {db.ph}"
           f" AND v.axis_kind = 'valid' AND v.first_recorded_seq <= {db.ph} AND v.pack_id IN ({marks})"
           f" AND {ALIVE} ORDER BY v.jurisdiction")
    return [r[0] for r in db.run(sql, [logical, bound] + list(packs) + [bound, bound])]


# A version has a recorded state at B (design 6.4: units with only retracted versions drop out).
ALIVE = ("EXISTS (SELECT 1 FROM {p}version_states s WHERE s.version_id = v.version_id"
         " AND s.recorded_from_seq <= ? AND (s.recorded_to_seq IS NULL OR s.recorded_to_seq > ?))")


def lookup(db: DB, logical: str, bound: int, packs):
    """as_of rows for one direct logical id (design 6.4)."""
    if not packs:
        return [("not_found", None)]
    marks = ",".join(db.ph for _ in packs)
    row = db.run(f"SELECT axis_kind FROM {db.p}logical_targets WHERE logical_id = {db.ph} AND pack_id IN ({marks})",
                 [logical] + list(packs))
    if not row:
        node = db.run(f"SELECT 1 FROM {db.p}graph_nodes WHERE node_id = {db.ph} AND pack_id IN ({marks})",
                      [logical] + list(packs))
        return [("not_applicable", None)] if node else [("not_found", None)]
    if row[0][0] == "event":
        return [("not_applicable", None)]
    units = units_at(db, logical, bound, packs)
    return [("unit", j) for j in units] if units else [("not_recorded", None)]


def list_units(db: DB, bound: int, packs):
    """as_of list units: valid-axis versions first recorded at or before B (design 6.4)."""
    if not packs:
        return []
    marks = ",".join(db.ph for _ in packs)
    sql = (f"SELECT DISTINCT v.logical_id COLLATE {db.coll} AS lid, v.jurisdiction COLLATE {db.coll} AS jur"
           f" FROM {db.p}versions v WHERE v.axis_kind = 'valid'"
           f" AND v.first_recorded_seq <= {db.ph} AND v.pack_id IN ({marks}) AND {ALIVE} ORDER BY lid, jur")
    return [tuple(r) for r in db.run(sql, [bound] + list(packs) + [bound, bound])]


def scoped_versions(db: DB, caller: str, packs):
    """One statement: the requested packs and the full read permission (design 5.4)."""
    marks = ",".join(db.ph for _ in packs)
    sql = (f"SELECT v.version_id FROM {db.p}versions v JOIN {db.p}packs p ON p.pack_id = v.pack_id"
           f" WHERE v.pack_id IN ({marks}) AND p.status = 'ready'"
           f" AND (p.owner_id = {db.ph} OR p.visibility <> 'private') ORDER BY v.version_id")
    return [r[0] for r in db.run(sql, list(packs) + [caller])]


def set_visibility(db: DB, pack: str, visibility: str):
    db.begin()
    db.run("UPDATE {p}packs SET visibility = ? WHERE pack_id = ?", (visibility, pack))
    db.commit()


def scope_checks(db: DB, w: Writer, t, minute, outputs):
    rows = []
    # Finding 7: a known_at before the first record resolves to B = 0.
    rows.append(("known_at before the first record resolves to B 0",
                 resolve_bound(db, day("2026-01-01")), 0))
    rows.append(("timeline total at B 0", timeline_total(db, "event", 0, ["pk"]), 0))
    seq0_us = db.run("SELECT recorded_us FROM {p}record_tx WHERE seq = 0")[0][0]
    rows.append(("known_seq 0 response known_at", render_known("seq", 0, seq0_us), (None, "seq")))
    first_us = db.run("SELECT recorded_us FROM {p}record_tx WHERE seq = 1")[0][0]
    rows.append(("control: known_at at the first record resolves to B 1", resolve_bound(db, first_us), 1))
    # Finding 2: pack moves between pages.
    db.begin()
    for pid, owner, vis in (("pa", "u1", "public"), ("pb", "u1", "public"), ("pp", "u2", "private"),
                            ("pd", "u1", "public")):
        db.run("INSERT INTO {p}packs VALUES (?, ?, ?, 'ready', 1, 1)", (pid, owner, vis))
    s = w.tx()
    for i, vid in enumerate(("ver:m1", "ver:m2", "ver:m3", "ver:m4")):
        w.event(s, vid, "evt:" + vid, "pa", t("12:00") + i * minute, t("12:00") + (i + 1) * minute)
    w.event(s, "ver:n1", "evt:n1", "pb", t("12:30"), t("12:30") + minute)
    w.event(s, "ver:p1", "evt:p1", "pp", t("12:40"), t("12:40") + minute)
    for i, vid in enumerate(("ver:d1", "ver:d2", "ver:d3")):
        w.event(s, vid, "evt:" + vid, "pd", t("12:50") + i * minute, t("12:50") + (i + 1) * minute)
    db.commit()
    Bm = w.seq
    stale = "cursor_stale:pack_changed"
    control = walk(db, "event", Bm, ["pa"], limit=100)
    rows.append(("move control list", control, ["ver:m1", "ver:m2", "ver:m3", "ver:m4"]))
    rows.append(("control: checked walk without a move equals control",
                 checked_walk(db, Bm, "u1", pack_ids=["pa"]), control))
    lost = checked_walk(db, Bm, "u1", pack_ids=["pa"], check=False,
                        between=lambda: move(db, w, "ver:m3", "pa", "pb"))
    outputs["move_lost"] = lost
    rows.append(("counterexample: unchecked walk across a move loses the moved row", lost,
                 ["ver:m1", "ver:m2", "ver:m4"]))
    rows.append(("move back into the walked pack gives cursor_stale",
                 checked_walk(db, Bm, "u1", pack_ids=["pa"], between=lambda: move(db, w, "ver:m3", "pb", "pa")),
                 stale))
    rows.append(("restart after the reverse move equals control",
                 checked_walk(db, w.seq, "u1", pack_ids=["pa"]), control))
    rows.append(("move out of the walked pack gives cursor_stale",
                 checked_walk(db, w.seq, "u1", pack_ids=["pa"], between=lambda: move(db, w, "ver:m4", "pa", "pb")),
                 stale))
    rows.append(("move into another walked pack gives cursor_stale",
                 checked_walk(db, w.seq, "u1", pack_ids=["pb"], between=lambda: move(db, w, "ver:m1", "pa", "pb")),
                 stale))
    rows.append(("control: pack outside the move keeps its cursor",
                 checked_walk(db, w.seq, "u1", pack_ids=["pd"], between=lambda: move(db, w, "ver:m1", "pb", "pa")),
                 ["ver:d1", "ver:d2", "ver:d3"]))
    rows.append(("widened read scope gives cursor_stale",
                 checked_walk(db, w.seq, "u1", between=lambda: set_visibility(db, "pp", "public")), stale))
    set_visibility(db, "pp", "private")
    rows.append(("narrowed read scope gives cursor_stale",
                 checked_walk(db, w.seq, "u2", pack_ids=["pp", "pd"], between=lambda: set_visibility(db, "pd", "private")),
                 stale))
    set_visibility(db, "pd", "public")
    # Finding 3 and 5: result units fixed at B, from valid-axis versions only.
    day0 = day("2026-01-01")
    db.begin()
    s = w.tx()
    db.run("INSERT INTO {p}logical_targets VALUES (?, ?, ?, ?)", ("law:9", "pa", "valid", s))
    db.run("INSERT INTO {p}result_units VALUES (?, ?)", ("law:9", "kr"))
    w.valid(s, "ver:j0", "law:9", "pa", "value", day0, jurisdiction="kr")
    db.run("INSERT INTO {p}logical_targets VALUES (?, ?, ?, ?)", ("evt:z", "pa", "event", s))
    w.event(s, "ver:z0", "evt:z", "pa", t("13:00"), t("13:00") + minute)
    db.commit()
    Bu = w.seq
    db.begin()
    s = w.tx()
    w.valid(s, "ver:j1", "law:9", "pa", "value", day0, jurisdiction="us")
    db.run("INSERT INTO {p}result_units VALUES (?, ?)", ("law:9", "us"))
    db.run("INSERT INTO {p}logical_targets VALUES (?, ?, ?, ?)", ("law:10", "pa", "valid", s))
    db.run("INSERT INTO {p}result_units VALUES (?, ?)", ("law:10", "kr"))
    w.valid(s, "ver:k0", "law:10", "pa", "value", day0, jurisdiction="kr")
    db.commit()
    now = w.seq
    units_bu = lookup(db, "law:9", Bu, ["pa"])
    outputs["units_bu"] = units_bu
    rows.append(("units at B before the new jurisdiction", units_bu, [("unit", "kr")]))
    current = [r[0] for r in db.run("SELECT jurisdiction FROM {p}result_units WHERE logical_id = ?"
                                    " ORDER BY jurisdiction", ("law:9",))]
    rows.append(("counterexample: current result_units at the old B differ", current, ["kr", "us"]))
    rows.append(("control: units at the newest B", lookup(db, "law:9", now, ["pa"]),
                 [("unit", "kr"), ("unit", "us")]))
    rows.append(("logical target created after B is not_recorded without jurisdiction",
                 lookup(db, "law:10", Bu, ["pa"]), [("not_recorded", None)]))
    rows.append(("control: the same target at the newest B", lookup(db, "law:10", now, ["pa"]), [("unit", "kr")]))
    rows.append(("unknown logical target", lookup(db, "law:404", now, ["pa"]), [("not_found", None)]))
    rows.append(("event target is not_applicable", lookup(db, "evt:z", now, ["pa"]), [("not_applicable", None)]))
    rows.append(("target outside the scope is not_found", lookup(db, "law:9", now, ["pd"]), [("not_found", None)]))
    listed = list_units(db, now, ["pa"])
    outputs["listed"] = listed
    rows.append(("as_of list has valid-axis units only, in byte order", listed,
                 [("law:10", "kr"), ("law:9", "kr"), ("law:9", "us")]))
    rows.append(("as_of list at the old B", list_units(db, Bu, ["pa"]), [("law:9", "kr")]))
    # v4, finding 7: a normal graph node and a unit whose only version is retracted.
    db.begin()
    s = w.tx()
    db.run("INSERT INTO {p}graph_nodes VALUES (?, ?)", ("node:plain", "pa"))
    db.run("INSERT INTO {p}logical_targets VALUES (?, ?, ?, ?)", ("law:11", "pa", "valid", s))
    w.valid(s, "ver:r0", "law:11", "pa", "value", day0, jurisdiction="kr")
    db.commit()
    Br = w.seq
    db.begin()
    w.retract(w.tx(), "ver:r0")
    db.commit()
    rows.append(("normal graph node is not_applicable", lookup(db, "node:plain", w.seq, ["pa"]),
                 [("not_applicable", None)]))
    rows.append(("retracted-only unit leaves the list", ("law:11", "kr") in list_units(db, w.seq, ["pa"]), False))
    rows.append(("retracted-only unit direct lookup is not_recorded", lookup(db, "law:11", w.seq, ["pa"]),
                 [("not_recorded", None)]))
    rows.append(("control: before the retraction the unit is listed", ("law:11", "kr") in list_units(db, Br, ["pa"]),
                 True))
    # Finding 4 and 9: the pack_selection union rule and permission in the same statement.
    rows.append(("empty family alone is the empty scope", resolve_scope(db, "u1", family="fam-none"), []))
    rows.append(("empty scope lists nothing", list_units(db, now, resolve_scope(db, "u1", family="fam-none")), []))
    rows.append(("empty scope gives one not_found per direct id",
                 [lookup(db, x, now, resolve_scope(db, "u1", family="fam-none")) for x in ("law:9", "law:10")],
                 [[("not_found", None)], [("not_found", None)]]))
    rows.append(("empty family with pack_ids reads the pack_ids",
                 resolve_scope(db, "u1", pack_ids=["pb"], family="fam-none"), ["pb"]))
    rows.append(("family members are read", resolve_scope(db, "u1", family="fam-ab"), ["pa", "pb"]))
    rows.append(("no request reads every readable pack", resolve_scope(db, "u1"), ["pa", "pb", "pd"]))
    rows.append(("requested private pack of another owner is dropped",
                 resolve_scope(db, "u1", pack_ids=["pb", "pp"]), ["pb"]))
    scoped = scoped_versions(db, "u1", ["pb", "pp"])
    outputs["scoped"] = scoped
    rows.append(("permission join drops the private pack rows", "ver:p1" in scoped, False))
    rows.append(("control: owner reads the private pack", "ver:p1" in scoped_versions(db, "u2", ["pp"]), True))
    return rows


def walk_from(db, axis, bound, packs, after):
    out = []
    while True:
        page = timeline_page(db, axis, bound, packs, after=after, limit=2)
        if not page:
            return out
        out += [r[0] for r in page]
        after = tuple(page[-1][1:5])


def make_sqlite(path: str) -> DB:
    conn = sqlite3.connect(path, isolation_level=None)
    db = DB(conn, "sqlite", "")
    for stmt in DDL:
        db.run(stmt.replace("{s}", "").replace("{s2}", "").replace("{c}", ""))
    conn.commit()
    return db


def make_pg(url: str):

    from opencrab.stores._pg_url import connect_psycopg2  # #713: no DSN in errors

    schema = f"probe809_{os.getpid()}_{os.urandom(4).hex()}"
    conn = connect_psycopg2(url)
    cur = conn.cursor()
    cur.execute(f"CREATE SCHEMA {schema}")
    for stmt in DDL:
        if stmt.startswith("CREATE INDEX"):
            cur.execute(stmt.replace("{s}", "").replace("{s2}", schema + ".").replace("{c}", " COLLATE \"C\""))
        else:
            cur.execute(stmt.replace("{s}", schema + ".").replace("{s2}", schema + "."))
    conn.commit()
    return DB(conn, "pg", schema + "."), schema


# --- Part C: plans --------------------------------------------------------------


def bulk(db: DB, n: int):
    """n events in two packs; a third of them corrected once."""
    db.begin()
    base = us(datetime(2026, 1, 1, tzinfo=SEOUL))
    db.run("INSERT INTO {p}record_tx VALUES (?, ?)", (0, MIN_US))
    for i in range(1, n + 1):
        db.run("INSERT INTO {p}record_tx VALUES (?, ?)", (i, base + i))
        vid = f"ver:{i:08x}"
        db.run(INSERT_VERSION, (vid, f"evt:{i}", f"pk{i % 2}", "event", i, "kr"))
        ev = base + (i * 7919 % n) * 1_000_000
        db.run("INSERT INTO {p}version_states (version_id, recorded_from_seq, event_kind, event_us, event_end_us)"
               " VALUES (?, ?, 'value', ?, ?)", (vid, i, ev, ev + 1_000_000))
    for i in range(1, n + 1, 3):
        seq = n + i
        vid = f"ver:{i:08x}"
        db.run("INSERT INTO {p}record_tx VALUES (?, ?)", (seq, base + seq))
        db.run("UPDATE {p}version_states SET recorded_to_seq = ? WHERE version_id = ? AND recorded_to_seq IS NULL",
               (seq, vid))
        ev = base + (i * 104729 % n) * 1_000_000
        db.run("INSERT INTO {p}version_states (version_id, recorded_from_seq, event_kind, event_us, event_end_us)"
               " VALUES (?, ?, 'value', ?, ?)", (vid, seq, ev, ev + 1_000_000))
    db.commit()
    if db.kind == "sqlite":
        db.run("ANALYZE")
    else:
        db.run("ANALYZE " + db.p + "versions")
        db.run("ANALYZE " + db.p + "version_states")
        db.commit()
    return 2 * n


def part_c(db: DB, n: int, tag: str):
    """Two forms of the same first page of the known group (design 7.2 and 12).

    The expression form sorts by the CASE keys of part B. The phase form reads
    the known group with plain columns, so an index in the sort order can
    serve it. Both forms must return the same rows.
    """
    bound = bulk(db, n)
    grp, k1, k2, where, args, match, _ = timeline_where(db, "event", bound, ["pk0"], None)
    vid = f"s.version_id COLLATE {db.coll}"
    expr = (f"SELECT s.version_id FROM {db.p}versions v JOIN {db.p}version_states s ON s.version_id = v.version_id"
            f" WHERE {where} ORDER BY ({grp}), ({k1}), ({k2}), {vid} LIMIT 50")
    phase = (f"SELECT s.version_id FROM {db.p}version_states s JOIN {db.p}versions v ON v.version_id = s.version_id"
             f" WHERE {where} AND s.event_kind = 'value' ORDER BY s.event_us, s.event_end_us, {vid} LIMIT 50")
    explain = "EXPLAIN QUERY PLAN " if db.kind == "sqlite" else "EXPLAIN "
    pages = {}
    for name, sql in (("expression", expr), ("phase", phase)):
        started = time.perf_counter()
        pages[name] = [r[0] for r in db.run(sql, args)]
        took = (time.perf_counter() - started) * 1000
        print(f"[{tag}-plan] {name} form rows={len(pages[name])} first-page ms={took:.1f} n={n}")
        for row in db.run(explain + sql, args):
            print(f"[{tag}-plan]   {row[-1]}")
    return report(f"{tag}-plan", [("phase form equals expression form", pages["phase"], pages["expression"])])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sqlite-dir", required=True, help="existing parent directory for a new temporary directory")
    ap.add_argument("--pg-url", help="PostgreSQL test database URL")
    ap.add_argument("--n", type=int, default=20000, help="synthetic size for part C")
    opts = ap.parse_args()
    print("sqlite", sqlite3.sqlite_version)
    bad = part_a()
    tmp = tempfile.mkdtemp(prefix="probe809-", dir=opts.sqlite_dir)
    try:
        sdb = make_sqlite(os.path.join(tmp, "b.sqlite"))
        b_bad, s_out = part_b(sdb, "sqlite")
        bad += b_bad
        sdb.conn.close()
        cdb = make_sqlite(os.path.join(tmp, "c.sqlite"))
        bad += part_c(cdb, opts.n, "sqlite")
        cdb.conn.close()
        if opts.pg_url:
            pdb, schema = make_pg(opts.pg_url)
            try:
                p_bad, p_out = part_b(pdb, "pg")
                bad += p_bad
                bad += report("parity", [(f"sqlite equals pg: {k}", s_out[k], p_out[k]) for k in s_out])
            finally:
                pdb.conn.rollback()
                pdb.run(f"DROP SCHEMA {schema} CASCADE")
                pdb.commit()
                pdb.conn.close()
            cpg, cschema = make_pg(opts.pg_url)
            try:
                bad += part_c(cpg, opts.n, "pg")
            finally:
                cpg.conn.rollback()
                cpg.run(f"DROP SCHEMA {cschema} CASCADE")
                cpg.commit()
                left = cpg.run("SELECT count(*) FROM information_schema.schemata WHERE schema_name IN (?, ?)",
                               (schema, cschema))
                print("pg probe schemas left:", left[0][0])
                cpg.conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("MISMATCH count:", bad)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
