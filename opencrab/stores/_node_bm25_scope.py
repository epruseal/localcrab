"""The documents of the requested packs, read once for one node BM25 search (#1215).

The scope df of a term (#781) and the pruner's candidates (#567) are one set: the documents of
the packs that hold the term. Before this module, two statements joined the whole MATCH set of
the term to the document table. Now the search reads the documents of the packs one time and the
MATCH rowids of each term one time, and compares the two arrays.

Design: docs/issue-1215-bm25-match-once.md. Every function reads inside the caller's snapshot.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import numpy as np

from opencrab.stores import _node_bm25_prune as _prune

# A scope with more than this part of the indexed documents is not read as arrays. A search of
# all packs then uses the statements that it used before.
WIDE_PART = 4


def _places(keys: np.ndarray, rows: np.ndarray) -> np.ndarray:
    """The places in ``keys`` of those that are in ``rows``. Both ascend and have no repeat.

    The work and the result follow the smaller array, so a rare term is cheap in a large scope.
    """
    if rows.size < keys.size:
        at = np.minimum(np.searchsorted(keys, rows), keys.size - 1)
        return at[keys[at] == rows].astype(np.int32)
    return np.flatnonzero(rows[np.minimum(np.searchsorted(rows, keys), rows.size - 1)] == keys).astype(np.int32)


def _whole(keys: np.ndarray, count: int) -> bool:
    """True when ``keys`` are ``count`` numbers that ascend and have no repeat."""
    return keys.size == count and bool((keys[1:] > keys[:-1]).all())


class ScopeDocs:
    """The indexed documents of the packs, and which of them hold a term."""

    def __init__(self, conn: sqlite3.Connection, fts: str, docs: str, packs: tuple[str, ...],
                 session: Any | None, keys: np.ndarray, dl: np.ndarray) -> None:
        self._conn = conn
        self._fts = fts
        self._docs = docs
        self._packs = packs
        self._session = session
        self._held: dict[str, np.ndarray | None] = {}
        self.keys = keys
        self.dl = dl

    def holding(self, term: str, df: int, cf: int) -> np.ndarray | None:
        """The places in ``keys`` of the documents that hold ``term``.

        ``None`` when the MATCH set does not have the ``df`` documents of the vocabulary
        (#567 design 6.5). The places of a heavy term stay in the cache, as its postings do.
        """
        if term in self._held:
            return self._held[term]
        name = ("scope", self._packs, term)
        heavy = self._session is not None and cf > _prune.FULL_SCAN_CF_MAX
        hit = self._session.postings_get(name) if heavy else None
        places = hit[0] if hit is not None else self._read(term, df)
        if heavy and hit is None and places is not None:
            self._session.postings_put(name, places)
        self._held[term] = places
        return places

    def _read(self, term: str, df: int) -> np.ndarray | None:
        try:
            text = self._conn.execute(
                f"SELECT group_concat(rowid, ' ') FROM {self._fts} WHERE {self._fts} MATCH ?",
                (_prune.match_phrase(term),),
            ).fetchone()[0]
        except sqlite3.DataError:
            return None  # Longer than the text limit of SQLite. Other packs must not stop the search.
        rows = _prune._ints(text)
        return _places(self.keys, rows) if _whole(rows, df) else None

    def accepted(self, keys: np.ndarray, spaces: list[str] | None, row_cond: str | None) -> np.ndarray:
        """The places of the ``keys`` whose document row passes the space and version conditions.

        This and ``_match_docs`` are the two entries of a candidate. A new condition on the
        documents goes into both.
        """
        conds = [row_cond] if row_cond is not None else []
        if spaces:
            conds.append(f"d.space IN ({','.join('?' for _ in spaces)})")
        if not conds or not keys.size:
            return np.arange(keys.size)
        count, text = self._conn.execute(
            f"SELECT count(*), group_concat(d.doc_key, ' ') FROM json_each(?) j "
            f"CROSS JOIN {self._docs} d ON d.doc_key = j.value WHERE {' AND '.join(conds)}",
            (json.dumps(keys.tolist()), *(spaces or [])),
        ).fetchone()
        kept = _prune._ints(text)
        if not _whole(kept, count):
            raise _prune.PruneFallbackError("match text")
        return _places(keys, kept)


def read_scope(
    conn: sqlite3.Connection, fts: str, docs: str, packs: tuple[str, ...], n_docs: int, session: Any | None,
) -> tuple[int, int, ScopeDocs | None]:
    """``(N, total length, documents)`` of the packs. A wide scope has no documents.

    One statement reads up to the limit. Only for a wide scope, a second one counts the rest.
    """
    limit = n_docs // WIDE_PART
    counted = session.scope_get(("docs", packs)) if session is not None else None
    if counted is not None and counted[0] > limit:
        return *counted, None
    name = ("scope", packs)
    arrays = session.postings_get(name) if session is not None else None
    if counted is not None and arrays is not None:
        return *counted, ScopeDocs(conn, fts, docs, packs, session, *arrays)
    member, bound = _prune.pack_member("pack_id", "?1", list(packs))
    n, length, last, keys_text, dl_text = conn.execute(
        f"SELECT count(*), TOTAL(dl), max(doc_key), group_concat(doc_key, ' '), group_concat(dl, ' ') "
        f"FROM (SELECT doc_key, dl FROM {docs} WHERE {member} ORDER BY doc_key LIMIT ?2)",
        (bound, limit + 1),
    ).fetchone()
    found = None
    if n > limit:
        more, more_length = conn.execute(
            f"SELECT count(*), TOTAL(dl) FROM {docs} WHERE {member} AND doc_key > ?2", (bound, last)
        ).fetchone()
        n, length = n + more, length + more_length
    else:
        keys, dl = _prune._ints(keys_text), _prune._ints(dl_text)
        if dl.size == n and _whole(keys, n):
            found = ScopeDocs(conn, fts, docs, packs, session, keys, dl)
            if session is not None:
                session.postings_put(name, keys, dl)
    if session is not None:
        session.scope_put(("docs", packs), (int(n), int(length)))
    return int(n), int(length), found
