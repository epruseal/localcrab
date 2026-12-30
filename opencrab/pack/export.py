"""Stream a readable, unversioned pack into an OpenCrab Pack v1 archive."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import threading
import time
import uuid
import zipfile
from collections import Counter
from contextlib import ExitStack, closing, contextmanager, suppress
from pathlib import Path

from sqlalchemy import text

from opencrab.common.graph_identity import parse_properties_object
from opencrab.common.ids import canonical_json
from opencrab.common.pack_anchor import without_fork_source
from opencrab.locking import write_lock
from opencrab.pack import assembler, ownership
from opencrab.pack.fork_remap import OWNER_KEYS
from opencrab.pack.neo4j_export import display_label, evidence_refs
from opencrab.stores import factory
from opencrab.stores._single_file import reject_single_root
from opencrab.stores._source_integrity import (
    classify_integrity,
    decode_integrity_value,
    source_state_kind,
)
from opencrab.stores._sql_dialect import (
    POSTGRES,
    SQLITE,
    json_valid_expr,
    sqlite_json5_valid_supported,
)
from opencrab.versions.admin import AdminError

MAX_LINE = 16 << 20
MAX_FILE = 8 << 30
MAX_TOTAL = 16 << 30
_PG_SCHEMA = "public"  # The factory opens both content stores in this schema.


def _query(conn, sql, **params):
    if isinstance(conn, sqlite3.Connection):
        return conn.execute(sql, params)
    return conn.execute(text(sql), params, execution_options={"yield_per": 16})


def _registry(conn, pack, *, target=None):
    user = _query(conn, "SELECT user_id, disabled FROM users WHERE is_local=TRUE").fetchone()
    if not user:
        raise AdminError("local_principal_required")
    if user[1]:
        raise AdminError("local_principal_disabled")
    if target:
        taken = _query(conn, "SELECT 1 FROM packs WHERE pack_id=:p", p=pack).fetchone()
        return user[0], bool(taken)
    row = _query(conn, "SELECT title, description, packs.* FROM packs WHERE pack_id=:p AND "
                 + ownership.READABLE_PACK, uid=user[0], p=pack).fetchone()
    if not row:
        raise AdminError("pack_not_found")
    return tuple(row[:2]), (user[0], tuple(row[2:]))


def _has(conn, table):
    if isinstance(conn, sqlite3.Connection):
        return conn.execute("SELECT 1 FROM sqlite_master WHERE name=? COLLATE NOCASE", (table,)).fetchone()
    return conn.execute(text("SELECT to_regclass(:t)"), {"t": table}).scalar()


def _pin_pg(conn, directory, target=None):
    """Pin the snapshot to one schema. With ``target``, a new installation can lack its content tables."""
    from opencrab.stores._pg_data_dir import read_id, recorded_id
    from opencrab.versions.pg_schema import bind_path

    conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    registry = ("users", "packs")
    names = [*registry, "graph_nodes", "graph_edges", "doc_nodes", "doc_sources", *([target] if target else ())]
    # A store makes an absent table in the current schema.
    found = conn.execute(text(
        "SELECT t.name, c.oid IS NOT NULL, COALESCE(n.nspname, current_schema()) "
        "FROM unnest(CAST(:names AS text[])) AS t(name) LEFT JOIN pg_class c ON c.oid=to_regclass(t.name) "
        "LEFT JOIN pg_namespace n ON n.oid=c.relnamespace"), {"names": names}).fetchall()
    fits = all(schema == _PG_SCHEMA and (there or target and name not in registry)
               for name, there, schema in found)
    bound = recorded_id(conn, _PG_SCHEMA)
    if not fits or (bound and bound != read_id(directory)):
        raise ValueError("PostgreSQL storage layout mismatch")
    bind_path(conn, _PG_SCHEMA)


def _open(path):
    return closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True))


def _open_target(path):
    """A new installation did not make each file yet. Read an absent one as an empty database."""
    return _open(path) if path.exists() else closing(sqlite3.connect(":memory:"))


def error_name(exc: Exception) -> str:
    return "io_error" if isinstance(exc, OSError) else "snapshot_unavailable"


def error_detail(exc: Exception) -> str:
    if isinstance(exc, OSError) and exc.errno is not None:
        return errno.errorcode.get(exc.errno, type(exc).__name__)
    return type(exc).__name__


@contextmanager
def _snapshot(cfg, pack, *, target=None):
    """``target`` names the vector table of an import. The snapshot then has it, and no pack is read."""
    root = Path(cfg.local_data_dir)
    with ExitStack() as stack:
        shared = stack.enter_context(factory.hold_single_file(cfg))
        if shared:
            graph = docs = stack.enter_context(shared.read_transaction())
            vec = graph
            info = _registry(graph, pack, target=target)
        elif cfg.storage_mode == "pg":
            graph = docs = stack.enter_context(factory._get_pg_engine(cfg.postgres_url).connect())
            with write_lock(str(root)):
                _pin_pg(graph, root, target)
            vec = graph
            info = _registry(graph, pack, target=target)
        elif cfg.storage_mode == "sqlite":
            reject_single_root(str(root))
            if not (root / "opencrab.db").is_file():
                raise AdminError("local_principal_required")
            if target:
                factory.refuse_missing_store_files(cfg, at_start=True)
            opened = _open_target if target else _open
            with write_lock(str(root)):
                with _open(root / "opencrab.db") as registry:
                    registry.execute("BEGIN")
                    info = _registry(registry, pack, target=target)
                vec = stack.enter_context(opened(root / cfg.vector_db_file)) if target else None
                graph = stack.enter_context(opened(root / "graph.db"))
                docs = stack.enter_context(opened(root / "doc_store.db"))
                for db in (graph, docs, vec):
                    if db is None:
                        continue
                    db.execute("BEGIN")
                    db.execute("SELECT count(*) FROM sqlite_master").fetchone()
                with _open(root / "opencrab.db") as registry:
                    registry.execute("BEGIN")
                    try:
                        current = _registry(registry, pack, target=target)
                    except AdminError:
                        raise AdminError("snapshot_unavailable") from None
                    if current != info:
                        raise AdminError("snapshot_unavailable")
        else:
            raise ValueError("unsupported storage mode")
        if isinstance(graph, sqlite3.Connection):
            from opencrab.stores.local_graph_store import LocalGraphStore

            sqlite_json5_valid_supported(graph)
            state = LocalGraphStore._classify_schema(graph, identity_only=True)
        else:
            from opencrab.stores.pg_graph_store import PGGraphStore

            state = PGGraphStore._identity_schema(graph, _PG_SCHEMA)
        if state == "legacy":
            raise AdminError(
                "legacy_graph_layout",
                "Migrate the graph first (docs/migrations.md section 2, or section 5 for single.db).")
        new = target and not shared and not any(_has(graph, name) for name in ("graph_nodes", "graph_edges"))
        if state != "target" and not new:
            raise AdminError("snapshot_unavailable")
        if target:
            if isinstance(vec, sqlite3.Connection):
                from opencrab.versions.admin import _load_vec

                _load_vec(vec)
            yield graph, docs, info, vec
            return
        for table in ("logical_targets", "versions", "version_loader_builds"):
            if _has(graph, table) and _query(
                graph, f"SELECT 1 FROM {table} WHERE pack_id=:p LIMIT 1", p=pack
            ).fetchone():
                raise AdminError("versioned_pack")
        yield graph, docs, info[0]


def _properties(raw):
    try:
        return parse_properties_object(raw, _allow_surrogates=True)
    except (ValueError, RecursionError):
        return None


def _mask(props):
    for key in OWNER_KEYS:
        if key in props:
            props[key] = None
    return props


def _refs(props):
    refs = evidence_refs(props)
    return refs if isinstance(refs, list) else []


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


def _needs_guard(db, table, pack):
    # Probe the indexed expression before a streaming cursor can emit any rows.
    if _dialect(db) is POSTGRES:
        return False
    source = table == "doc_sources"
    col = "metadata" if source else "properties"
    try:
        for key in (("pack_id", "source") if source else ("pack_id",)):
            match = SQLITE.json_get(col, key)
            _query(db, f"SELECT count(*) FROM {table} WHERE {match}=:p", p=pack).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) != "malformed JSON":
            raise
        return True
    return False


def _in_pack(db, alias="", *, safe=False):
    dialect = _dialect(db)
    col = alias + "properties"
    field = dialect.json_get_safe if safe else dialect.json_get
    match = field(col, "pack_id")
    guard = dialect.json_truthy_text(col, "pack_id")
    where = f"{match}=:p AND {guard} IS NOT NULL"
    if dialect is POSTGRES:
        where += f" AND jsonb_typeof({col}->'pack_id')='string'"
    return where


def _content(props):
    return {k: v for k, v in props.items() if k not in ("id", "space")}


def _nodes(graph, docs, pack, counts, guards, unreadable):
    records = iter(_query(docs, "SELECT node_id,space,node_type,properties FROM doc_nodes "
                          f"WHERE {_in_pack(docs, safe=guards['doc_nodes'])}"
                          + _order(docs, "node_id", "space"), p=pack))
    doc = next(records, None)
    for key, space, kind, raw in _query(
        graph, "SELECT node_id,space_id,node_type,properties FROM graph_nodes "
        f"WHERE {_in_pack(graph, safe=guards['graph_nodes'])}" + _order(graph, "node_id"), p=pack
    ):
        while doc and tuple(doc[:2]) < (key, space or ""):
            counts["documents_without_node"] += 1
            doc = next(records, None)
        matched = doc if doc and tuple(doc[:2]) == (key, space) else None
        if matched:
            doc = next(records, None)
        props = _properties(raw)
        if props is None:
            unreadable.add(key)
            counts["rows_unreadable"] += 1
            continue
        props = _content(props)
        if matched:
            stored = _properties(matched[3])
            if stored is None:
                counts["documents_unreadable"] += 1
            else:
                if kind != matched[2] or canonical_json(props) != canonical_json(_content(stored)):
                    counts["documents_differ"] += 1
                props = stored
        else:
            counts["nodes_without_document"] += 1
        props = without_fork_source(_mask(props))
        label, quality = display_label(props, key), props.get("quality")
        yield {"id": key, "label": label if isinstance(label, str) else key, "space": space,
               "node_type": kind, "properties": props, "evidence_refs": _refs(props),
               "quality": quality if isinstance(quality, dict) else {}}
    counts["documents_without_node"] += int(doc is not None) + sum(1 for _ in records)


def _other_edges(graph, pack, guards):
    """Count the edges at the nodes of this pack that name another pack, and those that can name none."""
    # UNION counts each edge once when both ends belong to the pack.
    node = _in_pack(graph, "n.", safe=guards["graph_nodes"])
    edge = _in_pack(graph, "e.", safe=guards["graph_edges"])
    kind = "json_type" if _dialect(graph) is SQLITE else "jsonb_typeof"
    readable = f"{kind}(e.properties)='object'"
    if guards["graph_edges"]:
        readable = f"CASE WHEN {json_valid_expr('e.properties')} THEN {readable} ELSE FALSE END"
    hits = " UNION ".join(
        f"SELECT e.from_id,e.relation,e.to_id,({readable}) AS readable FROM graph_nodes n "
        f"JOIN graph_edges e ON e.{end}=n.node_id WHERE {node} AND NOT COALESCE({edge}, FALSE)"
        for end in ("from_id", "to_id"))
    return _query(graph, "SELECT count(*) FILTER (WHERE readable),count(*) FILTER (WHERE NOT readable) "
                  f"FROM ({hits}) AS hits", p=pack).fetchone()


def _edges(graph, pack, counts, guards, unreadable, mask=_mask):
    where = _in_pack(graph, "e.", safe=guards["graph_edges"])
    left = _in_pack(graph, "a.", safe=guards["graph_nodes"])
    right = _in_pack(graph, "b.", safe=guards["graph_nodes"])
    sql = ("SELECT e.from_id,e.to_id,a.space_id,b.space_id,e.relation,e.properties,"
           f"({left}),({right}),a.node_id,b.node_id,e.from_type,e.to_type "
           "FROM graph_edges e LEFT JOIN graph_nodes a ON a.node_id=e.from_id "
           "LEFT JOIN graph_nodes b ON b.node_id=e.to_id "
           f"WHERE {where}" + _order(graph, "e.from_id", "e.relation", "e.to_id"))
    for a, b, sa, sb, rel, raw, x, y, first, last, ta, tb in _query(graph, sql, p=pack):
        props = _properties(raw)
        if props is None:
            counts["rows_unreadable"] += 1
        elif first is None or last is None or a in unreadable or b in unreadable:
            counts["edges_without_node"] += 1
        elif not x or not y:
            counts["edges_to_other_packs"] += 1
        else:
            confidence = props.get("confidence")
            yield {"id": f"edge:{len(a)}:{a}{len(rel)}:{rel}{b}", "from_id": a, "to_id": b,
                   "from_space": sa, "to_space": sb, "from_type": ta, "to_type": tb,
                   "relation": rel, "properties": mask(props),
                   "confidence": confidence if type(confidence) in (int, float) else None,
                   "evidence_refs": _refs(props)}


def _sources(docs, pack, counts, guards, mask=_mask):
    sql = ("SELECT s.source_id,s.text,s.metadata,i.source_id,i.source_integrity "
           "FROM doc_sources s LEFT JOIN doc_source_integrity i ON i.source_id=s.source_id"
           if _has(docs, "doc_source_integrity") else
           "SELECT s.source_id,s.text,s.metadata,NULL,NULL FROM doc_sources s")
    dialect = _dialect(docs)
    field = dialect.json_get_safe if guards["doc_sources"] else dialect.json_get
    sql += " WHERE " + " OR ".join(f"{field('s.metadata', k)}=:p" for k in ("pack_id", "source"))
    for key, body, raw, helper, state in _query(docs, sql + _order(docs, "s.source_id"), p=pack):
        meta = _properties(raw)
        if meta is None:
            counts["rows_unreadable"] += 1
            continue
        if ownership.source_owner(meta) != pack:
            continue  # Another pack owns this row. Only its `source` has the name of this pack.
        counts["sources_without_pack_id"] += int(meta.get("pack_id") != pack)
        state = decode_integrity_value(state, encoded_json=isinstance(docs, sqlite3.Connection))
        flags = {"helper_present": helper is not None, "legacy_complete": False}
        complete, digest = classify_integrity(body, state, **flags)
        if not complete and source_state_kind(state, **flags) != "unknown":
            complete = None
            counts["source_integrity_differs"] += int(helper is not None)
        yield {"id": key, "text": body, "metadata": mask(meta),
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
            try:
                data = (value + "\n" if lines else value).encode()
            except UnicodeEncodeError:
                data = (json.dumps(row, ensure_ascii=True, allow_nan=False) + "\n").encode()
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
    guards = {table: _needs_guard(db, table, pack) for db, table in (
        (graph, "graph_nodes"), (graph, "graph_edges"), (docs, "doc_nodes"), (docs, "doc_sources"))}
    stats = {"status": "ok", "pack_id": pack}
    # Both sets together hold at most one id per graph node.
    unreadable, endpoints = set(), set()

    def measure(kind, rows):
        for row in rows:
            if kind == "edges":
                endpoints.update((row["from_id"], row["to_id"]))
            counts["local_paths"] += int(_path(row["id"]) or _path(row.get("metadata")))
            refs = row.get("evidence_refs")
            if refs:
                counts[kind] += len(refs)
                counts["with_" + kind] += 1
            yield row

    def ingest():
        # A ZIP writer can open only one member at a time. Replay the pinned rows.
        for kind, rows in (("node", _nodes(graph, docs, pack, Counter(), guards, unreadable)),
                           ("edge", _edges(graph, pack, Counter(), guards, unreadable))):
            for row in rows:
                yield {"kind": kind, "payload": row}

    for kind, name, rows in (
        ("nodes", "graph/nodes.jsonl", _nodes(graph, docs, pack, counts, guards, unreadable)),
        ("edges", "graph/edges.jsonl", _edges(graph, pack, counts, guards, unreadable)),
        ("sources", "sources/index.jsonl", _sources(docs, pack, counts, guards)),
    ):
        _write(archive, files, name, measure(kind, rows))
        stats[kind] = files[name]["rows"]
        event(kind, stats[kind])
    _write(archive, files, "evidence/index.jsonl", ())
    _write(archive, files, "neo4j/opencrab_ingest.jsonl", ingest())
    nodes, edges = stats["nodes"], stats["edges"]
    counts["incoming_from_other_packs"], unowned = _other_edges(graph, pack, guards)
    counts["rows_unreadable"] += unowned
    report = assembler.quality_report(
        edges, nodes - len(endpoints), 0, counts["nodes"], counts["nodes"],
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
        "incoming_from_other_packs", "rows_unreadable")}
    stats["notes"] = {k: counts[k] for k in (
        "nodes_without_document", "documents_differ", "sources_without_pack_id",
        "source_integrity_differs", "local_paths", "documents_unreadable")}
    return stats


@contextmanager
def _delay_stop():
    """Hold SIGINT and SIGTERM, then send them again to their own handlers in order."""
    if threading.current_thread() is not threading.main_thread():
        yield  # Python runs the handlers in the main thread only.
        return
    held, handlers, delayed = [], {}, True

    def hold(number, frame):
        if delayed:
            held.append(number)
        else:  # A stop cut the change back short. Finish it, then stop.
            signal.signal(number, handlers[number])
            handlers[number](number, frame)

    def resend():
        for number in held:
            signal.raise_signal(number)

    with ExitStack() as undo:  # Each step gets its turn even if a signal stops the one before it.
        undo.callback(resend)
        try:
            for number in (signal.SIGTERM, signal.SIGINT):
                handler = signal.getsignal(number)
                if callable(handler):  # An ignored or default signal cannot raise here.
                    handlers[number] = handler
                    undo.callback(signal.signal, number, handler)
                    signal.signal(number, hold)
            yield
        finally:
            delayed = False


def _first_stop(exc, outer):
    """Return the stop that a later cleanup error replaced, or ``exc``. The caller handles ``outer`` already."""
    stop = exc
    while stop is not None and stop is not outer:
        if isinstance(stop, (KeyboardInterrupt, SystemExit)):
            return stop
        stop = stop.__context__
    return exc


def _publish(pending, output):
    """Publish the finished file. Reserve the name only if a hard link is unavailable."""
    try:
        os.link(pending, output)
    except FileExistsError:
        raise AdminError("output_exists") from None
    except OSError as exc:
        # Windows reports EINVAL for a volume without hard links, such as exFAT.
        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS, errno.EXDEV, errno.EMLINK,
                             errno.EINVAL):
            raise
        try:
            fd = os.open(output, os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise AdminError("output_exists") from None
        try:
            os.close(fd)
            os.replace(pending, output)
        except OSError:
            output.unlink()
            raise


def export_pack(cfg, pack: str, output: Path) -> dict:
    """Read one snapshot into a temporary file, then give the finished file its name."""
    run, start, outer = uuid.uuid4().hex, time.monotonic(), sys.exception()

    def event(phase, rows=0):
        with suppress(Exception):
            logging.getLogger(__name__).info(json.dumps({
                "schema": 1, "event": "pack_export", "run_id": run, "phase": phase,
                "elapsed": round(time.monotonic() - start, 3), "rows": rows}))

    event("started")
    pending = None
    try:
        with ExitStack() as stack, ExitStack() as files:
            snapshot = stack.enter_context(_snapshot(cfg, pack))
            event("snapshot")
            with suppress(FileNotFoundError):
                output.lstat()
                raise AdminError("output_exists")
            with _delay_stop():  # A stop between these lines would lose the new file.
                # An absolute path can name another folder than ``output`` does, for example after "link/..".
                name = os.path.join(output.parent, f".opencrab-{run}.tmp")
                fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                pending = name
                file = files.enter_context(os.fdopen(fd, "w+b"))
            with zipfile.ZipFile(file, "w", allowZip64=True) as archive:
                result = _archive(archive, cfg, pack, snapshot, event)
            stack.close()
            result["bytes"] = file.tell()
            file.seek(0)
            result["sha256"] = hashlib.file_digest(file, "sha256").hexdigest()
        with _delay_stop():
            _publish(pending, output)
        event("completed")
        return result
    except BaseException as error:
        exc = _first_stop(error, outer)  # ZipFile raises ValueError if a member is still open.
        event("failed" if isinstance(exc, Exception) else "cancelled")
        if isinstance(exc, AdminError) or not isinstance(exc, Exception):
            raise exc
        raise AdminError(error_name(exc), error_detail(exc)) from None
    finally:
        if pending:
            with suppress(OSError):  # The name is private. A leftover changes no result.
                os.unlink(pending)
