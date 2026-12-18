"""PostgreSQL 판본 스키마(#881, #847 A).

PostgreSQL 판본 객체(표, 색인, 트리거 함수, 트리거, 삭제 표식 표)의 정본이다. 표 구성과 보호 규칙은
단일 SQLite 정본(``schema.TABLE_DDL``, ``schema._rules``)에서 방언 형으로 만든다. 그래서 두 방언의 판정
조건이 같다(#807 모델 8.1절).

모든 객체는 저장소 스키마 하나에 있다. 운영은 ``public``이다. 트리거 함수는 ``SET search_path``로
``pg_catalog``와 그 스키마에 묶인다. 그래서 다른 검색 경로의 연결이 써도 같은 표를 본다.

판본 표는 저장소를 열 때 만들지 않는다. ``install``은 내부 함수이고 ``opencrab versions install``이
부른다(#811 6.3절). 판본 쓰기 켜짐은 ``record_clock`` 행의 존재다(I-05).
"""

from __future__ import annotations

import functools
import re
import secrets
from typing import Any

from opencrab.versions import read_sql
from opencrab.versions import schema as vschema

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")

# 판본 객체가 아니지만 판본 설치가 더하고 해제가 남기는 항목(#811 6.4절).
SEQUENCE = "pack_incarnation_seq"
PACKS_COLUMNS = ("incarnation", "member_gen")
MARKS_TABLE = "pack_version_delete_marks"
TABLES = vschema.TABLES + (MARKS_TABLE,)

FN_PREFIX = "ver_fn_"
TRG_PREFIX = "ver_trg_"
VFN_PREFIX = "ver_vfn_"
VTRG_PREFIX = "ver_vtrg_"

# 그래프 저장소가 판정하는 표(#839 인계).
GRAPH_TABLES = ("graph_nodes", "graph_edges")


class PgRuleDialect(vschema.RuleDialect):
    """PostgreSQL 규칙 조건. JSON 비교는 ``pack_id``를 뺀 JSONB의 텍스트 바이트다(#807 모델 8.1절)."""

    name = "postgres"
    distinct = "IS DISTINCT FROM"

    def pack(self, c: str) -> str:
        return f"({c} ->> 'pack_id')"

    def nopack(self, c: str) -> str:
        return f"(({c}) - 'pack_id')::text"

    def jtext(self, c: str) -> str:
        return f"({c})::text"

    def deleting(self, pack_expr: str) -> str:
        """같은 팩과 지금 트랜잭션의 삭제 표식(#808 계약 12절)."""
        return (f"EXISTS (SELECT 1 FROM {MARKS_TABLE} m WHERE m.pack_id = {pack_expr} "
                "AND m.xact_id = pg_current_xact_id())")


PG_RULES = PgRuleDialect()


def require_ident(schema: str) -> str:
    if not isinstance(schema, str) or not _IDENT.fullmatch(schema):
        raise ValueError(f"invalid schema identifier: {schema!r}")
    return schema


def quoted(schema: str) -> str:
    return '"' + require_ident(schema) + '"'


# ---------------------------------------------------------------------------
# 표와 색인
# ---------------------------------------------------------------------------

_ATTRS_SQLITE = "attrs TEXT NOT NULL DEFAULT '{}'"
_ATTRS_PG = "attrs JSONB NOT NULL DEFAULT '{}'"


def _pg_table(ddl: str) -> str:
    out = re.sub(r"\bINTEGER\b", "BIGINT", ddl)
    if _ATTRS_SQLITE in out:
        out = out.replace(_ATTRS_SQLITE, _ATTRS_PG)
    return out


TABLE_DDL = tuple(_pg_table(ddl) for ddl in vschema.TABLE_DDL) + (
    f"CREATE TABLE {MARKS_TABLE} (pack_id TEXT NOT NULL, xact_id xid8 NOT NULL, PRIMARY KEY (pack_id, xact_id))",
)


def index_ddl(schema: str) -> tuple[str, ...]:
    """공통 판본 색인과 PostgreSQL 읽기 색인(#840, 텍스트 열 ``COLLATE "C"``)."""
    return vschema.COMMON_INDEX_DDL + read_sql.pg_index_ddl(require_ident(schema))


