"""
sqlite-vec vector store adapter (SQLite-unified backend).

Keeps the vector index in the same SQLite WAL discipline as the graph/doc/sql
stores. See ``docs/vector-backends.md`` sections 2 and 4 for the design.

EMBEDDING:
    sqlite-vec is a *vector store backend*, not an embedding backend. It stores
    raw vectors, so the app computes the embedding (KURE via
    ResilientEmbeddingFunction) and INSERTs the vector. Selection of the store
    is via ``VECTOR_BACKEND``.

CONTRACT PARITY (PgVectorStore, pg_vector_store.py):
    Same public methods/signatures/returns/guards. ``query`` returns dicts with
    keys ``id/document/metadata/distance`` where ``distance`` is cosine distance
    (1 - cos), so the caller's ``score = 1 - distance`` is preserved.

CONCURRENCY (LocalSQLDocStore pattern, local_sql_doc_store.py):
    Each thread gets its own sqlite3 connection (threading.local); a
    threading.Lock serialises writers so only one per-thread connection writes
    the WAL at a time. Reads take no lock and run concurrently under WAL. Every
    connection loads the sqlite-vec extension.

VEC0 NOTES (verified against sqlite-vec 0.1.9):
    - TEXT PRIMARY KEY, ``pack_id partition key`` (equality pre-filter), and
      ``distance_metric=cosine`` are all supported; cosine distance == 1 - cos.
    - vec0 virtual tables do NOT support ``INSERT OR REPLACE`` / ``ON CONFLICT``
      → upsert is implemented as DELETE-then-INSERT.
    - KNN requires an explicit ``k`` constraint:
      ``WHERE embedding MATCH ? AND k = ? [AND pack_id = ?] ORDER BY distance``.
    - metadata columns are limited (16 cols, 6 operators, no IN). We therefore
      store the full metadata dict as an auxiliary JSON column and replicate
      the ``where`` semantics ($in/$and/space) with a Python post-filter.
      The post-filter reads an absent or None ``pack_id`` as the empty owner.
      Only single ``pack_id`` equality goes down to the partition key.

BINARY 2-STAGE ANN (VECTOR_ANN=binary, docs/vector-backends.md section 4.1):
    Global (no filter) brute-force KNN over 179k×1024d floats is
    CPU/memory-bandwidth bound (~868ms p95). With ``ann="binary"`` the store
    answers GLOBAL (no ``where``) queries in two stages over an in-process
    cache (see WHY IN-PROCESS below):
      1. coarse : sign-bit hamming (numpy XOR+bitwise_count over a 23MB RAM
         bit matrix) → C candidates (ann_coarse_k, default 512)
      2. rerank : int8-dequantized cosine over the C candidates (RAM), then the
         top ~3n are refined with EXACT float cosine (``vec_distance_cosine``
         point queries) — returned distances are exact, contract preserved.
    A pack filter of at most ``_PACK_KNN_MAX`` packs stays on the exact
    per-pack float path (the partition key makes it fast) unless its packs
    have many rows: the rerank and the refine step then take every matching
    row (#1473, ``_knn_of_large_packs``). A larger pack
    scope (issue #147 §3.4(c)) takes the same two stages, but its candidates
    are the rows of the scope that match the whole filter, at least
    ``max(C, 4096)`` of them when that many exist (#705, ``_scoped_candidates``).
    A filter without a pushable pack clause stays on the exact path.

    WHY IN-PROCESS (measured on 0.1.9, 179k×1024d):
    vec0's own KNN/point machinery cannot meet the ≤100ms gate — its bit-KNN
    MATCH scan costs ~336ms (per-row vtab overhead, not popcount), and ANY
    per-row point access cost ~0.76ms (that file had no ``auto_vacuum``, so
    each read followed the page chain of a 4MB vector chunk, #1231), so a
    vec0-native coarse+rerank landed at ~730ms. The in-process cache (bit
    matrix + int8 matrix ≈ 207MB RAM at 179k×1024d) brings the 2-stage query to tens of ms. The cache is built lazily (~3s at the size
    above, more at a larger corpus — direct shadow-chunk reads; a vtab full
    scan would be ~97s). A full build leaves its quantized rows in a file next
    to the DB. The next process maps that file instead of reading the float
    vectors again, and processes share its pages (#956,
    docs/issue-956-ann-cold-start.md). The cache is kept fresh via explicit invalidation after this
    store's commits and a check of every use (PRAGMA data_version and the
    connection's total_changes, then the stamp ``(max(rowid), count(*))`` of
    ``{table}_rowids``; see ``_ann_cache_fresh``). On a detected change the
    last installed cache is updated with the changed rows only, and the result
    equals a full build field by field (#820, ``_update_ann_cache``). When a
    premise of the update fails, the cache is built again in full.

    Preflight facts (verified on sqlite-vec 0.1.9):
    - float + bit vector columns CAN coexist in one vec0 table; the bit column
      must be declared WITHOUT ``distance_metric`` (hamming is implied; an
      explicit ``distance_metric=hamming`` fails to parse).
    - bit BLOBs must be bound through ``vec_bit(?)`` — a raw packed-bytes bind
      whose length is divisible by 4 is misread as a float32 vector.
    - ``numpy.packbits(vec > 0, bitorder="little")`` is byte-identical to
      sqlite-vec's own ``vec_quantize_binary(float_blob)`` (cross-checked on
      signed vectors — note ``> 0`` and LSB-first, see :func:`_sign_bits`).
    - once the table has ``embedding_bit``, vec0 REQUIRES a value for it on
      every INSERT (no NULL allowed). Write-path gating is therefore driven by
      the ACTUAL schema (PRAGMA table_info), not by the config flag — a DB that
      was never migrated keeps the original 5-column INSERT byte-for-byte.
    - the stored bit column is the durable docs/vector-backends.md §4.1 representation (kept in
      lock-step with the floats on every write); the query path derives its RAM
      bit matrix from the floats directly, which is guaranteed identical.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import math
import os
import re
import sqlite3
import stat
import struct
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from opencrab.grammar.manifest import SPACES
from opencrab.locking import StoreBootstrapLockTimeoutError
from opencrab.observability.db_errors import safe_error_text
from opencrab.observability.error_origin import with_log_reason
from opencrab.stores import _prepared_embeddings
from opencrab.stores._ann_rows import (
    AnnBuffer,
    AnnFileError,
    AnnFileWriter,
    AnnLineage,
    ann_file_lineage,
    discard_ann_file,
    open_ann_file,
    remove_stale_tmp,
)
from opencrab.stores._graph_common import IDENT_RE as _IDENT_RE
from opencrab.stores._json import dump_props
from opencrab.stores._sql_dialect import SQLITE
from opencrab.stores._sqlite_base import _SqliteConnMixin
from opencrab.stores._vector_base import (
    WhereTerm,
    default_metadatas,
    embed_and_validate,
    generate_add_ids,
    generate_upsert_ids,
    reject_batch_pack_conflicts,
    reject_foreign_slot_writes,
    sanitize_metadata,
    slot_owner,
    slot_owner_changed,
    validate_import_records,
    validate_lengths,
    validate_vector_values,
    where_terms,
)

logger = logging.getLogger(__name__)


class VectorTableMismatchError(RuntimeError):
    """설정의 컬렉션 이름이나 차원이 DB의 vec0 표와 다르다(#671 B7, #693).

    ``guard_existing_table=True``인 생성(저장소 팩토리)에서만 난다. 표를 새로 만들지 않고 거부한다. ``shared``가
    참이면 단일 파일이고, 고칠 방법의 안내가 다르다.
    ``reason``은 ``name``(같은 이름이 없고 다른 vec0 표만 있음), ``kind``(같은 이름이 vec0 표가 아님),
    ``unreadable``(같은 이름의 vec0 표에서 차원을 읽지 못함), ``dim``(차원이 다름) 중 하나다.
    ``found``는 DB의 vec0 표 이름과 차원(읽지 못하면 ``None``) 쌍의 목록이다.
    """

    def __init__(
        self,
        reason: str,
        table: str,
        expected_dim: int,
        found: list[tuple[str, int | None]],
        *,
        shared: bool = True,
    ) -> None:
        self.reason = reason
        self.table = table
        self.expected_dim = expected_dim
        self.found = list(found)
        listing = ", ".join(f"{name}(차원 {dim})" for name, dim in self.found) or "없음"
        fresh = "" if reason == "dim" else (
            " 아직 쓴 것이 없는 새 설치이면 single.db, billing.db, "
            "ledger.json, manifest.json, marker.json, single.db.lifetime.lock을 치우고 'opencrab init'을 다시 실행해도 된다."
        )
        advice = f"설정을 DB에 맞추거나 DB를 설정에 맞게 다시 게시한다.{fresh}" if shared else (
            "설정을 DB에 맞춘다. 다른 컬렉션을 새로 만들려면 VECTOR_DB_FILE로 다른 파일을 고른다."
        )
        super().__init__(
            f"벡터 표가 설정과 다르다(사유 {reason}): 설정 VECTOR_COLLECTION={table!r}, "
            f"EMBED_DIM={expected_dim}, DB의 vec0 표 {listing}. 표를 새로 만들지 않았다. "
            f"{advice}"
        )


# SQLite keeps the declaration as it was written, so the module name can have quotes.
_VEC0_USING = r"""\bUSING\s*["'`\[]?vec0["'`\]]?\s*\("""


def _is_vec0(sql: str | None) -> bool:
    """sqlite_master의 sql 문장이 vec0 가상 표 정의인지 판정한다. sql이 없는 행(자동 인덱스 등)은 아니다."""
    if not sql:
        return False
    pattern = r"^\s*CREATE\s+VIRTUAL\s+TABLE\b.*?" + _VEC0_USING
    return re.match(pattern, sql, re.IGNORECASE | re.DOTALL) is not None


def _vec0_columns(conn: Any, table: str) -> list[str]:
    """The column declarations of a ``vec0`` table, or an empty list for another table."""
    row = conn.execute(
        # SQLite identifiers ignore ASCII case, and the store accepts a table name that
        # differs from the created one only in case.
        "SELECT sql FROM main.sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
        (table,),
    ).fetchone()
    match = re.search(_VEC0_USING + r"(.*)\)\s*$", (row[0] if row else "") or "",
                      re.IGNORECASE | re.DOTALL)
    return [column.strip() for column in match.group(1).split(",")] if match else []


def _vec0_layout(conn: Any, table: str) -> tuple[str, str] | None:
    """Locate the shadow-table columns of the ``pack_id`` partition key and the
    ``metadata`` auxiliary column, as ``(chunks column, auxiliary column)``.

    vec0 names partition columns ``partitionNN`` in ``{table}_chunks`` and
    auxiliary columns ``valueNN`` in ``{table}_auxiliary``, numbered in
    declaration order (verified on 0.1.9). Returns None when the declaration
    or the shadow tables do not match; the cache is then built without pack
    values and scoped queries take the exact path (#705).

    vec0 reads a column as a partition key only when the two words follow the type at once. A
    comment or another word before them leaves a normal column (#989).
    """
    partition = auxiliary = None
    n_partition = n_auxiliary = 0
    for column in _vec0_columns(conn, table):
        if column.startswith("+"):
            if column[1:].split()[0:1] == ["metadata"]:
                auxiliary = f"value{n_auxiliary:02d}"
            n_auxiliary += 1
        elif re.match(r"\w+\s+\w+\s+partition\s+key\b", column, re.IGNORECASE):
            if column.split()[0:1] == ["pack_id"]:
                partition = f"partition{n_partition:02d}"
            n_partition += 1
    if partition is None or auxiliary is None:
        return None
    chunk_cols = {r[1] for r in conn.execute(f'PRAGMA main.table_info("{table}_chunks")')}
    aux_cols = {r[1] for r in conn.execute(f'PRAGMA main.table_info("{table}_auxiliary")')}
    if not {partition, "chunk_id"} <= chunk_cols or auxiliary not in aux_cols:
        return None
    return partition, auxiliary


def vec0_auxiliary(conn: Any, table: str, name: str) -> str | None:
    """The column of ``{table}_auxiliary`` that holds the auxiliary column ``name``, or None."""
    names = [column[1:].split()[0] for column in _vec0_columns(conn, table) if column.startswith("+")]
    return f"value{names.index(name):02d}" if name in names else None


# The columns that this store and scripts/migrate_add_binary_quantization.py declare.
_PRODUCT_COLUMNS = re.compile(
    r"node_id text primary key,pack_id text partition key,embedding float\[\d+\] distance_metric=cosine,"
    r"(embedding_bit bit\[\d+\],)?\+document text,\+metadata text",
    re.IGNORECASE,
)


def _product_declaration(conn: Any, table: str) -> str:
    """The column declarations of ``table`` when the product made them, else an empty string."""
    declared = ",".join(" ".join(column.split()) for column in _vec0_columns(conn, table))
    return declared if _PRODUCT_COLUMNS.fullmatch(declared) else ""


def _pack_rows_in_shadow(conn: Any, table: str) -> str | None:
    """``FROM ... WHERE`` that selects the rows of one pack from the shadow tables of a ``vec0`` table (#989).

    ``vec0`` ignores a ``pack_id`` condition outside a KNN: SQLite then reads the partition value
    of every row. The row table has the id and the chunk of each row, and a chunk has one partition
    value. One statement reads both, so the answer comes from one commit state.

    The columns are ``node_id``, ``chunk_id`` and ``chunk_offset``, and the one parameter is the
    pack id. Returns None for a declaration that the product does not make: the row table holds the
    primary key, which must be ``node_id``, and another partition column must not take its place.

    A row without its chunk is damage. vec0 raises an error for it, so None sends the caller to
    the virtual table: a fork must stop there and not copy a part of the pack.
    """
    layout = _vec0_layout(conn, table) if _product_declaration(conn, table) else None
    if layout is None:
        return None
    name = table.replace('"', '""')
    columns = {r[1] for r in conn.execute(f'PRAGMA main.table_info("{name}_rowids")')}
    if not {"id", "chunk_id", "chunk_offset"} <= columns:
        return None
    if conn.execute(f'SELECT 1 FROM main."{name}_rowids" r WHERE NOT EXISTS'  # noqa: S608
                    f' (SELECT 1 FROM main."{name}_chunks" c WHERE c.chunk_id = r.chunk_id) LIMIT 1').fetchone():
        return None
    return (f'FROM (SELECT id AS node_id, chunk_id, chunk_offset FROM main."{name}_rowids")'  # noqa: S608
            f' WHERE chunk_id IN (SELECT c.chunk_id FROM main."{name}_chunks" c WHERE c.{layout[0]} = ?)')


def pack_rows_from(conn: Any, table: str) -> str:
    """``FROM ... WHERE`` for the count or the ``node_id`` list of one pack's vectors.

    The one parameter is the pack id. A table that the product did not declare is read directly.
    """
    return _pack_rows_in_shadow(conn, table) or f"FROM {table} WHERE pack_id = ?"


def _declared_dim(sql: str | None) -> int | None:
    """vec0 표 정의에서 ``embedding float[N]``의 N을 읽는다. 읽지 못하면 None이다."""
    match = re.search(r"\bembedding\s+float\s*\[\s*(\d+)\s*\]", sql or "", re.IGNORECASE)
    return int(match.group(1)) if match else None


# vec0 hard-caps the KNN `k` parameter at 4096 (0.1.9). Any query MUST clamp
# fetch_k to this or it raises OperationalError. Pack constraints are pushed
# down to the partition key; residual constraints (e.g. `space`) are a
# post-filter over at most this many rows per KNN call. When that cut can drop a
# match, the exact path answers with `_knn_matching` instead (#739).
_VEC0_K_MAX = 4096

# Attempts of a filtered exact query on a five-file connection outside a transaction to
# read its KNN rows and fallback in one commit state (#739, `_exact_filtered`). A change of
# `PRAGMA data_version` between two reads (a commit or a checkpoint of another connection)
# starts the next attempt.
_EXACT_STATE_ATTEMPTS = 3

# Threshold (issue #147 §3.4(c)) separating "cheap exact per-pack KNN" from
# "single unpartitioned KNN + Python pack post-filter" (the binary ANN candidate
# stage when it is on, else the exact path with the #739 fallback). `query()`'s per-pack partitioned path below (one vec0 KNN
# call per pack in `pack_values`, each ~8ms per this module's own preflight
# measurement — see the module docstring's "WHY IN-PROCESS") stays exact and
# keeps this store's existing performance/recall for a scope at or under this
# size. Above it, a readable-pack scope this large (issue #147: every
# non-private pack in the whole deployment, plus the caller's own — NOT a
# small hand-typed filter, unbounded by anything the caller controls) would
# issue that many serial vec0 KNN calls on every single query; see `query()`'s
# large-scope fallback for the alternative this threshold switches to.
#
# INITIAL VALUE, NOT YET RE-MEASURED ON A LIVE DEPLOYMENT'S CORPUS -- issue
# #147 design v6 flags this explicitly ("구현 시 실측으로 확정", "confirm by
# measurement at implementation time"). 32 packs × ~8ms/pack ≈ 256ms is the
# rough worst case this keeps on the exact per-pack path; this module has no
# live corpus available at authoring time to benchmark the actual crossover
# against the large-scope fallback's cost, so 32 is a conservative starting
# point, not a measured one. Revisit with a real p95 once available (see
# tests/test_stores.py's vector-latency case referenced in the issue #147
# design doc, §6.2 "벡터 지연").
_PACK_KNN_MAX = 32


def _decode_metadata(raw: Any) -> tuple[dict[str, Any], bool]:
    """Check only the object shape during scans. The writer validates nested values."""
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        decoded = None
    if isinstance(decoded, dict):
        return decoded, False
    return {}, True


def _metadata_fields(raw: Any) -> dict[str, Any]:
    meta, corrupted = _decode_metadata(raw)
    if corrupted:
        return {"metadata": meta, "property_decode_error": True}
    return {"metadata": meta}


_query_corrupt_ids: ContextVar[set[str] | None] = ContextVar("query_corrupt_ids", default=None)


def _warn_corrupt_metadata(count: int) -> None:
    if count:
        logger.warning("cannot read vector metadata: code=vector_metadata_corrupt rows=%d", count)


@contextlib.contextmanager
def _collect_corrupt_metadata() -> Iterator[None]:
    """Count each row once across packs, ANN blocks and exact retries of one query."""
    ids: set[str] = set()
    token = _query_corrupt_ids.set(ids)
    try:
        yield
    finally:
        _query_corrupt_ids.reset(token)
    _warn_corrupt_metadata(len(ids))


def _report_corrupt_ids(ids: Iterable[str]) -> None:
    seen = _query_corrupt_ids.get()
    if seen is None:
        _warn_corrupt_metadata(sum(1 for _ in ids))
    else:
        seen.update(ids)


def _report_corrupt_hits(hits: list[dict[str, Any]]) -> None:
    _report_corrupt_ids(hit["id"] for hit in hits if hit.get("property_decode_error"))


def _sign_bits(vec: list[float]) -> bytes:
    """Pack the sign bits of a float vector into bytes (binary quantization).

    ``bit = 1 where component > 0``, packed LSB-first within each byte —
    byte-identical to sqlite-vec's own ``vec_quantize_binary(float_blob)``
    (cross-checked against SQL output on signed vectors; note it is ``> 0``,
    not ``>= 0``, and little bit-order, not numpy's default MSB-first).
    App-side derivation (store writes/queries) and SQL-side backfill
    (migration script) therefore produce the same BLOB. No re-embedding: this
    is a pure sign-bit projection of the stored float vector. dim must be
    divisible by 8 (KURE 1024 is).
    """
    import numpy as np

    arr = np.asarray(vec, dtype=np.float32)
    return np.packbits((arr > 0).astype(np.uint8), bitorder="little").tobytes()


# The space of each row of the ANN cache, in one byte (#1307). The metadata has the space, so without
# it each row must be read. ``_SPACE_READ`` marks a row that a query must read: its space is not one of
# the grammar (or it has none, or the metadata is not JSON), or it is a revision row. A row that nobody
# read yet has ``_SPACE_UNKNOWN``.
_SPACE_UNKNOWN, _SPACE_READ = 0, 255
_SPACE_CODES = {space: code for code, space in enumerate(SPACES, 1)}

# The most rows whose ids go into the KNN of a query with few packs (#1307). Up to here that KNN is
# faster than the KNN of ``_VEC0_K_MAX`` rows that finds matches of a common space.
_SPACE_IDS_MAX = 20_000

# ``_knn_of_large_packs`` answers a query with few packs when the packs have more than this many rows for
# each row of ``_refine_pool`` (#1473, #1482, #1504): the exact KNN then takes longer (docs/vector-backends.md).
# In a file without ``auto_vacuum`` the read of one row can read its whole chunk (see ``_chunk_points``).
_KNN_ROWS_PER_READ = 25
_KNN_ROWS_PER_READ_OLD_FILE = 1024

# Ten standard deviations of the error of an int8 row times a unit query, in int8 steps (#1473, #1482).
# The rounding of one value has a standard deviation of 1/sqrt(12). This width is not a guarantee.
_INT8_ERROR = 2.9

_ANN_SERIALS = itertools.count(1)

# Upper bound on the rows of one metadata block in the scoped candidate walk (#705 A4). It
# bounds the memory of one block read; the walk itself stops at the candidate budget.
_ANN_BLOCK_MAX = 65536


# Candidate rows scored in one step of the int8 rerank (#740). The step bounds the float arrays:
# about 13 MB at 1024 dimensions. The scores and the selection keep a few bytes per candidate.
_ANN_RERANK_ROWS = 1024

# Rows copied in one step when live rows move to a new buffer (#956).
_ANN_COPY_ROWS = 8192

# A new ANN row file is due when the rows missing from the last one lie in more than this share of
# the vector chunks, and in at least this many chunks (#956). The next start reads those chunks.
_ANN_STALE_SHARE = 16
_ANN_STALE_MIN = 16

# Below twice this many slots, dead slots do not matter (#956).
_ANN_SPARE_FLOOR = 256


class _AnnCache:
    """In-process 2-stage ANN cache (docs/vector-backends.md §4.1).

    One cache row per vector, in ``{table}_rowids`` rowid order: the node id, the rowid, and the
    partition (``pack_id``) value as an index into ``pack_names``. ``packs`` is None when the build
    could not locate the partition column; scoped queries then take the exact path (#705).

    The sign bits (coarse), the int8 values and their scale (rerank) of a row lie in a slot of
    ``buffer`` (``_ann_rows.AnnBuffer``), and ``slots`` maps a cache row to its slot (#956). ``bits``,
    ``q8`` and ``scale`` are views of the slots in use when the cache was made, so index them with
    ``slots[row]``. A deletion only drops the slot numbers of the row.

    ``stamp`` is ``(max(rowid), row count)`` of ``{table}_rowids`` when the cache was built
    (#706). ``serial`` is unique within the process. ``meta_column`` names the
    ``{table}_auxiliary`` column that holds the metadata JSON, or is None. An empty cache has no
    buffer. ``unsaved`` holds the ids of the vector chunks whose rows the row file may lack.

    ``spaces`` has the space code of each row (#1307, ``_SPACE_CODES``). No build reads it, so a
    new row has ``_SPACE_UNKNOWN`` until ``_fill_ann_spaces`` reads it. That function writes the
    codes in place. It is not in the row file: a later write can change the metadata of a rowid,
    and nothing in the file would show that.
    """

    __slots__ = (
        "ids", "bits", "q8", "scale", "rowids", "packs", "pack_names", "meta_column",
        "stamp", "serial", "buffer", "slots", "unsaved", "spaces",
    )

    def __init__(
        self, ids, *, rowids=None, packs=None, pack_names=None, meta_column=None, stamp=(None, 0),
        buffer=None, slots=None, unsaved=frozenset(), spaces=None,
    ) -> None:
        import numpy as np

        self.ids = ids
        self.spaces = np.zeros(len(ids), dtype=np.uint8) if spaces is None else spaces
        self.bits, self.q8, self.scale = buffer.views() if buffer is not None else (None, None, None)
        self.rowids = rowids
        self.packs = packs
        self.pack_names = pack_names
        self.meta_column = meta_column
        self.stamp = stamp
        self.serial = next(_ANN_SERIALS)
        self.buffer = buffer
        self.slots = slots
        self.unsaved = unsaved


class _SpaceFilter(NamedTuple):
    """A filter that reads only the pack and the space of a row (#1307, ``_space_filter``), or, when
    ``codes`` is None, the pack alone (#1473)."""

    pack: Callable[[dict[str, Any]], bool] | None  # the pack condition alone
    codes: tuple[int, ...] | None  # ``_SPACE_READ`` and the codes of the wanted spaces


@dataclass
class _SpaceRows:
    """The rows of some packs that can pass a ``_SpaceFilter``, as indices into ``cache``, for one query.

    ``state`` is ``PRAGMA data_version`` from before the rows were found, or None in a transaction.
    ``size`` is the number of all rows of the packs: the exact KNN reads the vector of each.
    ``judged`` says that every row of ``by_pack`` passes the predicate (``_judge``)."""

    cache: _AnnCache
    by_pack: dict[str, Any]
    state: int | None
    size: int
    judged: bool = False


class SqliteVecStore(_SqliteConnMixin):
    """sqlite-vec (vec0) adapter with the public interface of PgVectorStore."""

    # The table is empty and has another dimension. The first vector decides (#1494, `_take_dimension`).
    _dim_open = False
    # `create=False` found no vec0 table (#1455). `get_by_id` then answers that there is no such row.
    table_missing = False
    # Rows below which no ANN row file is written (#956): a full build of so few rows is fast.
    _ANN_FILE_MIN_ROWS = 4096

    def __init__(
        self,
        db_path: str,
        embedding_function: Callable[[list[str]], list[list[float]]],
        dim: int,
        collection_name: str = "vectors_kure",
        ann: str = "",
        ann_coarse_k: int = 512,
        *,
        shared: Any = None,
        guard_existing_table: bool = False,
        create: bool = True,
    ) -> None:
        """
        Parameters
        ----------
        db_path:
            Path to the SQLite file holding the vec0 table (e.g.
            ``<LOCAL_DATA_DIR>/vectors.db``). Kept separate from doc_store.db so
            the vector store stays independently swappable.
        embedding_function:
            App-side embedding callable ``(list[str]) -> list[list[float]]``
            (ResilientEmbeddingFunction / KURE). REQUIRED — sqlite-vec
            has no internal embedding function.
        dim:
            Vector dimension (KURE = 1024). The vec0 table is declared
            ``float[dim]``; writes with a mismatched length are rejected.
        collection_name:
            vec0 table name.
        ann:
            ``""`` (default, off — exact brute-force only, 기존 동작 불변) or
            ``"binary"`` (2-stage bit-hamming coarse + float-cosine rerank for
            GLOBAL queries, and a rerank for packs with many rows;
            docs/vector-backends.md §4.1). ``"binary"`` requires the table to have the
            ``embedding_bit`` column (run scripts/migrate_add_binary_quantization.py
            on an existing DB; new/empty DBs get it at CREATE). Missing column →
            warning + silent fallback to the exact path.
        ann_coarse_k:
            Coarse candidate count C for the binary 2-stage path (recall knob;
            higher = closer to exact, slower). A global query takes the top C rows
            by hamming distance. A large-scope query (more packs than
            ``_PACK_KNN_MAX``) uses ``max(C, 4096)`` as its candidate budget of
            matching rows. No upper clamp applies; the cache size bounds C.
        guard_existing_table:
            #671 B7: True이면 표를 만들기 전에 DB의 vec0 표와 이름 및 차원을 대조하고, 다르면
            ``VectorTableMismatchError``로 거부한다(빈 표를 조용히 만들지 않는다). 기본 False는 종전 동작이다.
            factory는 배치와 무관하게 True를 넘긴다(#693).
        create:
            False이면 있는 파일에 표를 만들지 않는다(#1455). 표가 없으면 ``table_missing``이 참이고
            ``get_by_id``만 쓸 수 있다. 미리보기만 이렇게 연다.
        """
        if embedding_function is None:
            raise ValueError("SqliteVecStore requires an embedding_function.")
        if not _IDENT_RE.match(collection_name):
            raise with_log_reason(
                ValueError(f"Unsafe collection_name: {collection_name!r}"), "VECTOR_COLLECTION must be a SQL identifier."
            )
        if ann not in ("", "binary"):
            raise with_log_reason(
                ValueError(f"Unknown ann mode: {ann!r} (valid: '', 'binary')"), "Unknown ann mode (valid: '', 'binary')"
            )
        self._ef = embedding_function
        self._dim = int(dim)
        self._table = collection_name
        self._ann = ann
        self._ann_coarse_k = int(ann_coarse_k)
        self._guard_existing_table = bool(guard_existing_table)
        self._create = create
        # Whether the ACTUAL table schema has the embedding_bit column — set in
        # _init_db from PRAGMA table_info. Drives the write path independently
        # of `ann` (vec0 requires a value for every vector column on INSERT).
        self._has_bit_column = False
        self._knn_rows_per_read = _KNN_ROWS_PER_READ
        # In-process ANN cache (docs/vector-backends.md §4.1). Built lazily on the first global ANN
        # query; invalidated by this store's writes and by freshness checks.
        self._ann_cache: _AnnCache | None = None
        # The last installed cache (#820). A write drops `_ann_cache` but keeps this one, and
        # the next build updates it with the changed rows instead of reading every row again.
        # A failed or skipped update clears it. Every write holds `_ann_epoch_lock`; the
        # build reads it under `_ann_cache_lock`.
        self._ann_base: _AnnCache | None = None
        self._ann_cache_lock = threading.Lock()
        # One thread at a time reads the spaces of the cache rows (#1307).
        self._ann_space_lock = threading.Lock()
        # Invalidation generation (issue #671). Bumped under `_ann_epoch_lock` by every
        # post-commit invalidation; a build installs its cache only if the generation it
        # read before its snapshot is unchanged. Leaf lock: no other lock is taken inside.
        self._ann_epoch = 0
        self._ann_epoch_lock = threading.Lock()
        # Number of cache installs (#707). It only grows, under `_ann_epoch_lock`. A query that
        # waited for the build lock while another query installed a cache does not build.
        self._ann_installs = 0
        # Per-thread record of the last freshness proof (#706): (connection object,
        # data_version, total_changes, cache serial). It belongs to this store object. In
        # single-file mode `self._local` is shared by every store of the file, so the record
        # does not live there.
        self._ann_seen = threading.local()
        # Set after a failed write of the ANN row file (#956). This store object then keeps its
        # rows in memory and does not try again.
        self._ann_file_failed = False
        # Inode of the DB file when this store opened it (#956).
        self._ann_db_inode: int | None = None
        self._available = False
        self._init_conn_state(db_path, shared)
        try:
            self._init_db()
            if self._available and create:
                self._discard_foreign_ann_file()
        except BaseException as exc:
            # 일반 예외는 _init_db가 삼킨다. 중단(KeyboardInterrupt 등)이 생성자 밖으로 나가면
            # 등록한 공유 소유자를 풀지 않아 수명 잠금이 남는다(#671). 잠금 시간 초과는
            # _init_db가 이미 닫고 올렸으므로 다시 닫지 않는다(#578).
            if not isinstance(exc, StoreBootstrapLockTimeoutError):
                self.close()
            raise

    # ------------------------------------------------------------------
    # Connection / lifecycle
    # ------------------------------------------------------------------

    def _configure_empty_file(self, conn: Any) -> None:
        """Give a new file ``auto_vacuum=INCREMENTAL`` (#1231).

        vec0 keeps 1024 vectors in one value. SQLite finds a place in a large value by the chain of its
        pages, and each page holds the number of the next one. With this setting the file also has a map of
        the pages, so SQLite goes along a chain of pages in sequence without a read of each page. The file never shrinks by
        itself. In a file that has the setting the pragma writes on every open, and in one that does not
        it does nothing, so only an empty file gets it. docs/migrations.md changes an existing file."""
        if conn.execute("PRAGMA page_count").fetchone()[0] == 0:
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")

    @staticmethod
    def _configure_connection(conn: Any) -> None:
        """sqlite-vec extension load + cross-process writer tolerance.

        Runs after the mixin's WAL/synchronous pragmas (the original loaded
        the extension before them) — inert reorder, extension loading and
        journal-mode/sync pragmas are independent SQLite session settings."""
        import sqlite_vec

        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        # Cross-process writers (e.g. an offline loader writing vectors.db while
        # serve also writes) wait up to 5s for the write lock instead of getting
        # SQLITE_BUSY immediately. (Python's connect(timeout=5.0) default already
        # sets this; made explicit so the WAL multi-writer contract is in-code.)
        conn.execute("PRAGMA busy_timeout=5000")

    def _create_table_sql(self, with_bit: bool = False, dim: int | None = None) -> str:
        dim = dim or self._dim
        # The bit column is declared WITHOUT distance_metric — hamming is the
        # implied (and only) metric for bit vectors; an explicit
        # `distance_metric=hamming` fails vec0's column parser (0.1.9 preflight).
        bit_col = f"embedding_bit bit[{dim}], " if with_bit else ""
        return (
            f"CREATE VIRTUAL TABLE IF NOT EXISTS {self._table} USING vec0("
            "node_id TEXT PRIMARY KEY, "
            "pack_id TEXT partition key, "
            f"embedding float[{dim}] distance_metric=cosine, "
            f"{bit_col}"
            "+document TEXT, "
            "+metadata TEXT"
            ")"
        )

    def _check_existing_table(self, conn: Any) -> int | None:
        """게시 DB의 vec0 표와 설정(이름, 차원)을 대조해 다르면 표를 만들기 전에 거부한다(#671 B7).

        읽기만 한다. 판정 순서는 R1(name), R3(kind), R4(unreadable), R2(dim)이다. 같은 이름의 객체도
        vec0 표도 없는 새 DB는 통과시켜 종전처럼 첫 생성을 한다. 이름은 SQLite 식별자 규칙대로 ASCII 대소문자를
        구분하지 않고 비교한다. 빈 표의 차원은 아직 정해지지 않은 것이므로 거부하지 않는다(#1494). 표의 차원을 돌려준다.
        """
        from opencrab.stores._single_file import ascii_identifier

        named = [row for row in conn.execute(
            "SELECT name, type, sql FROM main.sqlite_master WHERE type IN ('table', 'view', 'index')"
        ) if ascii_identifier(row[0]) == ascii_identifier(self._table)]
        found = [
            (name, _declared_dim(sql))
            for name, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'")
            if _is_vec0(sql)
        ]
        if not named:
            if found:
                raise VectorTableMismatchError("name", self._table, self._dim, found, shared=self._shared is not None)
            return None
        name, kind, sql = named[0]
        if kind != "table" or not _is_vec0(sql):
            raise VectorTableMismatchError("kind", self._table, self._dim, found, shared=self._shared is not None)
        declared = _declared_dim(sql)
        if declared is None:
            raise VectorTableMismatchError("unreadable", self._table, self._dim, found, shared=self._shared is not None)
        if declared != self._dim and conn.execute(f'SELECT 1 FROM main."{name}_rowids" LIMIT 1').fetchone():  # noqa: S608
            sql = conn.execute("SELECT sql FROM main.sqlite_master WHERE name = ?", (name,)).fetchone()[0]
            if _declared_dim(sql) == self._dim:  # 두 읽기 사이에 다른 연결이 첫 벡터를 썼다.
                return self._dim
            raise VectorTableMismatchError("dim", self._table, self._dim, found, shared=self._shared is not None)
        return declared

    def require_dimension(self) -> None:
        """Refuse before the first store changes: another process can have given the table its dimension (#1494)."""
        if self._guard_existing_table:
            self._check_existing_table(self._conn)

    def _awaits_dimension(self, conn: Any) -> bool:
        """Is the table still empty with another dimension (#1494)? Another process can have decided since the open."""
        if self._dim_open:
            open_now = self._check_existing_table(conn) != self._dim
            if conn.in_transaction or not open_now:  # A reader must not undo what a writer thread of this store saw.
                self._has_bit_column = self._detect_bit_column(conn)
            if conn.in_transaction:  # A rollback can take this state back.
                return open_now
            self._dim_open = open_now
        return self._dim_open

    def _take_dimension(self, conn: Any) -> None:
        """Before the first vector: make the empty table again with the configured dimension (#1494)."""
        if not self._dim_open:
            return
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if self._awaits_dimension(conn):
            rowids = f"{self._table}_rowids"
            seq = conn.execute("SELECT seq FROM main.sqlite_sequence WHERE name = ? COLLATE NOCASE", (rowids,)).fetchone()
            conn.execute(f"DROP TABLE main.{self._table}")
            conn.execute(self._create_table_sql(with_bit=self._ann == "binary"))
            if seq is not None:  # The ANN cache of another process knows a row by its number.
                conn.execute("INSERT INTO main.sqlite_sequence (name, seq) VALUES (?, ?)", (rowids, seq[0]))
            self._has_bit_column = self._detect_bit_column(conn)

    def _is_pending(self, conn: Any) -> bool:
        """새 설치의 "벡터 표가 아직 없음" 표식이 있으면 참이다(#973)."""
        from opencrab.stores._source_tables import VECTOR_TABLE_PENDING

        return self._shared is not None and conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?", (VECTOR_TABLE_PENDING,)
        ).fetchone() is not None

    def _create_table(self, conn: Any) -> None:
        """vec0 표를 만든다. 새 설치의 표식은 같은 트랜잭션에서 지운다. 옛 코드가 표만 만들었으면 표식만 지운다."""
        from opencrab.stores._source_tables import VECTOR_TABLE_PENDING

        create = self._create_table_sql(with_bit=(self._ann == "binary"))
        if not self._is_pending(conn):
            conn.execute(create)
            conn.commit()
            return
        with self._own_tx(conn, "BEGIN IMMEDIATE"):
            conn.execute(create)
            conn.execute(f"DROP TABLE {VECTOR_TABLE_PENDING}")

    def _detect_bit_column(self, conn: Any) -> bool:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({self._table})")]
        return "embedding_bit" in cols

    def _current_schema_state(self, conn: Any) -> dict[str, Any] | None:
        """#691: 기존 vec0 표가 설정과 맞고 정의가 생성 문장과 같으면 잠금 경로의 속성 값을 돌려준다.

        잠금 경로의 생성 문장은 표가 있으면 아무것도 하지 않는다. bit 열 유무는 실제 표에서 정한다.
        기존 표 검사가 거부하면 예외가 나고 호출자는 잠금 경로에서 같은 거부를 받는다.
        """
        from opencrab.stores._sqlite_base import ddl_is_noop

        dim = self._check_existing_table(conn)
        has_bit = self._detect_bit_column(conn)
        if self._is_pending(conn) or not ddl_is_noop(conn, [self._create_table_sql(with_bit=has_bit, dim=dim)]):
            return None
        return {"_has_bit_column": has_bit, "_dim_open": dim != self._dim, "_available": True}

    def _init_db(self) -> None:
        # issue #141 항목 2: CREATE TABLE 을 write.lock 으로 감싼다(재진입
        # 가능하므로 이미 락을 쥔 진입점 안에서도 안전).
        try:
            if not self._create:
                self.table_missing = self._check_existing_table(self._conn) is None
                self._available = True
                return
            # #691: 결속을 검증한 단일 파일의 표가 최신이면 write.lock 없이 끝낸다.
            if not self._lock_free_bootstrap():
                parent = os.path.dirname(self._db_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with self._bootstrap_lock():
                    conn = self._conn
                    if self._guard_existing_table:
                        self._dim_open = self._check_existing_table(conn) not in (None, self._dim)
                    # New/empty DBs get the bit column at CREATE when ann=binary; an
                    # EXISTING float-only table is left untouched (IF NOT EXISTS) — vec0
                    # cannot ALTER TABLE ADD COLUMN, so pre-existing DBs are upgraded by
                    # scripts/migrate_add_binary_quantization.py (rebuild pattern).
                    self._create_table(conn)
                    # Gate the write path on the ACTUAL schema, not the config flag:
                    # once embedding_bit exists vec0 rejects INSERTs without it, and a
                    # never-migrated DB must keep the original INSERT byte-for-byte.
                    self._has_bit_column = self._detect_bit_column(conn)
                    self._available = True
            if self._ann == "binary" and not (self._conn.execute("PRAGMA auto_vacuum").fetchone() or (0,))[0]:
                self._knn_rows_per_read = _KNN_ROWS_PER_READ_OLD_FILE
            if self._ann == "binary" and not self._has_bit_column:
                logger.warning(
                    "SqliteVecStore: ann='binary' requested but table '%s' has "
                    "no embedding_bit column — falling back to exact search. "
                    "Run scripts/migrate_add_binary_quantization.py to backfill.",
                    self._table,
                )
            logger.info(
                "SqliteVecStore initialised at %s (table=%s, dim=%d, ann=%s, "
                "bit_column=%s)",
                self._db_path,
                self._table,
                self._dim,
                self._ann or "off",
                self._has_bit_column,
            )
        except VectorTableMismatchError:
            # #671 B7: 설정과 게시 DB의 표가 다르면 일반 초기화 실패처럼 삼키지 않고 올린다.
            # 생성자의 바깥 except가 저장소를 닫아 공유 소유자를 푼다.
            self._available = False
            raise
        except StoreBootstrapLockTimeoutError:
            # #578: propagate a busy write.lock instead of degrading (see
            # LocalGraphStore._init_db).
            self._available = False
            self.close()
            raise
        except Exception as exc:  # pragma: no cover - init failure path
            # #906: 문장은 파일 경로를 담을 수 있다. #713과 같이 식별자만 싣는다.
            logger.warning("SqliteVecStore init failed: %s", safe_error_text(exc))
            self._available = False

    @property
    def available(self) -> bool:
        return self._available

    def ping(self) -> bool:
        try:
            self._conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def _embed(self, texts: list[str]) -> list[list[float]]:
        return _prepared_embeddings.embed(
            self, texts, lambda missing: embed_and_validate(self._ef, self._dim, missing)
        )

    def _serialize(self, vec: list[float]) -> Any:
        import sqlite_vec

        return sqlite_vec.serialize_float32(vec)

    def _insert_sql(self) -> str:
        """INSERT statement matching the actual table schema. When the table
        has the bit column the value MUST be provided (vec0 rejects NULL vector
        columns) and MUST be wrapped in vec_bit(?) — raw packed bytes whose
        length is divisible by 4 would be misread as a float32 vector."""
        if self._has_bit_column:
            return (
                f"INSERT INTO {self._table}"
                "(node_id, pack_id, embedding, embedding_bit, document, metadata)"
                " VALUES (?, ?, ?, vec_bit(?), ?, ?)"
            )
        return (
            f"INSERT INTO {self._table}"
            "(node_id, pack_id, embedding, document, metadata)"
            " VALUES (?, ?, ?, ?, ?)"
        )

    def _insert_params(
        self, _id: str, text: str, meta: dict[str, Any], vec: list[float]
    ) -> tuple:
        metadata = dump_props(meta)
        if self._has_bit_column:
            return (
                _id,
                slot_owner(meta),
                self._serialize(vec),
                _sign_bits(vec),
                text,
                metadata,
            )
        return (
            _id,
            slot_owner(meta),
            self._serialize(vec),
            text,
            metadata,
        )

    def _require_version_free(self, conn, ids, *, inserting: bool = True) -> None:
        """판본 소유 벡터와 예약 id를 지킨다(#807 모델 8.1절, #808 계약 9.3절).

        ``vec0``는 트리거를 받지 않으므로 이 검사가 쓰기 함수의 보호다. 판본 소유 id의 벡터는 바꾸거나
        지우지 못하고, 예약 id의 새 벡터는 기록 표식이 열린 판본 쓰기만 쓴다.
        """
        from opencrab.versions.owned import check_vector_write

        try:
            check_vector_write(conn, ids, inserting=inserting)
        except ValueError:
            if self._shared is not None and self._shared.in_unit_of_work:
                self._shared.mark_rollback_only()
            raise

    def _require_pack_owners(self, owners) -> None:
        shared = self._shared
        if shared is None or not shared.in_unit_of_work:
            return
        if shared.connection().execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
        ).fetchone() is None:
            return
        if shared._uow.delete_operation is None:
            requested = shared.require_requested_pack()
            valid = all(owner == requested for owner in owners)
        else:
            valid = all(owner and owner in shared._uow.validated_packs for owner in owners)
        if not valid:
            shared.mark_rollback_only()
            raise RuntimeError("vector owner is not validated")

    def add_texts(
        self,
        texts: list[str],
        metadatas: list[dict[str, Any]] | None = None,
        ids: list[str] | None = None,
    ) -> list[str]:
        """Add text chunks (content+time hash IDs when omitted).

        NOTE: this is a plain vec0 INSERT and raises on a duplicate
        primary key — vec0 supports neither INSERT OR IGNORE nor UPSERT. Callers
        that may re-add ids should use upsert_texts (builder.py uses upsert)."""
        self._require_available()
        if not texts:
            return []
        if ids is None:
            ids = generate_add_ids(texts)
        metadatas = default_metadatas(texts, metadatas)
        validate_lengths(texts, metadatas, ids)
        clean_meta = [sanitize_metadata(m) for m in metadatas]
        vectors = self._embed(texts)
        with self._tx() as conn:
            self._take_dimension(conn)
            insert_sql = self._insert_sql()
            self._require_version_free(conn, ids)
            self._require_pack_owners([slot_owner(meta) for meta in clean_meta])
            for _id, text, meta, vec in zip(ids, texts, clean_meta, vectors):
                conn.execute(insert_sql, self._insert_params(_id, text, meta, vec))
        self._invalidate_ann_after_write()  # in-process write: invalidate ANN cache
        return ids

    def upsert_texts(
        self,
        texts: list[str],
        metadatas: list[dict[str, Any]] | None = None,
        ids: list[str] | None = None,
    ) -> list[str]:
        """Upsert (content-deterministic IDs when omitted). vec0 has no UPSERT
        for virtual tables, so this is DELETE-then-INSERT per id.

        OWNERSHIP [#197]: an owned slot may only be rewritten by its owner.
        Two layers enforce that, and they are not redundant.

        Layer 1 is the pre-check (``reject_batch_pack_conflicts`` plus
        ``reject_foreign_slot_writes``). It judges the whole batch before any
        of it is applied and produces the error the caller sees.

        Layer 2 is the DELETE's own ``pack_id`` predicate. It closes the window
        between the pre-check's SELECT and the write: this transaction is
        DEFERRED, so another process can commit into that slot in between, and
        a foreign row that arrives then survives the DELETE and makes the
        INSERT fail on the primary key. That failure is inside ``_tx()``, so
        the whole batch rolls back rather than half-landing. Measured: the
        conditional DELETE reports rowcount 0 against a foreign owner and the
        INSERT then raises ``UNIQUE constraint failed``, while the same pack's
        DELETE reports 1.
        """
        self._require_available()
        if not texts:
            return []
        if ids is None:
            ids = generate_upsert_ids(texts)
        metadatas = default_metadatas(texts, metadatas)
        validate_lengths(texts, metadatas, ids)
        reject_batch_pack_conflicts(ids, metadatas)
        clean_meta = [sanitize_metadata(m) for m in metadatas]
        vectors = self.prepare_upsert_vectors(texts)
        return self.upsert_precomputed(texts, clean_meta, ids, vectors)

    def prepare_upsert_vectors(self, texts: list[str]) -> list[list[float]]:
        self._require_available()
        return self._embed(texts)

    def upsert_precomputed(
        self, texts: list[str], metadatas: list[dict[str, Any]], ids: list[str],
        vectors: list[list[float]], *, copied: bool = False,
    ) -> list[str]:
        """``copied``: the vectors come from a store. An old one can be zero, and the copy keeps it (#1345)."""
        self._require_available()
        validate_lengths(texts, metadatas, ids)
        if len(vectors) != len(texts) or any(len(vec) != self._dim for vec in vectors):
            raise ValueError("precomputed vectors do not match texts or dimension")
        if not copied:
            validate_vector_values(vectors)
        reject_batch_pack_conflicts(ids, metadatas)
        clean_meta = [sanitize_metadata(m) for m in metadatas]
        with self._tx() as conn:
            if ids:
                self._take_dimension(conn)
            insert_sql = self._insert_sql()
            self._require_version_free(conn, ids)
            owners = self._slot_owners(conn, ids)
            self._require_pack_owners([slot_owner(meta) for meta in clean_meta] + list(owners.values()))
            reject_foreign_slot_writes(ids, clean_meta, owners)
            for _id, text, meta, vec in zip(ids, texts, clean_meta, vectors):
                incoming = slot_owner(meta)
                conn.execute(
                    # `IS NULL` 을 먼저 본다: SQL 에서 `NULL = ''` 은 거짓이 아니라
                    # NULL 이므로, 그것을 안 보면 저장된 값이 NULL 인 행에서 술어가
                    # NULL 로 평가돼 DELETE 가 아무것도 지우지 않고 뒤이은 INSERT 가
                    # 기본키 충돌로 실패한다. 층 1 은 `slot_owner` 를 거쳐 None 과
                    # 빈 문자열과 부재를 한 상태로 접어 그 행을 미소유로 읽으므로,
                    # 술어를 맞추지 않으면 두 층의 판정이 갈린다. 이 컬럼은 vec0
                    # 파티션 키이고 NOT NULL 이 아니라 외부 기록에 NULL 이 들어올 수
                    # 있다. pgvector 의 같은 술어와 같은 이유다.
                    f"DELETE FROM {self._table} WHERE node_id = ? "  # noqa: S608
                    "AND (pack_id IS NULL OR pack_id = '' OR pack_id = ?)",
                    (_id, incoming),
                )
                try:
                    conn.execute(insert_sql, self._insert_params(_id, text, meta, vec))
                except sqlite3.Error as exc:
                    # 층 2 가 걸렸을 때 pgvector 와 같은 타입과 같은 문구를 낸다. 소유자를
                    # 다시 읽어 남의 팩일 때만 바꿔 던지고, 아니면 원래 예외를 그대로
                    # 올린다 -- 디스크 오류나 스키마 문제를 소유권 오류로 가리지
                    # 않는다. 어느 쪽이든 `_tx()` 가 배치 전체를 롤백한다.
                    #
                    # 재조회는 오류 메시지를 좋게 만드는 보조 수단일 뿐이다. 그것이
                    # 실패했다고 호출자가 보는 실패의 정체가 바뀌면 안 되므로, 그
                    # 경우에는 최초 예외 객체를 그대로 올린다(`from None` 으로 재조회
                    # 예외를 원인으로 달지 않는다 -- 그것은 진단을 흐린다).
                    #
                    # 포착 범위를 `sqlite3.Error` 가 아니라 `Exception` 으로 둔다.
                    # 좁히면 드라이버 밖 예외가 최초 원인을 다시 가린다. 보조 수단이
                    # 어떻게 실패하든 결과는 하나여야 한다: 최초 원인을 그대로 올린다.
                    try:
                        owner = self._slot_owners(conn, [_id]).get(_id) or ""
                    except Exception:  # noqa: BLE001 -- 위 주석의 이유로 전 범위
                        if self._shared is not None and self._shared.safe_log_active:
                            logger.warning("vector owner recheck failed: id=%s code=owner_recheck_failed", _id)
                        else:
                            logger.warning(
                                "SqliteVecStore: 소유자 재조회 실패(%s): 최초 예외를 그대로 "
                                "올린다", _id, exc_info=True,
                            )
                        raise exc from None
                    if owner and owner != incoming:
                        # 남의 팩 id 를 메시지에 담지 않는다. 이 텍스트는 쓰기
                        # 영수증에 그대로 실려 나가므로, 담으면 충돌하는 node_id 로
                        # 써 보는 것만으로 남의 팩 이름을 알아낼 수 있다
                        # (`pack/write_gate.py` 의 `identity_reject_message` 가 graph
                        # 층에 세운 같은 불변식).
                        raise slot_owner_changed(_id) from exc
                    raise
        self._invalidate_ann_after_write()  # in-process write: invalidate ANN cache
        return ids

    def _slot_owners(self, conn, ids: list[str]) -> dict[str, str]:
        """기존 슬롯의 node_id와 pack_id를 조회한다."""
        try:
            point_lookup = bool(ids) and all(type(_id) is str and _id.encode("utf-8") is not None for _id in ids)
        except UnicodeEncodeError:
            point_lookup = False
        if point_lookup:
            owners = {}
            for _id in dict.fromkeys(ids):
                row = conn.execute(
                    f"SELECT node_id, pack_id FROM {self._table} WHERE node_id = ?",  # noqa: S608
                    (_id,),
                ).fetchone()
                if row is not None:
                    owners[row["node_id"]] = row["pack_id"]
            return owners

        id_frag, id_transform = SQLITE.in_string_array("node_id", "?")
        rows = conn.execute(
            f"SELECT node_id, pack_id FROM {self._table} WHERE {id_frag}",  # noqa: S608
            [id_transform(list(ids))],
        ).fetchall()
        return {row["node_id"]: row["pack_id"] for row in rows}

    def delete(self, ids: list[str], pack_id: str | None = None) -> int | None:
        """``ids``의 벡터를 지우고 실제로 지운 행 수를 낸다. 드라이버가 세지 않았으면 ``None``이다.

        ``pack_id``를 주면 그 팩의 행과 주인 없는 행만 지우고 남의 행은 건너뛴다(#307). ``upsert_texts``가
        다시 쓸 수 있는 행과 같다. 주지 않으면 소유로 거르지 않는다. 단일 파일의 쓰기 단위 안에서는 어느
        쪽이든 요청 팩의 것이 아닌 행을 지우려는 호출 전체를 거부한다."""
        self._require_available()
        if not ids:
            return 0
        counts = []
        scope, params = "", ()
        with self._tx() as conn:
            in_unit = self._shared is not None and self._shared.in_unit_of_work
            owners = self._slot_owners(conn, ids) if in_unit or pack_id is not None else {}
            if pack_id is not None:
                # 지우지 않을 행 때문에 아래 두 검사가 예외를 내지 않게 한다. 지우는 조건은 문장에도 둔다.
                ids = [_id for _id in ids if (owners.get(_id) or "") in ("", pack_id)]
                if not ids:
                    return 0
                scope, params = " AND (pack_id IS NULL OR pack_id = '' OR pack_id = ?)", (pack_id,)
            self._require_version_free(conn, ids, inserting=False)
            if in_unit:
                self._require_pack_owners([owners[_id] for _id in ids if _id in owners])
            for _id in ids:
                counts.append(conn.execute(
                    f"DELETE FROM {self._table} WHERE node_id = ?{scope}", (_id, *params)).rowcount)  # noqa: S608
        self._invalidate_ann_after_write()  # in-process write: invalidate ANN cache
        return None if min(counts) < 0 else sum(counts)

    def reset_collection(self) -> None:
        """Empty the collection (destructive). Uses DELETE (not DROP+CREATE) so
        the table always exists: concurrent readers never observe a "no such
        table" gap, and the write lock serialises concurrent resets. Same
        dim/schema is retained (dim is fixed at construction)."""
        self._require_available()
        if self._shared is not None:
            marker = self._shared.connection().execute(
                "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
            ).fetchone()
            if marker is not None:
                if self._shared.in_unit_of_work:
                    self._shared.mark_rollback_only()
                raise RuntimeError("single SQLite vector reset is not supported")
        with self._tx() as conn:
            # ensure the table exists (idempotent, schema-preserving) then
            # clear all rows atomically
            conn.execute(self._create_table_sql(with_bit=self._has_bit_column))
            conn.execute(f"DELETE FROM {self._table}")
        self._invalidate_ann_after_write()  # in-process write: invalidate ANN cache
        logger.info("SqliteVecStore: table '%s' reset.", self._table)

    def has_pack_rows(self, pack_id: str) -> bool:
        """True when a row of a vector table in this database belongs to ``pack_id`` (#920).

        A creation asks this before it takes an id that has no registry row. It reads all
        ``vec0`` tables with a ``pack_id`` column, not only the configured one: a later change
        of ``VECTOR_COLLECTION`` would show the rows of another table to the new owner, and
        the pack deletion of a single SQLite store refuses such rows.

        An unavailable store answers too. The vector store is optional, so an installation
        that cannot load the extension must still create packs, and rows that an earlier
        installation left must still hold their id. The chunk tables are ordinary tables: a
        connection without the extension reads them.
        """
        if not pack_id:
            return False
        if self._available:
            return self._any_table_has_pack(self._conn, pack_id)
        path = Path(self._db_path)
        if self._private_db or not path.exists():
            return False
        with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            return self._any_table_has_pack(conn, pack_id)

    def _any_table_has_pack(self, conn: Any, pack_id: str) -> bool:
        tables = conn.execute("SELECT name, sql FROM main.sqlite_master WHERE type = 'table'").fetchall()
        return any(self._table_has_pack(conn, row[0], pack_id) for row in tables if _is_vec0(row[1]))

    def _table_has_pack(self, conn: Any, table: str, pack_id: str) -> bool:
        """vec0 reads all vectors for a pack condition outside a KNN, so this reads the chunk
        table: a chunk has one partition value and one validity bit for each row slot. A table
        with another layout is read directly."""
        name = table.replace('"', '""')
        layout = self._ann_layout(conn, table)
        chunk_columns = {r[1] for r in conn.execute(f'PRAGMA main.table_info("{name}_chunks")')}
        if layout is not None and "validity" in chunk_columns:
            sql = (f'SELECT 1 FROM main."{name}_chunks" WHERE {layout[0]} = ?'  # noqa: S608
                   " AND validity <> zeroblob(length(validity)) LIMIT 1")
        elif "pack_id" not in {r[1].lower() for r in conn.execute(f'PRAGMA main.table_xinfo("{name}")')}:
            return False
        else:
            sql = f'SELECT 1 FROM main."{name}" WHERE pack_id = ? LIMIT 1'  # noqa: S608
        return conn.execute(sql, (pack_id,)).fetchone() is not None

    # ------------------------------------------------------------------
    # Query operations
    # ------------------------------------------------------------------

    @_collect_corrupt_metadata()
    def query(
        self,
        query_text: str,
        n_results: int = 10,
        where: dict[str, Any] | None = None,
        *,
        version: Any = None,
    ) -> list[dict[str, Any]]:
        """Semantic KNN search. Returns dicts with keys id/document/metadata/
        distance (cosine distance = 1 - cos), matching PgVectorStore.query.

        ``version`` (#810 HS1) is an ``opencrab.versions.search.SourceJudge``
        or None. With it, a revision row (id prefix ``vrev:``) must also pass
        the acceptance condition and the space of its revision node, and any
        other row must pass the metadata space test of ``version.spaces``.
        ``where`` then carries the pack condition only. The extra test runs at
        the place of the residual post-filter: the cut check and the exact
        fallback (#739) see it, so an accepted row past the KNN cut is found.
        """
        self._require_available()
        terms = where_terms(where)
        if n_results <= 0:
            return []

        predicate = _predicate(terms)
        pack_values = _pack_values(terms)
        pack_only = _all_terms_test_pack_id(terms) and pack_values is not None
        row_predicate: _RowPredicate | None = None
        # #810 HS1 design 5.4 (second row): with no version in the scope the condition is the
        # prefix test alone. A pack-only filter then keeps the KNN size and reads of a call
        # without a version; a raced revision row is dropped and the cut check refills.
        prefix_pack_only = False
        if version is not None:
            row_predicate = _RowPredicate(predicate, version)
            prefix_pack_only = pack_only and row_predicate.prefix_only
            predicate = row_predicate
            pack_only = False
        by_space = _space_filter_for_terms(terms, row_predicate)
        qvec = self._embed([query_text])[0]
        # vec0 takes no vector of another length, also in an empty table. The ANN cache reads its epoch before
        # its snapshot, so this read comes before both.
        if self._awaits_dimension(self._conn):
            return []

        # issue #147 §3.4(c): large-scope fallback. `pack_values` here can be
        # `readable_pack_ids(principal)` — every non-private pack in the
        # deployment, not a small caller-authored filter — so above
        # `_PACK_KNN_MAX` the per-pack partitioned path below would issue
        # that many serial vec0 KNN calls on EVERY query. Switch to ONE
        # unpartitioned KNN instead, with pack membership enforced by
        # `predicate` (already built above from the same `where`, which
        # still carries the pack $in clause) as a post-filter.
        #
        # `pack_only` MUST be forced False in the SAME branch that clears
        # `pack_values` — READ THIS TWICE, this coupling is the actual bug
        # class this fallback exists to avoid, not a stylistic nicety.
        # `pack_only` is what decides `fetch_k` just below: if `pack_values`
        # were cleared here (so `_select_query_mode` can no longer partition)
        # while `pack_only` were left True (still reflecting the ORIGINAL,
        # now-inapplicable pushed-down-pack-filter case), `fetch_k` would
        # stay `n_results`-sized (e.g. 10) while the actual query underneath
        # becomes a GLOBAL unpartitioned KNN — so the Python pack
        # post-filter would only ever see the 10 globally-nearest rows,
        # across the WHOLE corpus, not the caller's pack(s). A caller whose
        # own data is not among the global top-10 gets zero matches, with
        # no exception raised anywhere — the store just returns fewer
        # results than exist, silently. Forcing `pack_only = False` here
        # makes the `if predicate is None or pack_only:` check below take
        # the ELSE branch, which sets `fetch_k = _VEC0_K_MAX` (4096) — a
        # bounded, approximate, but non-empty candidate pool.
        # Single-file mode (#671): outside a unit of work every vector read of this query runs
        # in one read snapshot (BEGIN ... rollback below). Decide this first, because the
        # large-scope fallback and the ANN use depend on it. Inside an open transaction the
        # query behaves as before: per-pack exact KNN, no ANN cache (I3).
        snapshot_opened = self._shared is not None and not self._conn.in_transaction
        pack_scope: frozenset[str] | None = None
        # #705: the ANN candidate stage still needs to know that the whole filter reads only
        # `pack_id`, after `pack_only` is forced False below. With few packs (#1473) a version test
        # can come on top: it reads the id of a row.
        scope_pack_only = pack_values is not None and _all_terms_test_pack_id(terms)
        if (
            (self._shared is None or snapshot_opened)
            and pack_values is not None
            and len(pack_values) > _PACK_KNN_MAX
        ):
            pack_scope = frozenset(pack_values)
            scope_pack_only = pack_only or prefix_pack_only
            pack_values = None
            pack_only = False
            # The same coupling as pack_only above: one global KNN must not keep the size n.
            prefix_pack_only = False

        # No filter / fully pushed-down pack filter → k = n_results is exact.
        # Residual (non-pack) post-filter → each KNN call reads up to vec0's k cap and
        # the residual field is filtered in Python. When a matching row can lie past
        # that cut, `_select_query_mode` answers with `_knn_matching`, an exact KNN
        # over the ids of the matching rows (#739). Localcrab only
        # emits pack (exact, pushed down) and space filters. A row
        # without the "space" key matches nothing here (missing key = _MISSING = no match).
        # The residual path itself is a correctness safety net, not a hot path.
        #
        # The large-scope pack fallback above has two paths. With ann="binary" the ANN
        # candidate stage takes matching rows of the scope only (#705, see
        # `_scoped_candidates`), so no candidate budget is spent on rows the final filter
        # drops. Without the ANN path (ann="", no bit column, or an ANN failure) it takes
        # the exact path: one global KNN of `_VEC0_K_MAX` rows, the post-filter, and the
        # #739 fallback when the cut can drop a match. The fallback does not serve a
        # request above `_VEC0_K_MAX` rows or a table without the standard layout.
        if predicate is None or pack_only or prefix_pack_only:
            fetch_k = min(max(int(n_results), 1), _VEC0_K_MAX)
        elif (row_predicate is not None and not row_predicate.spaces and not row_predicate.prefix_only
              and pack_values is not None):
            # #810 HS1: the version test alone on the per-pack exact path. The value only changes
            # the cost: the cut check and the exact fallback keep the answer exact (design 6.1,
            # M3). The large-scope path keeps the size of a call without a version: there the
            # size is also the ANN candidate budget, and a smaller budget loses accepted rows.
            fetch_k = _version_fetch_k(n_results)
        else:
            fetch_k = _VEC0_K_MAX

        if row_predicate is not None:
            row_predicate.judge.bind(self._conn)
        if snapshot_opened:
            conn = self._conn
            try:
                # Inside the try so that an exception after BEGIN still reaches the rollback below.
                self._open_snapshot()
                rows = self._select_query_mode(
                    qvec, pack_values, predicate, fetch_k, n_results,
                    pack_scope=pack_scope, scope_pack_only=scope_pack_only, by_space=by_space, allow_ann=True,
                )
                if row_predicate is not None:
                    # #810 HS1: after the ANN cache reads and in the same snapshot (design 13).
                    row_predicate.judge.finish(conn, rows)
            finally:
                if row_predicate is not None:
                    row_predicate.judge.seal()
                self.end_read(conn)
        else:
            # This is five-file mode, or single-file mode inside an open transaction (no ANN there).
            # Five-file mode follows the same rule inside an open transaction (#705): a cache
            # built or stamped there could hold uncommitted rows, and a rollback does not lower
            # `total_changes`, so the fast freshness path would keep using that cache.
            try:
                rows = self._select_query_mode(
                    qvec, pack_values, predicate, fetch_k, n_results,
                    pack_scope=pack_scope, scope_pack_only=scope_pack_only, by_space=by_space,
                    allow_ann=self._shared is None and not self._conn.in_transaction,
                )
                if row_predicate is not None:
                    row_predicate.judge.finish(self._conn, rows)
            finally:
                if row_predicate is not None:
                    row_predicate.judge.seal()

        return self._post_filter(rows, predicate, n_results)

    def distances_of(
        self, vector: list[float], ids: list[str], pack_ids: list[str], *, version: Any = None,
    ) -> list[dict[str, Any]]:
        """The rows ``ids`` that ``pack_ids`` own, with their cosine distance to ``vector`` (#1258).

        The keys are id/metadata/distance, and the distance is the one that ``query`` gives. A row
        without a distance is not in the answer. It embeds nothing.
        ``version`` (an ``opencrab.versions.search.VersionScope``) makes the read check the record
        line in its own snapshot, as each leg does.
        """
        self._require_available()
        if not ids or not pack_ids:
            return []
        conn = self._conn
        snapshot_opened = version is not None and not conn.in_transaction
        try:
            if snapshot_opened:
                self._open_snapshot()
            rows = {row["node_id"]: row for row in self._point_rows(vector, list(dict.fromkeys(ids)), set(pack_ids))}
            if version is not None:
                version.check_epoch(conn)
        finally:
            if snapshot_opened:
                self.end_read(conn)
        hits = [{"id": row["node_id"], **_metadata_fields(row["metadata"]), "distance": float(row["distance"])}
                for row in map(rows.get, dict.fromkeys(ids)) if row and row["distance"] is not None]  # NaN is NULL.
        _report_corrupt_hits(hits)
        return hits

    def warm(self) -> bool:
        """Load the ANN cache that the first query over many packs needs (#959).

        It embeds nothing and it does not write to the database. False means that this store
        has no cache to load, because the ANN path is off. The number of packs in the table
        does not matter: ``query`` decides by the number of packs that the caller can read.
        After that it reads the space of every row (#1307), outside the snapshot of the load.
        """
        if not self._available or self._ann != "binary" or not self._has_bit_column:
            return False
        conn = self._conn
        if conn.in_transaction:
            return False
        if self._shared is None:
            cache = self._get_ann_cache()
        else:
            try:
                # As in ``query``: no database read comes between BEGIN and the epoch read.
                self._open_snapshot()
                cache = self._get_ann_cache()
            finally:
                self.end_read(conn)
        if cache is None:
            return False
        self._fill_ann_spaces(cache, None)
        return True

    @staticmethod
    def _post_filter(
        rows: list[dict[str, Any]],
        predicate: Callable[[dict[str, Any]], bool] | None,
        n_results: int,
    ) -> list[dict[str, Any]]:
        """The first ``n_results`` rows that pass ``predicate``, in the order of ``rows``."""
        hits: list[dict[str, Any]] = []
        for row in rows:
            if predicate is not None and not _matches(predicate, row["metadata"], row.get("id")):
                continue
            hits.append(row)
            if len(hits) >= n_results:
                break
        return hits

    def _open_snapshot(self) -> None:
        """Open the read snapshot of one query (deferred BEGIN: the first read pins it).

        A seam so tests can build a no-snapshot negative control."""
        self._conn.execute("BEGIN")

    def _knn(
        self, qvec: list[float], k: int, pack: str | None
    ) -> list[dict[str, Any]]:
        """Single vec0 KNN. `k` is assumed already clamped to _VEC0_K_MAX.

        A global call (``pack`` None) also returns the partition value of each
        row, as ``partition``. ``_exact_knn`` takes it out (#920)."""
        extra = "" if pack is not None else ", pack_id"
        sql = (
            f"SELECT node_id, distance, document, metadata{extra} FROM {self._table}"
            " WHERE embedding MATCH ? AND k = ? AND distance <= ?"
        )
        # vec0의 거리 조건은 NULL을 k 후보에 넣지 않는다. 숫자 거리 범위는 좁히지 않는다.
        params: list[Any] = [self._serialize(qvec), k, math.inf]
        if pack is not None:
            sql += " AND pack_id = ?"
            params.append(pack)
        sql += " ORDER BY distance"
        found = self._conn.execute(sql, params).fetchall()
        rows = [self._knn_row(row) for row in found]
        _report_corrupt_hits(rows)
        if pack is None:
            for row, raw in zip(rows, found):
                row["partition"] = raw["pack_id"]
        return rows

    @staticmethod
    def _knn_row(row: Any) -> dict[str, Any]:
        """One result row of a vec0 KNN statement as the dict that ``query()`` returns."""
        return {
            "id": row["node_id"],
            "document": row["document"],
            **_metadata_fields(row["metadata"]),
            "distance": float(row["distance"]),
        }

    def _select_query_mode(
        self,
        qvec: list[float],
        pack_values: list[str] | None,
        predicate: Callable[[dict[str, Any]], bool] | None,
        fetch_k: int,
        n_results: int,
        *,
        pack_scope: frozenset[str] | None = None,
        scope_pack_only: bool = False,
        by_space: _SpaceFilter | None = None,
        allow_ann: bool,
    ) -> list[dict[str, Any]]:
        """Pick which KNN strategy serves this query, and run it.

        - ``pack_values`` present → one partition-pushed KNN per pack, merged
          (exact within each pack, so the global top-n across packs is exact).
          With ``by_space`` and a cache, the KNN takes only the ids of the wanted
          spaces (#1307, ``_space_rows``). The answer is the same.
          That KNN reads every vector of the packs, so ``_knn_of_large_packs``
          answers when the cache shows that the packs have many rows (#1473, #1504).
        - ``ann="binary"`` eligible (bit column present) and EITHER no filter at
          all OR the large-scope pack fallback (``pack_scope`` set, issue #147
          §3.4(c): ``query()`` clears ``pack_values`` above ``_PACK_KNN_MAX``)
          → binary 2-stage ANN (docs/vector-backends.md §4.1): in-RAM
          candidates, int8 rerank, exact float refinement of the top ~3n. A
          large-scope query takes its candidates from the matching rows of the
          scope only (#705, ``_scoped_candidates``): ``scope_pack_only`` says
          that the whole filter reads only ``pack_id``, so the cached partition
          values decide; any other filter is checked on the stored metadata.
          On any cache failure the helper returns None → exact fallback.
        - a filter without a pack scope (no pack clause, or a pack clause that
          is not pushable) → exact brute-force KNN of ``fetch_k`` rows, then the
          post-filter in ``query()``.
        - otherwise → plain exact brute-force KNN.

        The two exact branches with a filter check their KNN results with
        ``_may_have_missed``. When a matching row can lie past the ``fetch_k`` cut of a
        KNN call, ``_exact_fallback`` answers with an exact KNN over the matching rows
        of the same partitions (#739). The answer comes from one commit state
        (``_exact_filtered``).
        """
        if pack_values:
            # Before any database read, as `_get_ann_cache` below.
            scope = by_space or (_SpaceFilter(getattr(predicate, "base", predicate), None) if scope_pack_only else None)
            many = self._knn_rows_per_read * _refine_pool(n_results)
            found = (self._space_rows(pack_values, scope, many)
                     if allow_ann and scope and n_results < _VEC0_K_MAX else None)
            count = 0 if found is None else sum(map(len, found.by_pack.values()))
            matching = found if by_space is not None else None
            rows = None
            if found is not None and found.size > many:
                rows = self._knn_of_large_packs(qvec, predicate, n_results, found, by_space is not None)
            if rows is None and matching is not None and count <= _SPACE_IDS_MAX:
                rows = self._knn_of_space(qvec, predicate, n_results, matching, each=True)
            if rows is not None:
                return rows
            return self._exact_filtered(qvec, predicate, fetch_k, n_results, pack_values, matching=matching)
        # `allow_ann` (#671) is true in five-file mode on a connection without an open
        # transaction (#705), or in single-file mode inside the query's own read snapshot.
        # `_get_ann_cache` reads the invalidation epoch first. No database
        # read may come between the BEGIN of that snapshot and the epoch read.
        if allow_ann and self._ann == "binary" and self._has_bit_column and (
            predicate is None or pack_scope is not None
        ):
            rows_ann = self._knn_bit_rerank(
                qvec, max(self._ann_coarse_k, fetch_k), n_results, pack_scope=pack_scope,
                predicate=predicate, scope_pack_only=scope_pack_only, by_space=by_space,
            )
            if rows_ann is not None:
                return rows_ann
        return self._exact_filtered(qvec, predicate, fetch_k, n_results, None, pack_scope)

    # ------------------------------------------------------------------
    # Exact path: recovery of matches past the top-k cut (#739)
    # ------------------------------------------------------------------

    def _exact_filtered(
        self,
        qvec: list[float],
        predicate: Callable[[dict[str, Any]], bool] | None,
        fetch_k: int,
        n_results: int,
        packs: list[str] | None,
        scope: frozenset[str] | None = None,
        matching: _SpaceRows | None = None,
    ) -> list[dict[str, Any]]:
        """Exact KNN (one call per pack in ``packs``, else one global call) and, when its
        cut can miss a match, ``_exact_fallback`` (#739). With ``scope``, the global call
        keeps only the rows whose partition value is in it: the partition decides which pack
        owns a row, as in a call per pack and in the ANN path (#920). ``matching`` has the rows
        of the wanted spaces when the ANN cache knows them (#1307).

        The answer must come from one commit state. Single-file mode is already inside the
        query's read snapshot, and a caller's open transaction is used as it is. A filtered
        query on a five-file connection outside a transaction runs no transaction statement
        (a connection can refuse BEGIN or ROLLBACK, and before #739 this path ran none).
        It reads ``PRAGMA data_version`` before and after all reads of one attempt instead.
        The same value proves that no other connection committed in between. A changed
        value can also come from a checkpoint without a write, so the attempt is repeated,
        at most ``_EXACT_STATE_ATTEMPTS`` times. The first attempt's KNN rows are the rows
        that this path returned before #739 at the same moment. They serve the query (through
        the post-filter of ``query()``) when every attempt sees a change, when the value
        cannot be read, or when a later step (a fallback check or a repeated read) raises.
        A repeated attempt serves the query only when it is complete or its fallback gives
        the exact answer, and the post-filter of its rows does not raise. A repeated attempt
        without an exact answer gives the first rows if the state did not change, and else
        starts the next attempt. So a repeated read
        never answers worse than the first attempt. Only the first KNN and its completeness
        walk can raise to the caller, as the KNN and the post-filter did before #739.
        """
        watch = predicate is not None and not self._conn.in_transaction
        before = self._data_version() if watch else None
        partitions = packs if scope is None else sorted(scope)
        first, calls = self._exact_knn(qvec, fetch_k, packs, scope)
        _prefetch(predicate, first)
        missed = self._may_have_missed(first, calls, predicate, fetch_k, n_results)
        if not watch:
            return self._exact_fallback(qvec, predicate, n_results, first, partitions, matching) if missed else first
        try:
            rows = first
            for attempt in range(_EXACT_STATE_ATTEMPTS):
                if attempt:
                    before = self._data_version()
                    rows, calls = self._exact_knn(qvec, fetch_k, packs, scope)
                    _prefetch(predicate, rows)
                    missed = self._may_have_missed(rows, calls, predicate, fetch_k, n_results)
                answer = (self._exact_fallback(qvec, predicate, n_results, rows, partitions, matching)
                          if missed else rows)
                # A repeated attempt whose fallback gave no exact answer does not serve the
                # query. A concurrent commit can cause that, so a changed state still tries
                # the next attempt.
                exact = not (attempt and missed and answer is rows)
                if attempt and exact:
                    self._post_filter(answer, predicate, n_results)
                after = self._data_version()
                if before is None or after is None:
                    return first
                if after == before:
                    return answer if exact else first
        except Exception as exc:
            logger.warning(
                "exact filtered query failed to read one commit state again, the first KNN "
                "result serves the query: code=exact_retry_failed type=%s",
                type(exc).__name__,
            )
            return first
        logger.warning(
            "exact filtered query saw a new commit state on every attempt, the first KNN "
            "result serves the query: code=exact_read_state_changed"
        )
        return first

    def _exact_knn(
        self, qvec: list[float], fetch_k: int, packs: list[str] | None,
        scope: frozenset[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]]]:
        """KNN rows merged in distance order, and the rows of each KNN call. ``scope``
        drops rows from the first list only: the second one shows where a call was cut."""
        if packs is None:
            rows = self._knn(qvec, fetch_k, pack=None)
            partitions = [row.pop("partition", None) for row in rows]
            if scope is None:
                return rows, [rows]
            return [row for row, owner in zip(rows, partitions) if owner in scope], [rows]
        calls = [self._knn(qvec, fetch_k, pack=pk) for pk in packs]
        rows = [row for part in calls for row in part]
        rows.sort(key=lambda r: r["distance"])
        return rows, calls

    def _data_version(self) -> int | None:
        """``PRAGMA data_version`` of this connection, or None when it cannot be read.

        The statement runs to its end, so it holds no read transaction afterwards. Any
        failure gives None: an error, or no row (an authorizer that answers SQLITE_IGNORE).
        The log carries a fixed code and the exception type only
        (docs/observability-rules.md).
        """
        try:
            return int(self._conn.execute("PRAGMA data_version").fetchall()[0][0])
        except Exception as exc:
            logger.warning(
                "exact filtered query cannot check its commit state, the first KNN result "
                "serves the query: code=exact_read_state_unavailable type=%s",
                type(exc).__name__,
            )
            return None

    @staticmethod
    def _may_have_missed(
        rows: list[dict[str, Any]],
        calls: list[list[dict[str, Any]]],
        predicate: Callable[[dict[str, Any]], bool] | None,
        k: int,
        n_results: int,
    ) -> bool:
        """Can the post-filter of ``query()`` miss a matching row of these KNN results? (#739)

        ``rows`` are the results of ``calls`` merged in distance order. A call that returned
        ``k`` rows is cut: each row that it left out is not nearer than its last row (finite
        cosine distances). This walk judges the same rows in the same order as the
        post-filter and stops at the same row, so it raises only where the post-filter
        raises. The result is complete when no call is cut, or when the n-th matching row is
        not farther than the last row of each cut call.
        """
        if predicate is None:
            return False
        cut = [part[-1]["distance"] for part in calls if len(part) >= k]
        if not cut:
            return False
        hits = 0
        for row in rows:
            if _matches(predicate, row["metadata"], row.get("id")):
                hits += 1
                if hits >= n_results:
                    return row["distance"] > min(cut)
        return True

    def _exact_fallback(
        self,
        qvec: list[float],
        predicate: Callable[[dict[str, Any]], bool],
        n_results: int,
        rows: list[dict[str, Any]],
        partitions: list[str] | None,
        matching: _SpaceRows | None = None,
    ) -> list[dict[str, Any]]:
        """Answer a query whose KNN results may miss matches with ``_knn_matching`` (#739).

        It keeps ``rows`` (the cut KNN results) when one KNN statement cannot hold the request
        (``n_results`` above ``_VEC0_K_MAX``), when the table does not have the layout that
        ``_knn_matching`` needs, or when the fallback raises. A query that returned results
        before #739 still returns results, and a query that raised still raises in the
        post-filter. The log carries a fixed code and the exception type only
        (docs/observability-rules.md).
        """
        if n_results > _VEC0_K_MAX:
            return rows
        if matching is not None:
            known = self._knn_of_space(qvec, predicate, n_results, matching, each=False)
            if known is not None:
                return known
        try:
            matched = self._knn_matching(qvec, predicate, n_results, partitions)
        except Exception as exc:
            logger.warning(
                "exact filtered fallback failed, the cut KNN result serves the query: "
                "code=exact_filter_fallback_failed type=%s",
                type(exc).__name__,
            )
            return rows
        if matched is None:
            logger.warning(
                "exact filtered fallback needs the standard vector table layout, the cut KNN "
                "result serves the query: code=exact_filter_fallback_unsupported"
            )
            return rows
        return matched

    def _knn_distances(self, qvec: list[float], ids: list[str]) -> dict[str, Any]:
        """요청 ID의 실제 KNN 거리를 읽는다. NULL을 제외하는 조건은 넣지 않는다."""
        distances = {}
        qser = self._serialize(qvec)
        unique_ids = list(dict.fromkeys(ids))
        for start in range(0, len(unique_ids), _VEC0_K_MAX):
            batch = unique_ids[start:start + _VEC0_K_MAX]
            rows = self._conn.execute(
                f"SELECT distance, node_id FROM {self._table}"  # noqa: S608
                " WHERE embedding MATCH ? AND k = ?"
                " AND node_id IN (SELECT value FROM json_each(?)) ORDER BY distance",
                [qser, len(batch), json.dumps(batch)],
            ).fetchall()
            if len(rows) != len(batch) or {row["node_id"] for row in rows} != set(batch):
                raise sqlite3.DatabaseError("cannot confirm KNN distance of the requested id")
            distances.update((row["node_id"], row["distance"]) for row in rows)
        return distances

    def _knn_matching(
        self,
        qvec: list[float],
        predicate: Callable[[dict[str, Any]], bool],
        n_results: int,
        partitions: list[str] | None,
    ) -> list[dict[str, Any]] | None:
        """Exact top ``n_results`` of the rows that pass ``predicate`` (#739).

        It reads the id, the partition (``pack_id``) value and the metadata of the rows whose
        partition value is in ``partitions`` (all rows when None) from the shadow tables, keeps
        the rows whose metadata passes ``predicate``, and runs one vec0 KNN restricted to their
        ids. The metadata is decoded as ``_knn`` decodes it, so a row
        that this returns passes the post-filter of ``query()`` too. Returns None when the
        table does not declare ``node_id TEXT PRIMARY KEY`` (the KNN id constraint and
        ``{table}_rowids.id`` need it) or ``_ann_layout`` cannot locate the columns.
        """
        conn = self._conn
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
            (self._table,),
        ).fetchone()
        if not re.search(r"\bnode_id\s+TEXT\s+PRIMARY\s+KEY\b", (row[0] if row else "") or "",
                         re.IGNORECASE):
            return None
        layout = self._ann_layout(conn)
        if layout is None:
            return None
        partition_column, metadata_column = layout
        if isinstance(predicate, _RowPredicate):
            # #810 HS1: the walk below reads every row, so the revision decisions come from the
            # set form once (design 5.3), not from one statement per block.
            predicate.judge.load_all()
        ids: list[str] = []
        # CROSS JOIN keeps this order, so SQLite tests the partition before it reads the metadata (#1307).
        cursor = conn.execute(
            f"SELECT r.id, a.{metadata_column}"  # noqa: S608
            f" FROM {self._table}_rowids r"
            f" CROSS JOIN {self._table}_chunks c ON c.chunk_id = r.chunk_id"
            f" CROSS JOIN {self._table}_auxiliary a ON a.rowid = r.rowid"
            + ("" if partitions is None else f" WHERE c.{partition_column} IN (SELECT value FROM json_each(?))"),
            () if partitions is None else (json.dumps(partitions),),
        )
        corrupt: list[str] = []
        while block := cursor.fetchmany(_VEC0_K_MAX):
            for node_id, raw in block:
                meta, failed = _decode_metadata(raw)
                if failed:
                    corrupt.append(node_id)
                if _matches(predicate, meta, node_id):
                    ids.append(node_id)
        _report_corrupt_ids(corrupt)
        # vec0 then reads the vectors of that pack only. More packs keep one KNN: a KNN for each
        # pack would put rows with the same distance in another order.
        return self._knn_of_ids(qvec, ids, n_results, partitions[0] if partitions and len(partitions) == 1 else None)

    def _knn_of_ids(
        self, qvec: list[float], ids: list[str], n_results: int, pack: str | None
    ) -> list[dict[str, Any]]:
        """Exact top ``n_results`` of the rows ``ids``. With ``pack``, all of them are in that pack."""
        if not ids:
            return []
        k = min(int(n_results), len(ids))
        found = self._conn.execute(
            f"SELECT node_id, distance, document, metadata FROM {self._table}"  # noqa: S608
            " WHERE embedding MATCH ? AND k = ? AND node_id IN (SELECT value FROM json_each(?))"
            f" AND distance <= ?{'' if pack is None else ' AND pack_id = ?'} ORDER BY distance",
            [self._serialize(qvec), k, json.dumps(ids), math.inf, *([] if pack is None else [pack])],
        ).fetchall()
        if len(found) != k:
            # NULL 거리만 빠진 경우와 ID 누락을 구분한다. 일반 길이 조회에는 추가 읽기가 없다.
            distances = self._knn_distances(qvec, ids)
            if set(distances) != set(ids) or len(found) != min(
                k, sum(distance is not None for distance in distances.values()),
            ):
                raise sqlite3.DatabaseError("restricted KNN returned fewer rows than matched ids")
        hits = [self._knn_row(r) for r in found]
        _report_corrupt_hits(hits)
        return hits

    # ------------------------------------------------------------------
    # The space of each row of the ANN cache (#1307)
    # ------------------------------------------------------------------

    def _fill_ann_spaces(self, cache: _AnnCache, limit: int | None, rows: Any = None) -> bool:
        """Read the spaces of ``rows`` (all rows when None) that ``cache`` does not have, ``limit``
        at most. Does it have all of them now?

        A query gives a limit, so no query pays for a whole table, and it does not wait for another
        thread that reads: it then takes the path without the spaces. A rowid keeps its space code
        when that is a space of the grammar (``replace_vector_metadata``), so any snapshot in
        which the row exists gives the same code.
        """
        import numpy as np

        rows = np.arange(len(cache.ids)) if rows is None else rows
        if cache.spaces[rows].all():
            return True
        if cache.meta_column is None or not self._ann_space_lock.acquire(blocking=limit is None):
            return False
        try:
            unknown = rows[cache.spaces[rows] == _SPACE_UNKNOWN][:limit]
            for start in range(0, len(unknown), _ANN_BLOCK_MAX):
                block = unknown[start:start + _ANN_BLOCK_MAX].tolist()
                rowids = cache.rowids[block].tolist()
                spaces = dict(self._conn.execute(
                    f"SELECT a.rowid, {_space_sql('a.' + cache.meta_column)} FROM {self._table}_auxiliary a"  # noqa: S608
                    " WHERE a.rowid IN (SELECT value FROM json_each(?))",
                    (json.dumps(rowids),),
                ).fetchall())
                cache.spaces[block] = [
                    _SPACE_READ if _is_revision(cache.ids[row])
                    else _SPACE_CODES.get(spaces.get(rowid), _SPACE_READ)
                    for row, rowid in zip(block, rowids)
                ]
        except sqlite3.Error as exc:
            logger.warning(
                "the spaces of the vector rows were not read, the metadata of each row decides: "
                "code=ann_spaces_failed type=%s",
                type(exc).__name__,
            )
            return False
        finally:
            self._ann_space_lock.release()
        return bool(cache.spaces[rows].all())

    @staticmethod
    def _wanted_rows(cache: _AnnCache, by_space: _SpaceFilter) -> Any:
        """The mask of the rows of ``cache`` that can pass ``by_space``."""
        import numpy as np

        packs = np.fromiter(
            (by_space.pack is None or by_space.pack({"pack_id": name}) for name in cache.pack_names),
            dtype=bool, count=len(cache.pack_names),
        )
        wanted = packs[cache.packs]
        return wanted if by_space.codes is None else wanted & np.isin(cache.spaces, by_space.codes)

    def _judged_rows(self, cache: _AnnCache, rows: Any, predicate: Callable[[dict[str, Any]], bool]) -> list[int]:
        """The rows of ``rows`` (each in ``_wanted_rows``) that pass ``predicate``. Only a row with
        ``_SPACE_READ`` needs a read of its metadata."""
        unsure = cache.spaces[rows] == _SPACE_READ
        if not unsure.any():
            return rows.tolist()
        read = rows[unsure]
        if isinstance(predicate, _RowPredicate):
            # The judge then knows each accepted revision, so a refused one costs no read.
            predicate.judge.load_all()
            read = read[[not _is_revision(cache.ids[i]) or predicate.judge.accepts(cache.ids[i])
                         for i in read.tolist()]]
        passed = set(self._matching_rows(cache, read, predicate))
        return [i for i, ask in zip(rows.tolist(), unsure.tolist()) if not ask or i in passed]

    def _judge(self, found: _SpaceRows, predicate: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
        """The rows of each pack that pass. The next step of the query does not read their metadata again (#1504)."""
        import numpy as np

        if not found.judged:
            found.by_pack = {pack: np.array(self._judged_rows(found.cache, rows, predicate), dtype=np.intp)
                             for pack, rows in found.by_pack.items()}
            found.judged = True
        return found.by_pack

    def _space_rows(self, packs: list[str], by_space: _SpaceFilter, many: int) -> _SpaceRows | None:
        """The rows of ``packs`` that can pass ``by_space``, or None when the ANN cache cannot tell.

        Only a cache that is there, or one that needs the changed rows only, is used: a query with
        few packs does not need the cache, so it does not start a full build or wait for another one.
        A filter without spaces needs the rows only when they are more than ``many`` (#1473). When the
        last cache had fewer, it gives None and does not read the rows that changed since.
        """
        import numpy as np

        if self._ann != "binary":
            return None
        state = None
        if not self._conn.in_transaction and (state := self._data_version()) is None:
            return None
        try:
            last = self._ann_base
            if by_space.codes is None and (last is None or last.packs is None
                                           or self._wanted_rows(last, by_space).sum() <= many):
                return None
            cache = self._get_ann_cache(full=False)
            if cache is None or cache.packs is None:
                return None
            code = {name: i for i, name in enumerate(cache.pack_names)}
            # A second pack test can leave out some of ``packs``. The KNN of the rows does not read those.
            asked = [pack for pack in packs if pack in code and (by_space.pack is None or by_space.pack({"pack_id": pack}))]
            owned = np.isin(cache.packs, [code[pack] for pack in asked])
            if by_space.codes is not None and not self._fill_ann_spaces(cache, _ANN_BLOCK_MAX, np.flatnonzero(owned)):
                return None
            rows = np.flatnonzero(owned & self._wanted_rows(cache, by_space))
            of_pack = cache.packs[rows]
            by_pack = {pack: rows[of_pack == code[pack]] for pack in packs if pack in code}
        except Exception as exc:
            logger.warning(
                "the rows of a scope were not found in the ANN cache, exact search serves the query: "
                "code=ann_space_rows_failed type=%s",
                type(exc).__name__,
            )
            return None
        return _SpaceRows(cache, by_pack, state, int(owned.sum()))

    def _knn_of_space(
        self, qvec: list[float], predicate: Callable[[dict[str, Any]], bool], n_results: int,
        matching: _SpaceRows, *, each: bool,
    ) -> list[dict[str, Any]] | None:
        """Exact top ``n_results`` of the rows ``matching``, or None when it cannot answer: the
        caller then reads the metadata.

        ``each`` runs one KNN for each pack, which reads the vectors of these packs only. It gives
        no answer when rows of two packs have the same distance, because their order comes from the
        KNNs of ``_exact_filtered``. It gives no answer when a row does not pass ``predicate`` either:
        the pack in its metadata can differ from its partition. Five-file mode also gives no answer when another connection
        committed since the rows were found (see ``_exact_filtered``).
        """
        cache = matching.cache
        try:
            ids = {pack: [cache.ids[i] for i in rows.tolist()] for pack, rows in self._judge(matching, predicate).items()}
            if not each and len(ids) > 1:
                ids = {None: [node_id for wanted in ids.values() for node_id in wanted]}
            found = [(row["distance"], pack, row) for pack, wanted in ids.items()
                     for row in self._knn_of_ids(qvec, wanted, n_results, pack)]
            found.sort(key=lambda hit: hit[0])
            reason = None
            # The row after the cut shows a tie there: when it is of another pack, its KNN gave it.
            if any(a[0] == b[0] and a[1] != b[1] for a, b in itertools.pairwise(found[:n_results + 1])):
                reason = "tie"
            elif matching.state is not None and matching.state != self._data_version():
                reason = "state_changed"
            elif not all(_matches(predicate, row["metadata"], row["id"]) for _distance, _pack, row in found):
                reason = "not_matching"
        except Exception as exc:
            reason = type(exc).__name__
        if reason is None:
            return [row for _distance, _pack, row in found[:n_results]]
        logger.info(
            "the KNN of a space did not answer, exact search serves the query: code=space_knn_unused reason=%s",
            reason,
        )
        return None

    def _knn_of_large_packs(
        self, qvec: list[float], predicate: Callable[[dict[str, Any]], bool], n_results: int,
        found: _SpaceRows, spaces: bool,
    ) -> list[dict[str, Any]] | None:
        """Top ``n_results`` of the rows ``found`` without a read of every vector (#1473).

        The int8 values of the cache rank all of them, and the first ``_refine_pool`` rows get their
        exact distance as in ``_knn_bit_rerank``. The sign bits do not choose candidates here: in a pack of
        similar rows they lose near ones. ``spaces`` says that the filter has a space.

        None means that the exact KNN of each pack must answer: a row that was not read can be as near as
        the last hit (the rows are too similar for int8 values), this step failed or came out short, or in
        five-file mode another connection committed.
        """
        import numpy as np

        cache = found.cache
        try:
            if not _product_declaration(self._conn, self._table):
                return None  # The distance of an external table can be another one than the cosine.
            rows = np.concatenate(list((self._judge(found, predicate) if spaces else found.by_pack).values()))
            if not spaces and isinstance(predicate, _RowPredicate):
                predicate.judge.load_all()
                ids = [cache.ids[i] for i in rows.tolist()]
                rows = rows[[not _is_revision(row_id) or predicate.judge.accepts(row_id) for row_id in ids]]
            some_out = spaces or len(rows) < found.size
            unread, pool = -np.inf, _refine_pool(n_results)
            if len(rows) > pool:  # Else every row that matches gets its exact distance.
                best = self._ann_best_cosines(cache, rows, qvec)
                order = np.argpartition(-best, pool)  # The row at ``pool`` is the best one that is not read.
                rows, unread = rows[order[:pool]], best[order[pool]]
            pack_of = {cache.ids[i]: cache.pack_names[cache.packs[i]] for i in rows.tolist()}
            hits, packs = self._ann_refine_exact(qvec, list(pack_of), False), list(found.by_pack)
            # The exact KNNs give rows with the same distance in the order of the packs. When some rows of the
            # packs do not match, ``_knn_matching`` can answer in place of them, in another order.
            hits.sort(key=lambda hit: (hit["distance"], packs.index(pack_of[hit["id"]])))
            kept = self._post_filter(hits, predicate, n_results)
            near = [(hit["distance"], pack_of[hit["id"]]) for hit in hits if kept and hit["distance"] <= kept[-1]["distance"]]
            if found.state is not None and found.state != self._data_version():
                reason = "state_changed"
            elif len(kept) < n_results and (unread > -np.inf or len(hits) < len(pack_of)):
                reason = "short"
            elif kept and 1 - kept[-1]["distance"] < unread:
                reason = "close"
            elif some_out and any(a[0] == b[0] and a[1] != b[1] for a, b in itertools.pairwise(near)):
                reason = "tie"
            else:
                return hits
        except Exception as exc:
            reason = type(exc).__name__
        logger.info("the rerank of large packs did not answer, exact search serves the query: "
                    "code=large_packs_unused reason=%s", reason)
        return None

    def _ann_best_cosines(self, cache: _AnnCache, rows: Any, qvec: list[float]) -> Any:
        """The cosine of each of ``rows`` by its int8 values, plus ``_INT8_ERROR`` (#1473). Its scale has no effect."""
        import numpy as np

        q = np.asarray(qvec, dtype=np.float32)
        q = q / (np.linalg.norm(q) or 1.0)
        best = np.empty(len(rows), dtype=np.float32)
        step = 256  # The float rows of a step then stay in the CPU cache (#1482).
        for start in range(0, len(rows), step):
            sub = cache.q8[cache.slots[rows[start:start + step]]].astype(np.float32)
            norm = np.sqrt(np.einsum("ij,ij->i", sub, sub))
            norm[norm == 0] = np.inf
            best[start:start + step] = (sub @ q + _INT8_ERROR) / norm
            del sub  # else it lives until the next step has made its own rows
        return best

    # ------------------------------------------------------------------
    # Binary 2-stage ANN (docs/vector-backends.md §4.1): in-process cache path
    # ------------------------------------------------------------------

    def _ann_cache_fresh(self, cache: _AnnCache) -> bool:
        """Is ``cache`` the current row set of the vector table on this connection? (#706)

        Two steps:

        1. ``PRAGMA data_version`` changes when ANOTHER connection commits.
           ``total_changes`` grows with every row this connection changes,
           including writes by other store objects on the same connection and
           rolled-back changes. When this thread's record names the same
           connection object, data_version, total_changes and cache serial, the
           earlier proof still holds: one PRAGMA, no other read.
        2. Otherwise compare the stamp ``(max(rowid), count(*))`` of
           ``{table}_rowids`` with the stamp of the build. The rowid column is
           AUTOINCREMENT, so within one table generation equal stamps mean the
           same rows: a row committed after the build has a larger rowid, and
           with the same max the current rows are a subset of the built rows,
           and the counts make the sets equal. A match renews the record.

        A table dropped and created again (``migrate_add_binary_quantization``,
        service stopped) is outside this proof.
        """
        conn = self._conn
        dv = conn.execute("PRAGMA data_version").fetchone()[0]
        changes = conn.total_changes
        seen = getattr(self._ann_seen, "record", None)
        if (
            seen is not None
            and seen[0] is conn
            and seen[1] == dv
            and seen[2] == changes
            and seen[3] == cache.serial
        ):
            return True
        stamp = tuple(
            conn.execute(f"SELECT max(rowid), count(*) FROM {self._table}_rowids").fetchone()
        )
        if stamp != cache.stamp:
            return False
        self._ann_seen.record = (conn, dv, changes, cache.serial)
        return True

    def _ann_layout(self, conn: Any, table: str | None = None) -> tuple[str, str] | None:
        """``_vec0_layout`` of this store's table, or of another ``vec0`` table of the same
        database (#920)."""
        return _vec0_layout(conn, table or self._table)

    def _quantize_rows(self, sub: Any) -> tuple[Any, Any, Any]:
        """Derive sign-bit packing + symmetric int8 quantization for a batch of
        raw float vectors (rows x dim). Split out of :meth:`_build_ann_cache`'s
        per-chunk loop — pure numpy math, no I/O, no cache-object mutation."""
        import numpy as np

        bits_sub = np.packbits(sub > 0, axis=1, bitorder="little")
        scale_sub = np.abs(sub).max(axis=1) / 127.0
        scale_sub[scale_sub == 0] = 1.0
        q8_sub = np.clip(np.round(sub / scale_sub[:, None]), -127, 127).astype(
            np.int8
        )
        return bits_sub, q8_sub, scale_sub

    def _ann_row_map(self, conn: Any) -> tuple[list[Any], dict[str, Any]]:
        """Every row of ``{table}_rowids`` in rowid order, and the cache fields made from it.

        A row is (rowid, id, chunk_id, chunk_offset) with the partition (``pack_id``) value after
        it when ``_ann_layout`` locates the columns (#705). vec0 rejects an UPDATE of a partition
        key column, and no code here rewrites it, so a rowid keeps its value. Without the columns
        the cache has no pack values (``packs is None``).
        """
        import numpy as np

        layout = self._ann_layout(conn)
        if layout is None:
            maps = conn.execute(
                f"SELECT rowid, id, chunk_id, chunk_offset FROM {self._table}_rowids"
                " ORDER BY rowid"
            ).fetchall()
        else:
            maps = conn.execute(
                f"SELECT r.rowid, r.id, r.chunk_id, r.chunk_offset, c.{layout[0]}"
                f" FROM {self._table}_rowids r"
                f" LEFT JOIN {self._table}_chunks c ON c.chunk_id = r.chunk_id"
                " ORDER BY r.rowid"
            ).fetchall()
        n = len(maps)
        packs = pack_names = meta_column = None
        if layout is not None:
            codes: dict[Any, int] = {}
            packs = np.fromiter(
                (codes.setdefault(m[4], len(codes)) for m in maps), dtype=np.int32, count=n
            )
            pack_names = list(codes)
            meta_column = layout[1]
        return maps, {
            "ids": [m[1] for m in maps],
            "rowids": np.fromiter((m[0] for m in maps), dtype=np.int64, count=n),
            "packs": packs, "pack_names": pack_names, "meta_column": meta_column,
            "stamp": (maps[-1][0] if n else None, n),
        }

    def _build_ann_cache(self) -> _AnnCache | None:
        """Build the ANN cache by reading vec0's shadow tables directly.

        vec0 stores float vectors as ~4MB chunk BLOBs in
        ``{table}_vector_chunks00`` (first vector column = ``embedding``; our
        DDL fixes the column order) and maps node_id → (chunk_id, chunk_offset)
        in ``{table}_rowids``. Reading chunks directly costs ~1.5s for 179k —
        the vtab full scan costs ~97s (per-row chunk materialisation), which is
        why the public path is bypassed here. Layout verified on 0.1.9;
        any mismatch raises and the caller falls back to exact search.

        Derives per row: sign bits (== vec_quantize_binary, see _sign_bits) and
        symmetric int8 quantization (scale = max|v|/127). The rows go to the ANN row file when
        this store may write one (#956), else to memory (~210MB at 179k×1024d with the spare rows
        of the buffer, a sixteenth, #820).
        """
        conn = self._conn
        maps, fields = self._ann_row_map(conn)
        if not maps:
            return _AnnCache(**fields)
        buffer, _, slots, unsaved = self._place_ann_rows(conn, maps)
        return _AnnCache(buffer=buffer, slots=slots, unsaved=unsaved, **fields)

    def _read_ann_rows(self, conn: Any, maps: list[Any], sink: AnnBuffer | AnnFileWriter) -> Any:
        """Read the float vectors of ``maps`` (rows of ``{table}_rowids``: rowid, id,
        chunk_id, chunk_offset, ...), append their quantized rows to ``sink`` chunk by chunk,
        and return the slot of each row in the order of ``maps``.

        Each chunk BLOB that holds a row of ``maps`` is read once. A missing chunk, a
        chunk size that is not a multiple of the dimension, or an offset outside the chunk
        raises RuntimeError. A failed read raises the driver's error.
        """
        import numpy as np

        slots = np.empty(len(maps), dtype=np.int64)
        by_chunk: dict[int, list[int]] = {}
        for pos, m in enumerate(maps):
            by_chunk.setdefault(m[2], []).append(pos)
        for cid, positions in by_chunk.items():
            blob = conn.execute(
                f"SELECT vectors FROM {self._table}_vector_chunks00"
                " WHERE rowid = ?",
                (cid,),
            ).fetchone()
            if blob is None:
                raise RuntimeError(f"ANN cache: missing vector chunk {cid}")
            arr = np.frombuffer(blob[0], dtype=np.float32)
            if arr.size % self._dim != 0:
                raise RuntimeError(
                    f"ANN cache: chunk {cid} size {arr.size} not divisible by "
                    f"dim {self._dim}"
                )
            arr = arr.reshape(-1, self._dim)
            off_idx = np.fromiter((maps[p][3] for p in positions), dtype=np.int64)
            if off_idx.min() < 0 or off_idx.max() >= len(arr):
                raise RuntimeError(f"ANN cache: chunk {cid} has no row at an offset of its rows")
            rowids = np.fromiter((maps[p][0] for p in positions), dtype=np.int64)
            start = sink.append(rowids, *self._quantize_rows(arr[off_idx]))
            slots[positions] = np.arange(start, start + len(positions))
        return slots

    # ------------------------------------------------------------------
    # ANN row file (#956, docs/issue-956-ann-cold-start.md)
    # ------------------------------------------------------------------

    def _ann_file_path(self) -> str | None:
        """Path of the ANN row file, or None for a DB that no other connection can open and on a
        platform without ``os.pwrite``. SQLite ignores the case of a table name, so the path does too."""
        if self._private_db or not hasattr(os, "pwrite"):
            return None
        return f"{self._db_path}.{self._table.lower()}.anncache"

    def _ann_lineage(self, conn: Any) -> AnnLineage:
        """The current DB state as the row file records it.

        The sequence is that of the AUTOINCREMENT rowid of ``{table}_rowids``. It never decreases
        within one history, and a rowid below it is never given to another row. So the rows of a
        file are current when the DB continues the state that the file names. Raises ``OSError``
        when the name now leads to another file than the one that this store opened.
        """
        inode = os.stat(self._db_path).st_ino
        if inode != self._ann_db_inode:
            raise OSError("the DB file was replaced")
        row = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = ? COLLATE NOCASE", (f"{self._table}_rowids",)
        ).fetchone()
        schema = conn.execute("PRAGMA main.schema_version").fetchone()[0]
        return AnnLineage(inode, int(row[0]) if row is not None else 0, int(schema))

    def _drop_ann_file(self, path: str, reason: str) -> None:
        """Remove a row file that must not be used. Fixed reason codes only."""
        if discard_ann_file(path):
            logger.warning("SqliteVecStore: ANN row file discarded: code=ann_file_discarded reason=%s", reason)
        else:
            logger.error(
                "SqliteVecStore: ANN row file must be deleted by hand: code=ann_file_discard_failed reason=%s",
                reason,
            )

    def _discard_foreign_ann_file(self) -> None:
        """At open, remove a row file that this DB does not continue.

        After a restore into the same file the sequence of the DB is below that of the file, until
        new writes pass it and the difference is gone. Product code opens the store before it writes
        vectors, so the check runs in time. It runs for every ``ann`` setting, because each of them can write.
        """
        path = self._ann_file_path()
        if path is None:
            return
        try:
            self._ann_db_inode = os.stat(self._db_path).st_ino
            remove_stale_tmp(path)
            saved = ann_file_lineage(path)  # before the DB read: the DB is never older than its file
            if saved is None:
                return
            current = self._ann_lineage(self._conn)
            reason = None if self._continues(saved, current) else "lineage"
        except AnnFileError as exc:
            reason = exc.reason
        except (ValueError, OSError, sqlite3.Error) as exc:
            reason = type(exc).__name__
        if reason is not None:
            self._drop_ann_file(path, reason)

    @staticmethod
    def _continues(saved: AnnLineage, current: AnnLineage) -> bool:
        return (
            saved.inode == current.inode and saved.schema == current.schema
            and saved.sequence <= current.sequence
        )

    def _load_ann_cache(self) -> _AnnCache | None:
        """The cache of the current rows, made from the row file and the rows it lacks (#956).

        Everything but the quantized rows comes from the DB. The rows of the file are used when the
        DB continues the state of the file (``_continues``) and every row that both have carries the
        same sign bits. Other sign bits mean another history, and then no row of the file is
        trusted. Returns None when there is no usable file; the caller then takes a full build.
        """
        import numpy as np

        path = self._ann_file_path()
        if path is None or not self._has_bit_column:
            return None
        conn = self._conn
        try:
            if not self._rowids_autoincrement(conn) or not self._ann_bit_layout_ok(conn):
                return None
            try:
                opened = open_ann_file(
                    path, self._dim, lambda saved: self._continues(saved, self._ann_lineage(conn))
                )
            except ValueError as exc:
                reason = exc.reason if isinstance(exc, AnnFileError) else type(exc).__name__
                if reason != "lineage":
                    self._drop_ann_file(path, reason)
                # Else the file can be newer than the snapshot of this query: another process has
                # just written it. The check at open has removed the file of another history.
                return None
            if opened is None:
                return None
            buffer, saved_rowids = opened
            maps, fields = self._ann_row_map(conn)
            slots = self._find_saved_slots(fields["rowids"], saved_rowids)
            if not self._saved_bits_match(conn, maps, slots, buffer):
                self._drop_ann_file(path, "sign_bits")
                return None
            known = slots >= 0
            if not known.any():
                return None
            missing = [maps[i] for i in np.nonzero(~known)[0].tolist()]
            buffer, slots[known], slots[~known], unsaved = self._place_ann_rows(
                conn, missing, buffer, slots[known], fields["rowids"][known]
            )
        except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as exc:
            # The full build reads the same state again and raises when the fault is in the DB.
            logger.warning(
                "SqliteVecStore: ANN row file not used, full build follows: code=ann_file_unusable type=%s",
                type(exc).__name__,
            )
            return None
        return _AnnCache(buffer=buffer, slots=slots, unsaved=unsaved, **fields)

    @staticmethod
    def _find_saved_slots(rowids: Any, saved_rowids: Any) -> Any:
        """The slot of each rowid in the file, or -1."""
        import numpy as np

        order = np.argsort(saved_rowids, kind="stable")
        pos = np.minimum(np.searchsorted(saved_rowids, rowids, sorter=order), len(order) - 1)
        slots = order[pos]
        return np.where(saved_rowids[slots] == rowids, slots, -1)

    def _saved_bits_match(self, conn: Any, maps: list[Any], slots: Any, buffer: AnnBuffer) -> bool:
        """Do all rows that the file has carry the sign bits that the DB stores for them?

        Reads ``{table}_vector_chunks01`` (``embedding_bit``), a 32nd of the float vectors.
        """
        import numpy as np

        width = self._dim // 8
        by_chunk: dict[int, list[int]] = {}
        for pos in np.nonzero(slots >= 0)[0].tolist():
            by_chunk.setdefault(maps[pos][2], []).append(pos)
        for cid, positions in by_chunk.items():
            blob = conn.execute(
                f"SELECT vectors FROM {self._table}_vector_chunks01 WHERE rowid = ?", (cid,)  # noqa: S608
            ).fetchone()
            if blob is None or len(blob[0]) % width:
                raise RuntimeError(f"ANN cache: unreadable bit chunk {cid}")
            stored = np.frombuffer(blob[0], dtype=np.uint8).reshape(-1, width)
            offsets = np.fromiter((maps[p][3] for p in positions), dtype=np.int64)
            if offsets.min() < 0 or offsets.max() >= len(stored):
                raise RuntimeError(f"ANN cache: bit chunk {cid} has no row at an offset of its rows")
            if not np.array_equal(stored[offsets], buffer.bits[slots[positions]]):
                return False
        return True

    def _place_ann_rows(
        self, conn: Any, new_maps: list[Any], buffer: AnnBuffer | None = None, kept: Any = None,
        kept_rowids: Any = None, unsaved: frozenset[int] = frozenset(),
    ) -> tuple[AnnBuffer, Any, Any, frozenset[int]]:
        """Give every row of a new cache a slot. Returns ``(buffer, slots of the kept rows, slots of
        the new rows, unsaved chunk ids)``.

        ``kept`` are slots of ``buffer`` that stay in use. The new rows are read from the float
        chunks into the free slots of ``buffer``. When ``_ann_buffer_due`` asks for a new buffer,
        the kept rows are copied into it first. The new buffer is a row file when this store may
        write one, else memory. No slot in use is written, so a query that still reads an older
        cache is not affected.
        """
        import numpy as np

        kept_n = 0 if kept is None else len(kept)
        total = kept_n + len(new_maps)
        unsaved = unsaved | {m[2] for m in new_maps}
        if kept is None:
            kept = np.empty(0, dtype=np.int64)
        if buffer is not None and not self._ann_buffer_due(conn, buffer, total, len(new_maps), unsaved):
            return buffer, kept, self._read_ann_rows(conn, new_maps, buffer), unsaved

        # In slot order: neighbours in the old file are rows of one vector chunk.
        order = np.argsort(kept, kind="stable")

        def fill(sink: AnnBuffer | AnnFileWriter) -> tuple[Any, Any]:
            moved = np.empty(kept_n, dtype=np.int64)
            for i in range(0, kept_n, _ANN_COPY_ROWS):
                rows = order[i:i + _ANN_COPY_ROWS]
                source = kept[rows]
                start = sink.append(
                    kept_rowids[rows], buffer.bits[source], buffer.q8[source], buffer.scale[source]
                )
                moved[rows] = np.arange(start, start + len(rows))
            return moved, self._read_ann_rows(conn, new_maps, sink)

        if self._ann_file_wanted(total):
            writer = None
            try:
                lineage = self._ann_lineage(conn)
                mode = stat.S_IMODE(os.stat(self._db_path).st_mode)
                writer = AnnFileWriter(self._ann_file_path(), total, self._dim, mode=mode, lineage=lineage)
                moved, added = fill(writer)
                return writer.finish(), moved, added, frozenset()
            except OSError as exc:
                self._ann_file_failed = True
                logger.warning(
                    "SqliteVecStore: ANN row file not written, rows stay in memory: "
                    "code=ann_file_write_failed type=%s",
                    type(exc).__name__,
                )
            finally:
                if writer is not None:
                    writer.close()
        memory = AnnBuffer.in_memory(total, self._dim)
        moved, added = fill(memory)
        return memory, moved, added, unsaved

    def _ann_file_wanted(self, rows: int) -> bool:
        return (
            rows >= self._ANN_FILE_MIN_ROWS and not self._ann_file_failed and self._ann_file_path() is not None
        )

    def _ann_buffer_due(
        self, conn: Any, buffer: AnnBuffer, total: int, added: int, unsaved: frozenset[int]
    ) -> bool:
        """Must the rows move to a new buffer? Yes when the free slots are too few, when more slots
        are dead than live, or when the row file lacks rows of too many chunks. The last rule
        limits what the next start reads for writes up to the last query."""
        if buffer.capacity - buffer.used < added or buffer.used > 2 * max(total, _ANN_SPARE_FLOOR):
            return True
        if len(unsaved) <= _ANN_STALE_MIN or not self._ann_file_wanted(total):
            return False
        chunks = conn.execute(f"SELECT count(*) FROM {self._table}_chunks").fetchone()[0]  # noqa: S608
        return len(unsaved) > chunks // _ANN_STALE_SHARE

    def _rowids_autoincrement(self, conn: Any) -> bool:
        """Is the rowid of ``{table}_rowids`` AUTOINCREMENT? The incremental update needs
        it: a row committed after the base was built must have a larger rowid (#706, #820)."""
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
            (f"{self._table}_rowids",),
        ).fetchone()
        sql = (row[0] if row else "") or ""
        return re.search(
            r"\browid\s+INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", sql, re.IGNORECASE
        ) is not None

    def _vector_columns(self, conn: Any) -> list[tuple[str, str, int] | None]:
        """The vector columns of the vec0 declaration as ``(name, element type, dimension)``, in
        declaration order. vec0 numbers ``{table}_vector_chunksNN`` in this order. None stands for a
        column whose spelling is not understood (a quoted name, say)."""
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
            (self._table,),
        ).fetchone()
        match = re.search(_VEC0_USING + r"(.*)\)\s*$", (row[0] if row else "") or "",
                          re.IGNORECASE | re.DOTALL)
        columns: list[tuple[str, str, int] | None] = []
        for column in match.group(1).split(",") if match is not None else ():
            # Only vector columns have a `[N]` type.
            if re.search(r"\[\s*\d+\s*\]", column) is None:
                continue
            vector = re.match(r"\s*(\w+)\s+(\w+)\s*\[\s*(\d+)\s*\]", column)
            columns.append(vector and (vector.group(1), vector.group(2).lower(), int(vector.group(3))))
        return columns

    def _ann_vector_layout_ok(self, conn: Any) -> bool:
        """Is the first vector column of the vec0 declaration ``embedding float[dim]``?

        ``_read_ann_rows`` reads ``{table}_vector_chunks00`` as float vectors of the
        configured dimension. When the declaration differs, the full build reads other
        values, and an update would keep the base values instead (#820). vec0 accepts aliases
        for each element type (for example `f32` and `float32` for float, `i8` for int8).
        """
        first = next(iter(self._vector_columns(conn)), None)
        return first in [("embedding", kind, self._dim) for kind in ("float", "f32", "float32")]

    def _ann_bit_layout_ok(self, conn: Any) -> bool:
        """Is ``{table}_vector_chunks01`` the ``embedding_bit`` column of the configured dimension?
        ``_saved_bits_match`` reads it (#956)."""
        columns = self._vector_columns(conn)
        return (
            self._ann_vector_layout_ok(conn)
            and len(columns) > 1
            and columns[1] == ("embedding_bit", "bit", self._dim)
        )

    def _skip_ann_update(self, reason: str) -> None:
        """Log why the incremental update gives way to a full build. Fixed codes only."""
        logger.info(
            "SqliteVecStore: ANN cache incremental update skipped, full build follows: "
            "code=ann_update_fallback reason=%s",
            reason,
        )

    def _update_ann_cache(self, base: _AnnCache) -> _AnnCache | None:
        """The cache of the current rows, made from ``base`` and the rows changed since (#820).

        Returns None, after a log line with a fixed reason code, when a premise of the update
        does not hold; the caller then takes a full build. When it returns a cache, every
        field equals what ``_build_ann_cache`` reads from the same state.

        Premises:

        - ``base`` is the last installed cache. The caller's read state is not older than
          the state of ``base`` (see ``_get_ann_cache``).
        - The rowid of ``{table}_rowids`` is AUTOINCREMENT. So a row committed after
          ``base`` has a rowid above ``base.stamp[0]``, and a lower rowid is a row of
          ``base``.
        - The vector and the partition value of a rowid do not change. This store and the
          pack move write vectors only by DELETE and INSERT. vec0 rejects an UPDATE of the
          partition key. An in-place UPDATE of ``embedding`` outside these paths is not
          supported (docs/vector-backends.md).
        - A rowid with a space of the grammar keeps that space (``replace_vector_metadata``, #1307).

        Steps:

        1. Compare the table declaration with ``base``, and read the current stamp.
        2. Read the new rows. When the count shows a deletion, list the current rowids at
           or below the base maximum, and keep those rows of ``base``.
        3. Read and quantize the new rows with the code of the full build, into free slots
           (``_place_ann_rows``). Kept rows keep their slots.
        4. Number the partition codes in rowid order of first appearance, as the full
           build does. Check the result against the stamp.

        No slot that a cache uses is written.
        """
        import numpy as np

        conn = self._conn
        table = self._table
        if base.buffer is None or not base.ids:
            return self._skip_ann_update("empty_base")
        layout = self._ann_layout(conn)
        if (layout is None) != (base.packs is None) or (
            layout is not None and layout[1] != base.meta_column
        ):
            return self._skip_ann_update("layout_changed")
        if not self._ann_vector_layout_ok(conn):
            return self._skip_ann_update("vector_layout")
        if not self._rowids_autoincrement(conn):
            return self._skip_ann_update("not_autoincrement")
        base_max, base_n = base.stamp
        max_rowid, count = conn.execute(
            f"SELECT max(rowid), count(*) FROM {table}_rowids"  # noqa: S608
        ).fetchone()
        if count == 0:
            return self._skip_ann_update("empty_table")
        if max_rowid < base_max:
            # Not needed for equality: the rowid check below would keep the update correct.
            # A full build here also covers a table created again with a new rowid sequence,
            # which is outside the #706 proof. The cost is one full build after the newest
            # rows are deleted.
            return self._skip_ann_update("stamp_regressed")
        if (max_rowid, count) == base.stamp:
            # The same stamp means the same rows (`_ann_cache_fresh`): a dropped cache after a
            # write that changed no vector row, or after a rollback.
            return base
        if layout is None:
            new_maps = conn.execute(
                f"SELECT rowid, id, chunk_id, chunk_offset FROM {table}_rowids"  # noqa: S608
                " WHERE rowid > ? ORDER BY rowid",
                (base_max,),
            ).fetchall()
        else:
            new_maps = conn.execute(
                f"SELECT r.rowid, r.id, r.chunk_id, r.chunk_offset, c.{layout[0]}"  # noqa: S608
                f" FROM {table}_rowids r"
                f" LEFT JOIN {table}_chunks c ON c.chunk_id = r.chunk_id"
                " WHERE r.rowid > ? ORDER BY r.rowid",
                (base_max,),
            ).fetchall()
        added = len(new_maps)
        kept = count - added
        keep_idx = None
        if kept != base_n:
            current = np.fromiter(
                (r[0] for r in conn.execute(
                    f"SELECT rowid FROM {table}_rowids WHERE rowid <= ? ORDER BY rowid",  # noqa: S608
                    (base_max,),
                )),
                dtype=np.int64,
            )
            keep_idx = np.searchsorted(base.rowids, current)
            if len(current) and (
                int(keep_idx.max()) >= base_n
                or not np.array_equal(base.rowids[keep_idx], current)
            ):
                return self._skip_ann_update("unknown_rowid")
            kept = len(current)
        names = list(base.pack_names) if base.pack_names is not None else []
        if layout is not None and not all(
            value is None or type(value) is str
            for value in itertools.chain(names, (m[4] for m in new_maps))
        ):
            # Codes are dict keys; non-text values (1 and 1.0 and True are one key) could
            # number differently from the full build after a deletion.
            return self._skip_ann_update("pack_value_type")

        kept_slots = base.slots if keep_idx is None else base.slots[keep_idx]
        kept_rowids = base.rowids if keep_idx is None else base.rowids[keep_idx]
        try:
            buffer, kept_slots, new_slots, unsaved = self._place_ann_rows(
                conn, new_maps, base.buffer, kept_slots, kept_rowids, base.unsaved
            )
        except (RuntimeError, TypeError, ValueError, sqlite3.Error):
            # A chunk that cannot be read or parsed. The full build reads every chunk again
            # in the same read state, and raises in turn when the fault is still there.
            return self._skip_ann_update("vector_chunk")

        new_rowids = np.fromiter((m[0] for m in new_maps), dtype=np.int64, count=added)
        rowids = np.concatenate([kept_rowids, new_rowids])
        ids = list(base.ids) if keep_idx is None else [base.ids[i] for i in keep_idx.tolist()]
        ids.extend(m[1] for m in new_maps)
        if len(rowids) != count or int(rowids[-1]) != max_rowid:
            return self._skip_ann_update("stamp_mismatch")
        packs = pack_names = None
        if layout is not None:
            codes = {name: code for code, name in enumerate(names)}
            new_codes = np.fromiter(
                (codes.setdefault(m[4], len(codes)) for m in new_maps), dtype=np.int32, count=added
            )
            kept_codes = base.packs if keep_idx is None else base.packs[keep_idx]
            combined = np.concatenate([kept_codes, new_codes])
            extended = list(codes)
            # Renumber by first appearance in rowid order, as `_build_ann_cache` does.
            uniq, first, inverse = np.unique(combined, return_index=True, return_inverse=True)
            order = np.argsort(first, kind="stable")
            rank = np.empty(len(uniq), dtype=np.int32)
            rank[order] = np.arange(len(uniq), dtype=np.int32)
            packs = rank[inverse.reshape(-1)].astype(np.int32, copy=False)
            pack_names = [extended[int(code)] for code in uniq[order]]
        kept_spaces = base.spaces if keep_idx is None else base.spaces[keep_idx]
        return _AnnCache(
            ids=ids, rowids=rowids, packs=packs, pack_names=pack_names,
            meta_column=base.meta_column, stamp=(max_rowid, count), buffer=buffer,
            slots=np.concatenate([kept_slots, new_slots]), unsaved=unsaved,
            spaces=np.concatenate([kept_spaces, np.zeros(added, dtype=np.uint8)]),
        )

    def _invalidate_ann_after_write(self) -> None:
        """Drop the ANN cache after a vector write, once the write is committed.

        In a single-file unit of work the commit happens later, so the drop runs as a
        post-commit callback (not called on rollback). Dropping before the commit would let a
        concurrent query rebuild the cache from the pre-commit snapshot and keep it.

        The drop keeps ``_ann_base``: the next build updates it with the changed rows
        (#820, ``_update_ann_cache``).
        """
        shared = self._shared
        if shared is not None and shared.in_unit_of_work:
            shared.after_commit(self._drop_ann_cache)
        else:
            self._drop_ann_cache()

    def _drop_ann_cache(self) -> None:
        with self._ann_epoch_lock:
            self._ann_cache = None
            self._ann_epoch += 1

    def _get_ann_cache(self, *, full: bool = True) -> _AnnCache | None:
        # The epoch must be read before any database read of this query's snapshot:
        # `_ann_cache_fresh` (cache present) or `_build_ann_cache` (cache absent) pins it.
        # The install count is read here too (#707): it is not a database read.
        epoch = self._ann_epoch
        installs = self._ann_installs
        try:
            return self._obtain_ann_cache(epoch, installs, full)
        except Exception:
            # A failure gives no cache or base to trust, so the next build reads every row (#820).
            # A cache installed by another query since this one started stays. The epoch does not
            # change: no row changed, so a build that runs now may still install its cache (#741).
            with self._ann_epoch_lock:
                if self._ann_installs == installs:
                    self._ann_cache = None
                    self._ann_base = None
            raise

    def _obtain_ann_cache(self, epoch: int, installs: int, full: bool) -> _AnnCache | None:
        """The body of ``_get_ann_cache`` after it read ``epoch`` and ``installs``.

        Without ``full`` it returns None where it would wait, load the row file or build (#1307)."""
        cache = self._ann_cache
        if cache is not None and self._ann_cache_fresh(cache):
            return cache
        if not full and self._ann_cache_lock.locked():
            return None
        with self._ann_cache_lock:
            cache = self._ann_cache
            if cache is not None and self._ann_cache_fresh(cache):
                return cache
            if self._ann_epoch != epoch:
                # The epoch changed after this query read it, so the install check would refuse
                # any cache that this query builds now. If a cache was present, the freshness
                # check above has also pinned a stale snapshot. Take the exact path, so that
                # each waiting query does not repeat a refused build.
                self._log_ann_contended("epoch")
                return None
            if self._ann_installs != installs:
                # Another query installed a cache while this one waited, and no fresh cache is
                # here for this query's snapshot: the installed cache belongs to another
                # snapshot, or a failure has cleared it since. Do not build: this query may
                # hold an older snapshot and would replace the newer cache. Take the exact path.
                self._log_ann_contended("install")
                return None
            t0 = time.perf_counter()
            loaded = False
            # The base was installed before this query read `installs` (the count has not
            # changed since), so its read state is not newer than this query's snapshot,
            # which is pinned after that read. `_update_ann_cache` relies on this.
            base = self._ann_base
            conn = self._conn
            # Five-file mode reaches here outside a transaction. All reads of the update and
            # of the full build then share one read transaction of their own (#820). It
            # starts after the epoch read above. Single-file mode is already inside the
            # query's snapshot.
            own_snapshot = not conn.in_transaction
            try:
                # Inside the try: BEGIN can raise after it opened the transaction (#705).
                if own_snapshot:
                    conn.execute("BEGIN")
                cache = self._update_ann_cache(base) if base is not None else None
                updated = cache is not None
                if updated:
                    added = int((cache.rowids > base.stamp[0]).sum())
                    removed = len(base.ids) - (len(cache.ids) - added)
                else:
                    # Release the base before the full build, so that its arrays are not
                    # held while the new ones are allocated (the installed cache can still
                    # hold them).
                    base = None
                    with self._ann_epoch_lock:
                        self._ann_base = None
                    if not full:
                        return None
                    cache = self._load_ann_cache()
                    loaded = cache is not None
                    if not loaded:
                        cache = self._build_ann_cache()
            finally:
                if own_snapshot:
                    self.end_read(conn)
            with self._ann_epoch_lock:
                if self._ann_epoch == epoch:
                    self._ann_cache = cache
                    self._ann_base = cache
                    self._ann_installs += 1
            if cache is not None and updated:
                logger.info(
                    "SqliteVecStore: ANN cache updated: code=ann_cache_updated vectors=%d "
                    "added=%d removed=%d seconds=%.3f",
                    len(cache.ids),
                    added,
                    removed,
                    time.perf_counter() - t0,
                )
            elif cache is not None and loaded:
                logger.info(
                    "SqliteVecStore: ANN cache loaded: code=ann_cache_loaded vectors=%d seconds=%.3f",
                    len(cache.ids),
                    time.perf_counter() - t0,
                )
            elif cache is not None:
                logger.info(
                    "SqliteVecStore: ANN cache built — %d vectors in %.1fs",
                    len(cache.ids),
                    time.perf_counter() - t0,
                )
            return cache

    @staticmethod
    def _log_ann_contended(reason: str) -> None:
        """Log that a concurrent write or build sends this query to the exact path (#742)."""
        logger.info(
            "ANN cache changed while the query waited, exact search serves the query: "
            "code=ann_cache_contended reason=%s",
            reason,
        )

    def _knn_bit_rerank(
        self,
        qvec: list[float],
        coarse_k: int,
        n_results: int,
        *,
        pack_scope: frozenset[str] | None = None,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
        scope_pack_only: bool = False,
        by_space: _SpaceFilter | None = None,
    ) -> list[dict[str, Any]] | None:
        """Binary 2-stage KNN (docs/vector-backends.md §4.1) over the in-process cache.

        1. candidates : hamming(sign(qvec), bit matrix) via numpy
           XOR+bitwise_count (~16ms at 179k).
           - no ``pack_scope`` (global query) → the top ``coarse_k`` rows.
           - ``pack_scope`` (large-scope query, #705) → ``_scoped_candidates``:
             rows of the scope that match the filter, in hamming order, at
             least ``coarse_k`` of them when that many exist. The filter is
             checked BEFORE the rerank budget, so rows that the post-filter in
             ``query()`` would drop do not take candidate places.
        2. rerank : int8-dequantized cosine over the candidates (RAM),
           keep the top R = max(3n, n+20).
        3. refine : EXACT float cosine + document/metadata for those R rows
           (``_ann_refine_exact``, see ``_chunk_points`` for the cost). Returned
           distances are exact — same contract as :meth:`_knn`.

        Returns None when the cache failed or changed while the query waited, when
        the candidate stage failed, or when candidates dropped out in the refine step
        and other matching rows can replace them → caller uses the exact path. Each
        case logs one line with a fixed code (#742). A candidate-stage failure keeps the cache: global
        queries still use it. ``query()`` applies the full filter to the result
        rows in every case (#671 I4); the candidate stage only decides recall
        and speed. Candidates the first stage misses cannot be recovered; int8
        rerank displacement is absorbed by the 3n refinement pool (measured:
        exact top-10 stays within the int8 top-30 on real data).
        """
        try:
            cache = self._get_ann_cache()
        except Exception as exc:
            # `_get_ann_cache` has dropped the cache. The log carries no exception text (#741).
            logger.warning(
                "ANN cache failed, exact search serves the query: code=ann_cache_failed type=%s",
                type(exc).__name__,
            )
            return None
        if cache is None:
            return None
        if len(cache.ids) == 0:
            return []

        ham = self._ann_hamming(cache, qvec)
        if pack_scope is None:
            cand = self._ann_coarse_candidates(ham, coarse_k)
        else:
            try:
                cand = self._scoped_candidates(
                    cache, ham, pack_scope, predicate, coarse_k, pack_only=scope_pack_only,
                    by_space=by_space,
                )
            except Exception as exc:
                # The cache stays: this failure concerns the scoped candidate stage only. The
                # log carries a fixed code and the exception type, not the exception text
                # (docs/observability-rules.md).
                logger.warning(
                    "scoped ANN candidate stage failed, exact search serves the query: "
                    "code=ann_scope_candidates_failed type=%s",
                    type(exc).__name__,
                )
                return None
            if len(cand) == 0:
                return []
        refine_ids = self._ann_rerank_candidates(cache, cand, qvec, n_results)
        rows = self._ann_refine_exact(qvec, refine_ids)
        kept = len(self._post_filter(rows, predicate, n_results))
        if (
            kept < n_results
            and (len(refine_ids) < len(cand) or len(cand) >= coarse_k)
            and n_results <= _VEC0_K_MAX
        ):
            # Candidates dropped out: a NULL distance (#768), or a row that another connection
            # deleted or moved out of the filter since the candidate stage (five-file mode). Matching
            # rows can lie behind the pool or behind the candidate budget, so the result can miss
            # them (#742). Without such rows the short result is the answer. The exact path cannot
            # serve a request above `_VEC0_K_MAX` rows.
            logger.info(
                "ANN candidates dropped out and left the result short, exact search serves the "
                "query: code=ann_result_short"
            )
            return None
        return rows

    def _scoped_candidates(
        self,
        cache: _AnnCache,
        ham: Any,
        pack_scope: frozenset[str],
        predicate: Callable[[dict[str, Any]], bool] | None,
        budget: int,
        *,
        pack_only: bool,
        by_space: _SpaceFilter | None = None,
    ) -> Any:
        """Candidate rows (indices into ``cache``) of a large-scope query (#705).

        Scope rows are the rows whose cached partition value is in
        ``pack_scope``. The partition value of a rowid does not change (see
        ``_build_ann_cache``), but a row written outside this store can carry a
        partition value that differs from its metadata ``pack_id``; such a row
        can be judged differently here than in the post-filter, which costs
        recall only.

        - ``pack_only`` (the whole filter reads only ``pack_id``): a scope value
          stays if it passes every pack test. The result is the top ``budget`` of the
          remaining rows by hamming distance. No database read. With a prefix-only
          row predicate, the walk below also drops the revision rows by id and
          reads further blocks for them: a scope before the first recorded version
          can hold more revision rows than the budget (#1016).
        - ``by_space`` (the whole filter reads only ``pack_id`` and ``space``, #1307) when the cache
          knows the space of every scope row: the same walk, but it reads the metadata of the rows
          with ``_SPACE_READ`` only. So the candidates are the same.
        - otherwise: walk the scope rows in hamming order in blocks (the first
          ``budget`` rows, then blocks of twice the previous size, at most
          ``_ANN_BLOCK_MAX``). ``_matching_rows`` reads the metadata of a block by
          rowid from ``{table}_auxiliary``, and ``predicate`` (the full filter
          of the post-filter) judges each row. The walk stops when ``budget``
          rows matched or the scope rows are used up. Every matching row of the
          blocks read is a candidate. A row deleted since the build has no
          metadata row and drops out.

        Raises when the cache has no pack values or no metadata column; the
        caller then takes the exact path.
        """
        import numpy as np

        if cache.packs is None or cache.pack_names is None:
            raise RuntimeError("the ANN cache has no partition values")
        budget = max(int(budget), 1)
        # #810 HS1: a prefix-only row predicate (no version in the scope) keeps the pack-only
        # path. Its pack test is the base predicate, and the walk below drops the revision ids.
        prefix_only = isinstance(predicate, _RowPredicate) and predicate.prefix_only
        pack_test = predicate.base if isinstance(predicate, _RowPredicate) else predicate
        keep = np.fromiter(
            (
                value in pack_scope
                and (not pack_only or pack_test is None or pack_test({"pack_id": value}))
                for value in cache.pack_names
            ),
            dtype=bool,
            count=len(cache.pack_names),
        )
        scoped = np.nonzero(keep[cache.packs])[0] if len(keep) else np.empty(0, dtype=np.int64)
        wanted = None
        if by_space is not None and self._fill_ann_spaces(cache, _ANN_BLOCK_MAX, scoped):
            wanted = self._wanted_rows(cache, by_space)
        if len(scoped) > budget:
            part = np.argpartition(ham[scoped], budget - 1)
            block, rest = scoped[part[:budget]], scoped[part[budget:]]
        else:
            block, rest = scoped, scoped[:0]
        by_id = pack_only and prefix_only
        if predicate is None or (pack_only and not by_id):
            return block
        if isinstance(predicate, _RowPredicate):
            # #810 HS1: the set form of the scope's accepted revision rows (design 6.1).
            predicate.judge.load_all()
        if not by_id and cache.meta_column is None:
            raise RuntimeError("the ANN cache has no metadata column")
        matched: list[int] = []
        ordered = None
        offset = 0
        size = len(block)
        while True:
            if by_id:
                matched.extend(i for i in block.tolist() if not _is_revision(cache.ids[i]))
            elif wanted is not None:
                matched.extend(self._judged_rows(cache, block[wanted[block]], predicate))
            else:
                matched.extend(self._matching_rows(cache, block, predicate))
            if len(matched) >= budget:
                break
            if ordered is None:
                # A distance is at most the dimension. numpy sorts 16-bit keys in linear time.
                ordered = rest[np.argsort(ham[rest].astype(np.uint16), kind="stable")]
            if offset >= len(ordered):
                break
            size = min(max(size, 1) * 2, _ANN_BLOCK_MAX)
            block = ordered[offset:offset + size]
            offset += len(block)
        return np.array(matched, dtype=np.int64)

    def _matching_rows(
        self, cache: _AnnCache, block: Any, predicate: Callable[[dict[str, Any]], bool]
    ) -> list[int]:
        """Rows of ``block`` (indices into ``cache``) whose stored metadata passes ``predicate``.

        Each statement reads the metadata of at most ``_ANN_BLOCK_MAX`` rows by rowid. The
        rowids are bound as one JSON array, so a statement is not limited by the
        bind-variable cap. All chunks of one block read the same commit state: single-file
        mode is already inside the query's read snapshot, and five-file mode wraps two or
        more chunks in one read transaction of its own (#705). Five-file mode reaches this
        only on a connection without an open transaction (see ``query``).
        """
        if len(block) == 0:
            return []
        rowids = cache.rowids[block].tolist()
        conn = self._conn
        sql = (
            f"SELECT rowid, {cache.meta_column} FROM {self._table}_auxiliary"  # noqa: S608
            " WHERE rowid IN (SELECT value FROM json_each(?))"
        )
        chunks = [rowids[i:i + _ANN_BLOCK_MAX] for i in range(0, len(rowids), _ANN_BLOCK_MAX)]
        own_snapshot = len(chunks) > 1 and not conn.in_transaction
        metadata: dict[int, Any] = {}
        try:
            # Inside the try: BEGIN can raise after it opened the transaction (#705).
            if own_snapshot:
                conn.execute("BEGIN")
            for chunk in chunks:
                metadata.update(conn.execute(sql, (json.dumps(chunk),)).fetchall())
        finally:
            if own_snapshot:
                self.end_read(conn)
        matched: list[int] = []
        corrupt: list[str] = []
        for index, rowid in zip(block.tolist(), rowids):
            if rowid not in metadata:
                continue
            meta, failed = _decode_metadata(metadata[rowid])
            if failed:
                corrupt.append(cache.ids[index])
            if _matches(predicate, meta, cache.ids[index]):
                matched.append(index)
        _report_corrupt_ids(corrupt)
        return matched

    def _ann_hamming(self, cache: _AnnCache, qvec: list[float]) -> Any:
        """hamming(sign(qvec), bit matrix) of every cache row via numpy XOR+bitwise_count
        (~16ms at 179k)."""
        import numpy as np

        qbits = np.frombuffer(_sign_bits(qvec), dtype=np.uint8)
        if cache.bits.dtype == np.uint64:
            qbits = qbits.view(np.uint64)
        # Over the slots, dead ones too, then in cache row order.
        return np.bitwise_count(cache.bits ^ qbits).sum(axis=1, dtype=np.uint32)[cache.slots]

    def _ann_coarse_candidates(self, ham: Any, coarse_k: int) -> Any:
        """Stage 1 (coarse) of a global query: row-indices into the cache of the top
        ``coarse_k`` rows by hamming distance ``ham``."""
        import numpy as np

        n = len(ham)
        c = min(max(int(coarse_k), 1), n)
        if c >= n:
            return np.arange(n)
        return np.argpartition(ham, c - 1)[:c]

    def _ann_rerank_candidates(
        self, cache: _AnnCache, cand: Any, qvec: list[float], n_results: int
    ) -> list[str]:
        """Stage 2 (rerank): int8-dequantized cosine over the coarse
        candidates (RAM, ~5ms) → node ids of the top R = max(3n, n+20)
        refinement pool. It scores ``_ANN_RERANK_ROWS`` rows at a time, so only
        the scores, not the float rows, grow with the candidates (#740)."""
        import numpy as np

        q = np.asarray(qvec, dtype=np.float32)
        q_norm = np.linalg.norm(q) or 1.0
        sims = np.empty(len(cand), dtype=np.float32)
        for start in range(0, len(cand), _ANN_RERANK_ROWS):
            slots = cache.slots[cand[start:start + _ANN_RERANK_ROWS]]
            sub = cache.q8[slots].astype(np.float32) * cache.scale[slots, None]
            denom = np.linalg.norm(sub, axis=1) * q_norm
            denom[denom == 0] = 1.0
            sims[start:start + _ANN_RERANK_ROWS] = (sub @ q) / denom
            del sub  # else it lives until the next step has made its own rows
        r = min(len(cand), _refine_pool(n_results))
        top_local = (
            np.argpartition(-sims, r - 1)[:r] if r < len(cand) else np.arange(len(cand))
        )
        return [cache.ids[i] for i in cand[top_local]]

    def _point_rows(self, vector: list[float], ids: list[str], packs: set[str] | None = None) -> list[Any]:
        """The rows ``ids`` that exist, with their exact distance to ``vector`` (#1482). vec0 prepares its
        statements again for each row, so it answers only when ``_chunk_points`` does not. ``packs`` leaves
        out other packs before their vectors are read, and gives no document."""
        conn, table, q, wanted = self._conn, self._table, self._serialize(vector), json.dumps(ids)
        try:
            with contextlib.nullcontext() if conn.in_transaction else self._own_tx(conn):
                if (points := self._chunk_points(q, wanted, packs)) is not None:
                    return points
        except Exception as exc:
            logger.info("the chunks were not read, vec0 answers: code=chunk_points_unused reason=%s", type(exc).__name__)
        if packs is None:
            sql = f"SELECT node_id, document, metadata, vec_distance_cosine(embedding, ?) AS distance FROM {table} WHERE node_id = ?"  # noqa: S608
            return [row for node_id in ids if (row := conn.execute(sql, (q, node_id)).fetchone()) is not None]
        # The outer loop gives one id at a time, so each row is one read by its key. ``+`` keeps the pack
        # condition out of the plan of ``vec0``, so SQLite tests it before it reads the vector.
        return conn.execute(
            "SELECT v.node_id, v.metadata, vec_distance_cosine(v.embedding, ?) AS distance"
            f" FROM json_each(?) AS wanted CROSS JOIN {table} AS v ON v.node_id = wanted.value"  # noqa: S608
            " WHERE +v.pack_id IN (SELECT value FROM json_each(?))", (q, wanted, json.dumps(list(packs)))).fetchall()

    def _chunk_points(self, q: bytes, wanted: str, packs: set[str] | None) -> list[dict[str, Any]] | None:
        """``_point_rows`` from the shadow tables, in the order in which a KNN gives rows with the same
        distance, or None for a table that the product did not declare. It opens each vector chunk once:
        without ``auto_vacuum`` a read follows the pages of the chunk from the first one (#1231,
        docs/migrations.md section 28). The caller holds a snapshot: a slot can get another row."""
        conn, table, size, points = self._conn, self._table, self._dim * 4, []
        hidden = conn.execute("SELECT 1 FROM temp.sqlite_master WHERE name = ? COLLATE NOCASE", (table,)).fetchone()
        if hidden or f" float[{self._dim}] " not in _product_declaration(conn, table):
            return None
        rows = conn.execute(
            "SELECT r.id AS node_id, r.chunk_id, r.chunk_offset, c.partition00 AS pack, a.value01 AS metadata,"  # noqa: S608
            f" {'a.value00' if packs is None else 'NULL'} AS document, c.chunk_id + a.rowid AS complete"
            f" FROM json_each(?) AS wanted CROSS JOIN main.{table}_rowids r ON r.id = wanted.value"
            f" LEFT JOIN main.{table}_chunks c ON c.chunk_id = r.chunk_id"
            f" LEFT JOIN main.{table}_auxiliary a ON a.rowid = r.rowid ORDER BY r.chunk_id, r.chunk_offset DESC", (wanted,),
        ).fetchall()
        if any(row["complete"] is None for row in rows):
            raise sqlite3.DatabaseError("a vector row without its chunk or its metadata")
        rows = [row for row in rows if packs is None or row["pack"] in packs]
        for chunk, slots in itertools.groupby(rows, key=lambda row: row["chunk_id"]):
            with conn.blobopen(f"{table}_vector_chunks00", "vectors", chunk, readonly=True) as blob:
                for row in slots:
                    blob.seek(row["chunk_offset"] * size)
                    distance = conn.execute("SELECT vec_distance_cosine(?, ?)", (blob.read(size), q)).fetchone()[0]
                    points.append(dict(row, distance=distance))
        return points

    def _ann_refine_exact(
        self, qvec: list[float], refine_ids: list[str], confirm: bool = True
    ) -> list[dict[str, Any]]:
        """Stage 3 (refine): EXACT float cosine + document/metadata for the
        refinement pool. Returned distances are exact — same contract as :meth:`_knn`.

        A KNN of the whole table confirms each row without a distance (a zero vector). Without
        ``confirm`` such a row gives no answer at all: the exact KNN of the packs costs less (#1504)."""
        scored: list[dict[str, Any]] = []
        for row in self._point_rows(qvec, refine_ids):
            if row["distance"] is None:
                if not confirm:
                    return []
                try:
                    null_distance = None in self._knn_distances(qvec, [row["node_id"]]).values()
                except Exception:
                    null_distance = False
                if null_distance:
                    continue
            scored.append(self._knn_row(row))
        _report_corrupt_hits(scored)
        scored.sort(key=lambda x: x["distance"])
        return scored

    # ------------------------------------------------------------------
    # Pack-scoped raw export/import (#200)
    # ------------------------------------------------------------------

    def export_pack_vectors(self, pack_id: str) -> list[dict[str, Any]]:
        """Every vector this pack owns, embeddings included. See
        ``_vector_base.py``'s "pack-scoped raw vector export/import" contract.

        The pack predicate is the ``pack_id`` PARTITION KEY column -- the same
        one ``pack/load.py``'s ``_live_vec_ids`` and ``pack_live_counts`` use,
        so this cannot drift from what those two consider the pack's rows.

        No LIMIT: the consumer (``pack_fork``) needs the whole pack, and a
        capped export would hand it a silently truncated copy. Bounding the
        size is the caller's job.

        The stored blob is unpacked to ``list[float]`` here rather than handed
        out opaque. float32 -> Python float -> float32 is exact, so a
        re-import lands byte-identical rows (measured, both the float-only and
        the ``embedding_bit`` table shapes), and it keeps ``embedding`` the
        same type across all three backends.
        """
        self._require_available()
        shadow = _pack_rows_in_shadow(self._conn, self._table)
        if shadow is None:
            source = f"{self._table} v WHERE v.pack_id = ?"
        else:
            # Point reads in the order of a full scan. LIMIT keeps the ORDER BY of the inner
            # query, which sorts the ids only and not the vectors.
            source = (f"(SELECT node_id {shadow} ORDER BY chunk_id, chunk_offset LIMIT -1) p"  # noqa: S608
                      f" CROSS JOIN {self._table} v ON v.node_id = p.node_id")
        rows = self._conn.execute(
            f"SELECT v.node_id, v.embedding, v.document, v.metadata FROM {source}",  # noqa: S608
            (pack_id,),
        ).fetchall()
        records: list[dict[str, Any]] = []
        for row in rows:
            blob = bytes(row["embedding"])
            records.append(
                {
                    "id": row["node_id"],
                    "embedding": list(struct.unpack(f"{len(blob) // 4}f", blob)),
                    "document": row["document"],
                    **_metadata_fields(row["metadata"]),
                }
            )
        _report_corrupt_hits(records)
        return records

    def import_vectors(
        self, records: list[dict[str, Any]], *, pack_id: str
    ) -> list[str]:
        """Insert exported records into ``pack_id`` without re-embedding.

        ADD semantics: an id that already exists raises (vec0's TEXT PRIMARY
        KEY is global, so an existing id means another pack's slot). The whole
        batch runs inside one ``_tx()``, so a collision partway through rolls
        the earlier rows back -- verified against vec0 for both table shapes,
        not assumed from sqlite3's general behaviour.

        Writing goes through ``_insert_sql``/``_insert_params``, the very path
        ``add_texts`` uses, so the partition value, the float32 serialisation
        and the ``embedding_bit`` re-derivation all stay in one place. Nothing
        here calls ``_embed``.
        """
        self._require_available()
        clean = validate_import_records(records, pack_id=pack_id, dim=self._dim)
        if not clean:
            return []
        with self._tx() as conn:
            self._take_dimension(conn)
            insert_sql = self._insert_sql()
            self._require_version_free(conn, [record["id"] for record in clean])
            self._require_pack_owners([pack_id])
            for record in clean:
                meta = sanitize_metadata(record["metadata"])
                conn.execute(
                    insert_sql,
                    self._insert_params(
                        record["id"], record["document"], meta, record["embedding"]
                    ),
                )
        self._invalidate_ann_after_write()  # in-process write -> invalidate ANN cache
        return [record["id"] for record in clean]

    def verify_recovery_row(self, node_id: str) -> bool:
        """Validate the current physical vector representation for one row."""
        self._require_available()
        try:
            row = self._conn.execute(
                f"SELECT vec_type(embedding), vec_to_json(embedding) FROM {self._table} WHERE node_id=?",
                (node_id,),
            ).fetchone()
            if row is None:
                return False
            if row[0] != "float32":
                return False
            values = json.loads(row[1])
            if (not isinstance(values, list) or len(values) != self._dim
                    or any(not isinstance(value, (int, float)) or not math.isfinite(value)
                           for value in values)):
                return False
            if self._has_bit_column:
                bit_ok = self._conn.execute(
                    f"SELECT vec_to_json(embedding_bit) = vec_to_json(vec_quantize_binary(embedding))"
                    f" FROM {self._table} WHERE node_id=?",
                    (node_id,),
                ).fetchone()
                return bool(bit_ok and bit_ok[0])
            return True
        except (sqlite3.Error, TypeError, ValueError, json.JSONDecodeError):
            return False

    def get_by_id(self, doc_id: str) -> dict[str, Any] | None:
        self._require_available()
        if self.table_missing:
            return None
        row = self._conn.execute(
            f"SELECT node_id, document, metadata FROM {self._table}"
            " WHERE node_id = ?",
            (doc_id,),
        ).fetchone()
        if row is None:
            return None
        fields = _metadata_fields(row["metadata"])
        if fields.get("property_decode_error"):
            _warn_corrupt_metadata(1)
        return {
            "id": row["node_id"],
            "document": row["document"],
            **fields,
        }

    def count(self) -> int:
        if not self._available:
            return 0
        return int(
            self._conn.execute(f"SELECT count(*) FROM {self._table}").fetchone()[0]
        )


