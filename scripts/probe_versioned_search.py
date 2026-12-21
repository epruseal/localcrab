"""Reduced probe for the #810 search contract (docs/issue-810-versioned-search.md).

Part A checks the revision admission predicate of section 5 against the
reference classification of the #809 probe (section 6.1 of the #809 design).
It enumerates boundary kinds, record periods, query windows, event versions
and content corrections. It runs the same SQL on SQLite and, with --pg-url,
on PostgreSQL.

Part B checks that a leg keeps the exact top n of the admitted rows when
expired and future revisions score higher. It runs an FTS5 leg with the
predicate inside the WHERE clause and a sqlite-vec leg with the cut check and
the id restricted fallback. Each leg has a counterexample that filters after
the cut.

Part A also checks the pinned arrival rule of section 6.5 (a corrected revision is not
admitted, the #809 in_period value alone keeps it) and the next page rule of section 9
(the replaced coordinates are accepted and give the same set), and the zero-version
first page of section 8.1 (as_of with next_offset binds the next page), and the version
store gate of section 5.4 (no condition before version writes are enabled).

Part C also checks the display id normalization of section 7.1 and the arrival table
of section 6.5 (mixed anchors in both orders, an arrival that is an anchor).

The vector case also runs the retry path of section 6.1 with spaces: the predicate and
the revision space go into the store query; a metadata space post filter and a filter
after the cut are counterexamples.

Part B also checks the memory BM25 window of section 6.3: a window cut before admission
loses the current revision, the DB index path keeps it.

Part C checks the merge key of section 7: a key by logical id joins the texts
of two versions, a key by revision id does not.

Part D prints timings of the vector leg and of the admission query at a
synthetic size. It does not judge them.

The probe opens no product store. SQLite runs in a new temporary directory.
PostgreSQL runs in a new schema that the probe drops at the end. Each case
prints "ok" or "MISMATCH". Any MISMATCH gives exit code 1.
"""

# ruff: noqa: N802, N806, S608

from __future__ import annotations

import argparse
import json
import math
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from probe_point_in_time_query import _end_side, _start_side  # noqa: E402

SEOUL = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")


def us(dt: datetime) -> int:
    delta = dt.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def day_window(text: str, zone: ZoneInfo) -> tuple[int, int]:
    y, m, d = (int(p) for p in text.split("-"))
    start = datetime(y, m, d, tzinfo=zone)
    return us(start), us(start + timedelta(days=1))


def report(tag: str, rows) -> int:
    bad = 0
    for name, observed, expected in rows:
        status = "ok" if observed == expected else "MISMATCH"
        bad += status != "ok"
        print(f"[{tag}] {status} {name}: {observed}" + ("" if status == "ok" else f" (expected {expected})"))
    return bad


# --- Part A: admission predicate -------------------------------------------------

DDL = [
    "CREATE TABLE {s}versions (version_id TEXT PRIMARY KEY, logical_id TEXT NOT NULL,"
    " pack_id TEXT NOT NULL, jurisdiction TEXT NOT NULL, axis_kind TEXT NOT NULL)",
    "CREATE TABLE {s}result_units (logical_id TEXT NOT NULL, jurisdiction TEXT NOT NULL,"
    " time_zone TEXT, PRIMARY KEY (logical_id, jurisdiction))",
    "CREATE TABLE {s}version_states (version_id TEXT NOT NULL, recorded_from_seq BIGINT NOT NULL,"
    " recorded_to_seq BIGINT, content_id TEXT NOT NULL, never_effective INT NOT NULL DEFAULT 0,"
    " valid_from_kind TEXT, valid_from_us BIGINT, valid_from_hi_us BIGINT,"
    " valid_to_kind TEXT, valid_to_us BIGINT, valid_to_hi_us BIGINT,"
    " PRIMARY KEY (version_id, recorded_from_seq))",
    "CREATE TABLE {s}content_sources (content_id TEXT NOT NULL, source_id TEXT PRIMARY KEY)",
    "CREATE TABLE {s}qwin (zone TEXT PRIMARY KEY, q0 BIGINT NOT NULL, q1 BIGINT NOT NULL)",
    "CREATE INDEX {s2}ix_states_content ON {s}version_states (content_id)",
    "CREATE TABLE {s}legacy_docs (store TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL,"
    " PRIMARY KEY (store, id))",
]

# Plain keyword leg over one store of legacy_docs (design 5.4). The prefix condition is
# added only in a version store.
LEGACY_SEARCH_SQL = ("SELECT id FROM {p}legacy_docs WHERE store = ? AND body LIKE ? {extra}"
                     " ORDER BY id LIMIT ?")
PREFIX_EXTRA = "AND id NOT LIKE ?"  # bound to 'vrev:%' (no literal percent for psycopg2)

# The admission predicate of design section 5.2. A source row is admitted when it belongs
# to the revision that the version state open at B points to, and that state is a
# candidate of #809 section 6.1 for the query window of its result unit. An event
# version has no valid axis, so its open state alone admits it.
_STATE_JOINS = """
JOIN {p}versions v ON v.version_id = s.version_id
LEFT JOIN {p}result_units u ON u.logical_id = v.logical_id AND u.jurisdiction = v.jurisdiction
LEFT JOIN {p}qwin w ON w.zone = CASE WHEN EXISTS (SELECT 1 FROM {p}qwin WHERE zone = '*')
                                     THEN '*' ELSE u.time_zone END
WHERE s.recorded_from_seq <= ? AND (s.recorded_to_seq IS NULL OR s.recorded_to_seq > ?)
  AND v.pack_id = ?
  AND (v.axis_kind = 'event' OR (
        w.zone IS NOT NULL
    AND s.never_effective = 0
    AND NOT (s.valid_from_kind IN ('value', 'uncertain') AND s.valid_from_us >= w.q1)
    AND NOT ((s.valid_to_kind = 'value' AND s.valid_to_us <= w.q0)
          OR (s.valid_to_kind = 'uncertain' AND s.valid_to_hi_us <= w.q0))))
"""

