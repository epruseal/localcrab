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

import json
import logging
import math
import re
import sqlite3
import threading
from array import array
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np

from opencrab.ontology.article_refs import index_words
from opencrab.ontology.bm25 import MOST_RESPELLED
from opencrab.ontology.code_spell import Code, codes, split_names
from opencrab.ontology.text_cues import (
    OTHER_WEIGHT,
    RARE_NAME_DOCS,
    Word,
    can_follow,
    code_ends,
    is_name,
    is_ordinal,
    names_before_endings,
    names_before_words,
    question_words,
    readings,
    sure_names,
    word_forms,
)
from opencrab.stores import _source_change_log as _changes
from opencrab.stores._fts_rowid_guard import size_total, varint
from opencrab.stores._fts_words import known_words
from opencrab.stores._source_fts_sqlite import CONTENT, FTS, index_text
from opencrab.stores._sql_dialect import SQLITE
from opencrab.versions.judge import RESERVED_REVISION_PREFIX as REVISION_PREFIX

logger = logging.getLogger(__name__)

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
# The most bytes that the cached rows of phrases take (#837). A row takes 16. The key and the
# two array objects take some 400 bytes, so the phrases without a row do not pile up either.
PHRASE_BYTES = 16 * 1024 * 1024
_PHRASE_OBJECTS = 512
# FTS5 uses this idf when the formula gives zero or less.
_IDF_FLOOR = 1e-6

# A word with a form in this many rows of the scope, and in this share of them, is common (``_Forms.word_rows``, #1063).
# Both values are measured: the rows of common words are most of the time of a search.
COMMON_ROWS = 300
COMMON_SHARE = 0.01
# The words of the index. It is a TEMP table of the read connection of the store (``open_word_list``).
WORD_LIST = "source_fts_words"
# FTS5 keeps such a word as it is. It splits a word at "_" and takes the accent off "é".
_PLAIN_RE = re.compile(r"[A-Za-z0-9가-힣]+")

DOCSIZE = f"{FTS}_docsize"
DATA = f"{FTS}_data"
# FTS5 keeps the row count and the token total of each column in this record.
_AVERAGES_ID = 1


@dataclass(frozen=True)
class Scope:
    """What the store gives the rank: the pack and space SQL of one call.

    ``pack_expr`` is the SQL of the text pack id of ``s.metadata``. ``key`` is the sorted
    requested pack set without duplicates and empty values. A row is in scope when its pack
    id is in ``key``. ``spaces`` keeps the rows whose metadata has one of these spaces
    (``None`` keeps every row). The row map holds the space of each row (#1307).

    A revision row is one whose source id starts with ``REVISION_PREFIX``.
    ``exclude_revisions`` drops these rows (#842). ``revision_cond`` is a SQL condition on
    ``s.source_id`` that decides them in place of ``spaces`` (#810). With neither, a
    revision row is like any other row.
    """

    pack_expr: str
    key: tuple[str, ...]
    spaces: tuple[str, ...] | None = None
    revision_cond: str | None = None
    exclude_revisions: bool = False


@dataclass(frozen=True)
class Hit:
    """One ranked FTS row. ``pack_id`` is the text pack id of its source.

    ``rare_name`` says that the row holds a name of the question that few rows in scope hold (#1218).
    ``sure_names`` has the ones of these names that ``text_cues.sure_names`` gives (#1322).
    """

    rowid: int
    score: float
    pack_id: str
    rare_name: bool
    sure_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScopeRows:
    """FTS rows sorted by rowid: the row map, or the rows of one requested pack set.

    ``pack_index`` points into ``packs``. It is -1 for an orphan row, which only the
    row map holds. ``revision`` is true when the source id starts with
    ``REVISION_PREFIX``. ``source`` is ``_source_hash`` of the source id. Only the row
    map holds it, because only a repair reads it. ``space_index`` points into ``spaces``,
    the text spaces of the metadata as bytes (#1307). It is -1 for a row without a text
    space. ``tokens`` is the sum of ``lengths``.
    """

    rowids: np.ndarray
    lengths: np.ndarray
    pack_index: np.ndarray
    revision: np.ndarray
    source: np.ndarray
    space_index: np.ndarray
    packs: tuple[Any, ...]
    spaces: tuple[bytes, ...]
    tokens: int


@dataclass(frozen=True)
class RowMap:
    """The row map and the snapshot that it describes (#955).

    ``token`` is the change log position or the ``data_version`` token of that
    snapshot. ``drift`` is the row count and the token total of the FTS5 averages
    record minus those of ``rows``. It is (0, 0) unless the index is damaged.
    ``pinned`` is a number of the token source from after the snapshot was taken.
    """

    pack_expr: str
    token: Hashable
    rows: ScopeRows
    drift: tuple[int, int]
    pinned: int = 0


@dataclass(frozen=True)
class Ranked:
    """The ranked rows of one call: score descending, then rowid ascending.

    ``absent_names`` has the names of the question that no row in the pack scope holds (#1302), or None when
    the call did not count them. ``sure_rows`` tells for each rare sure name which rows hold it.
    ``common_names`` has the sure names that more rows in the pack scope hold (#1322).
    """

    rowids: np.ndarray
    scores: np.ndarray
    pack_index: np.ndarray
    packs: tuple[str, ...]
    rare_name: np.ndarray
    absent_names: frozenset[str] | None = None
    sure_rows: dict[str, np.ndarray] = field(default_factory=dict)
    common_names: frozenset[str] = frozenset()

    def top(self, limit: int) -> list[Hit]:
        """The first ``limit`` rows."""
        return [self._hit(i) for i in range(min(limit, len(self.rowids)))]

    def more(self, limit: int) -> list[Hit]:
        """The rows behind ``limit`` with a rare sure name (#1322)."""
        found = np.flatnonzero(np.any([*self.sure_rows.values()], axis=0)) if self.sure_rows else ()
        return [self._hit(int(i)) for i in found if i >= limit]

    def _hit(self, i: int) -> Hit:
        return Hit(int(self.rowids[i]), float(self.scores[i]),
                   self.packs[int(self.pack_index[i])], bool(self.rare_name[i]),
                   tuple(name for name, rows in sorted(self.sure_rows.items()) if rows[i]))


