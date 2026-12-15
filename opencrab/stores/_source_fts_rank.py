"""Rank of the SQLite source FTS with the statistics of the requested packs (#814).

FTS5 ``bm25()`` takes the row count, the average row length and the phrase row
counts from the whole ``doc_sources_fts`` table. A pack filter in the WHERE
clause does not change them, so a source that the caller cannot read could
change the caller's scores. This module computes the same FTS5 formula with
statistics from the FTS rows whose source is in the requested packs. The design
is ``docs/issue-814-fts-scope-stats.md``.

FTS5 still decides which rows match a phrase and how often. The count of one
phrase in one row comes from the ``bm25()`` value of a query with that phrase
only: that value depends only on the whole-table statistics, the count and the
row length, so the formula solves for the count. The text column gets a small
power-of-two weight, which keeps the formula far from saturation.

All functions take an open ``sqlite3.Connection``. The caller owns the read
transaction: every statement of one search must see one snapshot.
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from opencrab.stores._fts_rowid_guard import size_total, varint
from opencrab.stores._source_fts_sqlite import CONTENT, FTS

# FTS5 bm25() constants (sqlite fts5_aux.c, fts5Bm25Function).
K1 = 1.2
B = 0.75
# FTS5 multiplies each phrase hit by the column weight. 2**-30 is exact in
# binary, so weight * count is exact, and the formula stays in its linear part
# for every count that a row can hold.
INVERT_WEIGHT = 2.0 ** -30
# Largest distance from an integer that the inverted count may have. The
# relative error of the inversion is a few ulp, so the absolute error stays far
# below this value for counts up to about 10**9.
_TOLERANCE = 1e-3
# FTS5 uses this idf when the formula gives zero or less.
_IDF_FLOOR = 1e-6

DOCSIZE = f"{FTS}_docsize"
DATA = f"{FTS}_data"
# FTS5 keeps the row count and the token total of each column in this record.
_AVERAGES_ID = 1

CACHE_KEY = "fts_docs"


@dataclass(frozen=True)
class Scope:
    """What the store gives the rank: the pack and space SQL of one call.

    ``pack_expr`` is the text pack id of ``s.metadata``. ``pack_frag`` tests it
    against the parameters in ``params``. ``space_cond`` is a SQL condition on
    ``s.metadata`` (``None`` keeps every row). ``key`` is the sorted requested
    pack set without duplicates and empty values; the cache uses it.
    """

    pack_expr: str
    pack_frag: str
    params: dict[str, Any]
    space_cond: str | None
    key: tuple[str, ...]


@dataclass(frozen=True)
class Hit:
    """One ranked FTS row. ``pack_id`` is the text pack id of its source."""

    rowid: int
    score: float
    pack_id: str


def phrases(query: str) -> list[str]:
    """Return the quoted FTS5 phrase of each ``\\w+`` token, in query order."""
    return [f'"{token}"' for token in re.findall(r"\w+", query or "", flags=re.UNICODE)]


def idf(n_rows: int, n_hits: int) -> float:
    """FTS5 idf of a phrase that ``n_hits`` of ``n_rows`` rows match."""
    value = math.log((n_rows - n_hits + 0.5) / (n_hits + 0.5))
    return value if value > 0.0 else _IDF_FLOOR


def invert_frequency(score: float, phrase_idf: float, k: float) -> int:
    """Return the phrase count of one row from its one-phrase ``bm25()`` score.

    ``score`` is ``-bm25(fts, 0.0, INVERT_WEIGHT)``. ``k`` is
    ``K1 * (1 - B + B * length / avgdl)`` with the whole-table average length.
    The result must be a count of one or more; anything else raises, because
    it means the FTS5 formula is not the one this module assumes.
    """
    denominator = phrase_idf * (K1 + 1.0) - score
    if not (math.isfinite(score) and math.isfinite(denominator)) or denominator <= 0.0:
        raise RuntimeError("source FTS frequency inversion failed")
    count = score * k / denominator / INVERT_WEIGHT
    nearest = round(count)
    if nearest < 1 or abs(count - nearest) > _TOLERANCE:
        raise RuntimeError("source FTS frequency inversion failed")
    return nearest


def _whole_totals(conn: sqlite3.Connection, *, committed: bool) -> tuple[int, int]:
    """Row count and token total of the whole FTS table, as FTS5 sees them.

    FTS5 writes its averages record at commit. Inside a transaction with
    uncommitted FTS writes the record still holds the old values, so a
    ``committed=False`` caller counts the docsize rows instead.
    """
    if committed:
        row = conn.execute(f"SELECT block FROM {DATA} WHERE id = ?", (_AVERAGES_ID,)).fetchone()
        blob = bytes(row[0]) if row is not None and row[0] is not None else b""
        if not blob:
            return 0, 0
        n_rows, i = varint(blob, 0)
        tokens = 0
        while i < len(blob):
            value, i = varint(blob, i)
            tokens += value
        return n_rows, tokens
    n_rows = tokens = 0
    for (sz,) in conn.execute(f"SELECT sz FROM {DOCSIZE}"):
        n_rows += 1
        tokens += size_total(sz)
    return n_rows, tokens


def _scope_totals(conn: sqlite3.Connection, scope: Scope) -> tuple[int, int]:
    """Row count and token total of the FTS rows whose source is in the packs.

    The join is the one the keyword search uses, so a duplicate FTS row counts
    once per row and an orphan FTS row does not count.
    """
    n_rows = tokens = 0
    for (sz,) in conn.execute(
        f"SELECT d.sz FROM {CONTENT} c JOIN doc_sources s ON s.source_id = c.c0 "
        f"LEFT JOIN {DOCSIZE} d ON d.id = c.id WHERE {scope.pack_frag}",
        scope.params,
    ):
        if sz is None:
            raise RuntimeError("source FTS docsize row missing")
        n_rows += 1
        tokens += size_total(sz)
    return n_rows, tokens


def _phrase_rows(conn: sqlite3.Connection, phrase: str, scope: Scope) -> tuple[int, list[Any]]:
    """Whole-table match count and the in-scope rows of one phrase."""
    n_whole = conn.execute(
        f"SELECT count(*) FROM {FTS} WHERE {FTS} MATCH :match", {"match": phrase}
    ).fetchone()[0]
    space_ok = f"(CASE WHEN {scope.space_cond} THEN 1 ELSE 0 END)" if scope.space_cond else "1"
    rows = conn.execute(
        f"SELECT f.rowid, bm25({FTS}, 0.0, :weight), d.sz, {scope.pack_expr}, {space_ok} "
        f"FROM {FTS} f JOIN doc_sources s ON s.source_id = f.source_id "
        f"LEFT JOIN {DOCSIZE} d ON d.id = f.rowid "
        f"WHERE {FTS} MATCH :match AND {scope.pack_frag}",
        {**scope.params, "weight": INVERT_WEIGHT, "match": phrase},
    ).fetchall()
    return int(n_whole), rows


def rank(
    conn: sqlite3.Connection,
    query: str,
    scope: Scope,
    *,
    committed: bool,
    open_cache: Callable[[], Any] | None = None,
) -> list[Hit]:
    """Rank every in-scope row that matches ``query`` and meets the space condition.

    The order is score descending, then FTS rowid ascending: the order in
    which FTS5 returns rows of equal rank. ``committed`` is true when the
    caller opened the read transaction itself, so the connection holds no
    uncommitted write. ``open_cache`` returns a ``_node_bm25_cache.Session``
    or ``None``; it runs after the first read, which pins the snapshot.
    """
    quoted = phrases(query)
    if not quoted:
        return []
    n_whole, tokens_whole = _whole_totals(conn, committed=committed)
    if n_whole <= 0 or tokens_whole <= 0:
        return []
    session = open_cache() if open_cache is not None else None
    key = (CACHE_KEY, *scope.key)
    cached = session.scope_get(key) if session is not None else None
    if cached is not None:
        n_scope, tokens_scope = cached
    else:
        n_scope, tokens_scope = _scope_totals(conn, scope)
        if session is not None:
            session.scope_put(key, (n_scope, tokens_scope))
    if n_scope <= 0 or tokens_scope <= 0:
        return []

    avgdl_whole = float(tokens_whole) / float(n_whole)
    avgdl_scope = float(tokens_scope) / float(n_scope)
    counts: dict[int, dict[str, int]] = {}
    rows_info: dict[int, tuple[int, str, bool]] = {}
    scope_hits: dict[str, int] = {}
    for phrase in dict.fromkeys(quoted):
        n_hits, rows = _phrase_rows(conn, phrase, scope)
        scope_hits[phrase] = len(rows)
        whole_idf = idf(n_whole, n_hits)
        for rowid, value, sz, pack_id, space_ok in rows:
            if sz is None:
                raise RuntimeError("source FTS docsize row missing")
            length = size_total(sz)
            k = K1 * (1 - B + B * length / avgdl_whole)
            counts.setdefault(rowid, {})[phrase] = invert_frequency(-value, whole_idf, k)
            rows_info[rowid] = (length, pack_id, bool(space_ok))

    scope_idf = {phrase: idf(n_scope, n) for phrase, n in scope_hits.items()}
    hits: list[Hit] = []
    for rowid, (length, pack_id, space_ok) in rows_info.items():
        if not space_ok:
            continue
        hits.append(Hit(rowid, _score(quoted, counts[rowid], scope_idf, length, avgdl_scope),
                        pack_id))
    hits.sort(key=lambda h: (-h.score, h.rowid))
    return hits


def _score(quoted: Sequence[str], row_counts: dict[str, int], scope_idf: dict[str, float],
           length: int, avgdl: float) -> float:
    """FTS5 bm25 of one row, in the operation order of fts5Bm25Function."""
    score = 0.0
    for phrase in quoted:
        freq = float(row_counts.get(phrase, 0))
        score += scope_idf[phrase] * (
            (freq * (K1 + 1.0)) / (freq + K1 * (1 - B + B * length / avgdl))
        )
    return score
