"""Persisted full node BM25 index inside the SQLite doc store (#541).

The index keeps the token stream of ``text_cues.tokenize`` in an FTS5
contentless table. Python computes the score with the same function as the
memory ``BM25Index`` (``bm25.bm25_score``), so the only change against the
memory index is the indexed range: every ``doc_nodes`` row instead of a
recent-first window. The design is ``docs/issue-541-db-bm25.md``.

All functions take an open ``sqlite3.Connection``. The caller owns the
transaction: ``LocalSQLDocStore`` wraps writes in its write transaction and
reads in one read transaction.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from opencrab.observability.error_origin import with_log_reason
from opencrab.stores import _fts_rowid_guard as _rowid_guard
from opencrab.stores import _node_bm25_cache as _cache
from opencrab.stores import _node_bm25_prune as _prune
from opencrab.stores import _node_bm25_scope as _scope
from opencrab.stores._fts_words import known_words
from opencrab.stores._source_fts_sqlite import DerivedRowProtectionError

if TYPE_CHECKING:
    from opencrab.ontology.bm25 import Respelled

logger = logging.getLogger(__name__)

FORMAT = "1"
PREFIX = "doc_nodes_bm25"
FTS = f"{PREFIX}_fts"
VROW = f"{PREFIX}_vrow"
VINST = f"{PREFIX}_vinst"
DOCS = f"{PREFIX}_docs"
STATS = f"{PREFIX}_stats"
PENDING = f"{PREFIX}_pending"
META = f"{PREFIX}_meta"
TRIGGERS = (f"{PREFIX}_ai", f"{PREFIX}_au", f"{PREFIX}_ad")
# FTS5가 만드는 그림자 표의 정의.
FTS_SHADOWS = {
    f"{FTS}_data": "(id INTEGER PRIMARY KEY, block BLOB)",
    f"{FTS}_idx": "(segid, term, pgno, PRIMARY KEY(segid, term)) WITHOUT ROWID",
    f"{FTS}_docsize": "(id INTEGER PRIMARY KEY, sz BLOB, origin INTEGER)",
    f"{FTS}_config": "(k PRIMARY KEY, v) WITHOUT ROWID",
}
# 색인이 쓰는 모든 이름. 지금 없는 객체의 이름도 든다.
OBJECT_NAMES = (VINST, VROW, FTS, DOCS, STATS, PENDING, META, *FTS_SHADOWS, *TRIGGERS)

STATE_BACKFILL = "backfill"
STATE_READY = "ready"

# FTS5 cuts terms longer than 32768 bytes. Longer tokens become a surrogate
# term: U+2063 (not a \w character, so tokenize never emits it) followed by the
# SHA-256 of the token. Design 4.3.
_TERM_MAX_BYTES = 1024
_SURROGATE_MARK = "⁣"

# Rows read per verification or backfill query. Operational values only.
_SCAN_BATCH = 1000

PENDING_WARNING = "BM25 coverage pending changes: {n} node rows are not indexed yet"
UNAVAILABLE_WARNING = "BM25 coverage unavailable: node index query failed"

# Log slow searches without changing the response or its size (#1318).
LEG_BUDGET_MS = 500.0


class IndexFormatMismatchError(RuntimeError):
    """The index ``meta`` has a format that this code does not write."""


class ReindexError(RuntimeError):
    """``reindex_key`` failed for one key; the message names the key."""


class IndexIntegrityError(RuntimeError):
    """The snapshot of a ``ready`` index fails a serving check (#554).

    The message names the broken condition, not its cause.
    """


RowToNode = Callable[[Any], dict[str, Any]]


def _q(name: str) -> str:
    return f'"{name}"'


def ddl_statements() -> list[str]:
    """Return the CREATE statements of every index object (all IF NOT EXISTS)."""
    pend_ins = (
        "INSERT INTO {p}(space, node_id) SELECT {r}.space, {r}.node_id "
        "WHERE NOT EXISTS (SELECT 1 FROM {p} WHERE space={r}.space AND node_id={r}.node_id);"
    )
    return [
        f"CREATE TABLE IF NOT EXISTS {META} (key TEXT PRIMARY KEY, value TEXT)",
        f"CREATE TABLE IF NOT EXISTS {STATS} ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), doc_count INTEGER NOT NULL, "
        "total_len INTEGER NOT NULL)",
        f"CREATE TABLE IF NOT EXISTS {DOCS} ("
        "doc_key INTEGER PRIMARY KEY, space TEXT NOT NULL, node_id TEXT NOT NULL, "
        "pack_id TEXT NOT NULL, dl INTEGER NOT NULL, updated_at TEXT NOT NULL, "
        "UNIQUE (space, node_id))",
        f"CREATE TABLE IF NOT EXISTS {PENDING} ("
        "space TEXT NOT NULL, node_id TEXT NOT NULL, PRIMARY KEY (space, node_id)"
        ") WITHOUT ROWID",
        f"CREATE VIRTUAL TABLE IF NOT EXISTS {FTS} USING fts5("
        "tokens, content='', contentless_delete=1, tokenize=\"ascii tokenchars '_'\")",
        f"CREATE VIRTUAL TABLE IF NOT EXISTS {VROW} USING fts5vocab({FTS}, 'row')",
        f"CREATE VIRTUAL TABLE IF NOT EXISTS {VINST} USING fts5vocab({FTS}, 'instance')",
        # Design 4.1: INSERT ... WHERE NOT EXISTS, because an outer UPSERT or
        # INSERT OR REPLACE overrides the conflict policy of an INSERT OR
        # IGNORE inside a trigger.
        f"CREATE TRIGGER IF NOT EXISTS {TRIGGERS[0]} AFTER INSERT ON doc_nodes BEGIN "
        + pend_ins.format(p=PENDING, r="NEW") + " END",
        f"CREATE TRIGGER IF NOT EXISTS {TRIGGERS[1]} AFTER UPDATE ON doc_nodes BEGIN "
        + pend_ins.format(p=PENDING, r="OLD") + " "
        + pend_ins.format(p=PENDING, r="NEW") + " END",
        f"CREATE TRIGGER IF NOT EXISTS {TRIGGERS[2]} AFTER DELETE ON doc_nodes BEGIN "
        + pend_ins.format(p=PENDING, r="OLD") + " END",
    ]


def table_definitions() -> dict[str, str]:
    """색인 표와 그림자 표의 이름별 정의. 처음부터 한 가지뿐이라 다른 정의의 표는 이 색인의 것이 아니다."""
    own = [ddl for ddl in ddl_statements() if not ddl.startswith("CREATE TRIGGER")]
    named = {ddl.split()[6 if ddl.startswith("CREATE VIRTUAL") else 5]: ddl for ddl in own}
    return named | {name: f"CREATE TABLE '{name}'{columns}" for name, columns in FTS_SHADOWS.items()}


def fts_term(token: str) -> str:
    """Return the term the FTS table stores for one tokenize() token."""
    raw = token.encode("utf-8")
    if len(raw) <= _TERM_MAX_BYTES:
        return token
    return _SURROGATE_MARK + hashlib.sha256(raw).hexdigest()


def node_terms(node: dict[str, Any], max_text_chars: int | None) -> list[str]:
    """Return the stored term list of one node, in token order."""
    from opencrab.ontology.bm25 import _node_text
    from opencrab.ontology.text_cues import tokenize

    return [fts_term(t) for t in tokenize(_node_text(node)[:max_text_chars])]


def _respelled(
    conn: sqlite3.Connection, row_to_node: RowToNode, question: str, q_terms: list[str],
    pack_set: list[str], accepted: str, accepted_params: list[str], max_text_chars: int | None,
) -> tuple[Respelled, dict[tuple[str, str], str], bool]:
    """The documents of the packs that write a code of the question in another form (#1332).

    The key of a document is ``(space, node_id)``. The second value has the ``updated_at`` of the ones that
    also meet the SQL condition ``accepted``. The last value is true when they are too many to read.
    """
    from opencrab.ontology.bm25 import MOST_RESPELLED, Respelled, _node_text
    from opencrab.ontology.text_cues import code_phrases, tokenize

    found = Respelled(question, q_terms)
    ends = code_phrases(question)
    if not ends:
        return found, {}, False
    # A phrase with a word that the index does not have costs a search and finds nothing.
    words = {*ends, *(word for each in ends.values() for before in each for word in before)}
    known = known_words(conn.execute, VROW, words)
    possible = [(before, end) for end in ends.keys() & known for before in ends[end] if known.issuperset(before)]
    # The words before the last one are the same for each of its endings, so one search can drop all these phrases.
    absent = {before for before in {before for before, _end in possible if len(before) > 1} if conn.execute(
        f"SELECT 1 FROM {FTS} WHERE {FTS} MATCH ? LIMIT 1", (_prune.match_phrase(" ".join(before)),)).fetchone() is None}
    phrases = sorted(" ".join((*before, end)) for before, end in possible if before not in absent)
    if not phrases:
        return found, {}, False
    member, packs = _prune.pack_member("d.pack_id", "?", pack_set)
    rows = conn.execute(
        f"SELECT d.doc_key, d.updated_at, (1{accepted}) FROM {FTS} f CROSS JOIN {DOCS} d ON d.doc_key = f.rowid "
        f"WHERE {FTS} MATCH ? AND {member} LIMIT {MOST_RESPELLED + 1}",
        [*accepted_params, " OR ".join(map(_prune.match_phrase, phrases)), packs],
    ).fetchall()
    if len(rows) > MOST_RESPELLED:
        return found, {}, True
    updated = {}
    held = {doc_key: (upd, ok) for doc_key, upd, ok in rows}
    for row in conn.execute(
        f"SELECT d.doc_key, {', '.join('n.' + column.strip() for column in _NODE_COLUMNS.split(','))} FROM json_each(?) j "
        f"CROSS JOIN {DOCS} d ON d.doc_key = j.value CROSS JOIN doc_nodes n ON n.space = d.space AND n.node_id = d.node_id",
        (json.dumps(list(held)),),
    ):
        node, (upd, ok) = row_to_node(row), held[row["doc_key"]]
        text = _node_text(node)[:max_text_chars]
        found.add(key := (row["space"], row["node_id"]), [fts_term(term) for term in tokenize(text)], text, fts_term)
        if ok:
            updated[key] = upd
    return found, updated, False


# ---------------------------------------------------------------------------
# meta
# ---------------------------------------------------------------------------


def _meta(conn: sqlite3.Connection) -> dict[str, str | None]:
    return {k: v for k, v in conn.execute(f"SELECT key, value FROM {META}")}


def _set_meta(conn: sqlite3.Connection, **values: str | None) -> None:
    conn.executemany(
        f"INSERT INTO {META}(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        list(values.items()),
    )


def _encode_chars(value: int | None) -> str:
    return "0" if value is None else str(int(value))


def _decode_chars(value: str | None) -> int | None:
    number = int(value or "0")
    return number if number > 0 else None


def _reset(conn: sqlite3.Connection, max_text_chars: int | None) -> None:
    """Clear every index row and restart at backfill (design 5.2)."""
    conn.execute(f"DELETE FROM {DOCS}")
    conn.execute(f"INSERT INTO {FTS}({FTS}) VALUES ('delete-all')")
    conn.execute(f"DELETE FROM {PENDING}")
    conn.execute(f"INSERT OR REPLACE INTO {STATS}(id, doc_count, total_len) VALUES (1, 0, 0)")
    _set_meta(
        conn,
        format=FORMAT,
        max_text_chars=_encode_chars(max_text_chars),
        state=STATE_BACKFILL,
        cursor_space=None,
        cursor_node_id=None,
    )


def ensure_schema(conn: sqlite3.Connection, max_text_chars: int | None) -> str:
    """Create or check the index objects inside the caller's transaction.

    Returns the state after the checks. Design 5.2.
    """
    existed = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (META,)
    ).fetchone() is not None
    for ddl in ddl_statements():
        conn.execute(ddl)
    if not existed:
        _reset(conn, max_text_chars)
        if conn.execute("SELECT 1 FROM doc_nodes LIMIT 1").fetchone() is None:
            _set_meta(conn, state=STATE_READY)
        return _meta(conn)["state"] or STATE_BACKFILL
    meta = _meta(conn)
    if meta.get("format") != FORMAT or _decode_chars(meta.get("max_text_chars")) != max_text_chars:
        logger.warning(
            "node BM25 index format or MAX_NODE_CHARS changed; the index restarts at backfill"
        )
        _reset(conn, max_text_chars)
        return STATE_BACKFILL
    if meta.get("state") == STATE_READY:
        pending = conn.execute(f"SELECT 1 FROM {PENDING} LIMIT 1").fetchone()
        if pending is None:
            rows = conn.execute("SELECT COUNT(*) FROM doc_nodes").fetchone()[0]
            indexed = conn.execute(f"SELECT doc_count FROM {STATS} WHERE id=1").fetchone()
            if indexed is None or int(indexed[0]) != int(rows):
                logger.warning(
                    "node BM25 index row count differs from doc_nodes; the index restarts at backfill"
                )
                _reset(conn, max_text_chars)
                return STATE_BACKFILL
    return meta.get("state") or STATE_BACKFILL


def read_state(conn: sqlite3.Connection) -> tuple[str | None, str | None]:
    """Return ``(state, format)`` from ``meta``."""
    meta = _meta(conn)
    return meta.get("state"), meta.get("format")


def is_ready(conn: sqlite3.Connection) -> bool:
    state, fmt = read_state(conn)
    return state == STATE_READY and fmt == FORMAT


def _require_format(meta: dict[str, str | None]) -> None:
    if meta.get("format") != FORMAT:
        raise with_log_reason(
            IndexFormatMismatchError(f"node BM25 index format {meta.get('format')!r} is not {FORMAT!r}"),
            f"node BM25 index format mismatch. Expected {FORMAT!r}.",
        )


# ---------------------------------------------------------------------------
# writes
# ---------------------------------------------------------------------------


_NODE_COLUMNS = "space, node_id, node_type, properties, updated_at"


def require_mapping_owner(conn, space: str, node_id: str, requested_pack: str) -> None:
    """대기 키 대신 기존 매핑의 소유를 요청 팩과 직접 비교한다."""
    try:
        row = conn.execute(
            f"SELECT pack_id FROM main.{DOCS} WHERE space=? AND node_id=?", (space, node_id)
        ).fetchone()
    except Exception as exc:
        raise DerivedRowProtectionError("BM25 mapping owner read failed") from exc
    if row is not None and (not requested_pack or row[0] != requested_pack):
        raise DerivedRowProtectionError(f"BM25 mapping owner differs: ({space!r}, {node_id!r})")


def _covered(conn, rowid: int) -> bool:
    return conn.execute(
        f"SELECT 1 FROM main.{FTS}_docsize WHERE id=?", (rowid,)
    ).fetchone() is not None


def _certificate(conn, protected: bool) -> _rowid_guard.Certificate | None:
    """보호 쓰기는 인증이 없으면 만든다. 판정 없는 쓰기는 유효한 인증만 이어 쓴다(#918)."""
    if not protected:
        return _rowid_guard.load(conn, FTS)
    try:
        return _rowid_guard.acquire(conn, FTS, f"main.{VINST}")
    except Exception as exc:
        raise DerivedRowProtectionError("BM25 FTS certificate failed") from exc


def _place_rowid(
    conn, certificate: _rowid_guard.Certificate, rowid: int, *, protected: bool
) -> int:
    """매핑이 받은 자리에 게시물이 있었을 수 있으면 있었던 적 없는 자리로 옮긴다.

    방금 비운 자기 자리도 다시 쓰지 않는다. 겹친 게시물은 FTS5가 세그먼트를 병합할 때까지
    보이지 않을 수 있다. 보호 쓰기는 받은 자리에 잔여가 드러나 있으면 종전처럼 거부한다.
    """
    if certificate.never_used(rowid):
        return rowid
    if protected:
        _require_empty_rowid(conn, rowid, proven=rowid not in certificate.dirty)
    fresh = certificate.high + 1
    if fresh > _rowid_guard.MAX_ROWID:
        return rowid
    conn.execute(f"UPDATE {DOCS} SET doc_key=? WHERE doc_key=?", (fresh, rowid))
    return fresh


def _require_empty_rowid(conn, rowid: int, *, proven: bool) -> None:
    """``proven``이면 인증이 게시물 없음을 이미 답했다. 덮개 행은 늘 점 조회한다."""
    try:
        occupied = _covered(conn, rowid) or (not proven and conn.execute(
            f"SELECT 1 FROM main.{VINST} WHERE doc=? LIMIT 1", (rowid,)
        ).fetchone() is not None)
    except Exception as exc:
        raise DerivedRowProtectionError(f"BM25 FTS rowid check failed: {rowid}") from exc
    if occupied:
        raise DerivedRowProtectionError(f"BM25 FTS residue at rowid {rowid}")


def reindex_key(
    conn: sqlite3.Connection,
    row_to_node: RowToNode,
    space: str,
    node_id: str,
    meta: dict[str, str | None] | None = None,
    *,
    requested_pack: str | None = None,
) -> None:
    """현재 문서를 재색인한다. 요청 팩이 있으면 파생 행도 보호한다."""
    if meta is None:
        meta = _meta(conn)
    _require_format(meta)
    max_text_chars = _decode_chars(meta.get("max_text_chars"))
    protected = requested_pack is not None
    if protected:
        try:
            require_mapping_owner(conn, space, node_id, requested_pack)
        except Exception as exc:
            logger.warning("BM25 protection rejected key (%r, %r): mapping_owner_rejected", space, node_id)
            if isinstance(exc, DerivedRowProtectionError):
                raise
            raise DerivedRowProtectionError("BM25 mapping owner read failed") from exc
    row = conn.execute(
        f"SELECT {_NODE_COLUMNS} FROM doc_nodes WHERE space=? AND node_id=?",
        (space, node_id),
    ).fetchone()
    old = conn.execute(
        f"SELECT doc_key, dl FROM {DOCS} WHERE space=? AND node_id=?", (space, node_id)
    ).fetchone()
    certificate = _certificate(conn, protected)
    if old is not None:
        try:
            covered = _covered(conn, old[0])
            conn.execute(f"DELETE FROM {FTS} WHERE rowid=?", (old[0],))
            if protected:
                _require_empty_rowid(
                    conn, old[0], proven=certificate.clean_after_delete(old[0], covered)
                )
        except Exception as exc:
            if protected:
                raise DerivedRowProtectionError(
                    f"BM25 FTS deletion rejected: ({space!r}, {node_id!r})"
                ) from exc
            raise
        conn.execute(f"DELETE FROM {DOCS} WHERE doc_key=?", (old[0],))
        conn.execute(
            f"UPDATE {STATS} SET doc_count=doc_count-1, total_len=total_len-? WHERE id=1",
            (int(old[1]),),
        )
    if row is not None:
        from opencrab.ontology.pack_provenance import scope_pack_id

        node = row_to_node(row)
        if protected and (node.get("property_decode_error") or scope_pack_id(node) != requested_pack):
            raise DerivedRowProtectionError(f"BM25 document owner differs: ({space!r}, {node_id!r})")
        terms = node_terms(node, max_text_chars)
        updated = row["updated_at"]
        cur = conn.execute(
            f"INSERT INTO {DOCS}(space, node_id, pack_id, dl, updated_at) VALUES (?, ?, ?, ?, ?)",
            (space, node_id, scope_pack_id(node) or "", len(terms),
             "" if updated is None else str(updated)),
        )
        new_rowid = cur.lastrowid
        empty = False
        if certificate is not None:
            new_rowid = _place_rowid(conn, certificate, new_rowid, protected=protected)
            empty = certificate.never_used(new_rowid)
        if protected:
            _require_empty_rowid(conn, new_rowid, proven=empty)
        conn.execute(f"INSERT INTO {FTS}(rowid, tokens) VALUES (?, ?)",
                     (new_rowid, " ".join(terms)))
        if certificate is not None:
            certificate.wrote(new_rowid, was_empty=protected or empty)
        conn.execute(
            f"UPDATE {STATS} SET doc_count=doc_count+1, total_len=total_len+? WHERE id=1",
            (len(terms),),
        )
    if certificate is not None:
        _rowid_guard.save(conn, certificate)
    conn.execute(f"DELETE FROM {PENDING} WHERE space=? AND node_id=?", (space, node_id))


def _reindex_or_raise(conn, row_to_node, space, node_id, meta) -> None:
    try:
        reindex_key(conn, row_to_node, space, node_id, meta)
    except IndexFormatMismatchError:
        raise
    except Exception as exc:
        raise ReindexError(f"reindex failed for key ({space!r}, {node_id!r}): {exc}") from exc


def drain(
    conn: sqlite3.Connection,
    row_to_node: RowToNode,
    max_rows: int,
    skip: frozenset[tuple[str, str]] = frozenset(),
) -> int:
    """Reindex up to ``max_rows`` pending keys in key order. Returns how many were processed.

    #913: the keys in ``skip`` stay pending and do not count. The search-time drain gives
    the scope keys that it found, so this batch takes only keys outside that set, and the
    out-of-scope keys before them in key order cannot change how many scope keys it takes.
    The check is a Python set lookup and binds no SQL variable.
    """
    meta = _meta(conn)
    _require_format(meta)
    if skip:
        keys: list[tuple[str, str]] = []
        cur = conn.execute(f"SELECT space, node_id FROM {PENDING} ORDER BY space, node_id")
        try:
            for space, node_id in cur:
                if len(keys) >= max_rows:
                    break
                if (space, node_id) not in skip:
                    keys.append((space, node_id))
        finally:
            # Close the read before the reindex writes to the same table.
            cur.close()
    else:
        keys = conn.execute(
            f"SELECT space, node_id FROM {PENDING} ORDER BY space, node_id LIMIT ?", (max_rows,)
        ).fetchall()
    for space, node_id in keys:
        _reindex_or_raise(conn, row_to_node, space, node_id, meta)
    return len(keys)


def pending_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {PENDING}").fetchone()[0])


def scope_pending_keys(
    conn: sqlite3.Connection, row_to_node: RowToNode, pack_set: list[str]
) -> list[tuple[str, str]]:
    """Pending keys that a search of ``pack_set`` sees, in key order (#781).

    A key counts when its indexed row is in one of the packs or its current
    ``doc_nodes`` row is. The current pack uses ``scope_pack_id``, the rule that
    fills ``pack_id`` of the index rows. A key of no requested pack does not count.
    """
    from opencrab.ontology.pack_provenance import scope_pack_id

    allowed = sorted(set(pack_set))
    if not allowed:
        return []
    # The pack list appears three times and is bound once (a numbered parameter).
    indexed_in, packs = _prune.pack_member("d.pack_id", "?1", allowed)
    current_in, _ = _prune.pack_member("json_extract(n.properties, '$.pack_id')", "?1", allowed)
    # One SQL pass drops the keys that are surely out of scope: no indexed row in the packs, and
    # a current row whose valid JSON properties carry a text pack_id outside the packs. Python
    # then confirms the rest with ``scope_pack_id``. The SQL test drops a key only when that
    # rule also gives an out-of-scope pack (or none for a corrupted row), so the result is the
    # same as a Python check of every key. Out-of-scope rows that SQL drops cost no Python
    # work; rows with an escaped NUL, broken JSON or a non-text pack_id still go to Python.
    # SQLite JSON functions cut a key or a value at an escaped NUL (``\u0000``), so a key such
    # as ``"pack_id\u0000x"`` can read as ``pack_id``. Rows with that escape go to Python.
    rows = conn.execute(
        f"SELECT p.space, p.node_id, {indexed_in} FROM {PENDING} p "
        f"LEFT JOIN {DOCS} d ON d.space = p.space AND d.node_id = p.node_id "
        "LEFT JOIN doc_nodes n ON n.space = p.space AND n.node_id = p.node_id "
        f"WHERE {indexed_in} OR (n.node_id IS NOT NULL AND NOT ("
        "json_valid(n.properties) AND instr(n.properties, '\\u0000') = 0 "
        "AND json_type(n.properties, '$.pack_id') = 'text' "
        f"AND NOT {current_in})) "
        "ORDER BY p.space, p.node_id",
        (packs,),
    ).fetchall()
    found: list[tuple[str, str]] = []
    for space, node_id, indexed_in_scope in rows:
        if indexed_in_scope:
            found.append((space, node_id))
            continue
        row = conn.execute(
            f"SELECT {_NODE_COLUMNS} FROM doc_nodes WHERE space=? AND node_id=?", (space, node_id)
        ).fetchone()
        if row is not None and scope_pack_id(row_to_node(row)) in allowed:
            found.append((space, node_id))
    return found


def drain_keys(
    conn: sqlite3.Connection, row_to_node: RowToNode, keys: list[tuple[str, str]]
) -> int:
    """Reindex the given keys that are still pending (#781). Returns how many it processed.

    The search-time drain finds the keys of its scope once with ``scope_pending_keys`` and
    gives them here in batches. A key that another writer drained in between is skipped.
    """
    meta = _meta(conn)
    _require_format(meta)
    done = 0
    for space, node_id in keys:
        still = conn.execute(
            f"SELECT 1 FROM {PENDING} WHERE space=? AND node_id=?", (space, node_id)
        ).fetchone()
        if still is None:
            continue
        _reindex_or_raise(conn, row_to_node, space, node_id, meta)
        done += 1
    return done


def has_pending(conn: sqlite3.Connection) -> bool:
    return conn.execute(f"SELECT 1 FROM {PENDING} LIMIT 1").fetchone() is not None


def backfill_step(conn: sqlite3.Connection, row_to_node: RowToNode, batch: int) -> dict[str, Any]:
    """Index the next ``batch`` keys after the cursor (design 5.3)."""
    meta = _meta(conn)
    _require_format(meta)
    if meta.get("state") == STATE_READY:
        return {"state": STATE_READY, "processed": 0}
    cs, cn = meta.get("cursor_space"), meta.get("cursor_node_id")
    if cs is None or cn is None:
        rows = conn.execute(
            "SELECT space, node_id FROM doc_nodes ORDER BY space, node_id LIMIT ?", (batch,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT space, node_id FROM doc_nodes WHERE (space, node_id) > (?, ?) "
            "ORDER BY space, node_id LIMIT ?",
            (cs, cn, batch),
        ).fetchall()
    for space, node_id in rows:
        _reindex_or_raise(conn, row_to_node, space, node_id, meta)
    if rows:
        _set_meta(conn, cursor_space=rows[-1][0], cursor_node_id=rows[-1][1])
        return {"state": STATE_BACKFILL, "processed": len(rows)}
    # Design 5.3: the final step drains every pending key and switches to
    # ready in this one transaction. A failure rolls both back.
    drained = 0
    while True:
        keys = conn.execute(f"SELECT space, node_id FROM {PENDING} LIMIT ?", (batch,)).fetchall()
        if not keys:
            break
        for space, node_id in keys:
            _reindex_or_raise(conn, row_to_node, space, node_id, meta)
        drained += len(keys)
    _set_meta(conn, state=STATE_READY)
    return {"state": STATE_READY, "processed": 0, "pending_drained": drained}


def _make_fts_droppable(conn: sqlite3.Connection) -> None:
    """FTS5가 열지 못하는 표를 열리게 한다. 구조 행과 설정 행을 빈 값으로 바꾸고 없는 그림자 표를 만든다(#942).

    바꾼 행은 바로 뒤의 ``DROP TABLE``이 표와 함께 지운다. 두 표에 트리거가 있으면 그 쓰기가 다른 행을
    바꿀 수 있으므로 거부한다.
    """
    data, config = f"{FTS}_data", f"{FTS}_config"
    if conn.execute(
        "SELECT 1 FROM (SELECT type,tbl_name FROM main.sqlite_master UNION ALL "
        "SELECT type,tbl_name FROM temp.sqlite_master) WHERE type='trigger' AND lower(tbl_name) IN (?,?)",
        (data, config),
    ).fetchone() is not None:
        raise DerivedRowProtectionError("a trigger on the FTS5 shadow tables blocks the index removal")
    for name in (data, config):
        conn.execute(f"CREATE TABLE IF NOT EXISTS main.{name}{FTS_SHADOWS[name]}")
    conn.execute(f"INSERT INTO main.{data}(id,block) VALUES (10,x'00000000000000') "
                 "ON CONFLICT(id) DO UPDATE SET block=excluded.block")
    conn.execute(f"INSERT INTO main.{config}(k,v) VALUES ('version',4) ON CONFLICT(k) DO UPDATE SET v=excluded.v")


def drop(conn: sqlite3.Connection) -> None:
    """Remove the triggers and every index object (design 5.5). The caller holds an open transaction."""
    for trig in TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS main.{trig}")
    try:
        conn.execute(f"DROP TABLE IF EXISTS main.{FTS}")
    except sqlite3.DatabaseError:
        # ``DROP TABLE``은 FTS5 표를 먼저 연다. 열지 못할 때만 손상을 되돌리고 다시 지운다.
        if not conn.in_transaction:
            raise
        _make_fts_droppable(conn)
        conn.execute(f"DROP TABLE main.{FTS}")
    for table in (VINST, VROW, DOCS, STATS, PENDING, META):
        conn.execute(f"DROP TABLE IF EXISTS main.{table}")


# ---------------------------------------------------------------------------
# search (design 4.5)
# ---------------------------------------------------------------------------


class NotReadyError(Exception):
    """The snapshot shows the index is not ``ready`` in this code's format."""


def _placeholders(n: int) -> str:
    return ",".join("?" for _ in range(n))


def serving_fault(conn: sqlite3.Connection, *, pending: bool) -> str | None:
    """Return the first serving check that the snapshot fails, or ``None`` (#554).

    The caller holds the read snapshot of a ``ready`` index; the checks only read.
    Product writes keep every condition (docs/issue-554-bm25-serving-check.md 3.1).
    ``pending`` tells whether the snapshot has pending rows: the ``doc_nodes`` row
    count is compared only when it has none, as the open check does (#541 design 5.2).
    The counts do not compare id sets, so a change that keeps every count passes;
    ``verify`` reports it.
    """
    stats = conn.execute(f"SELECT doc_count, total_len FROM {STATS} WHERE id=1").fetchone()
    if stats is None:
        return "stats row missing"
    doc_count, total_len = int(stats[0]), int(stats[1])
    docs = int(conn.execute(f"SELECT COUNT(*) FROM {DOCS}").fetchone()[0])
    if docs != doc_count:
        return f"index rows {docs} differ from stats doc_count {doc_count}"
    sizes = int(conn.execute(f"SELECT COUNT(*) FROM {FTS}_docsize").fetchone()[0])
    if sizes != doc_count:
        return f"FTS docsize rows {sizes} differ from stats doc_count {doc_count}"
    # The instance table reads the first occurrence only; the row table would count
    # every occurrence of the first term.
    if total_len > 0 and conn.execute(f"SELECT 1 FROM {VINST} LIMIT 1").fetchone() is None:
        return f"FTS vocabulary empty while stats total_len is {total_len}"
    if not pending:
        rows = int(conn.execute("SELECT COUNT(*) FROM doc_nodes").fetchone()[0])
        if rows != doc_count:
            return f"doc_nodes rows {rows} differ from stats doc_count {doc_count} with no pending rows"
    return None


def _scope_statistics(
    conn: sqlite3.Connection,
    session: Any | None,
    pack_set: list[str],
    n_docs: int,
    dfs: dict[str, int],
    cfs: dict[str, int],
) -> tuple[int, int, dict[str, int], _scope.ScopeDocs | None]:
    """``(N, total length, df per term)`` of the indexed documents in ``pack_set`` (#781).

    ``dfs`` and ``cfs`` are the index-wide values of the query terms. A session of the
    #667 cache keeps the values of one database version. The last value is the documents
    themselves for the pruner, or ``None`` when the scope is wide (#1215).
    """
    key = tuple(pack_set)
    n_scope, len_scope, scope = _scope.read_scope(conn, FTS, DOCS, key, n_docs, session)
    if n_scope == 0:
        return 0, 0, {}, None  # The search has no result, so it reads no term.
    if n_scope == n_docs:
        # Every indexed document is in the scope, so the index-wide df is the scope df.
        return n_scope, len_scope, dict(dfs), scope
    return n_scope, len_scope, _scope_frequencies(conn, session, key, dfs, cfs, scope), scope


def _scope_frequencies(
    conn: sqlite3.Connection,
    session: Any | None,
    key: tuple[str, ...],
    dfs: dict[str, int],
    cfs: dict[str, int],
    scope: _scope.ScopeDocs | None = None,
) -> dict[str, int]:
    """df of each term among the indexed documents of the packs in ``key`` (#781).

    The count reads the term's MATCH set, the same set as the pruner's ``_match_docs``.
    The statement also counts the whole MATCH set. When that count differs from the
    index-wide df, the term's df is counted again from the instance vocabulary, which the
    full computation reads. A heavy term's value is cached, as its index-wide pair is (#667).
    ``CROSS JOIN`` keeps the term's rows as the outer loop, as in ``_match_docs`` (#1193).
    With ``scope``, the count comes from its arrays and the pruner uses the same read (#1215).
    """
    # ?1 is the term (the MATCH statement uses it twice) and ?2 is the pack list.
    member, packs = _prune.pack_member("d.pack_id", "?2", list(key))
    out: dict[str, int] = {}
    for term, df in dfs.items():
        heavy = session is not None and cfs[term] > _prune.FULL_SCAN_CF_MAX
        if heavy:
            hit = session.scope_get(("df", term, key))
            if hit is not None:
                out[term] = hit[0]
                continue
        if scope is not None:
            held = scope.holding(term, df, cfs[term])
            total, scoped = (df, held.size) if held is not None else (None, None)
        else:
            total, scoped = conn.execute(
                f"SELECT (SELECT count(*) FROM {FTS} WHERE {FTS} MATCH ?1), count(*) "
                f"FROM {FTS} f CROSS JOIN {DOCS} d ON d.doc_key = f.rowid "
                f"WHERE {FTS} MATCH ?1 AND {member}",
                (_prune.match_phrase(term), packs),
            ).fetchone()
        if total != df:
            logger.warning("node BM25 scope df read the vocabulary table: match count differs")
            scoped = conn.execute(
                f"SELECT count(DISTINCT v.doc) FROM {VINST} v CROSS JOIN {DOCS} d ON d.doc_key = v.doc "
                f"WHERE v.term = ?1 AND {member}",
                (term, packs),
            ).fetchone()[0]
        out[term] = int(scoped)
        if heavy:
            session.scope_put(("df", term, key), (int(scoped),))
    return out


def search(
    conn: sqlite3.Connection,
    row_to_node: RowToNode,
    question: str,
    *,
    pack_ids: list[str],
    spaces: list[str] | None,
    limit: int,
    cache_scope: Any | None = None,
    version: Any = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Search inside the caller's read snapshot.

    Returns ``(hits, warnings)``. Raises ``NotReadyError`` when the snapshot is not a
    ready index of this format. The clock affects only the server log.
    """
    started = time.perf_counter()
    hits, warnings = _search(
        conn, row_to_node, question, pack_ids=pack_ids, spaces=spaces, limit=limit,
        cache_scope=cache_scope, version=version,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000
    if elapsed_ms > LEG_BUDGET_MS:
        logger.info("node BM25 search over budget: %d ms against %d ms",
                    int(elapsed_ms), int(LEG_BUDGET_MS))
    return hits, warnings


def _search(
    conn: sqlite3.Connection,
    row_to_node: RowToNode,
    question: str,
    *,
    pack_ids: list[str],
    spaces: list[str] | None,
    limit: int,
    cache_scope: Any | None = None,
    version: Any = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """``search`` without timing.

    ``version`` (#810 HS1, design 6.3) is the call's ``VersionScope`` or None.
    Its node row condition joins the pack and space conditions of the full
    computation and of the pruner's candidate entry, so the cut sees accepted
    documents only. The statistics stay the same (design 10.1). The result
    check reads the condition again, and the search checks the record line of
    its snapshot.
    """
    from opencrab.ontology.bm25 import (
        _node_text,
        absent_names,
        bm25_score,
        common_names,
        name_marks,
        name_slots,
        query_idf,
        rare_names,
        unread_names,
    )
    from opencrab.ontology.pack_provenance import scope_pack_id
    from opencrab.ontology.text_cues import (
        SURE_NAMES,
        WordHits,
        query_terms,
        sure_names,
    )

    # Design 4.5: another process may have dropped the index after the entry
    # check. An absent meta table means "not ready", not "unavailable".
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (META,)
    ).fetchone() is None:
        raise NotReadyError
    if not is_ready(conn):
        raise NotReadyError
    # #667: the reads above pinned the snapshot. The scope compares the version token with
    # the one read before BEGIN and gives a cache session only when no commit came between.
    session = cache_scope.open() if cache_scope is not None else None
    row_cond: str | None = None
    if version is not None:
        version.check_epoch(conn)
        row_cond = version.row_sql("d.node_id", "node")
        row_check = version.row_sql(":nid", "node")
    warnings: list[str] = []
    pack_set = sorted({p for p in pack_ids if p})
    # #781: the warning counts only the pending keys of the requested packs. The count of the
    # whole table still chooses the serving check and the pruning entry below; both keep the
    # result the same.
    n_pending = pending_count(conn)
    n_seen = 0
    if n_pending:
        n_seen = len(scope_pending_keys(conn, row_to_node, pack_set))
        if n_seen:
            warnings.append(PENDING_WARNING.format(n=n_seen))
    tokens, by_token = query_terms(question)
    q_terms = [fts_term(t) for t in tokens]
    forms = {fts_term(t): form._replace(name=fts_term(form.name)) for t, form in by_token.items()}
    slots = name_slots(forms)
    if not q_terms or not pack_set:
        return [], warnings
    # #554: the state row alone does not prove that the index tables agree, so a search checks
    # its own snapshot. #1235: a session has the version of this snapshot, so one pass serves
    # every search of that version. A fault is not kept.
    if session is None or not session.serving_ok():
        fault = serving_fault(conn, pending=n_pending > 0)
        if fault is not None:
            raise IndexIntegrityError(f"node BM25 index fails a serving check: {fault}")
        if session is not None:
            session.serving_passed()
    stats = conn.execute(f"SELECT doc_count, total_len FROM {STATS} WHERE id=1").fetchone()
    n_docs = int(stats[0]) if stats else 0
    if n_docs <= 0:
        return WordHits(absent_names=None if n_seen else absent_names(question, {}, forms)), warnings

    uniq = list(dict.fromkeys(q_terms))
    # ``dfs`` and ``cfs`` are index-wide. They choose paths and check the MATCH sets of
    # the pruner. The scores use the scope values below (#781).
    dfs: dict[str, int] = {}
    cfs: dict[str, int] = {}
    # #667: heavy terms come from the cache. The vocabulary read costs time in proportion to
    # the term's occurrences, so only the terms the cache does not hold are read.
    cached, missing = _cache.cached_stats(session, uniq)
    for term, (df, cnt) in cached.items():
        dfs[term] = df
        cfs[term] = cnt
    if missing:
        # #1063: a name of a Korean question has many forms, so the terms are one variable.
        for term, df, cnt in conn.execute(
            f"SELECT term, doc, cnt FROM {VROW} WHERE term IN (SELECT value FROM json_each(?))",
            (json.dumps(missing),),
        ):
            if df:
                dfs[term] = int(df)
                cfs[term] = int(cnt)
                if session is not None and int(cnt) > _prune.FULL_SCAN_CF_MAX:
                    session.stats_put(term, int(df), int(cnt))
    # #781: N, avgdl and df of the scores come from the indexed documents of the requested
    # packs, so documents of other packs do not change the scores or the order.
    n_scope, len_scope, scope_df, scope = _scope_statistics(conn, session, pack_set, n_docs, dfs, cfs)
    if n_scope <= 0:
        return WordHits(absent_names=None if n_seen else absent_names(question, {}, forms)), warnings
    avgdl = len_scope / n_scope
    max_text_chars = _decode_chars(_meta(conn).get("max_text_chars"))
    space_sql = ""
    space_params: list[str] = []
    if spaces:
        space_sql = f" AND d.space IN ({_placeholders(len(spaces))})"
        space_params = list(spaces)
    if row_cond is not None:
        space_sql += f" AND {row_cond}"
    respelled, updated, too_many = _respelled(
        conn, row_to_node, question, q_terms, pack_set, space_sql, space_params, max_text_chars)
    own_df = {**scope_df, **respelled.own_df}
    if respelled.df:
        scope_df = dict(Counter(scope_df) + respelled.df)
    idf = query_idf(n_scope, {term: df for term, df in scope_df.items() if df > 0}, forms)
    # The index has no document with the other terms. ``respelled`` has the documents that they count.
    indexed = {term: value for term, value in idf.items() if term in dfs}
    rare = rare_names(question, scope_df, forms, own_df, respelled)
    # #1302: a row that waits for the index can hold a name that the index does not have.
    absent = None if n_seen else absent_names(question, scope_df, forms)
    if absent and too_many:
        absent -= unread_names(question)  # One of them has these documents.
    rare_terms = {term for terms in rare.values() for term in terms}
    sure = sure_names(question) & rare.keys()
    common = common_names(question, scope_df, forms, rare, too_many)
    counts = n_scope, {token: scope_df.get(term, 0) for token, term in zip(tokens, q_terms)}
    member, packs = _prune.pack_member("d.pack_id", "?", pack_set)

    def in_order(scored: list[tuple]) -> list[tuple]:
        # (-score, updated_at DESC, space, node_id): stable sorts, last key first.
        scored.sort(key=lambda c: (c[2], c[3]))
        scored.sort(key=lambda c: c[1], reverse=True)
        scored.sort(key=lambda c: -c[0])
        return scored

    def with_respelled(scored: list[tuple], sure_of: int = 0) -> list[tuple]:
        """``scored`` with the documents of ``respelled`` and their better scores (#1332). Only a document whose text
        differs from the index can lose (#1480). Then the first ``sure_of`` can need one that the pruner left out."""
        if not updated:
            return scored
        own = [(respelled.score(key, q_terms, idf, avgdl, slots), upd, *key) for key, upd in updated.items()]
        merged = in_order([*(each for each in scored if each[2:] not in updated), *(each for each in own if each[0] > 0)])
        if 0 < sure_of <= len(scored) and (len(merged) < sure_of or merged[sure_of - 1][0] < scored[sure_of - 1][0]):
            raise _prune.PruneFallbackError("respelled score")
        return merged

    def full_scored() -> list[tuple]:
        tf_by_doc: dict[int, dict[str, int]] = defaultdict(dict)
        info: dict[int, tuple[int, str, str, str]] = {}
        for term in indexed:
            # ``CROSS JOIN`` keeps the term's rows as the outer loop (#1193).
            for doc_key, tf, dl, upd, space, node_id in conn.execute(
                f"SELECT v.doc, COUNT(*), d.dl, d.updated_at, d.space, d.node_id "
                f"FROM {VINST} v CROSS JOIN {DOCS} d ON d.doc_key = v.doc "
                f"WHERE v.term = ? AND {member}{space_sql} GROUP BY v.doc",
                [term, packs, *space_params],
            ):
                tf_by_doc[doc_key][term] = int(tf)
                info[doc_key] = (int(dl), upd, space, node_id)

        scored = []
        for doc_key, tf_map in tf_by_doc.items():
            dl, upd, space, node_id = info[doc_key]
            score = bm25_score(q_terms, tf_map, idf, dl, avgdl, slots)
            if score > 0:
                scored.append((score, upd, space, node_id))
        return in_order(scored)

    def named(hits: list[dict[str, Any]]) -> list[tuple]:
        """The scored documents with a rare sure name that are not in ``hits`` (#1322). A rare name has few."""
        seen = {(hit["space"], hit["node_id"]) for hit in hits}
        said = {term for name in sure for term in rare[name]}
        scored = [(respelled.score(key, q_terms, idf, avgdl, slots), upd, *key) for key, upd in updated.items()
                  if key not in seen and SURE_NAMES in name_marks(respelled.held(key), rare, sure, respelled.as_asked(key))]
        seen.update(updated)
        for dl, upd, space, node_id in conn.execute(
            f"SELECT DISTINCT d.dl, d.updated_at, d.space, d.node_id "
            f"FROM {VINST} v CROSS JOIN {DOCS} d ON d.doc_key = v.doc "
            f"WHERE v.term IN (SELECT value FROM json_each(?)) AND {member}{space_sql}",
            [json.dumps(sorted(said)), packs, *space_params],
        ).fetchall():
            row = conn.execute(
                f"SELECT {_NODE_COLUMNS} FROM doc_nodes WHERE space=? AND node_id=?", (space, node_id)).fetchone()
            if row is not None and (space, node_id) not in seen:
                tf_map = Counter(node_terms(row_to_node(row), max_text_chars))
                scored.append((bm25_score(q_terms, tf_map, idf, int(dl), avgdl, slots), upd, space, node_id))
        return in_order(scored)

    allowed = set(pack_set)

    def checked(
        cands: list[tuple], want: int | None, strict: bool
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for score, _upd, space, node_id in cands:
            if want is not None and len(out) >= want:
                break
            if conn.execute(
                f"SELECT 1 FROM {PENDING} WHERE space=? AND node_id=?", (space, node_id)
            ).fetchone() is not None:
                if strict:
                    raise _prune.PruneFallbackError("pending row")
                continue
            row = conn.execute(
                f"SELECT {_NODE_COLUMNS} FROM doc_nodes WHERE space=? AND node_id=?",
                (space, node_id),
            ).fetchone()
            if row is None:
                if strict:
                    raise _prune.PruneFallbackError("missing row")
                continue
            node = row_to_node(row)
            cur_pid = scope_pack_id(node)
            if cur_pid is None or cur_pid not in allowed:
                if strict:
                    raise _prune.PruneFallbackError("pack changed")
                continue
            if spaces and node.get("space") not in spaces:
                if strict:
                    raise _prune.PruneFallbackError("space changed")
                continue
            if row_cond is not None and not (
                version.keeps_without_versions(node_id) if not version.present
                else conn.execute(f"SELECT 1 WHERE {row_check}", {"nid": node_id}).fetchone() is not None
            ):
                if strict:
                    raise _prune.PruneFallbackError("version changed")
                continue
            text = _node_text(node)
            # The cheap test comes first: few documents hold a rare name, and a text can be long.
            marks = {}
            if (key := (node["space"], node["node_id"])) in updated:
                marks = name_marks(respelled.held(key), rare, sure, respelled.as_asked(key))
            elif any(term in text.lower() for term in rare_terms):
                marks = name_marks(set(node_terms(node, max_text_chars)), rare, sure)
            out.append({
                "node_id": node.get("node_id"),
                "space": node.get("space"),
                "node_type": node.get("node_type"),
                "score": round(score, 4),
                "properties": node.get("properties") or {},
                "text": text,
                "pack_id": cur_pid,
                **marks,
            })
        return out

    def render(scored: list[tuple], strict: bool) -> WordHits:
        # BM25Index.search applies ``scores[:limit]``; a non-positive limit keeps
        # that slice meaning, so every candidate is checked first.
        want = limit if limit > 0 else None
        hits = checked(scored, want, strict=strict)
        more = checked(named(hits), None, strict=strict) if sure and len(hits) == want else []
        return WordHits(hits if want is not None else hits[:limit], counts, absent, more, common)

    # #567: exact top-k pruning when the snapshot has no pending row (design 6.1).
    if (
        not n_pending
        and indexed
        and os.getenv("OPENCRAB_BM25_PRUNE", "1") != "0"
        and _prune.eligible(len(q_terms), sum(cfs.values()), limit, indexed)
    ):
        def texts_ok() -> bool:
            return session is None or session.scope_get(("stale",)) == (0,)

        for read_texts in (True, False) if texts_ok() else (False,):
            try:
                pruned = _prune.select(
                    conn, row_to_node,
                    names={"fts": FTS, "vinst": VINST, "docs": DOCS},
                    q_terms=q_terms, idf=indexed, df=dfs, cf=cfs, avgdl=avgdl,
                    pack_set=pack_set, spaces=spaces, limit=limit,
                    max_text_chars=max_text_chars,
                    node_terms=node_terms, node_columns=_NODE_COLUMNS, cache=session,
                    row_cond=row_cond, slots=slots, scope=scope, read_texts=read_texts,
                )
                # The arrays that a search without texts keeps can hide a text that differs from another thread's search.
                if read_texts and not texts_ok():
                    continue
                return render(with_respelled(pruned, limit), strict=True), warnings
            except _prune.StaleTextError as exc:
                logger.warning("node BM25 search uses the index only: the text of %d candidates differs from it", exc.args[0])
                if session is not None:
                    session.scope_put(("stale",), (1,))
            except _prune.PruneFallbackError as exc:
                logger.warning("node BM25 pruned search fell back to the full scan: %s", exc.reason)
                break
    return render(with_respelled(full_scored()), strict=False), warnings


# ---------------------------------------------------------------------------
# status and verification (design 5.4)
# ---------------------------------------------------------------------------


def status(conn: sqlite3.Connection) -> dict[str, Any]:
    meta = _meta(conn)
    stats = conn.execute(f"SELECT doc_count, total_len FROM {STATS} WHERE id=1").fetchone()
    return {
        "state": meta.get("state"),
        "format": meta.get("format"),
        "code_format": FORMAT,
        "max_text_chars": _decode_chars(meta.get("max_text_chars")),
        "cursor": [meta.get("cursor_space"), meta.get("cursor_node_id")],
        "pending": pending_count(conn),
        "doc_count": int(stats[0]) if stats else None,
        "total_len": int(stats[1]) if stats else None,
    }


_MASK = (1 << 128) - 1


def _term_hash(term: str) -> int:
    return int.from_bytes(hashlib.blake2b(term.encode("utf-8"), digest_size=16).digest(), "big")


def verify(conn: sqlite3.Connection, row_to_node: RowToNode) -> dict[str, Any]:
    """Compare the index with ``doc_nodes`` inside the caller's read snapshot."""
    from opencrab.ontology.pack_provenance import scope_pack_id

    meta = _meta(conn)
    max_text_chars = _decode_chars(meta.get("max_text_chars"))
    pending = {(s, n) for s, n in conn.execute(f"SELECT space, node_id FROM {PENDING}")}
    indexed: dict[tuple[str, str], tuple[int, str, int, str]] = {
        (s, n): (k, p, int(dl), u)
        for k, s, n, p, dl, u in conn.execute(
            f"SELECT doc_key, space, node_id, pack_id, dl, updated_at FROM {DOCS}"
        )
    }
    index_print: dict[int, int] = defaultdict(int)
    for term, doc in conn.execute(f"SELECT term, doc FROM {VINST}"):
        index_print[int(doc)] = (index_print[int(doc)] + _term_hash(term)) & _MASK

    missing = mismatched_meta = mismatched_terms = 0
    seen: set[tuple[str, str]] = set()
    total_dl = 0
    last: tuple[str, str] | None = None
    while True:
        if last is None:
            rows = conn.execute(
                f"SELECT {_NODE_COLUMNS} FROM doc_nodes ORDER BY space, node_id LIMIT ?",
                (_SCAN_BATCH,),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {_NODE_COLUMNS} FROM doc_nodes WHERE (space, node_id) > (?, ?) "
                "ORDER BY space, node_id LIMIT ?",
                (*last, _SCAN_BATCH),
            ).fetchall()
        if not rows:
            break
        for row in rows:
            key = (row["space"], row["node_id"])
            if key in pending:
                continue
            seen.add(key)
            entry = indexed.get(key)
            if entry is None:
                missing += 1
                continue
            doc_key, pid, dl, upd = entry
            node = row_to_node(row)
            terms = node_terms(node, max_text_chars)
            updated = row["updated_at"]
            if (pid != (scope_pack_id(node) or "") or dl != len(terms)
                    or upd != ("" if updated is None else str(updated))):
                mismatched_meta += 1
            fp = 0
            for term in terms:
                fp = (fp + _term_hash(term)) & _MASK
            if fp != index_print.get(doc_key, 0):
                mismatched_terms += 1
        last = (rows[-1]["space"], rows[-1]["node_id"])
    orphans = sum(1 for key in indexed if key not in seen and key not in pending)
    for key, entry in indexed.items():
        total_dl += entry[2]
    stats = conn.execute(f"SELECT doc_count, total_len FROM {STATS} WHERE id=1").fetchone()
    stats_ok = stats is not None and int(stats[0]) == len(indexed) and int(stats[1]) == total_dl
    # #638: compare the FTS side with the DOCS keys too. A document id that only the
    # vocabulary holds, or a docsize table that differs from DOCS, is an index fault.
    # Use ``.keys()`` only: ``index_print`` is a defaultdict.
    doc_keys = {entry[0] for entry in indexed.values()}
    docsize_ids = {int(r[0]) for r in conn.execute(f"SELECT id FROM {FTS}_docsize")}
    vocab_orphans = len(index_print.keys() - doc_keys)
    docsize_mismatch = len(docsize_ids ^ doc_keys)
    ok = not (
        missing or orphans or mismatched_meta or mismatched_terms or vocab_orphans or docsize_mismatch
    ) and stats_ok
    return {
        "ok": ok,
        "state": meta.get("state"),
        "pending": len(pending),
        "checked": len(seen),
        "missing": missing,
        "orphans": orphans,
        "mismatched_meta": mismatched_meta,
        "mismatched_terms": mismatched_terms,
        "vocab_orphans": vocab_orphans,
        "docsize_mismatch": docsize_mismatch,
        "stats_ok": stats_ok,
    }