# ---------------------------------------------------------------------------
# where-clause parity helpers (evaluate the `where` dict in Python;
# pack_id reads an absent or None value as the empty owner, see _read_field)
# ---------------------------------------------------------------------------


# #810 HS1: KNN rows per call of the per-pack exact path when the filter is the version test
# alone (no space filter). The value changes only the cost; the cut check and the exact
# fallback keep the answer exact. The large-scope path does not use it (see ``query``).
# The #842 M3 measurement chose it: with up to 10 versions per article, 16 times n kept
# every call off the exact fallback, and the fallback is the slow part.
_VERSION_FETCH_MULT = 16


def _version_fetch_k(n_results: int) -> int:
    n = max(int(n_results), 1)
    return min(max(n * _VERSION_FETCH_MULT, n + 16), _VEC0_K_MAX)


def _refine_pool(n_results: int) -> int:
    """How many rows ``_ann_refine_exact`` reads for ``n_results`` rows."""
    return max(3 * int(n_results), int(n_results) + 20)


class _RowPredicate:
    """A filter that reads the row id as well as the metadata (#810 HS1).

    base is the metadata predicate of where (the pack condition) or None.
    judge is an opencrab.versions.search.SourceJudge. A revision row (id
    prefix vrev:) passes when it passes base and the judge accepts it. Any
    other row passes when it passes base and, with judge.spaces, its
    metadata space is one of them. Call sites use _matches.
    """

    def __init__(self, base: Callable[[dict[str, Any]], bool] | None, judge: Any) -> None:
        self.base = base
        self.judge = judge
        self.spaces = list(judge.spaces) if judge.spaces else None
        self._space = _build_predicate({"space": {"$in": self.spaces}}) if self.spaces else None
        # No version in the scope and no space filter: the row test is the id prefix alone
        # (design 5.4, second row).
        scope = getattr(judge, "scope", None)
        self.prefix_only = self.spaces is None and scope is not None and not scope.present

    def __call__(self, meta: dict[str, Any]) -> bool:
        raise TypeError("a row predicate needs the row id; use _matches")

    def row(self, meta: dict[str, Any], row_id: Any) -> bool:
        if self.base is not None and not self.base(meta):
            return False
        if isinstance(row_id, str) and row_id.startswith("vrev:"):
            return bool(self.judge.accepts(row_id))
        return self._space is None or self._space(meta)


