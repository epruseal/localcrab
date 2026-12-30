"""The node BM25 index of one database version, read into arrays (#1427).

Design: docs/issue-1427-bm25-arrays.md. A search adds the scores of its terms in numpy
arrays that have one place for each indexed document. That sum chooses the documents, and
``bm25_score`` computes the score of the chosen ones. Thus the answer does not depend on the
sequence of the additions. The arrays stay in the cache of #667 while the database keeps its
version.

Every function reads inside the caller's read transaction. Nothing is written.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter
from collections.abc import Container, Iterator
from typing import Any

import numpy as np

from opencrab.ontology.bm25 import _B, _DELTA, _K1, LARGEST, Slots, bm25_score, name_share

KEYS_AT_ONCE = 10_000

Scored = tuple[float, str, str, str]  # score, updated_at, space, node_id


def in_order(scored: list[Scored]) -> list[Scored]:
    """Sort by (-score, updated_at DESC, space, node_id): stable sorts, last key first."""
    scored.sort(key=lambda c: (c[2], c[3]))
    scored.sort(key=lambda c: c[1], reverse=True)
    scored.sort(key=lambda c: -c[0])
    return scored


def _ints(text: str | None) -> np.ndarray:
    return np.fromstring(text, dtype=np.int64, sep=" ") if text else np.zeros(0, dtype=np.int64)


def _documents(conn: sqlite3.Connection, table: str, session: Any | None) -> tuple[np.ndarray, ...]:
    """``(doc_key, dl, group)`` of each indexed document with ascending keys, and the ``(pack, space)`` of each group."""
    held = session.postings_get(("docs",)) if session is not None else None
    if held is None:
        try:  # Three texts take less than half of the time of one row for each document.
            count, *texts, names = conn.execute(
                f"SELECT count(*), group_concat(doc_key, ' '), group_concat(dl, ' '), "
                f"group_concat(pack_id || char(30) || space, char(31)) FROM {table}"
            ).fetchone()
            keys, dl = map(_ints, texts)
            said = names.split("\x1f") if names else []
            number = {name: i for i, name in enumerate(dict.fromkeys(said))}
            groups = [tuple(name.split("\x1e")) for name in number]
            # A name can have a separator, and SQLite does not promise the sequence of the rows.
            whole = keys.size == dl.size == len(said) == count and bool((keys[1:] > keys[:-1]).all()) and all(
                len(group) == 2 for group in groups)
        except sqlite3.DataError:  # The texts can pass the length limit of SQLite (#1480).
            whole = False
        if not whole:
            rows = [tuple(row) for row in conn.execute(f"SELECT doc_key, dl, pack_id, space FROM {table} ORDER BY doc_key")]
            keys, dl = np.array([row[:2] for row in rows], dtype=np.int64).reshape(-1, 2).T
            said = [row[2:] for row in rows]
            number = {group: i for i, group in enumerate(dict.fromkeys(said))}
            groups = list(number)
        held = (keys, dl.astype(np.int32), np.fromiter(map(number.__getitem__, said), dtype=np.int32, count=len(said)),
                np.array(groups, dtype=object).reshape(-1, 2))
        if session is not None:
            session.postings_put(("docs",), *held)
    return held


def _postings(conn: sqlite3.Connection, vinst: str, term: str) -> tuple[np.ndarray, np.ndarray]:
    """The keys of the documents that hold ``term``, ascending, and how many times each one does."""
    try:
        count, text = conn.execute(f"SELECT count(*), group_concat(doc, ' ') FROM {vinst} WHERE term=?", (term,)).fetchone()
        found = _ints(text)
        if found.size == count and not (found[1:] < found[:-1]).any():
            starts = np.flatnonzero(np.diff(found, prepend=found[:1] - 1))
            return found[starts], np.diff(starts, append=found.size)
    except sqlite3.DataError:  # The text of a very common term can pass the length limit of SQLite (#1480).
        pass
    rows = conn.execute(f"SELECT doc, count(*) FROM {vinst} WHERE term=? GROUP BY doc ORDER BY doc", (term,)).fetchall()
    keys, tf = np.array(rows, dtype=np.int64).reshape(-1, 2).T
    return keys, tf


def _rows(conn: sqlite3.Connection, table: str, columns: str, keys: np.ndarray, where: str = "1") -> Iterator[tuple]:
    """``columns`` of the documents ``keys`` that pass ``where``. The keys go in parts, so none passes the length limit."""
    for start in range(0, keys.size, KEYS_AT_ONCE):
        yield from conn.execute(
            f"SELECT {columns} FROM json_each(?) j CROSS JOIN {table} d ON d.doc_key = j.value WHERE {where}",
            (json.dumps(keys[start:start + KEYS_AT_ONCE].tolist()),))


class PackDocs:
    """The indexed documents of the packs, and the ones among them that hold a term.

    A document is its place in the arrays of the whole index, so the arrays of a term serve every set of packs.
    """

    def __init__(self, conn: sqlite3.Connection, table: str, vinst: str, packs: list[str], session: Any | None) -> None:
        self._conn, self._table, self._vinst, self._session = conn, table, vinst, session
        self.keys, self.dl, self._group, self._groups = _documents(conn, table, session)
        self._mine = self._in_groups(0, set(packs))
        self.count = int(np.count_nonzero(self._mine))
        self.avgdl = int(self.dl[self._mine].sum()) / self.count if self.count else 0.0
        self._held: dict[str, tuple[np.ndarray, np.ndarray]] = {}

    def _in_groups(self, column: int, names: Container[str]) -> np.ndarray:
        """The mask of the documents whose pack (column 0) or space (column 1) is in ``names``."""
        return np.array([name in names for name in self._groups[:, column]], dtype=bool)[self._group]

    def df(self, term: str) -> int:
        return int(self.holding(term)[0].size)

    def holding(self, term: str) -> tuple[np.ndarray, np.ndarray]:
        """The ascending places of the documents that hold ``term``, and its count in each one."""
        if term not in self._held:
            found = self._session.postings_get(term) if self._session is not None else None
            if found is None:
                keys, tf = _postings(self._conn, self._vinst, term)
                at, own = _find(self.keys, keys)
                found = at[own].astype(np.int32), tf[own].astype(np.int32)
                if self._session is not None:
                    self._session.postings_put(term, *found)
            at, tf = found
            own = self._mine[at]
            self._held[term] = at[own], tf[own]
        return self._held[term]

    def accepted(self, at: np.ndarray, spaces: list[str] | None, row_cond: str | None) -> np.ndarray:
        """The mask of the places ``at`` whose document passes the space and version conditions."""
        ok = self._in_groups(1, spaces)[at] if spaces else np.ones(at.size, dtype=bool)
        if row_cond is not None:
            passed = np.array([key for key, in _rows(self._conn, self._table, "d.doc_key", self.keys[at], row_cond)], dtype=np.int64)
            own = np.zeros(at.size, dtype=bool)
            own[_find(self.keys[at], passed)[0]] = True
            ok &= own
        return ok


def _find(places: np.ndarray, values: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Where each of ``values`` is in the ascending ``places``, and the mask of the ones that are there."""
    if not places.size:
        return np.zeros(values.size, dtype=np.int64), np.zeros(values.size, dtype=bool)
    at = np.minimum(np.searchsorted(places, values), places.size - 1)
    return at, places[at] == values


