"""Synthetic probe for the issue 807 storage model (docs/issue-807-version-storage-model.md).

The probe makes a new temporary directory under --sqlite-dir and creates the
proposed tables in a new SQLite file there. With --pg-url it also creates them
in a new PostgreSQL schema. Use a test database only. The probe removes only
the directory and the schemas that this run created.

Each case compares its result with an expected value and prints "ok" or
"MISMATCH". The exit code is 1 when a case does not match. The probe does not
open the product stores and does not read or write live data.

    python3 scripts/probe_version_storage_model.py --sqlite-dir DIR [--n N] [--pg-url URL]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import time

MIN_US = -(2 ** 63)
MAX_US = 2 ** 63 - 1
DAY = 86_400_000_000
# 2026-01-01T00:00:00+09:00 in UTC microseconds.
JAN1 = 1_767_193_200_000_000
PROTECTED_DELETE_MARKER = "version_delete_marker"


def day(n: int) -> int:
    return JAN1 + n * DAY


# -- digests (design section 3.1) --------------------------------------------

def _canon(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _content_props(props: dict) -> dict:
    return {k: v for k, v in props.items() if k not in {"id", "node_id", "pack_id", "space"}}


def body_digest(node_type: str, props: dict, body: str) -> str:
    payload = {"node_type": node_type, "properties": _content_props(props),
               "body": hashlib.sha256(body.encode("utf-8")).hexdigest()}
    return hashlib.sha256(b"opencrab.issue807.body.v1\0" + _canon(payload)).hexdigest()


def content_digest(node_type: str, props: dict, body: str, chunks: list[str], edges: list) -> str:
    payload = {"body": body_digest(node_type, props, body),
               "chunks": [hashlib.sha256(c.encode("utf-8")).hexdigest() for c in chunks],
               "edges": sorted([list(e) for e in edges])}
    return hashlib.sha256(b"opencrab.issue807.content.v1\0" + _canon(payload)).hexdigest()


# -- schema (design sections 6 and 8.1) --------------------------------------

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
    """The proposed tables plus stub graph_nodes, graph_edges and doc_sources."""
    p = prefix
    integer = "BIGINT" if dialect == "pg" else "INTEGER"
    js = "JSONB" if dialect == "pg" else "TEXT"
    ix = "" if dialect == "pg" else p  # PostgreSQL index names take no schema prefix.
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
        "AND end_kind IS NOT NULL AND end_kind = 'never_effective' AND core_from_us IS NULL)), "
        "CHECK (end_kind IS NULL OR end_kind <> 'never_effective' OR never_effective = 1), "
        "CHECK ((core_from_us IS NULL) = (core_to_us IS NULL)), "
        "CHECK (core_from_us IS NULL OR core_from_us < core_to_us), "
        + _boundary_checks("valid_from")
        + _boundary_checks("valid_to")
        + "CHECK (event_kind IS NULL OR event_kind <> 'value' OR (event_us IS NOT NULL "
        "AND event_end_us IS NOT NULL AND event_end_us > event_us)), "
        "CHECK (event_kind IS NULL OR event_kind <> 'unknown' "
        "OR (event_us IS NULL AND event_end_us IS NULL)), "
        "CHECK (valid_from_kind IS NULL OR valid_to_kind IS NULL OR valid_from_kind <> 'value' "
        "OR valid_to_kind <> 'value' OR valid_from_us < valid_to_us))"
    )
    return [
        f"CREATE TABLE {p}graph_nodes (node_id TEXT PRIMARY KEY, properties {js} NOT NULL)",
        f"CREATE TABLE {p}graph_edges (from_id TEXT NOT NULL, relation TEXT NOT NULL, to_id TEXT NOT NULL, "
        f"properties {js} NOT NULL, PRIMARY KEY (from_id, relation, to_id))",
        f"CREATE TABLE {p}doc_sources (source_id TEXT PRIMARY KEY, text TEXT NOT NULL, metadata {js} NOT NULL)",
        f"CREATE TABLE {p}{PROTECTED_DELETE_MARKER} (pack_id TEXT PRIMARY KEY)",
        f"CREATE TABLE {p}record_clock (id {integer} PRIMARY KEY CHECK (id = 1), epoch TEXT NOT NULL, "
        f"last_seq {integer} NOT NULL, last_recorded_us {integer} NOT NULL)",
        f"CREATE TABLE {p}record_tx (seq {integer} PRIMARY KEY, recorded_us {integer} NOT NULL UNIQUE)",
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
        "content_digest TEXT NOT NULL, body_digest TEXT NOT NULL, "
        f"first_recorded_seq {integer} NOT NULL REFERENCES {p}record_tx(seq), "
        "UNIQUE (version_id, content_digest), UNIQUE (content_id, version_id))",
        f"CREATE TABLE {p}content_sources ("
        f"content_id TEXT NOT NULL REFERENCES {p}content_revisions(content_id), "
        f"ordinal {integer} NOT NULL CHECK (ordinal >= 0), "
        "role TEXT NOT NULL CHECK (role IN ('body', 'chunk')), "
        f"source_id TEXT NOT NULL UNIQUE REFERENCES {p}doc_sources(source_id), "
        "text_digest TEXT NOT NULL, "
        "PRIMARY KEY (content_id, ordinal), CHECK ((role = 'body') = (ordinal = 0)))",
        f"CREATE TABLE {p}content_edges ("
        f"content_id TEXT NOT NULL REFERENCES {p}content_revisions(content_id), "
        "relation TEXT NOT NULL, to_id TEXT NOT NULL, PRIMARY KEY (content_id, relation, to_id))",
        states,
        f"CREATE TABLE {p}state_evidence (version_id TEXT NOT NULL, "
        f"recorded_from_seq {integer} NOT NULL, "
        "purpose TEXT NOT NULL CHECK (purpose IN ('valid_from', 'valid_to', 'end', 'basis', "
        "'condition', 'event')), "
        f"ordinal {integer} NOT NULL CHECK (ordinal >= 0), "
        f"source_id TEXT NOT NULL REFERENCES {p}content_sources(source_id), "
        f"offset_bytes {integer}, length_bytes {integer}, "
        "PRIMARY KEY (version_id, recorded_from_seq, purpose, ordinal), "
        f"FOREIGN KEY (version_id, recorded_from_seq) REFERENCES {p}version_states(version_id, recorded_from_seq))",
        f"CREATE UNIQUE INDEX {ix}uq_version_states_current ON {p}version_states(version_id) "
        "WHERE recorded_to_seq IS NULL",
        f"CREATE INDEX {ix}idx_version_states_content ON {p}version_states(content_id)",
        f"CREATE INDEX {ix}idx_versions_pack ON {p}versions(pack_id)",
        f"CREATE INDEX {ix}idx_state_evidence_source ON {p}state_evidence(source_id)",
        f"INSERT INTO {p}record_clock (id, epoch, last_seq, last_recorded_us) "
        "VALUES (1, 'probe-epoch', 0, 0)",
    ] + triggers(dialect, p)


def triggers(dialect: str, p: str) -> list[str]:
    """Representative protection triggers of design section 8.1."""
    marker = (f"EXISTS (SELECT 1 FROM {p}{PROTECTED_DELETE_MARKER} m JOIN {p}versions v "
              "ON v.pack_id = m.pack_id WHERE v.version_id = OLD.version_id)")
    if dialect == "sqlite":
        return [
            f"CREATE TRIGGER {p}protect_source_text BEFORE UPDATE OF text ON {p}doc_sources "
            "WHEN NEW.text IS NOT OLD.text AND EXISTS (SELECT 1 FROM content_sources "
            "WHERE source_id = OLD.source_id) "
            "BEGIN SELECT RAISE(ABORT, 'version_content_immutable'); END",
            f"CREATE TRIGGER {p}protect_source_delete BEFORE DELETE ON {p}doc_sources "
            "WHEN EXISTS (SELECT 1 FROM content_sources WHERE source_id = OLD.source_id) "
            "BEGIN SELECT RAISE(ABORT, 'version_content_immutable'); END",
            f"CREATE TRIGGER {p}protect_node_props BEFORE UPDATE OF properties ON {p}graph_nodes "
            "WHEN json_remove(NEW.properties, '$.pack_id') IS NOT json_remove(OLD.properties, '$.pack_id') "
            "AND EXISTS (SELECT 1 FROM content_revisions WHERE content_id = OLD.node_id) "
            "BEGIN SELECT RAISE(ABORT, 'version_content_immutable'); END",
            f"CREATE TRIGGER {p}protect_edge_delete BEFORE DELETE ON {p}graph_edges "
            "WHEN EXISTS (SELECT 1 FROM content_edges WHERE content_id = OLD.from_id "
            "AND relation = OLD.relation AND to_id = OLD.to_id) "
            "BEGIN SELECT RAISE(ABORT, 'version_content_immutable'); END",
            f"CREATE TRIGGER {p}protect_state_update BEFORE UPDATE ON {p}version_states "
            "WHEN OLD.recorded_to_seq IS NOT NULL OR NEW.recorded_to_seq IS NULL "
            "OR NEW.version_id IS NOT OLD.version_id OR NEW.recorded_from_seq IS NOT OLD.recorded_from_seq "
            "OR NEW.content_id IS NOT OLD.content_id OR NEW.state_digest IS NOT OLD.state_digest "
            "OR NEW.core_from_us IS NOT OLD.core_from_us OR NEW.core_to_us IS NOT OLD.core_to_us "
            "BEGIN SELECT RAISE(ABORT, 'version_history_immutable'); END",
            f"CREATE TRIGGER {p}protect_state_delete BEFORE DELETE ON {p}version_states "
            f"WHEN NOT {marker} "
            "BEGIN SELECT RAISE(ABORT, 'version_history_immutable'); END",
        ]
    return [
        f"CREATE FUNCTION {p}protect_source() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        f"IF EXISTS (SELECT 1 FROM {p}content_sources WHERE source_id = OLD.source_id) "
        "AND (TG_OP = 'DELETE' OR NEW.text IS DISTINCT FROM OLD.text) THEN "
        "RAISE EXCEPTION 'version_content_immutable'; END IF; "
        "IF TG_OP = 'DELETE' THEN RETURN OLD; END IF; RETURN NEW; END $$",
        f"CREATE TRIGGER protect_source BEFORE UPDATE OR DELETE ON {p}doc_sources "
        f"FOR EACH ROW EXECUTE FUNCTION {p}protect_source()",
        f"CREATE FUNCTION {p}protect_node() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        f"IF EXISTS (SELECT 1 FROM {p}content_revisions WHERE content_id = OLD.node_id) "
        "AND (NEW.properties - 'pack_id') IS DISTINCT FROM (OLD.properties - 'pack_id') THEN "
        "RAISE EXCEPTION 'version_content_immutable'; END IF; RETURN NEW; END $$",
        f"CREATE TRIGGER protect_node BEFORE UPDATE ON {p}graph_nodes "
        f"FOR EACH ROW EXECUTE FUNCTION {p}protect_node()",
        f"CREATE FUNCTION {p}protect_edge() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        f"IF EXISTS (SELECT 1 FROM {p}content_edges WHERE content_id = OLD.from_id "
        "AND relation = OLD.relation AND to_id = OLD.to_id) THEN "
        "RAISE EXCEPTION 'version_content_immutable'; END IF; RETURN OLD; END $$",
        f"CREATE TRIGGER protect_edge BEFORE DELETE ON {p}graph_edges "
        f"FOR EACH ROW EXECUTE FUNCTION {p}protect_edge()",
        f"CREATE FUNCTION {p}protect_state() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        f"IF TG_OP = 'DELETE' THEN IF NOT {marker} THEN "
        "RAISE EXCEPTION 'version_history_immutable'; END IF; RETURN OLD; END IF; "
        "IF OLD.recorded_to_seq IS NOT NULL OR NEW.recorded_to_seq IS NULL "
        "OR (NEW.version_id, NEW.recorded_from_seq, NEW.content_id, NEW.state_digest) "
        "IS DISTINCT FROM (OLD.version_id, OLD.recorded_from_seq, OLD.content_id, OLD.state_digest) "
        "OR (NEW.core_from_us, NEW.core_to_us) IS DISTINCT FROM (OLD.core_from_us, OLD.core_to_us) THEN "
        "RAISE EXCEPTION 'version_history_immutable'; END IF; RETURN NEW; END $$",
        f"CREATE TRIGGER protect_state BEFORE UPDATE OR DELETE ON {p}version_states "
        f"FOR EACH ROW EXECUTE FUNCTION {p}protect_state()",
    ]


def core(fk, f, fhi, tk, t):
    start = {"value": f, "uncertain": fhi, "unbounded": MIN_US}.get(fk)
    end = {"value": t, "uncertain": t, "unbounded": MAX_US}.get(tk)
    if start is None or end is None or start >= end:
        return None, None
    return start, end


class OverlapRejectedError(Exception):
    """The commit-time overlap check refused the transaction."""


class Db:
    def __init__(self, dialect: str, conn, prefix: str = "") -> None:
        self.dialect = dialect
        self.conn = conn
        self.p = prefix
        self.ph = "?" if dialect == "sqlite" else "%s"
        self.greatest = "max" if dialect == "sqlite" else "GREATEST"
        self._pending = None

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

    def js(self, value: dict) -> str:
        return json.dumps(value, sort_keys=True)

    # -- record clock (design 5.2) ---------------------------------------------
    def alloc(self, now_us: int = 0) -> int:
        """Take the clock row before any version write. The row lock serializes writers."""
        seq, rec = self.exec(
            f"UPDATE {{p}}record_clock SET last_seq = last_seq + 1, "
            f"last_recorded_us = {self.greatest}(?, last_recorded_us + 1) WHERE id = 1 "
            "RETURNING last_seq, last_recorded_us", (now_us,)).fetchone()
        self.exec("INSERT INTO {p}record_tx (seq, recorded_us) VALUES (?, ?)", (seq, rec))
        self._pending = seq
        return seq

    def stamp(self, now_us: int) -> int:
        """Write the final record time just before COMMIT, under the same row lock."""
        rec = self.exec(
            f"UPDATE {{p}}record_clock SET last_recorded_us = {self.greatest}(?, last_recorded_us) "
            "WHERE id = 1 RETURNING last_recorded_us", (now_us,)).fetchone()[0]
        self.exec("UPDATE {p}record_tx SET recorded_us = ? WHERE seq = ?", (rec, self._pending))
        return rec

    # -- reads (design 5.3) ----------------------------------------------------
    def horizon(self, server_now_us: int) -> tuple[int, int]:
        row = self.exec("SELECT seq, recorded_us FROM {p}record_tx ORDER BY seq DESC LIMIT 1").fetchone()
        if row is None:
            return 0, server_now_us
        return row[0], max(server_now_us, row[1])

    def bound(self, known_us: int) -> int:
        row = self.exec("SELECT seq FROM {p}record_tx WHERE recorded_us <= ? "
                        "ORDER BY recorded_us DESC LIMIT 1", (known_us,)).fetchone()
        return 0 if row is None else row[0]

    def resolve(self, known_us, server_now_us):
        h, now_r = self.horizon(server_now_us)
        if known_us is None:
            return h
        if known_us > now_r:
            return "known_at_in_future"
        return self.bound(known_us)

    def point(self, logical_id: str, b: int, jur: str = "KR"):
        return self.exec(
            "SELECT s.version_id, s.valid_to_us FROM {p}versions v JOIN {p}version_states s "
            "ON s.version_id = v.version_id WHERE v.logical_id = ? AND v.jurisdiction = ? "
            "AND s.recorded_from_seq <= ? AND (s.recorded_to_seq IS NULL OR s.recorded_to_seq > ?) "
            "ORDER BY s.version_id", (logical_id, jur, b, b)).fetchall()

    def history(self, logical_id: str, b: int, jur: str = "KR"):
        rows = self.exec(
            "SELECT s.version_id, s.recorded_from_seq, s.recorded_to_seq FROM {p}versions v "
            "JOIN {p}version_states s ON s.version_id = v.version_id WHERE v.logical_id = ? "
            "AND v.jurisdiction = ? AND s.recorded_from_seq <= ? "
            "ORDER BY s.version_id, s.recorded_from_seq", (logical_id, jur, b)).fetchall()
        return [(v, f, None if t is None or t > b else t) for v, f, t in rows]

    def overlap(self, logical_id: str, jurisdiction: str = "KR"):
        return self.exec(
            "WITH cur AS (SELECT v.source_key, v.parallel_key, s.version_id, s.core_from_us AS f, "
            "s.core_to_us AS t FROM {p}version_states s JOIN {p}versions v ON v.version_id = s.version_id "
            "WHERE s.recorded_to_seq IS NULL AND s.core_from_us IS NOT NULL "
            "AND v.logical_id = ? AND v.jurisdiction = ?), "
            "ordered AS (SELECT version_id, f, MAX(t) OVER (PARTITION BY source_key, parallel_key "
            "ORDER BY f, version_id ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prev_t FROM cur) "
            "SELECT version_id FROM ordered WHERE prev_t > f ORDER BY version_id",
            (logical_id, jurisdiction)).fetchall()

    def check_overlap(self, logical_id: str) -> None:
        rows = self.overlap(logical_id)
        if rows:
            raise OverlapRejectedError("version_period_overlap " + repr(sorted(r[0] for r in rows)))

    # -- writers -----------------------------------------------------------------
    def target(self, lid, pack, seq, jur="KR", tz="Asia/Seoul"):
        self.exec("INSERT INTO {p}logical_targets VALUES (?, ?, 'valid', ?)", (lid, pack, seq))
        self.exec("INSERT INTO {p}result_units VALUES (?, ?, ?)", (lid, jur, tz))

    def version(self, vid, lid, pack, seq, source="src-X", parallel="", jur="KR", chunks=1,
                text="body", edges=()):
        self.exec("INSERT INTO {p}versions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  (vid, lid, pack, jur, source, parallel, vid, seq))
        cid = "vc:" + vid
        props = {"pack_id": pack, "title": "t"}
        self.exec("INSERT INTO {p}graph_nodes VALUES (?, ?)", (cid, self.js(props)))
        parts = [f"{text} part {i}" for i in range(chunks)]
        self.exec("INSERT INTO {p}content_revisions VALUES (?, ?, ?, ?, ?)",
                  (cid, vid, content_digest("Article", props, text, parts, edges),
                   body_digest("Article", props, text), seq))
        for i, body in enumerate([text] + parts):
            sid = cid if i == 0 else f"{cid}#{i}"
            self.exec("INSERT INTO {p}doc_sources VALUES (?, ?, ?)", (sid, body, self.js({"pack_id": pack})))
            self.exec("INSERT INTO {p}content_sources VALUES (?, ?, ?, ?, ?)",
                      (cid, i, "body" if i == 0 else "chunk", sid,
                       hashlib.sha256(body.encode("utf-8")).hexdigest()))
        for relation, to_id in edges:
            self.exec("INSERT INTO {p}graph_edges VALUES (?, ?, ?, ?)",
                      (cid, relation, to_id, self.js({"pack_id": pack})))
            self.exec("INSERT INTO {p}content_edges VALUES (?, ?, ?)", (cid, relation, to_id))
        return cid

    def state(self, vid, cid, seq, fk, f, tk, t, fhi=None, end_kind=None, never=0):
        cf, ct = (None, None) if never else core(fk, f, fhi, tk, t)
        self.exec(
            "INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id, state_digest, "
            "never_effective, valid_from_kind, valid_from_us, valid_from_hi_us, valid_to_kind, valid_to_us, "
            "end_kind, core_from_us, core_to_us) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (vid, seq, cid, f"s-{vid}-{seq}", never, fk, f, fhi, tk, t, end_kind, cf, ct))

    def close(self, vid, seq):
        self.exec("UPDATE {p}version_states SET recorded_to_seq = ? WHERE version_id = ? "
                  "AND recorded_to_seq IS NULL", (seq, vid))

    def delete_pack(self, pack: str) -> None:
        """Design 10.3: delete version rows first, then the ordinary rows. record_tx stays."""
        self.exec(f"INSERT INTO {{p}}{PROTECTED_DELETE_MARKER} VALUES (?)", (pack,))
        sub_v = "SELECT version_id FROM {p}versions WHERE pack_id = ?"
        sub_c = f"SELECT content_id FROM {{p}}content_revisions WHERE version_id IN ({sub_v})"
        self.exec(f"DELETE FROM {{p}}state_evidence WHERE version_id IN ({sub_v})", (pack,))
        self.exec(f"DELETE FROM {{p}}version_states WHERE version_id IN ({sub_v})", (pack,))
        owned = [r[0] for r in self.exec(sub_c, (pack,)).fetchall()]
        sources = [r[0] for r in self.exec(f"SELECT source_id FROM {{p}}content_sources WHERE content_id IN "
                                           f"({sub_c})", (pack,)).fetchall()]
        self.exec(f"DELETE FROM {{p}}content_edges WHERE content_id IN ({sub_c})", (pack,))
        self.exec(f"DELETE FROM {{p}}content_sources WHERE content_id IN ({sub_c})", (pack,))
        self.exec(f"DELETE FROM {{p}}content_revisions WHERE version_id IN ({sub_v})", (pack,))
        self.exec("DELETE FROM {p}versions WHERE pack_id = ?", (pack,))
        lids = [r[0] for r in self.exec("SELECT logical_id FROM {p}logical_targets WHERE pack_id = ?",
                                        (pack,)).fetchall()]
        for lid in lids:
            self.exec("DELETE FROM {p}result_units WHERE logical_id = ?", (lid,))
        self.exec("DELETE FROM {p}logical_targets WHERE pack_id = ?", (pack,))
        for sid in sources:
            self.exec("DELETE FROM {p}doc_sources WHERE source_id = ?", (sid,))
        for cid in owned:
            self.exec("DELETE FROM {p}graph_edges WHERE from_id = ?", (cid,))
            self.exec("DELETE FROM {p}graph_nodes WHERE node_id = ?", (cid,))
        self.exec(f"DELETE FROM {{p}}{PROTECTED_DELETE_MARKER} WHERE pack_id = ?", (pack,))


def db_errors():
    errors = [sqlite3.IntegrityError]
    try:
        import psycopg2
        errors += [psycopg2.IntegrityError, psycopg2.errors.RaiseException]
    except ImportError:
        pass
    return tuple(errors)


def run_cases(db: Db) -> list[tuple[str, str, str]]:
    """Return (name, observed, expected) for each case."""
    out: list[tuple[str, str, str]] = []
    errors = db_errors()
    clock = {"now": JAN1 + 69 * DAY}

    def tick(us: int = 1_000_000) -> int:
        clock["now"] += us
        return clock["now"]

    def case(name: str, expected: str, body) -> None:
        db.begin()
        try:
            result = body()
        except OverlapRejectedError as exc:
            db.rollback()
            result = "rejected-by-check: " + str(exc).split(" ")[0]
        except errors as exc:
            db.rollback()
            text = str(exc).strip().splitlines()[0]
            # psycopg2 raises subclasses (UniqueViolation, CheckViolation). Report the common base name.
            fallback = "IntegrityError" if "IntegrityError" in [c.__name__ for c in type(exc).__mro__] \
                else type(exc).__name__
            reason = next((w for w in ("version_content_immutable", "version_history_immutable") if w in text),
                          fallback)
            result = "rejected-by-db: " + reason
        else:
            db.commit()
        out.append((name, str(result), expected))

    def note(name: str, expected: str, observed) -> None:
        out.append((name, str(observed), expected))

    # E-03: A and B at t1. One transaction at t2 moves the boundary to Aug 1.
    def e03_t1():
        s = db.alloc(tick())
        db.target("L-3", "pk-a", s)
        ca = db.version("A", "L-3", "pk-a", s)
        cb = db.version("B", "L-3", "pk-a", s, text="body-b")
        db.state("A", ca, s, "value", day(0), "value", day(181))
        db.state("B", cb, s, "value", day(181), "unbounded", None)
        db.check_overlap("L-3")
        db.stamp(clock["now"])
        return "ok"

    case("E-03 setup t1", "ok", e03_t1)
    t1_us = clock["now"]

    def e03_t2():
        s = db.alloc(tick())
        db.close("A", s)
        db.state("A", "vc:A", s, "value", day(0), "value", day(212))
        mid = len(db.overlap("L-3"))
        db.close("B", s)
        db.state("B", "vc:B", s, "value", day(212), "unbounded", None)
        end = len(db.overlap("L-3"))
        db.check_overlap("L-3")
        db.stamp(clock["now"])
        return f"overlap mid={mid} at-commit={end}"

    case("E-03 correction t2 in one transaction", "overlap mid=1 at-commit=0", e03_t2)
    b1 = db.resolve(t1_us, clock["now"])
    bnow = db.resolve(None, clock["now"])
    note("E-03 point known=t1 (A ends Jul 1)", repr([("A", day(181)), ("B", None)]),
         repr([tuple(r) for r in db.point("L-3", b1)]))
    note("E-03 point known omitted (A ends Aug 1)", repr([("A", day(212)), ("B", None)]),
         repr([tuple(r) for r in db.point("L-3", bnow)]))
    hist_now = db.history("L-3", bnow)
    hist_t1 = db.history("L-3", b1)
    note("E-03 full history known omitted: items, closed", "4 items, 2 closed",
         f"{len(hist_now)} items, {sum(1 for r in hist_now if r[2] is not None)} closed")
    note("E-03 full history known=t1: items, closed (masked)", "2 items, 0 closed",
         f"{len(hist_t1)} items, {sum(1 for r in hist_t1 if r[2] is not None)} closed")
    note("known_at before the first record gives bound 0", "0", db.resolve(JAN1, clock["now"]))

    def same_source_overlap():
        s = db.alloc(tick())
        cid = db.version("A2", "L-3", "pk-a", s, text="body-a2")
        db.state("A2", cid, s, "value", day(100), "value", day(300))
        db.check_overlap("L-3")
        return "accepted"

    case("E-08 same source definite overlap", "rejected-by-check: version_period_overlap", same_source_overlap)

    def other_source():
        s = db.alloc(tick())
        cid = db.version("Ap", "L-3", "pk-a", s, source="src-Y", text="body-ap")
        db.state("Ap", cid, s, "value", day(0), "unbounded", None)
        db.check_overlap("L-3")
        db.stamp(clock["now"])
        return "accepted"

    case("E-08 other source same period", "accepted", other_source)
    props = {"title": "t"}
    note("E-08 same node props, different body: body_digest equal?", "False",
         body_digest("Article", props, "text one") == body_digest("Article", props, "text two"))
    note("same body, different chunking: body equal, content equal?", "True False",
         f"{body_digest('Article', props, 'ab') == body_digest('Article', props, 'ab')} "
         f"{content_digest('Article', props, 'ab', ['ab'], []) == content_digest('Article', props, 'ab', ['a', 'b'], [])}")
    note("same body, different cited edge: content equal?", "False",
         content_digest("Article", props, "ab", ["ab"], [("CITES", "L-5")])
         == content_digest("Article", props, "ab", ["ab"], [("CITES", "L-6")]))
    note("pack_id is not in body_digest", "True",
         body_digest("Article", {"title": "t", "pack_id": "p1"}, "x")
         == body_digest("Article", {"title": "t", "pack_id": "p2"}, "x"))

    def unknown_start():
        s = db.alloc(tick())
        cid = db.version("U", "L-3", "pk-a", s, text="body-u")
        db.state("U", cid, s, "unknown", None, "unbounded", None)
        db.check_overlap("L-3")
        db.stamp(clock["now"])
        return "accepted"

    case("E-07 unknown start in the same unit", "accepted", unknown_start)

    def t25_single():
        s = db.alloc(tick())
        db.target("L-9", "pk-a", s)
        cid = db.version("M", "L-9", "pk-a", s, text="m", edges=[("CITES", "L-3")])
        db.state("M", cid, s, "uncertain", day(59), "value", day(73), fhi=day(90))
        c2 = db.version("P", "L-9", "pk-a", s, text="p")
        db.state("P", c2, s, "value", day(0), "value", day(75))
        db.check_overlap("L-9")
        db.stamp(clock["now"])
        core_m = db.exec("SELECT core_from_us FROM {p}version_states WHERE version_id = 'M'").fetchone()[0]
        return f"accepted, core of M={core_m}"

    case("T-25 uncertain start and definite end in one version", "accepted, core of M=None", t25_single)

    def two_current():
        s = db.alloc(tick())
        db.state("B", "vc:B", s, "value", day(212), "unbounded", None)
        return "accepted"

    case("two current states of one version", "rejected-by-db: IntegrityError", two_current)

    def foreign_content():
        s = db.alloc(tick())
        db.close("A", s)
        db.state("A", "vc:B", s, "value", day(0), "value", day(212))
        return "accepted"

    case("state points at content of another version", "rejected-by-db: IntegrityError", foreign_content)

    def pack_mismatch():
        s = db.alloc(tick())
        db.version("X", "L-3", "pk-b", s, text="x")
        return "accepted"

    case("version pack differs from logical target pack", "rejected-by-db: IntegrityError", pack_mismatch)

    def evidence_not_content():
        s = db.alloc(tick())
        db.exec("INSERT INTO {p}doc_sources VALUES ('plain-source', 'x', '{}')")
        db.close("B", s)
        db.state("B", "vc:B", s, "value", day(212), "unbounded", None)
        db.exec("INSERT INTO {p}state_evidence (version_id, recorded_from_seq, purpose, ordinal, source_id) "
                "VALUES ('B', ?, 'valid_from', 0, 'plain-source')", (s,))
        return "accepted"

    case("evidence points at a source that no revision owns", "rejected-by-db: IntegrityError",
         evidence_not_content)

    def overwrite_text():
        db.exec("UPDATE {p}doc_sources SET text = 'changed' WHERE source_id = 'vc:A#1'")
        return "accepted"

    case("overwrite the text of a revision chunk (re-ingest)", "rejected-by-db: version_content_immutable",
         overwrite_text)

    def delete_source():
        db.exec("DELETE FROM {p}doc_sources WHERE source_id = 'vc:A'")
        return "accepted"

    case("delete a revision body source (finalize)", "rejected-by-db: version_content_immutable", delete_source)

    def move_source_owner():
        db.exec("UPDATE {p}doc_sources SET metadata = ? WHERE source_id = 'vc:A#1'", (db.js({"pack_id": "pk-z"}),))
        db.exec("UPDATE {p}doc_sources SET metadata = ? WHERE source_id = 'vc:A#1'", (db.js({"pack_id": "pk-a"}),))
        return "accepted"

    case("change only the pack_id of a revision source", "accepted", move_source_owner)

    def change_node():
        db.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = 'vc:A'",
                (db.js({"pack_id": "pk-a", "title": "other"}),))
        return "accepted"

    case("change a revision node property", "rejected-by-db: version_content_immutable", change_node)

    def move_node_owner():
        db.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = 'vc:A'",
                (db.js({"pack_id": "pk-z", "title": "t"}),))
        return "accepted"

    case("change only the pack_id of a revision node", "accepted", move_node_owner)

    def delete_edge():
        db.exec("DELETE FROM {p}graph_edges WHERE to_id = 'L-3'")
        return "accepted"

    case("cascade delete of a content edge (target node delete)", "rejected-by-db: version_content_immutable",
         delete_edge)

    def change_closed_state():
        db.exec("UPDATE {p}version_states SET recorded_to_seq = recorded_to_seq + 1 "
                "WHERE version_id = 'A' AND recorded_to_seq IS NOT NULL")
        return "accepted"

    case("change a closed record state", "rejected-by-db: version_history_immutable", change_closed_state)

    def delete_state():
        db.exec("DELETE FROM {p}version_states WHERE version_id = 'U'")
        return "accepted"

    case("delete a record state outside pack deletion", "rejected-by-db: version_history_immutable",
         delete_state)

    def never_without_end():
        s = db.alloc(tick())
        cid = db.version("N", "L-3", "pk-a", s, text="n")
        db.exec("INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id, state_digest, "
                "never_effective) VALUES ('N', ?, ?, 'x', 1)", (s, cid))
        return "accepted"

    case("never_effective with NULL end_kind", "rejected-by-db: IntegrityError", never_without_end)

    def event_without_end():
        s = db.alloc(tick())
        db.exec("INSERT INTO {p}logical_targets VALUES ('E-1', 'pk-a', 'event', ?)", (s,))
        db.exec("INSERT INTO {p}result_units VALUES ('E-1', '', NULL)")
        cid = db.version("E1", "E-1", "pk-a", s, jur="", text="e")
        db.exec("INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id, state_digest, "
                "event_kind, event_us) VALUES ('E1', ?, ?, 'x', 'value', ?)", (s, cid, day(1)))
        return "accepted"

    case("event value with NULL event_end_us", "rejected-by-db: IntegrityError", event_without_end)

    def reversed_period():
        s = db.alloc(tick())
        cid = db.version("R", "L-3", "pk-a", s, text="r")
        db.state("R", cid, s, "value", day(181), "value", day(151))
        return "accepted"

    case("definite reversed period", "rejected-by-db: IntegrityError", reversed_period)

    def uncertain_without_hi():
        s = db.alloc(tick())
        cid = db.version("H", "L-3", "pk-a", s, text="h")
        db.state("H", cid, s, "uncertain", day(400), "unbounded", None)
        return "accepted"

    case("uncertain start without its upper end", "rejected-by-db: IntegrityError", uncertain_without_hi)

    # Partial move, then delete the original pack (B4).
    def shared_seq():
        s = db.alloc(tick())
        for lid in ("L-P1", "L-P2"):
            db.target(lid, "pk-p", s)
            cid = db.version(lid + "-v", lid, "pk-p", s, text=lid)
            db.state(lid + "-v", cid, s, "value", day(0), "unbounded", None)
        db.stamp(clock["now"])
        return "ok"

    case("two targets recorded in one transaction", "ok", shared_seq)
    shared_us = clock["now"]

    def move_one():
        db.exec("UPDATE {p}logical_targets SET pack_id = 'pk-q' WHERE logical_id = 'L-P1'")
        rows = db.exec("SELECT pack_id FROM {p}versions WHERE logical_id = 'L-P1'").fetchall()
        return "versions follow: " + repr([r[0] for r in rows])

    case("move one target (ON UPDATE CASCADE)", "versions follow: ['pk-q']", move_one)

    def delete_original():
        before = db.exec("SELECT COUNT(*) FROM {p}record_tx").fetchone()[0]
        db.delete_pack("pk-p")
        after = db.exec("SELECT COUNT(*) FROM {p}record_tx").fetchone()[0]
        return f"deleted, record_tx kept={before == after}"

    case("delete the original pack", "deleted, record_tx kept=True", delete_original)
    b_shared = db.resolve(shared_us, clock["now"])
    note("moved target, past point query after the delete", "['L-P1-v']",
         repr([r[0] for r in db.point("L-P1", b_shared)]))
    note("deleted target, past point query after the delete", "[]",
         repr([r[0] for r in db.point("L-P2", b_shared)]))

    # Server clock goes back 10 days (B7).
    def clock_back():
        before = db.exec("SELECT last_recorded_us FROM {p}record_clock").fetchone()[0]
        s = db.alloc(before - 10 * DAY)
        db.target("L-C", "pk-a", s)
        cid = db.version("C", "L-C", "pk-a", s, text="c")
        db.state("C", cid, s, "value", day(0), "unbounded", None)
        rec = db.stamp(before - 10 * DAY)
        clock["last"] = rec
        return f"recorded_us - previous = {rec - before}"

    case("record clock with a backward server clock", "recorded_us - previous = 1", clock_back)
    server_now = clock["last"] - 10 * DAY
    note("current query right after the clock went back sees the last record", "['C']",
         repr([r[0] for r in db.point("L-C", db.resolve(None, server_now))]))
    note("known_at = last record time is not in the future", "True",
         isinstance(db.resolve(clock["last"], server_now), int))
    note("known_at after the record-axis now is rejected", "known_at_in_future",
         db.resolve(clock["last"] + 1, server_now))
    return out


def cost(db: Db, n: int, path: str) -> list[tuple[str, str]]:
    out = []
    rnd = random.Random(807)
    db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    base = os.path.getsize(path)
    t0 = time.perf_counter()
    db.begin()
    s = db.alloc(JAN1 + 400 * DAY)
    for i in range(n):
        lid = f"C-{i}"
        db.target(lid, "pk-c", s)
        ca = db.version(f"C-{i}-a", lid, "pk-c", s, chunks=2, text=f"a{i}")
        cb = db.version(f"C-{i}-b", lid, "pk-c", s, chunks=2, text=f"b{i}")
        db.state(f"C-{i}-a", ca, s, "value", day(0), "value", day(181))
        db.state(f"C-{i}-b", cb, s, "value", day(181), "unbounded", None)
    db.stamp(JAN1 + 400 * DAY)
    db.commit()
    out.append(("bulk insert seconds", f"{time.perf_counter() - t0:.2f} for {n} targets"))
    corr = max(1, n // 10)
    t0 = time.perf_counter()
    for i in range(corr):
        db.begin()
        s2 = db.alloc(JAN1 + 401 * DAY + i)
        db.close(f"C-{i}-a", s2)
        db.close(f"C-{i}-b", s2)
        db.state(f"C-{i}-a", f"vc:C-{i}-a", s2, "value", day(0), "value", day(212))
        db.state(f"C-{i}-b", f"vc:C-{i}-b", s2, "value", day(212), "unbounded", None)
        db.check_overlap(f"C-{i}")
        db.stamp(JAN1 + 401 * DAY + i)
        db.commit()
    out.append(("time correction transaction ms (2 states closed, 2 added, overlap check, commit)",
                f"{(time.perf_counter() - t0) / corr * 1000:.3f} avg over {corr}"))
    db.conn.execute("VACUUM")
    db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    after = os.path.getsize(path)
    out.append(("file bytes added per logical target (2 versions, 2 revisions with body and 2 chunks, "
                "states, stub rows, triggers)", f"{(after - base) / n:.0f}"))
    out.append(("state rows", str(db.exec("SELECT COUNT(*) FROM {p}version_states").fetchone()[0])))
    try:
        for name, size in db.exec("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name ORDER BY name").fetchall():
            out.append((f"object bytes {name}", str(size)))
    except sqlite3.Error as exc:
        out.append(("object bytes", "dbstat unavailable: " + str(exc)))
    ids = [f"C-{rnd.randrange(n)}" for _ in range(2000)]
    t0 = time.perf_counter()
    for lid in ids:
        db.point(lid, db.bound(JAN1 + 400 * DAY + 5))
    out.append(("as-of read ms (bound lookup + unit states)",
                f"{(time.perf_counter() - t0) / len(ids) * 1000:.3f}"))
    t0 = time.perf_counter()
    for lid in ids:
        db.overlap(lid)
    out.append(("overlap check ms per result unit", f"{(time.perf_counter() - t0) / len(ids) * 1000:.3f}"))
    out += plans(db)
    return out


def plans(db: Db) -> list[tuple[str, str]]:
    bound_sql = "SELECT seq FROM {p}record_tx WHERE recorded_us <= ? ORDER BY recorded_us DESC LIMIT 1"
    point_sql = ("SELECT s.version_id FROM {p}versions v JOIN {p}version_states s "
                 "ON s.version_id = v.version_id WHERE v.logical_id = ? AND v.jurisdiction = ? "
                 "AND s.recorded_from_seq <= ? AND (s.recorded_to_seq IS NULL OR s.recorded_to_seq > ?)")
    out = []
    for label, sql, args in (("bound plan", bound_sql, (JAN1,)), ("point plan", point_sql, ("C-1", "KR", 5, 5))):
        if db.dialect == "sqlite":
            rows = db.exec("EXPLAIN QUERY PLAN " + sql, args).fetchall()
            out.append((label, " | ".join(str(r[-1]) for r in rows)))
        else:
            rows = db.exec("EXPLAIN (COSTS OFF) " + sql, args).fetchall()
            out.append((label, " | ".join(r[0].strip() for r in rows)))
    return out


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


def _sqlite(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    for stmt in ddl("sqlite"):
        conn.execute(stmt)
    return conn


def report(tag: str, rows) -> int:
    bad = 0
    for name, observed, expected in rows:
        status = "ok" if observed == expected else "MISMATCH"
        bad += status != "ok"
        print(f"[{tag}] {status} {name}: {observed}" + ("" if status == "ok" else f" (expected {expected})"))
    return bad


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sqlite-dir", required=True, help="existing parent directory for a new temporary directory")
    ap.add_argument("--pg-url", help="PostgreSQL test database URL")
    ap.add_argument("--n", type=int, default=2000)
    args = ap.parse_args()
    if not os.path.isdir(args.sqlite_dir):
        print("--sqlite-dir must be an existing directory", file=sys.stderr)
        return 2
    work = tempfile.mkdtemp(prefix="probe807-", dir=args.sqlite_dir)
    bad = 0
    try:
        print("sqlite", sqlite3.sqlite_version)
        conn = _sqlite(os.path.join(work, "cases.db"))
        bad += report("sqlite", run_cases(Db("sqlite", _AutoCommit(conn))))
        conn.close()
        cpath = os.path.join(work, "cost.db")
        conn = _sqlite(cpath)
        conn.execute("VACUUM")
        for name, result in cost(Db("sqlite", _AutoCommit(conn)), args.n, cpath):
            print(f"[sqlite-cost] {name}: {result}")
        conn.close()
    finally:
        shutil.rmtree(work)
    if args.pg_url:
        bad += pg_cases(args.pg_url)
        bad += pg_lock_order(args.pg_url)
    print("mismatches:", bad)
    return 1 if bad else 0


def pg_cases(url: str) -> int:
    import psycopg2

    schema = f"probe807_{os.getpid()}_{os.urandom(4).hex()}"
    conn = psycopg2.connect(url)
    created = False
    bad = 0
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT version()")
            print("pg", cur.fetchone()[0].split(",")[0])
            cur.execute(f"CREATE SCHEMA {schema}")
            created = True
            for stmt in ddl("pg", schema + "."):
                cur.execute(stmt)
        conn.commit()
        db = Db("pg", conn, schema + ".")
        bad += report("pg", run_cases(db))
        conn.rollback()
        for name, result in plans(db):
            print(f"[pg-plan] {name}: {result}")
    finally:
        conn.rollback()
        if created:
            with conn.cursor() as cur:
                cur.execute(f"DROP SCHEMA {schema} CASCADE")
            conn.commit()
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM information_schema.schemata WHERE schema_name = %s", (schema,))
            print("pg schema left after drop:", cur.fetchone()[0])
        conn.close()
    return bad


def pg_lock_order(url: str) -> int:
    """Check that the clock row lock orders PostgreSQL commits by seq.

    Writer A takes the clock row and does not commit. Writer B must wait for
    the row. A reader snapshot must not see the provisional record_tx row of A.
    After A commits, B gets the next seq and a later record time.
    """
    import psycopg2

    schema = f"probe807lock_{os.getpid()}_{os.urandom(4).hex()}"
    admin = psycopg2.connect(url)
    a = psycopg2.connect(url)
    b = psycopg2.connect(url)
    r = psycopg2.connect(url)
    created = False
    rows = []
    try:
        with admin.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {schema}")
            created = True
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
        with r.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {schema}.record_tx")
            rows.append(("reader snapshot max seq while A holds the clock row", str(cur.fetchone()[0]), "0"))
        r.rollback()
        with b.cursor() as cur:
            cur.execute("SET lock_timeout = '1500ms'")
            try:
                cur.execute(alloc, (50,))
                waited = "no wait"
            except psycopg2.errors.LockNotAvailable:
                waited = "lock_timeout"
        rows.append(("B waits on the clock row while A is open", waited, "lock_timeout"))
        b.rollback()
        a.commit()
        with b.cursor() as cur:
            cur.execute(alloc, (50,))
            seq_b, rec_b = cur.fetchone()
            cur.execute(f"INSERT INTO {schema}.record_tx VALUES (%s, %s)", (seq_b, rec_b))
        b.commit()
        rows.append(("after A commits: B seq, B time - A time", f"{seq_b}, {rec_b - rec_a}", f"{seq_a + 1}, 1"))
    finally:
        for conn in (a, b, r):
            conn.rollback()
            conn.close()
        if created:
            with admin.cursor() as cur:
                cur.execute(f"DROP SCHEMA {schema} CASCADE")
            admin.commit()
        with admin.cursor() as cur:
            cur.execute("SELECT count(*) FROM information_schema.schemata WHERE schema_name = %s", (schema,))
            print("pg-lock schema left after drop:", cur.fetchone()[0])
        admin.close()
    return report("pg-lock", rows)


if __name__ == "__main__":
    sys.exit(main())
