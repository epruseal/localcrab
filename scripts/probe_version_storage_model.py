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
HOUR = 3_600_000_000
DAY = 24 * HOUR
# 2026-01-01T00:00:00+09:00 in UTC microseconds.
JAN1 = 1_767_193_200_000_000
PROTECTED_DELETE_MARKER = "version_delete_marker"
REASONS = ("version_content_immutable", "version_history_immutable", "version_owner_mismatch",
           "version_edge_endpoint_mismatch")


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
        f"CHECK ({k} IS NOT NULL OR ({us} IS NULL AND {hi} IS NULL)), "
        f"CHECK ({k} IS NULL OR {k} <> 'value' OR ({us} IS NOT NULL AND {hi} IS NULL)), "
        f"CHECK ({k} IS NULL OR {k} <> 'uncertain' OR ({us} IS NOT NULL AND {hi} IS NOT NULL "
        f"AND {hi} > {us})), "
        f"CHECK ({k} IS NULL OR {k} NOT IN ('unknown', 'unbounded') OR ({us} IS NULL AND {hi} IS NULL)), "
    )


def ddl(dialect: str, prefix: str = "") -> list[str]:
    """The proposed tables plus stub graph_nodes, graph_edges, doc_sources and (PostgreSQL) vectors."""
    p = prefix
    integer = "BIGINT" if dialect == "pg" else "INTEGER"
    js = "JSONB" if dialect == "pg" else "TEXT"
    ix = "" if dialect == "pg" else p  # PostgreSQL index names take no schema prefix.
    kinds = "('value', 'uncertain', 'unknown', 'unbounded')"
    # Design 5.2: every reference to record_tx is checked at COMMIT, so record_tx gets one INSERT
    # with the final record time and is never updated.
    rtx = f"REFERENCES {p}record_tx(seq) DEFERRABLE INITIALLY DEFERRED"
    states = (
        f"CREATE TABLE {p}version_states ("
        f"version_id TEXT NOT NULL REFERENCES {p}versions(version_id), "
        f"recorded_from_seq {integer} NOT NULL {rtx}, "
        f"recorded_to_seq {integer} {rtx}, "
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
        + "CHECK (event_kind IS NOT NULL OR (event_us IS NULL AND event_end_us IS NULL)), "
        "CHECK (event_kind IS NULL OR event_kind <> 'value' OR (event_us IS NOT NULL "
        "AND event_end_us IS NOT NULL AND event_end_us > event_us)), "
        "CHECK (event_kind IS NULL OR event_kind <> 'unknown' "
        "OR (event_us IS NULL AND event_end_us IS NULL)), "
        "CHECK (valid_from_kind IS NULL OR valid_to_kind IS NULL OR valid_from_kind <> 'value' "
        "OR valid_to_kind <> 'value' OR valid_from_us < valid_to_us))"
    )
    stmts = [
        f"CREATE TABLE {p}graph_nodes (node_id TEXT PRIMARY KEY, properties {js} NOT NULL)",
        f"CREATE TABLE {p}graph_edges (from_id TEXT NOT NULL, relation TEXT NOT NULL, to_id TEXT NOT NULL, "
        f"properties {js} NOT NULL, PRIMARY KEY (from_id, relation, to_id))",
        f"CREATE TABLE {p}doc_sources (source_id TEXT PRIMARY KEY, text TEXT NOT NULL, metadata {js} NOT NULL)",
        f"CREATE TABLE {p}{PROTECTED_DELETE_MARKER} (pack_id TEXT PRIMARY KEY)",
        f"CREATE TABLE {p}record_clock (id {integer} PRIMARY KEY CHECK (id = 1), epoch TEXT NOT NULL, "
        f"last_seq {integer} NOT NULL, last_recorded_us {integer} NOT NULL)",
        f"CREATE TABLE {p}record_tx (seq {integer} PRIMARY KEY, recorded_us {integer} NOT NULL UNIQUE)",
        f"CREATE TABLE {p}logical_targets ("
        f"logical_id TEXT PRIMARY KEY REFERENCES {p}graph_nodes(node_id), pack_id TEXT NOT NULL, "
        "axis_kind TEXT NOT NULL CHECK (axis_kind IN ('valid', 'event')), "
        f"first_recorded_seq {integer} NOT NULL {rtx}, "
        "UNIQUE (logical_id, pack_id))",
        f"CREATE TABLE {p}result_units ("
        f"logical_id TEXT NOT NULL REFERENCES {p}logical_targets(logical_id), "
        "jurisdiction TEXT NOT NULL, time_zone TEXT, PRIMARY KEY (logical_id, jurisdiction))",
        f"CREATE TABLE {p}versions (version_id TEXT PRIMARY KEY, logical_id TEXT NOT NULL, "
        "pack_id TEXT NOT NULL, jurisdiction TEXT NOT NULL, source_key TEXT NOT NULL, "
        "parallel_key TEXT NOT NULL, version_key TEXT NOT NULL, "
        f"first_recorded_seq {integer} NOT NULL {rtx}, "
        f"FOREIGN KEY (logical_id, pack_id) REFERENCES {p}logical_targets(logical_id, pack_id) "
        "ON UPDATE CASCADE, "
        f"FOREIGN KEY (logical_id, jurisdiction) REFERENCES {p}result_units(logical_id, jurisdiction), "
        "UNIQUE (logical_id, jurisdiction, source_key, parallel_key, version_key))",
        f"CREATE TABLE {p}content_revisions ("
        f"content_id TEXT PRIMARY KEY REFERENCES {p}graph_nodes(node_id), "
        f"version_id TEXT NOT NULL REFERENCES {p}versions(version_id), "
        "content_digest TEXT NOT NULL, body_digest TEXT NOT NULL, "
        f"first_recorded_seq {integer} NOT NULL {rtx}, "
        "UNIQUE (version_id, content_digest), UNIQUE (content_id, version_id))",
        f"CREATE TABLE {p}content_sources ("
        f"content_id TEXT NOT NULL REFERENCES {p}content_revisions(content_id), "
        f"ordinal {integer} NOT NULL CHECK (ordinal >= 0), "
        "role TEXT NOT NULL CHECK (role IN ('body', 'chunk')), "
        f"source_id TEXT NOT NULL UNIQUE REFERENCES {p}doc_sources(source_id), "
        "text_digest TEXT NOT NULL, "
        "PRIMARY KEY (content_id, ordinal), CHECK ((role = 'body') = (ordinal = 0)))",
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
    ]
    if dialect == "pg":
        # sqlite-vec vec0 takes no triggers; the PostgreSQL vector table is an ordinary table (R6).
        stmts.append(f"CREATE TABLE {p}vectors (node_id TEXT PRIMARY KEY, document TEXT NOT NULL, "
                     "metadata JSONB NOT NULL)")
    return stmts + triggers(dialect, p)


