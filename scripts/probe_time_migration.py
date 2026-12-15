"""Synthetic probe for the issue 811 migration design (docs/issue-811-time-migration.md).

The probe reuses the stand-in schema of scripts/probe_version_storage_model.py
(issue 807). It makes a new temporary directory under --sqlite-dir and works
only there. With --pg-url it also makes a new PostgreSQL schema in a test
database and drops it at the end. The probe does not open the product stores
and does not read or write live data.

Each case compares its result with an expected value and prints "ok" or
"MISMATCH". The exit code is 1 when a case does not match.

    python3 scripts/probe_time_migration.py --sqlite-dir DIR [--pg-url URL]
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_SPEC = importlib.util.spec_from_file_location("probe807", os.path.join(_HERE, "probe_version_storage_model.py"))
m807 = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(m807)

Db = m807.Db
day = m807.day
report = m807.report
RESERVED = ("ver:", "vrev:", "evt:")
PACK = "P"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def open_sqlite(path: str) -> tuple[sqlite3.Connection, Db]:
    conn = m807._sqlite(path)
    return conn, Db("sqlite", m807._AutoCommit(conn))


# -- legacy data (design section 3) --------------------------------------------

def legacy_target(db: Db, lid: str, text: str, chunks: int) -> list[str]:
    """A legacy node with content properties, a body source row and chunk rows (no version rows)."""
    db.exec("INSERT INTO {p}graph_nodes VALUES (?, ?)",
            (lid, db.js({"pack_id": PACK, "title": "t", "text": text})))
    ids = [lid] + [f"{lid}#c{i}" for i in range(chunks)]
    bodies = [text] + [f"{text} part {i}" for i in range(chunks)]
    for sid, body in zip(ids, bodies, strict=True):
        db.exec("INSERT INTO {p}doc_sources VALUES (?, ?, ?)",
                (sid, body, db.js({"pack_id": PACK, "node_id": lid})))
    return ids


def counts(db: Db) -> dict[str, int]:
    tables = ("record_tx", "logical_targets", "versions", "version_states", "doc_sources", "graph_nodes")
    return {t: db.exec(f"SELECT COUNT(*) FROM {{p}}{t}").fetchone()[0] for t in tables}


# -- migration batch (design section 6) ----------------------------------------

class NotPreservedError(Exception):
    """Finalize would delete a legacy row of a migrated target whose text no revision holds."""


class InjectedFailureError(Exception):
    """A failure injected between two loader steps."""


def revision_texts(item: dict) -> list[str]:
    """Body and chunk texts of the first revision, as the new build gives them."""
    return [item["text"]] + [f"{item['text']} part {i}" for i in range(item["chunks"])]


def plan(db: Db, item: dict) -> dict:
    """Read-only plan of one target (design 6.3). Writes nothing."""
    time = item.get("time")
    if time is None:
        cls = "not_migrated"
    elif time["from"][0] == "unknown" and time["to"][0] == "unknown":
        cls = "record_unknown"
    else:
        cls = "record_with_evidence"
    keep = {sha(t) for t in revision_texts(item)} if time is not None else set()
    legacy = db.exec("SELECT source_id, text FROM {p}doc_sources WHERE json_extract(metadata, '$.node_id') = ? "
                     "AND json_extract(metadata, '$.pack_id') = ?", (item["logical_id"], PACK)).fetchall()
    retire = sorted(sid for sid, _ in legacy) if time is not None else []
    lost = sorted(sid for sid, text in legacy if time is not None and sha(text) not in keep)
    return {"class": cls, "retire": retire, "not_preserved": lost}


def write_node(db: Db, item: dict) -> None:
    """Loader node step: the new build gives the node with version-independent properties only."""
    db.begin()
    db.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = ?",
            (db.js({"pack_id": PACK, "title": "t"}), item["logical_id"]))
    db.commit()


def write_version(db: Db, item: dict, now_us: int) -> str:
    """Loader version step (#808 record_versions): one transaction, idempotent on rerun."""
    lid, vid = item["logical_id"], "ver:" + item["logical_id"]
    if db.exec("SELECT 1 FROM {p}versions WHERE version_id = ?", (vid,)).fetchone() is not None:
        return "unchanged"
    db.begin()
    try:
        seq = db.alloc()
        db.target(lid, PACK, seq)
        cid = db.version(vid, lid, PACK, seq, text=item["text"], chunks=item["chunks"])
        (fk, f), (tk, t) = item["time"]["from"], item["time"]["to"]
        db.state(vid, cid, seq, fk, f, tk, t)
        db.stamp(now_us)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return "recorded"


def finalize(db: Db, item: dict, migrated: set[str]) -> list[str]:
    """Loader finalize step: delete legacy rows absent from the new build, with the preservation guard."""
    lid = item["logical_id"]
    db.begin()
    try:
        rows = db.exec("SELECT source_id, text FROM {p}doc_sources WHERE json_extract(metadata, '$.node_id') = ? "
                       "AND json_extract(metadata, '$.pack_id') = ?", (lid, PACK)).fetchall()
        kept = {r[0] for r in db.exec(
            "SELECT cs.text_digest FROM {p}content_sources cs JOIN {p}content_revisions r "
            "ON r.content_id = cs.content_id JOIN {p}versions v ON v.version_id = r.version_id "
            "WHERE v.logical_id = ?", (lid,)).fetchall()}
        for sid, text in rows:
            if lid in migrated and sha(text) not in kept:
                raise NotPreservedError(sid)
            db.exec("DELETE FROM {p}doc_sources WHERE source_id = ?", (sid,))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return sorted(r[0] for r in rows)


def migrate(db: Db, item: dict, now_us: int, fail_after_version: bool = False) -> str:
    """One loader run for one target: node, version, then finalize."""
    if item.get("time") is None:
        return "not_migrated"
    write_node(db, item)
    result = write_version(db, item, now_us)
    if fail_after_version:
        raise InjectedFailureError("between version and finalize")
    finalize(db, item, {item["logical_id"]})
    return result


def visible(db: Db, lid: str, known_us, now_us: int, valid_us: int):
    """Point query result: version ids that hold valid_us at the resolved bound."""
    b = db.resolve(known_us, now_us)
    if isinstance(b, str):
        return b
    rows = db.exec(
        "SELECT s.version_id FROM {p}versions v JOIN {p}version_states s ON s.version_id = v.version_id "
        "WHERE v.logical_id = ? AND s.recorded_from_seq <= ? AND (s.recorded_to_seq IS NULL OR "
        "s.recorded_to_seq > ?) AND (s.core_from_us IS NULL OR (s.core_from_us <= ? AND ? < s.core_to_us))",
        (lid, b, b, valid_us, valid_us)).fetchall()
    return sorted(r[0] for r in rows) or "not_recorded"


def run_migration_cases(work: str) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    conn, db = open_sqlite(os.path.join(work, "migrate.db"))
    t0 = day(100)

    a = legacy_target(db, "L-3", "article three", 2)
    b = legacy_target(db, "L-4", "article four", 1)
    legacy_target(db, "L-9", "article nine", 1)
    legacy_target(db, "L-7", "article seven", 1)
    db.exec("INSERT INTO {p}doc_sources VALUES (?, ?, ?)",
            ("L-4#stray", "text that no revision holds", db.js({"pack_id": PACK, "node_id": "L-4"})))
    before = counts(db)

    evidence = {"from": ("value", day(0)), "to": ("unbounded", None)}
    item_a = {"logical_id": "L-3", "text": "article three", "chunks": 2, "time": evidence}
    item_b = {"logical_id": "L-4", "text": "article four", "chunks": 1, "time": evidence}
    item_c = {"logical_id": "L-9", "text": "article nine", "chunks": 1, "time": None}
    item_d = {"logical_id": "L-7", "text": "article seven", "chunks": 1,
              "time": {"from": ("unknown", None), "to": ("unknown", None)}}

    plans = [plan(db, i) for i in (item_a, item_b, item_c, item_d)]
    out.append(("M0 plan classes", str([p["class"] for p in plans]),
                "['record_with_evidence', 'record_with_evidence', 'not_migrated', 'record_unknown']"))
    out.append(("M0b plan lists rows that would lose text and writes nothing",
                f"{[p['not_preserved'] for p in plans]} same={counts(db) == before}",
                "[[], ['L-4#stray'], [], []] same=True"))

    try:
        migrate(db, item_a, t0, fail_after_version=True)
        res = "finished"
    except InjectedFailureError:
        res = "stopped"
    mid_left = [sid for sid in a if db.exec("SELECT 1 FROM {p}doc_sources WHERE source_id = ?", (sid,)).fetchone()]
    out.append(("M1 stop between version and finalize keeps the legacy rows",
                f"{res} legacy_left={len(mid_left)} versions={db.exec('SELECT COUNT(*) FROM {p}versions').fetchone()[0]}",
                "stopped legacy_left=3 versions=1"))

    out.append(("M2 rerun of the loader after the stop", migrate(db, item_a, t0 + 1), "unchanged"))
    left = [sid for sid in a if db.exec("SELECT 1 FROM {p}doc_sources WHERE source_id = ?", (sid,)).fetchone()]
    rev_texts = sorted(r[0] for r in db.exec(
        "SELECT d.text FROM {p}content_sources cs JOIN {p}doc_sources d ON d.source_id = cs.source_id "
        "JOIN {p}content_revisions r ON r.content_id = cs.content_id WHERE r.version_id = 'ver:L-3'").fetchall())
    out.append(("M3 legacy rows retired and every legacy text is in the revision",
                f"left={left} texts={rev_texts}",
                "left=[] texts=['article three', 'article three part 0', 'article three part 1']"))
    props = json.loads(db.exec("SELECT properties FROM {p}graph_nodes WHERE node_id = 'L-3'").fetchone()[0])
    owner = db.exec("SELECT pack_id FROM {p}logical_targets WHERE logical_id = 'L-3'").fetchone()[0]
    out.append(("M4 logical node keeps id and pack, content property removed",
                f"props={sorted(props)} owner={owner}", "props=['pack_id', 'title'] owner=P"))

    out.append(("M5 known_at before migration sees no record (no invented past)",
                str(visible(db, "L-3", t0 - 1, t0 + 10, day(50))), "not_recorded"))
    out.append(("M6 known_at omitted selects the migrated version",
                str(visible(db, "L-3", None, t0 + 10, day(50))), "['ver:L-3']"))

    seq_before = db.exec("SELECT last_seq FROM {p}record_clock").fetchone()[0]
    out.append(("M7 rerun of the same item writes nothing",
                f"{migrate(db, item_a, t0 + 5)} seq_same={db.exec('SELECT last_seq FROM {p}record_clock').fetchone()[0] == seq_before}",
                "unchanged seq_same=True"))

    try:
        migrate(db, item_b, t0 + 20)
        res = "finished"
    except NotPreservedError as exc:
        res = f"refused {exc}"
    b_left = [sid for sid in b + ["L-4#stray"]
              if db.exec("SELECT 1 FROM {p}doc_sources WHERE source_id = ?", (sid,)).fetchone()]
    out.append(("M8 finalize guard refuses to delete a legacy row whose text no revision holds",
                f"{res} legacy_left={len(b_left)}", "refused L-4#stray legacy_left=3"))

    c_rows = db.exec("SELECT COUNT(*) FROM {p}doc_sources WHERE json_extract(metadata, '$.node_id') = 'L-9'").fetchone()[0]
    out.append(("M9 a target without evidence is not migrated and keeps its rows",
                f"{migrate(db, item_c, t0 + 30)} target="
                f"{db.exec('SELECT COUNT(*) FROM {p}logical_targets WHERE logical_id = ?', ('L-9',)).fetchone()[0]}"
                f" rows={c_rows}",
                "not_migrated target=0 rows=2"))

    out.append(("M10 explicit unknown boundaries are recorded as unknown, not as a date",
                f"{migrate(db, item_d, t0 + 40)} "
                f"{db.exec('SELECT valid_from_kind, valid_from_us, core_from_us FROM {p}version_states WHERE version_id = ?', ('ver:L-7',)).fetchone()}",
                "recorded ('unknown', None, None)"))
    conn.close()
    return out


# -- backup and restore (design section 8) ---------------------------------------

def grid(db: Db, lid: str, knowns: list, now_us: int, valids: list[int]) -> list:
    return [(k, v, visible(db, lid, k, now_us, v)) for k in knowns for v in valids]


def refs(db: Db) -> list:
    return db.exec("SELECT v.version_id, s.content_id, s.recorded_from_seq, s.recorded_to_seq "
                   "FROM {p}versions v JOIN {p}version_states s ON s.version_id = v.version_id "
                   "ORDER BY 1, 3").fetchall()


def resolve_with_epoch(db: Db, epoch: str, seq: int):
    current = db.exec("SELECT epoch FROM {p}record_clock").fetchone()[0]
    return "epoch_changed" if epoch != current else seq


def run_restore_cases(work: str) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    path = os.path.join(work, "live.db")
    conn, db = open_sqlite(path)
    t1, t2, t3, restore_at = day(200), day(210), day(220), day(230)
    # E-03: t1 records A [01-01, 07-01) and B [07-01, inf). t2 corrects both to 08-01.
    db.begin()
    s1 = db.alloc()
    db.target("L-3", PACK, s1)
    ca = db.version("ver:A", "L-3", PACK, s1, text="A")
    cb = db.version("ver:B", "L-3", PACK, s1, source="src-X", text="B")
    db.exec("UPDATE {p}versions SET version_key = 'B' WHERE version_id = 'ver:B'")
    db.state("ver:A", ca, s1, "value", day(0), "value", day(181))
    db.state("ver:B", cb, s1, "value", day(181), "unbounded", None)
    db.stamp(t1)
    db.commit()
    db.begin()
    s2 = db.alloc()
    db.close("ver:A", s2)
    db.close("ver:B", s2)
    db.state("ver:A", ca, s2, "value", day(0), "value", day(212))
    db.state("ver:B", cb, s2, "value", day(212), "unbounded", None)
    db.stamp(t2)
    db.commit()
    epoch_before = db.exec("SELECT epoch FROM {p}record_clock").fetchone()[0]

    knowns = [t1 - 1, t1, t1 + 1, t2 - 1, t2, t2 + 1]
    valids = [day(0), day(180), day(181), day(195), day(211), day(212), day(300)]
    grid_before = grid(db, "L-3", knowns, t2 + 2, valids)
    refs_before = refs(db)

    backup_path = os.path.join(work, "backup.db")
    dst = sqlite3.connect(backup_path)
    conn.backup(dst)
    dst.close()

    # A write after the backup. The restore loses it.
    db.begin()
    s3 = db.alloc()
    db.close("ver:B", s3)
    db.stamp(t3)
    db.commit()
    lost_view = visible(db, "L-3", t3 + 1, t3 + 2, day(300))
    conn.close()

    restored = os.path.join(work, "restored.db")
    shutil.copyfile(backup_path, restored)
    rconn = sqlite3.connect(restored, isolation_level=None)
    rconn.execute("PRAGMA foreign_keys=ON")
    rdb = Db("sqlite", m807._AutoCommit(rconn))
    rdb.exec("UPDATE {p}record_clock SET epoch = ? WHERE id = 1", ("restored-" + os.urandom(4).hex(),))
    epoch_after = rdb.exec("SELECT epoch FROM {p}record_clock").fetchone()[0]

    out.append(("R1 point grid for known_at up to the backup is identical after restore",
                str(grid(rdb, "L-3", knowns, restore_at, valids) == grid_before), "True"))
    out.append(("R2 version refs (version, content, seq range) are identical", str(refs(rdb) == refs_before), "True"))
    out.append(("R3 restore rotates the epoch", str(epoch_after != epoch_before), "True"))
    out.append(("R4 old-epoch seq bound is refused after restore",
                str(resolve_with_epoch(rdb, epoch_before, s3)), "epoch_changed"))
    out.append(("R5 time-only known_at after the backup differs (reason for the epoch)",
                f"before_restore={lost_view} after_restore={visible(rdb, 'L-3', t3 + 1, restore_at, day(300))}",
                "before_restore=not_recorded after_restore=['ver:B']"))
    rdb.begin()
    s4 = rdb.alloc()
    rdb.exec("UPDATE {p}versions SET version_key = version_key WHERE 0")
    rec = rdb.stamp(restore_at)
    rdb.commit()
    out.append(("R6 first write after restore takes the next seq and a later time",
                f"seq={s4 == s2 + 1} time_after_backup={rec > t2}", "seq=True time_after_backup=True"))
    rconn.close()
    return out


# -- reserved prefix count and install gate (design section 5) -----------------

COUNT_ROWS = ("SELECT COUNT(*) FROM {p}graph_nodes WHERE substr(node_id, 1, 4) = 'ver:' "
              "OR substr(node_id, 1, 5) = 'vrev:' OR substr(node_id, 1, 4) = 'evt:'")
COUNT_META = ("SELECT COUNT(*) FROM {p}doc_sources WHERE substr(json_extract(metadata, '$.node_id'), 1, 4) = 'ver:' "
              "OR substr(json_extract(metadata, '$.node_id'), 1, 5) = 'vrev:'")


def install(conn: sqlite3.Connection) -> str:
    """Count reserved row ids and create the version schema in one write transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute(COUNT_ROWS.replace("{p}", "")).fetchone()[0]:
            conn.execute("ROLLBACK")
            return "refused_reserved_rows"
        conn.execute("CREATE TABLE record_clock (id INTEGER PRIMARY KEY, epoch TEXT NOT NULL)")
        conn.execute("INSERT INTO record_clock VALUES (1, 'e1')")
        conn.execute("COMMIT")
        return "installed"
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def run_prefix_cases(work: str) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    conn = sqlite3.connect(os.path.join(work, "prefix.db"), isolation_level=None)
    conn.execute("CREATE TABLE graph_nodes (node_id TEXT PRIMARY KEY, properties TEXT NOT NULL)")
    conn.execute("CREATE TABLE doc_sources (source_id TEXT PRIMARY KEY, text TEXT NOT NULL, metadata TEXT NOT NULL)")
    conn.execute("INSERT INTO graph_nodes VALUES ('vrev:legacy', '{}'), ('plain', '{}'), ('version:x', '{}')")
    conn.execute("INSERT INTO doc_sources VALUES ('c1', 't', ?), ('c2', 't', ?), ('c3', 't', ?)",
                 (json.dumps({"node_id": "ver:abc"}), json.dumps({"node_id": "vrevx"}), json.dumps({})))
    rows = conn.execute(COUNT_ROWS.replace("{p}", "")).fetchone()[0]
    meta = conn.execute(COUNT_META.replace("{p}", "")).fetchone()[0]
    out.append(("P1 reserved row ids and metadata node_id values are counted apart",
                f"rows={rows} meta={meta}", "rows=1 meta=1"))
    out.append(("P2 install refused while a reserved row id exists", install(conn), "refused_reserved_rows"))
    present = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'record_clock'").fetchone()[0]
    out.append(("P3 refused install leaves no version table", str(present), "0"))
    conn.execute("DELETE FROM graph_nodes WHERE node_id = 'vrev:legacy'")
    out.append(("P4 install proceeds with zero reserved row ids (metadata count reported only)",
                install(conn), "installed"))
    conn.close()
    return out


# -- PostgreSQL install gate and old fork entry (design sections 5 and 7) -------

def pg_cases(url: str) -> list[tuple[str, str, str]]:
    import psycopg2

    sys.path.insert(0, os.path.dirname(_HERE))
    from opencrab.pack.fork_remap import new_salt, remap_id

    out: list[tuple[str, str, str]] = []
    schema = f"probe811_{os.getpid()}_{os.urandom(4).hex()}"
    a = psycopg2.connect(url)
    b = psycopg2.connect(url)
    created = False
    try:
        with a.cursor() as cur:
            cur.execute("SELECT version()")
            print("pg", cur.fetchone()[0].split(",")[0])
            cur.execute(f"CREATE SCHEMA {schema}")
            created = True
            cur.execute(f"CREATE TABLE {schema}.graph_nodes (node_id TEXT PRIMARY KEY)")
            cur.execute(f"CREATE TABLE {schema}.packs (pack_id TEXT PRIMARY KEY)")
            cur.execute(f"INSERT INTO {schema}.packs VALUES ('p1'), ('p2'), ('p3')")
        a.commit()

        # Install transaction: lock, count, create tables and the reserved-id trigger.
        with a.cursor() as cur:
            cur.execute(f"LOCK TABLE {schema}.graph_nodes IN SHARE ROW EXCLUSIVE MODE")
            cur.execute(f"SELECT COUNT(*) FROM {schema}.graph_nodes WHERE node_id LIKE 'vrev:%' "
                        "OR node_id LIKE 'ver:%' OR node_id LIKE 'evt:%'")
            reserved = cur.fetchone()[0]
        with b.cursor() as cur:
            cur.execute("SET lock_timeout = '500ms'")
            try:
                cur.execute(f"INSERT INTO {schema}.graph_nodes VALUES ('vrev:sneak')")
                waited = "inserted"
            except psycopg2.errors.LockNotAvailable:
                waited = "waited"
        b.rollback()
        with a.cursor() as cur:
            cur.execute(f"CREATE TABLE {schema}.record_clock (id INT PRIMARY KEY, epoch TEXT NOT NULL, "
                        "last_seq BIGINT NOT NULL)")
            cur.execute(f"CREATE TABLE {schema}.record_tx (seq BIGINT PRIMARY KEY)")
            cur.execute(f"INSERT INTO {schema}.record_clock VALUES (1, 'e1', 0)")
            cur.execute(f"INSERT INTO {schema}.record_tx VALUES (0)")
            cur.execute(
                f"CREATE FUNCTION {schema}.fn_reserved() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                "IF (NEW.node_id LIKE 'vrev:%' OR NEW.node_id LIKE 'ver:%' OR NEW.node_id LIKE 'evt:%') "
                f"AND (SELECT last_seq FROM {schema}.record_clock WHERE id = 1) <= "
                f"(SELECT MAX(seq) FROM {schema}.record_tx) THEN RAISE EXCEPTION 'reserved_id'; END IF; "
                "RETURN NEW; END $$")
            cur.execute(f"CREATE TRIGGER trg_reserved BEFORE INSERT ON {schema}.graph_nodes "
                        f"FOR EACH ROW EXECUTE FUNCTION {schema}.fn_reserved()")
            cur.execute(f"CREATE SEQUENCE {schema}.pack_incarnation_seq")
            cur.execute(f"ALTER TABLE {schema}.packs ADD COLUMN incarnation BIGINT NOT NULL "
                        f"DEFAULT nextval('{schema}.pack_incarnation_seq')")
        a.commit()
        out.append(("G1 a legacy reserved insert waits while install counts and creates",
                    f"reserved_at_count={reserved} legacy={waited}", "reserved_at_count=0 legacy=waited"))

        def try_insert(node_id: str) -> str:
            with b.cursor() as cur:
                try:
                    cur.execute(f"INSERT INTO {schema}.graph_nodes VALUES (%s)", (node_id,))
                    b.commit()
                    return "accepted"
                except psycopg2.errors.RaiseException:
                    b.rollback()
                    return "rejected"

        out.append(("G2 after install a legacy reserved insert is rejected", try_insert("vrev:sneak"), "rejected"))
        salt = new_salt()
        out.append(("G3 old fork copy of a revision id keeps the prefix and is rejected",
                    try_insert(remap_id("vrev:" + "0" * 32, salt)), "rejected"))
        out.append(("G4 old fork copy of an event target id is rejected",
                    try_insert(remap_id("evt:" + "1" * 32, salt)), "rejected"))
        out.append(("G5 old fork copy of an ordinary id is accepted", try_insert(remap_id("L-3", salt)), "accepted"))
        with b.cursor() as cur:
            cur.execute(f"INSERT INTO {schema}.packs (pack_id) VALUES ('p4')")
            cur.execute(f"SELECT COUNT(DISTINCT incarnation), COUNT(*) FROM {schema}.packs")
            distinct, total = cur.fetchone()
        b.commit()
        out.append(("G6 existing and old-style inserted packs get distinct incarnations",
                    f"distinct={distinct} total={total}", "distinct=4 total=4"))
    finally:
        a.rollback()
        b.rollback()
        b.close()
        if created:
            with a.cursor() as cur:
                cur.execute(f"DROP SCHEMA {schema} CASCADE")
            a.commit()
        with a.cursor() as cur:
            cur.execute("SELECT count(*) FROM information_schema.schemata WHERE schema_name = %s", (schema,))
            print("pg schema left after drop:", cur.fetchone()[0])
        a.close()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sqlite-dir", required=True, help="existing parent directory for a new temporary directory")
    ap.add_argument("--pg-url", help="PostgreSQL test database URL")
    args = ap.parse_args()
    if not os.path.isdir(args.sqlite_dir):
        print("--sqlite-dir must be an existing directory", file=sys.stderr)
        return 2
    work = tempfile.mkdtemp(prefix="probe811-", dir=args.sqlite_dir)
    bad = 0
    try:
        print("sqlite", sqlite3.sqlite_version)
        bad += report("migrate", run_migration_cases(work))
        bad += report("restore", run_restore_cases(work))
        bad += report("prefix", run_prefix_cases(work))
    finally:
        shutil.rmtree(work)
    if args.pg_url:
        bad += report("pg", pg_cases(args.pg_url))
    print("mismatches:", bad)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
