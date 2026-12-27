"""Stream a readable, unversioned pack into an OpenCrab Pack v1 archive."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import uuid
import zipfile
from collections import Counter
from contextlib import ExitStack, closing, contextmanager, suppress
from pathlib import Path

from sqlalchemy import text

from opencrab.common.ids import canonical_json
from opencrab.locking import write_lock
from opencrab.pack import assembler, ownership
from opencrab.pack.neo4j_export import display_label, evidence_refs
from opencrab.stores import factory
from opencrab.stores._single_file import reject_single_root
from opencrab.stores._source_integrity import (
    classify_integrity,
    decode_integrity_value,
    source_state_kind,
)
from opencrab.stores._sql_dialect import POSTGRES, SQLITE, sqlite_json5_valid_supported
from opencrab.versions.admin import AdminError

MAX_LINE = 16 << 20
MAX_FILE = 8 << 30
MAX_TOTAL = 16 << 30
_PG_SCHEMA = "public"  # The factory opens both content stores in this schema.


def _query(conn, sql, **params):
    if isinstance(conn, sqlite3.Connection):
        return conn.execute(sql, params)
    return conn.execute(text(sql), params, execution_options={"yield_per": 16})


def _registry(conn, pack):
    user = _query(conn, "SELECT user_id, disabled FROM users WHERE is_local=TRUE").fetchone()
    if not user:
        raise AdminError("local_principal_required")
    if user[1]:
        raise AdminError("local_principal_disabled")
    row = _query(conn, "SELECT title, description FROM packs WHERE pack_id=:p AND "
                 + ownership.READABLE_PACK, uid=user[0], p=pack).fetchone()
    if not row:
        raise AdminError("pack_not_found")
    return tuple(row)


def _has(conn, table):
    if isinstance(conn, sqlite3.Connection):
        return conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone()
    return conn.execute(text("SELECT to_regclass(:t)"), {"t": table}).scalar()


def _pin_pg(conn, directory):
    from opencrab.stores._pg_data_dir import read_id, recorded_id
    from opencrab.versions.pg_schema import bind_path

    conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    names = ["users", "packs", "graph_nodes", "graph_edges", "doc_nodes", "doc_sources"]
    count = conn.execute(text(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname=:schema AND c.relname=ANY(:names) AND pg_table_is_visible(c.oid)"),
        {"names": names, "schema": _PG_SCHEMA}).scalar()
    bound = recorded_id(conn, _PG_SCHEMA)
    if count != len(names) or (bound and bound != read_id(directory)):
        raise ValueError("PostgreSQL storage layout mismatch")
    bind_path(conn, _PG_SCHEMA)


def _open(path):
    return closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True))


def error_detail(exc: Exception) -> str:
    if isinstance(exc, OSError) and exc.errno is not None:
        return errno.errorcode.get(exc.errno, type(exc).__name__)
    return type(exc).__name__


@contextmanager
def _snapshot(cfg, pack):
    root = Path(cfg.local_data_dir)
    with ExitStack() as stack:
        shared = stack.enter_context(factory.hold_single_file(cfg))
        if shared:
            graph = docs = stack.enter_context(shared.read_transaction())
            info = _registry(graph, pack)
        elif cfg.storage_mode == "pg":
            graph = docs = stack.enter_context(factory._get_pg_engine(cfg.postgres_url).connect())
            with write_lock(str(root)):
                _pin_pg(graph, root)
            info = _registry(graph, pack)
        elif cfg.storage_mode == "sqlite":
            reject_single_root(str(root))
            if not (root / "opencrab.db").is_file():
                raise AdminError("local_principal_required")
            with write_lock(str(root)):
                with _open(root / "opencrab.db") as registry:
                    registry.execute("BEGIN")
                    info = _registry(registry, pack)
                graph = stack.enter_context(_open(root / "graph.db"))
                docs = stack.enter_context(_open(root / "doc_store.db"))
                for db in (graph, docs):
                    db.execute("BEGIN")
                    db.execute("SELECT count(*) FROM sqlite_master").fetchone()
        else:
            raise ValueError("unsupported storage mode")
        if isinstance(graph, sqlite3.Connection):
            sqlite_json5_valid_supported(graph)
        for table in ("logical_targets", "versions", "version_loader_builds"):
            if _has(graph, table) and _query(
                graph, f"SELECT 1 FROM {table} WHERE pack_id=:p LIMIT 1", p=pack
            ).fetchone():
                raise AdminError("versioned_pack")
        yield graph, docs, info


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


def _mask(props, *keys):
    for key in keys:
        if key in props:
            props[key] = None
    return props


def _path(value):
    if isinstance(value, dict):
        return any(map(_path, value.values()))
    if isinstance(value, list):
        return any(map(_path, value))
    return isinstance(value, str) and bool(re.match(r"^(/|[a-zA-Z]:[/\\])", value))


def _order(db, *columns):
    suffix = "" if isinstance(db, sqlite3.Connection) else ' COLLATE "C"'
    return " ORDER BY " + ", ".join(c + suffix for c in columns)


def _dialect(db):
    return SQLITE if isinstance(db, sqlite3.Connection) else POSTGRES


def _owner(db, alias=""):
    dialect = _dialect(db)
    key = dialect.json_field_key("pack_id")
    return dialect.json_field(alias + "properties", f"'{key}'").text


def _in_pack(db, alias=""):
    dialect = _dialect(db)
    col = alias + "properties"
    # Keep the first expression identical to the pack index.
    match = dialect.json_get(col, "pack_id")
    guard = dialect.json_truthy_text(col, "pack_id")
    where = f"{match}=:p AND {guard} IS NOT NULL"
    if dialect is POSTGRES:
        # PostgreSQL also returns text for JSON numbers.
        where += f" AND jsonb_typeof({col}->'pack_id')='string'"
    return where


def _content(props):
    return {k: v for k, v in props.items() if k not in ("id", "space")}


def _nodes(graph, docs, pack, counts):
    records = iter(_query(docs, "SELECT node_id,space,node_type,properties FROM doc_nodes "
                          f"WHERE {_in_pack(docs)}" + _order(docs, "node_id", "space"), p=pack))
    doc = next(records, None)
    last = None
    for key, space, kind, raw in _query(
        graph, "SELECT node_id,space_id,node_type,properties FROM graph_nodes "
        f"WHERE {_in_pack(graph)}" + _order(graph, "node_id"), p=pack
    ):
        if key == last:
            raise AdminError("duplicate_id")
        last = key
        props = _content(_json(raw))
        while doc and tuple(doc[:2]) < (key, space or ""):
            counts["documents_without_node"] += 1
            doc = next(records, None)
        if doc and tuple(doc[:2]) == (key, space):
            stored = _json(doc[3])
            if kind != doc[2] or canonical_json(props) != canonical_json(_content(stored)):
                counts["documents_differ"] += 1
            props = stored
            doc = next(records, None)
        else:
            counts["nodes_without_document"] += 1
        yield {"id": key, "label": display_label(props, key), "space": space, "node_type": kind,
               "properties": _mask(props, "owner_id"), "evidence_refs": evidence_refs(props),
               "quality": props.get("quality") or {}}
    counts["documents_without_node"] += int(doc is not None) + sum(1 for _ in records)


_JOIN = (" FROM graph_edges e LEFT JOIN graph_nodes a ON a.node_id=e.from_id "
         "LEFT JOIN graph_nodes b ON b.node_id=e.to_id ")


def _incoming(graph, pack):
    # UNION counts each edge once when both ends belong to the pack.
    hits = " UNION ".join(
        "SELECT e.from_id,e.relation,e.to_id FROM graph_nodes n "
        f"JOIN graph_edges e ON e.{end}=n.node_id "
        f"WHERE {_in_pack(graph, 'n.')} AND NOT COALESCE({_in_pack(graph, 'e.')}, FALSE)"
        for end in ("from_id", "to_id"))
    return _query(graph, f"SELECT count(*) FROM ({hits}) AS hits", p=pack).fetchone()[0]


def _edges(graph, pack, counts):
    left, right = _owner(graph, "a."), _owner(graph, "b.")
    # Length prefixes keep triples distinct even when ids contain delimiters.
    field = _dialect(graph).json_get
    ids = ", ".join(f"nullif(CAST({field('e.properties', k)} AS text), '')"
                    for k in ("id", "edge_id", "uuid"))
    key = (f"coalesce({ids}, 'edge:'||length(e.from_id)||':'||e.from_id||"
           "length(e.relation)||':'||e.relation||e.to_id)")
    sql = (f"SELECT {key}, e.from_id,e.to_id,a.space_id,b.space_id,e.relation,e.properties,"
           f"{left},{right},a.node_id,b.node_id,e.from_type,e.to_type" + _JOIN +
           f"WHERE {_in_pack(graph, 'e.')}" +
           _order(graph, key, "e.from_id", "e.relation", "e.to_id"))
    for row in _query(graph, sql, p=pack):
        eid, a, b, sa, sb, rel, raw, x, y, first, last, ta, tb = row
        if first is None or last is None:
            counts["edges_without_node"] += 1
        elif x != pack or y != pack:
            counts["edges_to_other_packs"] += 1
        else:
            props = _mask(_json(raw), "owner_id")
            yield {"id": str(eid), "from_id": a, "to_id": b, "from_space": sa, "to_space": sb,
                   "from_type": ta, "to_type": tb, "relation": rel, "properties": props,
                   "confidence": props.get("confidence"),
                   "evidence_refs": evidence_refs(props)}


def _orphans(graph, pack, nodes):
    where = (f"WHERE {_in_pack(graph, 'e.')} AND {_owner(graph, 'a.')}=:p "
             f"AND {_owner(graph, 'b.')}=:p")
    ends = " UNION ".join("SELECT e." + col + _JOIN + where for col in ("from_id", "to_id"))
    return nodes - _query(graph, f"SELECT count(*) FROM ({ends}) AS ends", p=pack).fetchone()[0]


def _sources(docs, pack, counts):
    sql = ("SELECT s.source_id,s.text,s.metadata,i.source_id,i.source_integrity "
           "FROM doc_sources s LEFT JOIN doc_source_integrity i ON i.source_id=s.source_id"
           if _has(docs, "doc_source_integrity") else
           "SELECT s.source_id,s.text,s.metadata,NULL,NULL FROM doc_sources s")
    field = _dialect(docs).json_get
    sql += " WHERE " + " OR ".join(f"{field('s.metadata', k)}=:p" for k in ("pack_id", "source"))
    for key, body, raw, helper, state in _query(docs, sql + _order(docs, "s.source_id"), p=pack):
        meta = _json(raw)
        if ownership.source_owner(meta) != pack:
            continue
        counts["sources_without_pack_id"] += int(meta.get("pack_id") != pack)
        state = decode_integrity_value(state, encoded_json=isinstance(docs, sqlite3.Connection))
        flags = {"helper_present": helper is not None, "legacy_complete": False}
        complete, digest = classify_integrity(body, state, **flags)
        if not complete and source_state_kind(state, **flags) != "unknown":
            complete = None
            counts["source_integrity_differs"] += int(helper is not None)
        yield {"id": key, "text": body, "metadata": _mask(meta, "user_id", "owner_id"),
               "complete": complete, "text_sha256": digest}


def _write(archive, files, name, rows):
    info = zipfile.ZipInfo(name)
    info.compress_type = zipfile.ZIP_DEFLATED
    lines = name.endswith(".jsonl")
    digest = hashlib.sha256()
    total = sum(item["bytes"] for item in files.values())
    size = number = 0
    with archive.open(info, "w", force_zip64=True) as stream:
        for number, row in enumerate(rows, 1):
            value = row if isinstance(row, str) else json.dumps(
                row, ensure_ascii=False, allow_nan=False, indent=None if lines else 2)
            data = (value + "\n" if lines else value).encode()
            size += len(data)
            if (lines and len(data) > MAX_LINE) or size > MAX_FILE or total + size > MAX_TOTAL:
                raise AdminError("archive_limit", name)
            stream.write(data)
            digest.update(data)
    files[name] = {"bytes": size, "sha256": digest.hexdigest()}
    if lines:
        files[name]["rows"] = number


def _archive(archive, cfg, pack, snapshot, event):
    graph, docs, (title, description) = snapshot
    files, counts = {}, Counter()
    stats = {"status": "ok", "pack_id": pack}

    def measure(kind, rows):
        for row in rows:
            counts["local_paths"] += int(_path(row["id"]) or _path(row.get("metadata")))
            refs = row.get("evidence_refs")
            if refs:
                counts[kind] += len(refs)
                counts["with_" + kind] += 1
            yield row

    def ingest():
        # A ZIP writer can open only one member at a time. Replay the pinned rows.
        for kind, rows in (("node", _nodes(graph, docs, pack, Counter())),
                           ("edge", _edges(graph, pack, Counter()))):
            for row in rows:
                yield {"kind": kind, "payload": row}

    for kind, name, rows in (
        ("nodes", "graph/nodes.jsonl", _nodes(graph, docs, pack, counts)),
        ("edges", "graph/edges.jsonl", _edges(graph, pack, counts)),
        ("sources", "sources/index.jsonl", _sources(docs, pack, counts)),
    ):
        _write(archive, files, name, measure(kind, rows))
        stats[kind] = files[name]["rows"]
        event(kind, stats[kind])
    _write(archive, files, "evidence/index.jsonl", ())
    _write(archive, files, "neo4j/opencrab_ingest.jsonl", ingest())
    nodes, edges = stats["nodes"], stats["edges"]
    counts["incoming_from_other_packs"] = _incoming(graph, pack)
    report = assembler.quality_report(
        edges, _orphans(graph, pack, nodes), 0, counts["nodes"], counts["nodes"],
        counts["edges"], counts["edges"], counts["with_edges"])
    label = pack if title is None else title
    static = assembler.static_artifacts(label, nodes, edges)
    static["quality/report.json"] = report
    for name, value in static.items():
        _write(archive, files, name, [value])
    manifest = assembler.manifest(pack, label, nodes, edges, files, report)
    manifest["counts"]["chunks"] = stats["sources"]
    manifest["artifacts"]["sources"] = "sources/index.jsonl"
    manifest["description"] = description
    model = cfg.openai_embed_model
    if not model or not re.fullmatch(r"[\w.-]+", model) or re.fullmatch(r"[\d.]+", model):
        model = None
    manifest["transfer"] = {
        "version": 1, "requires": ["sources"], "title": title, "files": files,
        "embedding": {"model": model, "dimension": cfg.embed_dim},
    }
    _write(archive, files.copy(), "manifest.json", [manifest])
    stats["left_out"] = {k: counts[k] for k in (
        "documents_without_node", "edges_to_other_packs", "edges_without_node",
        "incoming_from_other_packs")}
    stats["notes"] = {k: counts[k] for k in (
        "nodes_without_document", "documents_differ", "sources_without_pack_id",
        "source_integrity_differs", "local_paths")}
    return stats


def export_pack(cfg, pack: str, output: Path) -> dict:
    """Read one snapshot. Remove only the file that this run creates on failure."""
    run, start = uuid.uuid4().hex, time.monotonic()

    def event(phase, rows=0):
        with suppress(Exception):
            logging.getLogger(__name__).info(json.dumps({
                "schema": 1, "event": "pack_export", "run_id": run, "phase": phase,
                "elapsed": round(time.monotonic() - start, 3), "rows": rows}))

    event("started")
    created = None
    error = "snapshot_unavailable"
    try:
        with ExitStack() as stack:
            snapshot = stack.enter_context(_snapshot(cfg, pack))
            event("snapshot")
            error = "io_error"
            try:
                fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            except FileExistsError:
                raise AdminError("output_exists") from None
            created = os.fstat(fd)
            with os.fdopen(fd, "w+b") as file:
                with zipfile.ZipFile(file, "w", allowZip64=True) as archive:
                    result = _archive(archive, cfg, pack, snapshot, event)
                stack.close()
                result["bytes"] = file.tell()
                file.seek(0)
                result["sha256"] = hashlib.file_digest(file, "sha256").hexdigest()
        event("completed")
        return result
    except BaseException as exc:
        event("failed" if isinstance(exc, Exception) else "cancelled")
        if created is not None:
            try:
                if os.path.samestat(created, output.lstat()):
                    output.unlink()
            except FileNotFoundError:
                pass
            except OSError as cleanup:
                raise AdminError("io_error", error_detail(cleanup)) from None
        if isinstance(exc, AdminError) or not isinstance(exc, Exception):
            raise
        raise AdminError(error, error_detail(exc)) from None
