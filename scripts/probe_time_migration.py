"""Synthetic probe for the issue 811 migration design (docs/issue-811-time-migration.md).

The probe reuses the stand-in schema of scripts/probe_version_storage_model.py
(issue 807). It makes a new temporary directory under --sqlite-dir and works
only there. With --pg-url it also makes new PostgreSQL schemas in a test
database and drops them at the end. The PostgreSQL part also opens the real
graph store class of this repository on its own probe schema. The probe does
not open the product data stores and does not read or write live data.

Each case compares its result with an expected value and prints "ok" or
"MISMATCH". Cases marked "control" show the defect of the rejected design or
the reason for a rule. The exit code is 1 when a case does not match.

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
PACK = "P"
KEEP_PROPS = ("pack_id", "title")
# Stand-ins for the pack registry columns that decide the read scope (issue 809 5.4) and for
# the protected source integrity rows (issue 807 8.1). The issue 807 stand-in has neither.
EXTRA_DDL = (
    "CREATE TABLE IF NOT EXISTS {p}packs (pack_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, "
    "visibility TEXT NOT NULL, status TEXT NOT NULL, incarnation INTEGER NOT NULL, member_gen INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS {p}doc_source_integrity (source_id TEXT PRIMARY KEY, digest TEXT NOT NULL)",
)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SqliteBackend:
    """Stand-in stores in SQLite files. vec_rows stands in for the vec0 table."""

    name = "sqlite"

    def __init__(self, work: str) -> None:
        self.work = work
        self.conns: dict[str, sqlite3.Connection] = {}

    def _wrap(self, conn: sqlite3.Connection) -> Db:
        db = Db("sqlite", m807._AutoCommit(conn))
        db.vt = "vec_rows"
        db.jx = lambda col, key: f"json_extract({col}, '$.{key}')"
        return db

    def open(self, name: str) -> Db:
        conn = m807._sqlite(os.path.join(self.work, name + ".db"))
        conn.execute("CREATE TABLE IF NOT EXISTS vec_rows (node_id TEXT PRIMARY KEY, document TEXT NOT NULL, "
                     "metadata TEXT NOT NULL)")
        for stmt in EXTRA_DDL:
            conn.execute(stmt.replace("{p}", ""))
        self.conns[name] = conn
        return self._wrap(conn)

    def copy(self, src: str, dst: str) -> Db:
        """A one-point copy (SQLite backup API), like the backup tool."""
        path = os.path.join(self.work, dst + ".db")
        out = sqlite3.connect(path)
        self.conns[src].backup(out)
        out.close()
        conn = sqlite3.connect(path, isolation_level=None)
        conn.execute("PRAGMA foreign_keys=ON")
        self.conns[dst] = conn
        return self._wrap(conn)

    def close(self) -> None:
        for conn in self.conns.values():
            conn.close()


class PgBackend:
    """Stand-in stores in PostgreSQL schemas of a test database. Each name is a new schema."""

    name = "pg"

    def __init__(self, url: str) -> None:
        from opencrab.stores._pg_url import connect_psycopg2  # #713: no DSN in errors

        self.conn = connect_psycopg2(url)
        self.tag = f"{os.getpid()}_{os.urandom(4).hex()}"
        self.schemas: list[str] = []

    def _wrap(self, schema: str) -> Db:
        db = Db("pg", self.conn, schema + ".")
        db.vt = schema + ".vectors"
        db.jx = lambda col, key: f"({col}->>'{key}')"
        return db

    def _schema(self, name: str) -> str:
        schema = f"probe811{name}_{self.tag}"
        with self.conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {schema}")
        self.schemas.append(schema)
        return schema

    def open(self, name: str) -> Db:
        schema = self._schema(name)
        with self.conn.cursor() as cur:
            for stmt in m807.ddl("pg", schema + "."):
                cur.execute(stmt)
            for stmt in EXTRA_DDL:
                cur.execute(stmt.replace("{p}", schema + "."))
        self.conn.commit()
        return self._wrap(schema)

    def copy(self, src: str, dst: str) -> Db:
        """A one-snapshot table copy that stands in for pg_dump and pg_restore into an empty database."""
        source = f"probe811{src}_{self.tag}"
        schema = self._schema(dst)
        with self.conn.cursor() as cur:
            cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = %s", (source,))
            for (table,) in cur.fetchall():
                cur.execute(f"CREATE TABLE {schema}.{table} AS TABLE {source}.{table}")
        self.conn.commit()
        return self._wrap(schema)

    def close(self) -> None:
        self.conn.rollback()
        with self.conn.cursor() as cur:
            for schema in self.schemas:
                cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        self.conn.commit()
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM information_schema.schemata WHERE schema_name LIKE 'probe811%%' "
                        "AND schema_name LIKE %s", ("%" + self.tag,))
            print("pg stand-in schemas left after drop:", cur.fetchone()[0])
        self.conn.close()


def w(db: Db, sql: str, args=()) -> None:
    """One committed setup write (PostgreSQL keeps an implicit transaction open otherwise)."""
    db.exec(sql, args)
    db.commit()


# -- legacy data ------------------------------------------------------------------

def legacy_target(db: Db, lid: str, text: str, chunks: int, extra: dict | None = None) -> list[str]:
    """A legacy node with content properties, a body source that shares the node id, chunks and vectors."""
    props = {"pack_id": PACK, "title": "t", "text": text, **(extra or {})}
    db.exec("INSERT INTO {p}graph_nodes VALUES (?, ?)", (lid, db.js(props)))
    ids = [lid] + [f"{lid}#c{i}" for i in range(chunks)]
    bodies = [text] + [f"{text} part {i}" for i in range(chunks)]
    meta = db.js({"pack_id": PACK, "node_id": lid})
    for sid, body in zip(ids, bodies, strict=True):
        db.exec("INSERT INTO {p}doc_sources VALUES (?, ?, ?)", (sid, body, meta))
        db.exec(f"INSERT INTO {db.vt} VALUES (?, ?, ?)", (sid, body, meta))
    db.commit()
    return ids


def revision_texts(item: dict) -> list[str]:
    return [item["text"]] + [f"{item['text']} part {i}" for i in range(item["chunks"])]


def legacy_rows(db: Db, lid: str, v3_rule: bool = False) -> dict:
    """Every legacy content row of one target, with the owner check of design 7.2.

    A row is legacy content of X when pack P owns it. An identity slot of X (the id X or a
    legacy source id of X) that another pack owns, that has no pack, or that another target
    also claims goes to "foreign". The switch then refuses the target. A row of another pack
    that only refers to X in its metadata is not content of X and stays untouched.
    """
    owned = {r[0] for r in db.exec("SELECT source_id FROM {p}content_sources").fetchall()}
    jp, jn = db.jx("metadata", "pack_id"), db.jx("metadata", "node_id")
    srcs, foreign = [], []
    for sid, text, pk, nd in db.exec(f"SELECT source_id, text, {jp}, {jn} FROM {{p}}doc_sources "
                                     f"WHERE source_id = ? OR {jn} = ?", (lid, lid)).fetchall():
        if sid in owned:
            continue
        if sid == lid and nd not in (None, lid):
            foreign.append("shared:" + sid)
        elif pk == PACK:
            srcs.append((sid, text))
        elif pk is None:
            foreign.append("unattributed:" + sid)
        elif sid == lid:
            foreign.append("foreign:" + sid)
    slots = {sid for sid, _ in srcs} | {lid}
    q = ",".join("?" * len(slots))
    vecs = []
    for vid, doc, pk in db.exec(f"SELECT node_id, document, {jp} FROM {db.vt} WHERE node_id IN ({q}) OR {jn} = ?",
                                (*sorted(slots), lid)).fetchall():
        if vid in owned:
            continue
        if pk == PACK and vid not in slots and not v3_rule and claimed_elsewhere(db, vid):
            foreign.append("shared:vec:" + vid)  # v4: the id names a row that is not content of X.
        elif pk == PACK:
            vecs.append((vid, doc))
        elif vid in slots:
            foreign.append(("unattributed:" if pk is None else "foreign:") + "vec:" + vid)
    row = db.exec("SELECT properties FROM {p}graph_nodes WHERE node_id = ?", (lid,)).fetchone()
    props = db._decode(row[0]) if row else {}
    content = {k: v for k, v in sorted(props.items()) if k not in KEEP_PROPS}
    srcs, vecs, foreign = sorted(srcs), sorted(vecs), sorted(foreign)
    digest = sha(json.dumps([srcs, vecs, content, foreign], sort_keys=True))
    return {"sources": srcs, "vectors": vecs, "props": content, "foreign": foreign, "digest": digest}


def claimed_elsewhere(db: Db, vid: str) -> bool:
    """A vector found only through metadata node_id = X whose id is also a source or a node id.

    That source or node is not content of X (it is not in the slots of X), so the vector
    slot is shared with another target or a preserved row.
    """
    return (db.exec("SELECT 1 FROM {p}doc_sources WHERE source_id = ?", (vid,)).fetchone() is not None
            or db.exec("SELECT 1 FROM {p}graph_nodes WHERE node_id = ?", (vid,)).fetchone() is not None)


def v2_vector_ids(db: Db, lid: str) -> list[str]:
    """Rejected v2 rule: every vector whose id is X or whose metadata node_id is X, any pack."""
    return sorted(r[0] for r in db.exec(f"SELECT node_id FROM {db.vt} WHERE node_id = ? OR "
                                        f"{db.jx('metadata', 'node_id')} = ?", (lid, lid)).fetchall())


def registered_texts(db: Db, lid: str) -> set[str]:
    return {r[0] for r in db.exec(
        "SELECT cs.text_digest FROM {p}content_sources cs JOIN {p}content_revisions r ON r.content_id = cs.content_id "
        "JOIN {p}versions v ON v.version_id = r.version_id WHERE v.logical_id = ?", (lid,)).fetchall()}


def lost_texts(legacy: dict, keep: set[str]) -> list[str]:
    lost = [sid for sid, text in legacy["sources"] if sha(text) not in keep]
    lost += [f"vec:{vid}" for vid, doc in legacy["vectors"] if sha(doc) not in keep]
    lost += [f"prop:{k}" for k, v in legacy["props"].items() if sha(str(v)) not in keep]
    return sorted(lost)


# -- plan and switch (design 7.3 and 7.4) -----------------------------------------------

def classify(item: dict) -> str:
    time = item.get("time")
    if time is None:
        return "not_migrated"
    if time.get("never"):  # Repealed before it took effect (T-24, E-05): needs end evidence.
        return "record_with_evidence" if time.get("end_evidence") else "not_migrated"
    if time["from"][0] == "unknown" and time["to"][0] == "unknown":
        return "record_unknown"
    return "record_with_evidence"


WRITES = ("recorded", "corrected", "unchanged")


def current_state(db: Db, lid: str):
    """(recorded_from_seq, revision texts in ordinal order, time tuple) of the current state, or None."""
    row = db.exec("SELECT recorded_from_seq, content_id, valid_from_kind, valid_from_us, valid_to_kind, valid_to_us, "
                  "never_effective FROM {p}version_states WHERE version_id = ? AND recorded_to_seq IS NULL",
                  ("ver:" + lid,)).fetchone()
    if row is None:
        return None
    texts = [r[0] for r in db.exec("SELECT d.text FROM {p}content_sources cs JOIN {p}doc_sources d "
                                   "ON d.source_id = cs.source_id WHERE cs.content_id = ? ORDER BY cs.ordinal",
                                   (row[1],)).fetchall()]
    return row[0], texts, (*row[2:6], bool(row[6]))


def item_time(item: dict) -> tuple:
    (fk, f), (tk, t) = item["time"]["from"], item["time"]["to"]
    return fk, f, tk, t, bool(item["time"].get("never"))


def dry_run(db: Db, item: dict, expected, v3_rule: bool = False) -> str:
    """Stand-in for the dry_run of the version write (issue 808 8.2 and 8.3), keyed by version key.

    expected is None, "absent" or the recorded_from_seq of the current state. The stand-in has
    one epoch, so the epoch part of expected is left out. The content compare covers the body
    and every chunk, like content_digest (issue 807 3.1). v3_rule shows the v3 stand-in that
    compared the body only.
    """
    lid = item["logical_id"]
    if db.exec("SELECT 1 FROM {p}versions WHERE version_id = ?", ("ver:" + lid,)).fetchone() is None:
        return "recorded" if expected in (None, "absent") else "version_state_conflict"
    cur = current_state(db, lid)
    if cur is None:
        return "version_state_conflict"
    same_content = cur[1][:1] == [item["text"]] if v3_rule else cur[1] == revision_texts(item)
    if same_content and cur[2] == item_time(item):
        return "unchanged"
    if expected is None:
        return "version_precondition_required"
    return "corrected" if expected == cur[0] else "version_state_conflict"


def plan(db: Db, item: dict, input_chunk_ids: set[str], expected=None) -> dict:
    """Read-only plan of one target. Writes nothing.

    Text counts as kept only when the batch commits it: the revision of the state that is
    current after the batch (design 7.3). A refused batch keeps nothing.
    """
    cls = classify(item)
    legacy = legacy_rows(db, item["logical_id"])
    base = {"class": cls, "expected": expected, "owner": legacy["foreign"], "digest": legacy["digest"]}
    if cls == "not_migrated":
        return {**base, "result": None, "not_preserved": [], "reused": []}
    result = dry_run(db, item, expected)
    keep = {sha(t) for t in revision_texts(item)} if result in WRITES else set()
    reused = sorted({sid for sid, _ in legacy["sources"]} & input_chunk_ids)
    return {**base, "result": result, "not_preserved": lost_texts(legacy, keep), "reused": reused}


def add_revision(db: Db, vid: str, seq: int, item: dict) -> str:
    """Content correction stand-in: a new revision of an existing version at seq."""
    cid = f"vc:{vid}@{seq}"
    db.exec("INSERT INTO {p}graph_nodes VALUES (?, ?)", (cid, db.js({"pack_id": PACK, "title": "t"})))
    rows = [(cid if i == 0 else f"{cid}#{i}", body) for i, body in enumerate(revision_texts(item))]
    for sid, body in rows:
        if db.dialect == "pg":
            db.exec("INSERT INTO {p}vectors VALUES (?, ?, ?)", (sid, body, db.js({"pack_id": PACK})))
        db.exec("INSERT INTO {p}doc_sources VALUES (?, ?, ?)", (sid, body, db.js({"pack_id": PACK})))
    db.exec("INSERT INTO {p}content_revisions VALUES (?, ?, ?, ?, ?)",
            (cid, vid, sha("content " + item["text"]), sha(item["text"]), seq))
    for i, (sid, body) in enumerate(rows):
        db.exec("INSERT INTO {p}content_sources VALUES (?, ?, ?, ?, ?)",
                (cid, i, "body" if i == 0 else "chunk", sid, sha(body)))
    return cid


class InjectedFailureError(Exception):
    """A failure injected inside the switch transaction."""


def switch(db: Db, item: dict, planned: dict, now_us: int, fail_before_commit: bool = False) -> str:
    """One target in one transaction: version, vector copy, legacy retire and node reduction (design 7.4)."""
    lid, vid = item["logical_id"], "ver:" + item["logical_id"]
    db.begin()
    try:
        legacy = legacy_rows(db, lid)
        if legacy["foreign"]:
            db.rollback()
            return "legacy_owner_mismatch"
        result = dry_run(db, item, planned["expected"])
        if result not in WRITES:
            db.rollback()
            return result
        if not legacy["sources"] and not legacy["vectors"] and not legacy["props"] and result == "unchanged":
            db.rollback()  # A retry of a finished switch: nothing to write and no seq used.
            return "unchanged"
        if legacy["digest"] != planned["digest"]:
            db.rollback()
            return "legacy_changed"
        if planned["reused"]:
            db.rollback()
            return "legacy_id_reused"
        if lost_texts(legacy, {sha(t) for t in revision_texts(item)}):
            db.rollback()
            return "legacy_text_not_preserved"
        out = "retired"  # Only ordinary rows change: no record marker and no seq.
        if result in ("recorded", "corrected"):
            seq = db.alloc()
            if result == "recorded":
                if db.exec("SELECT 1 FROM {p}logical_targets WHERE logical_id = ?", (lid,)).fetchone() is None:
                    db.target(lid, PACK, seq)
                cid = db.version(vid, lid, PACK, seq, text=item["text"], chunks=item["chunks"])
            else:
                cid = add_revision(db, vid, seq, item)
                db.close(vid, seq)
            fk, f, tk, t, never = item_time(item)
            if never:  # Issue 807 check: no valid boundary kinds and end_kind never_effective.
                db.state(vid, cid, seq, None, None, None, None, end_kind="never_effective", never=1)
            else:
                db.state(vid, cid, seq, fk, f, tk, t)
            if never:  # The end evidence points at the body source of the revision.
                db.evidence(vid, seq, cid, purpose="end")
            by_doc = {doc for _, doc in legacy["vectors"]}
            if db.dialect == "sqlite":  # The PostgreSQL stand-in writes revision vectors with the revision.
                for sid, body in db.exec("SELECT d.source_id, d.text FROM {p}content_sources cs JOIN {p}doc_sources d "
                                         "ON d.source_id = cs.source_id WHERE cs.content_id = ?", (cid,)).fetchall():
                    if body in by_doc:  # Same document bytes: copy the vector, no new embedding.
                        db.exec(f"INSERT INTO {db.vt} VALUES (?, ?, ?)", (sid, body, db.js({"pack_id": PACK})))
            db.stamp(now_us)
            out = result
        for sid, _ in legacy["sources"]:
            db.exec(f"DELETE FROM {{p}}doc_sources WHERE source_id = ? AND {db.jx('metadata', 'pack_id')} = ?",
                    (sid, PACK))
        for vid_, _ in legacy["vectors"]:
            db.exec(f"DELETE FROM {db.vt} WHERE node_id = ? AND {db.jx('metadata', 'pack_id')} = ?", (vid_, PACK))
        db.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = ?",
                (db.js({"pack_id": PACK, "title": "t"}), lid))
        if fail_before_commit:
            raise InjectedFailureError("inside the switch transaction")
        db.commit()
        return out
    except BaseException:
        db.rollback()
        raise


def old_order(db: Db, item: dict, now_us: int) -> str:
    """Rejected v1 order: node step commits first, then the version step fails."""
    db.begin()
    db.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = ?",
            (db.js({"pack_id": PACK, "title": "t"}), item["logical_id"]))
    db.commit()
    return "version step failed"


def ordinary_hits(db: Db, text: str) -> int:
    """Search stand-in over rows that are not version owned: sources, vectors, node properties."""
    owned = {r[0] for r in db.exec("SELECT source_id FROM {p}content_sources").fetchall()}
    n = sum(1 for sid, t in db.exec("SELECT source_id, text FROM {p}doc_sources").fetchall() if t == text and sid not in owned)
    n += sum(1 for v, d in db.exec(f"SELECT node_id, document FROM {db.vt}").fetchall() if d == text and v not in owned)
    revs = {r[0] for r in db.exec("SELECT content_id FROM {p}content_revisions").fetchall()}
    for nid, props in db.exec("SELECT node_id, properties FROM {p}graph_nodes").fetchall():
        if nid not in revs and text in db._decode(props).values():
            n += 1
    return n


def revision_hits(db: Db, text: str) -> int:
    return db.exec("SELECT COUNT(*) FROM {p}content_sources cs JOIN {p}doc_sources d ON d.source_id = cs.source_id "
                   "WHERE d.text = ?", (text,)).fetchone()[0]


def last_seq(db: Db) -> int:
    value = db.exec("SELECT last_seq FROM {p}record_clock WHERE id = 1").fetchone()[0]
    db.commit()
    return value


def count_vec(db: Db, vid: str) -> int:
    return db.exec(f"SELECT COUNT(*) FROM {db.vt} WHERE node_id = ?", (vid,)).fetchone()[0]


def pin_zero(live_chunk_ids: set[str], input_chunk_ids: set[str]) -> str:
    """Safety pin 0 of incremental_finalize: no input chunks while live chunks exist."""
    return "pin0_stop" if (not input_chunk_ids and live_chunk_ids) else "pass"


def live_ordinary_chunks(db: Db) -> set[str]:
    owned = {r[0] for r in db.exec("SELECT source_id FROM {p}content_sources").fetchall()}
    return {r[0] for r in db.exec(f"SELECT source_id FROM {{p}}doc_sources WHERE {db.jx('metadata', 'pack_id')} = ?",
                                  (PACK,)).fetchall()} - owned


def classify_at(db: Db, lid: str, b, valid_us: int, v2_rule: bool = False):
    """Result at bound b: certain hits and indeterminate candidates, or not_recorded.

    A candidate is (version_id, content_id, recorded_from_seq): the state key. A version with
    an unknown boundary is indeterminate only when the definite boundary on the other side
    does not already exclude the value (issue 806 T-18, issue 809 6.1). v2_rule shows the
    rejected v2 reading that made every unknown boundary indeterminate.
    """
    if isinstance(b, str):
        return b
    rows = db.exec(
        "SELECT s.version_id, s.never_effective, s.core_from_us, s.core_to_us, s.content_id, s.recorded_from_seq, "
        "s.valid_from_kind, s.valid_from_us, s.valid_to_kind, s.valid_to_us FROM {p}versions v "
        "JOIN {p}version_states s ON s.version_id = v.version_id WHERE v.logical_id = ? AND s.recorded_from_seq <= ? "
        "AND (s.recorded_to_seq IS NULL OR s.recorded_to_seq > ?) ORDER BY s.version_id", (lid, b, b)).fetchall()
    if not rows:
        return "not_recorded"

    def excluded(r) -> bool:
        return not v2_rule and ((r[6] == "value" and valid_us < r[7]) or (r[8] == "value" and valid_us >= r[9]))

    hits = [(r[0], r[4], r[5]) for r in rows if not r[1] and r[2] is not None and r[2] <= valid_us < r[3]]
    indet = [(r[0], r[4], r[5]) for r in rows if not r[1] and r[2] is None and not excluded(r)]
    if hits:
        return ("hit", hits, indet)
    return ("indeterminate", [], indet) if indet else ("none", [], [])


def version_search(db: Db, term: str, b: int, valid_us: int) -> list[str]:
    """Search stand-in over revisions (issue 810 5.2): the state at bound b must accept valid_us.
    A never_effective state is never a candidate."""
    return sorted({r[0] for r in db.exec(
        "SELECT s.content_id FROM {p}version_states s JOIN {p}content_sources cs ON cs.content_id = s.content_id "
        "JOIN {p}doc_sources d ON d.source_id = cs.source_id WHERE s.recorded_from_seq <= ? "
        "AND (s.recorded_to_seq IS NULL OR s.recorded_to_seq > ?) AND s.never_effective = 0 "
        "AND s.core_from_us <= ? AND s.core_to_us > ? AND d.text = ?", (b, b, valid_us, valid_us, term)).fetchall()})


def preserve_check(db: Db, targets: set[str], build: dict[str, str]) -> dict:
    """Design 7.1: every live ordinary row of the pack that is not a migration target must come
    back from the build with the same bytes. build maps ordinary source ids to their text."""
    owned = {r[0] for r in db.exec("SELECT source_id FROM {p}content_sources").fetchall()}
    jp, jn = db.jx("metadata", "pack_id"), db.jx("metadata", "node_id")
    missing, changed = [], []
    for sid, text, nd in db.exec(f"SELECT source_id, text, {jn} FROM {{p}}doc_sources WHERE {jp} = ? "
                                 "ORDER BY source_id", (PACK,)).fetchall():
        if sid in owned or sid in targets or nd in targets:
            continue
        if sid not in build:
            missing.append(sid)
        elif build[sid] != text:
            changed.append(sid)
    return {"preserved_row_missing": missing, "preserved_row_changed": changed}


def run_migration_cases(be) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    db = be.open("migrate")
    t0 = day(100)
    ev = {"from": ("value", day(0)), "to": ("unbounded", None)}
    a = {"logical_id": "L-3", "text": "article three", "chunks": 2, "time": ev}
    b = {"logical_id": "L-4", "text": "article four", "chunks": 1, "time": ev}
    c = {"logical_id": "L-9", "text": "article nine", "chunks": 1, "time": None}
    d = {"logical_id": "L-7", "text": "article seven", "chunks": 1,
         "time": {"from": ("unknown", None), "to": ("unknown", None)}}
    n = {"logical_id": "L-8", "text": "article eight", "chunks": 0, "time": ev}
    legacy_target(db, "L-3", "article three", 2)
    legacy_target(db, "L-4", "article four", 1)
    legacy_target(db, "L-9", "article nine", 1)
    legacy_target(db, "L-7", "article seven", 1)
    legacy_target(db, "L-8", "article eight", 0, extra={"note": "text only in a node property"})
    w(db, "INSERT INTO {p}doc_sources VALUES (?, ?, ?)",
      ("L-4#stray", "text that no revision holds", db.js({"pack_id": PACK, "node_id": "L-4"})))
    w(db, f"INSERT INTO {db.vt} VALUES (?, ?, ?)", ("Q-ref", "other pack note", db.js({"pack_id": "Q", "node_id": "L-3"})))
    all_chunks_in_input: set[str] = {"L-9", "L-9#c0"}  # Only the not-migrated target keeps ordinary chunks.

    snap = db.exec("SELECT COUNT(*) FROM {p}doc_sources").fetchone()[0]
    plans = {i["logical_id"]: plan(db, i, all_chunks_in_input) for i in (a, b, c, d, n)}
    out.append(("M0 plan classes", str([plans[k]["class"] for k in ("L-3", "L-4", "L-9", "L-7")]),
                "['record_with_evidence', 'record_with_evidence', 'not_migrated', 'record_unknown']"))
    out.append(("M1 plan lists text no revision holds, node property text included, and writes nothing",
                f"{plans['L-4']['not_preserved']} {plans['L-8']['not_preserved']} "
                f"same={db.exec('SELECT COUNT(*) FROM {p}doc_sources').fetchone()[0] == snap}",
                "['L-4#stray'] ['prop:note'] same=True"))

    # Blocker 2 control: the v1 order commits the node step before the version step.
    ctl = be.open("control")
    legacy_target(ctl, "L-3", "article three", 0)
    old_order(ctl, a, t0)
    props = ctl._decode(ctl.exec("SELECT properties FROM {p}graph_nodes WHERE node_id = 'L-3'").fetchone()[0])
    out.append(("M2 control: v1 node step before a failed version step loses the property text",
                f"text_in_node={'text' in props} versions={ctl.exec('SELECT COUNT(*) FROM {p}versions').fetchone()[0]}",
                "text_in_node=False versions=0"))
    ctl.commit()

    before = legacy_rows(db, "L-3")
    try:
        switch(db, a, plans["L-3"], t0, fail_before_commit=True)
        res = "finished"
    except InjectedFailureError:
        res = "stopped"
    after = legacy_rows(db, "L-3")
    out.append(("M3 failure inside the switch leaves the target exactly as before (no mixed state)",
                f"{res} same={after == before} versions={db.exec('SELECT COUNT(*) FROM {p}versions').fetchone()[0]} "
                f"ordinary={ordinary_hits(db, 'article three')} revision={revision_hits(db, 'article three')}",
                "stopped same=True versions=0 ordinary=3 revision=0"))

    out.append(("M4 switch records the version and retires the legacy rows in one transaction",
                switch(db, a, plans["L-3"], t0 + 1), "recorded"))
    out.append(("M5 search residue after the switch: ordinary 0, revision 1 for body and each chunk",
                f"ordinary={sum(ordinary_hits(db, t) for t in revision_texts(a))} "
                f"revision={[revision_hits(db, t) for t in revision_texts(a)]}",
                "ordinary=0 revision=[1, 1, 1]"))
    vec_rev = db.exec(f"SELECT COUNT(*) FROM {db.vt} WHERE substr(node_id, 1, 3) = 'vc:'").fetchone()[0]
    props = db._decode(db.exec("SELECT properties FROM {p}graph_nodes WHERE node_id = 'L-3'").fetchone()[0])
    owner = db.exec("SELECT pack_id FROM {p}logical_targets WHERE logical_id = 'L-3'").fetchone()[0]
    shared = db.exec(f"SELECT COUNT(*) FROM {db.vt} WHERE node_id = 'L-3'").fetchone()[0]
    out.append(("M6 logical node keeps id and pack, loses content and its shared body vector; vectors copied",
                f"props={sorted(props)} owner={owner} shared_slot={shared} revision_vectors={vec_rev}",
                "props=['pack_id', 'title'] owner=P shared_slot=0 revision_vectors=3"))
    seq_m4 = last_seq(db)
    out.append(("M7 the same approved plan again after success writes nothing and uses no seq",
                f"{switch(db, a, plans['L-3'], t0 + 2)} seq_same={last_seq(db) == seq_m4}", "unchanged seq_same=True"))
    out.append(("M7b a vector of another pack that refers to X is not content of X: kept (the v2 rule took it)",
                f"kept={db.exec(f'SELECT COUNT(*) FROM {db.vt} WHERE node_id = ?', ('Q-ref',)).fetchone()[0]} "
                f"v2_takes={'Q-ref' in v2_vector_ids(db, 'L-3')}", "kept=1 v2_takes=True"))

    out.append(("M8 known_at before migration: not_recorded; omitted: the migrated version",
                f"{classify_at(db, 'L-3', db.resolve(t0 - 1, t0 + 10), day(50))} "
                f"{classify_at(db, 'L-3', db.resolve(None, t0 + 10), day(50))[0]}",
                "not_recorded hit"))

    # Blocker 1: every chunk of the pack moves to revisions, so the input has no ordinary chunk.
    snapshot_v1 = {"L-4", "L-4#c0", "L-4#stray", "L-7", "L-7#c0", "L-8"}
    out.append(("M9 control: v1 safety pin with the pre-switch live snapshot stops the run",
                pin_zero(snapshot_v1, set()), "pin0_stop"))

    # Blocker 2: plan, then a concurrent body change, then the switch.
    plan_d = plan(db, d, all_chunks_in_input)
    w(db, "UPDATE {p}doc_sources SET text = 'changed after plan' WHERE source_id = 'L-7#c0'")
    out.append(("M10 body changed between plan and switch: refused, nothing written",
                f"{switch(db, d, plan_d, t0 + 3)} versions={db.exec('SELECT COUNT(*) FROM {p}versions').fetchone()[0]}",
                "legacy_changed versions=1"))
    w(db, "UPDATE {p}doc_sources SET text = 'article seven part 0' WHERE source_id = 'L-7#c0'")
    out.append(("M11 text that no revision holds (source or node property): refused, nothing written",
                f"{switch(db, b, plans['L-4'], t0 + 4)} {switch(db, n, plans['L-8'], t0 + 4)} "
                f"versions={db.exec('SELECT COUNT(*) FROM {p}versions').fetchone()[0]}",
                "legacy_text_not_preserved legacy_text_not_preserved versions=1"))
    reuse = plan(db, d, {"L-7#c0"})
    out.append(("M12 new build reuses a legacy row id: refused", switch(db, d, reuse, t0 + 5), "legacy_id_reused"))

    # A target registered before (plain version write), whose legacy rows remain.
    legacy_target(db, "L-5", "article five", 1)
    w(db, "INSERT INTO {p}doc_sources VALUES (?, ?, ?)",
      ("L-5#stray", "five text no revision holds", db.js({"pack_id": PACK, "node_id": "L-5"})))
    db.begin()
    s = db.alloc()
    db.target("L-5", PACK, s)
    run_start = s  # The migration run starts after this plain registration.
    cid = db.version("ver:L-5", "L-5", PACK, s, text="article five", chunks=1)
    db.state("ver:L-5", cid, s, "value", day(0), "unbounded", None)
    db.stamp(t0 + 6)
    db.commit()
    e = {"logical_id": "L-5", "text": "article five", "chunks": 1, "time": ev}
    new_in_run = {r[0] for r in db.exec("SELECT logical_id FROM {p}logical_targets WHERE first_recorded_seq > ?",
                                         (run_start,)).fetchall()}
    v1_checks = "L-5" in new_in_run
    out.append(("M13 control: v1 guard checks only targets new in this run and skips a registered one",
                f"v1_guard_applies={v1_checks}", "v1_guard_applies=False"))
    out.append(("M14 registered target with legacy rows: same check, refused while text would be lost",
                switch(db, e, plan(db, e, all_chunks_in_input), t0 + 7), "legacy_text_not_preserved"))
    w(db, "DELETE FROM {p}doc_sources WHERE source_id = 'L-5#stray'")
    seq_m15 = last_seq(db)
    out.append(("M15 registered target after the stray row is resolved: legacy rows retired, no record marker",
                f"{switch(db, e, plan(db, e, all_chunks_in_input), t0 + 8)} "
                f"ordinary={ordinary_hits(db, 'article five')} seq_same={last_seq(db) == seq_m15}",
                "retired ordinary=0 seq_same=True"))

    out.append(("M16 a target without evidence is not migrated and keeps its rows",
                f"{plans['L-9']['class']} rows={len(legacy_rows(db, 'L-9')['sources'])}", "not_migrated rows=2"))
    out.append(("M17 explicit unknown boundaries: recorded as unknown, query indeterminate",
                f"{switch(db, d, plan(db, d, all_chunks_in_input), t0 + 9)} "
                f"{classify_at(db, 'L-7', db.resolve(None, t0 + 20), day(50))[0]}",
                "recorded indeterminate"))
    w(db, "DELETE FROM {p}doc_sources WHERE source_id = 'L-4#stray'")
    switch(db, b, plan(db, b, all_chunks_in_input), t0 + 10)
    w(db, "UPDATE {p}graph_nodes SET properties = ? WHERE node_id = 'L-8'",
      (db.js({"pack_id": PACK, "title": "t", "text": "article eight"}),))
    switch(db, n, plan(db, n, all_chunks_in_input), t0 + 11)
    out.append(("M18 safety pin with the live set read after the switches passes (every chunk migrated)",
                f"{pin_zero(live_ordinary_chunks(db) - {'L-9', 'L-9#c0'}, set())}", "pass"))

    # Verdict 2 blocker 1: registered current revision A, legacy rows and input B.
    legacy_target(db, "L-10", "ten B", 0)
    db.begin()
    s = db.alloc()
    db.target("L-10", PACK, s)
    cid = db.version("ver:L-10", "L-10", PACK, s, text="ten A", chunks=0)
    db.state("ver:L-10", cid, s, "value", day(0), "unbounded", None)
    db.stamp(t0 + 12)
    db.commit()
    f = {"logical_id": "L-10", "text": "ten B", "chunks": 0, "time": ev}
    v2_keep = {sha(t) for t in revision_texts(f)} | registered_texts(db, "L-10")
    out.append(("M19 control: the v2 plan counts input and registered text as kept and lists no loss",
                f"v2_not_preserved={lost_texts(legacy_rows(db, 'L-10'), v2_keep)}", "v2_not_preserved=[]"))
    p_no = plan(db, f, all_chunks_in_input)
    out.append(("M20 registered A, legacy B, input B without expected: refused by the version judgement",
                f"plan={p_no['result']} switch={switch(db, f, p_no, t0 + 13)} "
                f"rows={len(legacy_rows(db, 'L-10')['sources'])}",
                "plan=version_precondition_required switch=version_precondition_required rows=1"))
    p_ok = plan(db, f, all_chunks_in_input, expected=current_state(db, "L-10")[0])
    db.commit()
    first = switch(db, f, p_ok, t0 + 14)
    seq_first = last_seq(db)
    again = switch(db, f, p_ok, t0 + 15)
    out.append(("M21 with expected: corrected to B and legacy B retired; the same plan again: unchanged, no seq",
                f"{first} ordinary={ordinary_hits(db, 'ten B')} revision={revision_hits(db, 'ten B')} "
                f"retry={again} seq_same={last_seq(db) == seq_first}",
                "corrected ordinary=0 revision=1 retry=unchanged seq_same=True"))

    # Verdict 2 blocker 2: owner of the legacy rows.
    legacy_target(db, "L-11", "eleven", 1)
    w(db, f"UPDATE {db.vt} SET metadata = ? WHERE node_id = 'L-11#c0'", (db.js({"pack_id": PACK}),))
    g = {"logical_id": "L-11", "text": "eleven", "chunks": 1, "time": ev}
    v2_misses = "L-11#c0" not in v2_vector_ids(db, "L-11")
    out.append(("M22 chunk vector with the source id but no node_id metadata: retired (the v2 rule missed it)",
                f"v2_misses={v2_misses} {switch(db, g, plan(db, g, all_chunks_in_input), t0 + 16)} "
                f"left={count_vec(db, 'L-11#c0')}", "v2_misses=True recorded left=0"))
    legacy_target(db, "L-12", "twelve", 1)
    w(db, f"UPDATE {db.vt} SET metadata = ? WHERE node_id = 'L-12#c0'",
      (db.js({"pack_id": "Q", "node_id": "L-12"}),))
    h = {"logical_id": "L-12", "text": "twelve", "chunks": 1, "time": ev}
    p_h = plan(db, h, all_chunks_in_input)
    out.append(("M23 an identity slot of X owned by another pack: refused, nothing written",
                f"owner={p_h['owner']} {switch(db, h, p_h, t0 + 17)} "
                f"rows={len(legacy_rows(db, 'L-12')['sources'])} vec={count_vec(db, 'L-12#c0')}",
                "owner=['foreign:vec:L-12#c0'] legacy_owner_mismatch rows=2 vec=1"))

    # Verdict 2 blocker 7: rows that are not migration targets must come back unchanged.
    targets = {"L-3", "L-4", "L-5", "L-7", "L-8", "L-10", "L-11", "L-12", "L-13"}
    keep9 = {"L-9": "article nine", "L-9#c0": "article nine part 0"}
    miss = preserve_check(db, targets, {"L-9": "article nine"})
    chg = preserve_check(db, targets, {**keep9, "L-9": "article nine changed"})
    same = preserve_check(db, targets, keep9)
    out.append(("M24 plan refuses a build that drops or changes a row that is not a migration target",
                f"missing={miss['preserved_row_missing']} changed={chg['preserved_row_changed']} "
                f"exact_ok={not any(same.values())}", "missing=['L-9#c0'] changed=['L-9'] exact_ok=True"))

    # Verdict 2 blocker 7: an unknown start with a definite end (T-18).
    legacy_target(db, "L-13", "thirteen", 0)
    k = {"logical_id": "L-13", "text": "thirteen", "chunks": 0,
         "time": {"from": ("unknown", None), "to": ("value", day(50))}}
    switch(db, k, plan(db, k, all_chunks_in_input), t0 + 18)
    bnd = db.resolve(None, t0 + 30)
    out.append(("M25 unknown start, definite end: excluded after the end, indeterminate before (v2 rule: indeterminate)",
                f"after={classify_at(db, 'L-13', bnd, day(60))[0]} before={classify_at(db, 'L-13', bnd, day(40))[0]} "
                f"v2_after={classify_at(db, 'L-13', bnd, day(60), v2_rule=True)[0]}",
                "after=none before=indeterminate v2_after=indeterminate"))

    # Verdict 3 blocker 1: a same-pack vector whose id is another row, found only through node_id = X.
    legacy_target(db, "L-14", "fourteen", 0)
    w(db, "INSERT INTO {p}doc_sources VALUES (?, ?, ?)", ("Y-14", "fourteen", db.js({"pack_id": PACK, "node_id": "Y-14"})))
    w(db, f"INSERT INTO {db.vt} VALUES (?, ?, ?)", ("Y-14", "fourteen", db.js({"pack_id": PACK, "node_id": "L-14"})))
    m = {"logical_id": "L-14", "text": "fourteen", "chunks": 0, "time": ev}
    v3_takes = "Y-14" in [v for v, _ in legacy_rows(db, "L-14", v3_rule=True)["vectors"]]
    p_m = plan(db, m, all_chunks_in_input)
    out.append(("M26 same-pack vector of another row found by node_id = X: refused as shared (the v3 rule deleted it)",
                f"v3_takes={v3_takes} owner={p_m['owner']} {switch(db, m, p_m, t0 + 19)} vec={count_vec(db, 'Y-14')}",
                "v3_takes=True owner=['shared:vec:Y-14'] legacy_owner_mismatch vec=1"))

    # Non-blocking note of verdict 3: a registered body with one more chunk is a content change.
    legacy_target(db, "L-15", "fifteen", 1)
    db.begin()
    s = db.alloc()
    db.target("L-15", PACK, s)
    cid = db.version("ver:L-15", "L-15", PACK, s, text="fifteen", chunks=0)
    db.state("ver:L-15", cid, s, "value", day(0), "unbounded", None)
    db.stamp(t0 + 20)
    db.commit()
    q = {"logical_id": "L-15", "text": "fifteen", "chunks": 1, "time": ev}
    out.append(("M27 registered body without the chunk, input with the chunk: a content change, not unchanged",
                f"v3_stub={dry_run(db, q, None, v3_rule=True)} now={dry_run(db, q, None)}",
                "v3_stub=unchanged now=version_precondition_required"))
    db.commit()

    # Verdict 3 blocker 3: repealed before it took effect, with end evidence.
    legacy_target(db, "L-16", "sixteen", 0)
    r = {"logical_id": "L-16", "text": "sixteen", "chunks": 0,
         "time": {"from": (None, None), "to": (None, None), "never": True, "end_evidence": True}}
    res_r = switch(db, r, plan(db, r, all_chunks_in_input), t0 + 21)
    bnd = db.resolve(None, t0 + 40)
    ends = db.exec("SELECT COUNT(*) FROM {p}state_evidence WHERE version_id = 'ver:L-16' AND purpose = 'end'").fetchone()[0]
    out.append(("M28 never_effective with end evidence: recorded, no search hit at any coordinate, state ended, end evidence",
                f"class={classify(r)} {res_r} search={[len(version_search(db, 'sixteen', bnd, v)) for v in (day(0), day(300))]} "
                f"state={classify_at(db, 'L-16', bnd, day(50))[0]} end_evidence={ends} ordinary={ordinary_hits(db, 'sixteen')}",
                "class=record_with_evidence recorded search=[0, 0] state=none end_evidence=1 ordinary=0"))
    out.append(("M29 search check uses an accepted coordinate and a unique term: hit inside, none before the start",
                f"inside={len(version_search(db, 'article three', bnd, day(50)))} "
                f"before={len(version_search(db, 'article three', bnd, day(0) - 1))}", "inside=1 before=0"))
    db.commit()
    return out


# -- preserved rows under the ordinary loader (design 7.1 and 7.4, verdict 3 blocker 2) ----------

PRESERVE_DDL = (
    "CREATE TABLE {p}pv_nodes (node_id TEXT PRIMARY KEY, props TEXT NOT NULL)",
    "CREATE TABLE {p}pv_docs (node_id TEXT NOT NULL, space TEXT NOT NULL, props TEXT NOT NULL, "
    "PRIMARY KEY (node_id, space))",
    "CREATE TABLE {p}pv_sources (source_id TEXT PRIMARY KEY, text TEXT NOT NULL, ingested_at INTEGER NOT NULL)",
    "CREATE TABLE {p}pv_vectors (node_id TEXT PRIMARY KEY, document TEXT NOT NULL)",
    "CREATE TABLE {p}pv_edges (from_id TEXT NOT NULL, relation TEXT NOT NULL, to_id TEXT NOT NULL, "
    "props TEXT NOT NULL, PRIMARY KEY (from_id, relation, to_id))",
)


def pv_snapshot(db: Db) -> dict:
    snap = {t: _rows(db.exec(f"SELECT * FROM {{p}}pv_{t}")) for t in ("nodes", "docs", "sources", "vectors", "edges")}
    snap["read_order"] = [r[0] for r in db.exec("SELECT source_id FROM {p}pv_sources ORDER BY ingested_at, source_id")]
    db.commit()
    return snap


def ordinary_load(db: Db, build: dict, skip: set[str], now: int) -> None:
    """Stand-in of the incremental loader on the ordinary rows of a build.

    Like load_nodes_incremental it rewrites the node and deletes doc rows of spaces the build
    does not name (_cleanup_stale_doc_spaces). Like load_chunks_incremental it rewrites the
    source with a new ingested_at and embeds a missing vector. skip holds the preserved ids.
    """
    for nid, (props, spaces) in build["nodes"].items():
        if nid in skip:
            continue
        db.exec("DELETE FROM {p}pv_nodes WHERE node_id = ?", (nid,))
        db.exec("INSERT INTO {p}pv_nodes VALUES (?, ?)", (nid, props))
        for (space,) in db.exec("SELECT space FROM {p}pv_docs WHERE node_id = ?", (nid,)).fetchall():
            if space not in spaces:
                db.exec("DELETE FROM {p}pv_docs WHERE node_id = ? AND space = ?", (nid, space))
    for sid, text in build["chunks"].items():
        if sid in skip:
            continue
        db.exec("DELETE FROM {p}pv_sources WHERE source_id = ?", (sid,))
        db.exec("INSERT INTO {p}pv_sources VALUES (?, ?, ?)", (sid, text, now))
        if db.exec("SELECT 1 FROM {p}pv_vectors WHERE node_id = ?", (sid,)).fetchone() is None:
            db.exec("INSERT INTO {p}pv_vectors VALUES (?, ?)", (sid, text))
    for (f, rel, t), props in build["edges"].items():
        if f in skip:
            continue
        db.exec("DELETE FROM {p}pv_edges WHERE from_id = ? AND relation = ? AND to_id = ?", (f, rel, t))
        db.exec("INSERT INTO {p}pv_edges VALUES (?, ?, ?, ?)", (f, rel, t, json.dumps(props, sort_keys=True)))
    db.commit()


def edge_check(db: Db, build_edges: dict, preserved: set[str]) -> dict:
    """Preserved edges compared by normalized key (from, relation, to) and sorted-key properties."""
    def norm(props) -> str:
        return json.dumps(db._decode(props) if isinstance(props, str) else props, sort_keys=True)

    live = {(f, r, t): norm(p) for f, r, t, p in db.exec("SELECT * FROM {p}pv_edges").fetchall() if f in preserved}
    built = {k: norm(v) for k, v in build_edges.items() if k[0] in preserved}
    db.commit()
    return {"preserved_edge_missing": sorted(k for k in live if k not in built),
            "preserved_edge_changed": sorted(k for k in live if k in built and built[k] != live[k])}


def run_preserve_cases(be) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []

    def seed(name: str) -> Db:
        db = be.open(name)
        for stmt in PRESERVE_DDL:
            db.exec(stmt)
        rows = {
            "pv_nodes": [("K-1", '{"a": 1, "b": 2}'), ("K-2", '{"a": 3}')],
            "pv_docs": [("K-1", "law", '{"a": 1}'), ("K-1", "concept", '{"a": 1}'), ("K-2", "law", '{"a": 3}')],
            "pv_sources": [("K-1", "kept one", 30), ("K-2", "kept two", 10), ("K-2#c0", "kept two part", 20)],
            "pv_vectors": [("K-1", "kept one"), ("K-2", "kept two")],  # K-2#c0 has no vector.
            "pv_edges": [("K-1", "cites", "K-2", '{"w": 1, "pack_id": "P"}')],
        }
        for table, values in rows.items():
            for v in values:
                db.exec(f"INSERT INTO {{p}}{table} VALUES ({','.join('?' * len(v))})", v)
        db.commit()
        return db

    # The build gives the preserved rows back byte for byte, in one doc space only (the build's view).
    build = {"nodes": {"K-1": ('{"a": 1, "b": 2}', {"law"}), "K-2": ('{"a": 3}', {"law"})},
             "chunks": {"K-1": "kept one", "K-2": "kept two", "K-2#c0": "kept two part"},
             "edges": {("K-1", "cites", "K-2"): {"pack_id": "P", "w": 1}}}
    preserved = {"K-1", "K-2", "K-2#c0"}
    ctl = seed("pvctl")
    before = pv_snapshot(ctl)
    ordinary_load(ctl, build, set(), 99)
    after = pv_snapshot(ctl)
    changed = sorted(t for t in before if before[t] != after[t])
    out.append(("V1 control: the v3 run writes preserved rows through the loader; rows and read order change",
                f"changed={changed}", "changed=['docs', 'edges', 'read_order', 'sources', 'vectors']"))
    db = seed("pv")
    before = pv_snapshot(db)
    ordinary_load(db, build, preserved, 99)
    out.append(("V2 v4 run skips preserved rows in node, chunk, edge and cleanup paths: rows and read order same",
                f"same={pv_snapshot(db) == before}", "same=True"))
    out.append(("V3 preserved edges compared by normalized key and properties: same, changed and missing",
                f"same={edge_check(db, build['edges'], preserved)} "
                f"changed={edge_check(db, {('K-1', 'cites', 'K-2'): {'pack_id': 'P', 'w': 2}}, preserved)['preserved_edge_changed']} "
                f"missing={edge_check(db, {}, preserved)['preserved_edge_missing']}",
                "same={'preserved_edge_missing': [], 'preserved_edge_changed': []} "
                "changed=[('K-1', 'cites', 'K-2')] missing=[('K-1', 'cites', 'K-2')]"))
    return out


# -- backup and restore (design section 8) -------------------------------------------

def grid_axes(db: Db) -> tuple[list, list, list]:
    """Every target, every recorded boundary and every valid boundary, with neighbours."""
    targets = [r[0] for r in db.exec("SELECT logical_id FROM {p}logical_targets ORDER BY 1").fetchall()]
    rec = [r[0] for r in db.exec("SELECT recorded_us FROM {p}record_tx WHERE seq > 0 ORDER BY 1").fetchall()]
    knowns = [None] + sorted({x + dx for x in rec for dx in (-1, 0, 1)})
    vb = set()
    for f, t in db.exec("SELECT valid_from_us, valid_to_us FROM {p}version_states").fetchall():
        for x in (f, t):
            if x is not None:
                vb |= {x - 1, x, x + 1}
    return targets, knowns, sorted(vb | {day(0)})


def state_evidence(db: Db, cands: list, by_state: bool = True) -> list:
    """Evidence rows of the candidate states. by_state=False is the rejected v2 join on version_id only."""
    rows = []
    for vid, _cid, rfs in cands:
        if by_state:
            rows += db.exec("SELECT version_id, recorded_from_seq, purpose, ordinal, source_id FROM {p}state_evidence "
                            "WHERE version_id = ? AND recorded_from_seq = ? ORDER BY 3, 4", (vid, rfs)).fetchall()
        else:
            rows += db.exec("SELECT version_id, recorded_from_seq, purpose, ordinal, source_id FROM {p}state_evidence "
                            "WHERE version_id = ? ORDER BY 3, 4", (vid,)).fetchall()
    return [list(r) for r in rows]


def all_results(db: Db, now_us: int) -> list:
    """Full grid of results with the evidence of each candidate state."""
    targets, knowns, valids = grid_axes(db)
    grid = []
    for lid in targets:
        for k in knowns:
            for v in valids:
                res = classify_at(db, lid, db.resolve(k, now_us), v)
                ev = state_evidence(db, res[1] + res[2]) if isinstance(res, tuple) else []
                grid.append((lid, k, v, json.dumps(res), json.dumps(ev)))
    return grid


def result_rows(db: Db, b, valid_us: int) -> list:
    """Rows of one as_of answer with the row keys of issue 809 6.3: unit, candidate, candidate evidence."""
    rows = []
    for lid in grid_axes(db)[0]:
        res = classify_at(db, lid, b, valid_us)
        rows.append(((lid, 0), res if isinstance(res, str) else res[0]))
        if isinstance(res, tuple):
            for cand in sorted(res[1] + res[2]):
                rows.append(((lid, 2, cand[0], 0), cand[1]))
                for e in state_evidence(db, [cand]):
                    rows.append(((lid, 2, cand[0], 1, e[2], e[3]), e[4]))
    return sorted(rows, key=lambda r: r[0])


def keyset_pages(rows: list, size: int) -> list:
    """Keyset pages over the result rows; each page resumes after the key of the last row."""
    out, last = [], None
    while True:
        page = [r for r in rows if last is None or r[0] > last][:size]
        if not page:
            return out
        out.append(page)
        last = page[-1][0]


def all_pages(db: Db, now_us: int) -> list:
    _targets, knowns, valids = grid_axes(db)
    return [(k, v, keyset_pages(result_rows(db, db.resolve(k, now_us), v), 2)) for k in knowns for v in valids]


VERSION_TABLES = ("logical_targets", "result_units", "versions", "content_revisions", "content_sources",
                  "version_states", "state_evidence", "record_tx")


def _rows(cur) -> list:
    return sorted((list(r) for r in cur.fetchall()), key=lambda r: json.dumps(r))


def row_sets(db: Db) -> dict:
    sets = {t: _rows(db.exec(f"SELECT * FROM {{p}}{t}")) for t in VERSION_TABLES}
    ids = [r[0] for r in db.exec("SELECT logical_id FROM {p}logical_targets UNION SELECT content_id FROM "
                                 "{p}content_revisions").fetchall()]
    q = ",".join("?" * len(ids))
    sets["graph_nodes"] = _rows(db.exec(f"SELECT * FROM {{p}}graph_nodes WHERE node_id IN ({q})", ids))
    sets["graph_edges"] = _rows(db.exec(f"SELECT * FROM {{p}}graph_edges WHERE from_id IN ({q})", ids))
    sets["doc_sources"] = _rows(db.exec(
        "SELECT d.* FROM {p}doc_sources d JOIN {p}content_sources cs ON cs.source_id = d.source_id"))
    sets["record_clock"] = _rows(db.exec("SELECT last_seq, last_recorded_us FROM {p}record_clock"))
    # v3 additions: revision vectors (document stands in for the embedding bytes too), the
    # integrity rows of revision sources, and the registry columns that decide the read scope.
    sets["vectors"] = _rows(db.exec(
        f"SELECT x.node_id, x.document, x.metadata FROM {db.vt} x JOIN {{p}}content_sources cs "
        "ON cs.source_id = x.node_id"))
    sets["doc_source_integrity"] = _rows(db.exec(
        "SELECT i.* FROM {p}doc_source_integrity i JOIN {p}content_sources cs ON cs.source_id = i.source_id"))
    sets["packs"] = _rows(db.exec("SELECT pack_id, owner_id, visibility, status, incarnation, member_gen FROM {p}packs"))
    return sets


V2_KEYS = (*VERSION_TABLES, "graph_nodes", "graph_edges", "doc_sources", "record_clock")


def digest_v1(sets: dict) -> str:
    return sha(json.dumps({t: sets[t] for t in VERSION_TABLES}, sort_keys=True))


def digest_v2(sets: dict) -> str:
    return sha(json.dumps({t: sets[t] for t in V2_KEYS}, sort_keys=True))


def digest_v3(sets: dict) -> str:
    return sha(json.dumps(sets, sort_keys=True))


def check_bound(db: Db, epoch: str, seq: int):
    current = db.exec("SELECT epoch FROM {p}record_clock").fetchone()[0]
    return "epoch_mismatch" if epoch != current else seq


def check_cursor(db: Db, cursor: dict) -> str:
    current = db.exec("SELECT epoch FROM {p}record_clock").fetchone()[0]
    return "cursor_stale:epoch_changed" if cursor["epoch"] != current else "valid"


def finish_revisions(db: Db) -> None:
    """Integrity rows for every revision source and, on SQLite, the revision vectors."""
    for (sid, text) in db.exec("SELECT d.source_id, d.text FROM {p}content_sources cs JOIN {p}doc_sources d "
                               "ON d.source_id = cs.source_id").fetchall():
        if db.exec("SELECT 1 FROM {p}doc_source_integrity WHERE source_id = ?", (sid,)).fetchone() is None:
            db.exec("INSERT INTO {p}doc_source_integrity VALUES (?, ?)", (sid, sha(text)))
        if db.dialect == "sqlite" and not count_vec(db, sid):
            db.exec(f"INSERT INTO {db.vt} VALUES (?, ?, ?)", (sid, text, db.js({"pack_id": PACK})))


def seed_history(db: Db) -> tuple[int, int]:
    """E-03 data on two targets with evidence, then a correction."""
    t1, t2 = day(200), day(210)
    w(db, "INSERT INTO {p}packs VALUES (?, ?, ?, ?, ?, ?)", (PACK, "owner-1", "private", "ready", 1, 0))
    db.begin()
    s1 = db.alloc()
    db.target("L-3", PACK, s1)
    ca = db.version("ver:A", "L-3", PACK, s1, text="A")
    cb = db.version("ver:B", "L-3", PACK, s1, source="src-X", text="B")
    db.exec("UPDATE {p}versions SET version_key = 'B' WHERE version_id = 'ver:B'")
    db.state("ver:A", ca, s1, "value", day(0), "value", day(181))
    db.state("ver:B", cb, s1, "value", day(181), "unbounded", None)
    db.evidence("ver:B", s1, ca, purpose="valid_from")
    db.target("L-6", PACK, s1)
    cu = db.version("ver:U", "L-6", PACK, s1, source="src-U", text="U")
    db.state("ver:U", cu, s1, "unknown", None, "unbounded", None)
    finish_revisions(db)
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
    return s2, t2


def rotate(db: Db) -> str:
    epoch = "restored-" + os.urandom(4).hex()
    w(db, "UPDATE {p}record_clock SET epoch = ? WHERE id = 1", (epoch,))
    return epoch


def run_restore_cases(be) -> list[tuple[str, str, str]]:
    """Restore stand-in: copy, then rotate the epoch before any service write (v2) or not at all (v1 crash)."""
    out: list[tuple[str, str, str]] = []
    db = be.open("live")
    s2, t2 = seed_history(db)
    epoch_before = db.exec("SELECT epoch FROM {p}record_clock").fetchone()[0]
    db.commit()
    bdb = be.copy("live", "backup")
    # A write after the backup. A client pins its bound (epoch, seq) and a cursor.
    t3 = day(220)
    db.begin()
    s3 = db.alloc()
    db.close("ver:B", s3)
    db.stamp(t3)
    db.commit()
    pinned_view = classify_at(db, "L-3", s3, day(300))
    cursor = {"epoch": epoch_before, "b": s3}
    db.commit()

    # Baseline from the backup copy itself (read only).
    restore_at = day(230)
    base_sets = row_sets(bdb)
    base_grid = all_results(bdb, restore_at)
    base_pages = all_pages(bdb, restore_at)
    base_epoch = bdb.exec("SELECT epoch FROM {p}record_clock").fetchone()[0]
    bdb.commit()

    # v1 order: the restored copy serves a write before the epoch change (crash after publish).
    d1 = be.copy("backup", "restored1")
    d1.begin()
    s_new = d1.alloc()
    d1.exec("UPDATE {p}version_states SET recorded_to_seq = ? WHERE version_id = 'ver:A' AND recorded_to_seq IS NULL",
            (s_new,))
    d1.stamp(restore_at)
    d1.commit()
    v1_bound = check_bound(d1, epoch_before, s3)
    v1_view = classify_at(d1, "L-3", s3, day(100)) if v1_bound == s3 else v1_bound
    out.append(("R1 control: v1 publish then crash; old bound accepted and points to another record",
                f"bound_accepted={v1_bound == s3} same_seq_reused={s_new == s3} "
                f"view_changed={v1_view != classify_at(d1, 'L-3', s2, day(100))}",
                "bound_accepted=True same_seq_reused=True view_changed=True"))
    d1.commit()

    # v2 order: rotate on the staged copy before it is published or served.
    rdb = be.copy("backup", "restored2")
    rotate(rdb)
    epoch_after = rdb.exec("SELECT epoch FROM {p}record_clock").fetchone()[0]
    out.append(("R2 v2 crash right after publish: the published copy already has a new epoch",
                f"rotated={epoch_after != base_epoch} bound={check_bound(rdb, epoch_before, s3)} "
                f"cursor={check_cursor(rdb, cursor)}",
                "rotated=True bound=epoch_mismatch cursor=cursor_stale:epoch_changed"))

    sets = row_sets(rdb)
    out.append(("R3 digest of version tables, constituent rows, integrity rows and registry equals the baseline",
                str(digest_v3(sets) == digest_v3(base_sets)), "True"))
    grid = all_results(rdb, restore_at)
    out.append(("R4 full grid (every target, recorded and valid boundaries with neighbours) is identical",
                f"cells={len(grid) > 100} equal={grid == base_grid} indeterminate_present="
                f"{any(json.loads(g[3])[0] == 'indeterminate' for g in grid if g[3].startswith('['))}",
                "cells=True equal=True indeterminate_present=True"))
    rpages = all_pages(rdb, restore_at)
    rows_total = sum(len(p) for _k, _v, ps in rpages for p in ps)
    out.append(("R5 result rows (issue 809 6.3 keys) and keyset pages of every query are identical",
                f"rows={rows_total > 100} equal={rpages == base_pages}", "rows=True equal=True"))
    mutated = json.loads(json.dumps(sets))
    for row in mutated["graph_nodes"]:
        if row[0].startswith("vc:"):
            if isinstance(row[1], dict):
                row[1]["title"] = "x"
            else:
                row[1] = row[1].replace('"title": "t"', '"title": "x"')
            break
    out.append(("R6 control: a changed revision node property escapes the v1 digest and fails the v2 digest",
                f"v1_same={digest_v1(mutated) == digest_v1(sets)} v2_same={digest_v2(mutated) == digest_v2(sets)}",
                "v1_same=True v2_same=False"))
    no_vec = {**sets, "vectors": []}
    vis = {**sets, "packs": [[r[0], r[1], "public", *r[3:]] for r in sets["packs"]]}
    integ = {**sets, "doc_source_integrity": [[r[0], "0" * 64] for r in sets["doc_source_integrity"]]}
    out.append(("R9 control: lost revision vectors escape the v2 digest; v3 also catches registry and integrity",
                f"vectors_v2_same={digest_v2(no_vec) == digest_v2(sets)} vectors_v3_same={digest_v3(no_vec) == digest_v3(sets)} "
                f"packs_v3_same={digest_v3(vis) == digest_v3(sets)} integrity_v3_same={digest_v3(integ) == digest_v3(sets)}",
                "vectors_v2_same=True vectors_v3_same=False packs_v3_same=False integrity_v3_same=False"))
    after_fix = classify_at(rdb, "L-3", s2, day(300))
    out.append(("R10 control: evidence joined on version_id only returns the evidence of a closed state",
                f"state={after_fix[0]} v2_join={len(state_evidence(rdb, after_fix[1], by_state=False))} "
                f"v3_join={len(state_evidence(rdb, after_fix[1]))}", "state=hit v2_join=1 v3_join=0"))
    restored_view = classify_at(rdb, "L-3", rdb.resolve(t3 + 1, restore_at), day(300))
    out.append(("R7 control: time-only known_at after the backup differs (reason for the epoch)",
                f"pinned={pinned_view[0] if isinstance(pinned_view, tuple) else pinned_view} "
                f"restored={restored_view[0]} differ={pinned_view != restored_view}",
                "pinned=none restored=hit differ=True"))
    rdb.begin()
    s4 = rdb.alloc()
    rec = rdb.stamp(restore_at)
    rdb.commit()
    out.append(("R8 first write after restore takes the next seq and a later time",
                f"seq={s4 == s2 + 1} time_after_backup={rec > t2}", "seq=True time_after_backup=True"))
    return out


# -- reserved prefix count and install gate (design section 6, SQLite) -------------------

COUNT_ROWS = ("SELECT COUNT(*) FROM graph_nodes WHERE substr(node_id, 1, 4) = 'ver:' "
              "OR substr(node_id, 1, 5) = 'vrev:' OR substr(node_id, 1, 4) = 'evt:'")
COUNT_META = ("SELECT COUNT(*) FROM doc_sources WHERE substr(json_extract(metadata, '$.node_id'), 1, 4) = 'ver:' "
              "OR substr(json_extract(metadata, '$.node_id'), 1, 5) = 'vrev:'")


def install_sqlite(conn: sqlite3.Connection) -> str:
    """Count reserved row ids and create the version objects in one write transaction. Re-runnable."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute(COUNT_ROWS).fetchone()[0]:
            conn.execute("ROLLBACK")
            return "refused_reserved_rows"
        cols = {r[1] for r in conn.execute("PRAGMA table_info(packs)")}
        if "member_gen" not in cols:
            conn.execute("ALTER TABLE packs ADD COLUMN member_gen INTEGER NOT NULL DEFAULT 0")
        conn.execute("CREATE TABLE IF NOT EXISTS record_clock (id INTEGER PRIMARY KEY, epoch TEXT NOT NULL)")
        conn.execute("INSERT OR IGNORE INTO record_clock VALUES (1, 'e1')")
        conn.execute("COMMIT")
        return "installed"
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def old_sqlite_layout_accepts(conn: sqlite3.Connection) -> bool:
    """The packs check of the current product code (_single_file.require_write_layout), unchanged."""
    from opencrab.stores._single_file import _schema_matches
    from opencrab.stores.sql_store import _TABLES_SQL_SQLITE

    ddl = next(d for d in _TABLES_SQL_SQLITE if d.split()[1:6] == ["TABLE", "IF", "NOT", "EXISTS", "packs"])
    found = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'packs'").fetchone()[0]
    return _schema_matches("packs", "table", found, ddl.rstrip().removesuffix(")") + ", incarnation TEXT)",
                           any_column_order=True)


