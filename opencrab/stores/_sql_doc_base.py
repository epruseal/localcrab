"""
_SqlDocStoreBase — shared implementation of the 13-method doc-store surface
(upsert_node_doc, get_node_doc, list_nodes, bm25_fingerprint, delete_node_doc,
upsert_source, keyword_search, get_source, list_sources, log_event,
get_audit_log, collection_stats, ping), parameterised by a ``SqlDialect``
(SQLITE or POSTGRES from ``_sql_dialect.py``).

STATUS: wired. LocalSQLDocStore and PgDocStore both subclass this base --
the Stage 6a "F1 (SQLite) / F2 (PG) adopter follow-up" this paragraph used
to describe as pending has since landed, and the claim that it is "NOT yet
wired" was stale (noticed while adding the pack-scoped read methods here in
#147, since one of them is an authorization path and a reader needs to know
it actually runs). factory.py, the two stores' public class names, and their
module paths are unchanged by this file's existence.

ADOPTION CONTRACT — a subclass must:
  1. Set ``self._dialect = SQLITE`` or ``POSTGRES`` before any base method
     runs (typically the first line of ``__init__``).
  2. Implement the low-level hooks below — this is where connection/engine
     management genuinely differs (SQLite: thread-local sqlite3 connection
     via ``_SqliteConnMixin``; PG: short-lived SQLAlchemy engine
     connections via a ``with self._engine.connect()/.begin()`` context):
       - ``_table(name) -> str``            table-name qualification
         (SQLite: ``name`` as-is; PG: ``f'"{self._schema}".{name}'``)
       - ``_fetch_all(sql, params) -> list[RowLike]``
       - ``_fetch_one(sql, params) -> RowLike | None``
       - ``_exec_write(sql, params) -> int``     rowcount; must commit
       - ``_row_get(row, name) -> Any``          name-based column access
         (sqlite3.Row supports ``row[name]`` natively; a SQLAlchemy Core
         Row needs ``row._mapping[name]``)
       - ``_require_available() -> None``        raise if store unavailable
  3. Override ``keyword_search`` entirely — FTS5 bm25() (SQLite) vs
     tsvector/ts_rank (PG) are too divergent for a
     shared fragment (see the two stores' module docstrings). This base
     does not implement it at all (no default, no abstractmethod stub
     needed beyond the class not defining it).
  4. Own DDL bootstrap and keyword-search capability probing (FTS5 virtual
     table / pg_trgm extension) in their own ``_init_db``, calling
     ``self._dialect.render_ddl(DOC_STORE_SCHEMA, schema_name=...)`` for the
     three core tables' CREATE TABLE / CREATE INDEX statements.
  5. Provide ``available`` / ``supports_keyword`` properties and
     ``ping()`` / ``close()`` — lifecycle stays store-specific because it's
     entangled with each backend's connection model.
  6. SQLite specifically: ``upsert_source`` must additionally sync the FTS5
     shadow table (delete+insert) after calling ``super().upsert_source()``
     — this base's ``upsert_source`` only touches ``doc_sources``, matching
     what PG needs verbatim (PG has no denormalized keyword index table to
     sync; it queries ``to_tsvector(text)`` live at search time).

NOT covered here, by design: connection/engine setup, keyword_search,
lifecycle (ping/close/available/supports_keyword), DDL bootstrap sequencing.
Covered here: the 13 methods' SQL text and dict-shaping logic.
"""

from __future__ import annotations

import abc
import json
from collections.abc import Callable, Collection, Iterator, Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from opencrab.common.ids import time_ordered_id
from opencrab.stores import _source_fts_sqlite as _sfts
from opencrab.stores._graph_common import decode_properties, pack_tag_where
from opencrab.stores._json import dump_props
from opencrab.stores._source_integrity import (
    PackScope,
    SourceCopyState,
    classify_integrity,
    complete_integrity,
    decode_integrity_value,
    require_original_source,
    source_classification,
    unknown_integrity,
)
from opencrab.stores._sql_dialect import (
    Column,
    IndexSpec,
    SchemaSpec,
    SqlDialect,
    TableSpec,
    json_valid_expr,
)

# ---------------------------------------------------------------------------
# One dialect-neutral schema spec for the three doc-store tables. Column-by-
# column checked against LocalSQLDocStore._DDL and pg_doc_store._DDL_TEMPLATE
# at authoring time (Stage 6a).
# ---------------------------------------------------------------------------

DOC_STORE_SCHEMA = SchemaSpec(
    tables=(
        TableSpec(
            name="doc_nodes",
            columns=(
                Column("space", "text"),
                Column("node_id", "text"),
                Column("node_type", "text", default=""),
                Column("properties", "json", default="{}"),
                Column("updated_at", "timestamp"),
            ),
            primary_key=("space", "node_id"),
        ),
        TableSpec(
            name="doc_sources",
            columns=(
                Column("source_id", "text"),
                Column("text", "text", default=""),
                Column("metadata", "json", default="{}"),
                Column("ingested_at", "timestamp"),
            ),
            primary_key=("source_id",),
        ),
        TableSpec(
            name="doc_source_integrity",
            columns=(
                Column("source_id", "text"),
                Column("source_integrity", "json", not_null=False),
            ),
            primary_key=("source_id",),
        ),
        TableSpec(
            name="audit_log",
            columns=(
                Column("event_id", "text"),
                Column("event_type", "text"),
                Column("subject_id", "text", not_null=False),
                Column("details", "json", default="{}"),
                Column("timestamp", "timestamp"),
            ),
            primary_key=("event_id",),
        ),
    ),
    indexes=(
        IndexSpec("idx_doc_nodes_updated", "doc_nodes", "updated_at"),
        # list_nodes()'s ORDER BY updated_at DESC, space, node_id (#63 tie-
        # breaker, codex P2) needs its own composite index in this exact
        # column order + direction, or SQLite/PG fall back to a temp B-tree
        # sort instead of walking the index — measured 3x slower at live
        # scale (253k rows: 435ms indexed sort vs 1303ms temp-B-tree, see
        # PR #100). idx_doc_nodes_updated (above) is kept: bm25_fingerprint's
        # bare MAX(updated_at) and any other single-column updated_at lookup
        # still use it fine.
        IndexSpec("idx_doc_nodes_updated_tiebreak", "doc_nodes", "updated_at DESC, space, node_id"),
        # A space-filtered list_nodes query constrains the first key, so it needs
        # a separate index that retains the same deterministic order.
        IndexSpec("idx_doc_nodes_space_updated_tiebreak", "doc_nodes", "space, updated_at DESC, node_id"),
        IndexSpec("idx_audit_ts", "audit_log", "timestamp DESC"),
    ),
)


# Optional SQLite indexes of the document store (#975, #1056). A new store gets them with its
# tables. An existing store gets them only from ``opencrab packs document-indexes --apply``.
# They stay out of ``DOC_STORE_SCHEMA``: one row that is not JSON stops the build of an index on a
# JSON field, and that must not stop the store. A read uses such an index only when its SQL text
# holds the same expression, so the reads below ask with ``json_get`` and not ``json_get_safe``.
#
# The two owner indexes also hold the JSON type, because only a JSON string is an owner (#960). The
# count then reads the index alone. The metadata of a source is stored behind its text.
#
# ``timestamp`` is the second column of the audit index on purpose. With ``(subject_id, event_type)``
# SQLite can choose that index for the newest rows of a user, and it then reads and sorts all of them.
DOCUMENT_INDEXES = (
    IndexSpec("idx_doc_nodes_pack", "doc_nodes", json_key=("properties", "pack_id")),
    IndexSpec("idx_doc_sources_pack", "doc_sources", json_key=("metadata", "pack_id")),
    IndexSpec("idx_doc_sources_source", "doc_sources", json_key=("metadata", "source")),
    IndexSpec("idx_doc_nodes_owner", "doc_nodes",
              "json_extract(properties, '$.owner_id'), json_type(properties, '$.owner_id')"),
    IndexSpec("idx_doc_sources_user", "doc_sources",
              "json_extract(metadata, '$.user_id'), json_type(metadata, '$.user_id')"),
    IndexSpec("idx_audit_subject", "audit_log", "subject_id, timestamp DESC, event_type"),
)


