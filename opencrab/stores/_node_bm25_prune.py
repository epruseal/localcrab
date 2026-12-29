"""Exact top-k pruning for the SQLite node BM25 search (#567).

The design is ``docs/issue-567-bm25-prune.md``. ``select`` returns the scored
candidates that contain the exact top ``limit``, in the order of
``_node_bm25_sqlite.search``. The caller runs the current-row checks on that
list. Scores are computed with ``bm25_score``, so the result equals the full
computation.

Term-at-a-time MaxScore: terms are taken in descending upper bound. When the
upper bound of the pending terms falls below the k-th lower bound, the search
takes no new documents. Candidates get the pending terms from a posting scan
or from re-tokenising their current row.

Every function reads inside the caller's read transaction. Nothing is written.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter
from collections.abc import Callable
from typing import Any

import numpy as np

from opencrab.ontology.bm25 import _B, _DELTA, _K1, LARGEST, Slots, bm25_score, name_share
from opencrab.stores._sql_dialect import SQLITE

# Entry conditions (design 6.1). FULL_SCAN_CF_MAX only chooses the cheaper path.
FULL_SCAN_CF_MAX = 50_000
PRUNE_MAX_TERMS = 4096

# Cost estimates in microseconds (design 6.3). They choose paths, not results.
SCAN_US = 0.25           # one posting occurrence
RETOK_BASE_US = 50.0     # re-tokenising one document
RETOK_TOKEN_US = 1.0     # plus one stored token
SEED_BUDGET_US = 30_000.0
SEED_MAX = 400
SEEN_KEYS = 64_000_000   # from this document key on, no array has a place for each key


class PruneFallbackError(Exception):
    """A fixed reason identifies the check that failed."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class StaleTextError(Exception):
    """The current text of this many candidates has other terms than the index (#1480)."""


RowToNode = Callable[[Any], dict[str, Any]]


def eligible(n_terms: int, cf_sum: int, limit: int, idf: dict[str, float]) -> bool:
    """True when ``select`` may run (the caller checks the switch and pending)."""
    if limit <= 0 or n_terms > PRUNE_MAX_TERMS:
        return False
    # Design 6.1: a computed idf of 0 would break the strict upper bound.
    if not idf or not all(v > 0 for v in idf.values()):
        return False
    return cf_sum > FULL_SCAN_CF_MAX


def _ints(text: str | None) -> np.ndarray:
    if not text:
        return np.zeros(0, dtype=np.int64)
    return np.fromstring(text, dtype=np.int64, sep=" ")


def _postings(conn: sqlite3.Connection, vinst: str, term: str) -> tuple[np.ndarray, np.ndarray]:
    """(doc keys ascending, tf) of one term from the instance vocabulary."""
    row = conn.execute(
        f"SELECT count(*), group_concat(doc, ' ') FROM {vinst} WHERE term=?", (term,)
    ).fetchone()
    occ = _ints(row[1])
    if occ.size != int(row[0]):
        raise PruneFallbackError("posting text")
    if occ.size == 0:
        return occ, occ
    if np.any(np.diff(occ) < 0):
        raise PruneFallbackError("posting order")
    starts = np.concatenate(([0], np.flatnonzero(np.diff(occ)) + 1))
    tf = np.diff(np.concatenate((starts, [occ.size])))
    return occ[starts], tf


def _lookup(keys_sorted: np.ndarray, values: np.ndarray, keys: np.ndarray) -> np.ndarray:
    if keys.size == 0 or keys_sorted.size == 0:
        return np.zeros(keys.size, dtype=np.int64)
    pos = np.minimum(np.searchsorted(keys_sorted, keys), keys_sorted.size - 1)
    return np.where(keys_sorted[pos] == keys, values[pos], 0)


def _contrib(tf: np.ndarray, dl: np.ndarray, idf_t: float, mult_t: int, avgdl: float) -> np.ndarray:
    """``bm25_score``'s term contribution times the query repeat (design 6.2)."""
    tfm = tf.astype(np.float64)
    dlm = dl.astype(np.float64)
    return mult_t * idf_t * (
        tfm * (_K1 + 1) / (tfm + _K1 * (1 - _B + _B * dlm / max(avgdl, 1))) + _DELTA
    )


def _kth(values: np.ndarray, k: int) -> float:
    """The k-th largest value; -inf when there are fewer than k values."""
    if values.size < k:
        return -math.inf
    return float(np.partition(values, values.size - k)[values.size - k])