ADMIT_SQL = """
SELECT cs.source_id
FROM {p}content_sources cs
JOIN {p}version_states s ON s.content_id = cs.content_id
""" + _STATE_JOINS

# Counterexample shape for a pinned arrival (finding 1 of round 1): the #809 section 6.5
# in_period value classifies the B state of the version that owns the revision, without
# a check that the B state still points at that revision.
IN_PERIOD_ONLY_SQL = """
SELECT DISTINCT s0.content_id
FROM {p}version_states s0
JOIN {p}version_states s ON s.version_id = s0.version_id
""" + _STATE_JOINS


class DB:
    def __init__(self, conn, kind: str, prefix: str):
        self.conn, self.kind, self.p = conn, kind, prefix
        self.ph = "?" if kind == "sqlite" else "%s"

    def run(self, sql: str, args=()):
        cur = self.conn.cursor()
        cur.execute(sql.replace("?", self.ph).replace("{p}", self.p), args)
        try:
            return cur.fetchall()
        except Exception:
            return []


def make_sqlite(path: str) -> DB:
    conn = sqlite3.connect(path, isolation_level=None)
    for stmt in DDL:
        conn.execute(stmt.replace("{s}", "").replace("{s2}", ""))
    return DB(conn, "sqlite", "")


def make_pg(url: str):
    from opencrab.stores._pg_url import connect_psycopg2  # #713: no DSN in errors

    schema = f"probe810_{os.getpid()}_{os.urandom(4).hex()}"
    conn = connect_psycopg2(url)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(f"CREATE SCHEMA {schema}")
    for stmt in DDL:
        if stmt.startswith("CREATE INDEX"):
            cur.execute(stmt.replace("{s}", schema + ".").replace("{s2}", ""))
        else:
            cur.execute(stmt.replace("{s}", schema + "."))
    return DB(conn, "pg", schema + "."), schema


def boundary(kind, a=None, b=None):
    if kind == "value":
        return ("value", a)
    if kind == "uncertain":
        return ("uncertain", a, b)
    return (kind,)


def boundary_columns(b):
    kind = b[0]
    if kind == "value":
        return kind, b[1], None
    if kind == "uncertain":
        return kind, b[1], b[2]
    return kind, None, None


def reference_admit(state, window) -> bool:
    """#809 section 6.1 candidate test (definite or indeterminate) on one state."""
    if state["never"]:
        return False
    q0, q1 = window
    s, e = _start_side(state["start"], q0, q1), _end_side(state["end"], q0, q1)
    return s != "after" and e != "before"


def admission_cases():
    """Valid-axis states over every boundary kind and position around two windows."""
    base = day_window("2026-07-01", SEOUL)
    q0, q1 = base
    hour = 3_600_000_000
    points = [q0 - 2 * hour, q0, q0 + hour, q1, q1 + 2 * hour]
    starts = [boundary("unbounded"), boundary("unknown")]
    ends = [boundary("unbounded"), boundary("unknown")]
    for p in points:
        starts.append(boundary("value", p))
        ends.append(boundary("value", p))
    for lo in points:
        for hi in points:
            if lo < hi:
                starts.append(boundary("uncertain", lo, hi))
                ends.append(boundary("uncertain", lo, hi))
    cases = []
    for s in starts:
        for e in ends:
            cases.append({"start": s, "end": e, "never": False})
    cases.append({"start": boundary("unknown"), "end": boundary("unknown"), "never": True})
    return cases