def _rules(dialect: str, p: str) -> list[tuple[str, str, str, str, str]]:
    """(name, table, event, condition, error) for the representative triggers of design 8.1."""
    if dialect == "sqlite":
        d = "IS NOT"

        def pack(c):
            return f"json_extract({c}, '$.pack_id')"

        def nopack(c):
            return f"json_remove({c}, '$.pack_id')"
    else:
        d = "IS DISTINCT FROM"

        def pack(c):
            return f"({c}->>'pack_id')"

        def nopack(c):
            # JSONB equality treats 1 and 1.0 as equal, but the content digest does not (B1 of
            # round 3). The text form of jsonb keeps the numeric scale, so compare the text bytes.
            return f"({c} - 'pack_id')::text"

    def is_content(ref):
        return f"EXISTS (SELECT 1 FROM {p}content_revisions WHERE content_id = {ref})"

    def is_source(ref):
        return f"EXISTS (SELECT 1 FROM {p}content_sources WHERE source_id = {ref})"

    def version_pack(ref):
        return f"(SELECT pack_id FROM {p}versions WHERE version_id = {ref})"

    def source_pack(ref):
        return (f"(SELECT v.pack_id FROM {p}content_sources cs JOIN {p}content_revisions r "
                f"ON r.content_id = cs.content_id JOIN {p}versions v ON v.version_id = r.version_id "
                f"WHERE cs.source_id = {ref})")

    def node_pack(ref):
        return (f"COALESCE((SELECT v.pack_id FROM {p}content_revisions r JOIN {p}versions v "
                f"ON v.version_id = r.version_id WHERE r.content_id = {ref}), "
                f"(SELECT t.pack_id FROM {p}logical_targets t WHERE t.logical_id = {ref}))")

    marker = (f"EXISTS (SELECT 1 FROM {p}{PROTECTED_DELETE_MARKER} m JOIN {p}versions v "
              "ON v.pack_id = m.pack_id WHERE v.version_id = OLD.version_id)")
    imm, hist = "version_content_immutable", "version_history_immutable"
    own, endp = "version_owner_mismatch", "version_edge_endpoint_mismatch"
    rules = [
        ("src_upd", "doc_sources", "UPDATE",
         f"{is_source('OLD.source_id')} AND (NEW.source_id {d} OLD.source_id OR NEW.text {d} OLD.text "
         f"OR {nopack('NEW.metadata')} {d} {nopack('OLD.metadata')})", imm),
        ("src_own", "doc_sources", "UPDATE",
         f"{is_source('OLD.source_id')} AND {pack('NEW.metadata')} {d} {source_pack('OLD.source_id')}", own),
        ("src_del", "doc_sources", "DELETE", is_source("OLD.source_id"), imm),
        ("node_upd", "graph_nodes", "UPDATE",
         f"{is_content('OLD.node_id')} AND (NEW.node_id {d} OLD.node_id "
         f"OR {nopack('NEW.properties')} {d} {nopack('OLD.properties')})", imm),
        ("node_own", "graph_nodes", "UPDATE",
         f"{node_pack('OLD.node_id')} IS NOT NULL AND {pack('NEW.properties')} {d} {node_pack('OLD.node_id')}",
         own),
        ("edge_ins", "graph_edges", "INSERT", is_content("NEW.from_id"), imm),
        ("edge_upd", "graph_edges", "UPDATE",
         f"({is_content('OLD.from_id')} OR {is_content('NEW.from_id')}) AND (NEW.from_id {d} OLD.from_id "
         f"OR NEW.relation {d} OLD.relation OR NEW.to_id {d} OLD.to_id "
         f"OR {nopack('NEW.properties')} {d} {nopack('OLD.properties')})", imm),
        ("edge_own", "graph_edges", "UPDATE",
         f"{is_content('OLD.from_id')} AND {pack('NEW.properties')} {d} {node_pack('OLD.from_id')}", own),
        ("edge_del", "graph_edges", "DELETE", is_content("OLD.from_id"), imm),
        ("rev_own", "content_revisions", "INSERT",
         f"(SELECT {pack('n.properties')} FROM {p}graph_nodes n WHERE n.node_id = NEW.content_id) "
         f"{d} {version_pack('NEW.version_id')}", own),
        ("rev_endpoint", "content_revisions", "INSERT",
         f"EXISTS (SELECT 1 FROM {p}graph_edges e LEFT JOIN {p}graph_nodes n ON n.node_id = e.to_id "
         f"WHERE e.from_id = NEW.content_id AND (n.node_id IS NULL "
         f"OR {pack('n.properties')} {d} {version_pack('NEW.version_id')} "
         f"OR {pack('e.properties')} {d} {version_pack('NEW.version_id')}))", endp),
        ("target_own", "logical_targets", "INSERT",
         f"EXISTS (SELECT 1 FROM {p}graph_nodes n WHERE n.node_id = NEW.logical_id "
         f"AND {pack('n.properties')} {d} NEW.pack_id)", own),
        ("evidence_own", "state_evidence", "INSERT",
         f"{is_source('NEW.source_id')} AND {source_pack('NEW.source_id')} {d} "
         f"{version_pack('NEW.version_id')}", own),
        # N4 of round 3: rows of a revision or a state are added only by the transaction that
        # created it. record_clock.last_seq is the seq of the open writer under the clock row lock.
        ("src_seq", "content_sources", "INSERT",
         f"(SELECT first_recorded_seq FROM {p}content_revisions WHERE content_id = NEW.content_id) "
         f"{d} (SELECT last_seq FROM {p}record_clock WHERE id = 1)", imm),
        ("evidence_seq", "state_evidence", "INSERT",
         f"NEW.recorded_from_seq {d} (SELECT last_seq FROM {p}record_clock WHERE id = 1)", hist),
        ("state_upd", "version_states", "UPDATE",
         f"OLD.recorded_to_seq IS NOT NULL OR NEW.recorded_to_seq IS NULL "
         f"OR NEW.version_id {d} OLD.version_id OR NEW.recorded_from_seq {d} OLD.recorded_from_seq "
         f"OR NEW.content_id {d} OLD.content_id OR NEW.state_digest {d} OLD.state_digest "
         f"OR NEW.core_from_us {d} OLD.core_from_us OR NEW.core_to_us {d} OLD.core_to_us", hist),
        ("state_del", "version_states", "DELETE", f"NOT {marker}", hist),
        ("rtx_upd", "record_tx", "UPDATE", "1 = 1", hist),
        ("rtx_del", "record_tx", "DELETE", "1 = 1", hist),
    ]
    if dialect == "pg":
        rules += [
            ("vec_upd", "vectors", "UPDATE",
             f"{is_source('OLD.node_id')} AND (NEW.node_id {d} OLD.node_id OR NEW.document {d} OLD.document "
             f"OR {nopack('NEW.metadata')} {d} {nopack('OLD.metadata')})", imm),
            ("vec_own", "vectors", "UPDATE",
             f"{is_source('OLD.node_id')} AND {pack('NEW.metadata')} {d} {source_pack('OLD.node_id')}", own),
            ("vec_del", "vectors", "DELETE", is_source("OLD.node_id"), imm),
        ]
    return rules


def triggers(dialect: str, p: str) -> list[str]:
    out = []
    for name, table, event, cond, err in _rules(dialect, p):
        if dialect == "sqlite":
            out.append(f"CREATE TRIGGER {p}trg_{name} BEFORE {event} ON {p}{table} WHEN {cond} "
                       f"BEGIN SELECT RAISE(ABORT, '{err}'); END")
        else:
            out.append(f"CREATE FUNCTION {p}fn_{name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                       f"IF {cond} THEN RAISE EXCEPTION '{err}'; END IF; "
                       "IF TG_OP = 'DELETE' THEN RETURN OLD; END IF; RETURN NEW; END $$")
            out.append(f"CREATE TRIGGER trg_{name} BEFORE {event} ON {p}{table} "
                       f"FOR EACH ROW EXECUTE FUNCTION {p}fn_{name}()")
    return out


def core(fk, f, fhi, tk, t):
    start = {"value": f, "uncertain": fhi, "unbounded": MIN_US}.get(fk)
    end = {"value": t, "uncertain": t, "unbounded": MAX_US}.get(tk)
    if start is None or end is None or start >= end:
        return None, None
    return start, end


class OverlapRejectedError(Exception):
    """The commit-time overlap check refused the transaction."""