_EMPTY = Ranked(np.zeros(0, np.int64), np.zeros(0), np.zeros(0, np.int64), (), np.zeros(0, bool))


WordRows = tuple[np.ndarray, np.ndarray, int]  # What ``_Forms.word_rows`` gives for one word.
PhraseRows = tuple[np.ndarray, np.ndarray]  # The FTS rowids with one phrase and their ``bm25()`` values.


def _phrase_size(rows: PhraseRows) -> int:
    return _PHRASE_OBJECTS + sum(column.nbytes for column in rows)


class ScopeCache:
    """In-process cache of the row map, the ``ScopeRows`` of requested pack sets and the rows of phrases.

    One cache per store. A value is valid only for its token. There are two kinds.

    - A ``_changes.Position`` (#955) comes from the search snapshot itself, so the
      value and the token always describe one snapshot. The row map of an earlier
      position stays, and the next search repairs it (``_repaired``).
    - The ``data_version`` token of a database without the change log. The store reads
      it before its snapshot and confirms it after the first read in it (the #667
      rule). The rule holds only when that first read takes the latest snapshot, so
      the store ranks on a connection without other open statements
      (``LocalSQLDocStore._fts_read_conn``). A snapshot older than the current
      generation gets nothing, so a slow query cannot replace a newer generation.

    The cache keeps one row map, and the ``max_entries`` most recently used pack sets
    and the most recently used phrases (``PHRASE_BYTES``) of the current token. The rows
    of a phrase do not depend on the requested packs, so a second search with other
    packs reads them again without SQL (#837). Every array is immutable by convention: a repair makes new
    arrays, so a search that still reads the old ones is not disturbed.

    One thread at a time builds or repairs the map (#959). A search that waits for it holds
    only its own read snapshot, and then uses the new map or repairs it.
    """

    def __init__(self, max_entries: int = 8) -> None:
        self._lock = threading.Lock()
        self.build_lock = threading.Lock()
        self._token: Hashable | None = None
        self._stamp = 0
        self._map: RowMap | None = None
        self._entries: OrderedDict[tuple, Any] = OrderedDict()
        self._max = max_entries
        self._phrases: OrderedDict[str, PhraseRows] = OrderedDict()
        self._phrase_bytes = 0
        # Totals over the life of the cache, without the phrases. Tests read them.
        self.counts = {"hits": 0, "stores": 0, "builds": 0, "repairs": 0}

    def bind(self, token: Hashable | None, stamp: int, pinned: int = 0) -> _Bound | None:
        """``stamp`` is a number of the token source from before the snapshot, ``pinned`` one from after it."""
        if token is None:
            return None
        with self._lock:
            if token != self._token:
                if (self._token is not None and self._stamp > stamp
                        and not isinstance(token, _changes.Position)):
                    return None
                self._token, self._stamp = token, stamp
                self._drop_entries()
        return _Bound(self, token, stamp, pinned)

    def clear(self) -> None:
        """Drop every value. The next query builds them again."""
        with self._lock:
            self._map = None
            self._drop_entries()

    def _drop_entries(self) -> None:
        self._entries.clear()
        self._phrases.clear()
        self._phrase_bytes = 0

    def _get_map(self, pack_expr: str) -> RowMap | None:
        with self._lock:
            found = self._map
            return found if found is not None and found.pack_expr == pack_expr else None

    def _put_map(self, new: RowMap, *, began: int, repaired: bool) -> None:
        with self._lock:
            old = self._map
            if isinstance(new.token, _changes.Position):
                # A map carries its own position, so an older one is not wrong. But the next
                # search then repairs it or builds again. So a slow search does not replace the
                # map of a newer snapshot (#1253). The position alone does not decide: when the
                # log starts again at a small seq, it would refuse every new map. A search that
                # began after the snapshot of ``old`` has a newer one, whatever its position is.
                if (old is not None and isinstance(old.token, _changes.Position) and old.pinned > began
                        and (old.token.schema_version, old.token.seq) > (new.token.schema_version, new.token.seq)):
                    return
            elif new.token != self._token:
                return
            self._map = new
            self.counts["repairs" if repaired else "builds"] += 1

    def _get(self, token: Hashable, key: tuple) -> Any:
        with self._lock:
            if token != self._token or key not in self._entries:
                return None
            self._entries.move_to_end(key)
            self.counts["hits"] += 1
            return self._entries[key]

    def _put(self, token: Hashable, key: tuple, value: Any) -> None:
        with self._lock:
            if token != self._token:
                return
            self._entries[key] = value
            self._entries.move_to_end(key)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)
            self.counts["stores"] += 1

    def _get_phrase(self, token: Hashable, form: str) -> PhraseRows | None:
        with self._lock:
            if token != self._token or form not in self._phrases:
                return None
            self._phrases.move_to_end(form)
            return self._phrases[form]

    def _put_phrase(self, token: Hashable, form: str, rows: PhraseRows) -> None:
        size = _phrase_size(rows)
        with self._lock:
            # Another thread can have the same phrase first.
            if token != self._token or form in self._phrases or size > PHRASE_BYTES:
                return
            self._phrases[form] = rows
            self._phrase_bytes += size
            while self._phrase_bytes > PHRASE_BYTES:
                _form, old = self._phrases.popitem(last=False)
                self._phrase_bytes -= _phrase_size(old)