def node_spaces_cte(table: str) -> str:
    """Walk the first key of (space, node_id). A filter on node_id alone scans the table."""
    return (
        f"WITH RECURSIVE spaces(s) AS (SELECT min(space) FROM {table} UNION ALL "
        f"SELECT (SELECT min(space) FROM {table} WHERE space > s) FROM spaces WHERE s IS NOT NULL) "
    )


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``json.loads(..., object_pairs_hook=...)`` 훅: 중복 키를 감지하면
    거부한다.

    그래프 쪽 ``graph_identity.parse_properties_object()``의 같은 이름
    지역 함수와 같은 원칙이다(#317 대체 리뷰 BLOCKING). 기본
    ``json.loads()``는 중복 키를 조용히 마지막 값으로 덮어써, properties
    컬럼이 정상 배관을 거치지 않고 오염된 경우(예: 저수준 SQL 직접
    UPDATE) 실제 저장값과 다른 딕셔너리를 반환한다. 이 훅은 호출자
    (``_decode_properties_raw()``)의 기존 ``except (TypeError, ValueError)``
    절이 흡수하도록 ``ValueError``만 낸다.
    """
    out: dict[str, Any] = {}
    for key, item in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key in properties column: {key!r}")
        out[key] = item
    return out


def _ts_str(value: Any) -> str:
    """Duplicate of pg_doc_store._ts_str (duck-typed: works for the ISO
    string SQLite already stores as well as the datetime object PG returns).
    Kept local rather than imported from pg_doc_store.py to avoid a reverse
    import from this not-yet-wired base back into a store module; de-dupe
    when F2 wires PgDocStore onto this base."""
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value) if value is not None else ""


def _json_str_in(
    dialect: SqlDialect, col: str, key: str, placeholder: str, *, safe: bool = True
) -> tuple[str, Callable[[list[str]], Any]]:
    """Array-bind sibling of ``opencrab/pack/load.py``'s ``_json_str_eq`` --
    same STRING-TYPE-ONLY strictness (the JSON/JSONB value must actually be
    typed ``text``/``string``, not merely stringify-equal -- see that
    function's docstring for why: ``pack_id``/``source`` are measured
    all-string in live data, so narrowing to string-typed matches costs
    nothing today and keeps a future non-string ``pack_id`` correctly
    non-matching instead of comparing-as-text), but tests membership in a
    caller-supplied LIST instead of equality to one bound scalar.

    Built from ``SqlDialect.in_string_array``'s single-bind array machinery
    (see that docstring for why one bind beats one-per-value -- SQLite's
    ``SQLITE_MAX_VARIABLE_NUMBER`` is as low as 999, and
    ``list_sources_scoped`` inherits the same "well past that" requirement
    ``list_nodes_scoped`` was built for) applied to the same typed JSON
    extraction ``_json_str_eq`` uses.

    ``safe=False`` compares the expression of ``DOCUMENT_INDEXES``, so that an index can
    serve the read. A row that is not JSON then raises. See ``_index_first``. The type check
    stays guarded, so both forms select the same rows.
    """
    # issue #415: json_get_safe (not the bare json_get) -- a syntactically
    # malformed properties/metadata value must fold to SQL NULL here instead
    # of raising, whether this fragment lands in a WHERE clause or (as codex
    # 2라운드 지적 3 reproduced) a SELECT-list position.
    raw = (dialect.json_get_safe if safe else dialect.json_get)(col, key)
    frag, transform = dialect.in_string_array(raw, placeholder)
    type_check = (
        f"(CASE WHEN {json_valid_expr(col)} THEN json_type({col}, '$.{key}') = 'text' ELSE 0 END)"
        if dialect.name == "sqlite"
        else f"jsonb_typeof({col}->'{key}') = 'string'"
    )
    return f"{type_check} AND {frag}", transform


def _doc_owner_pred_scoped(
    dialect: SqlDialect, placeholder: str, *, safe: bool = True
) -> tuple[str, Callable[[list[str]], Any]]:
    """Array-bind sibling of ``opencrab/pack/load.py``'s ``_doc_owner_pred``
    -- the SAME canon, REPLICATED rather than imported (issue #201 §4-B).
    ``_doc_owner_pred`` is single-scalar (``metadata.pack_id == :pack``,
    built for ``delete_pack``/``build_count_sql``'s one-pack-at-a-time
    callers); this file's ``*_scoped`` reads need list membership, matching
    ``list_nodes_scoped``'s existing precedent for this method family.
    Importing ``opencrab.pack.load`` into ``opencrab.stores`` here would
    also reach a pack-layer module back across the store-layer boundary
    this base module has otherwise stayed under. Since a direct import
    isn't taken, this docstring is the tripwire: if ``_doc_owner_pred``'s
    OR/fallback shape ever changes, this predicate must change with it, or
    a fork's preflight read (``pack_fork``, design §5-1 step 4) and the
    incremental loader's actual copy (``_doc_owner_pred``) will silently
    disagree about which sources belong to a pack.

    SAME shape as ``_doc_owner_pred``, parenthesised the same way so a
    caller's later ``AND {pred}`` cannot silently change which branch it
    binds to:

        (pack_id string-matches the list)
        OR (pack_id is absent/falsy AND source string-matches the list)

    ``pack_id`` is the owning key; ``source`` is only consulted when
    ``pack_id`` is absent -- a mixed-tag row (``pack_id="B", source="A"``)
    must NOT fall into A's scope (the exact bug ``_doc_owner_pred``'s
    docstring documents fixing; an unconditional OR would re-introduce it
    here independently). "Absent" reuses ``SqlDialect.json_truthy_text`` --
    the same falsy definition (missing / JSON null / ``""``/``0``/``false``)
    ``_doc_owner_pred`` itself uses, so a doc row and its graph twin can
    never disagree about whether it has a pack_id.

    Both string-membership fragments bind the SAME ``placeholder`` (the
    caller passes one list of pack_ids once) -- named parameters may repeat
    within one statement on both dialects (see ``build_count_sql``'s
    ``:pack`` reuse for the established precedent), so the caller supplies
    exactly one bound value under this name.
    """
    pack_frag, transform = _json_str_in(dialect, "metadata", "pack_id", placeholder, safe=safe)
    source_frag, _ = _json_str_in(dialect, "metadata", "source", placeholder, safe=safe)
    pack_absent = f"{dialect.json_truthy_text('metadata', 'pack_id')} IS NULL"
    return f"(({pack_frag}) OR ({pack_absent} AND ({source_frag})))", transform


class _SqlDocStoreBase(abc.ABC):
    _dialect: SqlDialect

    # ------------------------------------------------------------------
    # Hooks subclasses must implement
    # ------------------------------------------------------------------

    @abc.abstractmethod
    def _table(self, name: str) -> str: ...

    @abc.abstractmethod
    def _fetch_all(self, sql: str, params: dict[str, Any]) -> list[Any]: ...

    @abc.abstractmethod
    def _fetch_one(self, sql: str, params: dict[str, Any]) -> Any | None: ...

    @abc.abstractmethod
    def _exec_write(self, sql: str, params: dict[str, Any]) -> int: ...

    @abc.abstractmethod
    def _exec_write_many(self, statements: list[tuple[str, dict[str, Any]]]) -> list[int]: ...

    def _exec_audit_write(self, sql: str, params: dict[str, Any]) -> int:
        """Write one ``audit_log`` row. It is not pack content, and a read request writes one
        too. A store that limits who writes content (#947) overrides this."""
        return self._exec_write(sql, params)

    def _exec_node_write(self, sql: str, params: dict[str, Any], space: str, node_id: str) -> int:
        """Write one ``doc_nodes`` row and return the rowcount.

        #541: a store that keeps a node search index overrides this to update
        the index in the same transaction. The default is a plain write.
        """
        return self._exec_write(sql, params)

    @abc.abstractmethod
    def _row_get(self, row: Any, name: str) -> Any: ...

    def _index_first(self, build: Callable[[bool], tuple[str, dict[str, Any]]], fetch: Callable[..., Any]) -> Any:
        """Read with the expressions of the optional indexes, ``build(False)`` (#975).

        SQLite raises "malformed JSON" for a row that is not JSON (#415). ``build(True)``
        then gives the same answer without that row. A table with such a row has no index.
        """
        try:
            return fetch(*build(False))
        except Exception as exc:
            if str(exc) != "malformed JSON":
                raise
            return fetch(*build(True))

    @abc.abstractmethod
    def _require_available(self) -> None: ...

    def _json_columns(self) -> dict[str, str]:
        """issue #415: table -> JSON column mapping for
        ``count_malformed_properties()``."""
        return {
            self._table("doc_sources"): "metadata",
            self._table("doc_nodes"): "properties",
        }

    def count_malformed_properties(self) -> dict[str, int]:
        """issue #415: on-demand diagnostic counting how many rows per table
        carry syntactically malformed JSON in their JSON column -- SQLite
        only (PG's jsonb structurally cannot hold malformed JSON, section 5
        of the design). Full table scan, no supporting index; never called
        from any hot read path, only by an operator who needs to know
        whether the always-on guards (json_get_safe/guarded json_truthy_text/
        the CASE-guarded type checks in ``_json_str_in``) are silently
        excluding any rows right now."""
        if self._dialect.name != "sqlite":
            return {t: 0 for t in self._json_columns()}
        return {
            table: self._fetch_one(
                f"SELECT COUNT(*) FROM {table} WHERE NOT {json_valid_expr(col, conn=self._conn)}",
                {},
            )[0]
            for table, col in self._json_columns().items()
        }

    # ------------------------------------------------------------------
    # Node document operations
    # ------------------------------------------------------------------

    def upsert_node_doc(
        self, space: str, node_type: str, node_id: str, properties: dict[str, Any]
    ) -> str:
        self._require_available()
        now = datetime.now(UTC)
        sql = self._dialect.upsert(
            self._table("doc_nodes"),
            ["space", "node_id", "node_type", "properties", "updated_at"],
            conflict_cols=["space", "node_id"],
            update_cols=["node_type", "properties", "updated_at"],
            json_columns=["properties"],
        )
        self._exec_node_write(
            sql,
            {
                "space": space,
                "node_id": node_id,
                "node_type": node_type,
                "properties": dump_props(properties),
                "updated_at": self._dialect.bind_value_for_timestamp(now),
            },
            space,
            node_id,
        )
        return f"{space}::{node_id}"

    def get_node_doc(self, space: str, node_id: str) -> dict[str, Any] | None:
        self._require_available()
        sql = (
            f"SELECT space, node_id, node_type, properties, updated_at"
            f" FROM {self._table('doc_nodes')} WHERE space=:space AND node_id=:node_id"
        )
        row = self._fetch_one(sql, {"space": space, "node_id": node_id})
        if row is None:
            return None
        return self._row_to_node(row)

    def get_node_docs(self, keys: Collection[tuple[str, str]]) -> dict[tuple[str, str], dict[str, Any]]:
        """Read the current nodes for all space and id pairs in one statement."""
        self._require_available()
        if not keys:
            return {}
        if self._dialect.name == "sqlite":
            pairs = "SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(:keys)"
        else:
            pairs = "SELECT value ->> 0, value ->> 1 FROM jsonb_array_elements(CAST(:keys AS jsonb))"
        rows = self._fetch_all(
            f"SELECT space, node_id, node_type, properties, updated_at FROM {self._table('doc_nodes')} "
            f"WHERE (space, node_id) IN ({pairs})",
            {"keys": json.dumps(list(keys))},
        )
        nodes = (self._row_to_node(row) for row in rows)
        return {(node["space"], node["node_id"]): node for node in nodes}

    def get_node_docs_by_id(self, node_id: str) -> list[dict[str, Any]]:
        """``node_id`` 하나에 대해 현재 ``doc_nodes``에 존재하는 모든 (space)
        행을 전부 반환한다 (#317 승격 적용 시점 재확인 -- 진단과 적용 사이의
        원본 소실/space 중복을 한 조회로 함께 감지한다). ``node_id`` 단독
        인덱스가 없어 전 테이블 스캔이다 -- 이 도구가 실제로 승격을 시도하는
        행(이상 사례로 이미 걸러진 소수)에만 호출되므로 이 비용을 받아들인다
        (모듈의 "알려진 한계" 절과 같은 결의, 대량 상시 배치 승격에는
        재사용하지 않는다). 0건/1건/다건 모두 있는 그대로(빈 리스트 포함)
        반환하고 예외로 신호하지 않는다.

        ``_row_to_node()``(따라서 ``decode_properties()``)를 재사용하지
        않는다. #402에서 공유 헬퍼(``decode_properties()``)는 이미 해소됐다
        (더 이상 비딕셔너리/파싱 실패 JSON을 조용히 ``{}``로 치환하지
        않는다). 이 메서드는 그와 별개로, PG의 이미 디코드된 JSONB를
        재파싱하지 않기 위해 여전히 dialect-aware 좁은 계약
        (``_decode_properties_raw()``)을 유지한다.
        """
        self._require_available()
        sql = (
            f"SELECT space, node_id, node_type, properties, updated_at"
            f" FROM {self._table('doc_nodes')} WHERE node_id=:node_id"
        )
        rows = self._fetch_all(sql, {"node_id": node_id})
        return [
            {
                "space": self._row_get(row, "space"),
                "node_id": self._row_get(row, "node_id"),
                "node_type": self._row_get(row, "node_type"),
                "properties": self._decode_properties_raw(self._row_get(row, "properties")),
                "updated_at": _ts_str(self._row_get(row, "updated_at")),
            }
            for row in rows
        ]

    def _decode_properties_raw(self, value: Any) -> Any:
        """``properties`` 컬럼의 원시값을 방언별 실제 인코딩에 맞게 디코드한다.

        SQLite는 JSON 컬럼을 raw TEXT로 저장/반환하므로 문자열이면
        ``json.loads()``를 시도한다. PG(psycopg2/SQLAlchemy)는 JSONB
        컬럼을 드라이버가 이미 디코드해 반환하므로 절대 다시 파싱하지
        않는다 -- 디코드된 값이 우연히 파이썬 문자열이어도(``properties``
        컬럼이 JSON 문자열 스칼라로 오염된 경우) 그 값을 다시 파싱하면
        원래 비딕셔너리였던 오염값을 딕셔너리로 되돌려 하위 검증을
        우회시킨다(#317 이중검증 3라운드 지적). "문자열이냐"는 방언을
        구분하지 못하는 값-모양 휴리스틱이므로, 이 클래스가 이미 아는
        방언 정보(``self._dialect.name``, 이 파일 158행과 같은 관용구)로
        분기한다.

        SQLite 경로의 ``json.loads()``에는 ``object_pairs_hook``으로 중복
        키 거부를 건다(그래프 쪽 ``parse_properties_object()``와 같은
        원칙, 대체 리뷰 BLOCKING). 기본 ``json.loads()``는 중복 키를
        조용히 마지막 값으로 덮어써 실제 컬럼 값과 다른 딕셔너리를
        반환하므로, 정상 배관을 거치지 않은 오염을 문서 진단과 승격
        양쪽에서 은폐한다("역채움"은 그래프 전용 경로(``_backfill_one()``)의
        용어이며 이 메서드와는 무관하다, #317 이중검증 3라운드 지적).
        중복 키를 감지하면 기존 ``except`` 절이 흡수하도록
        ``ValueError``를 내 원본 raw 문자열을 그대로 반환한다 -- 이
        메서드는 "절대 raise하지 않는다"는 계약을 유지하고, non-dict
        판정은 호출자의 ``prepare_node()``/``normalize_node_properties()``
        비딕셔너리 거부에 맡긴다.
        """
        if self._dialect.name == "sqlite" and isinstance(value, str):
            try:
                return json.loads(value, object_pairs_hook=_reject_duplicate_json_keys)
            except (TypeError, ValueError):
                return value
        return value

    def create_node_doc_if_absent(
        self, space: str, node_type: str, node_id: str, properties: dict[str, Any]
    ) -> Literal["created", "exists"]:
        """Insert-if-absent counterpart to ``upsert_node_doc`` (issue #317
        5-2절): ``upsert_node_doc`` is an unconditional ``DO UPDATE``, which
        is the right contract for a caller that owns the row's content, but
        wrong for graph-only backfill -- if another process wrote this row
        between diagnosis and this call, ``upsert_node_doc`` would silently
        overwrite it with the (possibly stale) properties this call was
        reconstructing from the graph side. ``ON CONFLICT (space, node_id)
        DO NOTHING`` plus a rowcount check tells the caller which happened,
        mirroring ``_sql_graph_base.py::upsert_node``'s own insert-then-check
        pattern for the same identity-race reason.
        """
        self._require_available()
        now = datetime.now(UTC)
        sql = self._dialect.insert(
            self._table("doc_nodes"),
            ["space", "node_id", "node_type", "properties", "updated_at"],
            json_columns=["properties"],
        ) + "\nON CONFLICT (space, node_id) DO NOTHING"
        rowcount = self._exec_node_write(
            sql,
            {
                "space": space,
                "node_id": node_id,
                "node_type": node_type,
                "properties": dump_props(properties),
                "updated_at": self._dialect.bind_value_for_timestamp(now),
            },
            space,
            node_id,
        )
        return "created" if rowcount else "exists"

    def iter_node_identities(
        self, space: str | None = None, batch_size: int = 5000
    ) -> Iterator[tuple[str, str, str]]:
        """Stream ``(space, node_id, node_type)`` for every row, unbounded
        (issue #317 3절/6절) -- a purpose-built, narrow-contract sibling of
        ``_sql_graph_base.py::export_nodes``, not a reuse of that name: that
        method is a capped (``limit=500_000`` default), fully-materializing
        ``list[dict]`` of full rows for display/API callers, while
        reconciliation needs only identity triples, streamed, with no cap,
        so that a corpus larger than the cap is not silently truncated and
        large ``properties`` blobs are never loaded into memory at all.

        Implemented as keyset pagination over the ``(space, node_id)``
        primary key, since ``_fetch_all`` always fully materializes its
        result and this base has no server-side-cursor hook -- row-value
        comparison (``WHERE (space, node_id) > (:last_space, :last_node_id)``)
        is supported by both dialects (SQLite since 3.24, already assumed
        elsewhere in this file's ``ON CONFLICT ... DO UPDATE`` upsert; see
        ``_sql_dialect.py``'s "ROWID STABILITY" note).
        """
        self._require_available()
        if batch_size <= 0:
            return
        table = self._table("doc_nodes")
        last_space = ""
        last_node_id = ""
        while True:
            if space:
                sql = (
                    f"SELECT space, node_id, node_type FROM {table}"
                    f" WHERE space=:space AND (space, node_id) > (:last_space, :last_node_id)"
                    f" ORDER BY space, node_id LIMIT :batch"
                )
                params = {
                    "space": space,
                    "last_space": last_space,
                    "last_node_id": last_node_id,
                    "batch": batch_size,
                }
            else:
                sql = (
                    f"SELECT space, node_id, node_type FROM {table}"
                    f" WHERE (space, node_id) > (:last_space, :last_node_id)"
                    f" ORDER BY space, node_id LIMIT :batch"
                )
                params = {"last_space": last_space, "last_node_id": last_node_id, "batch": batch_size}
            rows = self._fetch_all(sql, params)
            if not rows:
                return
            for row in rows:
                row_space = self._row_get(row, "space")
                row_node_id = self._row_get(row, "node_id")
                row_node_type = self._row_get(row, "node_type")
                yield (row_space, row_node_id, row_node_type)
            last_space = self._row_get(rows[-1], "space")
            last_node_id = self._row_get(rows[-1], "node_id")

    def list_nodes(self, space: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """``limit <= 0`` (issue #120 follow-up): returns ``[]`` without
        querying, same contract as ``_sql_graph_base.py``'s ``export_nodes``
        -- SQLite maps a bound ``LIMIT -1`` to "no limit", so without this
        guard a negative ``limit`` here would return the entire table."""
        self._require_available()
        if limit <= 0:
            return []
        table = self._table("doc_nodes")
        # ORDER BY updated_at DESC: 정렬 없이 LIMIT 만 걸면 어느 행이 뽑힐지 SQL 표준상
        # 보장되지 않는다(#63). 최신순으로 고정해 상한을 넘는 코퍼스에서도 최소한
        # 최근 변경분은 검색 가능하고, 선택 결과가 결정적이도록 한다.
        # tie-breaker (space, node_id): updated_at 이 동률인 행이 상한 경계에 여럿
        # 있으면(배치 적재·마이그레이션에서 흔함) updated_at 만으로는 그 안에서 순서가
        # 여전히 미정이라 매번 다른 부분집합이 뽑힐 수 있다. (space, node_id) 는 PK라
        # 전순서를 보장한다(codex P2).
        if space:
            sql = (
                f"SELECT space, node_id, node_type, properties, updated_at"
                f" FROM {table} WHERE space=:space"
                f" ORDER BY updated_at DESC, space, node_id LIMIT :lim"
            )
            params = {"space": space, "lim": limit}
        else:
            sql = (
                f"SELECT space, node_id, node_type, properties, updated_at"
                f" FROM {table} ORDER BY updated_at DESC, space, node_id LIMIT :lim"
            )
            params = {"lim": limit}
        rows = self._fetch_all(sql, params)
        return [self._row_to_node(r) for r in rows]

    def list_nodes_within_budget(
        self,
        limit: int,
        max_chars: int | None = None,
    ) -> list[dict[str, Any]]:
        """``list_nodes`` cut by the issue #506 budget loop.

        The rows are the ``list_nodes`` rows, in the same order. A row is kept
        when the sum of ``COALESCE(LENGTH(CAST(properties AS TEXT)), 0)`` over
        the rows before it is below ``max_chars``. ``None`` keeps all ``limit``
        rows. ``opencrab.ontology.bm25.trim_to_budget`` runs the same loop on a
        plain list, and a test pins that both agree.

        Window functions need SQLite 3.25 or newer, or PostgreSQL.
        """
        self._require_available()
        if limit <= 0:
            return []
        table = self._table("doc_nodes")
        params: dict[str, Any] = {"lim": limit}
        budget_filter = ""
        if max_chars is not None:
            budget_filter = "WHERE running - plen < :budget"
            params["budget"] = max_chars
        sql = (
            "SELECT space, node_id, node_type, properties, updated_at FROM ("
            " SELECT space, node_id, node_type, properties, updated_at, plen,"
            "  SUM(plen) OVER (ORDER BY updated_at DESC, space, node_id"
            "   ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS running"
            "  FROM ("
            "   SELECT space, node_id, node_type, properties, updated_at,"
            "    COALESCE(LENGTH(CAST(properties AS TEXT)), 0) AS plen"
            f"   FROM {table} ORDER BY updated_at DESC, space, node_id LIMIT :lim"
            "  ) AS win"
            f") AS sized {budget_filter}"
            " ORDER BY updated_at DESC, space, node_id"
        )
        rows = self._fetch_all(sql, params)
        return [self._row_to_node(r) for r in rows]

    def list_nodes_scoped(
        self, pack_ids: list[str], space: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Authorization-scoped counterpart to ``list_nodes`` (issue #147
        §3.5) -- built for ``ontology_list_nodes``'s pack-UNSPECIFIED branch
        (see §3.5's 7-caller table for why ``list_nodes`` itself stays
        untouched: its other 6 callers are BM25/index-build paths, not
        user-response paths). Issue #55 switched that branch to the graph
        store instead (so the two node-lookup MCP tools stop disagreeing on
        which store answers), which leaves this method with no in-repo
        caller -- kept as part of this store's own scoped-read API, not
        removed, since #55's scope is the MCP tool layer, not this store's
        surface.

        Same ``ORDER BY updated_at DESC, space, node_id`` tie-breaker as
        ``list_nodes`` (issue #63 -- unordered ``LIMIT`` has no
        SQL-standard-guaranteed row selection), PLUS
        ``json_truthy_text(properties,'pack_id') IN <array bind>``. A
        SINGLE clause is enough here (unlike the graph store's
        ``_scoped_node_where``, which ANDs a second ``IS NOT NULL`` clause
        onto a bare ``json_get`` membership test for index reasons) --
        the read takes the newest rows of ``idx_doc_nodes_updated_tiebreak``, and it does
        not use the optional ``idx_doc_nodes_pack`` (#975), and ``json_truthy_text``
        already returns SQL NULL for a missing/falsy pack_id, which never
        satisfies ``IN``/``= ANY(...)`` membership on either dialect -- so
        an unpackaged row is excluded by the SAME clause that does the
        scope check, with nothing extra to add.

        Empty ``pack_ids`` -> ``[]`` WITHOUT querying (nothing is in scope,
        so there is nothing to fetch) -- unlike ``list_nodes``, which has
        no scope concept and returns everything up to ``limit`` for
        ``space=None``. ``limit <= 0`` -> ``[]``, same guard ``list_nodes``
        uses (issue #120 follow-up)."""
        self._require_available()
        if not pack_ids or limit <= 0:
            return []
        table = self._table("doc_nodes")
        pid_expr = self._dialect.json_truthy_text("properties", "pack_id")
        pack_frag, transform = self._dialect.in_string_array(pid_expr, ":sc_packs")
        where_parts = [pack_frag]
        params: dict[str, Any] = {"sc_packs": transform(sorted(set(pack_ids)))}
        if space:
            where_parts.append("space=:space")
            params["space"] = space
        params["lim"] = limit
        sql = (
            f"SELECT space, node_id, node_type, properties, updated_at"
            f" FROM {table} WHERE {' AND '.join(where_parts)}"
            f" ORDER BY updated_at DESC, space, node_id LIMIT :lim"
        )
        rows = self._fetch_all(sql, params)
        return [self._row_to_node(r) for r in rows]

    def list_node_updated_at(self, space: str, node_ids: list[str]) -> list[tuple[str | None, str, str]]:
        """(pack_id, node_id, updated_at) of the named node documents of one space, in
        no order (#583). ``pack_id`` is None when the document holds no string there.

        The primary key finds the rows. The
        read is not scoped, so the caller compares ``pack_id`` with its own node."""
        self._require_available()
        if not node_ids:
            return []
        wanted, transform = self._dialect.in_string_array("node_id", ":ids")
        pack_id = self._dialect.json_field("properties", ":pack_key", safe=True).text
        sql = f"SELECT {pack_id}, node_id, updated_at FROM {self._table('doc_nodes')} WHERE space=:space AND {wanted}"  # noqa: S608
        params = {"space": space, "ids": transform(node_ids), "pack_key": self._dialect.json_field_key("pack_id")}
        return [(r[0], r[1], _ts_str(r[2])) for r in self._fetch_all(sql, params)]

    def count_nodes_scoped(self, pack_ids: list[str], space: str | None = None) -> int:
        """Exact ``COUNT(*)`` counterpart to ``list_nodes_scoped``, same
        ``properties.pack_id``-only predicate (no ``source``/``source_id``
        fallback -- that fallback belongs only to ``_doc_owner_pred``'s
        doc_sources rule, never to ``doc_nodes``), unbounded by any LIMIT
        (added for #407's per-pack doc_nodes-residue diagnostic, which needs
        a count, not a page of rows). Empty ``pack_ids`` -> ``0`` without
        querying."""
        self._require_available()
        if not pack_ids:
            return 0
        as_text = self._dialect.json_truthy_text("properties", "pack_id")
        packs = sorted(set(pack_ids))

        def build(safe: bool) -> tuple[str, dict[str, Any]]:
            params: dict[str, Any]
            if len(packs) == 1:
                tag, params = pack_tag_where(self._dialect, "properties", packs[0], safe=safe)
                where = f"({tag}) AND {as_text} = :pack_tag"
            else:
                # One statement reads one state, so a row that moves between two packs counts once.
                where, transform = self._dialect.in_string_array(as_text, ":sc_packs")
                params = {"sc_packs": transform(packs)}
            if space:
                where, params = f"{where} AND space=:space", {**params, "space": space}
            return f"SELECT COUNT(*) FROM {self._table('doc_nodes')} WHERE {where}", params  # noqa: S608

        return int(self._index_first(build, self._fetch_one)[0])

    def bm25_fingerprint(self, limit: int = 50000) -> tuple[int, str]:
        """Cheap ``(COUNT(*), MAX(updated_at))`` staleness probe over the WHOLE
        ``doc_nodes`` table — deliberately independent of ``limit`` (#63).

        The BM25 index only ever holds up to ``limit`` rows (see
        ``HybridQuery`` / ``_BM25_NODE_LIMIT``), but the fingerprint must not
        share that cap: once the corpus exceeds it, a capped COUNT pins at
        exactly ``limit`` forever, so count-based change detection would never
        fire again regardless of row ordering. ``limit`` is kept as a
        parameter only for call-site compatibility with callers that pass the
        BM25 cap; it is not applied here.
        """
        self._require_available()
        sql = (
            f"SELECT COUNT(*) AS cnt, MAX(updated_at) AS max_ts"
            f" FROM {self._table('doc_nodes')}"
        )
        row = self._fetch_one(sql, {})
        count = int(self._row_get(row, "cnt"))
        max_ts = self._row_get(row, "max_ts")
        return (count, _ts_str(max_ts) if max_ts is not None else "")

    def delete_node_doc(self, space: str, node_id: str) -> bool:
        self._require_available()
        sql = f"DELETE FROM {self._table('doc_nodes')} WHERE space=:space AND node_id=:node_id"
        rowcount = self._exec_node_write(sql, {"space": space, "node_id": node_id}, space, node_id)
        return rowcount > 0

    # ------------------------------------------------------------------
    # Source ingestion
    # ------------------------------------------------------------------

    def foreign_node_ids(
        self, ids: list[str], pack_id: str, *, graph: bool, sources: bool = False, spaces: Mapping[str, str] | None = None,
    ) -> set[str]:
        """Find other owners in every document space and, for chunks, in the graph.

        ``sources`` also checks the source with the same id. A source can lose its node and its
        vector and still belong to its pack (#1358). Its owner follows ``ownership.source_owner``.
        ``spaces`` has the space of each id. A node write reads only the document of that space,
        so the documents of the other spaces do not count then (#1412).
        """
        self._require_available()
        wanted, bind = self._dialect.in_string_array("node_id", ":ids")
        owner = self._dialect.json_get("properties", "pack_id")
        table = self._table("doc_nodes")
        query = (
            f"{node_spaces_cte(table)}"
            f"SELECT node_id, {owner}, space FROM {table} WHERE space IN (SELECT s FROM spaces) AND {wanted}"
        )
        if graph:
            query += f" UNION ALL SELECT node_id, {owner}, NULL FROM {self._table('graph_nodes')} WHERE {wanted}"
        params = {"ids": bind(ids)}
        if sources:
            wanted, _ = self._dialect.in_string_array("source_id", ":ids")
            tag = self._dialect.json_truthy_text("metadata", "pack_id")
            if spaces is None:
                fallback = self._dialect.json_get_safe("metadata", "source")
            else:
                # 노드 쓰기는 문자열인 source만 옛 소유자로 본다. 청크의 기존 보호 규칙은 그대로 둔다.
                fallback = self._dialect.json_field("metadata", ":source_key", safe=True).text
                params["source_key"] = self._dialect.json_field_key("source")
            query += (f" UNION ALL SELECT source_id, COALESCE({tag}, {fallback}), NULL"
                      f" FROM {self._table('doc_sources')} WHERE {wanted}")
        return {key for key, tag, space in self._fetch_all(query, params)
                if tag and tag != pack_id and (space is None or spaces is None or spaces.get(key) == space)}

    def _source_upsert_sql(self) -> str:
        return self._dialect.upsert(
            self._table("doc_sources"),
            ["source_id", "text", "metadata", "ingested_at"],
            conflict_cols=["source_id"],
            update_cols=["text", "metadata", "ingested_at"],
            json_columns=["metadata"],
        )

    def _source_integrity_upsert_sql(self) -> str:
        return self._dialect.upsert(
            self._table("doc_source_integrity"),
            ["source_id", "source_integrity"],
            conflict_cols=["source_id"],
            update_cols=["source_integrity"],
            json_columns=["source_integrity"],
        )

    def _source_write_params(
        self,
        source_id: str,
        text: str,
        metadata: dict[str, Any],
        source_integrity: dict[str, str | int],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        return (
            {
                "source_id": source_id,
                "text": text,
                "metadata": dump_props(metadata),
                "ingested_at": self._dialect.bind_value_for_timestamp(datetime.now(UTC)),
            },
            {
                "source_id": source_id,
                "source_integrity": dump_props(source_integrity),
            },
        )

    def _write_source_state(
        self,
        source_id: str,
        text: str,
        metadata: dict[str, Any],
        source_integrity: dict[str, str | int],
    ) -> str:
        source_params, integrity_params = self._source_write_params(
            source_id, text, metadata, source_integrity
        )
        self._exec_write_many([
            (self._source_upsert_sql(), source_params),
            (self._source_integrity_upsert_sql(), integrity_params),
        ])
        return source_id

    def _decode_integrity_raw(self, value: Any) -> Any:
        """Decode only helper state with the G1 strict integrity boundary."""
        return decode_integrity_value(value, encoded_json=self._dialect.name == "sqlite")

    def _source_state_join(self, where: str) -> str:
        return (
            f"SELECT s.source_id, s.text, s.metadata, s.ingested_at, "
            "i.source_id AS integrity_source_id, i.source_integrity "
            f"FROM {self._table('doc_sources')} AS s "
            f"LEFT JOIN {self._table('doc_source_integrity')} AS i "
            "ON i.source_id=s.source_id "
            f"WHERE {where}"
        )

    def _source_state_from_row(self, row: Any) -> SourceCopyState | None:
        source_id = self._row_get(row, "source_id")
        text = self._row_get(row, "text")
        if not isinstance(source_id, str) or not isinstance(text, str):
            return None
        helper_present = self._row_get(row, "integrity_source_id") is not None
        raw_state = self._row_get(row, "source_integrity")
        complete, digest = classify_integrity(
            text,
            self._decode_integrity_raw(raw_state) if helper_present else None,
            helper_present=helper_present,
            legacy_complete=not helper_present,
        )
        return SourceCopyState(self._dialect.name, source_id, text, digest, complete)

    def write_source_original(self, source_id: str, text: str, metadata: dict[str, Any]) -> str:
        """Write validated original content and backend-owned complete state."""
        self._require_available()
        source_id, text, text_digest = require_original_source(source_id, text)
        return self._write_source_state(source_id, text, metadata, complete_integrity(text_digest))

    def upsert_source(self, source_id: str, text: str, metadata: dict[str, Any]) -> str:
        from opencrab.stores._source_integrity import current_source_copy_state

        state = current_source_copy_state()
        if state is None:
            return self.write_source_original(source_id, text, metadata)
        return self.write_source_copy(source_id, text, metadata, state)

    def read_source_state_exact(self, source_id: str) -> SourceCopyState | None:
        self._require_available()
        row = self._fetch_one(
            self._source_state_join("s.source_id=:source_id"),
            {"source_id": source_id},
        )
        if row is None or self._row_get(row, "source_id") != source_id:
            return None
        return self._source_state_from_row(row)

    def write_source_copy(
        self,
        source_id: str,
        text: str,
        metadata: dict[str, Any],
        source_copy_state: SourceCopyState,
    ) -> str:
        self._require_available()
        source_id, text, text_digest = require_original_source(source_id, text)
        integrity = (
            complete_integrity(text_digest)
            if source_copy_state.complete
            and source_copy_state.text == text
            and source_copy_state.text_digest == text_digest
            else unknown_integrity()
        )
        return self._write_source_state(source_id, text, metadata, integrity)

    def rewrite_source_metadata(
        self, source_id: str, metadata: dict[str, Any], source_state: SourceCopyState
    ) -> str:
        """Rewrite source state in one LocalSQL transaction.

        PgDocStore overrides this method for its source-row lock contract.
        """
        self._require_available()
        if not hasattr(self, "_tx"):
            raise RuntimeError("metadata rewrite requires a transactional store")
        with self._tx(immediate=True) as conn:
            row = conn.execute(
                self._source_state_join("s.source_id=:source_id"),
                {"source_id": source_id},
            ).fetchone()
            current = self._source_state_from_row(row) if row is not None else None
            if current is None or current != source_state:
                raise ValueError("source state changed before metadata rewrite")
            integrity = (
                complete_integrity(current.text_digest)
                if current.complete and current.text_digest
                else unknown_integrity()
            )
            source_params, integrity_params = self._source_write_params(
                source_id, current.text, metadata, integrity
            )
            conn.execute(self._source_upsert_sql(), source_params)
            conn.execute(self._source_integrity_upsert_sql(), integrity_params)
            if getattr(self, "_fts_ok", False):
                conn.execute(_sfts.delete_sql("= :source_id"), {"source_id": source_id})
                conn.execute(
                    "INSERT INTO doc_sources_fts(source_id, text) VALUES (:source_id, :text)",
                    {"source_id": source_id, "text": _sfts.index_text(current.text)},
                )
        return source_id

    def delete_sources_with_state(self, source_ids: list[str]) -> int:
        """Delete source rows and private state as one store transaction."""
        if not source_ids:
            return 0
        placeholders = ", ".join(f":sid_{index}" for index in range(len(source_ids)))
        params = {f"sid_{index}": source_id for index, source_id in enumerate(source_ids)}
        counts = self._exec_write_many([
            (
                f"DELETE FROM {self._table('doc_source_integrity')} "
                f"WHERE source_id IN ({placeholders})",
                params,
            ),
            (
                f"DELETE FROM {self._table('doc_sources')} WHERE source_id IN ({placeholders})",
                params,
            ),
        ])
        return counts[-1]

    # keyword_search: NOT implemented here — see class docstring (#3).

    def get_source(self, source_id: str) -> dict[str, Any] | None:
        self._require_available()
        sql = (
            f"SELECT source_id, text, metadata, ingested_at"
            f" FROM {self._table('doc_sources')} WHERE source_id=:source_id"
        )
        row = self._fetch_one(sql, {"source_id": source_id})
        if row is None:
            return None
        return self._row_to_source(row)

    def get_source_scoped_exact(
        self, source_id: str, pack_ids: Collection[str]
    ) -> dict[str, Any] | None:
        """The source row with its private classification, or None when no pack of the caller owns it.

        SQL and Python both check the pack. They can read odd metadata in different ways, and the
        text of a row outside the scope stays in the database. A ``PackScope`` keeps its bind
        value, so a query sorts and encodes its packs once (#1235).
        """
        self._require_available()
        scope = PackScope(pack_ids)
        if not scope:
            return None
        predicate, transform = _json_str_in(self._dialect, "s.metadata", "pack_id", ":sc_packs")
        row = self._fetch_one(
            self._source_state_join(f"s.source_id=:source_id AND ({predicate})"),
            {"source_id": source_id, "sc_packs": scope.bind_value(transform)},
        )
        return None if row is None else self._exact_source(row, scope)

    def get_sources_scoped_exact(self, source_ids: Collection[str], pack_ids: Collection[str]) -> dict[str, dict[str, Any]]:
        """What ``get_source_scoped_exact`` gives for each id, in one statement (#1301). An id without a row has no entry."""
        self._require_available()
        scope = PackScope(pack_ids)
        if not scope or not source_ids:
            return {}
        predicate, transform = _json_str_in(self._dialect, "s.metadata", "pack_id", ":sc_packs")
        member, bind = self._dialect.in_string_array("s.source_id", ":ids")
        rows = self._fetch_all(
            self._source_state_join(f"{member} AND ({predicate})"),
            {"ids": bind(sorted(set(source_ids))), "sc_packs": scope.bind_value(transform)},
        )
        entries = (self._exact_source(row, scope) for row in rows)
        return {entry["source_id"]: entry for entry in entries if entry is not None}

    def _exact_source(self, row: Any, scope: PackScope) -> dict[str, Any] | None:
        entry = self._row_to_source(row)
        if entry.get("property_decode_error"):
            return None
        metadata = entry.get("metadata")
        pack_id = metadata.get("pack_id") if isinstance(metadata, dict) else None
        if not isinstance(pack_id, str) or pack_id not in scope:
            return None
        helper_present = self._row_get(row, "integrity_source_id") is not None
        raw_state = self._decode_integrity_raw(self._row_get(row, "source_integrity")) if helper_present else None
        # Keep this private compatibility field for existing scoped readers.
        # Classification below remains the only locator and range authority.
        entry["source_integrity"] = raw_state
        entry["_source_classification"] = source_classification(
            entry.get("source_id"),
            entry.get("text"),
            pack_id,
            raw_state,
            helper_present=helper_present,
            legacy_complete=not helper_present,
        )
        return entry

    def list_sources(self, limit: int = 100) -> list[dict[str, Any]]:
        """``limit <= 0``: returns ``[]`` without querying -- same contract
        as ``list_nodes`` above."""
        self._require_available()
        if limit <= 0:
            return []
        sql = (
            f"SELECT source_id, text, metadata, ingested_at"
            f" FROM {self._table('doc_sources')} LIMIT :lim"
        )
        rows = self._fetch_all(sql, {"lim": limit})
        return [self._row_to_source(r) for r in rows]

    def list_sources_scoped(self, pack_ids: list[str], limit: int = 100) -> list[dict[str, Any]]:
        """Authorization-scoped counterpart to ``list_sources`` (issue #201
        §4-B) -- gives ``pack_fork``'s preflight (design §5-1 step 4) a way
        to read a pack's ``doc_sources`` rows; nothing in this file could do
        that before (only ``list_nodes_scoped`` existed, for ``doc_nodes``).

        Ownership predicate: ``_doc_owner_pred_scoped`` above, the list-bind
        replica of ``opencrab/pack/load.py``'s ``_doc_owner_pred`` canon --
        see that helper's docstring for why ``pack_id`` beats ``source``
        only when ``pack_id`` is absent, not an unconditional OR.

        ``limit <= 0`` or empty ``pack_ids`` -> ``[]`` WITHOUT querying,
        same contract as ``list_nodes_scoped`` above.

        FAIL-CLOSED ON UNAVAILABLE (design §5-1 step 3, issue #201): this
        method RAISES (via ``_require_available()``) rather than returning
        ``[]`` when the store is down. ``pack_fork`` treats an empty result
        as "this pack genuinely has zero sources" and, on that basis, skips
        every copied chunk-vector record whose id isn't in that source set
        as an orphan (design §5-1 step 6b, ``skipped.vector_orphans``). If
        an outage produced the same empty list as a truly-empty pack, fork
        would skip every chunk vector as an orphan and still report ``ok``
        on a copy that silently lost all its chunks -- an outage must be
        distinguishable from "nothing here", or it becomes silent data loss
        dressed up as success.
        """
        self._require_available()
        if not pack_ids or limit <= 0:
            return []
        # ORDER BY ingested_at DESC, source_id: same determinism reasoning
        # as list_nodes_scoped's tie-breaker (issue #63) -- an unordered
        # LIMIT has no SQL-standard-guaranteed row selection, and
        # pack_fork's CAP+1 truncation-detection read (design §5-1 step 4)
        # needs a stable row selection for "did we get CAP+1 back" to mean
        # the same thing across repeated calls.
        def build(safe: bool) -> tuple[str, dict[str, Any]]:
            pred, transform = _doc_owner_pred_scoped(self._dialect, ":sc_packs", safe=safe)
            return (
                f"SELECT source_id, text, metadata, ingested_at"  # noqa: S608
                f" FROM {self._table('doc_sources')} WHERE {pred}"
                f" ORDER BY ingested_at DESC, source_id LIMIT :lim"
            ), {"sc_packs": transform(sorted(set(pack_ids))), "lim": limit}

        return [self._row_to_source(r) for r in self._index_first(build, self._fetch_all)]

    def has_pack_rows(self, pack_id: str) -> bool:
        """True when a node document or a source belongs to ``pack_id`` (#920).

        A creation asks this before it takes an id that has no registry row. The tag rule is
        the one of the graph (``pack_tag_where``), and an untagged source belongs to the pack
        that its ``source`` names (``_doc_owner_pred_scoped``). A ``source`` number counts in
        PostgreSQL, which is the safe direction.

        Without the pack indexes of ``DOCUMENT_INDEXES`` a free id reads both tables. An id that
        is a number with a fraction, an exponent or more than 63 bits, or ``Inf``, reads them always
        (``pack_tag_where``). In
        PostgreSQL every id that reads as a number or as ``True`` does.
        """
        self._require_available()
        if not pack_id:
            return False

        def probe(table: str, col: str, *, by_source: bool) -> bool:
            def build(safe: bool) -> tuple[str, dict[str, Any]]:
                where_sql, params = pack_tag_where(self._dialect, col, pack_id, safe=safe)
                if by_source:
                    source = (self._dialect.json_get_safe if safe else self._dialect.json_get)(col, "source")
                    untagged = f"{self._dialect.json_truthy_text(col, 'pack_id')} IS NULL"
                    where_sql = f"({where_sql}) OR ({source} = :pack_tag AND {untagged})"
                return f"SELECT 1 FROM {self._table(table)} WHERE {where_sql} LIMIT 1", params  # noqa: S608

            return self._index_first(build, self._fetch_one) is not None

        return probe("doc_nodes", "properties", by_source=False) or probe("doc_sources", "metadata", by_source=True)

    def count_sources_scoped(self, pack_ids: list[str]) -> int:
        """Exact ``COUNT(*)`` counterpart to ``list_sources_scoped``, same
        ``_doc_owner_pred_scoped`` predicate (pack_id-priority, source
        fallback only when pack_id is absent), unbounded by any LIMIT
        (added for #407's per-pack doc_sources-residue diagnostic, which
        needs a count, not a page of rows). Empty ``pack_ids`` -> ``0``
        without querying. FAIL-CLOSED ON UNAVAILABLE, same reasoning as
        ``list_sources_scoped``: raises rather than returning ``0``, so an
        outage is never mistaken for a genuinely-empty pack."""
        self._require_available()
        if not pack_ids:
            return 0

        def build(safe: bool) -> tuple[str, dict[str, Any]]:
            pred, transform = _doc_owner_pred_scoped(self._dialect, ":sc_packs", safe=safe)
            sql = f"SELECT COUNT(*) FROM {self._table('doc_sources')} WHERE {pred}"  # noqa: S608
            return sql, {"sc_packs": transform(sorted(set(pack_ids)))}

        return int(self._index_first(build, self._fetch_one)[0])

    # ------------------------------------------------------------------
    # Usage of one user (#960)
    # ------------------------------------------------------------------

    def count_nodes_by_owner(self, owner_id: str) -> int:
        """The number of ``doc_nodes`` rows whose ``properties.owner_id`` is this string."""
        return self._count_json_owner("doc_nodes", "properties", "owner_id", owner_id)

    def count_sources_by_user(self, user_id: str) -> int:
        """The number of ``doc_sources`` rows whose ``metadata.user_id`` is this string."""
        return self._count_json_owner("doc_sources", "metadata", "user_id", user_id)

    def _count_json_owner(self, table: str, col: str, key: str, value: str) -> int:
        """Reads the full table without the owner index of ``DOCUMENT_INDEXES``. A row whose
        value is not a JSON string, or whose column has no valid JSON, belongs to no user."""
        self._require_available()

        def build(safe: bool) -> tuple[str, dict[str, Any]]:
            pred, transform = _json_str_in(self._dialect, col, key, ":owners")
            if self._dialect.name == "sqlite" and not safe:
                # Both terms are columns of the index, so no row is read. ``json_valid`` would read
                # it. Only a value that no writer of this package can store makes a difference:
                # a JSONB BLOB, and JSON5 text on SQLite 3.42 to 3.44.
                pred = f"{self._dialect.json_get(col, key)} IN (SELECT value FROM json_each(:owners))"
                pred += f" AND json_type({col}, '$.{key}') = 'text'"
            return f"SELECT COUNT(*) FROM {self._table(table)} WHERE {pred}", {"owners": transform([value])}  # noqa: S608

        return int(self._index_first(build, self._fetch_one)[0])

    def count_audit_events(self, subject_id: str, event_type: str) -> int:
        """The number of audit rows of one subject and event type."""
        self._require_available()
        sql = (
            f"SELECT COUNT(*) FROM {self._table('audit_log')}"  # noqa: S608
            " WHERE subject_id=:subject_id AND event_type=:event_type"
        )
        return int(self._fetch_one(sql, {"subject_id": subject_id, "event_type": event_type})[0])

    # ------------------------------------------------------------------
    # Audit log
    # ------------------------------------------------------------------

    def log_event(
        self, event_type: str, subject_id: str | None, details: dict[str, Any],
        timestamp: datetime | None = None,
    ) -> str:
        """``timestamp`` is the time of the event when the row is written later (#949)."""
        self._require_available()
        event_id = time_ordered_id()
        now = timestamp or datetime.now(UTC)
        sql = self._dialect.insert(
            self._table("audit_log"),
            ["event_id", "event_type", "subject_id", "details", "timestamp"],
            json_columns=["details"],
        )
        self._exec_audit_write(
            sql,
            {
                "event_id": event_id,
                "event_type": event_type,
                "subject_id": subject_id,
                "details": dump_props(details),
                "timestamp": self._dialect.bind_value_for_timestamp(now),
            },
        )
        return event_id

    def get_audit_log(
        self, limit: int = 100, event_type: str | None = None, subject_id: str | None = None
    ) -> list[dict[str, Any]]:
        """The newest rows. ``event_type`` and ``subject_id`` apply before the limit.
        ``event_id`` settles equal times, so the rows do not depend on the index (#1056).

        ``limit <= 0``: returns ``[]`` without querying -- same contract
        as ``list_nodes`` above."""
        self._require_available()
        if limit <= 0:
            return []
        where, params = [], {"lim": limit}
        if event_type:
            where.append("event_type=:event_type")
            params["event_type"] = event_type
        if subject_id is not None:
            where.append("subject_id=:subject_id")
            params["subject_id"] = subject_id
        sql = (
            f"SELECT event_id, event_type, subject_id, details, timestamp"
            f" FROM {self._table('audit_log')}"
            f"{' WHERE ' + ' AND '.join(where) if where else ''}"
            f" ORDER BY timestamp DESC, event_id LIMIT :lim"
        )
        rows = self._fetch_all(sql, params)
        return [self._row_to_audit(r) for r in rows]

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------

    _STATS_TABLES = (
        ("doc_nodes", "nodes"),
        ("doc_sources", "sources"),
        ("audit_log", "audit_log"),
    )

    def collection_stats(self) -> dict[str, int]:
        self._require_available()
        counts: dict[str, int] = {}
        for table, key in self._STATS_TABLES:
            sql = f"SELECT COUNT(*) AS cnt FROM {self._table(table)}"  # noqa: S608
            row = self._fetch_one(sql, {})
            counts[key] = int(self._row_get(row, "cnt")) if row is not None else 0
        return counts

    def ping(self) -> bool:
        try:
            self._fetch_one("SELECT 1 AS ok", {})
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Row -> dict shaping
    #
    # decode_properties() (opencrab.stores._graph_common) tolerates both a
    # raw JSON TEXT string (what sqlite3 returns for the JSON-typed columns
    # here) and an already-decoded dict/None (what psycopg2 returns for
    # JSONB) — so this shaping code needs no per-dialect branch, unlike
    # LocalSQLDocStore (json.loads) vs PgDocStore (_as_dict, pre-#402) today.
    # #402: unlike _as_dict(), a non-dict/malformed value no longer silently
    # collapses to {} — the row is still returned (multi-row/export shape,
    # Cluster C), only marked with property_decode_error so a caller can
    # tell a corrupted row from a legitimately empty one.
    # ------------------------------------------------------------------

    def _row_to_node(self, row: Any) -> dict[str, Any]:
        properties, corrupted = decode_properties(self._row_get(row, "properties"))
        entry = {
            "space": self._row_get(row, "space"),
            "node_id": self._row_get(row, "node_id"),
            "node_type": self._row_get(row, "node_type"),
            "properties": properties,
            "updated_at": _ts_str(self._row_get(row, "updated_at")),
        }
        if corrupted:
            entry["property_decode_error"] = True
        return entry

    def _row_to_source(self, row: Any) -> dict[str, Any]:
        metadata, corrupted = decode_properties(self._row_get(row, "metadata"))
        entry = {
            "source_id": self._row_get(row, "source_id"),
            "text": self._row_get(row, "text"),
            "metadata": metadata,
            "ingested_at": _ts_str(self._row_get(row, "ingested_at")),
        }
        if corrupted:
            entry["property_decode_error"] = True
        return entry

    def _row_to_audit(self, row: Any) -> dict[str, Any]:
        details, corrupted = decode_properties(self._row_get(row, "details"))
        entry = {
            "event_id": self._row_get(row, "event_id"),
            "event_type": self._row_get(row, "event_type"),
            "subject_id": self._row_get(row, "subject_id"),
            "details": details,
            "timestamp": _ts_str(self._row_get(row, "timestamp")),
        }
        if corrupted:
            entry["property_decode_error"] = True
        return entry
