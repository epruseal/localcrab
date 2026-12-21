"""Reduced probe for the #808 write contract (docs/issue-808-write-contract.md).

The probe checks the reserved id space of W-07 and section 9 of the design.
Only the version writer may create rows with a reserved id prefix. A writer is
the version writer while its own transaction has taken a sequence from the
clock row and has not yet written the record_tx row. A row trigger checks
this marker. The probe uses stand-in tables. It does not open a product store.

The probe also checks reference rules with counterexamples and controls:
the state decision of section 8.2, the fork copy refusal of section 11.3
(on both databases), and the local date-time rule of section 7.3.
Rows named "round2" or "round3" show the old rule on the same counterexample.

SQLite cases run in a new temporary directory. With --pg-url the probe also
runs the PostgreSQL cases in a new schema and drops the schema at the end.
Each case prints "ok" or "MISMATCH". Any MISMATCH gives exit code 1.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import tempfile

RESERVED = ("ver:", "vrev:", "evt:")


def _reserved_sql(column: str) -> str:
    return " OR ".join(f"substr({column}, 1, {len(p)}) = '{p}'" for p in RESERVED)


def report(tag: str, rows) -> int:
    bad = 0
    for name, observed, expected in rows:
        status = "ok" if observed == expected else "MISMATCH"
        bad += status != "ok"
        print(f"[{tag}] {status} {name}: {observed}" + ("" if status == "ok" else f" (expected {expected})"))
    return bad


# --- SQLite -----------------------------------------------------------------

SQLITE_MARKER = (
    "(SELECT last_seq FROM record_clock WHERE id = 1) > "
    "(SELECT COALESCE(MAX(seq), 0) FROM record_tx)"
)


def sqlite_cases(path: str) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("CREATE TABLE record_tx (seq INTEGER PRIMARY KEY, recorded_us INTEGER NOT NULL UNIQUE)")
    conn.execute(
        "CREATE TABLE record_clock (id INTEGER PRIMARY KEY, last_seq INTEGER NOT NULL "
        "REFERENCES record_tx(seq) DEFERRABLE INITIALLY DEFERRED)"
    )
    conn.execute("CREATE TABLE src (source_id TEXT PRIMARY KEY, text TEXT)")
    conn.execute("INSERT INTO record_tx VALUES (0, -9223372036854775808)")
    conn.execute("INSERT INTO record_clock VALUES (1, 0)")
    conn.execute(
        "CREATE TRIGGER src_reserved BEFORE INSERT ON src "
        f"WHEN ({_reserved_sql('NEW.source_id')}) AND NOT ({SQLITE_MARKER}) "
        "BEGIN SELECT RAISE(ABORT, 'reserved_id'); END"
    )
    rows = []

    def attempt(sql, args=()):
        try:
            conn.execute(sql, args)
            return "done"
        except sqlite3.IntegrityError as exc:
            return "reserved_id" if "reserved_id" in str(exc) else f"error {exc}"

    # Ordinary writer, no marker: a reserved id is refused, a plain id is accepted.
    conn.execute("BEGIN IMMEDIATE")
    rows.append(("plain writer creates vrev: id", attempt("INSERT INTO src VALUES ('vrev:a', 't')"), "reserved_id"))
    rows.append(("plain writer creates evt: id", attempt("INSERT INTO src VALUES ('evt:a', 't')"), "reserved_id"))
    rows.append(("plain writer creates plain id", attempt("INSERT INTO src VALUES ('a', 't')"), "done"))
    rows.append((
        "plain writer upsert on vrev: id",
        attempt("INSERT INTO src VALUES ('vrev:a', 't') ON CONFLICT(source_id) DO UPDATE SET text = excluded.text"),
        "reserved_id",
    ))
    conn.execute("COMMIT")

    # Version writer: marker open between the clock step and the record_tx row.
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE record_clock SET last_seq = last_seq + 1 WHERE id = 1")
    rows.append(("version writer with open marker", attempt("INSERT INTO src VALUES ('vrev:b', 't')"), "done"))
    conn.execute("INSERT INTO record_tx VALUES (1, 100)")
    rows.append(("version writer after record_tx row", attempt("INSERT INTO src VALUES ('vrev:c', 't')"), "reserved_id"))
    conn.execute("COMMIT")

    # After the commit the marker is closed for the next writer.
    conn.execute("BEGIN IMMEDIATE")
    rows.append(("next plain writer after commit", attempt("INSERT INTO src VALUES ('vrev:d', 't')"), "reserved_id"))
    conn.execute("ROLLBACK")

    # A writer that opens the marker and commits without the record_tx row would
    # leave the marker open for everyone. The deferred key refuses that commit.
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE record_clock SET last_seq = last_seq + 1 WHERE id = 1")
    try:
        conn.execute("COMMIT")
        dangling = "committed"
    except sqlite3.IntegrityError:
        conn.execute("ROLLBACK")
        dangling = "refused"
    rows.append(("commit with open marker and no record_tx row", dangling, "refused"))
    rows.append(("marker closed after the refused commit",
                 str(conn.execute(f"SELECT {SQLITE_MARKER}").fetchone()[0]), "0"))
    count = conn.execute("SELECT count(*) FROM src").fetchone()[0]
    rows.append(("rows kept", str(count), "2"))
    conn.close()
    return rows


# --- State decision (section 8.2) -------------------------------------------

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


DUPLICATE = "version_duplicate_in_batch"


def decide_batch(items: list[tuple], states: dict) -> str:
    """Decide one batch. items are (version_key, op, expected, digest).

    A duplicate version key refuses the batch before any state is read.
    One refused item refuses the whole batch.
    """
    keys = [item[0] for item in items]
    if len(set(keys)) != len(keys):
        return DUPLICATE
    results = [decide(op, exp, states[key], dig) for key, op, exp, dig in items]
    refused = [r for r in results if r in (CONFLICT, REQUIRED)]
    return f"rejected {refused[0]}" if refused else " ".join(results)


def decide_round3(op: str, expected, state: dict, digest: str | None = None) -> str:
    """The round 3 text: same digest before the epoch check."""
    if op == "record" and state["kind"] == "current" and digest == state["digest"]:
        return "unchanged"
    return decide(op, expected, state, digest)


def decide_batch_round3(items: list[tuple], states: dict) -> str:
    """The round 3 text: no duplicate check, items in input order."""
    local = dict(states)
    out = []
    for key, op, exp, dig in items:
        result = decide(op, exp, local[key], dig)
        out.append(result)
        if result == "retracted":
            st = local[key]
            local[key] = {"kind": "retracted", "epoch": st["epoch"], "last_seq": st["seq"], "retracted_seq": 99}
    return " ".join(out)


def decide_round2(op: str, expected, state: dict, digest: str | None = None) -> str:
    """The round 2 text, kept to show that the counterexamples are real."""
    kind = state["kind"]
    if op == "record" and kind == "current" and digest == state["digest"]:
        return "unchanged"
    if expected is None:
        return "recorded" if op == "record" and kind == "absent" else REQUIRED
    stored = "absent" if kind == "absent" else (
        {"epoch": state["epoch"], "recorded_from_seq": state["seq"]} if kind == "current"
        else {"epoch": state["epoch"], "retracted_seq": state["retracted_seq"]}
    )
    if expected != stored:
        return CONFLICT
    if op == "retract":
        return "retracted"
    return {"absent": "recorded", "current": "corrected", "retracted": "recorded"}[kind]


def state_cases() -> list[tuple[str, str, str]]:
    absent = {"kind": "absent"}
    cur = {"kind": "current", "epoch": "e1", "seq": 7, "digest": "d2"}
    ret = {"kind": "retracted", "epoch": "e1", "last_seq": 7, "retracted_seq": 9}
    at7 = {"epoch": "e1", "recorded_from_seq": 7}
    at5 = {"epoch": "e1", "recorded_from_seq": 5}
    rows = [
        # Normal controls.
        ("first record, no expected", decide("record", None, absent, "d1"), "recorded"),
        ("first record, absent", decide("record", "absent", absent, "d1"), "recorded"),
        ("correction with current seq", decide("record", at7, cur, "d3"), "corrected"),
        ("retract with current seq", decide("retract", at7, cur), "retracted"),
        ("retract retry after lost reply", decide("retract", at7, ret), "unchanged"),
        ("restore with retracted seq", decide("record", {"epoch": "e1", "retracted_seq": 9}, ret, "d2"), "recorded"),
        # Counterexamples of round 2, blocking item 1.
        ("same digest retry with absent", decide("record", "absent", cur, "d2"), "unchanged"),
        ("same digest retry with old seq", decide("record", at5, cur, "d2"), "unchanged"),
        ("same digest retry, no expected", decide("record", None, cur, "d2"), "unchanged"),
        ("retract on absent with absent", decide("retract", "absent", absent), CONFLICT),
        ("retract on retracted with retracted_seq",
         decide("retract", {"epoch": "e1", "retracted_seq": 9}, ret), CONFLICT),
        ("retract with seq closed by correction", decide("retract", at5, cur), CONFLICT),
        ("retract on absent, no expected", decide("retract", None, absent), REQUIRED),
        ("other epoch", decide("record", {"epoch": "e0", "recorded_from_seq": 7}, cur, "d3"), CONFLICT),
        # Different digest stays refused.
        ("old first record, no expected", decide("record", None, cur, "d1"), REQUIRED),
        ("old first record, absent", decide("record", "absent", cur, "d1"), CONFLICT),
        ("old correction", decide("record", at5, cur, "d1"), CONFLICT),
        ("old first record after retract", decide("record", None, ret, "d1"), REQUIRED),
        # The round 2 text on the same counterexamples.
        ("round2 text: retract on absent with absent", decide_round2("retract", "absent", absent), "retracted"),
        ("round2 text: retract on retracted with retracted_seq",
         decide_round2("retract", {"epoch": "e1", "retracted_seq": 9}, ret), "retracted"),
    ]
    # Round 3 blocking item 1: the epoch check comes before the digest.
    cur2 = {"kind": "current", "epoch": "e2", "seq": 7, "digest": "d2"}
    old7 = {"epoch": "e1", "recorded_from_seq": 7}
    rows += [
        ("old epoch, same digest, recorded_from_seq", decide("record", old7, cur2, "d2"), CONFLICT),
        ("old epoch, same digest, retracted_seq",
         decide("record", {"epoch": "e1", "retracted_seq": 9}, cur2, "d2"), CONFLICT),
        ("mixed batch: old epoch item and new key",
         decide_batch([("v1", "record", old7, "d2"), ("v2", "record", None, "d9")], {"v1": cur2, "v2": absent}),
         f"rejected {CONFLICT}"),
        ("control: batch of two keys, same epoch",
         decide_batch([("v1", "record", at7, "d2"), ("v2", "record", None, "d9")], {"v1": cur, "v2": absent}),
         "unchanged recorded"),
        ("round3 text: old epoch, same digest", decide_round3("record", old7, cur2, "d2"), "unchanged"),
    ]
    # Round 3 blocking item 2: one item for each version key in a batch.
    pairs = {
        "record and retract": [("v1", "record", at7, "d2"), ("v1", "retract", at7, None)],
        "two corrections": [("v1", "record", at7, "d3"), ("v1", "record", at7, "d4")],
        "same record twice": [("v1", "record", at7, "d3"), ("v1", "record", at7, "d3")],
    }
    for name, items in pairs.items():
        rows.append((f"duplicate key, {name}", decide_batch(items, {"v1": cur}), DUPLICATE))
        rows.append((f"duplicate key, {name}, reversed", decide_batch(items[::-1], {"v1": cur}), DUPLICATE))
    rec_ret = pairs["record and retract"]
    rows += [
        ("round3 text: record and retract", decide_batch_round3(rec_ret, {"v1": cur}), "unchanged retracted"),
        ("round3 text: record and retract, reversed",
         decide_batch_round3(rec_ret[::-1], {"v1": cur}), f"retracted {CONFLICT}"),
    ]
    return rows


# --- Fork copy re-ingest (section 11.3) -------------------------------------

FORK_FORBIDDEN = "fork_copy_reingest_forbidden"


def fork_cases(conn, ph: str, table: str) -> list[tuple[str, str, str]]:
    """Run the fork copy refusal on stand-in rows. ph is the paramstyle mark."""
    cur = conn.cursor()
    cur.execute(
        f"CREATE TABLE {table} (logical_id TEXT PRIMARY KEY, pack_id TEXT NOT NULL, "
        "forked_from_id TEXT, parent_id TEXT)"
    )

    def fork_copy(src, dst, salt, keep_root=True):
        # parent_id stands in for attrs.forked_from (the direct parent).
        root = "COALESCE(forked_from_id, logical_id)" if keep_root else "logical_id"
        cur.execute(
            f"INSERT INTO {table} SELECT logical_id || {ph}, {ph}, {root}, logical_id "
            f"FROM {table} WHERE pack_id = {ph}",
            ("~" + salt, dst, src),
        )

    def forked_from(lid):
        cur.execute(f"SELECT forked_from_id, parent_id FROM {table} WHERE logical_id = {ph}", (lid,))
        return ", ".join(str(v) for v in cur.fetchone())

    def count(pack):
        cur.execute(f"SELECT count(*) FROM {table} WHERE pack_id = {ph}", (pack,))
        return cur.fetchone()[0]

    def ingest(pack, eid, fork_check=True):
        if fork_check:
            cur.execute(f"SELECT 1 FROM {table} WHERE pack_id = {ph} AND forked_from_id = {ph}", (pack, eid))
            if cur.fetchone():
                return FORK_FORBIDDEN
        cur.execute(f"SELECT pack_id FROM {table} WHERE logical_id = {ph}", (eid,))
        owner = cur.fetchone()
        if owner:
            return "unchanged" if owner[0] == pack else "owner_conflict"
        cur.execute(f"INSERT INTO {table} VALUES ({ph}, {ph}, NULL, NULL)", (eid, pack))
        return "recorded"

    e = "evt:e1"
    rows = [("original pack records E", ingest("A", e), "recorded")]
    fork_copy("A", "F", "s1")
    before = count("F")
    rows.append(("fork pack re-ingest of E, original alive", ingest("F", e), FORK_FORBIDDEN))
    rows.append(("control: original pack re-ingest of E", ingest("A", e), "unchanged"))
    cur.execute(f"DELETE FROM {table} WHERE pack_id = 'A'")
    rows.append(("fork pack re-ingest of E, original deleted", ingest("F", e), FORK_FORBIDDEN))
    rows.append(("fork pack target count unchanged", str(count("F")), str(before)))
    rows.append(("control: other pack records new event", ingest("C", "evt:e2"), "recorded"))
    rows.append(("control: fork pack records new event", ingest("F", "evt:e3"), "recorded"))
    rows.append(("round2 rule: fork pack re-ingest after delete", ingest("F", e, fork_check=False), "recorded"))
    cur.execute(f"SELECT count(*) FROM {table} WHERE logical_id = {ph} OR forked_from_id = {ph}", (e, e))
    rows.append(("round2 rule leaves E and its fork copy together", str(cur.fetchone()[0]), "2"))

    # Round 3 blocking item 3: a fork of a fork keeps the first source id.
    cur.execute(f"DELETE FROM {table}")
    rows.append(("refork: original pack records E", ingest("A", e), "recorded"))
    fork_copy("A", "F", "s1")
    fork_copy("F", "G", "s2")
    g = e + "~s1~s2"
    rows.append(("refork: G copy keeps first id, parent is F copy", forked_from(g), f"{e}, {e}~s1"))
    g_before = count("G")
    rows.append(("refork: G re-ingest, all packs alive", ingest("G", e), FORK_FORBIDDEN))
    cur.execute(f"DELETE FROM {table} WHERE pack_id = 'F'")
    rows.append(("refork: G re-ingest, middle pack F deleted", ingest("G", e), FORK_FORBIDDEN))
    cur.execute(f"DELETE FROM {table} WHERE pack_id = 'A'")
    rows.append(("refork: G re-ingest, original A deleted", ingest("G", e), FORK_FORBIDDEN))
    rows.append(("refork: G target count unchanged", str(count("G")), str(g_before)))
    rows.append(("control: other pack records same E after A deleted", ingest("C", e), "recorded"))
    rows.append(("control: other pack re-ingest of its E", ingest("C", e), "unchanged"))

    # The round 3 rule stored the direct parent id.
    cur.execute(f"DELETE FROM {table}")
    ingest("A", e)
    fork_copy("A", "F", "s1", keep_root=False)
    fork_copy("F", "G", "s2", keep_root=False)
    rows.append(("round3 rule: G re-ingest, all packs alive", ingest("G", e), "owner_conflict"))
    cur.execute(f"DELETE FROM {table} WHERE pack_id = 'A'")
    rows.append(("round3 rule: G re-ingest after A deleted", ingest("G", e), "recorded"))
    cur.close()
    return rows


# --- Local date-time (section 7.3) ------------------------------------------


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


def resolve_round2(text: str, zone: str) -> str:
    """The round 2 rule: attach the zone with no check."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(zone))
    return "accepted"


