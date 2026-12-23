"""
PostgreSQL-backed document store — PG mode 4-store integration (doc axis).

Contract source: opencrab/stores/local_sql_doc_store.py (SQLite backend).
This module implements the same public methods with the same signatures and
return shapes: upsert_node_doc, get_node_doc, list_nodes, bm25_fingerprint,
delete_node_doc, upsert_source, keyword_search, get_source, list_sources,
log_event, get_audit_log, collection_stats, ping, close, plus the
available/supports_keyword properties.

STAGE 6a F2: the 13-method surface (everything but keyword_search) is
inherited from ``_SqlDocStoreBase`` (opencrab/stores/_sql_doc_base.py),
parameterised by the POSTGRES ``SqlDialect`` (opencrab/stores/_sql_dialect.py).
This module owns connection/engine management, DDL bootstrap, lifecycle, and
keyword_search — see _sql_doc_base.py's module docstring for the adoption
contract.

SCHEMA: three tables mirror LocalSQLDocStore 1:1 — TEXT JSON columns become
JSONB, TEXT timestamp columns become TIMESTAMPTZ. DDL is rendered from the
shared ``DOC_STORE_SCHEMA`` spec via ``POSTGRES.render_ddl(...)``.

KEYWORD SEARCH: LocalSQLDocStore uses SQLite FTS5 + bm25(). PG has no FTS5,
so keyword_search here uses:
  - to_tsvector('simple', text) + plainto_tsquery('simple', :q) + ts_rank
    for the primary full-text leg (GIN index on to_tsvector('simple', text)).
  - a trigram ILIKE fallback (pg_trgm's similarity() + a GIN
    (text gin_trgm_ops) index) when the query contains any short token
    (< 3 chars), since to_tsquery only matches whole normalised lexemes and
    can't do substring/short-token matching the way FTS5's tokenizer can.
Score direction: "higher is better" in both branches (ts_rank / similarity
are already higher-is-better, unlike SQLite's bm25() which is
lower-is-better and gets sign-flipped in LocalSQLDocStore.keyword_search).

LIFECYCLE NOTE: close() disposes the engine only when this store created it
from a DSN string. When an external SQLAlchemy Engine is injected, the
caller owns its lifecycle and close() is a no-op (unlike
LocalSQLDocStore.close(), which always closes its own connections).
"""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from typing import Any

from opencrab.ontology.text_cues import question_units, question_words, without_particles
from opencrab.stores._graph_common import IDENT_RE as _SCHEMA_IDENT_RE
from opencrab.stores._graph_common import decode_properties
from opencrab.stores._pg_data_dir import pack_write
from opencrab.stores._source_integrity import complete_integrity, unknown_integrity
from opencrab.stores._sql_dialect import POSTGRES
from opencrab.stores._sql_doc_base import DOC_STORE_SCHEMA, _SqlDocStoreBase

logger = logging.getLogger(__name__)