def _topk_index(values: np.ndarray, k: int) -> np.ndarray:
    """Indices of the k largest values (ties broken arbitrarily)."""
    if values.size <= k:
        return np.arange(values.size)
    return np.argpartition(values, values.size - k)[values.size - k:]


def _retok_cost(dls: np.ndarray) -> float:
    return float(RETOK_BASE_US * dls.size + RETOK_TOKEN_US * float(dls.sum()))


def pack_member(expr: str, placeholder: str, packs: list[str]) -> tuple[str, str]:
    """The condition that ``expr`` is one of ``packs``, and the value of its one bind (#914).

    The pack list is one JSON array, so the count of SQL variables does not follow the count
    of packs. Before that, a scope at the variable limit failed, and only when a query term was
    in the index, so the warning told about packs outside the scope. A pack id has only the
    characters of ``PACK_ID_RE``, and a search narrows the requested packs to registered ones.
    So no id here has a NUL, which some SQLite versions cut in JSON text.

    One pack is compared with ``=``, because the array lookup costs more for each row.
    """
    if len(packs) == 1:
        return f"{expr} = {placeholder}", packs[0]
    cond, bind = SQLITE.in_string_array(expr, placeholder)
    return cond, bind(packs)


def _doc_rows(conn: sqlite3.Connection, docs: str, columns: str, keys: list[int]) -> sqlite3.Cursor:
    """``doc_key`` and ``columns`` of the documents in ``keys``.

    The keys are one JSON array bind, so no key count reaches the SQL variable limit (#914).
    """
    return conn.execute(
        f"SELECT doc_key, {columns} FROM {docs} WHERE doc_key IN (SELECT value FROM json_each(?))",
        (json.dumps(keys),),
    )


class _Seen:
    """The document keys that the search took, also those that it dropped (#1215).

    One byte for each key up to the largest one. The index gives the keys in sequence, so the
    array is small. A lookup in it does not sort, as ``np.isin`` does.
    """

    def __init__(self) -> None:
        self.flags = np.zeros(0, dtype=bool)
        self.keys: np.ndarray | None = None  # In place of ``flags`` when a key has no place there.

    def take(self, keys: np.ndarray) -> np.ndarray:
        """The mask of the ascending ``keys`` that are new. After the call, no key is new."""
        if self.keys is None and keys.size and (keys[0] < 0 or keys[-1] >= SEEN_KEYS):
            self.keys = np.flatnonzero(self.flags)
            self.flags = self.flags[:0].copy()
        if self.keys is not None:
            new = ~np.isin(keys, self.keys)
            self.keys = np.concatenate((self.keys, keys[new]))
            return new
        if keys.size and keys[-1] >= self.flags.size:
            size = min(max(int(keys[-1]) + 1, 2 * self.flags.size), SEEN_KEYS)
            self.flags = np.concatenate((self.flags, np.zeros(size - self.flags.size, dtype=bool)))
        new = ~self.flags[keys]
        self.flags[keys] = True
        return new


class _Candidates:
    """Column arrays of the candidate documents (design 6.2).

    ``order`` numbers the documents as they come, so it stays ascending. What a scan reads
    for a term stays under these numbers and does not follow the changes of the other
    columns (#1215). A document that comes after the scan is not there: it has no such term.
    """

    def __init__(self) -> None:
        empty = np.zeros(0, dtype=np.int64)
        self.keys = empty
        self.dls = empty
        self.order = empty
        self.part = np.zeros(0, dtype=np.float64)
        self.exact = np.zeros(0, dtype=np.float64)
        self.has_exact = np.zeros(0, dtype=bool)
        self.count = 0
        self.tfs: dict[str, tuple[np.ndarray, np.ndarray]] = {}  # term -> (order, tf) without an exact score
        # name of ``Slots`` -> (place, order, contribution) of each term of the name (#1154)
        self.shares: dict[str, list[tuple[int, np.ndarray, np.ndarray]]] = {}

    def lower(self) -> np.ndarray:
        return np.where(self.has_exact, self.exact, self.part)

    def keep(self, mask: np.ndarray) -> None:
        if mask.all():
            return
        for name in ("keys", "dls", "order", "part", "exact", "has_exact"):
            setattr(self, name, getattr(self, name)[mask])

    def add(self, keys: np.ndarray, dls: np.ndarray) -> None:
        n = keys.size
        self.keys = np.concatenate((self.keys, keys))
        self.dls = np.concatenate((self.dls, dls))
        self.order = np.concatenate((self.order, np.arange(self.count, self.count + n)))
        self.count += n
        self.part = np.concatenate((self.part, np.zeros(n)))
        self.exact = np.concatenate((self.exact, np.zeros(n)))
        self.has_exact = np.concatenate((self.has_exact, np.zeros(n, dtype=bool)))

    def tfs_of(self, idx: np.ndarray) -> dict[str, list[int]]:
        """The tf of each scanned term in the candidates ``idx``, which have no exact score."""
        order = self.order[idx]
        return {term: _lookup(*held, order).tolist() for term, held in self.tfs.items()}


