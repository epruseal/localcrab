"""Synthetic probe for the issue 807 storage model (docs/issue-807-version-storage-model.md).

The probe creates the proposed tables in a new SQLite file in --sqlite-dir.
With --pg-url it also creates them in a new PostgreSQL schema and drops that
schema at the end. Use a test database only.

The probe checks the rejection points and the record clock order. It also
measures the cost on synthetic rows. It does not open the product stores and
does not read or write live data.

    python3 scripts/probe_version_storage_model.py --sqlite-dir DIR [--n N] [--pg-url URL]
"""

from __future__ import annotations

import argparse
import os
import random
import sqlite3
import sys
import time

MIN_US = -(2 ** 63)
MAX_US = 2 ** 63 - 1
DAY = 86_400_000_000
# 2026-01-01T00:00:00+09:00 in UTC microseconds.
JAN1 = 1_767_193_200_000_000


def day(n: int) -> int:
    return JAN1 + n * DAY


def _boundary_checks(side: str) -> str:
    """CHECK clauses that tie one period boundary's kind to its columns."""
    k, us, hi = f"{side}_kind", f"{side}_us", f"{side}_hi_us"
    return (
        f"CHECK ({k} IS NULL OR {k} <> 'value' OR ({us} IS NOT NULL AND {hi} IS NULL)), "
        f"CHECK ({k} IS NULL OR {k} <> 'uncertain' OR ({us} IS NOT NULL AND {hi} IS NOT NULL "
        f"AND {hi} > {us})), "
        f"CHECK ({k} IS NULL OR {k} NOT IN ('unknown', 'unbounded') OR ({us} IS NULL AND {hi} IS NULL)), "
    )


