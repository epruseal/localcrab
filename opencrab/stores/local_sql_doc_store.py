"""
Local SQL document store — SQLite-backed doc store for local-only mode.

Provides the same interface as PgDocStore so consumers are agnostic of the
backend.

WHY SQLite INSTEAD OF JSON:
    A JSON-file store deserializes the entire file on every read and
    re-serializes the entire dataset on every write — O(N) per operation.  With list_nodes(limit=50000) called on every BM25 cache
    rebuild (every query), a 10× data growth would make each rebuild 10×
    slower with no way to offset it.

    SQLite uses B-tree pages; a PK lookup is O(log N) and a range scan with
    LIMIT skips unneeded rows entirely.  WAL mode lets readers and writers
    proceed concurrently, which is critical for MCP servers.

SCHEMA DESIGN:
    Three tables hold the three logical collections:
        doc_nodes   — upserted node docs (space × node_id PK)
        doc_sources — ingested source records (source_id PK)
        audit_log   — append-only event log (UUIDv7 PK, indexed by timestamp)

    properties / metadata / details are stored as JSON TEXT.  Structured
    columns are avoided because the dict schema is open and varies by caller.
    Round-tripping a whole JSON column stays caller-side (json.loads) rather
    than in SQL. That does NOT make this store free of SQL JSON functions:
    keyword_search()'s space and pack filters, and the shared base's scope
    predicates, go through SqlDialect.json_get / json_truthy_text, which emit
    json_extract() on SQLite. So this store requires a build with the JSON
    functions enabled -- availability is a build option, not a version -- on
    top of the 3.24.0 floor from the shared upsert path (see pyproject.toml's
    Runtime SQLite version note).

STAGE 6a (F1): the 13-method surface's SQL text and dict-shaping now live in
    ``_SqlDocStoreBase`` (``_sql_doc_base.py``), parameterised by the SQLite
    ``SqlDialect`` (``_sql_dialect.py``). This class supplies the SQLite-only
    pieces the base deliberately doesn't cover: connection management (via
    ``_SqliteConnMixin``), DDL bootstrap + FTS5 capability probing, the FTS5
    ``keyword_search`` implementation, and the FTS5 shadow-table sync that
    ``upsert_source`` needs on top of the base's ``doc_sources`` write.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
import time
import weakref
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opencrab.locking import StoreBootstrapLockTimeoutError
from opencrab.ontology.text_cues import RARE_NAME, SURE_NAMES, WordHits
from opencrab.stores import _node_bm25_cache as _ncache
from opencrab.stores import _node_bm25_sqlite as _nbm
from opencrab.stores import _source_change_log as _changes
from opencrab.stores import _source_fts_rank as _frank
from opencrab.stores import _source_fts_sqlite as _sfts
from opencrab.stores._graph_common import decode_properties
from opencrab.stores._sql_dialect import SQLITE
from opencrab.stores._sql_doc_base import DOC_STORE_SCHEMA, DOCUMENT_INDEXES, _SqlDocStoreBase
from opencrab.stores._sqlite_base import _SqliteConnMixin, ddl_is_noop

logger = logging.getLogger(__name__)


def _hit_metadata(raw: str | None) -> dict[str, Any] | None:
    """Decode one keyword-hit metadata cell, or return ``None`` (#763).

    On SQLite 3.45 or later, the WHERE clause selects rows through
    ``json_valid(..., 3)``, which also accepts JSON5 text. ``json.loads``
    rejects such text with ``ValueError``, and rejects an integer longer than
    the digit limit too. The caller skips a ``None`` row so that one
    unreadable row does not fail the whole search.
    """
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


def _warn_skipped_hits(skipped: int) -> None:
    # Log only a count and a fixed reason code: never the row id or its content.
    if skipped:
        logger.warning(
            "keyword search skipped hits whose metadata does not decode: "
            "skipped=%d reason=metadata_unreadable", skipped)


def _keyword_hit(hit: Any, row: Any, meta: dict[str, Any]) -> dict[str, Any]:
    """Shape one FTS keyword hit. A higher ``score`` is better."""
    return {
        "source_id": row["sid"],
        "node_id": meta.get("node_id") or row["sid"],
        "text": row["text"],
        "metadata": meta,
        "score": hit.score,
        **({RARE_NAME: True} if hit.rare_name else {}),
        **({SURE_NAMES: hit.sure_names} if hit.sure_names else {}),
    }


class _ReadConn:
    """The thread-local holder of one FTS read connection (#814)."""

    __slots__ = ("conn", "__weakref__")

    def __init__(self, conn: Any) -> None:
        self.conn = conn


def _release_read_conn(store_ref: weakref.ReferenceType, conn: Any) -> None:
    """Finalizer of a ``_ReadConn``: the thread that owned it ended."""
    store = store_ref()
    try:
        if store is not None:
            store._drop_read_conn(conn)
        else:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - a finalizer must not raise
        logger.debug("FTS read connection release failed: %s", type(exc).__name__)


class LocalSQLDocStore(_SqliteConnMixin, _SqlDocStoreBase):
    """SQLite-backed document store with the same interface as PgDocStore.

    All writes use INSERT ... ON CONFLICT DO UPDATE (UPSERT) so callers can call upsert_*
    methods unconditionally without managing existence checks.

    Thread-safety: each thread gets its own sqlite3 connection (threading.local);
    sharing one connection across threads corrupts even reads. WAL lets per-thread
    connections read concurrently while a threading.Lock serialises writers.
    """

    _dialect = SQLITE

    def __init__(self, db_path: str, *, shared: Any = None, create: bool = True) -> None:
        """
        WHY: receive a file path rather than a directory so the caller controls
             exactly where the DB lives (simpler than data_dir + filename logic).
        THREAD SAFETY: each thread gets its own sqlite3 connection
             (threading.local) because sharing one connection across threads
             corrupts even reads. A threading.Lock serialises writers so only one
             per-thread connection writes the WAL file at a time (avoids
             SQLITE_BUSY); reads take no lock and run concurrently under WAL.
        ``create=False`` (#942, #1367): 기존 파일을 열기만 한다. 빠진 표와 색인을 만들거나 채우지 않는다.
        """
        if not create and shared is None and not Path(db_path).is_file():
            raise ValueError("create=False needs an existing SQLite file")
        self._create = create
        self._available = False
        self._fts_ok = False  # SQLite FTS5 키워드 색인 가용 여부(capability)
        self._node_bm25_ok = False  # #541 node BM25 index objects exist
        # #667: the posting cache and its version token. Both stay None when the cache is
        # off or the node index is unsupported. The switch is read once, here.
        self._bm25_cache: _ncache.PostingCache | None = None
        self._bm25_token: _ncache.TokenSource | None = None
        # #814: rows of the requested pack sets for the source FTS rank. It shares the
        # version token of the node BM25 cache and stays None when that token is off.
        self._fts_scope_cache: _frank.ScopeCache | None = None
        # #955: true after a failed install of the source change log. This object does not
        # try again. A new object does.
        self._source_change_log_failed = False
        # #814, #851: per-thread read connections of the source FTS rank and the node BM25
        # search (_fts_read_conn).
        self._fts_read = threading.local()
        self._fts_read_lock = threading.Lock()
        self._fts_read_conns: list[Any] = []
        self._init_conn_state(db_path, shared)
        try:
            self._init_db()
            # #851: no second connection sees a private database, so its version is unknown.
            if self.supports_node_bm25 and _ncache.enabled() and not self._private_db:
                # Opened now, not at the first query, so that a replaced database file is seen.
                self._bm25_token = _ncache.TokenSource(
                    self._db_path, self._new_conn,
                    close=lambda conn: self._discard_conn(conn, strict=True),
                )
                self._bm25_cache = _ncache.PostingCache()
                self._fts_scope_cache = _frank.ScopeCache()
        except BaseException as exc:
            # _init_db와 캐시 생성의 실패가 생성자 밖으로 나가면 등록한 공유 소유자를
            # 풀지 않아 수명 잠금이 남는다(#671). 잠금 시간 초과는 _init_db가 이미 닫고
            # 올렸으므로 다시 닫지 않는다(#578).
            if not isinstance(exc, StoreBootstrapLockTimeoutError):
                self.close()
            raise

    def close(self) -> None:
        if self._read_connection is not None:
            return  # BM25와 FTS 연결은 원래 저장소가 닫는다.
        # #667: ``close`` also runs from inside ``_init_db`` (bootstrap lock timeout), before
        # the token source exists.
        token = getattr(self, "_bm25_token", None)
        try:
            if token is not None:
                token.close()
            # #814: the read connections belong to this store, also on a shared file.
            lock = getattr(self, "_fts_read_lock", None)
            if lock is not None:
                with lock:
                    read_conns, self._fts_read_conns = self._fts_read_conns, []
                for conn in read_conns:
                    self._discard_conn(conn)
        finally:
            super().close()  # #985: 앞의 닫기가 실패해도 공유 파일의 소유를 푼다.

    def _init_db(self) -> None:
        """
        WHY: WAL + synchronous=NORMAL is the same pattern as local_graph_store.py.
             DDL text now comes from DOC_STORE_SCHEMA via SQLITE.render_ddl() —
             same three tables/indexes, same statement order, dialect-shared
             with pg_doc_store.py. The core DDL is not atomic: each statement
             commits on its own. If one fails, the earlier objects stay and
             ``available`` is False. Every statement is ``IF NOT EXISTS``, so
             the next open can complete the schema.
        """
        if not self._create:
            conn = self._conn
            self._fts_ok = self._read_only_fts_ok(conn)
            self._node_bm25_ok = self._read_only_node_bm25_ok(conn)
            self._available = True
            return
        # #691: 결속을 검증한 단일 파일의 스키마가 최신이면 write.lock 없이 끝낸다.
        if self._lock_free_bootstrap():
            logger.info("LocalSQLDocStore initialised at %s", self._db_path)
            return
        # 핵심 DDL(본체 3테이블)은 _tx() 없이 conn.commit() 그대로 둔다: 실패하면
        # _available=False 로 남고 이후 모든 쓰기는 _require_available()에서 막혀
        # _tx()까지 도달하지 못한다(#79). DDL 문장은 하나씩 바로 커밋되므로, 앞
        # 문장이 만든 객체는 실패 뒤에도 파일에 남는다(#96).
        # issue #141 항목 2: 핵심 DDL과 FTS5 백필 전체를 write.lock 으로
        # 감싼다 — 재진입 가능하므로 이미 락을 쥔 진입점 안에서도 안전.
        #
        # codex 리뷰(PR #323, 회귀 게이트에서 발견): _bootstrap_lock() 자체의
        # 획득 실패(예: 존재하지 않는 부모 디렉터리에서 락 파일 경로를 만들려다
        # 나는 OSError)를 이 바깥 try 하나로 잡는다 — 안쪽 두 try(핵심 DDL,
        # FTS5)는 각자 자기 예외를 이미 삼키므로 이 바깥 except 에는 락 획득
        # 실패만 걸린다. FTS5 블록은 (양쪽 검증자가 지적한 대로) 반드시
        # with 본문 "안"에 있어야 한다 — 밖으로 나가면 백필 INSERT 가
        # write.lock 없이 돌아 항목2 가 막으려던 프로세스 간 TOCTOU 가
        # 되돌아온다. 획득 시간 초과(StoreBootstrapLockTimeoutError)는 이
        # 삼킴에서 빠진다: 아래 전용 except 가 닫고 전파한다(#578).
        try:
            with self._bootstrap_lock():
                try:
                    conn = self._conn  # 이 스레드 커넥션 생성 + WAL pragma
                    cur = conn.cursor()
                    new = cur.execute(
                        "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='doc_nodes'").fetchone() is None
                    # #975: 선택 색인은 새 저장소에만 만든다. 있는 저장소는 운영자의 명령이 만든다.
                    optional = [SQLITE.render_index(index) for index in DOCUMENT_INDEXES] if new else []
                    for ddl in (*SQLITE.render_ddl(DOC_STORE_SCHEMA), *optional):
                        cur.execute(ddl)
                    conn.commit()
                    self._available = True
                    logger.info("LocalSQLDocStore initialised at %s", self._db_path)
                except Exception as exc:
                    logger.warning("LocalSQLDocStore init failed: %s", exc)
                    self._available = False
                    return
                if self._shared_guarded():
                    # #671: 게시 DB는 pack_delete_operations를 가져 작업 단위 밖 _tx()가 거부된다.
                    # 아래 쓰기 초기화는 그 거부를 삼켜 FTS와 node BM25를 조용히 끈다. 이 경우에는
                    # 쓰기 없이 객체 존재와 형식만 읽어 두 값을 정한다.
                    self._fts_ok = self._read_only_fts_ok(conn)
                    self._node_bm25_ok = self._read_only_node_bm25_ok(conn)
                    return
                # FTS5 키워드 색인(선택) — 빌드에 FTS5 모듈이 없으면 graceful 비활성.
                # 본문(doc_sources.text)을 한+영 unicode61 토크나이저로 색인 → 약어·표준번호·영어
                # 다중어 질의 정확매칭(하이브리드 키워드 레그). 미가용 시 supports_keyword=False.
                #
                # 핵심 DDL과 달리 이 블록은 실패해도 store가 available인 채로 남는다
                # (_fts_ok=False일 뿐) — 즉 이후 정상 _tx() 쓰기가 실제로 일어난다.
                # CREATE VIRTUAL TABLE 자체는 DDL이라 파이썬 sqlite3의 암묵적 BEGIN 대상이
                # 아니라 즉시 개별 커밋되며(IF NOT EXISTS라 멱등이므로 무해), 여기서 막는
                # 대상은 그다음 백필 INSERT(DML)다: 그 INSERT가 실패하면 sqlite3는 그
                # 문장이 시작한 트랜잭션을 커밋도 롤백도 하지 않은 채 커넥션에 열어 두고,
                # _tx() 없이 그냥 삼키면 그 열린 트랜잭션이 바로 다음 정상 쓰기의 commit()에
                # 얹혀 확정된다 — 이 이슈가 말하는 결함 그대로. _tx()는 실패 즉시
                # rollback()을 호출해 그 열린 트랜잭션을 정리한다.
                try:
                    with self._tx() as tx_conn:
                        cur = tx_conn.cursor()
                        cur.execute(_sfts.FTS_DDL)
                        # #642: source_id lookup index on the FTS5 content table.
                        # CREATE INDEX is DDL, so it commits on its own and stays
                        # if a later statement of this block fails.
                        _sfts.require_layout(cur)
                        cur.execute(_sfts.INDEX_DDL)
                        # 최초 1회 마이그레이션(idempotent): FTS 비었고 본문이 있으면 일괄 색인.
                        n_fts = cur.execute("SELECT count(*) FROM doc_sources_fts").fetchone()[0]
                        n_src = cur.execute("SELECT count(*) FROM doc_sources").fetchone()[0]
                        if n_fts == 0 and n_src > 0:
                            cur.execute(
                                "INSERT INTO doc_sources_fts(source_id, text) "
                                "SELECT source_id, replace(text, ?, ' ') FROM doc_sources",
                                (_sfts.WORD_SEPARATOR,),
                            )
                            logger.info("doc_sources_fts migrated %d rows", n_src)
                    self._fts_ok = True
                except Exception as exc:
                    logger.warning("FTS5 keyword index unavailable (graceful): %s", exc)
                    self._fts_ok = False
                self._init_node_bm25()
        except StoreBootstrapLockTimeoutError:
            # #578: propagate a busy write.lock instead of degrading (see
            # LocalGraphStore._init_db).
            self._available = False
            self.close()
            raise
        except Exception as exc:
            logger.warning("LocalSQLDocStore bootstrap lock failed: %s", exc)
            self._available = False
            return

    def set_document_indexes(self, names: Iterable[str], present: bool) -> list[str]:
        """``names``의 선택 색인을 만들거나 지우고, 만들거나 지운 이름을 낸다(#975, #1056)."""
        wanted = set(names)

        def check(conn: sqlite3.Connection) -> None:
            tables = {row[0] for row in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
            if not {index.table for index in DOCUMENT_INDEXES} <= tables:
                raise RuntimeError("the document tables are missing")

        self._require_available()
        return self._set_optional_indexes(
            [index for index in DOCUMENT_INDEXES if index.name in wanted], present, check, DOCUMENT_INDEXES)

    def _init_node_bm25(self) -> None:
        """#541: create or check the node BM25 index in one transaction.

        Runs under the bootstrap write.lock. On any failure the transaction
        rolls back, no index object stays, and the index is unsupported for
        this process (design 5.2).
        """
        from opencrab.ontology.bm25 import max_text_chars_setting

        try:
            with self._tx(immediate=True) as conn:
                state = _nbm.ensure_schema(conn, max_text_chars_setting())
            self._node_bm25_ok = True
            logger.info("node BM25 index state: %s", state)
        except Exception as exc:
            logger.warning("node BM25 index unavailable (graceful): %s", exc)
            self._node_bm25_ok = False

    def _current_schema_state(self, conn: Any) -> dict[str, Any] | None:
        """#691: 보호된 단일 문서 DB에서 잠금 경로가 쓰지 않고 끝나는 상태면 그 경로의 속성 값을 돌려준다.

        잠금 경로의 보호 분기는 핵심 DDL을 돌린 뒤 두 읽기 전용 판정만 부른다. 보호 표가 있고 핵심 DDL,
        source FTS DDL과 색인, node BM25 DDL 전체가 아무것도 하지 않을 때만 같은 판정을 이 연결에서 부른다.
        """
        if conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
        ).fetchone() is None:
            return None
        statements = [
            *SQLITE.render_ddl(DOC_STORE_SCHEMA), _sfts.FTS_DDL, _sfts.INDEX_DDL, *_nbm.ddl_statements(),
        ]
        if not ddl_is_noop(conn, statements):
            return None
        return {
            "_available": True,
            "_fts_ok": self._read_only_fts_ok(conn),
            "_node_bm25_ok": self._read_only_node_bm25_ok(conn),
        }

    def _shared_guarded(self) -> bool:
        """공유 모드이고 pack_delete_operations 표가 있는지. ``_tx()``의 보호와 같은 질의다."""
        if self._shared is None:
            return False
        return self._conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='pack_delete_operations'"
        ).fetchone() is not None

    def _read_only_fts_ok(self, conn: Any, *, safe_log: bool = False) -> bool:
        """쓰기 없이 doc FTS 객체 존재와 배치를 확인한다(#671). 색인 생성과 백필은 하지 않는다."""
        try:
            present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
            if not {_sfts.FTS, _sfts.CONTENT, _sfts.INDEX} <= present or not _sfts.layout_ok(conn):
                logger.warning("FTS5 keyword index unavailable (read-only check): objects missing or layout differs")
                return False
            return True
        except Exception as exc:  # noqa: BLE001 -- graceful off, same as the write path
            if safe_log:
                logger.warning("FTS5 keyword index unavailable (read-only check): capability_probe_failed")
            else:
                logger.warning("FTS5 keyword index unavailable (read-only check): %s", exc)
            return False

    def _read_only_node_bm25_ok(self, conn: Any, *, safe_log: bool = False) -> bool:
        """쓰기 없이 node BM25 객체 존재, 형식, ready 정합을 확인한다(#671).

        쓰기 모드의 ``ensure_schema``는 형식이나 정합이 어긋나면 색인을 비우고 backfill로
        되돌린다. 그것은 쓰기이므로 여기서는 하지 않고 기능을 끈다. state가 backfill이면 참이다.
        """
        from opencrab.ontology.bm25 import max_text_chars_setting

        try:
            present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
            required = {
                _nbm.META, _nbm.STATS, _nbm.DOCS, _nbm.PENDING, _nbm.FTS, _nbm.VROW, _nbm.VINST,
                *_nbm.TRIGGERS,
            }
            if not required <= present:
                logger.warning("node BM25 index unavailable (read-only check): objects missing")
                return False
            meta = _nbm._meta(conn)
            if (
                meta.get("format") != _nbm.FORMAT
                or _nbm._decode_chars(meta.get("max_text_chars")) != max_text_chars_setting()
            ):
                logger.warning("node BM25 index unavailable (read-only check): format or MAX_NODE_CHARS differs")
                return False
            if meta.get("state") == _nbm.STATE_READY:
                if conn.execute(f"SELECT 1 FROM {_nbm.PENDING} LIMIT 1").fetchone() is None:
                    rows = conn.execute("SELECT COUNT(*) FROM doc_nodes").fetchone()[0]
                    indexed = conn.execute(f"SELECT doc_count FROM {_nbm.STATS} WHERE id=1").fetchone()
                    if indexed is None or int(indexed[0]) != int(rows):
                        logger.warning("node BM25 index unavailable (read-only check): row count differs")
                        return False
            return True
        except Exception as exc:  # noqa: BLE001 -- graceful off, same as the write path
            if safe_log:
                logger.warning("node BM25 index unavailable (read-only check): capability_probe_failed")
            else:
                logger.warning("node BM25 index unavailable (read-only check): %s", exc)
            return False

    # ------------------------------------------------------------------
    # Availability / lifecycle
    # ------------------------------------------------------------------

    @property
    def available(self) -> bool:
        return self._available

    @property
    def supports_keyword(self) -> bool:
        """키워드 전문검색(FTS5) 지원 여부 — 하이브리드 키워드 레그 capability.
        다른 백엔드(pgvector)는 이 capability를 따로 구현한다."""
        return self._available and self._fts_ok

    def ping(self) -> bool:
        """
        WHY: a real DB round-trip is more accurate than a filesystem stat —
             detects corrupted connections that the path check would miss.
        """
        try:
            assert self._conn
            self._conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Base-hook implementations (see _SqlDocStoreBase adoption contract)
    # ------------------------------------------------------------------

    def _table(self, name: str) -> str:
        return name

    def _fetch_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
        return self._conn.execute(sql, params).fetchall()

    def _fetch_one(self, sql: str, params: dict[str, Any]) -> Any | None:
        return self._conn.execute(sql, params).fetchone()

    def _exec_write(self, sql: str, params: dict[str, Any]) -> int:
        if self._shared is not None:
            marker = self._shared.connection().execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pack_delete_operations'"
            ).fetchone()
            if marker is not None:
                if self._shared.in_unit_of_work:
                    self._shared.mark_rollback_only()
                raise RuntimeError("unscoped document SQL write is not supported")
        with self._tx() as conn:
            cur = conn.execute(sql, params)
            return cur.rowcount

    def _exec_write_many(self, statements: list[tuple[str, dict[str, Any]]]) -> list[int]:
        if self._shared is not None:
            marker = self._shared.connection().execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pack_delete_operations'"
            ).fetchone()
            if marker is not None:
                if self._shared.in_unit_of_work:
                    self._shared.mark_rollback_only()
                raise RuntimeError("unscoped document SQL write is not supported")
        return self._exec_scoped_write_many(statements)

    def _exec_scoped_write_many(self, statements: list[tuple[str, dict[str, Any]]]) -> list[int]:
        with self._tx() as conn:
            return [conn.execute(sql, params).rowcount for sql, params in statements]

    def _row_get(self, row: Any, name: str) -> Any:
        return row[name]

    # _require_available is provided by _SqliteConnMixin.

    # ------------------------------------------------------------------
    # #541 node BM25 index (docs/issue-541-db-bm25.md)
    # ------------------------------------------------------------------

    # Search-time drain budget and lock wait. Operational values only.
    _NODE_BM25_DRAIN_BATCH = 128
    _NODE_BM25_DRAIN_SECONDS = 0.25
    _NODE_BM25_DRAIN_BUSY_MS = 50
    _NODE_BM25_BACKFILL_BATCH = 500

    @property
    def supports_node_bm25(self) -> bool:
        return bool(self._available and self._node_bm25_ok)

    def _exec_node_write(self, sql: str, params: dict[str, Any], space: str, node_id: str) -> int:
        """문서와 해당 BM25 키를 같은 트랜잭션에서 쓴다.

        일반 색인 실패는 색인 저장점만 되돌린다. 단일 모드 보호 실패는 전체 작업 단위를
        롤백한다. 기반 문서가 없는 삭제는 자기 팩 매핑과 대기 키도 보존한다.
        """
        with self._tx() as conn:
            requested_pack = self._requested_pack((space, node_id))
            if requested_pack is not None:
                try:
                    old = conn.execute(
                        "SELECT properties FROM main.doc_nodes WHERE space=? AND node_id=?",
                        (space, node_id),
                    ).fetchone()
                    if old is not None:
                        self._require_owner(old[0], requested_pack, (space, node_id))
                    if "properties" in params:
                        self._require_owner(params["properties"], requested_pack, (space, node_id))
                    _nbm.require_mapping_owner(conn, space, node_id, requested_pack)
                    if old is None and "properties" not in params:
                        return 0
                except Exception as exc:
                    self._reject_derived((space, node_id), exc)
            rowcount = conn.execute(sql, params).rowcount
            if self._node_bm25_ok:
                conn.execute("SAVEPOINT node_bm25")
                try:
                    _nbm.reindex_key(
                        conn, self._row_to_node, space, node_id, requested_pack=requested_pack
                    )
                except _sfts.DerivedRowProtectionError as exc:
                    self._reject_derived((space, node_id), exc)
                except Exception as exc:  # noqa: BLE001 -- 일반 색인 실패는 문서를 보존한다.
                    conn.execute("ROLLBACK TO SAVEPOINT node_bm25")
                    if self._shared is not None and self._shared.safe_log_active:
                        logger.warning("node BM25 index sync failed for key (%r, %r): bm25_sync_failed", space, node_id)
                    else:
                        logger.warning("node BM25 index sync failed for one key: %s", exc)
                conn.execute("RELEASE SAVEPOINT node_bm25")
            return rowcount

    def write_version_node_doc(self, space: str, node_type: str, node_id: str, properties: dict[str, Any]) -> None:
        """판본 개정본의 노드 문서와 BM25 키를 쓴다(#808 계약 9.1절).

        일반 노드 쓰기와 달리 색인 실패를 저장점에서 삼키지 않는다. 실패는 판본 쓰기 묶음 전체를 되돌린다.
        그래서 확정된 개정본은 노드 BM25 항목을 늘 가지고 대기 키가 남지 않는다.
        """
        from opencrab.stores._json import dump_props

        self._require_available()
        if self._shared is None or not self._shared.in_unit_of_work or not self._node_bm25_ok:
            raise RuntimeError("version node documents need the single SQLite unit with node BM25")
        sql = self._dialect.upsert(
            self._table("doc_nodes"),
            ["space", "node_id", "node_type", "properties", "updated_at"],
            conflict_cols=["space", "node_id"],
            update_cols=["node_type", "properties", "updated_at"],
            json_columns=["properties"],
        )
        params = {
            "space": space, "node_id": node_id, "node_type": node_type,
            "properties": dump_props(properties),
            "updated_at": self._dialect.bind_value_for_timestamp(datetime.now(UTC)),
        }
        with self._tx() as conn:
            requested_pack = self._requested_pack((space, node_id))
            if requested_pack is None:
                raise RuntimeError("version node documents need a requested pack")
            self._require_owner(params["properties"], requested_pack, (space, node_id))
            _nbm.require_mapping_owner(conn, space, node_id, requested_pack)
            conn.execute(sql, params)
            _nbm.reindex_key(conn, self._row_to_node, space, node_id, requested_pack=requested_pack)

    def node_bm25_ready(self) -> bool:
        """True when the index is ready in this code's format."""
        if not self.supports_node_bm25:
            return False
        try:
            return _nbm.is_ready(self._conn)
        except Exception as exc:  # noqa: BLE001 -- dropped tables, locked file
            logger.debug("node BM25 status read failed: %s", exc)
            return False

    def _node_bm25_try_drain(self, pack_ids: list[str] | None = None) -> None:
        """Drain pending keys without waiting for locks (design 4.6).

        #781: the keys of ``pack_ids`` go first. One SQL pass finds them, and the time budget
        starts after that pass. The first scope batch and the first whole-table batch always
        run; more batches run while the budget lasts. The pass time grows with the whole
        pending table, so a large backlog adds that time to the search.

        #913: the whole-table batches skip the scope keys that the pass found. So the scope
        keys that a search takes depend on the scope keys and the time only, not on the
        pending keys of other packs.
        """
        if self._shared is not None and self._shared.in_unit_of_work:
            # #671: inside a unit of work this thread already holds the writer lock and an open
            # transaction. A drain here would BEGIN a nested transaction and roll the unit back.
            return
        conn = self._conn
        if conn.in_transaction:
            # #832: every batch needs its own BEGIN, which fails inside the caller's transaction.
            # Leave before the timeout change: a failed restore closes the connection, and the
            # caller would lose its writes.
            return
        try:
            if not _nbm.has_pending(conn):
                return
        except Exception as exc:  # noqa: BLE001 -- e.g. the index was dropped; the snapshot decides
            logger.debug("node BM25 pending check failed: %s", exc)
            return
        if not self._lock.acquire(blocking=False):
            return
        try:
            with self._short_busy_timeout(conn):
                batch = self._NODE_BM25_DRAIN_BATCH
                scope = sorted({p for p in pack_ids or () if p})
                # One pass finds the keys of the scope; the batches below only take them.
                # The budget starts after this pass, so a long pass over many pending keys
                # of other packs cannot skip the first scope batch.
                keys = _nbm.scope_pending_keys(conn, self._row_to_node, scope) if scope else []
                deadline = time.monotonic() + self._NODE_BM25_DRAIN_SECONDS
                for start in range(0, len(keys), batch):
                    part = keys[start : start + batch]
                    self._node_bm25_drain_tx(
                        conn, lambda c, part=part: _nbm.drain_keys(c, self._row_to_node, part)
                    )
                    if time.monotonic() >= deadline:
                        break
                # The whole-table drain always takes at least one batch, as before #781, so
                # pending keys of other packs (or of no pack) still drain when the scope step
                # used the budget. #913: it skips the scope keys found above. Only the scope
                # batches take them, so out-of-scope keys earlier in key order cannot change
                # how many scope keys a search takes, and a growing scope backlog cannot fill
                # the whole-table batch.
                skip = frozenset(keys)
                while True:
                    done = self._node_bm25_drain_tx(
                        conn, lambda c: _nbm.drain(c, self._row_to_node, batch, skip=skip)
                    )
                    if done < batch or time.monotonic() >= deadline:
                        break
        except Exception as exc:  # noqa: BLE001 -- busy, read-only file, format change
            if self._private_db and conn.in_transaction:
                # #832: the batch could not end its transaction, and this connection stays. The
                # search below would read the uncommitted batch as if the caller had opened it.
                raise
            logger.debug("node BM25 search-time drain skipped: %s", exc)
        finally:
            self._lock.release()

    @contextlib.contextmanager
    def _short_busy_timeout(self, conn: Any) -> Iterator[None]:
        """Lower ``busy_timeout`` for the block. A private database has no other writer to wait for."""
        if self._private_db:
            yield
            return
        old_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        try:
            conn.execute(f"PRAGMA busy_timeout={int(self._NODE_BM25_DRAIN_BUSY_MS)}")
        except BaseException:
            # #832: an interrupt can come after the value changed. SQLite sets the value when it
            # prepares this statement, and an interrupted one stays in the statement cache as
            # prepared. A later run on this connection would not lower the value.
            self._discard_conn(conn)
            raise
        try:
            yield
        finally:
            self._restore_busy_timeout(conn, old_timeout)

    def _node_bm25_drain_tx(self, conn: Any, step: Callable[[Any], int]) -> int:
        """Run one drain batch in its own write transaction. Returns the processed count."""
        with self._own_tx(conn, "BEGIN IMMEDIATE"):
            return step(conn)

    def _drop_stuck_conn(self, conn: Any) -> None:
        """The search connection of the thread (``_fts_read_conn``) has its own holder."""
        holder = getattr(self._fts_read, "holder", None)
        if holder is not None and holder.conn is conn:
            self._drop_read_conn(conn)
            # Outside the lock: the finalizer of the holder takes it.
            self._fts_read.holder = None
        else:
            self._discard_conn(conn)

    def node_bm25_search(
        self,
        query: str,
        *,
        pack_ids: list[str],
        spaces: list[str] | None = None,
        limit: int = 10,
        version: Any = None,
    ) -> tuple[list[dict[str, Any]], list[str]] | None:
        """Search the node index. Returns ``None`` when it is not ready.

        Returns ``(hits, warnings)``. The shape of each hit is the ``BM25Index.search`` shape.
        ``version`` (#810 HS1) is the call's ``VersionScope``: its row condition
        joins the pack and space conditions before the cut, and the search
        checks the record line in its own snapshot.

        When the thread connection has no transaction, the search reads on the
        read connection of the thread (``_fts_read_conn``, #851). A statement
        that the caller keeps open on the thread connection holds an older
        snapshot, and the #667 token rule would then store the values of that
        snapshot in the newer generation. A caller transaction stays on the
        thread connection, because its snapshot may hold uncommitted writes.
        """
        if not self.supports_node_bm25:
            return None
        self._node_bm25_try_drain(pack_ids)
        conn = self._conn
        own = not conn.in_transaction
        if own:
            conn = self._fts_read_conn()
        # #667: read the version token before BEGIN. A caller that already holds a
        # transaction has a snapshot of unknown age, so it gets no cache.
        scope = None
        if own and self._bm25_cache is not None and self._bm25_token is not None:
            scope = _ncache.Scope.before_begin(self._bm25_cache, self._bm25_token)
        try:
            with self._own_tx(conn) if own else contextlib.nullcontext():
                return _nbm.search(
                    conn, self._row_to_node, query,
                    pack_ids=pack_ids, spaces=spaces, limit=limit,
                    cache_scope=scope, version=version,
                )
        except _nbm.NotReadyError:
            return None

    def node_bm25_sync_pending(self, *, max_seconds: float | None = None) -> int:
        """Drain pending keys (waiting for locks). Returns the remaining count."""
        deadline = None if max_seconds is None else time.monotonic() + max_seconds
        while True:
            with self._tx(immediate=True) as conn:
                done = _nbm.drain(conn, self._row_to_node, self._NODE_BM25_BACKFILL_BATCH)
            if done == 0 or (deadline is not None and time.monotonic() >= deadline):
                break
        return _nbm.pending_count(self._conn)

    def node_bm25_backfill_step(self, batch: int | None = None) -> dict[str, Any]:
        with self._tx(immediate=True) as conn:
            return _nbm.backfill_step(
                conn, self._row_to_node, batch or self._NODE_BM25_BACKFILL_BATCH
            )

    def node_bm25_status(self) -> dict[str, Any]:
        if not self.supports_node_bm25:
            return {"state": "unsupported"}
        return _nbm.status(self._conn)

    def node_bm25_verify(self) -> dict[str, Any]:
        if self._shared is not None and self._shared.in_unit_of_work:
            raise RuntimeError("BM25 verification cannot run inside a shared unit of work")
        conn = self._conn
        with self._own_tx(conn):
            return _nbm.verify(conn, self._row_to_node)

    def node_bm25_drop(self) -> None:
        with self._bootstrap_lock(), self._tx(immediate=True) as conn:
            _nbm.drop(conn)
        self._node_bm25_ok = False

    def node_bm25_rebuild(self) -> dict[str, Any]:
        """단일 DB의 색인 객체를 지우고 ``doc_nodes``에서 다시 만든다(#942).

        한 트랜잭션이므로 커밋 전에 끊기면 앞 색인이 그대로 남는다. 팩 하나의 쓰기가 아니므로 ``_tx()``
        대신 작업 단위를 직접 연다. 원본은 읽기만 한다. 다섯 파일은 ``node_bm25_drop`` 뒤 다시 열어 채운다.
        """
        from opencrab.ontology.bm25 import max_text_chars_setting

        if self._shared is None:
            raise RuntimeError("the node BM25 rebuild needs a single SQLite file")
        with self._bootstrap_lock(), self._shared.unit_of_work() as conn:
            self._prepare_node_bm25_rebuild(conn)
            _nbm.drop(conn)
            _nbm.ensure_schema(conn, max_text_chars_setting())
            while _nbm.backfill_step(
                conn, self._row_to_node, self._NODE_BM25_BACKFILL_BATCH
            )["state"] != _nbm.STATE_READY:
                pass
        self._node_bm25_ok = True
        return self.node_bm25_status()

    def _prepare_node_bm25_rebuild(self, conn: Any) -> None:
        """원본 표가 온전하고, 지울 표가 이 색인의 것이고, 지워도 다른 행이 바뀌지 않는지 확인한다. 아니면 예외를 낸다.

        색인 트리거는 옛 정의일 수 있으므로 먼저 지운다. 거부하면 작업 단위가 되돌린다.
        """
        from opencrab.stores._single_file import (
            PackWriteRejectedError,
            _schema_matches,
            ascii_identifier,
        )

        source = next(ddl for ddl in SQLITE.render_ddl(DOC_STORE_SCHEMA) if ddl.split()[5].strip('"') == "doc_nodes")
        objects = {ascii_identifier(row[1]): row for row in conn.execute(
            "SELECT type, name, tbl_name, sql FROM main.sqlite_master")}

        def matches(name: str, ddl: str) -> bool:
            return objects[name][0] == "table" and _schema_matches(name, "table", objects[name][3], ddl)

        if "doc_nodes" not in objects or not matches("doc_nodes", source):
            raise PackWriteRejectedError(
                "doc_nodes is missing or has an unsupported definition; restore the database from a backup")
        for name, ddl in _nbm.table_definitions().items():
            if name in objects and not matches(name, ddl):
                raise PackWriteRejectedError(f"the object is not a node BM25 index table: {name}")
        for name in _nbm.TRIGGERS:
            found = objects.get(name)
            if found is not None and (found[0] != "trigger" or ascii_identifier(found[2]) != "doc_nodes"):
                raise PackWriteRejectedError(f"index trigger name is used elsewhere: {name}")
            conn.execute(f"DROP TRIGGER IF EXISTS main.{name}")
        # 임시 객체의 가림, 예상 밖의 트리거, 연쇄 외래 키를 거부한다.
        self._shared._require_unshadowed_storage(conn)

    # ------------------------------------------------------------------
    # Source ingestion — override to keep the FTS5 shadow table in sync
    # ------------------------------------------------------------------

    def log_event(
        self, event_type: str, subject_id: str | None, details: dict[str, Any],
        timestamp: datetime | None = None,
    ) -> str:
        if self._shared is None:
            return super().log_event(event_type, subject_id, details, timestamp)
        self._require_available()
        import contextlib
        import os

        from opencrab.common.ids import time_ordered_id
        from opencrab.stores._json import dump_props

        event_id = time_ordered_id()
        from opencrab.locking import write_lock

        # 적재기도 이 길로 쓴다. 커밋 뒤의 체크포인트가 실패해도 예외 원문을 로그에 적지 않는다(#1197).
        transaction = self._shared.joined_tx() if self._shared.in_unit_of_work else self._shared.unit_of_work(safe_log=True)
        lock = contextlib.nullcontext() if self._shared.in_unit_of_work else write_lock(
            os.path.dirname(self._shared.db_path)
        )
        with lock, transaction as conn:
            conn.execute(
                "INSERT INTO audit_log (event_id, event_type, subject_id, details, timestamp) "
                "VALUES (?, ?, ?, ?, ?)",
                (event_id, event_type, subject_id, dump_props(details), (timestamp or datetime.now(UTC)).isoformat()),
            )
        return event_id

    def _reject_derived(self, identity: Any, reason: Exception) -> None:
        logger.warning("single SQLite derived protection rejected %r: derived_protection_rejected", identity)
        self._shared.mark_rollback_only()
        raise _sfts.DerivedRowProtectionError(f"{identity!r}: derived_protection_rejected") from reason

    def _requested_pack(self, identity: Any) -> str | None:
        if self._shared is None or not self._shared.in_unit_of_work or not self._shared_guarded():
            return None
        if self._shared._uow.delete_operation is not None:
            return None
        try:
            return self._shared.require_requested_pack()
        except Exception as exc:
            self._reject_derived(identity, exc)

    def _require_owner(self, raw: Any, requested: str, identity: Any, *, source: bool = False) -> None:
        try:
            properties, corrupted = decode_properties(raw)
            owner = properties.get("pack_id")
            if source and (
                owner is None or owner is False or owner == ""
                or (isinstance(owner, (int, float)) and not isinstance(owner, bool) and owner == 0)
            ):
                owner = properties.get("source")
            if corrupted or not isinstance(owner, str) or owner != requested:
                raise RuntimeError("stored owner differs from request pack")
        except Exception as exc:
            self._reject_derived(identity, exc)

    def foreign_node_ids(
        self, ids: list[str], pack_id: str, *, graph: bool, sources: bool = False, spaces: Mapping[str, str] | None = None,
    ) -> set[str]:
        if self._private_db:
            return super().foreign_node_ids(ids, pack_id, graph=False, sources=sources, spaces=spaces)
        if self._shared is not None or not graph:
            return super().foreign_node_ids(ids, pack_id, graph=graph, sources=sources, spaces=spaces)
        # The five-file layout keeps the graph in a separate database under the write lock.
        blocked = super().foreign_node_ids(ids, pack_id, graph=False, sources=sources, spaces=spaces)
        path = Path(self._db_path).with_name("graph.db")
        if path.exists():
            wanted, bind = SQLITE.in_string_array("node_id", ":ids")
            query = f"SELECT node_id, json_extract(properties, '$.pack_id') FROM graph_nodes WHERE {wanted}"
            with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
                blocked.update(key for key, tag in conn.execute(query, {"ids": bind(ids)}) if tag and tag != pack_id)
        return blocked

    def _source_guard(self, conn: Any, source_id: str, metadata: Any = None, *, writing: bool = False) -> bool:
        """동일 쓰기 단위에서 소유와 기반 행 없는 파생 행을 확인한다."""
        requested = self._requested_pack(source_id)
        row = conn.execute("SELECT metadata FROM main.doc_sources WHERE source_id=?", (source_id,)).fetchone()
        if writing:
            self._require_owner(metadata, requested, source_id, source=True)
        if row is not None:
            self._require_owner(row[0], requested, source_id, source=True)
            return True
        derived = conn.execute(
            "SELECT 1 FROM main.doc_source_integrity WHERE source_id=?", (source_id,)
        ).fetchone() or conn.execute(
            f"SELECT 1 FROM main.{_sfts.CONTENT} WHERE c0=? LIMIT 1", (source_id,)
        ).fetchone()
        if derived:
            reason = RuntimeError("source base row is absent; derived rows remain")
            if writing:
                self._reject_derived(source_id, reason)
            logger.warning("single SQLite source %r preserved: source_derived_rows_preserved", source_id)
        return False

    def _write_source_state(
        self,
        source_id: str,
        text: str,
        metadata: dict[str, Any],
        source_integrity: dict[str, str | int],
    ) -> str:
        """Write source state and the FTS shadow entry in one transaction."""
        if self._shared_guarded():
            with self._tx() as conn:
                self._ensure_source_change_log(conn)
                try:
                    self._source_guard(conn, source_id, metadata, writing=True)
                    source_params, integrity_params = self._source_write_params(
                        source_id, text, metadata, source_integrity
                    )
                    if self._fts_ok:
                        _sfts.delete_protected(conn, source_id)
                    conn.execute(self._source_upsert_sql(), source_params)
                    conn.execute(self._source_integrity_upsert_sql(), integrity_params)
                    if self._fts_ok:
                        _sfts.insert_protected(conn, source_id, text)
                except Exception as exc:
                    self._reject_derived(source_id, exc)
            return source_id
        source_params, integrity_params = self._source_write_params(
            source_id, text, metadata, source_integrity
        )
        statements: list[tuple[str, dict[str, Any]]] = [
            (self._source_upsert_sql(), source_params),
            (self._source_integrity_upsert_sql(), integrity_params),
        ]
        if self._fts_ok:
            statements.extend(
                [
                    (_sfts.delete_sql("= :source_id"), {"source_id": source_id}),
                    (
                        "INSERT INTO doc_sources_fts(source_id, text) VALUES (:source_id, :text)",
                        {"source_id": source_id, "text": _sfts.index_text(text)},
                    ),
                ]
            )
        with self._tx() as conn:
            self._ensure_source_change_log(conn)
            for sql, params in statements:
                conn.execute(sql, params)
        return source_id

    def _ensure_source_change_log(self, conn: Any) -> None:
        """#955: 원문 변경 기록이 없거나 정의가 다르면 이 쓰기 트랜잭션에서 만든다.

        읽기만 하는 프로세스는 만들지 않는다. 실패는 저장점까지만 되돌리고 호출자의 쓰기를 잇는다. 기록이
        없어도 검색 결과는 같고, 커밋마다 행 지도를 전부 다시 만든다. SQLite가 트랜잭션 전체를 되돌린
        실패는 호출자의 쓰기 실패로 올린다.
        """
        if self._source_change_log_failed or not self._fts_ok or _changes.installed(conn):
            return
        if not conn.in_transaction:
            # 먼저 열지 않으면 저장점의 해제가 커밋이 되고, 두 프로세스가 번갈아 만들 수 있다.
            conn.execute("BEGIN IMMEDIATE")
            if _changes.installed(conn):
                return
        try:
            _changes.install(conn, (_sfts.FTS, _nbm.FTS))
        except Exception as exc:
            self._source_change_log_failed = True
            logger.warning("source change log not built (exception=%s); every commit rebuilds the source FTS row map",
                           type(exc).__name__)
            if not conn.in_transaction:
                raise

    def upsert_source(
        self, source_id: str, text: str, metadata: dict[str, Any]
    ) -> str:
        """Write original source content with its FTS entry atomically."""
        from opencrab.stores._source_integrity import current_source_copy_state

        state = current_source_copy_state()
        if state is None:
            return self.write_source_original(source_id, text, metadata)
        return self.write_source_copy(source_id, text, metadata, state)

    def get_source(self, source_id: str) -> dict[str, Any] | None:
        if not self._shared_guarded():
            return super().get_source(source_id)
        from opencrab.common.graph_identity import (
            GraphPropertyValidationError,
            PropertyDecodeDepthError,
            parse_properties_object,
        )

        self._require_available()
        row = self._fetch_one(
            "SELECT source_id, text, metadata, ingested_at FROM main.doc_sources WHERE source_id=:source_id",
            {"source_id": source_id},
        )
        if row is None:
            return None
        corrupted = False
        try:
            metadata = parse_properties_object(
                self._row_get(row, "metadata"), _classify_decode_depth=True
            )
        except PropertyDecodeDepthError:
            raise
        except GraphPropertyValidationError:
            metadata, corrupted = {}, True
        from opencrab.stores._sql_doc_base import _ts_str

        entry = {
            "source_id": self._row_get(row, "source_id"),
            "text": self._row_get(row, "text"),
            "metadata": metadata,
            "ingested_at": _ts_str(self._row_get(row, "ingested_at")),
        }
        if corrupted:
            entry["property_decode_error"] = True
        return entry

    def rewrite_source_metadata(self, source_id, metadata, source_state):
        if not self._shared_guarded():
            return super().rewrite_source_metadata(source_id, metadata, source_state)
        with self._tx(immediate=True) as conn:
            from opencrab.versions.owned import owned_source_ids

            # 판본 소유 원문은 메타데이터 재작성을 건너뛴다(#808 계약 10.3절). 트리거가 거부하기 전에 뺀다.
            if owned_source_ids(conn, [source_id]):
                return None
            try:
                self._source_guard(conn, source_id, metadata, writing=True)
                row = conn.execute(
                    self._source_state_join("s.source_id=:source_id"), {"source_id": source_id}
                ).fetchone()
                current = self._source_state_from_row(row) if row is not None else None
                if current is None or current != source_state:
                    raise ValueError("source state changed before metadata rewrite")
                return self.write_source_copy(source_id, current.text, metadata, current)
            except Exception as exc:
                self._reject_derived(source_id, exc)

    def delete_sources_with_state(self, source_ids: list[str]) -> int:
        if not source_ids:
            return 0
        if self._shared_guarded():
            with self._tx() as conn:
                count = 0
                for source_id in source_ids:
                    try:
                        if not self._source_guard(conn, source_id):
                            continue
                        if self._fts_ok:
                            _sfts.delete_protected(conn, source_id)
                        conn.execute("DELETE FROM main.doc_source_integrity WHERE source_id=?", (source_id,))
                        count += conn.execute(
                            "DELETE FROM main.doc_sources WHERE source_id=?", (source_id,)
                        ).rowcount
                    except Exception as exc:
                        self._reject_derived(source_id, exc)
            return count
        placeholders = ", ".join(f":sid_{index}" for index in range(len(source_ids)))
        params = {f"sid_{index}": source_id for index, source_id in enumerate(source_ids)}
        statements = [
            (
                f"DELETE FROM {self._table('doc_sources')} WHERE source_id IN ({placeholders})",
                params,
            ),
            (
                f"DELETE FROM {self._table('doc_source_integrity')} "
                f"WHERE source_id IN ({placeholders})",
                params,
            ),
        ]
        if self._fts_ok:
            statements.append((_sfts.delete_sql(f"IN ({placeholders})"), params))
        return self._exec_scoped_write_many(statements)[0]

    def source_fts_report(self) -> dict[str, Any]:
        """#642: counts of the source FTS rows from one read snapshot."""
        self._require_available()
        conn = self._conn
        with contextlib.nullcontext() if conn.in_transaction else self._own_tx(conn):
            return _sfts.report(conn)

    def prune_orphan_source_fts(self) -> dict[str, Any]:
        """#642: delete the FTS rows that have no doc_sources row.

        One write transaction finds and deletes the rows. Only the operator
        command ``packs source-fts-orphans --apply`` calls this method, under
        write.lock. An orphan row has no pack, so the single SQLite file opens
        the unit of work itself, as ``node_bm25_rebuild`` does (#686).
        """
        with self._source_fts_write() as conn:
            return _sfts.prune_orphans(conn)

    def refresh_source_fts(self, ids: list[int]) -> int:
        """Refresh one batch of source index rows under the operator's write.lock."""
        with self._source_fts_write() as conn:
            return _sfts.refresh_batch(conn, ids, protected=self._shared is not None)

    @contextlib.contextmanager
    def _source_fts_write(self) -> Iterator[sqlite3.Connection]:
        """Open a maintenance transaction for the source index only."""
        self._require_available()
        if not self._fts_ok:
            raise RuntimeError("the source FTS index is not available")
        shared = self._shared
        transaction = self._tx(immediate=True) if shared is None else shared.unit_of_work()
        with self._bootstrap_lock(), transaction as conn:
            if shared is not None:
                shared._require_unshadowed_storage(conn)
                _sfts.require_definitions(conn)
            yield conn

    def keyword_search(
        self,
        query: str,
        *,
        pack_ids: list[str],
        include_unpackaged: bool = False,
        limit: int = 20,
        spaces: list[str] | None = None,
        version: Any = None,
    ) -> list[dict[str, Any]]:
        """본문(doc_sources) FTS5 키워드 검색 — 하이브리드 키워드 레그.

        백엔드-중립 인터페이스: 호출측은 ``supports_keyword`` 로 가용성 확인 후 사용.
        질의는 \\w+ 토큰만 추출해 각 토큰을 따옴표로 감싸 OR 결합 → FTS5 연산자
        주입/구문오류 방지(따옴표·별표·연산자 입력도 안전).
        반환: [{source_id, node_id, text, metadata, score}] (score 높을수록 우수).

        RANK (#814): ``score`` is the FTS5 bm25 formula with the statistics
        of the FTS rows whose source is in ``pack_ids`` (``_source_fts_rank``,
        docs/issue-814-fts-scope-stats.md). A source outside the requested
        packs does not change the result, the order or the score. ``spaces``
        filters the results but not the statistics. Equal scores keep FTS
        rowid order.

        ``spaces`` (issue #52): strict space-membership filter on the matched
        in-scope rows, before the ``limit`` cut. Since #1307 the row map has
        the space of each source (``self._dialect.json_get_safe`` on
        ``s.metadata``, '$.space').

        PACK FILTER (issue #147 §3.6; #814 moved it into the row map): a row
        is in scope when ``json_truthy_text(s.metadata, 'pack_id')`` equals a
        requested pack id, compared as bytes. History: the OLD implementation lazily imported
        ``opencrab.ontology.pack_provenance.matches_pack_filter`` inside this
        method, applied it AFTER an overfetch (``max(1, limit) * 5`` rows),
        and treated an import failure as "no filter" (``matches_pack_filter
        = None`` → every overfetched row passed) -- a fail-OPEN fallback on
        top of a filter (``matches_pack_filter``/``infer_pack_id``) that
        also inferred ``pack_id`` from ``source_path``/``source_id`` regex
        matches, which is spoofable by anything that can set its own
        metadata. Both are gone, and so is the ``* 5`` overfetch: every row
        that reaches the ``limit`` cut already matched every filter.

        ``pack_ids`` has NO DEFAULT (every authorized caller must supply a
        concrete scope) -- empty ``pack_ids`` returns ``[]`` WITHOUT
        querying, never "everything". ``limit <= 0`` (issue #139, same
        contract as ``_graph_protocol.py``'s ``export_nodes``, issue #120):
        returns ``[]`` WITHOUT querying, checked ahead of the ``self._conn``
        access below so a fresh worker thread's first call does not trigger
        ``_new_conn()``'s ``PRAGMA`` side effects before the guard fires.
        ``include_unpackaged`` is ACCEPTED but
        IGNORED under this predicate: ``json_truthy_text`` returns SQL NULL
        for a missing/falsy pack_id, and NULL never satisfies ``IN``
        membership on any dialect -- there is no "OR pack_id IS NULL" branch
        to gate, because an authorized read-scope caller must never see
        unpackaged rows regardless (invariant 5; the old post-filter's
        escape hatch has no equivalent once that post-filter is gone). Kept
        in the signature only so an existing caller passing it does not
        immediately ``TypeError``.

        ERROR PROPAGATION (issue #147 §3.4(c)): unlike the old version, a
        failure in this query is NOT swallowed. The old broad
        ``except Exception: logger.warning(...); return []`` existed for a
        malformed FTS5 MATCH expression, but the MATCH text here is built
        exclusively from ``\\w+``-only tokens (see above) -- it can never
        contain an FTS5 operator or unescaped quote, so that failure mode
        was never actually reachable through this method's public
        parameters. Removing the swallow means a genuine pack-predicate/bind
        error (a bug) surfaces as an exception instead of silently becoming
        an empty search leg -- the same class of "oh no exception → 0
        results, unnoticed" swallow issue #147 §3.4(c) closes for the
        vector/graph legs.

        UNREADABLE METADATA (#763): the rank can select a row whose
        metadata ``json.loads`` cannot decode, for example JSON5 text. The
        method skips such a row and returns the other hits. It logs one
        warning with the skip count. A skipped row still counts against the
        ``limit`` cut, so the method can return fewer than ``limit`` hits.

        VERSIONS (#810 HS1): ``version`` is the call's ``VersionScope`` or
        None. With it, the space condition of the rank becomes the source row
        condition of the scope (acceptance and revision node space for a
        revision source, metadata space for any other row). It filters the
        candidates before the scores and the cut; the statistics stay the same.
        """
        if not self._available or not self._fts_ok:
            return []
        if not pack_ids or limit <= 0:
            return []
        if not _frank.phrases(query):
            return []
        if not self._conn:
            return []
        found = self._keyword_ranked(query, pack_ids, spaces, limit, version)
        skipped = 0

        def shaped(rows: Sequence[tuple[_frank.Hit, Any]]) -> list[dict[str, Any]]:
            nonlocal skipped
            read = [(hit, row, _hit_metadata(row["meta"])) for hit, row in rows]
            hits = [_keyword_hit(hit, row, meta) for hit, row, meta in read if meta is not None]
            skipped += len(read) - len(hits)
            return hits

        out = found.changed(shaped)
        _warn_skipped_hits(skipped)
        return out

    def _keyword_scope(
        self, pack_ids: list[str], spaces: list[str] | None, version: Any = None
    ) -> _frank.Scope:
        """Packs and spaces of one FTS keyword call (#147 pack predicate, #52 spaces).

        #810 HS1: with ``version`` a revision row must meet the acceptance condition of the
        scope and have its revision node in ``spaces``. The spaces of the metadata decide
        the other rows. #842: with no version in the scope there is no accepted revision.
        """
        packs = tuple(sorted({p for p in pack_ids if p}))
        pack_expr = self._dialect.json_truthy_text("s.metadata", "pack_id")
        wanted = tuple(spaces) if spaces else None
        if version is None:
            return _frank.Scope(pack_expr, packs, wanted)
        if not version.present:
            return _frank.Scope(pack_expr, packs, wanted, exclude_revisions=True)
        return _frank.Scope(pack_expr, packs, wanted, version.revision_sql("s.source_id", spaces))

    def _keyword_ranked(
        self,
        query: str,
        pack_ids: list[str],
        spaces: list[str] | None,
        limit: int,
        version: Any = None,
    ) -> WordHits:
        """Rank in one read snapshot and read the rows of the first ``limit`` hits.

        Also the rows behind them with a rare sure name, and the common sure names (#1322).

        When the thread connection has no transaction, the store opens the
        read transaction on its own read connection (``_fts_read_conn``). A
        statement that the caller keeps open on the thread connection holds an
        older snapshot, and the #667 token rule would then accept a row map of
        that snapshot (#814 verdict 2). A caller transaction stays open, uses
        the thread connection and gets no cache, because its snapshot may hold
        uncommitted writes.
        """
        scope = self._keyword_scope(pack_ids, spaces, version)
        conn = self._conn
        own = not conn.in_transaction
        if own:
            conn = self._fts_read_conn()
        cache = self._fts_scope_cache
        open_cache = self._fts_cache_opener(conn) if own else None

        def attempt(open_cache: Any) -> WordHits | None:
            ranked = _frank.rank(conn, query, scope, committed=own, open_cache=open_cache)
            hits = ranked.top(limit)
            if version is not None:
                # #810 HS1 (design 13): the record line of this snapshot.
                version.check_epoch(conn)
            rows = self._keyword_rows(conn, scope, [*hits, *ranked.more(limit)])
            return None if rows is None else WordHits(
                rows[:len(hits)], absent_names=ranked.absent_names, more=rows[len(hits):], common_names=ranked.common_names)

        with self._own_tx(conn) if own else contextlib.nullcontext():
            try:
                found = attempt(open_cache)
            except _frank.FrequencyInversionError:
                found = None
            if found is None:
                # Lead ruling (#814, #955): drop the cache and rank once more without it
                # in the same snapshot. A second mismatch is a defect.
                logger.warning("source FTS rank does not match the snapshot; "
                               "recompute without the scope cache")
                if cache is not None:
                    cache.clear()
                found = attempt(None)
                if found is None:
                    raise RuntimeError("source FTS rank does not match the snapshot")
            return found

    def _fts_cache_opener(self, conn: Any) -> Callable[[], Any] | None:
        """Call this before the read transaction on ``conn`` starts. The result opens the
        row map cache after the first read of that transaction. None means no cache."""
        token_source, cache = self._bm25_token, self._fts_scope_cache
        if token_source is None or cache is None:
            return None
        # #667 rule: read the version token before BEGIN and confirm it after the
        # first read pins the snapshot. Equal tokens mean no commit in between.
        # #955: the change log position is a value of the snapshot itself, so it
        # needs no confirmation. The token still turns the cache off for a closed
        # store and a replaced file.
        pre, stamp = token_source.read()

        def open_cache() -> Any:
            if pre is None:
                return None
            position = _changes.position(conn)
            if position is not None:
                return cache.bind(position, stamp, token_source.read()[1])
            return cache.bind(pre, stamp) if token_source() == pre else None

        return open_cache

    def warm(self) -> bool:
        """Build the row map that the first source search of a process needs (#959).

        It only reads. False means that this store has nothing to build.
        """
        if not self.supports_keyword or self._conn.in_transaction:
            return False
        conn = self._fts_read_conn()
        open_cache = self._fts_cache_opener(conn)
        if open_cache is None:
            return False
        with self._own_tx(conn):
            return _frank.load_row_map(conn, self._dialect.json_truthy_text("s.metadata", "pack_id"), open_cache)

    def row_map_behind(self) -> Hashable | None:
        """The present position of the sources when the next source search has no map to repair (#1253).

        That search then builds the whole row map. ``None`` when it has the map or repairs it. A
        repair that does not agree with the index still ends in a build, and only the search sees
        that. The position is equal between two calls when no source changed. The call reads some
        rows by key and changes no cache.
        """
        token_source, cache = self._bm25_token, self._fts_scope_cache
        # The token is None for a closed store and for a file that is not the one this store opened.
        if cache is None or token_source is None or token_source() is None:
            return None
        if not self.supports_keyword or self._conn.in_transaction:
            return None
        conn = self._fts_read_conn()
        with self._own_tx(conn):
            return _frank.build_position(conn, self._dialect.json_truthy_text("s.metadata", "pack_id"), cache)

    def _fts_read_conn(self) -> Any:
        """This thread's read connection for the two FTS5 searches (#814, #851).

        Only the searches and the warm start use it, one after the
        other, and every statement there is read to the end or closed. So no statement
        holds an old snapshot between searches, and the first read of a search
        takes the latest snapshot. ``close`` closes it.

        A private database exists only on the thread connection, so the searches
        use that connection. Such a store has no cache.
        """
        if self._private_db:
            return self._conn
        holder = getattr(self._fts_read, "holder", None)
        if holder is None:
            conn = self._new_conn()
            if self.supports_keyword:
                _frank.open_word_list(conn)
            with self._fts_read_lock:
                self._fts_read_conns.append(conn)
            holder = _ReadConn(conn)
            # The thread-local value goes away when the thread ends. The connection
            # then closes, so ended threads leave no open connection behind.
            # At the end of the process it does nothing: a daemon thread can still read on the
            # connection (#959), and a close under a running statement can crash the process.
            weakref.finalize(holder, _release_read_conn, weakref.ref(self), conn).atexit = False
            self._fts_read.holder = holder
        return holder.conn

    def _drop_read_conn(self, conn: Any) -> None:
        """Close one read connection unless ``close`` already took it."""
        with self._fts_read_lock:
            if not any(c is conn for c in self._fts_read_conns):
                return
            self._fts_read_conns = [c for c in self._fts_read_conns if c is not conn]
        self._discard_conn(conn)

    @staticmethod
    def _keyword_rows(
        conn: Any, scope: _frank.Scope, hits: list[_frank.Hit]
    ) -> list[tuple[_frank.Hit, Any]] | None:
        """Read the text rows of ``hits``. ``None`` when a row is absent or has another pack.

        The rank and this read see one snapshot, so each hit row is there with the
        pack of the rank. A mismatch must not return the text of a source outside
        the requested packs.
        """
        if not hits:
            return []
        rows = {
            r["rid"]: r
            for r in conn.execute(
                f"SELECT c.id AS rid, c.c0 AS sid, s.text AS text, s.metadata AS meta, "
                f"CAST(({scope.pack_expr}) AS BLOB) AS pack "
                f"FROM {_sfts.CONTENT} c JOIN doc_sources s ON s.source_id = c.c0 "
                "WHERE c.id IN (SELECT value FROM json_each(:ids))",
                # One JSON array bind, whatever the hit count (SQL variable limit).
                {"ids": "[" + ",".join(str(int(h.rowid)) for h in hits) + "]"},
            )
        }
        for h in hits:
            row = rows.get(h.rowid)
            if row is None or row["pack"] != h.pack_id.encode("utf-8", "surrogatepass"):
                return None
        return [(h, rows[h.rowid]) for h in hits]
