"""
SqlDialect — a small, frozen value object capturing the SQLite ↔ PostgreSQL
SQL-text differences that this codebase's dual-dialect modules share.

WHO USES IT is deliberately not enumerated here. The set has grown steadily
since this object was introduced, and every list written down went stale on
the next adopter. Ask the code instead:

    grep -rn "_sql_dialect import\\|self\\._dialect\\." --include="*.py" opencrab/

THIS IS NOT A GENERAL SQL RENDERER. It only reproduces the handful of
fragments its callers actually need:
    - INSERT (plain) / INSERT-as-upsert (``INSERT ... ON CONFLICT (...) DO
      UPDATE SET ...`` — identical shape on both dialects; SQLite has
      supported this upsert syntax since 3.24 (2018), see "ROWID STABILITY"
      below for why this replaced an earlier ``INSERT OR REPLACE`` SQLite
      branch)
    - DDL rendered from one dialect-neutral ``SchemaSpec``
    - a couple of small per-value helpers (timestamp bind value, "now"
      SQL fragment, json_extract-vs-->> for per-key JSON access)

WHAT IT DELIBERATELY DOES NOT COVER:
    - keyword_search: FTS5 bm25() vs tsvector/pg_trgm is too divergent for a
      shared fragment (per Stage 6a instructions) — each doc store keeps
      its own full implementation.
    - schema/table qualification (PG's `"schema".table` prefix): that is
      store-owned state (``self._schema``), not a dialect concern — callers
      pass already-qualified table names into ``insert``/``upsert``.
    - placeholder binding at the call site: both engines accept NAMED
      (``:name``) bind params in practice (sqlite3 supports paramstyle
      "named" natively, not just "qmark" — see sqlite3 docs), so shared
      call sites can use ``:name`` uniformly for both dialects. This
      dialect still records ``placeholder_style`` as an accurate
      *characterization* of the two dialects' conventional styles (SQLite
      qmark ``?``, PG named ``:x``) — useful for tests/docs, not because
      any shared code path branches on it.

DERIVATION: every fragment below was checked against the literal SQL text in
local_sql_doc_store.py and pg_doc_store.py at Stage 6a authoring time (see
DOC_STORE_SCHEMA in _sql_doc_base.py for the exact column-by-column mapping).

ROWID STABILITY (Stage 6b post-adoption fix — a real regression the reviewer
caught, not a Stage 6a design choice): ``upsert()``'s SQLite branch originally
emitted ``INSERT OR REPLACE``, which is a DELETE-then-INSERT under the hood —
it allocates a NEW rowid for the replaced row. The pre-refactor
local_graph_store.py instead hand-wrote ``INSERT ... ON CONFLICT (...) DO
UPDATE SET ...`` (rowid-preserving), because _sql_graph_base.py's
find_neighbors()/export_*() relied on stable, repeatable no-ORDER-BY scan order
across re-upserts of already-seen keys (a LIMIT-capped read must return the
*same* truncated subset run over run, not just an unordered equivalent set). Once
LocalGraphStore adopted this shared dialect, the OR-REPLACE branch silently
reintroduced that instability. Fixed by dropping the SQLite/PG branch
entirely: SQLite has supported ``ON CONFLICT (...) DO UPDATE SET col =
EXCLUDED.col`` since 3.24 (2018), so one code path now serves both dialects.
The doc-store callers (upsert_node_doc/upsert_source) are unaffected by this
change in the sense that matters here — list_nodes()/list_sources() are
already exercised only via order-agnostic (sorted-set) parity assertions, so
they never depended on OR REPLACE's delete+reinsert behavior for
correctness — but they get the same rowid-preserving upsert as a side effect
of the unification.

``find_neighbors()`` no longer relies on this property (#937). It orders its
candidates by edge key, so an update that moves a row cannot change its result.
On PostgreSQL an update can move a row even with ``ON CONFLICT DO UPDATE``. The
``*_scoped`` lists and ``find_by_relations*()`` order by key for the same reason
(#995). The unscoped ``export_nodes()`` and ``export_edges()`` have no ``ORDER BY``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

ColumnKind = Literal["text", "json", "timestamp"]

# issue #415: process-wide cache for whether this SQLite build's json_valid()
# accepts the 2-arg (flag) form. See json_valid_expr() below for why this is
# feature-detected by executing a probe query rather than compared against
# sqlite3.sqlite_version -- the capability is a property of the linked SQLite
# library, identical for every connection in this process.
_JSON5_VALID_SUPPORTED: bool | None = None


def sqlite_json5_valid_supported(conn: sqlite3.Connection | None = None) -> bool:
    """SQLite `json_valid(x, Y)`의 두 번째 인자(플래그) 지원 여부. 이
    능력은 연결이 바인딩된 SQLite 라이브러리 빌드 자체의 속성이라 같은
    프로세스의 어느 연결로 검출해도 같은 값이 나온다 -- 버전 문자열
    비교 대신 `SELECT json_valid('{}', 3)`를 실제로 실행해 검출하고,
    한 번 검출한 결과는 프로세스 수명 동안 캐시한다(연결마다 다시
    검출하지 않음 -- 다시 검출해도 같은 프로세스 안에서는 항상 같은
    값이 나오므로 과잉 작업일 뿐이다)."""
    global _JSON5_VALID_SUPPORTED
    if _JSON5_VALID_SUPPORTED is not None:
        return _JSON5_VALID_SUPPORTED
    probe = conn or sqlite3.connect(":memory:")
    try:
        probe.execute("SELECT json_valid('{}', 3)")
        _JSON5_VALID_SUPPORTED = True
    except sqlite3.OperationalError:
        _JSON5_VALID_SUPPORTED = False
    finally:
        if conn is None:
            probe.close()
    return _JSON5_VALID_SUPPORTED


def reset_json5_valid_cache_for_testing() -> None:
    """시험 전용. 캐시를 지워 두 분기(지원/미지원)를 강제로 재검출하게
    한다 -- 실제 SQLite 버전과 무관하게 두 렌더링 경로를 각각 시험하는
    유일한 방법."""
    global _JSON5_VALID_SUPPORTED
    _JSON5_VALID_SUPPORTED = None


def json_valid_expr(col: str, *, conn: sqlite3.Connection | None = None) -> str:
    """`json_valid(col)` 자리를 전부 대신하는 단일 합류점. 검출 결과에
    따라 `json_valid(col, 3)`(JSON5 허용) 또는 `json_valid(col)`(엄격
    RFC8259, SQLite < 3.45의 알려진 한계)을 낸다."""
    if sqlite_json5_valid_supported(conn):
        return f"json_valid({col}, 3)"
    return f"json_valid({col})"


@dataclass(frozen=True)
class JsonField:
    """One JSON field as three SQL expressions. At most one of them is not NULL, and
    all three are NULL for a missing key, JSON null, an object and an array (#583)."""

    number: str
    text: str
    boolean: str  # 'true' or 'false', as text


@dataclass(frozen=True)
class Column:
    """One DDL column. ``default`` is an abstract literal ("" or "{}"); it is
    rendered per-dialect by ``SqlDialect.render_ddl`` (e.g. "{}" becomes
    ``'{}'`` for SQLite TEXT but ``'{}'::jsonb`` for PG JSONB)."""

    name: str
    kind: ColumnKind
    not_null: bool = True
    default: str | None = None


@dataclass(frozen=True)
class TableSpec:
    name: str
    columns: tuple[Column, ...]
    primary_key: tuple[str, ...]


@dataclass(frozen=True)
class IndexSpec:
    name: str
    table: str
    expr: str = ""  # e.g. "updated_at" or "timestamp DESC"
    json_key: tuple[str, str] | None = None
    """(column, key) for a JSON-field expression index (e.g. graph-store's
    idx_nodes_pack on properties->>'pack_id'). Mutually exclusive with
    ``expr`` — when set, ``SqlDialect.render_ddl`` computes the per-dialect
    expression via ``json_index_expr`` instead of using ``expr`` verbatim,
    since a JSON-key extraction is not renderable as one dialect-neutral
    string (see ``SqlDialect.json_get`` / ``json_index_expr``)."""


@dataclass(frozen=True)
class SchemaSpec:
    tables: tuple[TableSpec, ...]
    indexes: tuple[IndexSpec, ...]


@dataclass(frozen=True)
class SqlDialect:
    name: Literal["sqlite", "postgres"]
    placeholder_style: Literal["qmark", "named"]

    # ------------------------------------------------------------------
    # Value shaping (Python-side bind values / read-side decode)
    # ------------------------------------------------------------------

    def now_expr(self) -> str:
        """SQL-side "current time" fragment.

        Two ways to stamp a timestamp coexist in this codebase, and they are
        not interchangeable. Computing ``datetime.now(UTC)`` in Python gives
        both backends one wall-clock source of truth instead of trusting the
        DB server's clock (which could differ from the app server's); using
        this fragment puts the clock in the statement, which is what a SET
        clause needs when there is no Python-side value to bind (e.g. an
        upsert whose ``updated_at`` must follow the row's DDL DEFAULT
        format).
        """
        return "datetime('now')" if self.name == "sqlite" else "NOW()"

    def bind_value_for_timestamp(self, dt: datetime) -> Any:
        """Python value to bind for a ``timestamp`` column: SQLite binds an
        ISO-8601 string (its timestamp columns are TEXT), PG binds a
        ``datetime`` object directly (TIMESTAMPTZ, coerced by the driver)."""
        return dt.isoformat() if self.name == "sqlite" else dt

    def json_get(self, col: str, key: str) -> str:
        """Per-key JSON field extraction, e.g.
        ``json_extract(properties, '$.pack_id')`` vs
        ``properties->>'pack_id'``.

        This is for reading ONE key inside SQL — filter and scope
        predicates, projections, aggregates, index expressions: anywhere a
        single key has to be read by the database rather than by the caller.
        Serializing a whole JSON column and decoding a fetched row are
        separate, store-level concerns (and they differ per backend); needing
        this fragment says nothing about how a store handles those."""
        if self.name == "sqlite":
            return f"json_extract({col}, '$.{key}')"
        return f"{col}->>'{key}'"

    def json_get_safe(self, col: str, key: str) -> str:
        """issue #415: same value as ``json_get()``, but SQL NULL instead of
        an exception when ``col`` is syntactically malformed JSON. The
        rendered text differs from ``json_get()`` and therefore from
        ``idx_nodes_pack``'s DDL expression -- callers that need the DDL's
        exact index-matching literal (``_scoped_node_where``'s clause 1) must
        keep using ``json_get()`` and handle malformed rows some other way
        (see that method's ``safe`` kwarg)."""
        raw = self.json_get(col, key)
        if self.name == "sqlite":
            return f"(CASE WHEN {json_valid_expr(col)} THEN {raw} ELSE NULL END)"
        return raw

    def json_field(self, col: str, key: str, *, safe: bool = False) -> JsonField:
        """The field that the bind parameter ``key`` names, split by JSON type (#583).

        The caller binds ``json_field_key(name)``, so a name from a caller never
        enters the SQL text. The type comes from the JSON and not from the
        extracted value, because SQLite extracts ``true`` as 1.

        A number outside [-2**63, 2**63) is NULL. SQLite reads such an integer as
        a REAL, so it cannot compare it exactly. PostgreSQL applies the same bounds.

        ``safe`` gives NULL for a ``col`` that is not JSON, as ``json_get_safe`` does."""
        if self.name == "sqlite":
            if safe:
                col = f"(CASE WHEN {json_valid_expr(col)} THEN {col} END)"
            kind, raw = f"json_type({col}, {key})", f"json_extract({col}, {key})"
            return JsonField(
                number=(
                    f"(CASE WHEN {kind} = 'integer' AND typeof({raw}) = 'integer' THEN {raw}"
                    f" WHEN {kind} = 'real' AND {raw} >= -9223372036854775808.0"
                    f" AND {raw} < 9223372036854775808.0 THEN {raw} END)"
                ),
                text=f"(CASE WHEN {kind} = 'text' THEN {raw} END)",
                boolean=f"(CASE WHEN {kind} IN ('true', 'false') THEN {kind} END)",
            )
        node, raw = f"({col}->CAST({key} AS text))", f"({col}->>CAST({key} AS text))"
        value = f"CAST({node} AS numeric)"
        return JsonField(
            # The inner CASE keeps the cast away from a value that is not a number.
            number=(
                f"(CASE WHEN jsonb_typeof({node}) = 'number' THEN"
                f" (CASE WHEN {value} >= -9223372036854775808 AND {value} < 9223372036854775808"
                f" THEN {value} END) END)"
            ),
            text=f"(CASE WHEN jsonb_typeof({node}) = 'string' THEN {raw} END)",
            boolean=f"(CASE WHEN jsonb_typeof({node}) = 'boolean' THEN {raw} END)",
        )

    def json_field_key(self, name: str) -> str:
        """The value to bind as the ``key`` of ``json_field``. ``name`` must hold no
        quote, backslash or control character: the path of SQLite has no escape for them."""
        return f'$."{name}"' if self.name == "sqlite" else name

    def json_number(self, placeholder: str) -> str:
        """The number whose JSON text is bound as ``placeholder``. Both sides of a
        comparison then go through one parser, so equal texts give equal values."""
        if self.name == "sqlite":
            return f"json_extract({placeholder}, '$')"
        return f"CAST({placeholder} AS numeric)"

    def json_truthy_text(self, col: str, key: str) -> str:
        """Canonical TEXT form of a JSON field, or SQL NULL — mirroring
        Python's truthiness test in ``opencrab/stores/_graph_common.py``'s
        ``_node_pack_id`` (``str(pid) if pid else None``), not just
        ``json_get``'s bare extraction:

        - JSON ``null``/missing key -> NULL (``json_get`` already got this
          part right on its own).
        - JSON ``""`` (empty string) -> NULL (``json_get`` alone does NOT:
          a bare extraction is non-NULL text ``''``, which a naive ``pid IS
          NULL`` check would miss, wrongly treating an empty-string pack_id
          as a real foreign pack_id instead of "no pack_id").
        - JSON ``0``/``0.0``/``false`` -> NULL (same gap: these are non-NULL
          but Python-falsy). Zero is compared numerically (PG: cast to
          ``numeric``; SQLite: ``json_extract`` already normalises any zero
          REAL to ``'0.0'`` on CAST), not as raw text, so ``0``/``0.0``/
          ``0.00``/``-0`` all collapse to the same NULL regardless of how
          the number was originally written.
        - JSON string ``"0"`` -> ``'0'`` (stays truthy — distinguished from
          the number ``0`` via ``json_type``/``jsonb_typeof``, since a bare
          text comparison cannot tell a JSON number from a JSON string that
          happens to look like one).
        - JSON number (e.g. ``1``) -> its TEXT form (e.g. ``'1'``), so it
          can actually match a ``pack_ids`` list of strings — SQLite's
          ``json_extract`` preserves the JSON scalar's native type, and
          comparing an INTEGER to a bound TEXT parameter never matches.
        - JSON ``true`` -> ``'True'`` (matches Python's ``str(True)``).

        SCALAR VALUES ONLY. This is exact for string/number/boolean/null —
        every shape ``pack_id`` has ever actually held (measured live,
        2026-08-05: every graph_nodes and graph_edges row holds JSON
        text or has no ``pack_id``; no object, array, number or
        boolean row). For a JSON object or array,
        behavior is UNDEFINED relative to Python: this falls through to
        ``ELSE`` (SQLite: the raw JSON text, e.g. ``'{"a":1}'``; PG: same
        via ``->>``), while Python's ``str(pid)`` on a dict/list produces
        Python's own repr (e.g. ``"{'a': 1}"``) — the two will never agree
        on a canonical text form for a composite value, and reconciling
        JSON-serialization vs Python-repr is not attempted here (a
        composite ``pack_id`` is a data error, not a value either side
        needs to correctly rank-and-file). See
        ``_SqlGraphStoreBase._confirm_neighbors``
        for why the Python-side filter staying in place still matters for
        this one gap.

        Used by ``_SqlGraphStoreBase._pack_where`` for both the node- and
        edge-side pack_id checks so the pushed-down SQL predicate and
        ``_node_passes``/``_edge_passes`` can never disagree on what counts
        as "no pack_id" (see issue #62 comment thread, cluster 5 —
        empty-vs-absent divergence).
        """
        raw = self.json_get(col, key)
        if self.name == "sqlite":
            typ = f"json_type({col}, '$.{key}')"
            # issue #415: json_type() itself (the CASE selector) throws on a
            # syntactically malformed properties/metadata value, before any
            # WHEN branch runs -- wrap the whole CASE in an outer guard so
            # one broken row can't take down the entire query. A broken row
            # folds to NULL, i.e. "pack_id absent", matching this method's
            # existing falsy-exclusion contract rather than adding a new one.
            inner = (
                f"(CASE {typ}"
                f" WHEN 'null' THEN NULL"
                f" WHEN 'false' THEN NULL"
                f" WHEN 'true' THEN 'True'"
                f" WHEN 'text' THEN NULLIF({raw}, '')"
                f" WHEN 'integer' THEN NULLIF(CAST({raw} AS TEXT), '0')"
                f" WHEN 'real' THEN NULLIF(CAST({raw} AS TEXT), '0.0')"
                f" ELSE CAST({raw} AS TEXT)"  # missing key, object, array
                f" END)"
            )
            return f"(CASE WHEN NOT {json_valid_expr(col)} THEN NULL ELSE {inner} END)"
        node = f"{col}->'{key}'"
        typ = f"jsonb_typeof({node})"
        return (
            f"(CASE {typ}"
            f" WHEN 'null' THEN NULL"
            f" WHEN 'boolean' THEN (CASE WHEN {raw} = 'true' THEN 'True' ELSE NULL END)"
            f" WHEN 'string' THEN NULLIF({raw}, '')"
            # Text comparison alone would miss "0.0"/"0.00"/"-0" — jsonb's
            # ->> preserves the number's original literal spelling, unlike
            # SQLite's CAST (see docstring), so this compares numerically.
            f" WHEN 'number' THEN (CASE WHEN ({node})::numeric = 0 THEN NULL ELSE {raw} END)"
            f" ELSE {raw}"  # missing key, object, array
            f" END)"
        )

    def json_index_expr(self, col: str, key: str) -> str:
        """``json_get`` wrapped for use as a functional-index expression.

        PostgreSQL requires an extra pair of parens around an *operator*
        expression (``->>``) used in ``CREATE INDEX ... (expr)`` — a bare
        function call (SQLite's ``json_extract(...)``) needs none. Matches
        pg_graph_store.py's ``idx_nodes_pack ON graph_nodes((properties->>
        'pack_id'))`` vs local_graph_store.py's ``idx_nodes_pack ON
        graph_nodes(json_extract(properties, '$.pack_id'))`` verbatim.
        """
        expr = self.json_get(col, key)
        return f"({expr})" if self.name == "postgres" else expr

    def code_point_order(self, expr: str) -> str:
        """``expr`` as an ``ORDER BY`` term that sorts text by code point (#995).
        SQLite does so in a UTF-8 file, and every file that this package creates is
        one. PostgreSQL follows the collation of the database,
        and in UTF-8 the "C" collation compares bytes, which is code point order."""
        return expr if self.name == "sqlite" else f'{expr} COLLATE "C"'

    def rare(self, condition: str) -> str:
        """``condition`` with a hint that few rows match it (#1340). SQLite keeps only the mean
        number of rows of a value. In a table where one node has most of the edges it then
        reads the whole table for a node that has one edge. PostgreSQL also keeps the
        common values, and has no such hint."""
        return f"likelihood({condition}, 0.000001)" if self.name == "sqlite" else condition

    def in_string_array(
        self, expr: str, placeholder: str
    ) -> tuple[str, Callable[[list[str]], Any]]:
        """Array-bind membership test: ``expr`` IN a caller-supplied list,
        using exactly ONE bind parameter no matter how many values are in
        the list -- NOT ``_SqlGraphStoreBase._in_placeholders``'s
        one-bind-per-value expansion.

        WHY THIS EXISTS (issue #147 §3.4(c)): the read-scoping this method
        was added for pushes ``readable_pack_ids(principal)`` into a WHERE
        clause -- a set that legitimately spans every non-private pack in
        the deployment, unbounded by anything the caller authored (unlike
        the small, hand-typed ``pack_ids`` filters ``_pack_where`` and
        ``_export_nodes_where`` were originally sized for). One bind per
        value blows past SQLite's ``SQLITE_MAX_VARIABLE_NUMBER`` (as low as
        999 on some builds) with "too many SQL variables" once the scope
        is large. Chunking the ``IN`` list instead was considered and
        rejected at the design stage: an edge predicate that requires BOTH
        endpoints' pack_id to match (see ``_pack_where``'s AND-of-two-
        clauses shape) drops any edge whose two endpoints land in
        different chunks, permanently, independent of ``limit`` -- see
        issue #147 design §3.4(c). One array bind has none of that
        failure mode: exactly one placeholder, independent of scope size.

        ``placeholder`` IS AN ARGUMENT, not hardcoded to ``":packs"``,
        because bind style varies by CALL SITE, not by dialect: some call
        sites bind NAMED (``:name``) throughout, while others bind
        POSITIONAL (``?``) with a ``params: list`` -- and mixing qmark and
        named placeholders in one SQLite statement raises
        ``sqlite3.ProgrammingError``. (The split is the bind style the call
        site chose, not the driver it reaches: named binding also runs
        against a raw ``sqlite3`` connection.) A hardcoded ``:packs`` would
        compile fine here in isolation and only break at the SQL-execution
        boundary of such a positional call site, far from this function --
        so the placeholder token is threaded through instead.

        Returns ``(sql_fragment, value_transform)``. ``value_transform``
        is what the caller must apply to its Python ``list[str]`` BEFORE
        binding it as ``placeholder``'s value:
          - SQLite: ``json_each(...)`` is a table-valued function that
            reads a JSON array TEXT value, not a Python list object, so
            the transform is ``json.dumps``.
          - PostgreSQL: ``ANY(CAST(... AS text[]))`` binds a Python list
            directly -- the driver (psycopg2, via SQLAlchemy) adapts it to
            a PG array literal -- so the transform is the identity
            (``list``, which also defensively copies rather than aliasing
            the caller's list).
        """
        if self.name == "sqlite":
            return f"{expr} IN (SELECT value FROM json_each({placeholder}))", json.dumps
        return f"{expr} = ANY(CAST({placeholder} AS text[]))", list

    # ------------------------------------------------------------------
    # INSERT / UPSERT
    # ------------------------------------------------------------------

    def _value_exprs(self, columns: Sequence[str], json_columns: Sequence[str]) -> list[str]:
        """Both dialects render NAMED (``:col``) placeholders here — sqlite3
        accepts paramstyle "named" natively (see module docstring), so using
        it uniformly lets a shared call site pass ONE params dict to either
        backend's execute call instead of shaping the params twice. Only
        PG's JSON columns get the ``CAST(... AS jsonb)`` wrapper; SQLite has
        no such cast (JSON is stored as plain TEXT)."""
        return [
            f"CAST(:{c} AS jsonb)" if (c in json_columns and self.name == "postgres") else f":{c}"
            for c in columns
        ]

    def insert(
        self,
        table: str,
        columns: Sequence[str],
        *,
        json_columns: Sequence[str] = (),
    ) -> str:
        """Plain INSERT (no conflict handling) — e.g. audit_log's log_event,
        which always writes a fresh PK and never conflicts."""
        col_list = ", ".join(columns)
        values = ", ".join(self._value_exprs(columns, json_columns))
        return f"INSERT INTO {table}({col_list})\nVALUES ({values})"

    def upsert(
        self,
        table: str,
        columns: Sequence[str],
        conflict_cols: Sequence[str],
        update_cols: Sequence[str],
        *,
        json_columns: Sequence[str] = (),
    ) -> str:
        """INSERT ... ON CONFLICT (...) DO UPDATE SET ... — identical shape on
        both dialects (see module docstring's "ROWID STABILITY": SQLite's
        upsert syntax, supported since 3.24, is used here instead of INSERT
        OR REPLACE precisely because it preserves the existing row's rowid
        instead of deleting and reinserting it).
        """
        base = self.insert(table, columns, json_columns=json_columns)
        conflict = ", ".join(conflict_cols)
        set_clause = ",\n    ".join(f"{c} = EXCLUDED.{c}" for c in update_cols)
        return f"{base}\nON CONFLICT ({conflict}) DO UPDATE SET\n    {set_clause}"

    # ------------------------------------------------------------------
    # DDL
    # ------------------------------------------------------------------

    def _column_type(self, kind: ColumnKind) -> str:
        if kind == "json":
            return "JSONB" if self.name == "postgres" else "TEXT"
        if kind == "timestamp":
            return "TIMESTAMPTZ" if self.name == "postgres" else "TEXT"
        return "TEXT"

    def _default_literal(self, default: str) -> str:
        if default == "{}":
            return "'{}'::jsonb" if self.name == "postgres" else "'{}'"
        return f"'{default}'"

    def render_ddl(self, schema: SchemaSpec, *, schema_name: str | None = None) -> list[str]:
        """One schema spec -> this dialect's DDL statement list, emitted
        CREATE TABLE first and then that table's indexes, table by table.

        ``schema_name`` is only meaningful for PG (qualifies each statement
        with ``"schema".table``); SQLite has no schema concept here and
        ignores it.
        """
        prefix = f'"{schema_name}".' if (self.name == "postgres" and schema_name) else ""
        stmts: list[str] = []
        for table in schema.tables:
            col_lines: list[str] = []
            single_pk = table.primary_key[0] if len(table.primary_key) == 1 else None
            for col in table.columns:
                sql_type = self._column_type(col.kind)
                line = f"{col.name} {sql_type}"
                if col.name == single_pk:
                    line += " PRIMARY KEY"
                    if col.not_null:
                        line += " NOT NULL"
                else:
                    if col.not_null:
                        line += " NOT NULL"
                    if col.default is not None:
                        line += f" DEFAULT {self._default_literal(col.default)}"
                col_lines.append(line)
            if single_pk is None and table.primary_key:
                col_lines.append(f"PRIMARY KEY ({', '.join(table.primary_key)})")
            body = ",\n        ".join(col_lines)
            stmts.append(f"CREATE TABLE IF NOT EXISTS {prefix}{table.name} (\n        {body}\n    )")
            for idx in schema.indexes:
                if idx.table == table.name:
                    stmts.append(self.render_index(idx, schema_name=schema_name))
        return stmts

    def render_index(self, idx: IndexSpec, *, schema_name: str | None = None) -> str:
        """One index spec -> this dialect's ``CREATE INDEX IF NOT EXISTS``."""
        prefix = f'"{schema_name}".' if (self.name == "postgres" and schema_name) else ""
        expr = self.json_index_expr(*idx.json_key) if idx.json_key else idx.expr
        return f"CREATE INDEX IF NOT EXISTS {idx.name} ON {prefix}{idx.table}({expr})"


SQLITE = SqlDialect(name="sqlite", placeholder_style="qmark")
POSTGRES = SqlDialect(name="postgres", placeholder_style="named")
