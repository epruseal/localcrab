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
        import psycopg2

        self.conn = psycopg2.connect(url)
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


def legacy_rows(db: Db, lid: str) -> dict:
    """Every legacy content row of one target: linked sources, their vectors and node content properties."""
    owned = {r[0] for r in db.exec("SELECT source_id FROM {p}content_sources").fetchall()}
    srcs = sorted((sid, text) for sid, text in db.exec(
        f"SELECT source_id, text FROM {{p}}doc_sources WHERE (source_id = ? OR {db.jx('metadata', 'node_id')} = ?) "
        f"AND {db.jx('metadata', 'pack_id')} = ?", (lid, lid, PACK)).fetchall() if sid not in owned)
    vecs = sorted((vid, doc) for vid, doc in db.exec(
        f"SELECT node_id, document FROM {db.vt} WHERE node_id = ? OR {db.jx('metadata', 'node_id')} = ?",
        (lid, lid)).fetchall() if vid not in owned)
    row = db.exec("SELECT properties FROM {p}graph_nodes WHERE node_id = ?", (lid,)).fetchone()
    props = db._decode(row[0]) if row else {}
    content = {k: v for k, v in sorted(props.items()) if k not in KEEP_PROPS}
    digest = sha(json.dumps([srcs, vecs, content], sort_keys=True))
    return {"sources": srcs, "vectors": vecs, "props": content, "digest": digest}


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
    if time["from"][0] == "unknown" and time["to"][0] == "unknown":
        return "record_unknown"
    return "record_with_evidence"


def plan(db: Db, item: dict, input_chunk_ids: set[str]) -> dict:
    """Read-only plan of one target. Writes nothing."""
    cls = classify(item)
    legacy = legacy_rows(db, item["logical_id"])
    if cls == "not_migrated":
        return {"class": cls, "not_preserved": [], "reused": [], "digest": legacy["digest"]}
    keep = {sha(t) for t in revision_texts(item)} | registered_texts(db, item["logical_id"])
    reused = sorted({sid for sid, _ in legacy["sources"]} & input_chunk_ids)
    return {"class": cls, "not_preserved": lost_texts(legacy, keep), "reused": reused, "digest": legacy["digest"]}


class InjectedFailureError(Exception):
    """A failure injected inside the switch transaction."""


def switch(db: Db, item: dict, planned: dict, now_us: int, fail_before_commit: bool = False) -> str:
    """One target in one transaction: version, vector copy, legacy retire and node reduction (design 7.4)."""
    lid, vid = item["logical_id"], "ver:" + item["logical_id"]
    db.begin()
    try:
        legacy = legacy_rows(db, lid)
        if legacy["digest"] != planned["digest"]:
            db.rollback()
            return "legacy_changed"
        if planned["reused"]:
            db.rollback()
            return "legacy_id_reused"
        exists = db.exec("SELECT 1 FROM {p}versions WHERE version_id = ?", (vid,)).fetchone() is not None
        keep = registered_texts(db, lid) | (set() if exists else {sha(t) for t in revision_texts(item)})
        if lost_texts(legacy, keep):
            db.rollback()
            return "legacy_text_not_preserved"
        if not legacy["sources"] and not legacy["vectors"] and not legacy["props"] and exists:
            db.rollback()
            return "unchanged"
        result = "retired"
        if not exists:
            seq = db.alloc()
            if db.exec("SELECT 1 FROM {p}logical_targets WHERE logical_id = ?", (lid,)).fetchone() is None:
                db.target(lid, PACK, seq)
            cid = db.version(vid, lid, PACK, seq, text=item["text"], chunks=item["chunks"])
            (fk, f), (tk, t) = item["time"]["from"], item["time"]["to"]
            db.state(vid, cid, seq, fk, f, tk, t)
            by_doc = {doc for _, doc in legacy["vectors"]}
            if db.dialect == "sqlite":  # The PostgreSQL stand-in writes revision vectors inside db.version.
                for sid, body in db.exec("SELECT d.source_id, d.text FROM {p}content_sources cs JOIN {p}doc_sources d "
                                         "ON d.source_id = cs.source_id WHERE cs.content_id = ?", (cid,)).fetchall():
                    if body in by_doc:  # Same document bytes: copy the vector, no new embedding.
                        db.exec(f"INSERT INTO {db.vt} VALUES (?, ?, ?)", (sid, body, db.js({"pack_id": PACK})))
            db.stamp(now_us)
            result = "recorded"
        for sid, _ in legacy["sources"]:
            db.exec("DELETE FROM {p}doc_sources WHERE source_id = ?", (sid,))
        for vid_, _ in legacy["vectors"]:
            db.exec(f"DELETE FROM {db.vt} WHERE node_id = ?", (vid_,))
        db.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = ?",
                (db.js({"pack_id": PACK, "title": "t"}), lid))
        if fail_before_commit:
            raise InjectedFailureError("inside the switch transaction")
        db.commit()
        return result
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