def time_cases() -> list[tuple[str, str, str]]:
    ny = "America/New_York"
    ok, attrs = resolve_local("2026-03-08T12:00", ny)
    rows = [
        ("fold: 2026-11-01T01:30 New York", resolve_local("2026-11-01T01:30", ny)[0], "time_zone_ambiguous"),
        ("gap: 2026-03-08T02:30 New York", resolve_local("2026-03-08T02:30", ny)[0], "time_nonexistent"),
        ("gap at midnight: 2026-09-06T00:00 Santiago",
         resolve_local("2026-09-06T00:00", "America/Santiago")[0], "time_nonexistent"),
        ("control: 2026-03-08T12:00 New York", ok, "accepted"),
        ("control: IANA name kept", (attrs or {}).get("time_zone_source", {}).get("name", ""), ny),
        ("control: 2026-03-08T02:30 Seoul", resolve_local("2026-03-08T02:30", "Asia/Seoul")[0], "accepted"),
        ("control: fold time with offset", resolve_local("2026-11-01T01:30-04:00", ny)[0], "accepted"),
        ("round2 rule: fold time", resolve_round2("2026-11-01T01:30", ny), "accepted"),
        ("round2 rule: gap time", resolve_round2("2026-03-08T02:30", ny), "accepted"),
    ]
    return rows