def run_old_layout_case() -> tuple[str, str, str]:
    """Old SQLite code after install: its write layout check meets the added member_gen column."""
    from opencrab.stores.sql_store import _TABLES_SQL_SQLITE

    ddl = next(d for d in _TABLES_SQL_SQLITE if d.split()[1:6] == ["TABLE", "IF", "NOT", "EXISTS", "packs"])
    conn = sqlite3.connect(":memory:")
    conn.execute(ddl)
    conn.execute("ALTER TABLE packs ADD COLUMN incarnation TEXT")
    before = old_sqlite_layout_accepts(conn)
    conn.execute("ALTER TABLE packs ADD COLUMN member_gen INTEGER NOT NULL DEFAULT 0")
    after = old_sqlite_layout_accepts(conn)
    conn.close()
    return ("P6 current product layout check: accepts packs before install, refuses it after member_gen "
            "(old writes that run this check fail closed; a kept column blocks a return to old code)",
            f"before={before} after={after}", "before=True after=False")


def run_prefix_cases(work: str) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    conn = sqlite3.connect(os.path.join(work, "prefix.db"), isolation_level=None)
    conn.execute("CREATE TABLE graph_nodes (node_id TEXT PRIMARY KEY, properties TEXT NOT NULL)")
    conn.execute("CREATE TABLE doc_sources (source_id TEXT PRIMARY KEY, text TEXT NOT NULL, metadata TEXT NOT NULL)")
    conn.execute("CREATE TABLE packs (pack_id TEXT PRIMARY KEY, incarnation INTEGER NOT NULL)")
    conn.execute("INSERT INTO packs VALUES ('p1', 1), ('p2', 2)")
    conn.execute("INSERT INTO graph_nodes VALUES ('vrev:legacy', '{}'), ('plain', '{}'), ('version:x', '{}')")
    conn.execute("INSERT INTO doc_sources VALUES ('c1', 't', ?), ('c2', 't', ?), ('c3', 't', ?)",
                 (json.dumps({"node_id": "ver:abc"}), json.dumps({"node_id": "vrevx"}), json.dumps({})))
    rows = conn.execute(COUNT_ROWS).fetchone()[0]
    meta = conn.execute(COUNT_META).fetchone()[0]
    out.append(("P1 reserved row ids and metadata node_id values are counted apart",
                f"rows={rows} meta={meta}", "rows=1 meta=1"))
    out.append(("P2 install refused while a reserved row id exists", install_sqlite(conn), "refused_reserved_rows"))
    present = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'record_clock'").fetchone()[0]
    out.append(("P3 refused install leaves no version table", str(present), "0"))
    conn.execute("DELETE FROM graph_nodes WHERE node_id = 'vrev:legacy'")
    out.append(("P4 install proceeds with zero reserved row ids (metadata count reported only)",
                install_sqlite(conn), "installed"))
    out.append(("P5 a second install run on an installed file changes nothing",
                f"{install_sqlite(conn)} {conn.execute('SELECT incarnation, member_gen FROM packs ORDER BY 1').fetchall()}",
                "installed [(1, 0), (2, 0)]"))
    conn.close()
    sys.path.insert(0, os.path.dirname(_HERE))
    out.append(run_old_layout_case())
    return out