def pin_zero(live_chunk_ids: set[str], input_chunk_ids: set[str]) -> str:
    """Safety pin 0 of incremental_finalize: no input chunks while live chunks exist."""
    return "pin0_stop" if (not input_chunk_ids and live_chunk_ids) else "pass"


def live_ordinary_chunks(db: Db) -> set[str]:
    owned = {r[0] for r in db.exec("SELECT source_id FROM {p}content_sources").fetchall()}
    return {r[0] for r in db.exec(f"SELECT source_id FROM {{p}}doc_sources WHERE {db.jx('metadata', 'pack_id')} = ?",
                                  (PACK,)).fetchall()} - owned


def classify_at(db: Db, lid: str, b, valid_us: int):
    """Result at bound b: certain hits and indeterminate candidates (unknown boundary), or not_recorded."""
    if isinstance(b, str):
        return b
    rows = db.exec(
        "SELECT s.version_id, s.never_effective, s.core_from_us, s.core_to_us, s.content_id FROM {p}versions v "
        "JOIN {p}version_states s ON s.version_id = v.version_id WHERE v.logical_id = ? AND s.recorded_from_seq <= ? "
        "AND (s.recorded_to_seq IS NULL OR s.recorded_to_seq > ?) ORDER BY s.version_id", (lid, b, b)).fetchall()
    if not rows:
        return "not_recorded"
    hits = [(r[0], r[4]) for r in rows if not r[1] and r[2] is not None and r[2] <= valid_us < r[3]]
    indet = [(r[0], r[4]) for r in rows if not r[1] and r[2] is None]
    if hits:
        return ("hit", hits, indet)
    return ("indeterminate", [], indet) if indet else ("none", [], [])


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
    out.append(("M7 rerun after success writes nothing", switch(db, a, plan(db, a, all_chunks_in_input), t0 + 2),
                "unchanged"))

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
    out.append(("M15 registered target after the stray row is resolved: legacy rows retired",
                f"{switch(db, e, plan(db, e, all_chunks_in_input), t0 + 8)} "
                f"ordinary={ordinary_hits(db, 'article five')}", "retired ordinary=0"))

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
    db.commit()
    return out


# -- backup and restore (design section 8) -------------------------------------------