def packs_ddl() -> tuple[str, ...]:
    """``packs``의 세대 열과 구성 세대 열(#808 계약 12절, #809 계약 9.2절).

    ``ADD COLUMN``의 휘발 기본값은 기존 행마다 따로 계산되므로 기존 팩이 서로 다른 세대를 받는다.
    지금 등록 INSERT는 세대를 적지 않으므로 새 등록마다 시퀀스가 새 값을 준다.
    """
    return (
        f"CREATE SEQUENCE IF NOT EXISTS {SEQUENCE}",
        f"ALTER TABLE packs ADD COLUMN IF NOT EXISTS incarnation BIGINT NOT NULL DEFAULT nextval('{SEQUENCE}')",
        "ALTER TABLE packs ADD COLUMN IF NOT EXISTS member_gen BIGINT NOT NULL DEFAULT 0",
    )


# ---------------------------------------------------------------------------
# 트리거
# ---------------------------------------------------------------------------

_RETURNS = {"INSERT": "NEW", "UPDATE": "NEW", "DELETE": "OLD"}


def _body(cond: str, err: str, ret: str) -> str:
    return (f"\nBEGIN\n  IF {cond} THEN\n    RAISE EXCEPTION '{err}';\n  END IF;\n"
            f"  RETURN {ret};\nEND\n")


def _src(name: str) -> str:
    return f"(SELECT 1 FROM content_sources cs WHERE cs.source_id = {name})"


def _vector_rules() -> list[tuple[str, str, str, str]]:
    """벡터 표 규칙(#807 모델 8.1절의 PostgreSQL 벡터 표 행, #808 계약 9.3절의 예약 id).

    (이름, 사건, 조건, 오류). 보호 원문 id 행의 ``node_id``, 임베딩 바이트, 문서, ``pack_id`` 밖 메타데이터
    변경과 삭제를 막는다. ``pack_id`` 열과 메타데이터 ``pack_id``는 바뀔 때 판본 팩으로만 바뀐다.
    임베딩은 텍스트로 비교한다. pgvector의 텍스트 출력은 왕복이 정확한 최단 표기라서 다른 값은 다른 텍스트다.
    확장 함수를 부르지 않으므로 트리거 함수가 확장의 스키마에 묶이지 않는다.
    """
    d = PG_RULES.distinct
    is_src = f"EXISTS {_src('OLD.node_id')}"
    pack = vschema._source_pack("OLD.node_id")
    return [
        ("reserved", "INSERT", f"{vschema.reserved_sql('NEW.node_id')} AND NOT {vschema.MARKER_OPEN}",
         vschema._RES),
        ("upd", "UPDATE",
         f"{is_src} AND (NEW.node_id {d} OLD.node_id "
         f"OR (NEW.embedding)::text {d} (OLD.embedding)::text "
         f"OR NEW.document {d} OLD.document "
         f"OR {PG_RULES.nopack('NEW.metadata')} {d} {PG_RULES.nopack('OLD.metadata')})", vschema._IMM),
        ("own", "UPDATE",
         f"{is_src} AND ((NEW.pack_id {d} OLD.pack_id AND NEW.pack_id {d} {pack}) "
         f"OR ({PG_RULES.pack('NEW.metadata')} {d} {PG_RULES.pack('OLD.metadata')} "
         f"AND {PG_RULES.pack('NEW.metadata')} {d} {pack}))", vschema._OWN),
        ("del", "DELETE", is_src, vschema._IMM),
    ]


# TRUNCATE는 행 트리거를 호출하지 않는다. 보호하는 구성 행이 있을 때만 일반 표 비우기를 막는다.
# 판본 이력 삭제는 팩별 DELETE만 허용한다. TRUNCATE에는 팩 범위가 없다.
_TRUNCATE_WHERE = {
    'graph_nodes': f"{vschema._is_target('r.node_id')} OR {vschema._is_content('r.node_id')}",
    'graph_edges': vschema._is_content('r.from_id'),
    'doc_nodes': vschema._is_content('r.node_id'),
    'doc_sources': vschema._is_source('r.source_id'),
    'doc_source_integrity': vschema._is_source('r.source_id'),
    **dict.fromkeys(vschema.TABLES, 'TRUE'),
}