class Ranking:
    """The documents that hold a term of the question, the best ones first."""

    def __init__(
        self, docs: PackDocs, q_terms: list[str], idf: dict[str, float], slots: Slots, *,
        spaces: list[str] | None, row_cond: str | None, without: list[int],
    ) -> None:
        """``slots`` are the terms that say one name or word; a document gets one share for them (#1062, #1154).

        ``without`` has the keys of the documents that the caller scores itself.
        """
        self._docs, self._q_terms, self._idf, self._slots = docs, q_terms, idf, slots
        times = Counter(term for term in q_terms if term in idf)
        at = np.flatnonzero(self._add(times))
        ok = docs.accepted(at, spaces, row_cond)
        if without:
            ok &= ~np.isin(docs.keys[at], without)
        self._at = at[ok]
        self._part = self._sum[self._at]
        # The sum and ``bm25_score`` add the same numbers. The difference is the rounding of not more than a few
        # operations for each word, and it is relative to the sum of the largest shares (design 4).
        largest = math.fsum(n * abs(idf[term]) * (_K1 + 1 + _DELTA) for term, n in times.items())
        self._margin = 2.0 ** -30 * (len(q_terms) + 32) * largest

    def _add(self, times: Counter[str]) -> np.ndarray:
        """Add the share of each term. Return the mask of the documents that hold one."""
        docs, size = self._docs, self._docs.keys.size
        self._sum, held = np.zeros(size), np.zeros(size, dtype=bool)
        names: dict[str, list[tuple[int, np.ndarray, np.ndarray]]] = {}
        for term, n in times.items():
            at, tf = docs.holding(term)
            held[at] = True
            place = self._slots[term][1] if term in self._slots else None
            norm = _K1 * (1 - _B + _B * docs.dl[at] / max(docs.avgdl, 1))
            share = (1 if place in LARGEST else n) * self._idf[term] * (tf * (_K1 + 1) / (tf + norm) + _DELTA)
            if place is None:
                self._sum[at] += share
            else:
                names.setdefault(self._slots[term][0], []).append((place, at, share))
        for terms in names.values():
            rows = np.unique(np.concatenate([at for _place, at, _share in terms]))
            shares = np.zeros((4, rows.size))
            for place, at, share in terms:
                i = np.searchsorted(rows, at)
                shares[place, i] = np.maximum(shares[place, i], share) if place in LARGEST else shares[place, i] + share
            self._sum[rows] += name_share(*shares, larger=np.maximum)
        return held

    def first(self, k: int | None) -> tuple[list[Scored], bool]:
        """The first ``k`` documents with a score above 0, all of them for ``None``. The flag tells that more can follow."""
        if k is None or k >= self._at.size:
            return self._scored(self._at), False
        kth = np.partition(self._part, self._part.size - k)[self._part.size - k]
        # The k-th place can have many equal scores. The other keys of the sequence decide between them.
        scored = self._scored(self._at[self._part >= kth - self._margin])
        return scored[:k], len(scored) >= k

    def _scored(self, at: np.ndarray) -> list[Scored]:
        docs, counts = self._docs, {}
        for term in self._idf:
            places, tf = docs.holding(term)
            i, own = _find(places, at)
            if own.any():
                counts[term] = np.where(own, tf[i], 0).tolist()
        scores = {}
        for i, (key, dl) in enumerate(zip(docs.keys[at].tolist(), docs.dl[at].tolist())):
            held = {term: tf[i] for term, tf in counts.items() if tf[i]}
            score = bm25_score(self._q_terms, held, self._idf, dl, docs.avgdl, self._slots)
            if score > 0:
                scores[key] = score
        rows = _rows(docs._conn, docs._table, "d.doc_key, d.updated_at, d.space, d.node_id", np.array(list(scores), dtype=np.int64))
        return in_order([(scores[key], upd, space, node_id) for key, upd, space, node_id in rows])
