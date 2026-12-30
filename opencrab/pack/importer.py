"""Plan a private pack transfer and publish only the verified reservation."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import sqlite3
import time
from collections import Counter
from contextlib import closing, nullcontext, suppress

from sqlalchemy import text

from opencrab.auth import Principal, get_local_user, principal_scope
from opencrab.common.graph_identity import normalize_edge_properties, prepare_node
from opencrab.common.ids import canonical_json
from opencrab.common.pack_tags import canonicalize_pack_alias, strip_retired_keys
from opencrab.common.provenance import WRITER_NAMES
from opencrab.grammar import causal
from opencrab.grammar.validator import GrammarValidationError, validate_edge
from opencrab.locking import write_lock
from opencrab.ontology import builder
from opencrab.ontology.bm25 import _node_text
from opencrab.ontology.claim_status import is_promoted
from opencrab.pack import export, ownership
from opencrab.pack import fork_remap as remap
from opencrab.pack.export import _query
from opencrab.pack.fork import _fork_leg_ok
from opencrab.pack.import_archive import Mapping, check, staged
from opencrab.pack.register import TITLE_LIMIT
from opencrab.pack.write_gate import authorize_fork_copy
from opencrab.stores._source_integrity import SourceCopyState
from opencrab.stores._source_tables import VECTOR_TABLE_PENDING
from opencrab.stores._sql_doc_base import node_spaces_cte
from opencrab.stores.sql_store import shared_write_unit
from opencrab.versions.admin import AdminError


class _Errors(Counter):
    """Count grammar errors by kind. The kinds after the first 100 share one count."""

    def add(self, *key):
        self[key if key in self or len(self) < 100 else (None, "more")] += 1


def _digest(value):
    return int.from_bytes(hashlib.sha256(canonical_json(value).encode()).digest(), "big")


def _fingerprint(axis, row):
    if axis == "sources":
        fields, props = ("id", "text", "complete"), row["metadata"]
    elif axis in ("nodes", "graph"):
        fields, props = ("id", "space", "node_type"), row["properties"]
    else:
        fields = ("from_id", "from_type", "from_space", "relation", "to_id", "to_type", "to_space")
        props = row["properties"]
    return _digest([*(row[k] for k in fields), props])


def _plan(db, manifest, dst, principal, notes, errors, graph_store):
    from opencrab.common.json_walk import has_nul

    src = manifest["pack_id"]
    refuses_nul = getattr(graph_store, "refuses_nul", False)
    form = graph_store.stored_form
    nul_rows = int(refuses_nul and has_nul((manifest["transfer"]["title"], manifest["description"])))
    ids, nodes = Mapping(db), Mapping(db, "node")
    changed = Mapping(db, "new!=old")
    anchor, named = ownership.anchor_node_id(dst), False
    stamp = dict(pack_id=dst, principal=principal, origin="server")
    sums = Counter()
    for rid, axis, old, raw in db.execute("SELECT rowid,axis,old,data FROM items"):
        row = json.loads(raw)
        name = "metadata" if axis == "sources" else "properties"
        kind = row["node_type"] if axis == "nodes" else row["relation"] if axis == "edges" else "source"
        orig = row[name]
        if axis != "sources":
            orig = remap.edge_content(orig) if axis == "edges" else remap.node_content(orig)
        try:
            canonicalize_pack_alias(orig)  # The row still has the name of the source pack.
        except ValueError:
            errors.add(kind, "pack")
        orig = strip_retired_keys(orig)
        props = remap.remap_props(orig, ids, src_pack=src, dst_pack=dst)
        props["pack_id"] = dst
        for key in remap.OWNER_KEYS:
            if key in props:
                props[key] = principal.user_id
        if axis != "edges":
            row["id"] = ids[old]
            writer = orig.get("source")
            if isinstance(writer, str) and writer in WRITER_NAMES and remap.own_text_root(old, src):
                props["source"] = orig["source"]
        if axis == "edges":
            a, b, rel = row["from_space"], row["to_space"], row["relation"]
            for end in ("from_id", "to_id"):
                row[end] = ids[row[end]]
            if causal.is_causal(a, rel, b):
                props = remap.remap_evidence_ids(props, ids, nodes)
        elif axis == "nodes":
            if row["node_type"] == "TextUnit":
                remap.remap_text_source(old, row["id"], orig.get("source_id"), props, ids)
            notes["promoted_claims"] += is_promoted(row["node_type"], props)
        else:
            row["complete"] = bool(row["complete"])
            props["user_id"] = principal.user_id
        named = named or any(props.get(key) == anchor for key in remap.REFERENCE_KEYS)
        notes["leftover_ids"] += remap.leftover_ids(props, changed, old).total()
        if refuses_nul and has_nul((props, kind, row.get("text") if axis == "sources" else None)):
            nul_rows += 1
            continue
        try:
            if axis == "nodes":
                props = builder.validate_node_input(props, space=row["space"], node_type=kind,
                                                    **stamp)
            elif axis == "edges":
                validate_edge(a, b, rel).raise_if_invalid()
                props = builder._stamped_edge_properties(props, **stamp)
                props = normalize_edge_properties(row["from_id"], rel, row["to_id"], props,
                                                  reject_reserved_marker=True)
            # 지문은 저장소가 돌려줄 값으로 계산한다. 임베딩과 쓰기에는 입력값을 쓴다.
            stored = form(props)
            sums[axis] += _fingerprint(axis, {**row, name: stored})
            if axis == "nodes":
                node = prepare_node(kind, row["id"], stored, row["space"])[1]
                sums["graph"] += _fingerprint("graph", dict(row, properties=node))
        except GrammarValidationError as exc:
            if exc.reason[2] == "required":
                from opencrab.schemas.loader import load_type_schema, required_properties

                for key in required_properties(load_type_schema(kind)).keys() - props.keys():
                    errors.add(kind, "property", key, "required")
            else:
                errors.add(kind, *exc.reason[:3])
        except ValueError:
            errors.add(kind, "relation" if axis == "edges" else "properties")
        row[name] = props
        data = json.dumps(row, ensure_ascii=False)
        db.execute("UPDATE items SET data=? WHERE rowid=?", (data, rid))
    return sums, named, nul_rows


def _absent(graph, docs, vec, table):
    """Name the tables that a new installation did not make yet. Refuse a lost table."""
    tables = ((graph, "graph_nodes"), (graph, "graph_edges"), (docs, "doc_nodes"),
              (docs, "doc_sources"), (vec, table))
    absent = {name for db, name in tables if not export._has(db, name)}
    if absent:
        if docs is graph and isinstance(graph, sqlite3.Connection):
            new = export._has(graph, VECTOR_TABLE_PENDING)
        else:
            new = not any(name not in absent and _query(db, f"SELECT 1 FROM {name} LIMIT 1").fetchone()
                          for db, name in tables)
        if new and not isinstance(graph, sqlite3.Connection):
            # 내용 표가 모두 사라져도 등록부에는 마지막 적재 시각이 남는다.
            new = not _query(graph, "SELECT 1 FROM packs WHERE ingested_at IS NOT NULL LIMIT 1").fetchone()
        check(new, "store_table_missing")
    return absent


def _slots(graph, docs, vec, table, keys, paired=(), pack=None, absent=()):
    args = {f"k{i}": key for i, key in enumerate(keys)}
    values = "(" + ",".join(":" + k for k in args) + ")"
    docs_sql = (node_spaces_cte("doc_nodes") + "SELECT node_id FROM doc_nodes "
                "WHERE space IN (SELECT s FROM spaces) AND node_id IN ")
    counts = Counter()
    for axis, conn, name, sql in (
        ("nodes", graph, "graph_nodes", "SELECT node_id FROM graph_nodes WHERE node_id IN "),
        ("documents", docs, "doc_nodes", docs_sql),
        ("sources", docs, "doc_sources",
         "SELECT source_id,metadata FROM doc_sources WHERE source_id IN "),
        ("vectors", vec, table, f"SELECT node_id,pack_id FROM {table} WHERE node_id IN "),
    ):
        if name in absent:
            continue
        if axis == "vectors" and isinstance(vec, sqlite3.Connection):
            # Drive one primary key lookup per id from the batch.
            rows = _query(vec, f"SELECT v.node_id,v.pack_id FROM json_each(:keys) k "
                          f"CROSS JOIN {table} v ON v.node_id=k.value", keys=json.dumps(keys))
        else:
            rows = _query(conn, sql + values, **args)
        found, expected = set(), set(paired) if axis in ("sources", "vectors") else set()
        for row in rows:
            if row[0] in expected:
                expected.remove(row[0])
                owner = row[1]
                if axis == "sources":
                    owner = ownership.source_owner(export._properties(owner) or {})
                check(owner == pack, "reservation_lost")
            else:
                found.add(row[0])
        check(not expected, "reservation_lost")
        counts[axis] = len(found)
    return counts


def _taken(directory, pack, graph, docs, vec, table, absent):
    """Answer as ``ownership._id_holder`` does, on the connections of the check."""
    single = docs is graph and isinstance(graph, sqlite3.Connection)
    if not single and ownership._delete_journal_exists(pack, directory):
        return True
    for name, state in (("pack_delete_operations", " AND state='pending'"),
                        ("version_loader_builds", "")):
        if export._has(graph, name) and _query(
            graph, f"SELECT 1 FROM {name} WHERE pack_id=:p{state} LIMIT 1", p=pack
        ).fetchone():
            return True
    for db, name in ((graph, "graph_nodes"), (graph, "graph_edges"),
                     (docs, "doc_nodes"), (vec, table)):
        if name in absent:
            continue
        where = "pack_id=:p" if db is vec and name == table else export._in_pack(
            db, safe=export._needs_guard(db, name, pack))
        if _query(db, f"SELECT 1 FROM {name} WHERE {where} LIMIT 1", p=pack).fetchone():
            return True
    if "doc_sources" in absent:
        return False
    guards = {"doc_sources": export._needs_guard(docs, "doc_sources", pack)}
    return next(export._sources(docs, pack, Counter(), guards), None) is not None


def _preflight(cfg, db, m, pack, table, new_ids):
    counts = m["counts"]
    notes = dict(promoted_claims=0, leftover_ids=0)
    result = dict(status="checked", nodes=counts["nodes"], edges=counts["edges"],
                  sources=counts["chunks"],
                  embed=db.execute("SELECT count(*) FROM ids WHERE node OR source").fetchone()[0],
                  notes=notes, blockers={})
    blocked = result["blockers"]
    conflicts, errors = Counter(), _Errors()
    with export._snapshot(cfg, pack, target=table) as (graph, docs, (uid, taken), vec):
        principal = Principal(user_id=uid, is_local=True, disabled=False)
        absent = _absent(graph, docs, vec, table)
        if taken or _taken(cfg.local_data_dir, pack, graph, docs, vec, table, absent):
            blocked["pack_taken"] = 1
        # Only the anchor follows the pack name. A property can name an anchor that the archive lacks.
        anchor = ownership.anchor_node_id(pack)
        held = _slots(graph, docs, vec, table, [anchor], absent=absent)
        cursor = db.execute("SELECT new FROM ids WHERE (node OR source) AND new!=?", (anchor,))
        while batch := cursor.fetchmany(256):
            conflicts.update(_slots(graph, docs, vec, table, [r[0] for r in batch],
                                    absent=absent))
    from opencrab.stores.local_graph_store import LocalGraphStore
    from opencrab.stores.pg_graph_store import PGGraphStore

    graph_store = PGGraphStore if cfg.storage_mode == "pg" else LocalGraphStore
    sums, named, nul_rows = _plan(db, m, pack, principal, notes, errors, graph_store)
    owned = db.execute("SELECT 1 FROM ids WHERE new=? AND (node OR source)", (anchor,)).fetchone()
    hints = ["--pack-id"] if blocked else []
    if conflicts.total():
        hints.append("--new-ids")
    if (owned or named) and held.total():
        hints.append("--pack-id")
        conflicts.update(held)
    if conflicts.total():
        blocked["id_conflict"] = dict(conflicts)
    if nul_rows:
        blocked["unsupported_nul"] = nul_rows
    if errors:
        blocked["grammar_mismatch"] = [dict(type=k, reason=reason, count=n)
                                       for (k, *reason), n in errors.items()]
    if blocked:
        result.update(status="refused", error=next(iter(blocked)), detail=" ".join(dict.fromkeys(hints)))
    return result, principal, sums, anchor if named and not owned else None


def _nodes(db, table, space, pack, guards):
    where = export._in_pack(db, safe=guards[table])
    sql = f"SELECT node_id,node_type,{space},properties FROM {table} WHERE {where}"
    for key, kind, name, raw in _query(db, sql, p=pack):
        props = export._properties(raw)
        check(props is not None, "verification_failed")
        yield dict(id=key, node_type=kind, space=name, properties=props)


def _vector_digest(key, body, metadata):
    # 노드 전용 벡터에는 사용자 키가 없다. 원문은 키의 유무와 값도 대조한다.
    owners = {k: metadata[k] for k in remap.OWNER_KEYS if k in metadata}
    return _digest([key, body, owners])


def _verify(cfg, pack, table, counts, sums):
    from opencrab.stores import pg_vector_store, sqlite_vec_store

    issues = Counter()
    with export._snapshot(cfg, pack, target=table) as (graph, docs, _, vec):
        guards = {name: export._needs_guard(conn, name, pack) for conn, name in (
            (graph, "graph_nodes"), (graph, "graph_edges"),
            (docs, "doc_nodes"), (docs, "doc_sources"))}
        for axis, rows in (
            ("graph", _nodes(graph, "graph_nodes", "space_id", pack, guards)),
            ("nodes", _nodes(docs, "doc_nodes", "space", pack, guards)),
            ("edges", export._edges(graph, pack, issues, guards, set(), dict)),
            ("sources", export._sources(docs, pack, issues, guards, dict)),
        ):
            number = value = 0
            for row in rows:
                number += 1
                value += _fingerprint(axis, row)
            planned = counts["nodes" if axis == "graph" else axis]
            check(number == planned and value == sums[axis], "verification_failed")
        check(not issues.total(), "verification_failed")
        backend = sqlite_vec_store if isinstance(vec, sqlite3.Connection) else pg_vector_store
        number = value = 0
        sql = f"SELECT node_id,document,metadata FROM {table} WHERE pack_id=:p"
        for key, body, raw in _query(vec, sql, p=pack):
            fields = backend._metadata_fields(raw)
            check(not fields.get("property_decode_error")
                  and fields["metadata"].get("pack_id") == pack, "verification_failed")
            number += 1
            value += _vector_digest(key, body, fields["metadata"])
        check(number == counts["embed"] and value == sums["vectors"], "verification_failed")


def _batches(db, axis):
    rows, size = [], 0
    for data, paired in db.execute(
        "SELECT data,source FROM items LEFT JOIN ids USING(old) WHERE axis=? ORDER BY old", (axis,)
    ):
        more = len(data.encode())
        if rows and (len(rows) == 32 or size + more > 1 << 20):
            yield rows
            rows, size = [], 0
        rows.append((json.loads(data), paired))
        size += more
    if rows:
        yield rows


def _prepare(vec, axis, rows, pack, event):
    if axis == "edges":
        return None
    keys, texts, metadata = [], [], []
    for r, paired in rows:
        key = r["id"]
        if axis == "sources":
            texts.append(r["text"])
            metadata.append(r["metadata"])
        elif axis == "nodes" and not paired:
            texts.append(_node_text(dict(r, node_id=key)))
            metadata.append(builder.node_vector_metadata(r["space"], key, pack))
        else:
            continue
        keys.append(key)
    if keys:
        for attempt in range(3):
            try:
                return texts, metadata, keys, vec.prepare_upsert_vectors(texts)
            except Exception as exc:
                if attempt == 2:
                    raise AdminError("embedding_failed", export.error_detail(exc)) from None
                event("embedding_retry", len(keys), attempt + 1)


def _write(st, axis, rows, pack, inc, prepared):
    build = builder.OntologyBuilder(st.graph, st.doc, st.sql, vec=st.vector)
    opts = dict(pack_id=pack, origin="server", fork_copy=True, _loader_write=True,
                _expected_pack_incarnation=inc)
    for r, _ in rows:
        if axis == "sources":
            state = SourceCopyState(st.doc._dialect.name, r["id"], r["text"], r["text_sha256"],
                                    r["complete"])
            st.doc.write_source_copy(r["id"], r["text"], r["metadata"], state)
        elif axis == "nodes":
            receipt = build.add_node(r["space"], r["node_type"], r["id"], r["properties"],
                                     write_vector=False, **opts)
            check(_fork_leg_ok(receipt, "node"), "write_failed")
        else:
            receipt = build.add_edge(r["from_space"], r["from_id"], r["relation"], r["to_space"],
                                     r["to_id"], properties=r["properties"], **opts)
            check(_fork_leg_ok(receipt, "edge"), "write_failed")
    if prepared:
        check(st.vector.upsert_precomputed(*prepared) == prepared[2], "write_failed")


def _change(sql, pack, user, tag, inc, status):
    statement = ("UPDATE packs SET status=:status, updated_at=CURRENT_TIMESTAMP, "
                 "forked_from=CASE WHEN :status='ready' THEN NULL ELSE forked_from END "
                 "WHERE pack_id=:p AND owner_id=:u AND status='creating' AND forked_from=:tag")
    args = dict(p=pack, u=user, tag=tag, status=status)
    ok = ownership._guarded_pack_change(sql, pack, statement, args, incarnation=inc)
    if ok is None:
        from opencrab.stores._pg_data_dir import pack_write

        with pack_write(sql._engine) as conn:
            ok = conn.execute(text(statement), args).rowcount == 1
    return ok


def _apply(cfg, db, m, pack, table, result, principal, sums, anchor, st, event):
    sql, uid = st.sql, principal.user_id
    shared = getattr(sql, "shared_file", None)
    inc = secrets.token_hex(16) if shared else None
    tag = ownership.IMPORT_PREFIX + secrets.token_hex(16)
    stores = ownership.ContentStores(st.graph, st.doc, st.vector)
    reserved = False
    try:
        with write_lock(cfg.local_data_dir):
            check(get_local_user(sql) == principal, "reservation_lost")
            reserved = ownership._claim_pack_id(
                sql, pack, uid, m["transfer"]["title"], m["description"], tag,
                status="creating", incarnation=inc, stores=stores)
            if not reserved:
                raise AdminError("pack_taken", "--pack-id")
        event("reserved")
        for axis in ("sources", "nodes", "edges"):
            count = 0
            for rows in _batches(db, axis):
                prepared = _prepare(st.vector, axis, rows, pack, event)
                unit = shared_write_unit(sql) if shared else nullcontext()
                with write_lock(cfg.local_data_dir), unit:
                    row = ownership.get_pack(sql, pack)
                    check(row and row["forked_from"] == tag and row["owner_id"] == uid
                          and row["status"] == "creating" and get_local_user(sql) == principal,
                          "reservation_lost")
                    if shared:
                        check(shared.pack_incarnation(pack) == inc, "reservation_lost")
                        shared.require_write_layout(node_indexes=True, docs=st.doc,
                                                    graph=st.graph, vec=st.vector)
                        shared.validate_pack_writes({pack: inc})
                        shared._uow.requested_pack = pack
                    authorize_fork_copy(sql, principal, pack)
                    _recheck(st, axis, rows, table, pack)
                    _write(st, axis, rows, pack, inc, prepared)
                    ownership.record_pack_write(sql, pack, ingested=True, fork=(uid, tag))
                if prepared:
                    texts, metadata, keys, _ = prepared
                    sums["vectors"] += sum(map(_vector_digest, keys, texts, metadata))
                count += len(rows)
                event(axis, count)
        try:
            _verify(cfg, pack, table, result, sums)
            event("verified", result["embed"])
        except AdminError:
            raise
        except Exception as exc:
            raise AdminError("verification_failed", export.error_detail(exc)) from None
        with write_lock(cfg.local_data_dir):
            if anchor:
                _check_slots(st, table, [anchor], pack)
            check(get_local_user(sql) == principal and _change(sql, pack, uid, tag, inc, "ready"),
                  "reservation_lost")
        result["status"] = "ready"
        return result
    except (Exception, KeyboardInterrupt, SystemExit) as exc:
        if not reserved and isinstance(exc, Exception):
            raise
        error = exc if isinstance(exc, AdminError) else AdminError(
            "write_failed", export.error_detail(exc))
        result.update(error.payload(), status="creating")
        result["retry"] = ("packs repair-registry --older-than SECONDS --apply, packs delete, packs import"
                           if shared else "packs import --pack-id NAME --new-ids")
        try:
            with write_lock(cfg.local_data_dir):
                if _change(sql, pack, uid, tag, inc, "partial"):
                    result["status"] = "partial"
                    if shared:
                        result["retry"] = "packs delete, packs import"
                else:
                    result.update(status="reservation_lost", error="reservation_lost", retry=None)
        except Exception as cleanup:
            result["cleanup_error"] = export.error_detail(cleanup)
        if isinstance(exc, SystemExit):
            raise
        if isinstance(exc, KeyboardInterrupt):
            event("cancelled")
        return result


def _recheck(st, axis, rows, table, pack):
    if axis == "edges":
        for r, _ in rows:
            check(st.graph.get_edge(r["from_type"], r["from_id"], r["relation"],
                                    r["to_type"], r["to_id"]) is None, "reservation_lost")
        return
    paired = {r["id"] for r, pair in rows if axis == "nodes" and pair}
    _check_slots(st, table, [r["id"] for r, _ in rows], pack, paired)


def _check_slots(st, table, keys, pack, paired=()):
    with (nullcontext(None) if st.sql._is_sqlite else st.sql._engine.connect()) as conn:
        graph, docs, vec = ((st.graph._conn, st.doc._conn, st.vector._conn) if conn is None
                            else (conn, conn, conn))
        check(not _slots(graph, docs, vec, table, keys, paired, pack).total(), "reservation_lost")


def import_pack(cfg, path, pack=None, *, new_ids=False, apply=False, progress=lambda *_: None):
    run, start = secrets.token_hex(16), time.monotonic()
    cancelled = False

    def event(phase, rows=0, retry=0):
        nonlocal cancelled
        cancelled = phase == "cancelled"
        with suppress(Exception):
            logging.getLogger(__name__).info(json.dumps({
                "schema": 1, "event": "pack_import", "run_id": run, "phase": phase,
                "elapsed": round(time.monotonic() - start, 3), "rows": rows, "retry": retry}))
        if phase in ("sources", "nodes", "edges"):
            progress(phase, rows)

    event("started")
    try:
        result = _import(cfg, path, pack, new_ids, apply, event)
    except BaseException as exc:
        event("failed" if isinstance(exc, Exception) else "cancelled")
        raise
    if not cancelled:
        event("failed" if "error" in result else "completed")
    return result


def _import(cfg, path, pack, new_ids, apply, event):
    from opencrab.cli import _make_stores

    pg = cfg.storage_mode == "pg"
    backend = "pgvector" if pg else "sqlite-vec"
    check(cfg.vector_backend_resolved == backend, "unsupported_backend")
    table = cfg.embed_collection if pg else cfg.vector_collection
    check(re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", table), "unsupported_backend")
    with staged(cfg, path, pack, new_ids) as (db, m, dst):
        check(not pg or len(m["transfer"]["title"] or "") <= TITLE_LIMIT, "title_too_long")
        event("staged", sum(m["counts"][k] for k in ("nodes", "edges", "chunks")))
        result, principal, sums, anchor = _preflight(cfg, db, m, dst, table, new_ids)
        event("checked", result["embed"])
        if not apply or result["blockers"]:
            return result
        with principal_scope(principal), closing(_make_stores(
            cfg, graph=True, doc=True, vector=True, sql=True, json_errors=True, embeds=bool(result["embed"])
        )) as stores:
            return _apply(cfg, db, m, dst, table, result, principal, sums, anchor, stores, event)