def _matches(predicate: Callable[[dict[str, Any]], bool], meta: dict[str, Any], row_id: Any) -> bool:
    """Apply predicate to one row. A _RowPredicate also reads the row id."""
    if isinstance(predicate, _RowPredicate):
        return predicate.row(meta, row_id)
    return predicate(meta)


def _prefetch(predicate: Any, rows: list[dict[str, Any]]) -> None:
    """Decide the revision rows of rows in one statement before a walk reads them."""
    if isinstance(predicate, _RowPredicate):
        predicate.judge.prefetch(row.get("id") for row in rows)


def _extract_pack_values(where: dict[str, Any] | None) -> list[str] | None:
    return _pack_values(where_terms(where))


def _pack_values(terms: list[WhereTerm]) -> list[str] | None:
    """Scan each partition of the first pack test once. The predicate checks all tests."""
    for term in terms:
        if term.field == "pack_id":
            return list(dict.fromkeys(term.values)) or None
    return None


def _all_terms_test_pack_id(terms: list[WhereTerm]) -> bool:
    return all(term.field == "pack_id" for term in terms)


def _space_sql(column: str) -> str:
    """SQL of the space in the metadata JSON ``column``, or NULL when each row must be read (#1307).

    Python keeps the last one of two equal keys and SQLite the first one. So two of them give NULL,
    also when one has an escape.
    """
    return (f"(SELECT CASE count(*) WHEN 1 THEN max(value) END FROM"
            f" json_each(CASE WHEN json_valid({column}) THEN {column} END) WHERE key = 'space')")