class _Bound:
    """A cache bound to one confirmed version token."""

    def __init__(self, cache: ScopeCache, token: Hashable, began: int, pinned: int) -> None:
        self._cache = cache
        self._token = token
        self._began = began
        self._pinned = pinned

    def get(self, key: tuple) -> Any:
        return self._cache._get(self._token, key)

    def put(self, key: tuple, value: Any) -> None:
        self._cache._put(self._token, key, value)

    def phrase(self, form: str) -> PhraseRows | None:
        return self._cache._get_phrase(self._token, form)

    def put_phrase(self, form: str, rows: PhraseRows) -> None:
        self._cache._put_phrase(self._token, form, rows)

    def row_map(self, conn: sqlite3.Connection, pack_expr: str, whole: tuple[int, int]) -> ScopeRows:
        """The row map of the snapshot: the cached one, a repaired one, or a full build.

        ``whole`` is the row count and the token total of the FTS5 averages record. A
        repair that does not agree with it is not used.
        """
        known = self._cache._get_map(pack_expr)
        if known is not None and known.token == self._token:
            return known.rows
        with self._cache.build_lock:
            # Another search can have put the map of this snapshot during the wait.
            known = self._cache._get_map(pack_expr)
            if known is not None and known.token == self._token:
                return known.rows
            rows = _repaired(conn, known, self._token) if known is not None else None
            # Direct SQL can change the FTS table without a log entry.
            repaired = rows is not None and _drift(whole, rows) == known.drift
            if not repaired:
                rows = _all_rows(conn, pack_expr)
            self._cache._put_map(RowMap(pack_expr, self._token, rows, _drift(whole, rows), self._pinned),
                                 began=self._began, repaired=repaired)
            return rows


def open_word_list(conn: sqlite3.Connection) -> None:
    """Make the word list on a connection that only the searches use. It reads the index at each query.

    A connection can refuse a new table (``PRAGMA query_only``). The searches then look for each form alone.
    """
    try:
        conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS temp.{WORD_LIST} USING fts5vocab(main, '{FTS}', 'instance')")
    except sqlite3.Error as exc:
        logger.warning("no word list for the source search, so a question with particles is slower: %s", exc)