_TRUNCATE_BODY = (
    "\nDECLARE\n  protected boolean;\nBEGIN\n"
    "  EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I.%I v JOIN content_sources cs "
    "ON cs.source_id = v.node_id)', TG_TABLE_SCHEMA, TG_TABLE_NAME) INTO protected;\n"
    f"  IF protected THEN\n    RAISE EXCEPTION '{vschema._IMM}';\n  END IF;\n"
    "  RETURN NULL;\nEND\n"
)


@functools.cache
def functions() -> dict[str, str]:
    """트리거 함수 이름 -> 본문(``prosrc``와 같은 문자열)."""
    out = {f"{FN_PREFIX}{name}": _body(cond, err, _RETURNS[event])
           for name, _table, event, cond, err in vschema._rules(PG_RULES)}
    for name, event, cond, err in _vector_rules():
        out[f"{VFN_PREFIX}{name}"] = _body(cond, err, _RETURNS[event])
    for table, condition in _TRUNCATE_WHERE.items():
        error = vschema._HIST if table in vschema.TABLES else vschema._IMM
        out[f'{FN_PREFIX}truncate_{table}'] = _body(
            f'EXISTS (SELECT 1 FROM {table} r WHERE {condition})', error, 'NULL')  # noqa: S608
    out[f"{VFN_PREFIX}truncate"] = _TRUNCATE_BODY
    return out


class TriggerSpec:
    """기대 트리거 하나. 판정은 이름, 표, 사건, 행 단위, 활성, 조건 없음, 함수(스키마, 이름, 본문, 설정)다."""

    __slots__ = ("name", "table", "event", "row", "function")

    def __init__(self, name: str, table: str, event: str, row: bool, function: str) -> None:
        self.name, self.table, self.event, self.row, self.function = name, table, event, row, function

    def ddl(self) -> str:
        level = "ROW" if self.row else "STATEMENT"
        return (f"CREATE TRIGGER {self.name} BEFORE {self.event} ON {self.table} "
                f"FOR EACH {level} EXECUTE FUNCTION {self.function}()")

    def tgtype(self) -> int:
        # pg_trigger.tgtype 비트: ROW 1, BEFORE 2, INSERT 4, DELETE 8, UPDATE 16, TRUNCATE 32.
        bits = {"INSERT": 4, "DELETE": 8, "UPDATE": 16, "TRUNCATE": 32}[self.event]
        return bits | 2 | (1 if self.row else 0)


def triggers() -> list[TriggerSpec]:
    """판본 표와 기존 표의 고정 트리거(벡터 표 제외)."""
    specs = [TriggerSpec(f"{TRG_PREFIX}{name}", table, event, True, f"{FN_PREFIX}{name}")
             for name, table, event, _cond, _err in vschema._rules(PG_RULES)]
    specs.extend(TriggerSpec(f'{TRG_PREFIX}truncate_{table}', table, 'TRUNCATE', False,
                             f'{FN_PREFIX}truncate_{table}') for table in _TRUNCATE_WHERE)
    return specs


def vector_triggers(table: str) -> list[TriggerSpec]:
    """설정한 벡터 컬렉션 표 하나의 보호 트리거."""
    require_ident(table)
    out = [TriggerSpec(f"{VTRG_PREFIX}{name}", table, event, True, f"{VFN_PREFIX}{name}")
           for name, event, _cond, _err in _vector_rules()]
    out.append(TriggerSpec(f"{VTRG_PREFIX}truncate", table, "TRUNCATE", False, f"{VFN_PREFIX}truncate"))
    return out


def function_config(schema: str) -> list[str]:
    """트리거 함수의 ``proconfig``. 함수가 저장소 스키마에 묶인다.

    PostgreSQL은 필요할 때만 식별자를 따옴표로 저장한다. 판정은 따옴표를 뺀 문자열을 비교한다. 스키마 이름은
    ``require_ident``가 따옴표 없는 식별자로 제한한다.
    """
    return [f"search_path=pg_catalog, {quoted(schema)}, pg_temp"]


def function_ddl(schema: str) -> tuple[str, ...]:
    path = f"pg_catalog, {quoted(schema)}, pg_temp"
    return tuple(
        f"CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql "
        f"SET search_path = {path} AS $ver${body}$ver$"
        for name, body in functions().items()
    )