# -- PostgreSQL install, old code and old fork (design 6.3 and 9) -------------------------

LOCK_ORDER = ("graph_nodes", "graph_edges", "doc_sources", "ontology_nodes", "vectors")


def pg_install(conn, schema: str, lock_timeout_ms: int) -> str:
    """One transaction: fixed lock order, count, create or reuse every object. Any lock failure rolls back all."""
    import psycopg2

    try:
        with conn.cursor() as cur:
            cur.execute(f"SET LOCAL lock_timeout = '{lock_timeout_ms}ms'")
            for table in LOCK_ORDER:
                cur.execute(f"LOCK TABLE {schema}.{table} IN SHARE ROW EXCLUSIVE MODE")
            cur.execute(f"LOCK TABLE {schema}.packs IN ACCESS EXCLUSIVE MODE")
            counts = 0
            for table, col in (("graph_nodes", "node_id"), ("doc_sources", "source_id"),
                               ("ontology_nodes", "node_id"), ("vectors", "node_id")):
                cur.execute(f"SELECT COUNT(*) FROM {schema}.{table} WHERE substr({col}, 1, 4) IN ('ver:', 'evt:') "
                            f"OR substr({col}, 1, 5) = 'vrev:'")
                counts += cur.fetchone()[0]
            if counts:
                conn.rollback()
                return "refused_reserved_rows"
            cur.execute(f"CREATE TABLE IF NOT EXISTS {schema}.record_clock (id INT PRIMARY KEY, epoch TEXT NOT NULL, "
                        "last_seq BIGINT NOT NULL)")
            cur.execute(f"CREATE TABLE IF NOT EXISTS {schema}.record_tx (seq BIGINT PRIMARY KEY)")
            cur.execute(f"INSERT INTO {schema}.record_clock VALUES (1, 'e1', 0) ON CONFLICT DO NOTHING")
            cur.execute(f"INSERT INTO {schema}.record_tx VALUES (0) ON CONFLICT DO NOTHING")
            cur.execute(
                f"CREATE OR REPLACE FUNCTION {schema}.fn_reserved() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                "IF (substr(NEW.node_id, 1, 5) = 'vrev:' OR substr(NEW.node_id, 1, 4) IN ('ver:', 'evt:')) "
                f"AND (SELECT last_seq FROM {schema}.record_clock WHERE id = 1) <= "
                f"(SELECT MAX(seq) FROM {schema}.record_tx) THEN RAISE EXCEPTION 'reserved_id'; END IF; "
                "RETURN NEW; END $$")
            for table in ("graph_nodes", "vectors"):
                cur.execute(f"DROP TRIGGER IF EXISTS trg_reserved ON {schema}.{table}")
                cur.execute(f"CREATE TRIGGER trg_reserved BEFORE INSERT ON {schema}.{table} "
                            f"FOR EACH ROW EXECUTE FUNCTION {schema}.fn_reserved()")
            cur.execute(f"CREATE SEQUENCE IF NOT EXISTS {schema}.pack_incarnation_seq")
            cur.execute(f"ALTER TABLE {schema}.packs ADD COLUMN IF NOT EXISTS incarnation BIGINT NOT NULL "
                        f"DEFAULT nextval('{schema}.pack_incarnation_seq')")
            cur.execute(f"ALTER TABLE {schema}.packs ADD COLUMN IF NOT EXISTS member_gen BIGINT NOT NULL DEFAULT 0")
        conn.commit()
        return "installed"
    except (psycopg2.errors.LockNotAvailable, psycopg2.errors.DeadlockDetected):
        conn.rollback()
        return "retry"