def ddl(dialect: str, prefix: str = "") -> list[str]:
    """The proposed tables (design section 6) plus stub graph_nodes and doc_sources."""
    p = prefix
    integer = "BIGINT" if dialect == "pg" else "INTEGER"
    js = "JSONB" if dialect == "pg" else "TEXT"
    # PostgreSQL index names take no schema prefix.
    ix = "" if dialect == "pg" else p
    kinds = "('value', 'uncertain', 'unknown', 'unbounded')"
    states = (
        f"CREATE TABLE {p}version_states ("
        f"version_id TEXT NOT NULL REFERENCES {p}versions(version_id), "
        f"recorded_from_seq {integer} NOT NULL REFERENCES {p}record_tx(seq), "
        f"recorded_to_seq {integer} REFERENCES {p}record_tx(seq), "
        "content_id TEXT NOT NULL, state_digest TEXT NOT NULL, "
        f"never_effective {integer} NOT NULL DEFAULT 0 CHECK (never_effective IN (0, 1)), "
        f"valid_from_kind TEXT CHECK (valid_from_kind IN {kinds}), "
        f"valid_from_us {integer}, valid_from_hi_us {integer}, "
        "valid_from_precision TEXT, valid_from_original TEXT, "
        f"valid_to_kind TEXT CHECK (valid_to_kind IN {kinds}), "
        f"valid_to_us {integer}, valid_to_hi_us {integer}, "
        "valid_to_precision TEXT, valid_to_original TEXT, "
        "end_kind TEXT CHECK (end_kind IN ('repealed', 'expired', 'invalidated', 'never_effective')), "
        "basis_kind TEXT CHECK (basis_kind IN "
        "('article_explicit', 'law_default_checked', 'law_default_unchecked')), "
        "event_kind TEXT CHECK (event_kind IN ('value', 'unknown')), "
        f"event_us {integer}, event_end_us {integer}, event_precision TEXT, event_original TEXT, "
        f"predecessor_version_id TEXT REFERENCES {p}versions(version_id), "
        f"core_from_us {integer}, core_to_us {integer}, "
        f"attrs {js} NOT NULL DEFAULT '{{}}', "
        "PRIMARY KEY (version_id, recorded_from_seq), "
        f"FOREIGN KEY (content_id, version_id) REFERENCES {p}content_revisions(content_id, version_id), "
        "CHECK (recorded_to_seq IS NULL OR recorded_to_seq > recorded_from_seq), "
        "CHECK (never_effective = 0 OR (valid_from_kind IS NULL AND valid_to_kind IS NULL "
        "AND end_kind = 'never_effective' AND core_from_us IS NULL)), "
        "CHECK ((core_from_us IS NULL) = (core_to_us IS NULL)), "
        "CHECK (core_from_us IS NULL OR core_from_us < core_to_us), "
        + _boundary_checks("valid_from")
        + _boundary_checks("valid_to")
        + "CHECK (event_kind IS NULL OR event_kind <> 'value' OR (event_us IS NOT NULL "
        "AND event_end_us > event_us)), "
        "CHECK (event_kind IS NULL OR event_kind <> 'unknown' "
        "OR (event_us IS NULL AND event_end_us IS NULL)), "
        "CHECK (valid_from_kind IS NULL OR valid_to_kind IS NULL OR valid_from_kind <> 'value' "
        "OR valid_to_kind <> 'value' OR valid_from_us < valid_to_us))"
    )
    return [
        f"CREATE TABLE {p}graph_nodes (node_id TEXT PRIMARY KEY)",
        f"CREATE TABLE {p}doc_sources (source_id TEXT PRIMARY KEY, text TEXT NOT NULL)",
        f"CREATE TABLE {p}record_clock (id {integer} PRIMARY KEY CHECK (id = 1), epoch TEXT NOT NULL, "
        f"last_seq {integer} NOT NULL, last_recorded_us {integer} NOT NULL)",
        f"CREATE TABLE {p}record_tx (seq {integer} PRIMARY KEY, "
        f"recorded_us {integer} NOT NULL UNIQUE, pack_id TEXT NOT NULL)",
        f"CREATE TABLE {p}logical_targets (logical_id TEXT PRIMARY KEY, pack_id TEXT NOT NULL, "
        "axis_kind TEXT NOT NULL CHECK (axis_kind IN ('valid', 'event')), "
        f"first_recorded_seq {integer} NOT NULL REFERENCES {p}record_tx(seq), "
        "UNIQUE (logical_id, pack_id))",
        f"CREATE TABLE {p}result_units ("
        f"logical_id TEXT NOT NULL REFERENCES {p}logical_targets(logical_id), "
        "jurisdiction TEXT NOT NULL, time_zone TEXT, PRIMARY KEY (logical_id, jurisdiction))",
        f"CREATE TABLE {p}versions (version_id TEXT PRIMARY KEY, logical_id TEXT NOT NULL, "
        "pack_id TEXT NOT NULL, jurisdiction TEXT NOT NULL, source_key TEXT NOT NULL, "
        "parallel_key TEXT NOT NULL, version_key TEXT NOT NULL, "
        f"first_recorded_seq {integer} NOT NULL REFERENCES {p}record_tx(seq), "
        f"FOREIGN KEY (logical_id, pack_id) REFERENCES {p}logical_targets(logical_id, pack_id) "
        "ON UPDATE CASCADE, "
        f"FOREIGN KEY (logical_id, jurisdiction) REFERENCES {p}result_units(logical_id, jurisdiction), "
        "UNIQUE (logical_id, jurisdiction, source_key, parallel_key, version_key))",
        f"CREATE TABLE {p}content_revisions ("
        f"content_id TEXT PRIMARY KEY REFERENCES {p}graph_nodes(node_id), "
        f"version_id TEXT NOT NULL REFERENCES {p}versions(version_id), "
        "content_digest TEXT NOT NULL, body_digest TEXT NOT NULL, node_digest TEXT NOT NULL, "
        f"first_recorded_seq {integer} NOT NULL REFERENCES {p}record_tx(seq), "
        "UNIQUE (version_id, content_digest), UNIQUE (content_id, version_id))",
        f"CREATE TABLE {p}content_sources ("
        f"content_id TEXT NOT NULL REFERENCES {p}content_revisions(content_id), "
        f"ordinal {integer} NOT NULL CHECK (ordinal >= 0), "
        f"source_id TEXT NOT NULL UNIQUE REFERENCES {p}doc_sources(source_id), "
        "PRIMARY KEY (content_id, ordinal))",
        states,
        f"CREATE UNIQUE INDEX {ix}uq_version_states_current ON {p}version_states(version_id) "
        "WHERE recorded_to_seq IS NULL",
        f"CREATE INDEX {ix}idx_version_states_content ON {p}version_states(content_id)",
        f"CREATE INDEX {ix}idx_versions_pack ON {p}versions(pack_id)",
        f"INSERT INTO {p}record_clock (id, epoch, last_seq, last_recorded_us) "
        "VALUES (1, 'probe-epoch', 0, 0)",
    ]