# ---------------------------------------------------------------------------
# 카탈로그 판정
# ---------------------------------------------------------------------------


class VersionSchemaState:
    ABSENT = vschema.VersionSchemaState.ABSENT
    INSTALLED = vschema.VersionSchemaState.INSTALLED
    PARTIAL = vschema.VersionSchemaState.PARTIAL


def _rows(conn: Any, sql: str, **params: Any) -> list[tuple]:
    from sqlalchemy import text

    return [tuple(r) for r in conn.execute(text(sql), params).fetchall()]


def bind_path(conn: Any, schema: str) -> None:
    """이 트랜잭션의 검색 경로를 저장소 스키마로 둔다. 카탈로그 문장의 표 이름 표기가 이 경로를 따른다."""
    from sqlalchemy import text

    conn.execute(text("SELECT set_config('search_path', :p, true)"), {"p": f"{quoted(schema)}, pg_catalog, pg_temp"})



def _normalize(value: str, schema: str) -> str:
    """정의 문장에서 저장소 스키마 한정을 뺀다. 그래서 판정이 연결의 검색 경로와 스키마 이름에 기대지 않는다."""
    return value.replace(f'{quoted(schema)}.', "").replace(f"{schema}.", "")


def table_catalog(conn: Any, schema: str) -> dict[str, Any]:
    """판본 표, 색인, ``packs``의 판본 열과 시퀀스의 정규 기술. 검색 경로와 무관하다."""
    names = list(TABLES)
    out: dict[str, Any] = {"tables": {}, "indexes": {}, "packs_columns": {}, "sequence": None}
    for (rel,) in _rows(conn, "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                              "WHERE n.nspname = :s AND c.relkind = 'r' AND c.relname = ANY(:t) ORDER BY 1",
                        s=schema, t=names):
        cols = _rows(conn, "SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, "
                           "pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a "
                           "LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
                           "WHERE a.attrelid = (:s || '.' || :r)::regclass AND a.attnum > 0 "
                           "AND NOT a.attisdropped ORDER BY a.attnum", s=quoted(schema), r=rel)
        cons = _rows(conn, "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                           "WHERE conrelid = (:s || '.' || :r)::regclass ORDER BY conname", s=quoted(schema), r=rel)
        out["tables"][rel] = {"columns": [list(c) for c in cols],
                              "constraints": [[n, _normalize(dfn, schema)] for n, dfn in cons]}
    for name, dfn in _rows(conn, "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = :s "
                                 "AND tablename = ANY(:t) ORDER BY 1", s=schema, t=names):
        out["indexes"][name] = _normalize(dfn, schema)
    for col in _rows(conn, "SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, "
                           "pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a "
                           "JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
                           "LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
                           "WHERE n.nspname = :s AND c.relname = 'packs' AND a.attname = ANY(:cols) "
                           "AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attname",
                        s=schema, cols=list(PACKS_COLUMNS)):
        out["packs_columns"][col[0]] = [col[0], col[1], col[2], _normalize(col[3] or "", schema) or None]
    seq = _rows(conn, "SELECT s.seqtypid::regtype::text, s.seqstart, s.seqincrement, s.seqmin, s.seqcycle "
                      "FROM pg_sequence s JOIN pg_class c ON c.oid = s.seqrelid "
                      "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = :s AND c.relname = :q",
                s=schema, q=SEQUENCE)
    out["sequence"] = list(seq[0]) if seq else None
    return out


def trigger_catalog(conn: Any, schema: str, tables: list[str] | None = None) -> dict[tuple[str, str], dict[str, Any]]:
    """표와 이름을 키로 쓴다. 여러 벡터 표에서 트리거 이름을 공유한다. ``tables``가 있으면 그 표의 트리거만 본다."""
    sql = ("SELECT t.tgname, c.relname, t.tgtype, t.tgenabled, "
           "t.tgqual IS NULL AND cardinality(t.tgattr) = 0 AND t.tgnargs = 0, fn.nspname, p.proname, "
           "p.prosrc, p.proconfig FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
           "JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_proc p ON p.oid = t.tgfoid "
           "JOIN pg_namespace fn ON fn.oid = p.pronamespace "
           "WHERE n.nspname = :s AND NOT t.tgisinternal")
    params: dict[str, Any] = {"s": schema}
    if tables is not None:
        sql += " AND c.relname = ANY(:t)"
        params["t"] = list(tables)
    return {
        (r[1], r[0]): {"table": r[1], "tgtype": int(r[2]), "enabled": r[3], "no_condition": bool(r[4]),
                    "fn_schema": r[5], "function": r[6], "body": r[7], "config": list(r[8] or [])}
        for r in _rows(conn, sql, **params)
    }


def trigger_matches(spec: TriggerSpec, got: dict[str, Any] | None, schema: str) -> bool:
    if got is None:
        return False
    return (got["table"] == spec.table and got["tgtype"] == spec.tgtype() and got["enabled"] == "O"
            and got["no_condition"] and got["fn_schema"] == schema and got["function"] == spec.function
            and got["body"] == functions()[spec.function]
            and [c.replace('"', "") for c in got["config"]] == [c.replace('"', "") for c in function_config(schema)])


def graph_triggers_ok(conn: Any, schema: str) -> bool:
    """판본 표가 없으면 사용자 트리거가 없어야 한다. 있으면 보호 트리거가 정확히 일치해야 한다(#839)."""
    got = trigger_catalog(conn, schema, list(GRAPH_TABLES))
    if not tables_present(conn, schema):
        return not got
    expected = [s for s in triggers() if s.table in GRAPH_TABLES]
    if set(got) != {(s.table, s.name) for s in expected}:
        return False
    return all(trigger_matches(s, got.get((s.table, s.name)), schema) for s in expected)


def _expected_catalog() -> dict[str, Any]:
    from opencrab.versions.pg_catalog_expected import CATALOG

    return CATALOG


def schema_state(conn: Any, schema: str) -> str:
    """판본 객체가 하나도 없으면 absent, 전부 기대와 같고 시계 행과 순번 0 행이 있으면 installed다.

    호출자가 트랜잭션을 연다. 해제가 남긴 시퀀스와 ``packs`` 열은 정의가 기대와 같으면
    absent를 막지 않는다. 정의가 다르면 partial이다.
    """
    cat = table_catalog(conn, schema)
    catalog = trigger_catalog(conn, schema)
    trig = {(t, n): v for (t, n), v in catalog.items()
            if t in GRAPH_TABLES or n.startswith((TRG_PREFIX, VTRG_PREFIX))}
    fns = {r[0] for r in _rows(conn, "SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                                     "WHERE n.nspname = :s AND (p.proname LIKE 'ver\\_fn\\_%' "
                                     "OR p.proname LIKE 'ver\\_vfn\\_%')", s=schema)}
    exp = _expected_catalog()
    leftovers_ok = (cat["sequence"] in (None, exp["sequence"])
                    and all(cat["packs_columns"].get(c) in (None, exp["packs_columns"][c]) for c in PACKS_COLUMNS))
    if not cat["tables"] and not cat["indexes"] and not trig and not fns:
        return VersionSchemaState.ABSENT if leftovers_ok else VersionSchemaState.PARTIAL
    if cat != exp or not leftovers_ok:
        return VersionSchemaState.PARTIAL
    if fns != set(functions()):
        return VersionSchemaState.PARTIAL
    fixed = triggers()
    fixed_names = {(s.table, s.name) for s in fixed}
    if {(t, n) for t, n in trig if t in GRAPH_TABLES or n.startswith(TRG_PREFIX)} != fixed_names:
        return VersionSchemaState.PARTIAL
    if not all(trigger_matches(s, trig.get((s.table, s.name)), schema) for s in fixed):
        return VersionSchemaState.PARTIAL
    if any(not _vector_trigger_ok(n, v, schema) for (_, n), v in trig.items() if n.startswith(VTRG_PREFIX)):
        return VersionSchemaState.PARTIAL
    row = _rows(conn, f"SELECT count(*) FROM {quoted(schema)}.record_clock")  # noqa: S608
    if row[0][0] != 1:
        return VersionSchemaState.PARTIAL
    if not _rows(conn, f"SELECT 1 FROM {quoted(schema)}.record_tx WHERE seq = 0"):  # noqa: S608
        return VersionSchemaState.PARTIAL
    return VersionSchemaState.INSTALLED


def _vector_trigger_ok(name: str, got: dict[str, Any], schema: str) -> bool:
    specs = {s.name: s for s in vector_triggers(got["table"])}
    return trigger_matches(specs[name], got, schema) if name in specs else False


def vector_protected(conn: Any, schema: str, table: str) -> bool:
    """벡터 컬렉션 표에 보호 트리거가 전부 기대대로 있는가."""
    got = trigger_catalog(conn, schema, [table])
    specs = vector_triggers(table)
    return all(trigger_matches(s, got.get((s.table, s.name)), schema) for s in specs)


def installed(conn: Any, schema: str) -> bool:
    return schema_state(conn, schema) == VersionSchemaState.INSTALLED


def tables_present(conn: Any, schema: str) -> bool:
    """판본 표가 하나라도 있는가. 이관 도구와 fork의 시작 거부가 쓴다(#808 계약 10.4절, #811 9절)."""
    return bool(_rows(conn, "SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE n.nspname = :s AND c.relkind = 'r' AND c.relname = ANY(:t) LIMIT 1",
                      s=schema, t=list(vschema.TABLES)))


def reject_version_tables(engine: Any, schema: str | None = None) -> None:
    """판본 표가 있는 PostgreSQL 저장소에서 판본 표를 모르는 이관 도구를 시작 전에 거부한다(#808 계약 10.4절).

    지정 스키마와 검색 경로를 모두 검사한다. 첫 스키마가 비면 뒤 스키마의 등록부를 쓸 수 있다.
    """
    from sqlalchemy import text

    from opencrab.versions.errors import VersionMigrationUnsupportedError

    if engine.dialect.name == "sqlite":
        from sqlalchemy import inspect

        if set(inspect(engine).get_table_names()).intersection(vschema.TABLES):
            raise VersionMigrationUnsupportedError("the source has version tables")
        return
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE (n.nspname = :schema OR n.nspname = ANY(current_schemas(true))) "
            "AND c.relkind IN ('r', 'p') AND c.relname = ANY(:tables) LIMIT 1"),
            {"schema": schema, "tables": list(vschema.TABLES)}).fetchall()
        if rows:
            raise VersionMigrationUnsupportedError("the store has version tables; this tool does not copy them")