def _is_revision(row_id: Any) -> bool:
    return str(row_id).startswith("vrev:")


def _space_filter(where: dict[str, Any] | None, version: _RowPredicate | None) -> _SpaceFilter | None:
    return _space_filter_for_terms(where_terms(where), version)


def _space_filter_for_terms(terms: list[WhereTerm], version: _RowPredicate | None) -> _SpaceFilter | None:
    """Use the space array for one space test and any pack tests (#1307)."""
    if version is not None:
        if not version.spaces or not _all_terms_test_pack_id(terms):
            return None
        pack, spaces = version.base, version.spaces
    else:
        if any(term.field not in ("pack_id", "space") for term in terms):
            return None
        wanted = [term.values for term in terms if term.field == "space"]
        if len(wanted) != 1:
            return None
        spaces = wanted[0]
        pack = _predicate([term for term in terms if term.field == "pack_id"])
    return _SpaceFilter(pack, tuple({_SPACE_READ, *(_SPACE_CODES.get(space, _SPACE_READ) for space in spaces)}))


def replace_vector_metadata(conn: Any, table: str, node_id: str, pack_id: str, metadata: str) -> bool:
    """Give one vector of a ``vec0`` table other metadata. False when ``pack_id`` has no such vector.

    The row stays, except when the metadata moves it out of a space of the grammar. Then the row is
    written again with its own vector and gets a new rowid. So a rowid with a space of the grammar
    keeps it, and the ANN cache of each process sees the change as a new row (#1307). The read and
    the write are in one write transaction. The caller checks the owner and commits.
    """
    began = not conn.in_transaction
    if not began:
        conn.execute("SAVEPOINT vector_metadata")
    try:
        if began:
            conn.execute("BEGIN IMMEDIATE")  # It can raise after it opened the transaction (#1452).
        changed = _replace_vector_metadata(conn, table, (node_id, pack_id), metadata)
    except BaseException:
        if began:
            conn.rollback()
        else:
            # A failed ROLLBACK TO must not reach RELEASE, which would keep the DELETE.
            conn.execute("ROLLBACK TO vector_metadata")
            conn.execute("RELEASE vector_metadata")
        raise
    if not began:
        conn.execute("RELEASE vector_metadata")
    return changed


