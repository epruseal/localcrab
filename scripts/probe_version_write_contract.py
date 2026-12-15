"""Reduced probe for the #808 write contract (docs/issue-808-write-contract.md).

The probe checks the reserved id space of W-07 and section 9 of the design.
Only the version writer may create rows with a reserved id prefix. A writer is
the version writer while its own transaction has taken a sequence from the
clock row and has not yet written the record_tx row. A row trigger checks
this marker. The probe uses stand-in tables. It does not open a product store.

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


# --- PostgreSQL -------------------------------------------------------------


def pg_cases(url: str) -> int:
    """Check that the marker removes the multi-id wait cycle of #807 N2.

    Control: without the trigger, a loader upsert batch and a version write
    batch that take two new ids in reverse order wait on each other.
    With the trigger, the loader is refused at its first reserved id. It does
    not wait and holds no row the version writer needs.
    """
    import psycopg2

    schema = f"probe808_{os.getpid()}_{os.urandom(4).hex()}"
    admin = psycopg2.connect(url)
    v = psycopg2.connect(url)
    loader = psycopg2.connect(url)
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
    finally:
        shutil.rmtree(work)
    if args.pg_url:
        bad += pg_cases(args.pg_url)
    print("mismatches:", bad)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