def _more(place: int, share: np.ndarray, part: np.ndarray) -> np.ndarray:
    """The share of a place in a name with one more term (``bm25.add_up``)."""
    return np.maximum(share, part) if place in LARGEST else share + part


def select(
    conn: sqlite3.Connection,
    row_to_node: RowToNode,
    *,
    names: dict[str, str],
    q_terms: list[str],
    idf: dict[str, float],
    df: dict[str, int],
    cf: dict[str, int],
    avgdl: float,
    pack_set: list[str],
    spaces: list[str] | None,
    limit: int,
    max_text_chars: int | None,
    node_terms: Callable[[dict[str, Any], int | None], list[str]],
    node_columns: str,
    stats: dict[str, Any] | None = None,
    cache: Any | None = None,
    row_cond: str | None = None,
    slots: Slots | None = None,
    scope: Any | None = None,
    read_texts: bool = True,
) -> list[tuple[float, str, str, str]]:
    """Return ``(score, updated_at, space, node_id)`` in search order.

    ``names`` maps "fts", "vinst" and "docs" to the index table names. The list
    holds every document of the exact top ``limit`` and the boundary
    ties (design 6.4). Raises ``PruneFallbackError`` when a consistency check fails.
    ``cache`` is a ``_node_bm25_cache.Session`` or ``None``. With a session, a heavy
    term's posting arrays come from the cache and a scan of such a term costs nothing
    (#667 design 5.3). The cost changes the path only, never the result.
    ``slots`` are the terms that say one name or word; a document gets one share for them (#1062, #1154).
    ``scope`` is a ``_node_bm25_scope.ScopeDocs`` or ``None``. With it, the documents of a term come
    from the MATCH set that the scope df read (#1215).
    ``read_texts`` lets the search count terms in the current text of a candidate. When one text differs
    from the index, the others are in doubt too: ``StaleTextError`` asks for a search without texts (#1480).
    """
    slots = slots or {}
    fts, vinst, docs = names["fts"], names["vinst"], names["docs"]
    k = limit
    mult = Counter(t for t in q_terms if t in idf)
    ub = {t: mult[t] * idf[t] * (_K1 + 1 + _DELTA) for t in idf}
    # Design 6.2 and 6.4: every compared value is a sum of non-negative terms,
    # so its rounding error is relative to the value. rho covers it many times.
    rho = 2.0 ** -30 * (len(q_terms) + 32)
    pending = sorted(idf, key=lambda t: (-ub[t], t))
    want = set(idf)
    cand = _Candidates()
    seen = _Seen()
    posted = _Seen()  # The documents of the scanned postings.
    closed = False
    log = stats if stats is not None else {}
    log.update({"postings": 0, "retokenised": 0, "admitted": 0, "terms": len(pending),
                "cache_hits": 0, "cache_stores": 0})

    def new_docs(term: str) -> tuple[np.ndarray, np.ndarray]:
        """(doc keys, dl) of the term's accepted documents that the search did not take before."""
        if scope is None:
            keys, dl = _match_docs(conn, fts, docs, term, pack_set, spaces, df[term], row_cond=row_cond)
            new = seen.take(keys)
            return keys[new], dl[new]
        held = scope.holding(term, df[term], cf[term])
        if held is None:
            raise PruneFallbackError("match count")
        keys, dl = scope.keys[held], scope.dl[held]
        new = seen.take(keys)  # A rejected key is taken too, so its row is read one time.
        keys, dl = keys[new], dl[new]
        ok = scope.accepted(keys, spaces, row_cond)
        return keys[ok], dl[ok]

    def text_cost(dls: np.ndarray) -> float:
        return _retok_cost(dls) if read_texts else math.inf

    def scan_cf(term: str) -> int:
        """Occurrences that a scan of ``term`` reads. None when its arrays are cached."""
        return 0 if cache is not None and cache.has_postings(term) else cf[term]

    def postings(term: str) -> tuple[np.ndarray, np.ndarray]:
        if cache is not None:
            hit = cache.postings_get(term)
            if hit is not None:
                log["cache_hits"] += 1
                return hit
        found = _postings(conn, vinst, term)
        if cache is not None and cf[term] > FULL_SCAN_CF_MAX and cache.postings_put(term, *found):
            log["cache_stores"] += 1
        return found

    def retokenise(idx: np.ndarray, must_hold: str | None = None, first_new: int = -1) -> None:
        keys = [int(x) for x in cand.keys[idx]]
        where: dict[int, tuple[str, str]] = {}
        for key, space, node_id in _doc_rows(conn, docs, "space, node_id", keys):
            where[int(key)] = (space, node_id)
        scanned = cand.tfs_of(idx)
        stale = 0
        for i, (j, key) in enumerate(zip(idx, keys)):
            if key not in where:
                raise PruneFallbackError("docs row")
            row = conn.execute(
                f"SELECT {node_columns} FROM doc_nodes WHERE space=? AND node_id=?", where[key]
            ).fetchone()
            if row is None:
                raise PruneFallbackError("node row")
            terms = node_terms(row_to_node(row), max_text_chars)
            tf_map = Counter(t for t in terms if t in want)
            stale += (len(terms) != int(cand.dls[j]) or any(tf_map[term] != tfs[i] for term, tfs in scanned.items())
                      or (must_hold is not None and j >= first_new and not tf_map[must_hold]))
            cand.exact[j] = bm25_score(q_terms, tf_map, idf, int(cand.dls[j]), avgdl, slots)
            cand.has_exact[j] = True
        log["retokenised"] += len(keys)
        if stale:
            raise StaleTextError(stale)

    def add_tf(term: str, tf: np.ndarray) -> None:
        rows = np.flatnonzero((tf > 0) & ~cand.has_exact)
        order = cand.order[rows]
        cand.tfs[term] = (order, tf[rows])
        part = _contrib(tf[rows], cand.dls[rows], idf[term], mult[term], avgdl)
        if term not in slots:
            cand.part[rows] += part
            return
        # The lower bound takes only what the share of the name grows by (#1062).
        name, place = slots[term]
        terms = cand.shares.setdefault(name, [])
        share = np.zeros((4, rows.size))
        for at, held, before in terms:
            share[at] = _more(at, share[at], _lookup(held, before, order))
        terms.append((place, order, part))
        old = name_share(*share, larger=np.maximum)
        share[place] = _more(place, share[place], part)
        cand.part[rows] += name_share(*share, larger=np.maximum) - old

    while pending:
        rest = math.fsum(ub[t] for t in pending)
        if cand.keys.size:
            top = _topk_index(cand.lower(), k)
            top = top[~cand.has_exact[top]]
            if 0 < top.size <= SEED_MAX and text_cost(cand.dls[top]) <= SEED_BUDGET_US:
                retokenise(top)
            theta = _kth(cand.lower(), k)
            upper = np.where(cand.has_exact, cand.exact, cand.part + rest)
            cand.keep(upper * (1 + rho) >= theta * (1 - rho))
            closed = closed or theta * (1 - rho) > rest * (1 + rho)
        nonexact = np.flatnonzero(~cand.has_exact)
        if closed:
            scan_cost = SCAN_US * sum(scan_cf(t) for t in pending)
            if text_cost(cand.dls[nonexact]) <= scan_cost:
                if nonexact.size:
                    retokenise(nonexact)
                break
            term = max(pending, key=lambda t: (ub[t] / max(scan_cf(t), 1), t))
            pending.remove(term)
            p_keys, p_tf = postings(term)
            log["postings"] += 1
            add_tf(term, _lookup(p_keys, p_tf, cand.keys))
            continue
        term = pending.pop(0)
        new_keys, new_dl = new_docs(term)
        log["admitted"] += new_keys.size
        # A document of a scanned term must come with that term (#1215). A later one has no tf of it.
        if not posted.take(new_keys).all():
            raise PruneFallbackError("tf")
        if text_cost(new_dl) + text_cost(cand.dls[nonexact]) < SCAN_US * scan_cf(term):
            start = cand.keys.size
            cand.add(new_keys, new_dl)
            idx = np.concatenate((nonexact, np.arange(start, cand.keys.size)))
            if idx.size:
                retokenise(idx, must_hold=term, first_new=start)
            continue  # Documents taken later cannot hold this term (design 6.4, 1).
        p_keys, p_tf = postings(term)
        log["postings"] += 1
        posted.take(p_keys)
        tf_old = _lookup(p_keys, p_tf, cand.keys)
        tf_new = _lookup(p_keys, p_tf, new_keys)
        if new_keys.size and not np.all(tf_new > 0):
            raise PruneFallbackError("match outside postings")
        cand.add(new_keys, new_dl)
        add_tf(term, np.concatenate((tf_old, tf_new)))

    if cand.keys.size == 0:
        return []
    low = cand.lower()
    chosen = np.flatnonzero(low >= _kth(low, k) * (1 - 2 * rho))
    log["chosen"] = int(chosen.size)
    scored_idx: list[tuple[float, int]] = []
    scanned = cand.tfs_of(chosen)
    for i, j in enumerate(chosen):
        if cand.has_exact[j]:
            score = float(cand.exact[j])
        else:
            tf_map = {t: tfs[i] for t, tfs in scanned.items() if tfs[i] > 0}
            score = bm25_score(q_terms, tf_map, idf, int(cand.dls[j]), avgdl, slots)
        if score > 0:
            scored_idx.append((score, int(cand.keys[j])))
    info: dict[int, tuple[str, str, str]] = {}
    keys = [key for _score, key in scored_idx]
    for key, upd, space, node_id in _doc_rows(conn, docs, "updated_at, space, node_id", keys):
        info[int(key)] = (upd, space, node_id)
    if len(info) != len(keys):
        raise PruneFallbackError("docs info")
    scored = [(score, *info[key]) for score, key in scored_idx]
    # (-score, updated_at DESC, space, node_id): stable sorts, last key first.
    scored.sort(key=lambda c: (c[2], c[3]))
    scored.sort(key=lambda c: c[1], reverse=True)
    scored.sort(key=lambda c: -c[0])
    return scored