def _replace_vector_metadata(conn: Any, table: str, key: tuple[str, str], metadata: str) -> bool:
    where = f"{table} WHERE node_id = ? AND pack_id = ?"
    columns = [name for name in ("node_id", "pack_id", "embedding", "embedding_bit", "document")
               if name in {found[1] for found in conn.execute(f"PRAGMA table_info({table})")}]
    stored = conn.execute(f"SELECT {', '.join(columns)}, metadata FROM {where}", key).fetchone()  # noqa: S608
    if stored is None:
        return False
    space = _metadata_space(stored[-1])
    if space not in SPACES or space == _metadata_space(metadata):
        conn.execute(f"UPDATE {table} SET metadata = ? WHERE node_id = ? AND pack_id = ?", (metadata, *key))  # noqa: S608
        return True
    marks = ["vec_bit(?)" if name == "embedding_bit" else "?" for name in columns]
    conn.execute(f"DELETE FROM {where}", key)  # noqa: S608
    conn.execute(f"INSERT INTO {table}({', '.join(columns)}, metadata)"  # noqa: S608
                 f" VALUES ({', '.join(marks)}, ?)", (*stored[:-1], metadata))
    return True


def _metadata_space(raw: Any) -> Any:
    """The space that a filter sees in the metadata ``raw``, or None."""
    meta, _ = _decode_metadata(raw)
    space = meta.get("space")
    return space if isinstance(space, str) else None


def _build_predicate(
    where: dict[str, Any] | None,
) -> Callable[[dict[str, Any]], bool] | None:
    return _predicate(where_terms(where))


def _predicate(terms: list[WhereTerm]) -> Callable[[dict[str, Any]], bool] | None:
    if not terms:
        return None

    def match(meta: dict[str, Any]) -> bool:
        for term in terms:
            if _read_field(meta, term.field) not in term.values:
                return False
        return True

    return match


def _read_field(meta: dict[str, Any], key: str) -> Any:
    """Read ``key`` for a filter. An absent or None ``pack_id`` reads as ``""``.

    The partition column stores ``slot_owner(meta)``, which gives ``""`` for an
    absent or None ``pack_id``. The pushdown and this post-filter must agree on
    those rows (#85). This function folds only an absent or None ``pack_id``.
    Every other value keeps its reading, including 0 and False, which
    ``slot_owner`` also folds. Every other missing key reads as ``_MISSING``.
    This contract excludes rows that external writers insert with a NULL partition key (#462).
    """
    if key == "pack_id":
        value = meta.get(key)
        return "" if value is None else value
    return meta.get(key, _MISSING)


_MISSING = object()