# ---------------------------------------------------------------------------
# 설치와 해제
# ---------------------------------------------------------------------------


# #848: 적재 기록은 판본 행이 아니다. 필수 객체, digest, 이동, fork 대상에서 뺀다.
LOADER_TABLE = "version_loader_builds"
LOADER_DDL = (f"CREATE TABLE {LOADER_TABLE} (pack_id TEXT PRIMARY KEY, build_id TEXT NOT NULL, "
              "built_at_us BIGINT NOT NULL, built_at TEXT NOT NULL)")


def loader_state(conn: Any, schema: str) -> str:
    """기존 설치에 없는 적재 기록 표와 이름만 같은 다른 객체를 구분한다."""
    # 행 보안으로 보이지 않는 기록이나 다른 객체를 빈 표로 오해해 삭제하지 않는다.
    obj = _rows(conn, "SELECT c.oid, c.relkind, c.relrowsecurity OR c.relforcerowsecurity OR c.relhasrules "
                      "OR c.relpersistence <> 'p' OR c.relispartition "
                      "OR EXISTS (SELECT 1 FROM pg_policy WHERE polrelid=c.oid) "
                      "OR EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid=c.oid AND NOT tgisinternal) "
                      "OR EXISTS (SELECT 1 FROM pg_index WHERE indrelid=c.oid AND NOT indisprimary) "
                      "OR EXISTS (SELECT 1 FROM pg_inherits WHERE inhrelid=c.oid OR inhparent=c.oid) "
                      "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                      "WHERE n.nspname=:s AND c.relname=:t", s=schema, t=LOADER_TABLE)
    if not obj:
        return VersionSchemaState.ABSENT
    oid, kind, unexpected = obj[0]
    if unexpected:
        return VersionSchemaState.PARTIAL
    cols = _rows(conn, "SELECT attname, format_type(atttypid, atttypmod), attnotnull, "
                       "atthasdef OR attidentity <> '' OR attgenerated <> '' "
                       "FROM pg_attribute WHERE attrelid=:oid AND attnum>0 AND NOT attisdropped ORDER BY attnum",
                 oid=oid)
    keys = _rows(conn, "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid=:oid AND contype<>'n'",
                 oid=oid)
    expected = [(name, typ, True, False) for name, typ in (("pack_id", "text"), ("build_id", "text"),
                                                           ("built_at_us", "bigint"), ("built_at", "text"))]
    if kind == 'r' and cols == expected and keys == [('PRIMARY KEY (pack_id)',)]:
        return VersionSchemaState.INSTALLED
    return VersionSchemaState.PARTIAL


def install(conn: Any, schema: str, vector_table: str | None) -> bool:
    """판본 객체를 만든다(내부 함수). 호출자가 쓰기 트랜잭션을 열고 잠금과 점검을 한다.

    순서는 ``packs`` 열, 표, 색인, ``record_tx`` 순번 0 행, ``record_clock`` 행, 트리거 함수, 트리거다.
    ``rtx_ins`` 트리거가 먼저 있으면 순번 0 행을 넣지 못하기 때문이다. 설치된 스키마에서는 빠진 벡터 표
    트리거와 적재 기록 표만 더한다. 하나라도 추가하면 참을 돌려준다.
    """
    from sqlalchemy import text

    bind_path(conn, schema)
    state = schema_state(conn, schema)
    if state == VersionSchemaState.PARTIAL:
        raise RuntimeError("version schema is partially installed")
    if state == VersionSchemaState.ABSENT:
        for ddl in packs_ddl():
            conn.execute(text(ddl))
        for ddl in TABLE_DDL:
            conn.execute(text(ddl))
        for ddl in index_ddl(schema):
            conn.execute(text(ddl))
        conn.execute(text("INSERT INTO record_tx (seq, recorded_us, recorded_by, channel) "
                          "VALUES (0, :us, NULL, NULL)"), {"us": vschema.MIN_US})
        conn.execute(text("INSERT INTO record_clock (id, epoch, last_seq, last_recorded_us) "
                          "VALUES (1, :e, 0, :us)"), {"e": secrets.token_hex(16), "us": vschema.MIN_US})
        for ddl in function_ddl(schema):
            conn.execute(text(ddl))
        for spec in triggers():
            conn.execute(text(spec.ddl()))
    loader = loader_state(conn, schema)
    if loader == VersionSchemaState.PARTIAL:
        raise RuntimeError("unexpected loader build table")
    added = loader == VersionSchemaState.ABSENT
    if added:
        conn.execute(text(LOADER_DDL))
    if vector_table is not None:
        added = protect_vector_table(conn, schema, vector_table) or added
    return added


def protect_vector_table(conn: Any, schema: str, table: str) -> bool:
    """벡터 컬렉션 표에 보호 트리거를 건다. 이미 기대대로 있으면 바꾸지 않고 거짓을 돌려준다."""
    from sqlalchemy import text

    got = trigger_catalog(conn, schema, [table])
    specs = vector_triggers(table)
    if all(trigger_matches(s, got.get((s.table, s.name)), schema) for s in specs):
        return False
    if any(n.startswith(VTRG_PREFIX) for _, n in got):
        raise RuntimeError("vector table has unexpected version triggers")
    for spec in specs:
        conn.execute(text(spec.ddl()))
    return True


def uninstall(conn: Any, schema: str) -> None:
    """판본 트리거, 함수, 표, 삭제 표식 표를 지운다. 시퀀스와 ``packs`` 열은 남긴다(#811 6.4절).

    호출자가 판본 행과 기록 이력의 부재를 확인한다.
    """
    from sqlalchemy import text

    bind_path(conn, schema)
    for table, name in sorted(trigger_catalog(conn, schema)):
        if name.startswith((TRG_PREFIX, VTRG_PREFIX)):
            conn.execute(text(f"DROP TRIGGER {quoted(name)} ON {quoted(table)}"))
    for name in sorted(functions()):
        conn.execute(text(f"DROP FUNCTION IF EXISTS {name}()"))
    if loader_state(conn, schema) == VersionSchemaState.INSTALLED:
        conn.execute(text(f"DROP TABLE {quoted(schema)}.{LOADER_TABLE}"))
    for table in reversed(TABLES):
        conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