# --- PostgreSQL -------------------------------------------------------------


def pg_fork_cases(url: str) -> int:
    from opencrab.stores._pg_url import connect_psycopg2  # #713: no DSN in errors

    schema = f"probe808f_{os.getpid()}_{os.urandom(4).hex()}"
    conn = connect_psycopg2(url)
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {schema}")
        rows = fork_cases(conn, "%s", f"{schema}.logical_targets")
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM information_schema.schemata WHERE schema_name = %s", (schema,))
            print("pg fork schema left after rollback:", cur.fetchone()[0])
        conn.close()
    return report("pg-fork", rows)


def pg_cases(url: str) -> int:
    """Check that the marker removes the multi-id wait cycle of #807 N2.

    Control: without the trigger, a loader upsert batch and a version write
    batch that take two new ids in reverse order wait on each other.
    With the trigger, the loader is refused at its first reserved id. It does
    not wait and holds no row the version writer needs.
    """
    import psycopg2

    from opencrab.stores._pg_url import connect_psycopg2  # #713: no DSN in errors

    schema = f"probe808_{os.getpid()}_{os.urandom(4).hex()}"
    admin = connect_psycopg2(url)
    v = connect_psycopg2(url)
    loader = connect_psycopg2(url)
    created = False
    rows = []

    def attempt(conn, sql, args=(), savepoint=True):
        with conn.cursor() as cur:
            if savepoint:
                cur.execute("SAVEPOINT probe")
            cur.execute("SET LOCAL lock_timeout = '1500ms'")
            try:
                cur.execute(sql, args)
                return "done"
            except psycopg2.errors.LockNotAvailable:
                cur.execute("ROLLBACK TO SAVEPOINT probe")
                return "lock_timeout"
            except psycopg2.errors.RaiseException as exc:
                cur.execute("ROLLBACK TO SAVEPOINT probe")
                return "reserved_id" if "reserved_id" in str(exc) else f"error {exc}"

    try:
        with admin.cursor() as cur:
            cur.execute("SELECT version()")
            print("pg", cur.fetchone()[0].split(",")[0])
            cur.execute(f"CREATE SCHEMA {schema}")
            created = True
            cur.execute(f"CREATE TABLE {schema}.record_tx (seq BIGINT PRIMARY KEY, recorded_us BIGINT NOT NULL UNIQUE)")
            cur.execute(
                f"CREATE TABLE {schema}.record_clock (id BIGINT PRIMARY KEY, last_seq BIGINT NOT NULL "
                f"REFERENCES {schema}.record_tx(seq) DEFERRABLE INITIALLY DEFERRED)"
            )
            cur.execute(f"INSERT INTO {schema}.record_tx VALUES (0, -9223372036854775808)")
            cur.execute(f"INSERT INTO {schema}.record_clock VALUES (1, 0)")
            for table in ("vec_plain", "vec"):
                cur.execute(f"CREATE TABLE {schema}.{table} (node_id TEXT PRIMARY KEY, doc TEXT)")
            cur.execute(
                f"CREATE FUNCTION {schema}.reserved_guard() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                f"IF ({_reserved_sql('NEW.node_id')}) AND NOT ("
                f"(SELECT last_seq FROM {schema}.record_clock WHERE id = 1) > "
                f"(SELECT COALESCE(MAX(seq), 0) FROM {schema}.record_tx)) "
                "THEN RAISE EXCEPTION 'reserved_id'; END IF; RETURN NEW; END $$"
            )
            cur.execute(
                f"CREATE TRIGGER vec_reserved BEFORE INSERT ON {schema}.vec "
                f"FOR EACH ROW EXECUTE FUNCTION {schema}.reserved_guard()"
            )
        admin.commit()

        upsert = "INSERT INTO {t} VALUES (%s, 'loader') ON CONFLICT (node_id) DO UPDATE SET doc = excluded.doc"

        # Control: no trigger, reverse order of two new ids, real upsert.
        t = f"{schema}.vec_plain"
        with v.cursor() as cur:
            cur.execute(f"INSERT INTO {t} VALUES ('vrev:y', 'version')")
        with loader.cursor() as cur:
            cur.execute(upsert.format(t=t), ("vrev:x",))
        v_waits = attempt(v, f"INSERT INTO {t} VALUES ('vrev:x', 'version')")
        loader_waits = attempt(loader, upsert.format(t=t), ("vrev:y",))
        v.rollback()
        loader.rollback()
        rows.append(("control: reverse order upsert, no trigger: version waits, loader waits",
                     f"{v_waits}, {loader_waits}", "lock_timeout, lock_timeout"))

        # Trigger: the version writer opens the marker and takes both ids in byte order.
        t = f"{schema}.vec"
        with v.cursor() as cur:
            cur.execute(f"UPDATE {schema}.record_clock SET last_seq = last_seq + 1 WHERE id = 1 RETURNING last_seq")
            seq = cur.fetchone()[0]
        v_first = attempt(v, f"INSERT INTO {t} VALUES ('vrev:x', 'version')")
        loader_x = attempt(loader, upsert.format(t=t), ("vrev:y",))
        loader_y = attempt(loader, upsert.format(t=t), ("vrev:x",))
        loader_plain = attempt(loader, upsert.format(t=t), ("plain-1",))
        v_second = attempt(v, f"INSERT INTO {t} VALUES ('vrev:y', 'version')")
        rows.append(("marker open: version writer inserts both ids", f"{v_first}, {v_second}", "done, done"))
        rows.append(("marker open in other tx: loader upsert of new and held reserved ids",
                     f"{loader_x}, {loader_y}", "reserved_id, reserved_id"))
        rows.append(("loader plain id unaffected", loader_plain, "done"))
        with v.cursor() as cur:
            cur.execute(f"INSERT INTO {schema}.record_tx VALUES (%s, 100)", (seq,))
        closed = attempt(v, f"INSERT INTO {t} VALUES ('vrev:z', 'version')")
        rows.append(("version writer after record_tx row", closed, "reserved_id"))
        v.commit()
        loader.commit()
        after = attempt(loader, upsert.format(t=t), ("vrev:x",))
        loader.rollback()
        rows.append(("loader upsert on committed reserved id", after, "reserved_id"))
        with v.cursor() as cur:
            cur.execute(f"UPDATE {schema}.record_clock SET last_seq = last_seq + 1 WHERE id = 1")
        try:
            v.commit()
            dangling = "committed"
        except psycopg2.errors.ForeignKeyViolation:
            v.rollback()
            dangling = "refused"
        rows.append(("commit with open marker and no record_tx row", dangling, "refused"))
        with admin.cursor() as cur:
            cur.execute(f"SELECT node_id, doc FROM {t} ORDER BY node_id")
            kept = ", ".join(f"{i}={d}" for i, d in cur.fetchall())
        admin.rollback()
        rows.append(("rows kept", kept, "plain-1=loader, vrev:x=version, vrev:y=version"))
    finally:
        for conn in (v, loader):
            conn.rollback()
            conn.close()
        if created:
            with admin.cursor() as cur:
                cur.execute(f"DROP SCHEMA {schema} CASCADE")
            admin.commit()
        with admin.cursor() as cur:
            cur.execute("SELECT count(*) FROM information_schema.schemata WHERE schema_name = %s", (schema,))
            print("pg schema left after drop:", cur.fetchone()[0])
        admin.close()
    return report("pg-reserve", rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sqlite-dir", required=True, help="existing parent directory for a new temporary directory")
    ap.add_argument("--pg-url", help="PostgreSQL test database URL")
    args = ap.parse_args()
    if not os.path.isdir(args.sqlite_dir):
        print("--sqlite-dir must be an existing directory", file=sys.stderr)
        return 2
    work = tempfile.mkdtemp(prefix="probe808-", dir=args.sqlite_dir)
    try:
        print("sqlite", sqlite3.sqlite_version)
        bad = report("sqlite-reserve", sqlite_cases(os.path.join(work, "cases.db")))
        fork_db = sqlite3.connect(os.path.join(work, "fork.db"))
        try:
            bad += report("sqlite-fork", fork_cases(fork_db, "?", "logical_targets"))
        finally:
            fork_db.close()
    finally:
        shutil.rmtree(work)
    bad += report("state", state_cases())
    bad += report("time", time_cases())
    if args.pg_url:
        bad += pg_cases(args.pg_url)
        bad += pg_fork_cases(args.pg_url)
    print("mismatches:", bad)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
