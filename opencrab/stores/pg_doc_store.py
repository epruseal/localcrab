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

KEYWORD SEARCH (#1113, #559): PG has no FTS5, so keyword_search uses the GIN
index on ``to_tsvector('simple', text)``. The words of the question and their
forms are those of the SQLite search (``text_cues.question_words``). One word
is enough to find a source. The order is the sum of the weights of the words
in the source, then ``ts_rank``. A rare word weighs more, so a source with
every word comes first. ``score`` is higher for a better source, but its
scale is not the scale of the SQLite score.

The pg_trgm extension and the index ``idx_doc_sources_trgm`` have no reader
since #1113. They stay, because removing them is a migration.

LIFECYCLE NOTE: close() disposes the engine only when this store created it
from a DSN string. When an external SQLAlchemy Engine is injected, the
caller owns its lifecycle and close() is a no-op (unlike
LocalSQLDocStore.close(), which always closes its own connections).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from contextlib import contextmanager
from typing import Any

from opencrab.observability.db_errors import safe_error_text
from opencrab.ontology.article_refs import index_words
from opencrab.ontology.text_cues import Word, question_words, readings
from opencrab.stores._graph_common import IDENT_RE as _SCHEMA_IDENT_RE
from opencrab.stores._graph_common import decode_properties
from opencrab.stores._pg_data_dir import pack_write
from opencrab.stores._source_fts_sqlite import index_text
from opencrab.stores._source_integrity import complete_integrity, unknown_integrity
from opencrab.stores._sql_dialect import POSTGRES
from opencrab.stores._sql_doc_base import DOC_STORE_SCHEMA, _SqlDocStoreBase

logger = logging.getLogger(__name__)

# ``ts_rank`` reads the whole text of a row, so only this many rows get it: the most weight, then the shortest text.
RANKED_ROWS = 100
# The parser takes a part between spaces as it is. A quote or a backslash ends the quoted text of ``to_tsquery``.
_PART_RE = re.compile(r"[^\s'\\\x00\ud800-\udfff]+")
_JOINED_HANGUL_RE = re.compile(r"(?<=[A-Za-z0-9])[\uac00-\ud7a3]+$")
# PostgreSQL limits the size of one query. A longer word gets no forms, and a word gets this many letters of joined names.
_LONG = 200


def _any_of(forms: Iterable[str]) -> str:
    """A ``to_tsquery`` text that matches each of ``forms``. ``_PART_RE`` lets no quote or backslash in."""
    return " | ".join(f"'{form}'" for form in dict.fromkeys(forms))


def _search_words(query: str) -> list[list[tuple[str | None, str]]]:
    """The readings of each different word of ``question_words``, the longest first.

    A reading is the ``to_tsquery`` text that shows it and the one that finds its documents.
    The last reading needs nothing to show it.
    """
    whole: dict[Word, list[str]] = {}  # Each word, with the parts of the question that it is in, as written.
    for part in _PART_RE.findall(query):
        words = question_words(index_text(part))
        if not words:
            continue
        # The parser keeps "TCP/UDP", "/usr/bin" and "-12.5" as one token. It cuts the Hangul after them.
        names = [part] if part != words[0].token else []
        if len(words) > 1:
            names.append(_JOINED_HANGUL_RE.sub("", re.sub(r"\W+$", "", part)))
        if part[0] in ".~":
            names += [" " + name for name in names]  # The parser drops this sign after a space ("see ./run.sh").
        for word in words:
            whole.setdefault(word, [])
        if sum(map(len, names)) + max(sum(map(len, whole[word])) for word in words) > _LONG:
            whole.setdefault(Word(part, ()), []).extend(names)
        else:
            for word in words:
                whole[word] += names
    found: list[list[tuple[str | None, str]]] = []
    for (token, stems), names in whole.items():
        if len(token) > _LONG:
            stems = ()
        elif stems and stems[-1].endswith("_"):
            token, stems = stems[-1], ()  # The parser drops the "_", as FTS5 does.
        written = [token, *stems[:1], *names]
        if token.isdecimal():
            written.append("-" + token)  # "ABC-1234" is "abc" and the number "-1234" for the parser.
        unclear: list[str] = []
        choices: list[tuple[str | None, str]] = []
        for reading in readings(stems):
            choices.append((_any_of(reading.shown), _any_of((*written, *reading.forms, *unclear))))
            unclear += reading.unclear
        found.append([*choices[:-1], (None, choices[-1][1] if choices else _any_of(written))])
    # "제 72 조" is three common words, and only their order tells the article (#1475).
    found += [[(None, " <-> ".join(f"'{word}'" for word in each.split()))] for each in index_words(query) if each.startswith("제 ")]
    return found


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
            logger.warning("PgDocStore init failed: %s", safe_error_text(exc))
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
    # Keyword search: PG-specific (tsvector/ts_rank); not provided by
    # _SqlDocStoreBase, see its class docstring.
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
        condition on the outer row id ``d.source_id``, ahead of ``LIMIT``. The
        query then runs in the scope's read snapshot, after the record line
        check.

        PACK FILTER (issue #147 §3.6): the predicate is
        ``json_truthy_text(metadata,'pack_id') = ANY(CAST(:packs AS text[]))``
        (via ``self._dialect.in_string_array``). It is in the search of the
        rows and in the choice of a reading, so a source of another pack
        changes neither the answer nor its order. The weights count all the
        sources of ``pack_ids``. ``spaces`` and ``version`` only take sources
        out of the answer (#810 H-04).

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

        words = _search_words(query or "")
        if not words:
            return []
        table = self._table("doc_sources")

        # The rows that the call may give. The weights count all the rows of the packs, so this condition
        # only takes rows out of the answer (#810 H-04).
        accepted = "true"
        space_params: dict[str, Any] = {}
        meta_space = None
        if spaces:
            placeholders = ", ".join(f":sp{i}" for i in range(len(spaces)))
            meta_space = f"d.metadata->>'space' IN ({placeholders})"
            accepted = meta_space
            space_params = {f"sp{i}": s for i, s in enumerate(spaces)}
        if version is not None:
            accepted = version.source_sql("d.source_id", meta_space, spaces)

        pack_expr = self._dialect.json_truthy_text("d.metadata", "pack_id")
        pack_frag, transform = self._dialect.in_string_array(pack_expr, ":packs")
        pack_params = {"packs": transform(sorted(set(pack_ids)))}

        asked = [(w, i, *reading) for w, choices in enumerate(words) for i, reading in enumerate(choices)]
        snapshot = version.pg_snapshot() if version is not None else self._conn()
        with snapshot as conn:
            # One statement, so the reading of a word and its rows come from the same state of the table.
            rows = conn.execute(
                self._text(
                    f"""
                    WITH word AS MATERIALIZED (
                        SELECT DISTINCT ON (w) w, to_tsquery('simple', forms) AS query
                        FROM unnest(CAST(:w AS int[]), CAST(:i AS int[]), CAST(:shown AS text[]), CAST(:forms AS text[]))
                             AS asked(w, i, shown, forms)
                        WHERE shown IS NULL OR EXISTS (
                            SELECT 1 FROM {table} d
                            WHERE to_tsvector('simple', d.text) @@ to_tsquery('simple', asked.shown) AND {pack_frag}
                        )
                        ORDER BY w, i
                    ), hit AS MATERIALIZED (
                        SELECT word.w, d.source_id, octet_length(d.text) AS size, ({accepted}) AS accepted
                        FROM word JOIN {table} d ON to_tsvector('simple', d.text) @@ word.query
                        WHERE {pack_frag}
                    ), weight AS (
                        SELECT w, ln(1 + (SELECT count(*) FROM (SELECT 1 FROM hit GROUP BY source_id) AS s)::float8 / count(*)) AS weight
                        FROM hit GROUP BY w
                    ), found AS MATERIALIZED (
                        SELECT hit.source_id, round(sum(weight.weight)::numeric, 4)::float8 AS weight,
                               min(hit.size) AS size, bool_or(hit.accepted) AS accepted
                        FROM hit JOIN weight USING (w)
                        GROUP BY hit.source_id
                    ), ranked AS MATERIALIZED (
                        SELECT best.*, (SELECT sum(ts_rank(body.words, word.query, 1)) FROM word)::float8 AS rank
                        FROM (
                            SELECT * FROM found ORDER BY weight DESC, size, source_id COLLATE "C" LIMIT {RANKED_ROWS}
                        ) AS best
                        JOIN {table} d ON d.source_id = best.source_id
                        CROSS JOIN LATERAL (SELECT to_tsvector('simple', d.text) AS words OFFSET 0) AS body
                    ), answer AS MATERIALIZED (
                        SELECT * FROM (
                            SELECT * FROM ranked
                            UNION ALL
                            SELECT *, 0 FROM found WHERE source_id NOT IN (SELECT source_id FROM ranked)
                        ) AS a
                        WHERE accepted
                        ORDER BY weight DESC, rank DESC, size, source_id COLLATE "C"
                        LIMIT :lim
                    )
                    SELECT d.source_id, d.text, d.metadata, answer.weight + 0.0001 * answer.rank / (1 + answer.rank) AS score
                    FROM answer JOIN {table} d ON d.source_id = answer.source_id
                    ORDER BY answer.weight DESC, answer.rank DESC, answer.size, d.source_id COLLATE "C"
                    """
                ),
                {**{name: [row[at] for row in asked] for at, name in enumerate(("w", "i", "shown", "forms"))},
                 "lim": limit, **space_params, **pack_params},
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