def part_a(db: DB, tag: str) -> int:
    rows = []
    seoul_day = day_window("2026-07-01", SEOUL)
    ny_day = day_window("2026-07-01", NY)
    instant = (seoul_day[0] + 1_800_000_000, seoul_day[0] + 1_800_000_001)
    minute = (seoul_day[0] + 60_000_000, seoul_day[0] + 120_000_000)
    windows = {
        "instant": {"*": instant},
        "minute": {"*": minute},
        "day by zone": {"Asia/Seoul": seoul_day, "America/New_York": ny_day},
    }
    cases = admission_cases()
    # Seed: every case twice, once per jurisdiction (Seoul and New York unit).
    expected_by_window: dict[str, set[str]] = {name: set() for name in windows}
    for i, case in enumerate(cases):
        for jur, zone in (("kr", "Asia/Seoul"), ("us", "America/New_York")):
            vid, logical, cid = f"ver:{i}:{jur}", f"L{i}", f"vrev:{i}:{jur}"
            db.run("INSERT INTO {p}versions VALUES (?, ?, 'P', ?, 'valid')", (vid, logical, jur))
            if not db.run("SELECT 1 FROM {p}result_units WHERE logical_id = ? AND jurisdiction = ?",
                          (logical, jur)):
                db.run("INSERT INTO {p}result_units VALUES (?, ?, ?)", (logical, jur, zone))
            fk, fu, fh = boundary_columns(case["start"])
            tk, tu, th = boundary_columns(case["end"])
            if case["never"]:
                fk = fu = fh = tk = tu = th = None
            db.run("INSERT INTO {p}version_states VALUES (?, 1, NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (vid, cid, int(case["never"]), fk, fu, fh, tk, tu, th))
            db.run("INSERT INTO {p}content_sources VALUES (?, ?)", (cid, cid))
            db.run("INSERT INTO {p}content_sources VALUES (?, ?)", (cid, cid + "#1"))
            for name, win in windows.items():
                w = win.get("*") or win[zone]
                if reference_admit(case, w):
                    expected_by_window[name] |= {cid, cid + "#1"}
    # Record axis: a version first recorded after B, a retracted version, a content correction.
    db.run("INSERT INTO {p}versions VALUES ('ver:late', 'Llate', 'P', 'kr', 'valid')")
    db.run("INSERT INTO {p}result_units VALUES ('Llate', 'kr', 'Asia/Seoul')")
    db.run("INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id, valid_from_kind,"
           " valid_to_kind) VALUES ('ver:late', 5, 'vrev:late', 'unbounded', 'unbounded')")
    db.run("INSERT INTO {p}content_sources VALUES ('vrev:late', 'vrev:late')")
    db.run("INSERT INTO {p}versions VALUES ('ver:gone', 'Lgone', 'P', 'kr', 'valid')")
    db.run("INSERT INTO {p}result_units VALUES ('Lgone', 'kr', 'Asia/Seoul')")
    db.run("INSERT INTO {p}version_states (version_id, recorded_from_seq, recorded_to_seq, content_id,"
           " valid_from_kind, valid_to_kind) VALUES ('ver:gone', 1, 2, 'vrev:gone', 'unbounded', 'unbounded')")
    db.run("INSERT INTO {p}content_sources VALUES ('vrev:gone', 'vrev:gone')")
    db.run("INSERT INTO {p}versions VALUES ('ver:fix', 'Lfix', 'P', 'kr', 'valid')")
    db.run("INSERT INTO {p}result_units VALUES ('Lfix', 'kr', 'Asia/Seoul')")
    db.run("INSERT INTO {p}version_states (version_id, recorded_from_seq, recorded_to_seq, content_id,"
           " valid_from_kind, valid_to_kind) VALUES ('ver:fix', 1, 3, 'vrev:fix-old', 'unbounded', 'unbounded')")
    db.run("INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id,"
           " valid_from_kind, valid_to_kind) VALUES ('ver:fix', 3, 'vrev:fix-new', 'unbounded', 'unbounded')")
    db.run("INSERT INTO {p}content_sources VALUES ('vrev:fix-old', 'vrev:fix-old')")
    db.run("INSERT INTO {p}content_sources VALUES ('vrev:fix-new', 'vrev:fix-new')")
    # Event axis: an open event revision is admitted at any valid coordinate.
    db.run("INSERT INTO {p}versions VALUES ('ver:evt', 'evt:1', 'P', '', 'event')")
    db.run("INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id)"
           " VALUES ('ver:evt', 1, 'vrev:evt')")
    db.run("INSERT INTO {p}content_sources VALUES ('vrev:evt', 'vrev:evt')")
    # Another pack: never admitted for pack P.
    db.run("INSERT INTO {p}versions VALUES ('ver:other', 'Lo', 'Q', 'kr', 'valid')")
    db.run("INSERT INTO {p}result_units VALUES ('Lo', 'kr', 'Asia/Seoul')")
    db.run("INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id, valid_from_kind,"
           " valid_to_kind) VALUES ('ver:other', 1, 'vrev:other', 'unbounded', 'unbounded')")
    db.run("INSERT INTO {p}content_sources VALUES ('vrev:other', 'vrev:other')")
    if db.kind == "sqlite":
        db.conn.commit()

    def admitted(window: dict[str, tuple[int, int]], bound: int) -> set[str]:
        db.run("DELETE FROM {p}qwin")
        for zone, (a, b) in window.items():
            db.run("INSERT INTO {p}qwin VALUES (?, ?, ?)", (zone, a, b))
        return {r[0] for r in db.run(ADMIT_SQL, (bound, bound, "P"))}

    special_b2 = {"vrev:evt", "vrev:fix-old"}
    for name, win in windows.items():
        got = admitted(win, 2)
        grid = {x for x in got if x.split(":")[1][0].isdigit()}
        rows.append((f"{name}: grid admission equals the reference classification "
                     f"({len(expected_by_window[name])} rows)", grid == expected_by_window[name], True))
        rows.append((f"{name}: record axis and event rows at B=2", got - grid,
                     special_b2))
    rows.append(("B=4 admits the corrected revision only",
                 admitted(windows["instant"], 4) - {x for x in admitted(windows["instant"], 4)
                                                   if x.split(":")[1][0].isdigit()},
                 {"vrev:evt", "vrev:fix-new"}))
    rows.append(("B=5 admits the late version", "vrev:late" in admitted(windows["instant"], 5), True))
    rows.append(("B=1 still admits the retracted version", "vrev:gone" in admitted(windows["instant"], 1), True))
    missing_zone = admitted({"Asia/Seoul": seoul_day}, 2)
    rows.append(("a unit whose zone is not in the window is never admitted (caller rejects first)",
                 any(x.endswith(":us") or x.endswith(":us#1") for x in missing_zone), False))
    # Counterexample: one instant window for every unit admits a different set on a day query.
    one = admitted({"*": seoul_day}, 2)
    by_zone = admitted(windows["day by zone"], 2)
    rows.append(("counterexample: one Seoul window for both zones differs from the zone window",
                 one == by_zone, False))

    # Pinned arrival (design 6.5): an edge pinned to vrev:fix-old stays after the correction at seq 3.
    def in_period_only(window: dict[str, tuple[int, int]], bound: int) -> set[str]:
        admitted(window, bound)  # loads the window rows
        return {r[0] for r in db.run(IN_PERIOD_ONLY_SQL, (bound, bound, "P"))}

    inst = windows["instant"]
    rows.append(("pinned fix-old at B=2 (before the correction): admitted",
                 "vrev:fix-old" in admitted(inst, 2), True))
    rows.append(("pinned fix-old at B=4 (after the correction): admitted",
                 "vrev:fix-old" in admitted(inst, 4), False))
    rows.append(("pinned fix-new at B=4: admitted", "vrev:fix-new" in admitted(inst, 4), True))
    rows.append(("counterexample: in_period alone keeps fix-old at B=4",
                 "vrev:fix-old" in in_period_only(inst, 4), True))

    # Next page coordinates (design section 9). Record clock: seq k was recorded at clock[k].
    clock = {k: 1_000_000 * k for k in range(1, 6)}
    head = 5

    def validate(call: dict) -> str | None:
        if "valid_at" in call and "valid_window" in call:
            return "conflicting_coordinates"
        if "known_at" in call and "known_seq" in call:
            return "conflicting_coordinates"
        if ("known_seq" in call) != ("epoch" in call):
            return "conflicting_coordinates"
        return None

    def resolve(call: dict) -> tuple[int, dict[str, tuple[int, int]]]:
        if "known_seq" in call:
            bound = call["known_seq"]
        elif "known_at" in call:
            bound = max((k for k, t in clock.items() if t <= call["known_at"]), default=0)
        else:
            bound = head
        window = call.get("valid_window") or call.get("valid_at") or inst
        return bound, window

    first = {"valid_at": inst, "known_at": clock[2] + 1}
    b1, w1 = resolve(first)
    as_of = {"known_seq": b1, "epoch": "e1", "valid_window": w1}
    page1 = admitted(w1, b1)
    naive = {**first, **as_of}
    rows.append(("counterexample: next page adds as_of to the given coordinates", validate(naive),
                 "conflicting_coordinates"))
    replaced = {k: v for k, v in naive.items() if k not in ("valid_at", "known_at")}
    rows.append(("next page replaces valid_at and known_at: accepted", validate(replaced), None))
    rows.append((f"next page replaces valid_at and known_at: same admitted set ({len(page1)} rows)",
                 admitted(*resolve(replaced)[::-1]) == page1, True))
    offset_only = {"valid_at": inst}
    rows.append(("control: offset only after later records sees another set",
                 admitted(*resolve(offset_only)[::-1]) == page1, False))

    # Zero-version first page (design 8.1). Pack Z has no version at the first page (head 5).
    def has_versions(pack: str, bound: int) -> bool:
        return bool(db.run("SELECT 1 FROM {p}versions v JOIN {p}version_states s ON s.version_id = v.version_id"
                           " WHERE v.pack_id = ? AND s.recorded_from_seq <= ?", (pack, bound)))

    def emits_as_of(time_args: bool, flag: bool, next_offset: bool, tables: bool) -> bool:
        return tables and (time_args or flag or next_offset)

    def page_z(bound: int) -> set[str]:
        if not has_versions("Z", bound):
            return set()  # prefix condition only: no revision row passes
        db.run("DELETE FROM {p}qwin")
        db.run("INSERT INTO {p}qwin VALUES ('*', ?, ?)", inst["*"])
        return {r[0] for r in db.run(ADMIT_SQL, (bound, bound, "Z"))}

    first_z = page_z(head)
    rows.append(("zero-version first page: as_of emitted with next_offset",
                 emits_as_of(False, has_versions("Z", head), True, True), True))
    rows.append(("zero-version first page: no as_of without next_offset",
                 emits_as_of(False, has_versions("Z", head), False, True), False))
    rows.append(("deployment without version tables: no as_of", emits_as_of(False, False, True, False), False))
    db.run("INSERT INTO {p}versions VALUES ('ver:z1', 'Lz', 'Z', 'kr', 'valid')")
    db.run("INSERT INTO {p}result_units VALUES ('Lz', 'kr', 'Asia/Seoul')")
    db.run("INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id, valid_from_kind,"
           " valid_to_kind) VALUES ('ver:z1', 6, 'vrev:z1', 'unbounded', 'unbounded')")
    db.run("INSERT INTO {p}content_sources VALUES ('vrev:z1', 'vrev:z1')")
    rows.append(("zero-version next page bound to as_of B=5 keeps the first page set",
                 page_z(head) == first_z, True))
    rows.append(("counterexample: next page without as_of sees the version written after page 1",
                 page_z(head + 1) == first_z, False))

    # Version store gate (design 5.4). Store "old" holds a legacy plain row with a reserved
    # prefix; the #808 9.3 check counts it and keeps version writes off. Store "new" has none.
    for store, rid, body in (("old", "vrev:legacy", "tariff schedule"), ("old", "doc1", "tariff note"),
                             ("new", "doc2", "tariff note"), ("new", "doc3", "tariff schedule")):
        db.run("INSERT INTO {p}legacy_docs VALUES (?, ?, ?)", (store, rid, body))

    def reserved_count(store: str) -> int:
        return db.run("SELECT count(*) FROM {p}legacy_docs WHERE store = ? AND (id LIKE ?"
                      " OR id LIKE ? OR id LIKE ?)", (store, "vrev:%", "ver:%", "evt:%"))[0][0]

    def search(store: str, extra: str) -> list[str]:
        sql = LEGACY_SEARCH_SQL.replace("{extra}", extra)
        args = (store, "%tariff%", "vrev:%", 10) if extra else (store, "%tariff%", 10)
        return [r[0] for r in db.run(sql, args)]

    def search_by_rule(store: str) -> list[str]:
        version_store = reserved_count(store) == 0  # same state as the version write gate
        return search(store, PREFIX_EXTRA if version_store else "")

    rows.append(("store with a legacy reserved id is not a version store", reserved_count("old") > 0, True))
    rows.append(("non version store: search equals the unchanged search", search_by_rule("old"),
                 search("old", "")))
    rows.append(("non version store: the legacy vrev row is still found", "vrev:legacy" in search_by_rule("old"),
                 True))
    rows.append(("version store: prefix condition keeps the same result", search_by_rule("new"), search("new", "")))
    rows.append(("counterexample: prefix condition on every store loses the legacy row",
                 "vrev:legacy" in search("old", PREFIX_EXTRA), False))
    return report(tag, rows)


# --- Part B: legs keep the exact top n of admitted rows ------------------------------


def fts_leg(tmp: str) -> int:
    rows = []
    conn = sqlite3.connect(os.path.join(tmp, "fts.db"), isolation_level=None)
    conn.execute("CREATE VIRTUAL TABLE docs USING fts5(source_id UNINDEXED, body)")
    conn.execute("CREATE TABLE admitted (source_id TEXT PRIMARY KEY)")
    body_old = "tax rate tax rate tax rate article three"
    for i in range(30):
        conn.execute("INSERT INTO docs VALUES (?, ?)", (f"vrev:old{i}#1", body_old))
    conn.execute("INSERT INTO docs VALUES ('vrev:cur#1', 'tax rate article three applies now with more words')")
    conn.execute("INSERT INTO docs VALUES ('plain#1', 'a plain note on tax')")
    conn.execute("INSERT INTO admitted VALUES ('vrev:cur#1')")
    admit = "(source_id NOT LIKE 'vrev:%' OR source_id IN (SELECT source_id FROM admitted))"
    limit = 2
    inside = [r[0] for r in conn.execute(
        f"SELECT source_id FROM docs WHERE docs MATCH ? AND {admit} ORDER BY rank LIMIT ?",
        ('"tax" OR "rate"', limit))]
    allrank = [r[0] for r in conn.execute(
        "SELECT source_id FROM docs WHERE docs MATCH ? ORDER BY rank", ('"tax" OR "rate"',))]
    adm = {r[0] for r in conn.execute("SELECT source_id FROM admitted")}
    oracle = [s for s in allrank if not s.startswith("vrev:") or s in adm][:limit]
    after = [s for s in allrank[:limit] if not s.startswith("vrev:") or s in adm]
    rows.append(("predicate inside WHERE equals the oracle", inside, oracle))
    rows.append(("oracle keeps the current revision", "vrev:cur#1" in oracle, True))
    rows.append(("counterexample: filter after LIMIT loses the current revision", "vrev:cur#1" in after, False))
    conn.close()
    return report("fts", rows)


def memory_window_leg(tmp: str) -> int:
    """Finding 2 of round 1: the memory BM25 window cuts before admission.

    The memory path indexes only the newest rows of the store (the #506 window). The DB
    index has no window. Both rank with the same FTS5 rank here, so the only difference
    is the window. The current revision was written first; later writes add future and
    expired revisions of the same article.
    """
    rows = []
    conn = sqlite3.connect(os.path.join(tmp, "window.db"), isolation_level=None)
    conn.execute("CREATE VIRTUAL TABLE docs USING fts5(node_id UNINDEXED, body)")
    conn.execute("INSERT INTO docs VALUES ('vrev:cur', 'customs duty rate article nine')")
    for i in range(20):
        conn.execute("INSERT INTO docs VALUES (?, 'customs duty rate article nine amended')", (f"vrev:v{i}",))
    conn.execute("INSERT INTO docs VALUES ('plain1', 'customs office hours')")
    admitted = {"vrev:cur"}
    window_rows = 8
    limit = 3
    match = '"customs" OR "duty"'

    def ok(nid: str) -> bool:
        return not nid.startswith("vrev:") or nid in admitted

    newest = [r[0] for r in conn.execute("SELECT rowid FROM docs ORDER BY rowid DESC LIMIT ?", (window_rows,))]
    ranked_all = [r[0] for r in conn.execute(
        "SELECT node_id FROM docs WHERE docs MATCH ? ORDER BY rank", (match,))]
    ranked_window = [r[0] for r in conn.execute(
        "SELECT node_id FROM docs WHERE docs MATCH ? AND rowid IN (SELECT value FROM json_each(?))"
        " ORDER BY rank", (match, json.dumps(newest)))]
    oracle = [x for x in ranked_all if ok(x)][:limit]
    db_index = [r[0] for r in conn.execute(
        "SELECT node_id FROM docs WHERE docs MATCH ? AND (node_id NOT LIKE 'vrev:%'"
        " OR node_id IN (SELECT value FROM json_each(?))) ORDER BY rank LIMIT ?",
        (match, json.dumps(sorted(admitted)), limit))]
    memory_admit = [x for x in ranked_window if ok(x)][:limit]
    rows.append(("DB index path with the predicate before the cut equals the oracle", db_index, oracle))
    rows.append(("oracle keeps the current revision", "vrev:cur" in oracle, True))
    rows.append(("counterexample: window then admission loses the current revision",
                 "vrev:cur" in memory_admit, False))
    # Design rule for a version scope without a ready DB index: drop revision hits from the
    # memory path (and warn). No unadmitted revision can appear, and plain hits stay.
    degraded = [x for x in ranked_window if not x.startswith("vrev:")][:limit]
    rows.append(("degraded memory path holds no revision", any(x.startswith("vrev:") for x in degraded), False))
    rows.append(("degraded memory path keeps the plain hit in the window", degraded, ["plain1"]))
    conn.close()
    return report("window", rows)


def _vec(rng: random.Random, dim: int) -> list[float]:
    return [rng.gauss(0, 1) for _ in range(dim)]


def _cos_dist(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return 1.0 - dot / (na * nb)


def _near(rng: random.Random, base, noise: float):
    return [x + rng.gauss(0, noise) for x in base]


def vec_conn(path: str):
    import sqlite_vec

    conn = sqlite3.connect(path, isolation_level=None)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    return conn


def vec_leg(tmp: str) -> int:
    rows = []
    rng = random.Random(810)
    dim = 32
    conn = vec_conn(os.path.join(tmp, "vec.db"))
    conn.execute(f"CREATE VIRTUAL TABLE v USING vec0(node_id TEXT PRIMARY KEY, pack_id TEXT partition key,"
                 f" embedding float[{dim}] distance_metric=cosine)")
    q = _vec(rng, dim)
    data = {}
    for pack in ("P", "Q"):
        for i in range(40):  # expired and future revisions near the query
            data[f"vrev:{pack}old{i}#1"] = (pack, _near(rng, q, 0.05))
        data[f"vrev:{pack}cur#1"] = (pack, _near(rng, q, 0.6))  # admitted, farther away
        for i in range(60):
            data[f"{pack}plain{i}"] = (pack, _vec(rng, dim))
    for nid, (pack, emb) in data.items():
        conn.execute("INSERT INTO v VALUES (?, ?, ?)", (nid, pack, json.dumps(emb)))
    admitted = {"vrev:Pcur#1", "vrev:Qcur#1"}

    def ok(nid: str) -> bool:
        return not nid.startswith("vrev:") or nid in admitted

    packs = ["P", "Q"]
    n = 5

    def knn(k: int, pack: str):
        return [(r[0], r[1]) for r in conn.execute(
            "SELECT node_id, distance FROM v WHERE embedding MATCH ? AND k = ? AND pack_id = ?"
            " ORDER BY distance", (json.dumps(q), k, pack))]

    def leg(fetch_k: int):
        calls = [knn(fetch_k, p) for p in packs]
        merged = sorted((r for c in calls for r in c), key=lambda r: r[1])
        cut = [c[-1][1] for c in calls if len(c) >= fetch_k]
        hits = [r for r in merged if ok(r[0])][:n]
        missed = bool(cut) and (len(hits) < n or hits[-1][1] > min(cut))
        if not missed:
            return [h[0] for h in hits], False
        # Fallback: exact KNN restricted to the ids that pass the predicate (#739 shape).
        ids = [nid for nid, (pack, _e) in data.items() if pack in packs and ok(nid)]
        found = conn.execute(
            "SELECT node_id FROM v WHERE embedding MATCH ? AND k = ?"
            " AND node_id IN (SELECT value FROM json_each(?)) ORDER BY distance",
            (json.dumps(q), n, json.dumps(ids))).fetchall()
        return [r[0] for r in found], True

    oracle = [nid for nid, _d in sorted(
        ((nid, _cos_dist(q, e)) for nid, (pack, e) in data.items() if pack in packs and ok(nid)),
        key=lambda r: r[1])][:n]
    small, fell_back = leg(n)
    rows.append(("fetch_k = n: the cut check takes the fallback", fell_back, True))
    rows.append(("fetch_k = n: result equals the oracle", small, oracle))
    big, fell_back = leg(200)
    rows.append(("fetch_k past the crowd: no fallback", fell_back, False))
    rows.append(("fetch_k past the crowd: result equals the oracle", big, oracle))
    naive = [nid for nid, _d in sorted((r for p in packs for r in knn(n, p)), key=lambda r: r[1])
             if ok(nid)][:n]
    rows.append(("oracle holds both current revisions", admitted <= set(oracle), True))
    rows.append(("counterexample: filter after a cut of n loses the current revisions",
                 admitted <= set(naive), False))

    # Retry path with spaces = [S] (design 6.1). Revision rows carry no metadata space;
    # their space comes from the revision node. Half of the expired revisions are in T.
    spaces = {"S"}
    rev_space = {nid: ("T" if i % 2 else "S")
                 for i, nid in enumerate(sorted(x for x in data if x.startswith("vrev:")))}
    rev_space.update({"vrev:Pcur#1": "S", "vrev:Qcur#1": "S"})
    meta_space = {nid: ("S" if i % 2 else "T")
                  for i, nid in enumerate(sorted(x for x in data if not x.startswith("vrev:")))}

    def ok_space(nid: str) -> bool:
        if nid.startswith("vrev:"):
            return nid in admitted and rev_space[nid] in spaces
        return meta_space[nid] in spaces

    def store_query(fetch_k: int, pred):
        """One store query that applies the predicate before the cut (cut check plus fallback)."""
        calls = [knn(fetch_k, p) for p in packs]
        merged = sorted((r for c in calls for r in c), key=lambda r: r[1])
        cut = [c[-1][1] for c in calls if len(c) >= fetch_k]
        hits = [r for r in merged if pred(r[0])][:n]
        if not (bool(cut) and (len(hits) < n or hits[-1][1] > min(cut))):
            return [h[0] for h in hits]
        ids = [nid for nid, (pack, _e) in data.items() if pack in packs and pred(nid)]
        return [r[0] for r in conn.execute(
            "SELECT node_id FROM v WHERE embedding MATCH ? AND k = ?"
            " AND node_id IN (SELECT value FROM json_each(?)) ORDER BY distance",
            (json.dumps(q), n, json.dumps(ids))).fetchall()]

    oracle_s = [nid for nid, _d in sorted(
        ((nid, _cos_dist(q, e)) for nid, (pack, e) in data.items() if pack in packs and ok_space(nid)),
        key=lambda r: r[1])][:n]
    normal = store_query(n, ok_space)
    retry = store_query(3 * n, ok_space)  # retry passes the same predicate into the store query
    rows.append(("spaces=[S] normal path equals the oracle", normal, oracle_s))
    rows.append(("spaces=[S] retry path with the predicate in the store query equals the normal path",
                 retry, normal))
    rows.append(("spaces=[S] oracle holds both current revisions", admitted <= set(oracle_s), True))
    wide = sorted((r for p in packs for r in knn(200, p)), key=lambda r: r[1])
    by_meta = [nid for nid, _d in wide if (nid in admitted or not nid.startswith("vrev:"))
               and meta_space.get(nid) in spaces][:n]
    rows.append(("counterexample: retry with a metadata space post filter loses the revisions",
                 admitted & set(by_meta), set()))
    short = sorted((r for p in packs for r in knn(3 * n, p)), key=lambda r: r[1])
    after_cut = [nid for nid, _d in short if ok_space(nid)][:n]
    rows.append(("counterexample: retry that filters after its cut loses the current revisions",
                 admitted <= set(after_cut), False))
    conn.close()
    return report("vec", rows)


# --- Part C: merge key ---------------------------------------------------------------


def part_c() -> int:
    rows = []
    hits = [
        {"leg": "vector", "logical": "L3", "revision": "vrev:A", "text": "rate is 10 percent"},
        {"leg": "fts", "logical": "L3", "revision": "vrev:B", "text": "rate is 12 percent"},
        {"leg": "bm25", "logical": "L3", "revision": "vrev:A", "text": "rate is 10 percent"},
    ]

    def merge(key: str):
        out: dict[str, dict] = {}
        for h in hits:
            kept = out.get(h[key])
            if kept is None:
                out[h[key]] = {"revisions": {h["revision"]}, "text": h["text"]}
            else:
                kept["revisions"].add(h["revision"])
                if h["text"] not in kept["text"]:
                    kept["text"] += "\n" + h["text"]
        return out

    by_revision = merge("revision")
    rows.append(("merge by revision id keeps one revision per result",
                 all(len(v["revisions"]) == 1 for v in by_revision.values()), True))
    rows.append(("merge by revision id joins the legs of the same revision", len(by_revision), 2))
    by_logical = merge("logical")
    rows.append(("counterexample: merge by logical id joins texts of two versions",
                 by_logical["L3"]["text"], "rate is 10 percent\nrate is 12 percent"))

    # Display id normalization (design 7.1). A plain chunk row keeps a stale metadata node_id
    # equal to an admitted revision id. content_sources maps revision rows only.
    content_sources = {"vrev:A": "vrev:A", "vrev:A#1": "vrev:A"}
    legs = [
        {"row": "vrev:A#1", "meta_node": None, "text": "revision text"},
        {"row": "doc9#2", "meta_node": "vrev:A", "text": "ordinary text"},
    ]

    def key_current(h):
        return h["meta_node"] or content_sources.get(h["row"], h["row"])

    def key_normalized(h):
        if h["row"] in content_sources:
            return content_sources[h["row"]]
        meta = h["meta_node"]
        if meta and (meta.startswith("vrev:") or meta.startswith("ver:")):
            return h["row"]
        return meta or h["row"]

    def rerank_merge(key):
        out: dict[str, str] = {}
        for h in legs:
            k = key(h)
            out[k] = h["text"] if k not in out else out[k] + "\n" + h["text"]
        return out

    def flat_merge(key):
        out: dict[str, str] = {}
        for h in legs:
            out.setdefault(key(h), h["text"])
        return out

    rows.append(("normalized key keeps the plain chunk apart (rerank merge)",
                 rerank_merge(key_normalized), {"vrev:A": "revision text", "doc9#2": "ordinary text"}))
    rows.append(("normalized key keeps both hits (flat merge)", len(flat_merge(key_normalized)), 2))
    rows.append(("counterexample: metadata node_id key joins revision and plain text (rerank merge)",
                 rerank_merge(key_current)["vrev:A"], "revision text\nordinary text"))
    rows.append(("counterexample: metadata node_id key drops one hit (flat merge)", len(flat_merge(key_current)), 1))
    bad = report("merge", rows)

    # Arrival interpretations (design 6.5). Plain anchor N1 and revision anchor vrev:R both
    # reach logical target L; the edge from vrev:R resolves L in two jurisdictions.
    rows = []
    revision_edges = {"vrev:R": [("L", "cites", "kr"), ("L", "cites", "us")]}
    plain_edges = {"N1": ["L"]}

    def expand_first_context(anchors):
        """Current shape: one context per node, first writer wins, anchors are seen."""
        seen, ctx = set(anchors), {}
        for a in anchors:
            for to, rel, jur in revision_edges.get(a, []):
                if to not in seen:
                    ctx.setdefault(to, []).append((a, rel, jur))
            for to in plain_edges.get(a, []):
                if to not in seen:
                    seen.add(to)
                    ctx.setdefault(to, [])
            for to, _r, _j in revision_edges.get(a, []):
                seen.add(to)
        return {k: sorted(v) for k, v in ctx.items()}, seen

    def expand_table(anchors):
        """Design: collect arrivals by node id apart from seen, attach after the merge."""
        table: dict[str, list] = {}
        results = set(anchors)
        for a in anchors:
            for to, rel, jur in revision_edges.get(a, []):
                table.setdefault(to, []).append((a, rel, jur))
                results.add(to)
            results.update(plain_edges.get(a, []))
        return {n: sorted(table[n]) for n in results if n in table}

    want = {"L": [("vrev:R", "cites", "kr"), ("vrev:R", "cites", "us")]}
    rows.append(("table: revision anchor first", expand_table(["vrev:R", "N1"]), want))
    rows.append(("table: plain anchor first", expand_table(["N1", "vrev:R"]), want))
    rows.append(("table: arrival node is itself an anchor", expand_table(["L", "vrev:R"]), want))
    first_ctx, _ = expand_first_context(["N1", "vrev:R"])
    rows.append(("counterexample: first context with the plain anchor first loses the arrivals",
                 first_ctx.get("L"), []))
    anchor_ctx, _ = expand_first_context(["L", "vrev:R"])
    rows.append(("counterexample: first context with the arrival as an anchor has no context",
                 anchor_ctx.get("L"), None))
    return bad + report("arrivals", rows)


# --- Part D: timings -----------------------------------------------------------------


def part_d(tmp: str, n_rows: int) -> None:
    rng = random.Random(8101)
    dim = 256
    conn = vec_conn(os.path.join(tmp, "cost.db"))
    conn.execute(f"CREATE VIRTUAL TABLE v USING vec0(node_id TEXT PRIMARY KEY, pack_id TEXT partition key,"
                 f" embedding float[{dim}] distance_metric=cosine, +document TEXT, +metadata TEXT)")
    packs = [f"P{i}" for i in range(8)]
    conn.execute("BEGIN")
    ids = []
    for i in range(n_rows):
        nid = f"vrev:{i:06d}#1" if i % 2 else f"plain{i:06d}"
        ids.append(nid)
        conn.execute("INSERT INTO v VALUES (?, ?, ?, ?, ?)",
                     (nid, packs[i % len(packs)], json.dumps(_vec(rng, dim)),
                      "body text " * 40, json.dumps({"pack_id": packs[i % len(packs)], "role": "chunk"})))
    conn.execute("COMMIT")
    q = json.dumps(_vec(rng, dim))

    def timed(label: str, sql: str, args) -> None:
        best = None
        for _ in range(3):
            t0 = time.perf_counter()
            conn.execute(sql, args).fetchall()
            ms = (time.perf_counter() - t0) * 1000
            best = ms if best is None else min(best, ms)
        print(f"[cost] {label}: best of 3 = {best:.1f} ms (rows {n_rows}, dim {dim})")

    knn = ("SELECT node_id, distance, document, metadata FROM v WHERE embedding MATCH ? AND k = ?"
           " AND pack_id = ? ORDER BY distance")
    timed("one partition KNN k=10", knn, (q, 10, "P0"))
    timed("one partition KNN k=4096", knn, (q, 4096, "P0"))
    for size in (100, 1000, 5000):
        subset = json.dumps(ids[1:2 * size:2])
        timed(f"id restricted KNN over {size} ids", "SELECT node_id, distance FROM v WHERE embedding MATCH ?"
              " AND k = 10 AND node_id IN (SELECT value FROM json_each(?)) ORDER BY distance", (q, subset))
    conn.close()

    db = make_sqlite(os.path.join(tmp, "admit_cost.db"))
    db.conn.execute("BEGIN")
    for i in range(n_rows):
        vid, cid = f"ver:{i}", f"vrev:{i:06d}"
        db.conn.execute("INSERT INTO versions VALUES (?, ?, 'P', 'kr', 'valid')", (vid, f"L{i // 4}"))
        db.conn.execute("INSERT OR IGNORE INTO result_units VALUES (?, 'kr', 'Asia/Seoul')", (f"L{i // 4}",))
        k = i % 4
        db.conn.execute(
            "INSERT INTO version_states (version_id, recorded_from_seq, content_id, valid_from_kind,"
            " valid_from_us, valid_to_kind, valid_to_us) VALUES (?, 1, ?, 'value', ?, 'value', ?)",
            (vid, cid, k * 10, (k + 1) * 10))
        db.conn.execute("INSERT INTO content_sources VALUES (?, ?)", (cid, cid + "#1"))
    db.conn.execute("INSERT INTO qwin VALUES ('*', 15, 16)")
    db.conn.execute("COMMIT")
    t0 = time.perf_counter()
    got = db.run(ADMIT_SQL, (1, 1, "P"))
    ms = (time.perf_counter() - t0) * 1000
    print(f"[cost] admission set over {n_rows} versions: {len(got)} rows in {ms:.1f} ms")
    for row in db.conn.execute("EXPLAIN QUERY PLAN " + ADMIT_SQL.replace("{p}", ""), (1, 1, "P")):
        print(f"[cost-plan]   {row[-1]}")
    db.conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sqlite-dir", required=True, help="existing parent directory for a new temp dir")
    ap.add_argument("--pg-url", default=None)
    ap.add_argument("--n", type=int, default=8000, help="rows of the part D timings")
    args = ap.parse_args()
    tmp = tempfile.mkdtemp(prefix="probe810-", dir=args.sqlite_dir)
    bad = 0
    schemas_left = None
    try:
        print(f"sqlite {sqlite3.sqlite_version}")
        bad += part_a(make_sqlite(os.path.join(tmp, "a.db")), "admit-sqlite")
        if args.pg_url:
            db, schema = make_pg(args.pg_url)
            try:
                bad += part_a(db, "admit-pg")
            finally:
                db.run(f"DROP SCHEMA {schema} CASCADE")
                left = db.run("SELECT count(*) FROM information_schema.schemata WHERE schema_name LIKE %s",
                              ("probe810_%",))
                schemas_left = left[0][0]
                db.conn.close()
        bad += fts_leg(tmp)
        bad += memory_window_leg(tmp)
        bad += vec_leg(tmp)
        bad += part_c()
        part_d(tmp, args.n)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if schemas_left is not None:
        print(f"pg probe schemas left: {schemas_left}")
    print(f"MISMATCH count: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