class PgDocStore(_SqlDocStoreBase):
    """PostgreSQL-backed document store with the same interface as LocalSQLDocStore."""

    # JSONB cannot hold U+0000. ``write_source`` reads this before the first write (#1010).
    refuses_nul = True
    _dialect = POSTGRES

    def __init__(self, dsn_or_engine: Any, schema: str = "public", *, pg_uow: Any = None) -> None:
        if pg_uow is not None and pg_uow.active:
            raise RuntimeError("PG store cannot initialize inside a shared unit")
        if not _SCHEMA_IDENT_RE.match(schema):
            raise ValueError(f"Invalid schema identifier: {schema!r}")
        self._schema = schema
        self._available = False
        self._kw_ok = False
        self._owns_engine = False

        from sqlalchemy import text
        from sqlalchemy.engine import Engine

        self._text = text

        if isinstance(dsn_or_engine, Engine):
            self._engine = dsn_or_engine
        else:
            from sqlalchemy import create_engine

            from opencrab.stores._pg_url import normalize_pg_url, pg_connect_args

            # hide_parameters(#888): 예외 문장과 로그에 바인드 매개변수를 싣지 않는다.
            self._engine = create_engine(normalize_pg_url(str(dsn_or_engine)), hide_parameters=True,
                                         connect_args=pg_connect_args(str(dsn_or_engine)))
            self._owns_engine = True

        if pg_uow is not None and pg_uow.engine is not self._engine:
            raise ValueError("PostgreSQL unit of work uses a different engine")
        self._pg_uow = pg_uow
        self._init_db()

    # ------------------------------------------------------------------
    # Connection helper
    # ------------------------------------------------------------------

    @contextmanager
    def _conn(self, write: bool = False):
        uow = getattr(self, "_pg_uow", None)
        cm = uow.connection(write=write) if uow is not None else (
            pack_write(self._engine, schema=self._schema) if write else self._engine.connect()
        )
        with cm as conn:
            conn.execute(self._text("SET TIME ZONE 'UTC'"))
            yield conn

    # ------------------------------------------------------------------
    # _SqlDocStoreBase hooks
    # ------------------------------------------------------------------

    def _table(self, name: str) -> str:
        return f'"{self._schema}".{name}'

    def _fetch_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
        with self._conn() as conn:
            return conn.execute(self._text(sql), params).fetchall()

    def _fetch_one(self, sql: str, params: dict[str, Any]) -> Any | None:
        with self._conn() as conn:
            return conn.execute(self._text(sql), params).fetchone()

    def _exec_write(self, sql: str, params: dict[str, Any]) -> int:
        with self._conn(write=True) as conn:
            return conn.execute(self._text(sql), params).rowcount

    def _exec_audit_write(self, sql: str, params: dict[str, Any]) -> int:
        uow = getattr(self, "_pg_uow", None)
        if uow is not None and uow.active:
            return self._exec_write(sql, params)
        with self._engine.begin() as conn:
            conn.execute(self._text("SET TIME ZONE 'UTC'"))
            return conn.execute(self._text(sql), params).rowcount

    def _exec_write_many(self, statements: list[tuple[str, dict[str, Any]]]) -> list[int]:
        with self._conn(write=True) as conn:
            return [conn.execute(self._text(sql), params).rowcount for sql, params in statements]

    def _row_get(self, row: Any, name: str) -> Any:
        return row._mapping[name]

    def _require_available(self) -> None:
        if not self._available:
            raise RuntimeError(f"{type(self).__name__} is not available.")

    def _write_source_state(
        self,
        source_id: str,
        text: str,
        metadata: dict[str, Any],
        source_integrity: dict[str, str | int],
    ) -> str:
        """Write the source serialization row before its helper state."""
        source_params, integrity_params = self._source_write_params(
            source_id, text, metadata, source_integrity
        )
        with self._conn(write=True) as conn:
            conn.execute(self._text(self._source_upsert_sql()), source_params)
            conn.execute(
                self._text(
                    f"SELECT source_id FROM {self._table('doc_sources')} "
                    "WHERE source_id=:source_id FOR UPDATE"
                ),
                {"source_id": source_id},
            ).one()
            conn.execute(self._text(self._source_integrity_upsert_sql()), integrity_params)
        return source_id

    def rewrite_source_metadata(
        self, source_id: str, metadata: dict[str, Any], source_state: Any
    ) -> str:
        """Rewrite metadata only after a source-first locked state read."""
        self._require_available()
        with self._conn(write=True) as conn:
            locked = conn.execute(
                self._text(
                    f"SELECT source_id FROM {self._table('doc_sources')} "
                    "WHERE source_id=:source_id FOR UPDATE"
                ),
                {"source_id": source_id},
            ).fetchone()
            if locked is None:
                raise ValueError("source state changed before metadata rewrite")
            row = conn.execute(
                self._text(self._source_state_join("s.source_id=:source_id")),
                {"source_id": source_id},
            ).fetchone()
            current = self._source_state_from_row(row) if row is not None else None
            if current is None or current != source_state:
                raise ValueError("source state changed before metadata rewrite")
            source_params, integrity_params = self._source_write_params(
                source_id,
                current.text,
                metadata,
                complete_integrity(current.text_digest)
                if current.complete and current.text_digest
                else unknown_integrity(),
            )
            conn.execute(self._text(self._source_upsert_sql()), source_params)
            conn.execute(self._text(self._source_integrity_upsert_sql()), integrity_params)
        return source_id

    def delete_sources_with_state(self, source_ids: list[str]) -> int:
        """Delete each source before its helper state in one transaction."""
        self._require_available()
        if not source_ids:
            return 0
        deleted = 0
        with self._conn(write=True) as conn:
            for source_id in sorted(set(source_ids)):
                row = conn.execute(
                    self._text(
                        f"DELETE FROM {self._table('doc_sources')} "
                        "WHERE source_id=:source_id RETURNING source_id"
                    ),
                    {"source_id": source_id},
                ).fetchone()
                if row is None:
                    continue
                if self._row_get(row, "source_id") != source_id:
                    raise RuntimeError("source delete returned an unexpected ID")
                conn.execute(
                    self._text(
                        f"DELETE FROM {self._table('doc_source_integrity')} "
                        "WHERE source_id=:source_id"
                    ),
                    {"source_id": source_id},
                )
                deleted += 1
        return deleted

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _init_db(self) -> None:
        try:
            with self._engine.begin() as conn:
                if self._schema != "public":
                    conn.execute(self._text(f'CREATE SCHEMA IF NOT EXISTS "{self._schema}"'))
                for ddl in POSTGRES.render_ddl(DOC_STORE_SCHEMA, schema_name=self._schema):
                    conn.execute(self._text(ddl))
            self._available = True
            logger.info("PgDocStore initialised (schema=%s)", self._schema)
        except Exception as exc:
            logger.warning("PgDocStore init failed: %s", exc)
            self._available = False
            return

        # Keyword search capability: pg_trgm extension + GIN indexes.
        # Graceful-disable (supports_keyword=False) if the extension can't be
        # created (e.g. no superuser privilege) rather than raising.
        try:
            with self._engine.begin() as conn:
                conn.execute(self._text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
                conn.execute(
                    self._text(
                        f"CREATE INDEX IF NOT EXISTS idx_doc_sources_fts"
                        f" ON {self._table('doc_sources')} USING GIN (to_tsvector('simple', text))"
                    )
                )
                conn.execute(
                    self._text(
                        f"CREATE INDEX IF NOT EXISTS idx_doc_sources_trgm"
                        f" ON {self._table('doc_sources')} USING GIN (text gin_trgm_ops)"
                    )
                )
            self._kw_ok = True
        except Exception as exc:
            logger.warning("Keyword search index unavailable (graceful): %s", exc)
            self._kw_ok = False

    @property
    def available(self) -> bool:
        return self._available

    @property
    def supports_keyword(self) -> bool:
        return self._available and self._kw_ok

    def ping(self) -> bool:
        try:
            with self._engine.connect() as conn:
                conn.execute(self._text("SELECT 1"))
            return True
        except Exception:
            return False

    def close(self) -> None:
        if self._owns_engine:
            try:
                self._engine.dispose()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Keyword search — PG-specific (tsvector/ts_rank + pg_trgm ILIKE
    # fallback); not provided by _SqlDocStoreBase, see its class docstring.
    # ------------------------------------------------------------------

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
        """``spaces`` (issue #52): strict space-membership filter pushed into
        the WHERE clause (``metadata->>'space' IN (...)``) ahead of LIMIT.

        VERSIONS (#882, #810 6.4): ``version`` is the call's ``VersionScope``
        or None. With it the space condition is the scope's source row
        condition on the outer row id ``d.source_id``, in BOTH query branches
        ahead of ``LIMIT``. The query then runs in the scope's read snapshot,
        after the record line check.

        PACK FILTER (issue #147 §3.6, rewritten from a Python post-filter to
        SQL -- mirrors ``LocalSQLDocStore.keyword_search``'s identical
        rewrite; see its docstring for the full rationale). The OLD
        implementation lazily imported ``matches_pack_filter``, applied it
        AFTER an ``overfetch = max(1, limit) * 5`` rows, and fell back to
        "no filter" on import failure. Both are gone: the predicate is now
        ``json_truthy_text(metadata,'pack_id') = ANY(CAST(:packs AS
        text[]))`` (via ``self._dialect.in_string_array``), pushed into the
        SAME WHERE clause as ``spaces``, in BOTH query branches below
        (short-token ILIKE and tsvector), ahead of ``LIMIT`` -- so the ``*
        5`` overfetch is also gone; every row that reaches ``LIMIT`` already
        matched every filter.

        ``pack_ids`` has NO DEFAULT -- empty ``pack_ids`` returns ``[]``
        WITHOUT querying. ``limit <= 0`` (issue #139, same contract as
        ``_graph_protocol.py``'s ``export_nodes``, issue #120): returns
        ``[]`` WITHOUT querying. ``include_unpackaged`` is ACCEPTED but IGNORED:
        ``json_truthy_text`` returns SQL NULL for a missing/falsy pack_id,
        and NULL never satisfies ``= ANY(...)`` membership -- there is no
        "OR pack_id IS NULL" branch to gate (same reasoning as
        ``LocalSQLDocStore.keyword_search``). Kept in the signature only so
        an existing caller passing it does not immediately ``TypeError``.

        ERROR PROPAGATION: the OLD broad ``except Exception:
        logger.warning(...); return []`` around the whole query is REMOVED
        (issue #147 §3.4(c)) -- it used to swallow a genuine pack-predicate/
        bind error into a silent empty search leg, the same "exception → 0
        results, unnoticed" class closed for the vector/graph legs. A
        real query error now propagates.

        #402 (design.md §2 item 33, decided against a Cluster C marking
        branch here): a non-object ``metadata`` value can NEVER reach this
        method's row loop. The same ``json_truthy_text(metadata,'pack_id')
        = ANY(...)`` predicate above evaluates to SQL NULL for ANY
        non-object JSON (array/scalar), for the same reason it does for a
        missing/falsy ``pack_id`` -- so that row is excluded by the WHERE
        clause itself, before ``decode_properties()`` ever sees it. This
        held for the pre-#402 code too (``_as_dict`` sat behind the exact
        same predicate), confirmed by running this method's own reachability
        test against both the old and the new implementation: neither one
        can produce a marked or leaked corrupted row through this call path.
        ``decode_properties()`` is still used below -- it is the project's
        one normalisation point for a JSONB column that may already be a
        dict (psycopg2) -- but its ``corrupted`` flag is intentionally
        discarded rather than exposed as ``property_decode_error``: adding
        that field here would be dead code with no test able to exercise it
        honestly. If a future change ever lets an unfiltered or
        differently-filtered row through this loop, add the marking back
        alongside a test that reaches it through that new path."""
        if not self._available or not self._kw_ok:
            return []
        if not pack_ids or limit <= 0:
            return []

        toks = re.findall(r"\w+", query or "", flags=re.UNICODE)
        if not toks:
            return []

        # #1062, #1063: a word with a particle ("ZX90R에서", "해고를") also matches as the word alone. The
        # branch and the rank follow the question without the particle.
        toks += [stem for word in question_words(query) for stem in word.stems if stem != word.token]
        bare = without_particles(query)
        short_token = any(len(t) < 3 for t in toks)
        table = self._table("doc_sources")

        space_where = ""
        space_params: dict[str, Any] = {}
        meta_space = None
        if spaces:
            placeholders = ", ".join(f":sp{i}" for i in range(len(spaces)))
            meta_space = f"d.metadata->>'space' IN ({placeholders})"
            space_where = f" AND {meta_space}"
            space_params = {f"sp{i}": s for i, s in enumerate(spaces)}
        if version is not None:
            space_where = f" AND {version.source_sql('d.source_id', meta_space, spaces)}"

        pack_expr = self._dialect.json_truthy_text("d.metadata", "pack_id")
        pack_frag, transform = self._dialect.in_string_array(pack_expr, ":packs")
        pack_params = {"packs": transform(sorted(set(pack_ids)))}

        snapshot = version.pg_snapshot() if version is not None else self._conn()
        with snapshot as conn:
            if short_token:
                conditions = " OR ".join(f"d.text ILIKE :t{i}" for i in range(len(toks)))
                params: dict[str, Any] = {
                    f"t{i}": f"%{t}%" for i, t in enumerate(toks)
                }
                params.update({"qraw": bare, "lim": limit, **space_params, **pack_params})
                rows = conn.execute(
                    self._text(
                        f"""
                        SELECT d.source_id, d.text, d.metadata, similarity(d.text, :qraw) AS rank
                        FROM {table} d
                        WHERE ({conditions}){space_where} AND {pack_frag}
                        ORDER BY rank DESC
                        LIMIT :lim
                        """
                    ),
                    params,
                ).fetchall()
            else:
                # Every word must be there, in any of its forms (#1063). So the question is one AND query, and
                # ts_rank sees the distance of the words. A code is several lexemes, so its forms are too.
                # The longest unit comes first: "ABC" must not change a part of "ABC-1234" before it matches.
                tsquery = "plainto_tsquery('simple', :q)"
                word_params: dict[str, Any] = {}
                for i, (unit, forms) in enumerate(sorted(question_units(query), key=lambda u: -len(u[0]))):
                    if len(forms) == 1:
                        continue
                    # A unit has only word characters, "." and "-", so the quotes are safe.
                    word_params |= {f"w{i}": unit, f"f{i}": " | ".join(f"'{form}'" for form in forms)}
                    tsquery = f"ts_rewrite({tsquery}, plainto_tsquery('simple', :w{i}), to_tsquery('simple', :f{i}))"
                ts_rank = f"ts_rank(to_tsvector('simple', d.text), {tsquery})"
                rows = conn.execute(
                    self._text(
                        f"""
                        SELECT d.source_id, d.text, d.metadata,
                               {ts_rank} AS rank
                        FROM {table} d
                        WHERE to_tsvector('simple', d.text) @@ {tsquery}{space_where} AND {pack_frag}
                        ORDER BY rank DESC
                        LIMIT :lim
                        """
                    ),
                    {"q": query, **word_params, "lim": limit, **space_params, **pack_params},
                ).fetchall()

        out: list[dict[str, Any]] = []
        for source_id, text, meta_raw, rank in rows:
            # #402: decode_properties() is kept as the one normalisation
            # point for meta_raw (a JSONB column psycopg2 may already hand
            # back as a dict) -- but a non-object metadata value can never
            # reach this loop (see this method's docstring), so its
            # ``corrupted`` flag is intentionally discarded here rather than
            # exposed as ``property_decode_error``.
            meta, _corrupted = decode_properties(meta_raw)
            entry = {
                "source_id": source_id,
                "node_id": meta.get("node_id") or source_id,
                "text": text,
                "metadata": meta,
                "score": float(rank or 0.0),
            }
            out.append(entry)
            if len(out) >= limit:
                break
        return out