def core(fk, f, fhi, tk, t, thi):
    start = {"value": f, "uncertain": fhi, "unbounded": MIN_US}.get(fk)
    end = {"value": t, "uncertain": t, "unbounded": MAX_US}.get(tk)
    if start is None or end is None or start >= end:
        return None, None
    return start, end


class Db:
    def __init__(self, dialect: str, conn, prefix: str = "") -> None:
        self.dialect = dialect
        self.conn = conn
        self.p = prefix
        self.ph = "?" if dialect == "sqlite" else "%s"

    def q(self, sql: str) -> str:
        return sql.replace("{p}", self.p).replace("?", self.ph)

    def exec(self, sql: str, args=()):
        cur = self.conn.cursor()
        cur.execute(self.q(sql), args)
        return cur

    def begin(self) -> None:
        if self.dialect == "sqlite":
            self.conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        self.conn.commit()

    def rollback(self) -> None:
        self.conn.rollback()

    def alloc(self, pack: str, now_us: int = 0) -> int:
        """Take the clock row first. The row lock serializes version writers.

        The record_tx row exists from the start so that foreign keys hold. Its
        time is provisional and other transactions cannot see it before COMMIT.
        """
        self._greatest = "max" if self.dialect == "sqlite" else "GREATEST"
        seq, rec = self.exec(
            f"UPDATE {{p}}record_clock SET last_seq = last_seq + 1, "
            f"last_recorded_us = {self._greatest}(?, last_recorded_us + 1) WHERE id = 1 "
            "RETURNING last_seq, last_recorded_us",
            (now_us,),
        ).fetchone()
        self.exec("INSERT INTO {p}record_tx (seq, recorded_us, pack_id) VALUES (?, ?, ?)", (seq, rec, pack))
        self._pending = seq
        return seq

    def stamp(self, now_us: int) -> int:
        """Give the final record time just before COMMIT, under the same row lock."""
        seq = self._pending
        rec = self.exec(
            f"UPDATE {{p}}record_clock SET last_recorded_us = {self._greatest}(?, last_recorded_us) "
            "WHERE id = 1 RETURNING last_recorded_us",
            (now_us,),
        ).fetchone()[0]
        self.exec("UPDATE {p}record_tx SET recorded_us = ? WHERE seq = ?", (rec, seq))
        return rec

    def overlap(self, logical_id: str, jurisdiction: str):
        return self.exec(
            "WITH cur AS (SELECT v.source_key, v.parallel_key, s.version_id, s.core_from_us AS f, "
            "s.core_to_us AS t FROM {p}version_states s JOIN {p}versions v ON v.version_id = s.version_id "
            "WHERE s.recorded_to_seq IS NULL AND s.core_from_us IS NOT NULL "
            "AND v.logical_id = ? AND v.jurisdiction = ?), "
            "ordered AS (SELECT version_id, f, MAX(t) OVER (PARTITION BY source_key, parallel_key "
            "ORDER BY f, version_id ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prev_t FROM cur) "
            "SELECT version_id FROM ordered WHERE prev_t > f",
            (logical_id, jurisdiction),
        ).fetchall()

    def bound(self, known_us: int):
        return self.exec("SELECT MAX(seq) FROM {p}record_tx WHERE recorded_us <= ?", (known_us,)).fetchone()[0]

    def asof(self, logical_id: str, jurisdiction: str, bound: int):
        return self.exec(
            "SELECT s.version_id, s.valid_from_kind, s.valid_from_us, s.valid_to_kind, s.valid_to_us "
            "FROM {p}versions v JOIN {p}version_states s ON s.version_id = v.version_id "
            "WHERE v.logical_id = ? AND v.jurisdiction = ? AND s.recorded_from_seq <= ? "
            "AND (s.recorded_to_seq IS NULL OR s.recorded_to_seq > ?) ORDER BY s.version_id",
            (logical_id, jurisdiction, bound, bound),
        ).fetchall()

    # -- writers -----------------------------------------------------------
    def target(self, lid, pack, seq, jur="KR", tz="Asia/Seoul"):
        self.exec("INSERT INTO {p}logical_targets VALUES (?, ?, 'valid', ?)", (lid, pack, seq))
        self.exec("INSERT INTO {p}result_units VALUES (?, ?, ?)", (lid, jur, tz))

    def version(self, vid, lid, pack, seq, source="src-X", parallel="", jur="KR", chunks=1, text="body"):
        self.exec("INSERT INTO {p}versions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  (vid, lid, pack, jur, source, parallel, vid, seq))
        cid = "vc:" + vid
        self.exec("INSERT INTO {p}graph_nodes VALUES (?)", (cid,))
        self.exec("INSERT INTO {p}content_revisions VALUES (?, ?, ?, ?, ?, ?)",
                  (cid, vid, "d-" + text, "b-" + text, "n-" + vid, seq))
        for i in range(chunks):
            sid = f"{cid}#{i}"
            self.exec("INSERT INTO {p}doc_sources VALUES (?, ?)", (sid, f"{text} {i}"))
            self.exec("INSERT INTO {p}content_sources VALUES (?, ?, ?)", (cid, i, sid))
        return cid

    def state(self, vid, cid, seq, fk, f, tk, t, fhi=None, thi=None, end_kind=None, never=0):
        cf, ct = (None, None) if never else core(fk, f, fhi, tk, t, thi)
        self.exec(
            "INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id, state_digest, "
            "never_effective, valid_from_kind, valid_from_us, valid_from_hi_us, valid_to_kind, valid_to_us, "
            "valid_to_hi_us, end_kind, core_from_us, core_to_us) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (vid, seq, cid, f"s-{vid}-{seq}", never, fk, f, fhi, tk, t, thi, end_kind, cf, ct),
        )

    def close(self, vid, seq):
        self.exec("UPDATE {p}version_states SET recorded_to_seq = ? WHERE version_id = ? "
                  "AND recorded_to_seq IS NULL", (seq, vid))


def run_cases(db: Db) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    db_err = (sqlite3.IntegrityError,)
    try:
        import psycopg2
        db_err = db_err + (psycopg2.IntegrityError,)
    except ImportError:
        pass

    def case(name: str, body) -> None:
        db.begin()
        try:
            result = body()
        except OverlapRejectedError as exc:
            db.rollback()
            out.append((name, "rejected-by-check: " + str(exc)))
            return
        except db_err as exc:
            db.rollback()
            out.append((name, "rejected-by-db: " + type(exc).__name__ + ": " + str(exc).splitlines()[0][:90]))
            return
        db.commit()
        out.append((name, result))

    clock = {"now": JAN1 + 69 * DAY}

    def tick(us=1_000_000):
        clock["now"] += us
        return clock["now"]

    # E-03: two versions at t1, both corrected in one transaction at t2.
    def e03():
        s1 = db.alloc("pk-a")
        db.target("L-3", "pk-a", s1)
        ca = db.version("A", "L-3", "pk-a", s1)
        cb = db.version("B", "L-3", "pk-a", s1, text="body-b")
        db.state("A", ca, s1, "value", day(0), "value", day(181))
        db.state("B", cb, s1, "value", day(181), "unbounded", None)
        db.stamp(tick())
        return "ok"

    case("E-03 setup t1", e03)
    t1 = db.bound(clock["now"])

    def e03_fix():
        s2 = db.alloc("pk-a")
        db.close("A", s2)
        db.close("B", s2)
        db.state("A", "vc:A", s2, "value", day(0), "value", day(212))
        mid = db.overlap("L-3", "KR")
        db.state("B", "vc:B", s2, "value", day(212), "unbounded", None)
        end = db.overlap("L-3", "KR")
        db.stamp(tick())
        return f"overlap mid-transaction={len(mid)} at-commit={len(end)}"

    case("E-03 correction t2 (one transaction)", e03_fix)
    t2 = db.bound(clock["now"])
    out.append(("E-03 as-of known=t1", repr([r[0] + ":" + str(r[4]) for r in db.asof("L-3", "KR", t1)])))
    out.append(("E-03 as-of known=t2", repr([r[0] + ":" + str(r[4]) for r in db.asof("L-3", "KR", t2)])))

    def overlap_same_unit():
        s = db.alloc("pk-a")
        cid = db.version("A2", "L-3", "pk-a", s, text="body-a2")
        db.state("A2", cid, s, "value", day(100), "value", day(300))
        rows = db.overlap("L-3", "KR")
        if rows:
            raise OverlapRejectedError("version_period_overlap " + repr(sorted(r[0] for r in rows)))
        db.stamp(tick())
        return "accepted"

    case("E-08 same source definite overlap", overlap_same_unit)

    def other_source():
        s = db.alloc("pk-a")
        cid = db.version("Ap", "L-3", "pk-a", s, source="src-Y", text="body-ap")
        db.state("Ap", cid, s, "value", day(0), "unbounded", None)
        db.stamp(tick())
        return "accepted, overlap rows=" + str(len(db.overlap("L-3", "KR")))

    case("E-08 other source same period", other_source)

    def unknown_start():
        s = db.alloc("pk-a")
        cid = db.version("U", "L-3", "pk-a", s, text="body-u")
        db.state("U", cid, s, "unknown", None, "unbounded", None)
        db.stamp(tick())
        return "accepted, overlap rows=" + str(len(db.overlap("L-3", "KR")))

    case("E-07 unknown start in same unit", unknown_start)

    def uncertain_vs_value():
        s = db.alloc("pk-a")
        db.target("L-9", "pk-a", s)
        c1 = db.version("M", "L-9", "pk-a", s, text="m")
        db.state("M", c1, s, "uncertain", day(59), "unbounded", None, fhi=day(90))
        c2 = db.version("P", "L-9", "pk-a", s, text="p")
        db.state("P", c2, s, "value", day(0), "value", day(75))
        db.stamp(tick())
        return "accepted, overlap rows=" + str(len(db.overlap("L-9", "KR")))

    case("T-25 uncertain start vs value end (possible overlap only)", uncertain_vs_value)

    def two_current():
        s = db.alloc("pk-a")
        db.state("B", "vc:B", s, "value", day(212), "unbounded", None)
        return "accepted"

    case("two current states of one version", two_current)

    def foreign_content():
        s = db.alloc("pk-a")
        db.close("A", s)
        db.state("A", "vc:B", s, "value", day(0), "value", day(212))
        return "accepted"

    case("state points at content of another version", foreign_content)

    def pack_mismatch():
        s = db.alloc("pk-b")
        db.version("X", "L-3", "pk-b", s, text="x")
        return "accepted"

    case("version pack differs from logical target pack", pack_mismatch)

    def dangling_source():
        db.alloc("pk-a")
        db.exec("INSERT INTO {p}content_sources VALUES (?, ?, ?)", ("vc:A", 9, "missing-source"))
        return "accepted"

    case("content member points at missing source", dangling_source)

    def delete_member_source():
        db.exec("DELETE FROM {p}doc_sources WHERE source_id = ?", ("vc:A#0",))
        return "accepted"

    case("delete a source row that a content revision owns", delete_member_source)

    def reversed_record():
        db.alloc("pk-a")
        db.exec("UPDATE {p}version_states SET recorded_to_seq = recorded_from_seq WHERE version_id = 'A' "
                "AND recorded_to_seq IS NULL")
        return "accepted"

    case("recorded_to not after recorded_from", reversed_record)

    def never_with_period():
        s = db.alloc("pk-a")
        cid = db.version("N", "L-3", "pk-a", s, text="n")
        db.exec("INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id, state_digest, "
                "never_effective, valid_from_kind, valid_from_us, end_kind) VALUES (?, ?, ?, 'x', 1, 'value', ?, "
                "'never_effective')", ("N", s, cid, day(0)))
        return "accepted"

    case("never_effective with a valid period", never_with_period)

    def reversed_period():
        s = db.alloc("pk-a")
        cid = db.version("R", "L-3", "pk-a", s, text="r")
        db.state("R", cid, s, "value", day(181), "value", day(151))
        return "accepted"

    case("definite reversed period", reversed_period)

    def clock_backward():
        before = db.exec("SELECT last_recorded_us FROM {p}record_clock").fetchone()[0]
        db.alloc("pk-a", before - 10 * DAY)
        rec = db.stamp(before - 10 * DAY)
        return f"server clock went back 10 days; new recorded_us - previous recorded_us = {rec - before}"

    case("record clock with a backward server clock", clock_backward)

    def uncertain_without_hi():
        s = db.alloc("pk-a")
        cid = db.version("H", "L-3", "pk-a", s, text="h")
        db.state("H", cid, s, "uncertain", day(400), "unbounded", None)
        return "accepted"

    case("uncertain start without its upper end", uncertain_without_hi)

    def pack_move():
        db.exec("UPDATE {p}logical_targets SET pack_id = 'pk-m' WHERE logical_id = 'L-9'")
        rows = db.exec("SELECT pack_id, COUNT(*) FROM {p}versions WHERE logical_id = 'L-9' "
                       "GROUP BY pack_id").fetchall()
        return "versions of L-9 by pack after move: " + repr([tuple(r) for r in rows])

    case("pack move of a logical target (ON UPDATE CASCADE)", pack_move)
    return out


def cost(db: Db, n: int, path: str) -> list[tuple[str, str]]:
    out = []
    rnd = random.Random(807)
    db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    base = os.path.getsize(path)
    t0 = time.perf_counter()
    db.begin()
    s = db.alloc("pk-c")
    db.stamp(JAN1 + 400 * DAY)
    for i in range(n):
        lid = f"C-{i}"
        db.target(lid, "pk-c", s)
        ca = db.version(f"C-{i}-a", lid, "pk-c", s, chunks=2, text=f"a{i}")
        cb = db.version(f"C-{i}-b", lid, "pk-c", s, chunks=2, text=f"b{i}")
        db.state(f"C-{i}-a", ca, s, "value", day(0), "value", day(181))
        db.state(f"C-{i}-b", cb, s, "value", day(181), "unbounded", None)
    db.commit()
    out.append(("bulk insert seconds", f"{time.perf_counter() - t0:.2f} for {n} targets"))
    corr = max(1, n // 10)
    t0 = time.perf_counter()
    for i in range(corr):
        db.begin()
        s2 = db.alloc("pk-c")
        lid = f"C-{i}"
        db.close(f"C-{i}-a", s2)
        db.close(f"C-{i}-b", s2)
        db.state(f"C-{i}-a", f"vc:C-{i}-a", s2, "value", day(0), "value", day(212))
        db.state(f"C-{i}-b", f"vc:C-{i}-b", s2, "value", day(212), "unbounded", None)
        assert not db.overlap(lid, "KR")
        db.stamp(JAN1 + 401 * DAY + i)
        db.commit()
    per = (time.perf_counter() - t0) / corr * 1000
    out.append(("time correction transaction ms (2 states closed, 2 added, overlap check, commit)", f"{per:.3f} avg over {corr}"))
    db.conn.execute("VACUUM")
    db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    after = os.path.getsize(path)
    states = db.exec("SELECT COUNT(*) FROM {p}version_states").fetchone()[0]
    out.append(("file bytes added per logical target (2 versions, 2 contents, 4 chunk links, states, stubs)",
                f"{(after - base) / n:.0f}"))
    out.append(("state rows", str(states)))
    try:
        for name, size in db.exec("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name ORDER BY name").fetchall():
            out.append((f"object bytes {name}", str(size)))
    except sqlite3.Error as exc:
        out.append(("object bytes", "dbstat unavailable: " + str(exc)))
    ids = [f"C-{rnd.randrange(n)}" for _ in range(2000)]
    t0 = time.perf_counter()
    for lid in ids:
        b = db.bound(JAN1 + 400 * DAY + 5)
        db.asof(lid, "KR", b)
    out.append(("as-of read ms (bound lookup + unit states)", f"{(time.perf_counter() - t0) / len(ids) * 1000:.3f}"))
    t0 = time.perf_counter()
    for lid in ids:
        db.overlap(lid, "KR")
    out.append(("overlap check ms per result unit", f"{(time.perf_counter() - t0) / len(ids) * 1000:.3f}"))
    plan = db.exec("EXPLAIN QUERY PLAN SELECT s.version_id FROM {p}versions v JOIN {p}version_states s "
                   "ON s.version_id = v.version_id WHERE v.logical_id = ? AND v.jurisdiction = ? "
                   "AND s.recorded_from_seq <= ? AND (s.recorded_to_seq IS NULL OR s.recorded_to_seq > ?)",
                   ("C-1", "KR", 5, 5)).fetchall()
    out.append(("as-of plan", " | ".join(str(r[-1]) for r in plan)))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sqlite-dir", required=True)
    ap.add_argument("--pg-url")
    ap.add_argument("--n", type=int, default=2000)
    args = ap.parse_args()
    print("sqlite", sqlite3.sqlite_version)
    path = os.path.join(args.sqlite_dir, "probe807-cases.db")
    for f in (path, path + "-wal", path + "-shm"):
        if os.path.exists(f):
            os.remove(f)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    for stmt in ddl("sqlite"):
        conn.execute(stmt)
    conn.isolation_level = None
    db = Db("sqlite", _AutoCommit(conn))
    for name, result in run_cases(db):
        print(f"[sqlite] {name}: {result}")
    conn.close()

    cpath = os.path.join(args.sqlite_dir, "probe807-cost.db")
    for f in (cpath, cpath + "-wal", cpath + "-shm"):
        if os.path.exists(f):
            os.remove(f)
    conn = sqlite3.connect(cpath, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    for stmt in ddl("sqlite"):
        conn.execute(stmt)
    conn.execute("VACUUM")
    db = Db("sqlite", _AutoCommit(conn))
    for name, result in cost(db, args.n, cpath):
        print(f"[sqlite-cost] {name}: {result}")
    conn.close()

    if args.pg_url:
        import psycopg2
        schema = f"probe807_{os.getpid()}"
        pconn = psycopg2.connect(args.pg_url)
        try:
            with pconn.cursor() as cur:
                cur.execute("SELECT version()")
                print("pg", cur.fetchone()[0].split(",")[0])
                cur.execute(f"CREATE SCHEMA {schema}")
                for stmt in ddl("pg", schema + "."):
                    cur.execute(stmt)
            pconn.commit()
            db = Db("pg", pconn, schema + ".")
            for name, result in run_cases(db):
                print(f"[pg] {name}: {result}")
        finally:
            pconn.rollback()
            with pconn.cursor() as cur:
                cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            pconn.commit()
            with pconn.cursor() as cur:
                cur.execute("SELECT count(*) FROM information_schema.schemata WHERE schema_name = %s", (schema,))
                print("pg schema left after drop:", cur.fetchone()[0])
            pconn.close()
        pg_lock_order(args.pg_url)
    return 0


def pg_lock_order(url: str) -> None:
    """Check that the clock row lock orders PostgreSQL commits by seq.

    Writer A takes the clock row and does not commit. Writer B must wait for
    the row. A reader snapshot must not see the provisional record_tx row of A.
    After A commits, B gets the next seq and a later record time.
    """
    import psycopg2

    schema = f"probe807lock_{os.getpid()}"
    admin = psycopg2.connect(url)
    a = psycopg2.connect(url)
    b = psycopg2.connect(url)
    r = psycopg2.connect(url)
    try:
        with admin.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {schema}")
            cur.execute(f"CREATE TABLE {schema}.record_clock (id BIGINT PRIMARY KEY, "
                        "last_seq BIGINT NOT NULL, last_recorded_us BIGINT NOT NULL)")
            cur.execute(f"CREATE TABLE {schema}.record_tx (seq BIGINT PRIMARY KEY, "
                        "recorded_us BIGINT NOT NULL UNIQUE)")
            cur.execute(f"INSERT INTO {schema}.record_clock VALUES (1, 0, 0)")
        admin.commit()
        alloc = (f"UPDATE {schema}.record_clock SET last_seq = last_seq + 1, "
                 "last_recorded_us = GREATEST(%s, last_recorded_us + 1) WHERE id = 1 "
                 "RETURNING last_seq, last_recorded_us")
        with a.cursor() as cur:
            cur.execute(alloc, (100,))
            seq_a, rec_a = cur.fetchone()
            cur.execute(f"INSERT INTO {schema}.record_tx VALUES (%s, %s)", (seq_a, rec_a))
        print("[pg-lock] A allocated seq", seq_a, "and holds the clock row")
        with r.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {schema}.record_tx")
            print("[pg-lock] reader snapshot max seq while A is open:", cur.fetchone()[0])
        r.rollback()
        with b.cursor() as cur:
            cur.execute("SET lock_timeout = '1500ms'")
            try:
                cur.execute(alloc, (50,))
                print("[pg-lock] B allocated without waiting: UNEXPECTED")
            except psycopg2.errors.LockNotAvailable:
                print("[pg-lock] B waited on the clock row while A is open: lock_timeout")
        b.rollback()
        a.commit()
        with b.cursor() as cur:
            cur.execute(alloc, (50,))
            seq_b, rec_b = cur.fetchone()
            cur.execute(f"INSERT INTO {schema}.record_tx VALUES (%s, %s)", (seq_b, rec_b))
        b.commit()
        print(f"[pg-lock] after A commit: B seq={seq_b} (A seq={seq_a}); "
              f"B recorded_us - A recorded_us = {rec_b - rec_a}")
    finally:
        for conn in (a, b, r):
            conn.rollback()
            conn.close()
        with admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        admin.commit()
        with admin.cursor() as cur:
            cur.execute("SELECT count(*) FROM information_schema.schemata WHERE schema_name = %s",
                        (schema,))
            print("[pg-lock] schema left after drop:", cur.fetchone()[0])
        admin.close()


class OverlapRejectedError(Exception):
    """The commit-time overlap check refused the transaction."""


class _AutoCommit:
    """Give sqlite3 autocommit mode the commit and rollback calls of a DB-API connection."""

    def __init__(self, conn) -> None:
        self._conn = conn

    def cursor(self):
        return self._conn.cursor()

    def execute(self, *a):
        return self._conn.execute(*a)

    def commit(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("COMMIT")

    def rollback(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")


if __name__ == "__main__":
    sys.exit(main())