def match_phrase(term: str) -> str:
    """The MATCH text that finds only ``term``."""
    return '"' + term.replace('"', '""') + '"'


def _match_docs(
    conn: sqlite3.Connection,
    fts: str,
    docs: str,
    term: str,
    packs: list[str],
    spaces: list[str] | None,
    df_term: int,
    *,
    row_cond: str | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """(doc keys, dl) of the term's documents in the packs and spaces.

    ``row_cond`` (#810 HS1) is a SQL condition on ``d.node_id`` without binds.
    This and ``ScopeDocs.accepted`` (#1215) are the two candidate entries, so the
    pruner never takes a document that the condition rejects (design 6.3).

    ``CROSS JOIN`` keeps the full-text table as the outer loop (#1193). With a space
    condition, SQLite can start at the (space, node_id) index of the documents instead. It
    then opens the full-text search again for each node of the space.
    """
    # ?1 is the MATCH term, which appears twice. ?2 is the pack list (#914).
    cond, bound = pack_member("d.pack_id", "?2", packs)
    params: list[Any] = [match_phrase(term), bound]
    if spaces:
        cond += " AND d.space IN (" + ",".join(f"?{i}" for i in range(3, 3 + len(spaces))) + ")"
        params += list(spaces)
    if row_cond is not None:
        cond += f" AND {row_cond}"
    row = conn.execute(
        f"SELECT (SELECT count(*) FROM {fts} WHERE {fts} MATCH ?1), count(*), "
        f"group_concat(d.doc_key, ' '), group_concat(d.dl, ' ') "
        f"FROM {fts} f CROSS JOIN {docs} d ON d.doc_key = f.rowid "
        f"WHERE {fts} MATCH ?1 AND {cond}",
        params,
    ).fetchone()
    # Design 6.5: the MATCH set must be the posting set of the term.
    if int(row[0]) != df_term:
        raise PruneFallbackError("match count")
    n = int(row[1])
    keys = _ints(row[2])
    dl = _ints(row[3])
    if keys.size != n or dl.size != n:
        raise PruneFallbackError("match text")
    if n > 1 and np.any(np.diff(keys) <= 0):
        order = np.argsort(keys, kind="stable")
        keys, dl = keys[order], dl[order]
        if np.any(np.diff(keys) == 0):
            raise PruneFallbackError("match duplicate")
    return keys, dl