def has_word_list(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM temp.sqlite_master WHERE name = ?", (WORD_LIST,)).fetchone() is not None


def phrases(query: str) -> list[Word]:
    """Return the words of ``query``, in query order. A form of a word cannot hold a quote or an operator.

    Then come the names that are no word of their own: the sure ones (#1335) and the ones before an ending
    (#1379). In "KT4417급" and "250kg이면" the end is no particle, so the word has no reading that a document
    has. The word stays, because "MP3플레이어" and "A4면" can be the written word. "KT-4417급" gives the number (#1332).

    Last come the articles and annexes that are no word of their own (#1369): "제38조" for "제38조제1항" and the
    phrase "별표 13" for "별표 13의". They count apart from the written word. As one word with it, the article and
    each article that cites "제38조제1항" would have the same score. A number with only a particle after it
    ("별표13의") is that word already, so the word gets the number as its reading. Else a text with "별표13의"
    would count twice.
    """
    words = question_words(query or "")
    own = {name.lower() for word in words if (name := _own_name(word))}
    ended = {name.lower() for name in names_before_words(query or "").values()}
    one_word = sure_names(query or "") - split_names(query or "")
    added = [Word(name, (name,)) for name in sorted((one_word | ended) - own)]
    for each in index_words(query or ""):
        if any(each in (word.token, *word.stems) for word in words):
            continue
        joined = [i for i, (token, _stems) in enumerate(words) if token.startswith(each) and can_follow(each, token[len(each):])]
        for i in joined:
            words[i] = Word(words[i].token, (each,))
        if not joined:
            added.append(Word(each, () if " " in each else (each,)))
    return words + added


def _own_name(word: Word) -> str | None:
    """The identifier that ``word`` is, alone or with a particle."""
    return next(filter(is_name, (word.token, *word.stems)), None)


def idf(n_rows: int, n_hits: int) -> float:
    """FTS5 idf of a phrase that ``n_hits`` of ``n_rows`` rows match."""
    value = math.log((n_rows - n_hits + 0.5) / (n_hits + 0.5))
    return value if value > 0.0 else _IDF_FLOOR


class FrequencyInversionError(RuntimeError):
    """The lengths of the row map do not explain the FTS5 scores."""


def invert_frequency(score: Any, phrase_idf: float, k: Any) -> Any:
    """Return the phrase counts of rows from their one-phrase ``bm25()`` scores.

    ``score`` is ``-bm25(fts, 0.0, INVERT_WEIGHT)``. ``k`` is
    ``K1 * (1 - B + B * length / avgdl)`` with the whole-table average length.
    Both may be numpy arrays of the same shape; a scalar gives an ``int``.
    Every result must be a count of one or more; anything else raises, because
    it means the FTS5 formula is not the one this module assumes.
    """
    s = np.asarray(score, dtype=np.float64)
    denominator = phrase_idf * (K1 + 1.0) - s
    with np.errstate(all="ignore"):
        count = s * np.asarray(k, dtype=np.float64) / denominator / INVERT_WEIGHT
    nearest = np.rint(count)
    ok = (np.isfinite(count) & (denominator > 0.0) & (nearest >= 1.0)
          & (np.abs(count - nearest) <= _TOLERANCE))
    if not bool(np.all(ok)):
        raise FrequencyInversionError("source FTS frequency inversion failed")
    if nearest.ndim == 0:
        return int(nearest)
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


_REVISION_BYTES = REVISION_PREFIX.encode()

# A repair reads each changed row with some lookups by key. A full build reads every row in
# table order, which is much cheaper per row. Above this share of the rows, build.
REPAIR_SHARE = 160
REPAIR_FLOOR = 64


def _source_hash(sid: bytes | None) -> int:
    """The key that finds the map rows of a source. Two sources may share a key."""
    return hash(sid)


class _RowBuilder:
    """Collect FTS rows one by one. ``_all_rows`` and ``_repaired`` share its rules."""

    def __init__(self, packs: dict[Any, int], spaces: dict[bytes, int]) -> None:
        self.packs = packs
        self.spaces = spaces
        # Typed arrays keep the peak of a full build low: 37 bytes per row, no objects.
        self._columns = tuple(array(code) for code in "qdqbqi")
        self._append = tuple(column.append for column in self._columns)

    def owner(self, pack: Any, space: bytes | None) -> tuple[int, int]:
        """The numbers of the pack and the space of one source."""
        return (self.packs.setdefault(pack, len(self.packs)),
                -1 if space is None else self.spaces.setdefault(space, len(self.spaces)))

    def add(self, rowid: int, sid: bytes | None, owner: tuple[int, int] | None, sz: bytes | None) -> None:
        """Add one content row. ``owner`` is ``None`` when the row has no source."""
        if sz is None:
            if owner is None:
                return  # The averages record does not count this row either.
            raise RuntimeError("source FTS docsize row missing")
        # A full build runs this once per row. One call per column is faster than a loop.
        rowids, lengths, index, revision, source, space = self._append
        rowids(rowid)
        lengths(size_total(sz))
        index(-1 if owner is None else owner[0])
        revision(sid is not None and sid.startswith(_REVISION_BYTES))
        source(_source_hash(sid))
        space(-1 if owner is None else owner[1])

    def columns(self) -> tuple[np.ndarray, ...]:
        return tuple(np.array(column, dtype=dtype) for column, dtype in
                     zip(self._columns, (np.int64, np.float64, np.int64, bool, np.int64, np.int32), strict=True))


def _used_names(index: np.ndarray, names: dict[Any, int]) -> tuple[np.ndarray, tuple[Any, ...]]:
    """``index`` over only the names that a row has, so the names of past metadata do not
    pile up over many repairs."""
    used = np.zeros(len(names) + 1, dtype=bool)
    used[index] = True  # The index -1 (no name) marks the extra last slot.
    used[-1] = False
    number = np.where(used, np.cumsum(used) - 1, -1).astype(index.dtype)
    return number[index], tuple(name for name, keep in zip(names, used, strict=False) if keep)


def _row_map_rows(columns: tuple[np.ndarray, ...], packs: dict[Any, int], spaces: dict[bytes, int]) -> ScopeRows:
    """The row map of ``columns``."""
    rowids, lengths, index, revision, source, space = columns
    index, pack_names = _used_names(index, packs)
    space, space_names = _used_names(space, spaces)
    return ScopeRows(rowids, lengths, index, revision, source, space, pack_names, space_names, int(lengths.sum()))


def _drift(whole: tuple[int, int], rows: ScopeRows) -> tuple[int, int]:
    return whole[0] - len(rows.rowids), whole[1] - rows.tokens


def _space_sql() -> str:
    """SQL of the text space of a source as bytes, or NULL. Metadata that is not JSON has none (#415)."""
    return _key_bytes(SQLITE.json_get_safe("s.metadata", "space"))


def _all_rows(conn: sqlite3.Connection, pack_expr: str) -> ScopeRows:
    """The row map: every FTS row, with its length and the pack and the space of its source.

    A row has the pack of the source that the keyword search joins to it
    (``doc_sources.source_id = content.c0``): a duplicate FTS row counts once
    per row, and an orphan FTS row has pack index -1, so no pack set selects it.
    The orphan rows make the totals comparable with the FTS5 averages record.
    The join runs in Python on three plain scans, because a SQL join with one
    index lookup per row is slower at a large row count. The result serves every
    pack set of one snapshot.

    Source ids and pack ids come back as bytes (``_key_bytes``). SQLite
    compares text by bytes too, and a value that is not valid UTF-8, such as a
    pack id outside the scope, then cannot stop the search. A NULL source id
    matches nothing, as in the SQL join; see ``_key_bytes`` for other types.
    """
    built = _RowBuilder({}, {})
    owners: dict[tuple[Any, bytes | None], tuple[int, int]] = {}  # One tuple for all sources of a pair.
    source_owner = {}
    for sid, *pair in conn.execute(
            f"SELECT {_key_bytes('s.source_id')}, CAST(({pack_expr}) AS BLOB), {_space_sql()} FROM doc_sources s"):
        if sid is not None:
            key = tuple(pair)
            source_owner[sid] = owners.get(key) or owners.setdefault(key, built.owner(*key))
    sizes = dict(conn.execute(f"SELECT id, sz FROM {DOCSIZE}"))
    # The cursor closes on an error too, so no open statement keeps the snapshot.
    content = conn.execute(f"SELECT id, {_key_bytes('c0')} FROM {CONTENT} ORDER BY id")
    try:
        for rowid, sid in content:
            built.add(rowid, sid, source_owner.get(sid) if sid is not None else None,
                      sizes.get(rowid))
    finally:
        content.close()
    return _row_map_rows(built.columns(), built.packs, built.spaces)


def _touched_sql(pack_expr: str) -> str:
    """SQL of the FTS rows ``:ids`` and of the rows of the sources logged after ``:seq`` (#955).

    Every step is a lookup by key: ``CROSS JOIN`` keeps the log as the outer loop. The five
    values after the id decide the row as ``_all_rows`` does. ``held`` is 0 when the
    row is gone.
    """
    return (
        "WITH touched(id) AS (SELECT value FROM json_each(:ids) UNION "
        f"SELECT c.id FROM main.{_changes.TABLE} log CROSS JOIN {CONTENT} c ON c.c0 = log.source_id "
        "WHERE log.seq > :seq) "
        f"SELECT t.id, c.id IS NOT NULL AS held, {_key_bytes('c.c0')}, d.sz, "
        f"s.source_id IS NOT NULL, CAST(({pack_expr}) AS BLOB), {_space_sql()} "
        f"FROM touched t LEFT JOIN {CONTENT} c ON c.id = t.id "
        f"LEFT JOIN {DOCSIZE} d ON d.id = t.id "
        "LEFT JOIN doc_sources s ON s.source_id = c.c0 AND typeof(c.c0) = 'text'"
    )


def _repairable(conn: sqlite3.Connection, known: RowMap, now: Hashable) -> bool:
    """Whether a search at ``now`` repairs ``known``.

    False when the log cannot name every changed source, or when so many changed that a
    full build costs less.
    """
    return (isinstance(now, _changes.Position) and isinstance(known.token, _changes.Position)
            and now.seq - known.token.seq <= max(REPAIR_FLOOR, len(known.rows.rowids) // REPAIR_SHARE)
            and _changes.covers(conn, known.token, now))


def _repaired(conn: sqlite3.Connection, known: RowMap, now: Hashable) -> ScopeRows | None:
    """The row map of the snapshot at ``now``, made from ``known`` and the change log.

    ``None`` when ``known`` is not ``_repairable``. An entry can differ only when its source is in the log. So the
    old rows of a logged source (found by hash) and its present rows (found by source id)
    hold every difference. All of them are read again by rowid, so a shared hash costs a
    read and never a wrong entry. SQLite reads only those rows. The new arrays cost one
    copy of the map in memory.
    """
    if not _repairable(conn, known, now):
        return None
    old, seq = known.rows, known.token.seq
    logged = {_source_hash(sid) for sid, in conn.execute(
        f"SELECT {_key_bytes('source_id')} FROM main.{_changes.TABLE} WHERE seq > ?", (seq,))}
    was = np.isin(old.source, np.fromiter(logged, dtype=np.int64, count=len(logged)))
    built = _RowBuilder({pack: i for i, pack in enumerate(old.packs)},
                        {space: i for i, space in enumerate(old.spaces)})
    touched: list[int] = []
    for rowid, held, sid, sz, sourced, pack_id, space in conn.execute(
            _touched_sql(known.pack_expr),
            {"seq": seq, "ids": "[" + ",".join(map(str, old.rowids[was].tolist())) + "]"}).fetchall():
        touched.append(rowid)
        if held:
            built.add(rowid, sid, built.owner(pack_id, space) if sourced else None, sz)
    if not touched:
        return old
    keep = ~np.isin(old.rowids, np.asarray(touched, dtype=np.int64))
    columns = tuple(
        np.concatenate([column[keep], new]) for column, new in
        zip((old.rowids, old.lengths, old.pack_index, old.revision, old.source, old.space_index),
            built.columns(), strict=True))
    order = np.argsort(columns[0], kind="stable")
    return _row_map_rows(tuple(c[order] for c in columns), built.packs, built.spaces)


def _key_bytes(column: str) -> str:
    """SQL that reads a text join key as bytes, and any other value as NULL.

    Product writes bind source ids as text on both sides. Text equals text in
    SQLite when the bytes are equal, so the text rows join as in SQL. A
    non-text id (only a manual write makes one) matches nothing here.
    """
    return f"CASE WHEN typeof({column}) = 'text' THEN CAST({column} AS BLOB) END"


def _select(rows: ScopeRows, key: tuple[str, ...]) -> ScopeRows:
    """The rows of ``rows`` whose pack id is one of ``key``.

    ``rows.packs`` holds pack ids as bytes. The result names each requested
    pack by its ``key`` string and every other pack by ``None``.
    """
    wanted = {p.encode("utf-8", "surrogatepass"): p for p in key}
    names = tuple(wanted.get(p) if p is not None else None for p in rows.packs)
    chosen = np.asarray([i for i, p in enumerate(names) if p is not None], dtype=np.int64)
    mask = np.isin(rows.pack_index, chosen)
    lengths = rows.lengths[mask]
    return ScopeRows(rows.rowids[mask], lengths, rows.pack_index[mask], rows.revision[mask],
                     rows.source[:0], rows.space_index[mask], names, rows.spaces, int(lengths.sum()))


def _in_spaces(rows: ScopeRows, at: np.ndarray, spaces: tuple[str, ...]) -> np.ndarray:
    """The mask of the rows ``at`` whose metadata has one of ``spaces`` (#1307)."""
    wanted = {space.encode("utf-8", "surrogatepass") for space in spaces}
    return np.isin(rows.space_index[at], [i for i, name in enumerate(rows.spaces) if name in wanted])


def _revision_filter(conn: sqlite3.Connection, condition: str, rowids: np.ndarray) -> np.ndarray:
    """The mask of the revision rows ``rowids`` whose source meets the SQL ``condition``."""
    if not len(rowids):
        return np.zeros(0, dtype=bool)
    kept = np.fromiter((r[0] for r in conn.execute(
        f"SELECT c.id FROM {CONTENT} c JOIN doc_sources s ON s.source_id = c.c0 "
        f"WHERE c.id IN (SELECT value FROM json_each(:fts_rowids)) AND {condition}",
        {"fts_rowids": "[" + ",".join(str(int(r)) for r in rowids) + "]"},
    )), dtype=np.int64)
    return np.isin(rowids, kept)


def _locate(sorted_ids: np.ndarray, ids: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Positions of ``ids`` in ``sorted_ids`` and the mask of ids found there."""
    pos = np.searchsorted(sorted_ids, ids)
    inside = pos < len(sorted_ids)
    found = np.zeros(len(ids), dtype=bool)
    found[inside] = sorted_ids[pos[inside]] == ids[inside]
    return pos, found


@dataclass
class _CodeRows:
    """한 코드의 구문별 위치, 질문과 같은 꼴의 행, 확인하지 못해 뺀 행의 수."""

    rows: list[tuple[tuple[str, ...], np.ndarray]]
    own: np.ndarray
    unread: int = 0

    def words(self, own: bool = False) -> WordRows:
        """밑줄이 있는 한 낱말은 원문 색인에서 여러 낱말이다. 확인한 자리로만 센다."""
        parts = [self.own] if own else [where for _phrase, where in self.rows]
        joined = np.concatenate(parts) if parts else self.own[:0]
        rows, counts = np.unique(joined, return_counts=True)
        return rows, counts.astype(np.float64), len(rows)


class _Forms:
    """The FTS rows of the forms of the question's words, in one snapshot (#1063)."""

    def __init__(self, conn: sqlite3.Connection, in_scope: ScopeRows, n_whole: int, avgdl_whole: float,
                 cache: _Bound | None) -> None:
        self._conn, self._in_scope, self._cache = conn, in_scope, cache
        self._n_whole, self._avgdl_whole = n_whole, avgdl_whole
        self._found: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self._limit = max(COMMON_ROWS, math.ceil(COMMON_SHARE * len(in_scope.rowids)))
        # Only the read connection of the store has the word list. Without it every form is looked up.
        self._listed = has_word_list(conn)

    def _execute(self, sql: str, params: Any) -> sqlite3.Cursor:
        cursor = self._conn.cursor()
        cursor.row_factory = None  # Plain tuples. The row objects of the store cost more than the search itself.
        return cursor.execute(sql, params)

    def rows(self, form: str) -> tuple[np.ndarray, np.ndarray]:
        """The positions in ``in_scope`` of the rows with ``form``, and its count in each row."""
        if form in self._found:
            return self._found[form]
        ids, values = self._phrase(form)
        pos, hit = _locate(self._in_scope.rowids, ids)
        where = pos[hit]
        k = K1 * (1 - B + B * self._in_scope.lengths[where] / self._avgdl_whole)
        counts = invert_frequency(-values[hit], idf(self._n_whole, len(ids)), k) if len(where) else np.zeros(0)
        self._found[form] = (where, counts)
        return self._found[form]

    def _phrase(self, form: str) -> PhraseRows:
        """All the FTS rows with ``form`` and their ``bm25()`` values, in any pack."""
        rows = self._cache.phrase(form) if self._cache is not None else None
        if rows is None:
            matched = self._execute(
                f"SELECT rowid, bm25({FTS}, 0.0, :weight) FROM {FTS} WHERE {FTS} MATCH :match",
                {"weight": INVERT_WEIGHT, "match": f'"{form}"'},
            ).fetchall()
            rows = (np.fromiter((m[0] for m in matched), dtype=np.int64, count=len(matched)),
                    np.fromiter((m[1] for m in matched), dtype=np.float64, count=len(matched)))
            if self._cache is not None:
                self._cache.put_phrase(form, rows)
        return rows

    def _listed_rows(self, forms: list[str], have: np.ndarray, limit: int) -> list[np.ndarray] | None:
        """The rows in scope of each occurrence of ``forms`` in the word list.

        ``None`` when these rows and ``have`` are ``limit`` different rows or more. The read stops there.
        """
        cursor = self._execute(
            f"SELECT doc FROM temp.{WORD_LIST} WHERE term IN ({','.join('?' * len(forms))})",
            [form.lower() for form in forms])
        found: list[np.ndarray] = []
        most = len(have)
        size = limit - most + 1
        try:
            while batch := cursor.fetchmany(size):
                pos, hit = _locate(self._in_scope.rowids, np.fromiter((r[0] for r in batch), np.int64, len(batch)))
                found.append(pos[hit])
                most += len(found[-1])
                if most >= limit:  # Else the different rows cannot be that many.
                    have = np.unique(np.concatenate([have, *found]))
                    if len(have) >= limit:
                        return None
                size = min(size * 2, 10_000)  # Few of the rows are in scope.
            return found
        finally:
            cursor.close()  # An open statement would hold the snapshot.

    def _searched_rows(self, forms: list[str], have: np.ndarray, limit: int) -> list[np.ndarray] | None:
        """``_listed_rows`` with one search per form."""
        found = [np.repeat(where, counts.astype(np.int64)) for where, counts in map(self.rows, forms)]
        return None if len(np.unique(np.concatenate([have, *found]))) >= limit else found

    def word_rows(self, word: Word) -> WordRows:
        """The rows in scope with a form of ``word``, the count of its forms in each row, and the number of rows for its weight.

        The documents choose the reading: the longest stem with a form in scope that no shorter stem explains.
        A form that can also be a shorter stem with two particles ("서울에서만") shows nothing. It is a form of
        the word in both readings, so it counts. The rows outside the scope decide nothing.

        A common word gets only the rows with the written form or the name (#1062). It weighs less than a
        rare word, and its rows cost the most. Its weight is that of ``_limit`` rows or more, because the
        written form alone can be rare.
        """
        token, stems = word
        if stems and stems[-1].endswith("_"):
            token, stems = stems[-1], ()  # FTS5 drops the "_", so this phrase also matches each form ("__init__을").
        # FTS5 folds the case. ``str.lower`` is not the same for each letter ("İ").
        # Always search the written form: the inverted counts prove that the row map fits the index.
        written = list(dict.fromkeys((token, *stems[:1])))
        where, counts = self.rows(token)
        if len(written) > 1:
            where, counts = self._add_up([np.repeat(w, c.astype(np.int64)) for w, c in map(self.rows, written)])
        if not stems or len(where) >= self._limit:
            return where, counts, len(where)
        # FTS5 keeps a plain word as it is, so the word list holds the form itself. It splits another word ("my_code를").
        read = self._listed_rows if self._listed and _PLAIN_RE.fullmatch(token) else self._searched_rows
        none = np.zeros(0, dtype=np.int64)
        unclear: list[str] = []
        for i, reading in enumerate(readings(stems), 1):
            if i == len(stems) or (reading.shown and read(reading.shown, none, 1) is None):
                break
            unclear += reading.unclear
        others = read([form for form in dict.fromkeys((*reading.forms, *unclear)) if form not in written], where, self._limit)
        if others is None:
            return where, counts, max(self._limit, len(where))
        if not others:
            return where, counts, len(where)
        where, counts = self._add_up([np.repeat(where, counts.astype(np.int64)), *others])
        return where, counts, len(where)

    def known(self, words: set[str]) -> set[str]:
        """The ones of ``words`` that the index can have: all of them without the word list."""
        return known_words(self._execute, f"temp.{WORD_LIST}", words) if self._listed and words else words

    def code_rows(self, code: Code, phrases: list[tuple[str, ...]]) -> _CodeRows:
        """같은 꼴과 다른 꼴을 합쳐 한 코드의 행을 한 번만 읽는다. 한 낱말은 색인만으로 안다."""
        rows = [(phrase, np.repeat(where, counts.astype(np.int64)))
                for phrase, (where, counts) in ((phrase, self.rows(" ".join(phrase))) for phrase in phrases) if len(where)]
        joined = [(phrase, where) for phrase, where in rows if len(phrase) == 1]
        split = [where for phrase, where in rows if len(phrase) > 1]
        read = np.unique(np.concatenate(split)) if split else np.zeros(0, dtype=np.int64)
        if len(read) > MOST_RESPELLED and code.is_loose:
            return _CodeRows(joined, read[:0], len(read))
        if not 0 < len(read) <= MOST_RESPELLED:
            return _CodeRows(rows, read)
        ids = self._in_scope.rowids[read].tolist()
        texts = dict(self._execute(f"SELECT id, c1 FROM {CONTENT} WHERE id IN (SELECT value FROM json_each(?))",
                                   (json.dumps(ids),)))
        # 한 행 안의 'KT4417'이 'KT, 4417'까지 살리지 않게 맞은 자리마다 구문을 확인한다.
        allowed = {phrase for phrase, _where in rows if len(phrase) > 1}
        checked: dict[tuple[str, ...], list[int]] = defaultdict(list)
        own = []
        for pos, rowid in zip(read, ids):
            text = texts.get(rowid) or ""
            for match in code.mentions(text):
                tail = re.match(r"[가-힣]+", text[match.end():match.end() + 16])
                phrase = tuple(re.findall(r"[a-z0-9가-힣]+", match[0].lower() + (tail[0] if tail else "")))
                if phrase in allowed:
                    checked[phrase].append(pos)
                    if match[0].lower() == code.asked.lower():
                        own.append(pos)
        joined.extend((phrase, np.asarray(places, dtype=np.int64)) for phrase, places in checked.items())
        return _CodeRows(joined, np.unique(np.asarray(own, dtype=np.int64)))

    def with_code(self, word_rows: WordRows, word: str, others: list[tuple[tuple[str, ...], np.ndarray]]) -> WordRows:
        """``word_rows`` with the rows that write the code of ``word`` in another form. ``others`` is from ``code_rows``."""
        forms = {word, *word_forms(word)}  # A row with one of these has the word already.
        more = [rows for phrase, rows in others if forms.isdisjoint((*phrase, "_".join(phrase)))]
        if not more:
            return word_rows
        where, counts, n_rows = word_rows
        joined, sums = self._add_up([np.repeat(where, counts.astype(np.int64)), *more])
        return joined, sums, len(joined) if n_rows == len(where) else max(n_rows, len(joined))

    @staticmethod
    def _add_up(occurrences: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
        """The different rows of ``occurrences`` and how often each is there."""
        where, counts = np.unique(np.concatenate(occurrences), return_counts=True)
        return where, counts.astype(np.float64)


def load_row_map(conn: sqlite3.Connection, pack_expr: str, open_cache: Callable[[], _Bound | None]) -> bool:
    """Put the row map of this read transaction in the cache (#959). False when no cache can hold it."""
    # The order of ``rank``: the first read pins the snapshot, then the cache opens.
    whole = _whole_totals(conn, committed=True)
    cache = open_cache()
    if cache is None:
        return False
    cache.row_map(conn, pack_expr, whole)
    return True


def build_position(conn: sqlite3.Connection, pack_expr: str, cache: ScopeCache) -> _changes.Position | None:
    """The change log position of this read transaction when a search in it cannot repair the row map (#1253).

    ``None`` when the cache has the map, when the map is ``_repairable``, and in a database without
    the change log: there each commit makes the map invalid. It changes nothing in ``cache``.
    """
    now = _changes.position(conn)
    if now is None:
        return None
    known = cache._get_map(pack_expr)
    if known is not None and (known.token == now or _repairable(conn, known, now)):
        return None
    return now


def _holding(found: list[tuple[np.ndarray, int]]) -> tuple[np.ndarray, int]:
    """The rows of all of ``found`` and their number. A common word has only the rows of its written form, but its number tells."""
    rows = np.unique(np.concatenate([where for where, _n in found]))
    return rows, max(len(rows), *(n for _where, n in found))


def _either(first: WordRows, second: WordRows) -> WordRows:
    """The rows of one of two words that say the same. A row that both have keeps the larger count."""
    where, slot = np.unique(np.concatenate([first[0], second[0]]), return_inverse=True)
    counts = np.zeros(len(where))
    np.maximum.at(counts, slot, np.concatenate([first[1], second[1]]))
    return where, counts, max(len(where), first[2], second[2])


def rank(
    conn: sqlite3.Connection,
    query: str,
    scope: Scope,
    *,
    committed: bool,
    open_cache: Callable[[], _Bound | None] | None = None,
) -> Ranked:
    """Rank every in-scope row that matches ``query`` and meets the space condition.

    The order is score descending, then FTS rowid ascending: the order in
    which FTS5 returns rows of equal rank. ``committed`` is true when the
    caller opened the read transaction itself on a connection without other
    open statements, so the first read takes the latest snapshot and the
    connection holds no uncommitted write. ``open_cache`` returns a bound
    ``ScopeCache`` or ``None``; it runs after the first read, which pins the
    snapshot. It is used only when ``committed`` is true.
    """
    query = index_text(query)  # Every reading of the question below must see the words of the index (#1367).
    words = phrases(query)
    if not words:
        return _EMPTY
    names = {word: name.lower() for word in words if (name := _own_name(word)) and not is_ordinal(name)}
    # Only these can be absent (#1302). A row or a node can hold another added name (#1335) in a form that no search
    # counts for it: "MP3" in "MP3플레이어". The search counts each form of a name before an ending (#1379).
    ended = {token: name.lower() for token, name in names_before_endings(query).items()}
    own = {names[word] for word in question_words(query) if word in names}
    asked = frozenset(own.union(ended.values()))
    # The first read pins the snapshot; the cache opens only after it (#667 rule).
    n_whole, tokens_whole = _whole_totals(conn, committed=committed)
    cache = open_cache() if open_cache is not None and committed else None
    # The row map comes before the empty-table exit, so a missing docsize row
    # raises even when the docsize table is empty.
    in_scope: ScopeRows | None = cache.get(("rows", scope.key)) if cache is not None else None
    if in_scope is None:
        in_scope = _select(
            _all_rows(conn, scope.pack_expr) if cache is None
            else cache.row_map(conn, scope.pack_expr, (n_whole, tokens_whole)), scope.key)
        if cache is not None:
            cache.put(("rows", scope.key), in_scope)
    n_scope = len(in_scope.rowids)
    if n_whole <= 0 or tokens_whole <= 0 or n_scope <= 0 or in_scope.tokens <= 0:
        return replace(_EMPTY, absent_names=asked)

    avgdl_whole = float(tokens_whole) / float(n_whole)
    forms = _Forms(conn, in_scope, n_whole, avgdl_whole, cache)
    rows_of = {word: forms.word_rows(word) for word in dict.fromkeys(words)}
    as_asked = dict(rows_of)  # without the other forms of a code
    said: dict[str, list[tuple[np.ndarray, int]]] = {}  # the rows of each name, for all its forms in the question
    own_said: dict[str, list[tuple[np.ndarray, int]]] = {}  # the same for ``as_asked``
    # Each form of a code, where a particle or an ending can follow. ``word_rows`` has no "4417입니다" for a number.
    written_codes = []
    for code in codes(query):
        spellings = list(code.source_forms)
        if len(code.source_words) > 1:
            spellings.append(code.source_words)
        written_codes.append((code, [(*before, end) for *before, last in spellings for end in code_ends(last)]))
    known = forms.known({word for _code, variants in written_codes for phrase in variants for word in phrase})
    for code, variants in written_codes:
        matches = forms.code_rows(code, [phrase for phrase in variants if known.issuperset(phrase)])
        for word in rows_of:
            own_word = (word.stems or (word.token,))[-1].lower()
            if code.node_words == (own_word,) and "_" in own_word:
                # unicode61은 밑줄과 쉼표를 구별하지 않는다. word_rows의 구문 결과를 그대로 두면 안 된다.
                rows_of[word] = matches.words()
                as_asked[word] = matches.words(own=True)
            elif own_word in {*code.source_words, *code.node_words}:
                rows_of[word] = forms.with_code(rows_of[word], own_word, matches.rows)
        if code.sure:
            found = [rows for _phrase, rows in matches.rows]
            holding = np.unique(np.concatenate(found)) if found else np.zeros(0, dtype=np.int64)
            said[code.name] = [(holding, len(holding) + matches.unread)]
            own_said[code.name] = [(matches.own, len(matches.own) + matches.unread)]
    sure = sure_names(query)
    less: set[Word] = set()
    before = {token: name.lower() for token, name in names_before_words(query).items()}
    for word in words:
        if (name := before.get(word.token)) and rows_of[word][2]:
            for other in (other for other in names if names[other] == name):
                if word.token in ended:  # A row with "KT4417용" has the name KT4417 too (#1379).
                    rows_of[other] = _either(rows_of[other], rows_of[word])
                    as_asked[other] = _either(as_asked[other], as_asked[word])
                # A row shows that "PB라면" is a word here. So a row with only "PB" says less than one with the word.
                if name not in own | sure:
                    less.add(other)
    grouped = [(*rows_of[word], OTHER_WEIGHT if word in less else 1.0) for word in words]
    # A common word has only the rows of its written form, so the number of rows tells about the name (#1302).
    absent = asked - {name for word, name in names.items() if rows_of[word][2]}
    candidates = np.unique(np.concatenate([where for where, *_ in grouped]))
    # The row map holds the space and the revision flag, so only the acceptance of a revision
    # needs SQL (#842, #1307).
    kept = np.ones(len(candidates), dtype=bool) if scope.spaces is None else _in_spaces(
        in_scope, candidates, scope.spaces)
    if scope.exclude_revisions:
        kept &= ~in_scope.revision[candidates]
    elif scope.revision_cond is not None:
        revisions = in_scope.revision[candidates]
        kept[revisions] = _revision_filter(conn, scope.revision_cond, in_scope.rowids[candidates[revisions]])
    candidates = candidates[kept]
    for word, name in names.items():
        where, _counts, n_rows = rows_of[word]
        said.setdefault(name, []).append((where, n_rows))
        own_said.setdefault(name, []).append((as_asked[word][0], as_asked[word][2]))
    holders = {name: _holding(found) for name, found in said.items()}
    if written_codes:  # A name that is rare in the form of the question stays rare, but only for the rows with it.
        holders |= {name: own for name, (_rows, n) in holders.items() if n > RARE_NAME_DOCS and 0 < (own := _holding(own_said[name]))[1] <= RARE_NAME_DOCS}
    common = frozenset(name for name in sure if holders[name][1] > RARE_NAME_DOCS)
    if not len(candidates):
        return replace(_EMPTY, absent_names=absent, common_names=common)

    avgdl_scope = float(in_scope.tokens) / float(n_scope)
    norm = 1 - B + B * in_scope.lengths[candidates] / avgdl_scope
    scores = np.zeros(len(candidates))
    for where, counts, n_rows, weight in grouped:
        freq = np.zeros(len(candidates))
        slot, present = _locate(candidates, where)
        freq[slot[present]] = counts[present]
        # FTS5 operation order: score += idf * ((f * (k1 + 1)) / (f + k1 * norm)).
        scores = scores + weight * idf(n_scope, n_rows) * ((freq * (K1 + 1.0)) / (freq + K1 * norm))
    holds = {name: np.isin(candidates, rows) for name, (rows, n) in holders.items() if 0 < n <= RARE_NAME_DOCS}
    rare = np.any([*holds.values()], axis=0) if holds else np.zeros(len(candidates), dtype=bool)
    rowids = in_scope.rowids[candidates]
    order = np.lexsort((rowids, -scores))
    return Ranked(rowids[order], scores[order], in_scope.pack_index[candidates][order],
                  in_scope.packs, rare[order], absent,
                  {name: rows[order] for name, rows in holds.items() if name in sure}, common)