def pg_uninstall(conn, schema: str) -> None:
    with conn.cursor() as cur:
        for table in ("graph_nodes", "vectors"):
            cur.execute(f"DROP TRIGGER IF EXISTS trg_reserved ON {schema}.{table}")
        cur.execute(f"DROP FUNCTION IF EXISTS {schema}.fn_reserved()")
        cur.execute(f"DROP TABLE IF EXISTS {schema}.record_tx, {schema}.record_clock")
    conn.commit()


def pg_objects(conn, schema: str) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = %s "
                    "AND table_name IN ('record_clock', 'record_tx')", (schema,))
        tables = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = %s AND table_name = 'packs' "
                    "AND column_name IN ('incarnation', 'member_gen')", (schema,))
        cols = cur.fetchone()[0]
    conn.rollback()
    return tables + cols


def pg_cases(url: str) -> list[tuple[str, str, str]]:
    import psycopg2

    from opencrab.stores._pg_url import connect_psycopg2  # #713: no DSN in errors

    sys.path.insert(0, os.path.dirname(_HERE))
    from opencrab.pack.fork_remap import new_salt, remap_id

    out: list[tuple[str, str, str]] = []
    tag = f"{os.getpid()}_{os.urandom(4).hex()}"
    schema, gschema = f"probe811_{tag}", f"probe811g_{tag}"
    a = connect_psycopg2(url)
    b = connect_psycopg2(url)
    made: list[str] = []
    stores = []
    try:
        with a.cursor() as cur:
            cur.execute("SELECT version()")
            print("pg", cur.fetchone()[0].split(",")[0])
            cur.execute(f"CREATE SCHEMA {schema}")
            made.append(schema)
            for table in ("graph_nodes", "doc_sources", "ontology_nodes", "vectors"):
                key = "source_id" if table == "doc_sources" else "node_id"
                cur.execute(f"CREATE TABLE {schema}.{table} ({key} TEXT PRIMARY KEY)")
            cur.execute(f"CREATE TABLE {schema}.graph_edges (from_id TEXT, to_id TEXT)")
            cur.execute(f"CREATE TABLE {schema}.packs (pack_id TEXT PRIMARY KEY)")
            cur.execute(f"INSERT INTO {schema}.packs VALUES ('p1'), ('p2'), ('p3')")
        a.commit()

        # G1: an open registry write holds a lock; install times out, rolls back everything, then retries.
        with b.cursor() as cur:
            cur.execute(f"INSERT INTO {schema}.ontology_nodes VALUES ('reg-1')")
        first = pg_install(a, schema, 300)
        left = pg_objects(a, schema)
        b.commit()
        second = pg_install(a, schema, 300)
        out.append(("G1 install blocked by an open registry write: whole rollback, then retry installs",
                    f"first={first} objects_after_first={left} second={second}",
                    "first=retry objects_after_first=0 second=installed"))

        def try_insert(table: str, node_id: str) -> str:
            with b.cursor() as cur:
                try:
                    cur.execute(f"INSERT INTO {schema}.{table} VALUES (%s)", (node_id,))
                    b.commit()
                    return "accepted"
                except psycopg2.errors.RaiseException:
                    b.rollback()
                    return "rejected"

        salt = new_salt()
        out.append(("G2 after install reserved inserts are rejected in graph and vector tables",
                    f"{try_insert('graph_nodes', 'vrev:sneak')} {try_insert('vectors', 'vrev:sneak')}",
                    "rejected rejected"))
        out.append(("G3 defense in depth: old fork copies of revision and event ids are rejected",
                    f"{try_insert('graph_nodes', remap_id('vrev:' + '0' * 32, salt))} "
                    f"{try_insert('graph_nodes', remap_id('evt:' + '1' * 32, salt))}", "rejected rejected"))
        out.append(("G4 old fork copy of an ordinary id is accepted by the trigger",
                    try_insert("graph_nodes", remap_id("L-3", salt)), "accepted"))
        with b.cursor() as cur:
            cur.execute(f"INSERT INTO {schema}.packs (pack_id) VALUES ('p4')")
            cur.execute(f"SELECT COUNT(DISTINCT incarnation), COUNT(*), MAX(member_gen) FROM {schema}.packs")
            distinct, total, gen = cur.fetchone()
        b.commit()
        out.append(("G5 existing and newly inserted packs get distinct incarnations and member_gen 0",
                    f"distinct={distinct} total={total} member_gen={gen}", "distinct=4 total=4 member_gen=0"))
        with a.cursor() as cur:
            cur.execute(f"SELECT pack_id, incarnation FROM {schema}.packs ORDER BY 1")
            before = cur.fetchall()
        a.rollback()
        pg_uninstall(a, schema)
        again = pg_install(a, schema, 300)
        with a.cursor() as cur:
            cur.execute(f"SELECT pack_id, incarnation FROM {schema}.packs ORDER BY 1")
            after = cur.fetchall()
        a.rollback()
        out.append(("G6 reinstall after uninstall reuses the kept column and sequence",
                    f"{again} incarnations_same={before == after}", "installed incarnations_same=True"))

        # G7 and G8: the real graph store class of this repository plays the old code.
        from opencrab.stores.pg_graph_store import PGGraphStore

        early = PGGraphStore(url, schema=gschema)
        stores.append(early)
        made.append(gschema)
        with a.cursor() as cur:
            cur.execute(f"CREATE FUNCTION {gschema}.fn_probe() RETURNS trigger LANGUAGE plpgsql AS "
                        "$$ BEGIN RETURN NEW; END $$")
            cur.execute(f"CREATE TRIGGER trg_probe BEFORE INSERT ON {gschema}.graph_nodes "
                        f"FOR EACH ROW EXECUTE FUNCTION {gschema}.fn_probe()")
        a.commit()
        late = PGGraphStore(url, schema=gschema)
        stores.append(late)

        def write(store) -> str:
            try:
                store.upsert_node("Concept", "probe-node-" + os.urandom(3).hex(), {"pack_id": "p1"})
                return "written"
            except Exception as exc:  # noqa: BLE001 - the probe reports the class name only
                return type(exc).__name__

        out.append(("G7 old code that connects after install refuses graph writes (fails closed)",
                    f"state={late.schema_state} write={write(late)}",
                    "state=partial_or_unknown write=GraphSchemaMigrationRequired"))
        out.append(("G8 control: old code connected before install still writes (reason for draining first)",
                    f"state={early.schema_state} write={write(early)}", "state=target write=written"))
    finally:
        for store in stores:
            store.close()
        a.rollback()
        b.rollback()
        b.close()
        with a.cursor() as cur:
            for name in made:
                cur.execute(f"DROP SCHEMA IF EXISTS {name} CASCADE")
        a.commit()
        with a.cursor() as cur:
            cur.execute("SELECT count(*) FROM information_schema.schemata WHERE schema_name IN (%s, %s)",
                        (schema, gschema))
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
        be = SqliteBackend(work)
        try:
            bad += report("sqlite-migrate", run_migration_cases(be))
            bad += report("sqlite-preserve", run_preserve_cases(be))
            bad += report("sqlite-restore", run_restore_cases(be))
        finally:
            be.close()
        bad += report("sqlite-prefix", run_prefix_cases(work))
    finally:
        shutil.rmtree(work)
    if args.pg_url:
        pg = PgBackend(args.pg_url)
        try:
            bad += report("pg-migrate", run_migration_cases(pg))
            bad += report("pg-preserve", run_preserve_cases(pg))
            bad += report("pg-restore", run_restore_cases(pg))
        finally:
            pg.close()
        bad += report("pg-install", pg_cases(args.pg_url))
    print("mismatches:", bad)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