class DigestMismatchError(Exception):
    """The digest of the stored rows differs from the candidate digest of the input."""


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
    def alloc(self) -> int:
        """Take the clock row before any version write. The row lock serializes writers."""
        seq = self.exec("UPDATE {p}record_clock SET last_seq = last_seq + 1 WHERE id = 1 "
                        "RETURNING last_seq").fetchone()[0]
        self._pending = seq
        return seq

    def stamp(self, now_us: int) -> int:
        """Just before COMMIT: fix the record time once and insert the record_tx row once."""
        rec = self.exec(
            f"UPDATE {{p}}record_clock SET last_recorded_us = {self.greatest}(?, last_recorded_us + 1) "
            "WHERE id = 1 RETURNING last_recorded_us", (now_us,)).fetchone()[0]
        self.exec("INSERT INTO {p}record_tx (seq, recorded_us) VALUES (?, ?)", (self._pending, rec))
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

    def point_recorded(self, logical_id: str, b: int, mask: bool = True, jur: str = "KR"):
        """Point query with the recorded period. Design 5.3: an end after the bound reads as open."""
        rows = self.exec(
            "SELECT s.version_id, s.recorded_from_seq, s.recorded_to_seq FROM {p}versions v "
            "JOIN {p}version_states s ON s.version_id = v.version_id WHERE v.logical_id = ? "
            "AND v.jurisdiction = ? AND s.recorded_from_seq <= ? "
            "AND (s.recorded_to_seq IS NULL OR s.recorded_to_seq > ?) ORDER BY s.version_id",
            (logical_id, jur, b, b)).fetchall()
        if not mask:
            return [tuple(r) for r in rows]
        return [(v, f, None if t is None or t > b else t) for v, f, t in rows]

    def history(self, logical_id: str, b: int, jur: str = "KR"):
        rows = self.exec(
            "SELECT s.version_id, s.recorded_from_seq, s.recorded_to_seq FROM {p}versions v "
            "JOIN {p}version_states s ON s.version_id = v.version_id WHERE v.logical_id = ? "
            "AND v.jurisdiction = ? AND s.recorded_from_seq <= ? "
            "ORDER BY s.version_id, s.recorded_from_seq", (logical_id, jur, b)).fetchall()
        return [(v, f, None if t is None or t > b else t) for v, f, t in rows]

    def interval(self, logical_id: str, b: int, q0: int, q1: int, jur: str = "KR"):
        """Versions whose definite core meets the query interval [q0, q1) at bound b."""
        return [r[0] for r in self.exec(
            "SELECT s.version_id FROM {p}versions v JOIN {p}version_states s "
            "ON s.version_id = v.version_id WHERE v.logical_id = ? AND v.jurisdiction = ? "
            "AND s.recorded_from_seq <= ? AND (s.recorded_to_seq IS NULL OR s.recorded_to_seq > ?) "
            "AND s.core_from_us < ? AND s.core_to_us > ? ORDER BY s.version_id",
            (logical_id, jur, b, b, q1, q0)).fetchall()]

    OVERLAP_SQL = (
        "WITH cur AS (SELECT v.source_key, v.parallel_key, s.version_id, s.core_from_us AS f, "
        "s.core_to_us AS t FROM {p}version_states s JOIN {p}versions v ON v.version_id = s.version_id "
        "WHERE s.recorded_to_seq IS NULL AND s.core_from_us IS NOT NULL "
        "AND v.logical_id = ? AND v.jurisdiction = ?), "
        "ordered AS (SELECT version_id, f, MAX(t) OVER (PARTITION BY source_key, parallel_key "
        "ORDER BY f, version_id ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prev_t FROM cur) "
        "SELECT version_id FROM ordered WHERE prev_t > f ORDER BY version_id")

    def overlap(self, logical_id: str, jurisdiction: str = "KR"):
        return self.exec(self.OVERLAP_SQL, (logical_id, jurisdiction)).fetchall()

    def check_overlap(self, logical_id: str) -> None:
        rows = self.overlap(logical_id)
        if rows:
            raise OverlapRejectedError("version_period_overlap " + repr(sorted(r[0] for r in rows)))

    def crossing_evidence(self, logical_ids: list[str]) -> int:
        """Design 10.2: evidence rows that cross the boundary of a selected target set (R5)."""
        marks = ", ".join("?" for _ in logical_ids)
        sql = ("SELECT COUNT(*) FROM {p}state_evidence e JOIN {p}versions sv ON sv.version_id = e.version_id "
               "JOIN {p}content_sources cs ON cs.source_id = e.source_id "
               "JOIN {p}content_revisions r ON r.content_id = cs.content_id "
               "JOIN {p}versions ov ON ov.version_id = r.version_id "
               f"WHERE (CASE WHEN sv.logical_id IN ({marks}) THEN 1 ELSE 0 END) "
               f"<> (CASE WHEN ov.logical_id IN ({marks}) THEN 1 ELSE 0 END)")
        return self.exec(sql, tuple(logical_ids) * 2).fetchone()[0]

    # -- writers -----------------------------------------------------------------
    def node(self, node_id, pack):
        self.exec("INSERT INTO {p}graph_nodes VALUES (?, ?)", (node_id, self.js({"pack_id": pack})))

    def target(self, lid, pack, seq, jur="KR", tz="Asia/Seoul", axis="valid"):
        """The logical target graph node always exists and has the target's pack (design 8, R4)."""
        if self.exec("SELECT 1 FROM {p}graph_nodes WHERE node_id = ?", (lid,)).fetchone() is None:
            self.node(lid, pack)
        self.exec("INSERT INTO {p}logical_targets VALUES (?, ?, ?, ?)", (lid, pack, axis, seq))
        self.exec("INSERT INTO {p}result_units VALUES (?, ?, ?)", (lid, jur, tz))

    def _decode(self, value) -> dict:
        return value if isinstance(value, dict) else json.loads(value)

    def version(self, vid, lid, pack, seq, source="src-X", parallel="", jur="KR", chunks=1,
                text="body", edges=(), node_extra=None, edge_extra=None):
        """Design 7.2 step 6: node, edges, vectors, sources, then the revision row.

        The candidate digest comes from the input. Just before registration the
        digest is computed again from the stored rows; a difference rolls back.
        """
        self.exec("INSERT INTO {p}versions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  (vid, lid, pack, jur, source, parallel, vid, seq))
        cid = "vc:" + vid
        props = {"pack_id": pack, "title": "t", **(node_extra or {})}
        eprops = {"pack_id": pack, **(edge_extra or {})}
        parts = [f"{text} part {i}" for i in range(chunks)]
        cand_edges = [(r, t, _content_props(eprops)) for r, t in edges]
        candidate = content_digest("Article", props, text, parts, cand_edges)
        self.exec("INSERT INTO {p}graph_nodes VALUES (?, ?)", (cid, self.js(props)))
        for relation, to_id in edges:
            self.exec("INSERT INTO {p}graph_edges VALUES (?, ?, ?, ?)", (cid, relation, to_id, self.js(eprops)))
        stored_props = self._decode(self.exec("SELECT properties FROM {p}graph_nodes WHERE node_id = ?",
                                              (cid,)).fetchone()[0])
        stored_edges = [(r, t, _content_props(self._decode(pr))) for r, t, pr in self.exec(
            "SELECT relation, to_id, properties FROM {p}graph_edges WHERE from_id = ?", (cid,)).fetchall()]
        if content_digest("Article", stored_props, text, parts, stored_edges) != candidate:
            raise DigestMismatchError("version_digest_mismatch")
        rows = [(cid if i == 0 else f"{cid}#{i}", body) for i, body in enumerate([text] + parts)]
        for sid, body in rows:
            if self.dialect == "pg":  # Design 7.2: vector first, then source, like load_chunks (R8).
                self.exec("INSERT INTO {p}vectors VALUES (?, ?, ?)", (sid, body, self.js({"pack_id": pack})))
            self.exec("INSERT INTO {p}doc_sources VALUES (?, ?, ?)", (sid, body, self.js({"pack_id": pack})))
        self.exec("INSERT INTO {p}content_revisions VALUES (?, ?, ?, ?, ?)",
                  (cid, vid, candidate, body_digest("Article", props, text), seq))
        for i, (sid, body) in enumerate(rows):
            self.exec("INSERT INTO {p}content_sources VALUES (?, ?, ?, ?, ?)",
                      (cid, i, "body" if i == 0 else "chunk", sid,
                       hashlib.sha256(body.encode("utf-8")).hexdigest()))
        return cid

    def state(self, vid, cid, seq, fk, f, tk, t, fhi=None, end_kind=None, never=0):
        cf, ct = (None, None) if never else core(fk, f, fhi, tk, t)
        self.exec(
            "INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id, state_digest, "
            "never_effective, valid_from_kind, valid_from_us, valid_from_hi_us, valid_to_kind, valid_to_us, "
            "end_kind, core_from_us, core_to_us) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (vid, seq, cid, f"s-{vid}-{seq}", never, fk, f, fhi, tk, t, end_kind, cf, ct))

    def evidence(self, vid, seq, source_id, purpose="condition", ordinal=0):
        self.exec("INSERT INTO {p}state_evidence (version_id, recorded_from_seq, purpose, ordinal, source_id) "
                  "VALUES (?, ?, ?, ?, ?)", (vid, seq, purpose, ordinal, source_id))

    def close(self, vid, seq):
        self.exec("UPDATE {p}version_states SET recorded_to_seq = ? WHERE version_id = ? "
                  "AND recorded_to_seq IS NULL", (seq, vid))

    def move_target(self, lid, target_pack):
        """Design 10.2: move one logical target with every row it owns."""
        pj = self.js({"pack_id": target_pack})
        self.exec("UPDATE {p}logical_targets SET pack_id = ? WHERE logical_id = ?", (target_pack, lid))
        self.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = ?", (pj, lid))
        cids = [r[0] for r in self.exec("SELECT r.content_id FROM {p}content_revisions r JOIN {p}versions v "
                                        "ON v.version_id = r.version_id WHERE v.logical_id = ?",
                                        (lid,)).fetchall()]
        for cid in cids:
            self.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = ?",
                      (self.js({"pack_id": target_pack, "title": "t"}), cid))
            self.exec("UPDATE {p}graph_edges SET properties = ? WHERE from_id = ?", (pj, cid))
            for (sid,) in self.exec("SELECT source_id FROM {p}content_sources WHERE content_id = ?",
                                    (cid,)).fetchall():
                self.exec("UPDATE {p}doc_sources SET metadata = ? WHERE source_id = ?", (pj, sid))
                if self.dialect == "pg":
                    self.exec("UPDATE {p}vectors SET metadata = ? WHERE node_id = ?", (pj, sid))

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
        self.exec(f"DELETE FROM {{p}}content_sources WHERE content_id IN ({sub_c})", (pack,))
        self.exec(f"DELETE FROM {{p}}content_revisions WHERE version_id IN ({sub_v})", (pack,))
        self.exec("DELETE FROM {p}versions WHERE pack_id = ?", (pack,))
        lids = [r[0] for r in self.exec("SELECT logical_id FROM {p}logical_targets WHERE pack_id = ?",
                                        (pack,)).fetchall()]
        for lid in lids:
            self.exec("DELETE FROM {p}result_units WHERE logical_id = ?", (lid,))
        self.exec("DELETE FROM {p}logical_targets WHERE pack_id = ?", (pack,))
        for sid in sources:
            if self.dialect == "pg":
                self.exec("DELETE FROM {p}vectors WHERE node_id = ?", (sid,))
            self.exec("DELETE FROM {p}doc_sources WHERE source_id = ?", (sid,))
        for cid in owned:
            self.exec("DELETE FROM {p}graph_edges WHERE from_id = ?", (cid,))
            self.exec("DELETE FROM {p}graph_nodes WHERE node_id = ?", (cid,))
        for lid in lids:
            self.exec("DELETE FROM {p}graph_nodes WHERE node_id = ?", (lid,))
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
            db.commit()  # Deferred foreign keys are checked here (design 5.2, R1).
        except (OverlapRejectedError, DigestMismatchError) as exc:
            db.rollback()
            result = "rejected-by-check: " + str(exc).split(" ")[0]
        except errors as exc:
            db.rollback()
            text = str(exc).strip().splitlines()[0]
            # psycopg2 raises subclasses (UniqueViolation, CheckViolation). Report the common base name.
            fallback = "IntegrityError" if "IntegrityError" in [c.__name__ for c in type(exc).__mro__] \
                else type(exc).__name__
            reason = next((w for w in REASONS if w in text), fallback)
            result = "rejected-by-db: " + reason
        out.append((name, str(result), expected))

    def note(name: str, expected: str, observed) -> None:
        out.append((name, str(observed), expected))

    # E-03: A and B at t1. One transaction at t2 moves the boundary to Aug 1.
    def e03_t1():
        s = db.alloc()
        db.target("L-3", "pk-a", s)
        ca = db.version("A", "L-3", "pk-a", s)
        cb = db.version("B", "L-3", "pk-a", s, text="body-b")
        db.state("A", ca, s, "value", day(0), "value", day(181))
        db.state("B", cb, s, "value", day(181), "unbounded", None)
        db.check_overlap("L-3")
        db.stamp(tick())
        return "ok"

    case("E-03 setup t1", "ok", e03_t1)
    t1_us = clock["now"]
    b1_before = db.resolve(t1_us, clock["now"])
    rec_before = db.point_recorded("L-3", b1_before)
    raw_before = db.point_recorded("L-3", b1_before, mask=False)

    def e03_t2():
        s = db.alloc()
        db.close("A", s)
        db.state("A", "vc:A", s, "value", day(0), "value", day(212))
        mid = len(db.overlap("L-3"))
        db.close("B", s)
        db.state("B", "vc:B", s, "value", day(212), "unbounded", None)
        end = len(db.overlap("L-3"))
        db.check_overlap("L-3")
        db.stamp(tick())
        return f"overlap mid={mid} at-commit={end}"

    case("E-03 correction t2 in one transaction", "overlap mid=1 at-commit=0", e03_t2)
    b1 = db.resolve(t1_us, clock["now"])
    bnow = db.resolve(None, clock["now"])
    note("E-03 point known=t1 (A ends Jul 1)", repr([("A", day(181)), ("B", None)]),
         repr([tuple(r) for r in db.point("L-3", b1)]))
    note("E-03 point known omitted (A ends Aug 1)", repr([("A", day(212)), ("B", None)]),
         repr([tuple(r) for r in db.point("L-3", bnow)]))
    # R2: the recorded period in point and time-series answers hides ends after the bound.
    note("R2 point known=t1: recorded periods equal before and after the correction (masked)", "True",
         db.point_recorded("L-3", b1) == rec_before)
    note("R2 control: without the mask the later correction shows", "False",
         db.point_recorded("L-3", b1, mask=False) == raw_before)
    hist_now = db.history("L-3", bnow)
    hist_t1 = db.history("L-3", b1)
    note("E-03 full history known omitted: items, closed", "4 items, 2 closed",
         f"{len(hist_now)} items, {sum(1 for r in hist_now if r[2] is not None)} closed")
    note("E-03 full history known=t1: items, closed (masked)", "2 items, 0 closed",
         f"{len(hist_t1)} items, {sum(1 for r in hist_t1 if r[2] is not None)} closed")
    note("known_at before the first record gives bound 0", "0", db.resolve(JAN1, clock["now"]))

    def same_source_overlap():
        s = db.alloc()
        cid = db.version("A2", "L-3", "pk-a", s, text="body-a2")
        db.state("A2", cid, s, "value", day(100), "value", day(300))
        db.check_overlap("L-3")
        db.stamp(tick())
        return "accepted"

    case("E-08 same source definite overlap", "rejected-by-check: version_period_overlap", same_source_overlap)

    def other_source():
        s = db.alloc()
        cid = db.version("Ap", "L-3", "pk-a", s, source="src-Y", text="body-ap")
        db.state("Ap", cid, s, "value", day(0), "unbounded", None)
        db.check_overlap("L-3")
        db.stamp(tick())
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
        s = db.alloc()
        cid = db.version("U", "L-3", "pk-a", s, text="body-u")
        db.state("U", cid, s, "unknown", None, "unbounded", None)
        db.check_overlap("L-3")
        db.stamp(tick())
        return "accepted"

    case("E-07 unknown start in the same unit", "accepted", unknown_start)

    def t25_single():
        s = db.alloc()
        db.target("L-9", "pk-a", s)
        cid = db.version("M", "L-9", "pk-a", s, text="m", edges=[("CITES", "L-3")])
        db.state("M", cid, s, "uncertain", day(59), "value", day(73), fhi=day(90))
        c2 = db.version("P", "L-9", "pk-a", s, text="p")
        db.state("P", c2, s, "value", day(0), "value", day(75))
        db.check_overlap("L-9")
        db.stamp(tick())
        core_m = db.exec("SELECT core_from_us FROM {p}version_states WHERE version_id = 'M'").fetchone()[0]
        return f"accepted, core of M={core_m}"

    case("T-25 uncertain start and definite end in one version (edge to a same-pack node written "
         "before registration)", "accepted, core of M=None", t25_single)

    def two_current():
        s = db.alloc()
        db.state("B", "vc:B", s, "value", day(212), "unbounded", None)
        db.stamp(tick())
        return "accepted"

    case("two current states of one version", "rejected-by-db: IntegrityError", two_current)

    def foreign_content():
        s = db.alloc()
        db.close("A", s)
        db.state("A", "vc:B", s, "value", day(0), "value", day(212))
        db.stamp(tick())
        return "accepted"

    case("state points at content of another version", "rejected-by-db: IntegrityError", foreign_content)

    def pack_mismatch():
        s = db.alloc()
        db.version("X", "L-3", "pk-b", s, text="x")
        db.stamp(tick())
        return "accepted"

    case("version pack differs from logical target pack", "rejected-by-db: IntegrityError", pack_mismatch)

    def evidence_not_content():
        s = db.alloc()
        db.exec("INSERT INTO {p}doc_sources VALUES ('plain-source', 'x', '{}')")
        db.close("B", s)
        db.state("B", "vc:B", s, "value", day(212), "unbounded", None)
        db.evidence("B", s, "plain-source", purpose="valid_from")
        db.stamp(tick())
        return "accepted"

    case("evidence points at a source that no revision owns", "rejected-by-db: IntegrityError",
         evidence_not_content)

    def overwrite_text():
        db.exec("UPDATE {p}doc_sources SET text = 'changed' WHERE source_id = 'vc:A#1'")
        return "accepted"

    case("overwrite the text of a revision chunk (re-ingest)", "rejected-by-db: version_content_immutable",
         overwrite_text)

    def overwrite_meta():
        db.exec("UPDATE {p}doc_sources SET metadata = ? WHERE source_id = 'vc:A#1'",
                (db.js({"pack_id": "pk-a", "document_id": "other"}),))
        return "accepted"

    case("R12 change revision source metadata other than pack_id", "rejected-by-db: version_content_immutable",
         overwrite_meta)

    def delete_source():
        db.exec("DELETE FROM {p}doc_sources WHERE source_id = 'vc:A'")
        return "accepted"

    case("delete a revision body source (finalize)", "rejected-by-db: version_content_immutable", delete_source)

    def move_source_owner():
        db.exec("UPDATE {p}doc_sources SET metadata = ? WHERE source_id = 'vc:A#1'", (db.js({"pack_id": "pk-z"}),))
        return "accepted"

    case("R8 move only one revision source to a pack other than its version",
         "rejected-by-db: version_owner_mismatch", move_source_owner)

    def change_node():
        db.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = 'vc:A'",
                (db.js({"pack_id": "pk-a", "title": "other"}),))
        return "accepted"

    case("change a revision node property", "rejected-by-db: version_content_immutable", change_node)

    def move_node_owner():
        db.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = 'vc:A'",
                (db.js({"pack_id": "pk-z", "title": "t"}),))
        return "accepted"

    case("R8 move only one revision node to a pack other than its version",
         "rejected-by-db: version_owner_mismatch", move_node_owner)

    def delete_edge():
        db.exec("DELETE FROM {p}graph_edges WHERE to_id = 'L-3'")
        return "accepted"

    case("cascade delete of a content edge (target node delete)", "rejected-by-db: version_content_immutable",
         delete_edge)

    # R3: the outgoing edge set of a registered revision is frozen in the database.
    def add_edge():
        db.exec("INSERT INTO {p}graph_edges VALUES ('vc:M', 'CITES', 'L-9', ?)", (db.js({"pack_id": "pk-a"}),))
        return "accepted"

    case("R3 add one new edge from a registered revision node", "rejected-by-db: version_content_immutable",
         add_edge)

    def add_edges_bulk():
        pj = db.js({"pack_id": "pk-a"})
        db.exec("INSERT INTO {p}graph_edges VALUES ('L-9', 'HAS', 'L-3', ?), ('vc:M', 'SEE', 'L-3', ?)", (pj, pj))
        return "accepted"

    case("R3 bulk insert with one edge from a registered revision node",
         "rejected-by-db: version_content_immutable", add_edges_bulk)

    def add_plain_edge():
        db.exec("INSERT INTO {p}graph_edges VALUES ('L-9', 'HAS', 'L-3', ?)", (db.js({"pack_id": "pk-a"}),))
        return "accepted"

    case("R3 control: a structure edge between logical targets", "accepted", add_plain_edge)

    def change_edge():
        db.exec("UPDATE {p}graph_edges SET relation = 'REFERS' WHERE from_id = 'vc:M'")
        return "accepted"

    case("R3 R12 change the relation of a content edge", "rejected-by-db: version_content_immutable",
         change_edge)
    stored = db.exec("SELECT content_digest FROM {p}content_revisions WHERE content_id = 'vc:M'").fetchone()[0]
    actual = [(r, t, _content_props(db._decode(pr))) for r, t, pr in
              db.exec("SELECT relation, to_id, properties FROM {p}graph_edges WHERE from_id = 'vc:M'")]
    note("R3 stored content_digest matches the actual outgoing edge rows", "True",
         stored == content_digest("Article", {"pack_id": "pk-a", "title": "t"}, "m", ["m part 0"], actual))

    # B1 (round 3): a number written as 1 and as 1.0 gives different digest bytes. JSONB equality
    # treats them as equal, so the PostgreSQL trigger compares the text form.
    def weighted():
        s = db.alloc()
        cid = db.version("W", "L-9", "pk-a", s, source="src-W", text="w", edges=[("CITES", "L-3")],
                         node_extra={"weight": 1}, edge_extra={"weight": 1})
        db.state("W", cid, s, "unknown", None, "unbounded", None)
        db.stamp(tick())
        return "accepted"

    case("B1 setup: revision with integer node and edge properties (stored digest rechecked)", "accepted",
         weighted)
    one_point_zero = '{"pack_id": "pk-a", "title": "t", "weight": 1.0}'

    def node_int_to_float():
        db.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = 'vc:W'", (one_point_zero,))
        return "accepted"

    case("B1 change a revision node property from 1 to 1.0", "rejected-by-db: version_content_immutable",
         node_int_to_float)

    def edge_int_to_float():
        db.exec("UPDATE {p}graph_edges SET properties = ? WHERE from_id = 'vc:W'",
                ('{"pack_id": "pk-a", "weight": 1.0}',))
        return "accepted"

    case("B1 change a content edge property from 1 to 1.0", "rejected-by-db: version_content_immutable",
         edge_int_to_float)

    def same_representation():
        db.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = 'vc:W'",
                (db.js({"pack_id": "pk-a", "title": "t", "weight": 1}),))
        db.exec("UPDATE {p}graph_edges SET properties = ? WHERE from_id = 'vc:W'",
                (db.js({"pack_id": "pk-a", "weight": 1}),))
        return "accepted"

    case("B1 control: rewrite node and edge with the same representation", "accepted", same_representation)
    w_props = db._decode(db.exec("SELECT properties FROM {p}graph_nodes WHERE node_id = 'vc:W'").fetchone()[0])
    w_edges = [(r, t, _content_props(db._decode(pr))) for r, t, pr in
               db.exec("SELECT relation, to_id, properties FROM {p}graph_edges WHERE from_id = 'vc:W'")]
    w_stored = db.exec("SELECT content_digest FROM {p}content_revisions WHERE content_id = 'vc:W'").fetchone()[0]
    note("B1 digest recomputed from the stored rows equals the registered digest", "True",
         content_digest("Article", w_props, "w", ["w part 0"], w_edges) == w_stored)

    # N4 (round 3): a past revision or a past state gets no new rows.
    def chunk_to_past_revision():
        db.alloc()
        db.exec("INSERT INTO {p}doc_sources VALUES ('vc:W#9', 'late chunk', ?)", (db.js({"pack_id": "pk-a"}),))
        db.exec("INSERT INTO {p}content_sources VALUES ('vc:W', 9, 'chunk', 'vc:W#9', 'x')")
        db.stamp(tick())
        return "accepted"

    case("N4 add a chunk source to a revision of an earlier transaction",
         "rejected-by-db: version_content_immutable", chunk_to_past_revision)

    def evidence_to_past_state():
        s = db.alloc()
        past = db.exec("SELECT recorded_from_seq FROM {p}version_states WHERE version_id = 'W'").fetchone()[0]
        db.evidence("W", past, "vc:W")
        db.stamp(tick())
        return f"accepted (current seq {s})"

    case("N4 add evidence to a state of an earlier transaction", "rejected-by-db: version_history_immutable",
         evidence_to_past_state)

    # R4: logical target ownership in both write orders, and version edge endpoints.
    def target_foreign_node():
        s = db.alloc()
        db.node("N-Q", "pk-b")
        db.exec("INSERT INTO {p}logical_targets VALUES ('N-Q', 'pk-a', 'valid', ?)", (s,))
        db.stamp(tick())
        return "accepted"

    case("R4 register a logical target whose graph node is in another pack",
         "rejected-by-db: version_owner_mismatch", target_foreign_node)

    def target_no_node():
        s = db.alloc()
        db.exec("INSERT INTO {p}logical_targets VALUES ('N-none', 'pk-a', 'valid', ?)", (s,))
        db.stamp(tick())
        return "accepted"

    case("R4 register a logical target with no graph node", "rejected-by-db: IntegrityError", target_no_node)

    def take_target_node():
        db.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = 'L-3'", (db.js({"pack_id": "pk-b"}),))
        return "accepted"

    case("R4 another pack writes the logical target node after registration",
         "rejected-by-db: version_owner_mismatch", take_target_node)

    def delete_target_node():
        db.exec("DELETE FROM {p}graph_nodes WHERE node_id = 'L-9'")
        return "accepted"

    case("R4 delete a logical target node", "rejected-by-db: IntegrityError", delete_target_node)

    def b_pack_target():
        s = db.alloc()
        db.target("L-B5", "pk-b", s)
        cid = db.version("VB5", "L-B5", "pk-b", s, text="vb5")
        db.state("VB5", cid, s, "value", day(0), "unbounded", None)
        db.stamp(tick())
        return "accepted"

    case("R4 R5 control: a target in another pack", "accepted", b_pack_target)

    def edge_foreign_endpoint():
        s = db.alloc()
        cid = db.version("EF", "L-3", "pk-a", s, source="src-Z", text="ef", edges=[("CITES", "L-B5")])
        db.state("EF", cid, s, "value", day(0), "unbounded", None)
        db.stamp(tick())
        return "accepted"

    case("R4 version edge to a node of another pack", "rejected-by-db: version_edge_endpoint_mismatch",
         edge_foreign_endpoint)

    def edge_missing_endpoint():
        s = db.alloc()
        cid = db.version("EM", "L-3", "pk-a", s, source="src-Z", text="em", edges=[("CITES", "nowhere")])
        db.state("EM", cid, s, "value", day(0), "unbounded", None)
        db.stamp(tick())
        return "accepted"

    case("R4 version edge to a missing node", "rejected-by-db: version_edge_endpoint_mismatch",
         edge_missing_endpoint)

    # R5: evidence may cite another target of the same pack, never another pack.
    def evidence_same_pack():
        s = db.alloc()
        db.target("L-M5", "pk-a", s)
        cm = db.version("M5", "L-M5", "pk-a", s, text="supplementary provision")
        db.state("M5", cm, s, "value", day(0), "unbounded", None)
        db.target("L-E5", "pk-a", s)
        ce = db.version("E5", "L-E5", "pk-a", s, text="article")
        db.state("E5", ce, s, "value", day(0), "unbounded", None)
        db.evidence("E5", s, "vc:M5")
        db.stamp(tick())
        return "accepted"

    case("R5 E-10 evidence cites another target of the same pack", "accepted", evidence_same_pack)

    def evidence_other_pack():
        s = db.alloc()
        db.close("E5", s)
        db.state("E5", "vc:E5", s, "value", day(1), "unbounded", None)
        db.evidence("E5", s, "vc:VB5")
        db.stamp(tick())
        return "accepted"

    case("R5 evidence cites a source of another pack", "rejected-by-db: version_owner_mismatch",
         evidence_other_pack)
    note("R5 move closure: evidence crossing the selection {L-E5}", "1", db.crossing_evidence(["L-E5"]))
    note("R5 move closure: evidence crossing the selection {L-M5}", "1", db.crossing_evidence(["L-M5"]))
    note("R5 move closure: evidence crossing the selection {L-E5, L-M5}", "0",
         db.crossing_evidence(["L-E5", "L-M5"]))

    def never_without_end():
        s = db.alloc()
        cid = db.version("N", "L-3", "pk-a", s, text="n")
        db.exec("INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id, state_digest, "
                "never_effective) VALUES ('N', ?, ?, 'x', 1)", (s, cid))
        db.stamp(tick())
        return "accepted"

    case("never_effective with NULL end_kind", "rejected-by-db: IntegrityError", never_without_end)

    def never_with_value():
        s = db.alloc()
        cid = db.version("N2", "L-3", "pk-a", s, text="n2")
        db.exec("INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id, state_digest, "
                "never_effective, end_kind, valid_from_us) VALUES ('N2', ?, ?, 'x', 1, 'never_effective', ?)",
                (s, cid, day(5)))
        db.stamp(tick())
        return "accepted"

    case("R10 never_effective with NULL boundary kinds but a valid_from_us value",
         "rejected-by-db: IntegrityError", never_with_value)

    def never_ok():
        s = db.alloc()
        cid = db.version("N3", "L-3", "pk-a", s, source="src-N", text="n3")
        db.exec("INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id, state_digest, "
                "never_effective, end_kind) VALUES ('N3', ?, ?, 'x', 1, 'never_effective')", (s, cid))
        db.stamp(tick())
        return "accepted"

    case("R10 control: never_effective with every boundary column NULL", "accepted", never_ok)

    def event_without_end():
        s = db.alloc()
        db.target("E-1", "pk-a", s, jur="", tz=None, axis="event")
        cid = db.version("E1", "E-1", "pk-a", s, jur="", text="e")
        db.exec("INSERT INTO {p}version_states (version_id, recorded_from_seq, content_id, state_digest, "
                "event_kind, event_us) VALUES ('E1', ?, ?, 'x', 'value', ?)", (s, cid, day(1)))
        db.stamp(tick())
        return "accepted"

    case("event value with NULL event_end_us", "rejected-by-db: IntegrityError", event_without_end)

    def reversed_period():
        s = db.alloc()
        cid = db.version("R", "L-3", "pk-a", s, text="r")
        db.state("R", cid, s, "value", day(181), "value", day(151))
        db.stamp(tick())
        return "accepted"

    case("definite reversed period", "rejected-by-db: IntegrityError", reversed_period)

    def uncertain_without_hi():
        s = db.alloc()
        cid = db.version("H", "L-3", "pk-a", s, text="h")
        db.state("H", cid, s, "uncertain", day(400), "unbounded", None)
        db.stamp(tick())
        return "accepted"

    case("uncertain start without its upper end", "rejected-by-db: IntegrityError", uncertain_without_hi)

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

    # Move a whole target, then delete the original pack (B4, R8 control).
    def shared_seq():
        s = db.alloc()
        for lid in ("L-P1", "L-P2"):
            db.target(lid, "pk-p", s)
            cid = db.version(lid + "-v", lid, "pk-p", s, text=lid)
            db.state(lid + "-v", cid, s, "value", day(0), "unbounded", None)
        db.stamp(tick())
        return "ok"

    case("two targets recorded in one transaction", "ok", shared_seq)
    shared_us = clock["now"]

    def move_one():
        db.move_target("L-P1", "pk-q")
        rows = db.exec("SELECT pack_id FROM {p}versions WHERE logical_id = 'L-P1'").fetchall()
        return "versions follow: " + repr([r[0] for r in rows])

    case("R8 control: move one whole target with its rows", "versions follow: ['pk-q']", move_one)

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

    # R8: a version appears between two batches of an existing move.
    def plain_node():
        db.node("L-M8", "pk-a")
        return "ok"

    case("R8 setup: plain node selected by a move batch", "ok", plain_node)

    def version_between_batches():
        s = db.alloc()
        db.target("L-M8", "pk-a", s)
        cid = db.version("V8", "L-M8", "pk-a", s, text="v8")
        db.state("V8", cid, s, "value", day(0), "unbounded", None)
        db.stamp(tick())
        return "accepted"

    case("R8 a version is registered between move batches", "accepted", version_between_batches)

    def next_batch_moves_node_only():
        db.exec("UPDATE {p}graph_nodes SET properties = ? WHERE node_id = 'L-M8'", (db.js({"pack_id": "pk-q"}),))
        return "accepted"

    case("R8 the next move batch moves only the graph node", "rejected-by-db: version_owner_mismatch",
         next_batch_moves_node_only)

    if db.dialect == "pg":
        # B1 control: jsonb equality misses 1 -> 1.0, the text form does not.
        eq, text_eq = db.exec("SELECT '{\"w\": 1}'::jsonb = '{\"w\": 1.0}'::jsonb, "
                              "'{\"w\": 1}'::jsonb::text = '{\"w\": 1.0}'::jsonb::text").fetchone()
        db.rollback()
        note("B1 control: pg jsonb equal, jsonb text equal for 1 and 1.0", "True False", f"{eq} {text_eq}")

        # R6: the PostgreSQL vector table is protected by a trigger, so old code cannot change it.
        def vec_upsert():
            db.exec("INSERT INTO {p}vectors VALUES ('vc:A#1', 'changed', ?) ON CONFLICT (node_id) DO UPDATE "
                    "SET document = EXCLUDED.document, metadata = EXCLUDED.metadata",
                    (db.js({"pack_id": "pk-a"}),))
            return "accepted"

        case("R6 pg same-pack reload overwrites a revision vector", "rejected-by-db: version_content_immutable",
             vec_upsert)

        def vec_meta():
            db.exec("UPDATE {p}vectors SET metadata = ? WHERE node_id = 'vc:A#1'",
                    (db.js({"pack_id": "pk-a", "document_id": "x"}),))
            return "accepted"

        case("R6 pg direct vector metadata update", "rejected-by-db: version_content_immutable", vec_meta)

        def vec_delete_id():
            db.exec("DELETE FROM {p}vectors WHERE node_id = 'vc:A#1'")
            return "accepted"

        case("R6 pg old-code vector delete by id", "rejected-by-db: version_content_immutable", vec_delete_id)

        def vec_delete_all():
            db.exec("DELETE FROM {p}vectors")
            return "accepted"

        case("R6 pg old-code collection delete", "rejected-by-db: version_content_immutable", vec_delete_all)

        def vec_plain():
            pj = db.js({"pack_id": "pk-a"})
            db.exec("INSERT INTO {p}vectors VALUES ('plain-vec', 'a', ?)", (pj,))
            db.exec("INSERT INTO {p}vectors VALUES ('plain-vec', 'b', ?) ON CONFLICT (node_id) DO UPDATE "
                    "SET document = EXCLUDED.document", (pj,))
            db.exec("DELETE FROM {p}vectors WHERE node_id = 'plain-vec'")
            return "accepted"

        case("R6 control: pg vector of an id no revision owns", "accepted", vec_plain)

    # R1: the record_tx row is written once at COMMIT and never changes.
    def rtx_update():
        db.exec("UPDATE {p}record_tx SET recorded_us = recorded_us + 1 "
                "WHERE seq = (SELECT MAX(seq) FROM {p}record_tx)")
        return "accepted"

    case("R1 change a committed record_tx row", "rejected-by-db: version_history_immutable", rtx_update)

    def no_stamp():
        s = db.alloc()
        db.target("L-NS", "pk-a", s)
        cid = db.version("NS", "L-NS", "pk-a", s, text="ns")
        db.state("NS", cid, s, "value", day(0), "unbounded", None)
        return "accepted"

    case("R1 commit without the record_tx row (deferred foreign key)", "rejected-by-db: IntegrityError",
         no_stamp)

    # Server clock goes back 10 days between seq allocation and stamp (B7, R1).
    def clock_back():
        before = db.exec("SELECT last_recorded_us FROM {p}record_clock").fetchone()[0]
        s = db.alloc()
        db.target("L-C", "pk-a", s)
        cid = db.version("C", "L-C", "pk-a", s, text="c")
        db.state("C", cid, s, "value", day(0), "unbounded", None)
        rec = db.stamp(before - 10 * DAY)
        clock["last"] = rec
        return f"recorded_us - previous = {rec - before}"

    case("R1 record clock with a backward server clock at stamp", "recorded_us - previous = 1", clock_back)
    server_now = clock["last"] - 10 * DAY
    note("current query right after the clock went back sees the last record", "['C']",
         repr([r[0] for r in db.point("L-C", db.resolve(None, server_now))]))
    note("known_at = last record time is not in the future", "True",
         isinstance(db.resolve(clock["last"], server_now), int))
    note("known_at after the record-axis now is rejected", "known_at_in_future",
         db.resolve(clock["last"] + 1, server_now))

    # R7 (a): a time-only re-query after the server clock went back is not reproducible; the bound is.
    t10 = clock["last"] + 10 * HOUR

    def k1():
        s = db.alloc()
        db.target("L-K", "pk-a", s)
        cid = db.version("K1", "L-K", "pk-a", s, text="k1")
        db.state("K1", cid, s, "value", day(0), "unbounded", None)
        db.stamp(t10)
        return "ok"

    case("R7 setup: record at 10:00", "ok", k1)
    known12 = t10 + 2 * HOUR
    b_first = db.resolve(None, known12)
    first = db.point("L-K", b_first)

    def k2():
        s = db.alloc()
        cid = db.version("K2", "L-K", "pk-a", s, source="src-K", text="k2")
        db.state("K2", cid, s, "value", day(0), "unbounded", None)
        rec = db.stamp(t10 + HOUR // 2)
        return f"recorded at or before 12:00: {rec <= known12}"

    case("R7 server clock back to 10:30 after a 12:00 query, new record", "recorded at or before 12:00: True", k2)
    later = known12 + HOUR
    note("R7 time-only re-query known_at=12:00 gives the same rows", "False",
         db.point("L-K", db.resolve(known12, later)) == first)
    note("R7 re-query with the returned bound gives the same rows", "True", db.point("L-K", b_first) == first)

    # R7 (b): a time-zone rule change moves the UTC interval of a date query.
    def tz_setup():
        s = db.alloc()
        db.target("L-TZ", "pk-a", s)
        ca = db.version("TA", "L-TZ", "pk-a", s, text="ta")
        cb = db.version("TB", "L-TZ", "pk-a", s, text="tb")
        db.state("TA", ca, s, "value", day(0), "value", day(181))
        db.state("TB", cb, s, "value", day(181), "unbounded", None)
        db.check_overlap("L-TZ")
        db.stamp(later + HOUR)
        return "ok"

    case("R7 setup: A ends and B starts at midnight under rule 1", "ok", tz_setup)
    b_tz = db.resolve(None, later + 2 * HOUR)
    rule1 = db.interval("L-TZ", b_tz, day(181), day(182))
    rule2 = db.interval("L-TZ", b_tz, day(181) - HOUR, day(182) - HOUR)
    note("R7 date query: rule 1, rule 2 (midnight one hour earlier), returned UTC interval",
         "['TB'] ['TA', 'TB'] ['TB']",
         f"{rule1} {rule2} {db.interval('L-TZ', b_tz, day(181), day(182))}")
    return out


def cost(db: Db, n: int, path: str) -> list[tuple[str, str]]:
    out = []
    rnd = random.Random(807)
    db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    base = os.path.getsize(path)
    t0 = time.perf_counter()
    db.begin()
    s = db.alloc()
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
        s2 = db.alloc()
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
    for label, sql, args in (("bound plan", bound_sql, (JAN1,)), ("point plan", point_sql, ("C-1", "KR", 5, 5)),
                             ("overlap plan (R11)", Db.OVERLAP_SQL, ("C-1", "KR"))):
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
    from opencrab.stores._pg_url import connect_psycopg2  # #713: no DSN in errors

    schema = f"probe807_{os.getpid()}_{os.urandom(4).hex()}"
    conn = connect_psycopg2(url)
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
    """Check the PostgreSQL lock order of design 7.2.

    Clock row: writer A takes the clock row and does not commit. Writer B must
    wait for the row. A reader snapshot must not see the seq of A. After A
    commits, B gets the next seq.

    New ids (R8): two writers of the same new id in the same order (vector,
    then source) form no wait cycle. The second waits on its first row, holds
    nothing, and gets a unique violation after the first commits. In the
    reverse order each writer holds one row the other needs.
    """
    import psycopg2

    from opencrab.stores._pg_url import connect_psycopg2  # #713: no DSN in errors

    schema = f"probe807lock_{os.getpid()}_{os.urandom(4).hex()}"
    admin = connect_psycopg2(url)
    a = connect_psycopg2(url)
    b = connect_psycopg2(url)
    r = connect_psycopg2(url)
    created = False
    rows = []

    def try_exec(conn, sql, args=(), savepoint=False):
        with conn.cursor() as cur:
            if savepoint:
                cur.execute("SAVEPOINT probe")
            cur.execute("SET LOCAL lock_timeout = '1500ms'")
            try:
                cur.execute(sql, args)
                return "done"
            except psycopg2.errors.LockNotAvailable:
                if savepoint:
                    cur.execute("ROLLBACK TO SAVEPOINT probe")
                return "lock_timeout"
            except psycopg2.errors.UniqueViolation:
                return "unique_violation"

    try:
        with admin.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {schema}")
            created = True
            cur.execute(f"CREATE TABLE {schema}.record_clock (id BIGINT PRIMARY KEY, "
                        "last_seq BIGINT NOT NULL, last_recorded_us BIGINT NOT NULL)")
            cur.execute(f"CREATE TABLE {schema}.record_tx (seq BIGINT PRIMARY KEY, "
                        "recorded_us BIGINT NOT NULL UNIQUE)")
            cur.execute(f"CREATE TABLE {schema}.vec (node_id TEXT PRIMARY KEY)")
            cur.execute(f"CREATE TABLE {schema}.src (source_id TEXT PRIMARY KEY)")
            cur.execute(f"INSERT INTO {schema}.record_clock VALUES (1, 0, 0)")
        admin.commit()
        alloc = f"UPDATE {schema}.record_clock SET last_seq = last_seq + 1 WHERE id = 1 RETURNING last_seq"
        stamp = (f"UPDATE {schema}.record_clock SET last_recorded_us = GREATEST(%s, last_recorded_us + 1) "
                 "WHERE id = 1 RETURNING last_recorded_us")
        with a.cursor() as cur:
            cur.execute(alloc)
            seq_a = cur.fetchone()[0]
        with r.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {schema}.record_tx")
            rows.append(("reader snapshot max seq while A holds the clock row", str(cur.fetchone()[0]), "0"))
        r.rollback()
        rows.append(("B waits on the clock row while A is open", try_exec(b, alloc), "lock_timeout"))
        b.rollback()
        with a.cursor() as cur:
            cur.execute(stamp, (100,))
            rec_a = cur.fetchone()[0]
            cur.execute(f"INSERT INTO {schema}.record_tx VALUES (%s, %s)", (seq_a, rec_a))
        a.commit()
        with b.cursor() as cur:
            cur.execute(alloc)
            seq_b = cur.fetchone()[0]
            cur.execute(stamp, (50,))
            rec_b = cur.fetchone()[0]
            cur.execute(f"INSERT INTO {schema}.record_tx VALUES (%s, %s)", (seq_b, rec_b))
        b.commit()
        rows.append(("after A commits: B seq, B time - A time", f"{seq_b}, {rec_b - rec_a}", f"{seq_a + 1}, 1"))

        # Same order for the same new id: vector, then source.
        with a.cursor() as cur:
            cur.execute(f"INSERT INTO {schema}.vec VALUES ('X')")
        first = try_exec(b, f"INSERT INTO {schema}.vec VALUES ('X')")
        b.rollback()
        with a.cursor() as cur:
            cur.execute(f"INSERT INTO {schema}.src VALUES ('X')")
        a.commit()
        second = try_exec(b, f"INSERT INTO {schema}.vec VALUES ('X')")
        b.rollback()
        rows.append(("R8 same order, same new id: B waits holding nothing, then re-checks",
                     f"{first}, {second}", "lock_timeout, unique_violation"))

        # Reverse order for the same new id: a wait cycle.
        with a.cursor() as cur:
            cur.execute(f"INSERT INTO {schema}.src VALUES ('Y')")
        with b.cursor() as cur:
            cur.execute(f"INSERT INTO {schema}.vec VALUES ('Y')")
        a_waits = try_exec(a, f"INSERT INTO {schema}.vec VALUES ('Y')", savepoint=True)
        b_waits = try_exec(b, f"INSERT INTO {schema}.src VALUES ('Y')", savepoint=True)
        a.rollback()
        b.rollback()
        rows.append(("R8 control: reverse order, same new id: A waits on B and B waits on A",
                     f"{a_waits}, {b_waits}", "lock_timeout, lock_timeout"))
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