def all_results(db: Db, now_us: int) -> list:
    """Full grid: every target, every recorded boundary and every valid boundary, with neighbours."""
    targets = [r[0] for r in db.exec("SELECT logical_id FROM {p}logical_targets ORDER BY 1").fetchall()]
    rec = [r[0] for r in db.exec("SELECT recorded_us FROM {p}record_tx WHERE seq > 0 ORDER BY 1").fetchall()]
    knowns = [None] + sorted({x + dx for x in rec for dx in (-1, 0, 1)})
    vb = set()
    for f, t in db.exec("SELECT valid_from_us, valid_to_us FROM {p}version_states").fetchall():
        for x in (f, t):
            if x is not None:
                vb |= {x - 1, x, x + 1}
    valids = sorted(vb | {day(0)})
    grid = []
    for lid in targets:
        for k in knowns:
            for v in valids:
                res = classify_at(db, lid, db.resolve(k, now_us), v)
                ev = []
                if isinstance(res, tuple):
                    ids = [x[0] for x in res[1] + res[2]]
                    ev = db.exec("SELECT version_id, purpose, ordinal, source_id FROM {p}state_evidence WHERE "
                                 f"version_id IN ({','.join('?' * len(ids))}) ORDER BY 1, 2, 3", ids).fetchall() if ids else []
                grid.append((lid, k, v, json.dumps(res), json.dumps(ev)))
    return grid


def pages(rows: list, size: int) -> list:
    """Keyset pages over the ordered grid."""
    out, last = [], None
    ordered = sorted(rows, key=lambda r: (r[0], -1 if r[1] is None else r[1], r[2]))
    while True:
        page = [r for r in ordered if last is None or (r[0], -1 if r[1] is None else r[1], r[2]) > last][:size]
        if not page:
            return out
        out.append(page)
        last = (page[-1][0], -1 if page[-1][1] is None else page[-1][1], page[-1][2])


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
    return sets


def digest_v1(sets: dict) -> str:
    return sha(json.dumps({t: sets[t] for t in VERSION_TABLES}, sort_keys=True))


def digest_v2(sets: dict) -> str:
    return sha(json.dumps(sets, sort_keys=True))


def check_bound(db: Db, epoch: str, seq: int):
    current = db.exec("SELECT epoch FROM {p}record_clock").fetchone()[0]
    return "epoch_mismatch" if epoch != current else seq


def check_cursor(db: Db, cursor: dict) -> str:
    current = db.exec("SELECT epoch FROM {p}record_clock").fetchone()[0]
    return "cursor_stale:epoch_changed" if cursor["epoch"] != current else "valid"


def seed_history(db: Db) -> tuple[int, int]:
    """E-03 data on two targets with evidence, then a correction."""
    t1, t2 = day(200), day(210)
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
    out.append(("R3 digest of version tables and constituent rows equals the backup baseline (epoch excluded)",
                str(digest_v2(sets) == digest_v2(base_sets)), "True"))
    grid = all_results(rdb, restore_at)
    out.append(("R4 full grid (every target, recorded and valid boundaries with neighbours) is identical",
                f"cells={len(grid) > 100} equal={grid == base_grid} indeterminate_present="
                f"{any(json.loads(g[3])[0] == 'indeterminate' for g in grid if g[3].startswith('['))}",
                "cells=True equal=True indeterminate_present=True"))
    out.append(("R5 keyset pages and their order are identical", str(pages(grid, 7) == pages(base_grid, 7)), "True"))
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


def uninstall_sqlite(conn: sqlite3.Connection) -> str:
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DROP TABLE record_clock")
    conn.execute("COMMIT")
    return "uninstalled"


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
    uninstall_sqlite(conn)
    out.append(("P5 reinstall after uninstall reuses the kept column and keeps incarnations",
                f"{install_sqlite(conn)} {conn.execute('SELECT incarnation, member_gen FROM packs ORDER BY 1').fetchall()}",
                "installed [(1, 0), (2, 0)]"))
    conn.close()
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

    sys.path.insert(0, os.path.dirname(_HERE))
    from opencrab.pack.fork_remap import new_salt, remap_id

    out: list[tuple[str, str, str]] = []
    tag = f"{os.getpid()}_{os.urandom(4).hex()}"
    schema, gschema = f"probe811_{tag}", f"probe811g_{tag}"
    a = psycopg2.connect(url)
    b = psycopg2.connect(url)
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
            bad += report("pg-restore", run_restore_cases(pg))
        finally:
            pg.close()
        bad += report("pg-install", pg_cases(args.pg_url))
    print("mismatches:", bad)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
