"""단일 SQLite 판본 스키마(#807 모델 6절, 8.1절, #808 계약 9.3절, 16절).

판본 객체(표, 색인, 트리거)의 기대 목록은 이 모듈 하나다. 배치 대조
(``_single_file._require_unshadowed_storage``, ``require_write_layout``)와 그래프 스키마 판정
(``local_graph_store._classify_schema``)이 같은 목록을 쓴다.

판본 표는 저장소를 열 때 만들지 않는다(#811 I-04). ``install``은 내부 함수다. 시험과 #811 V1의 설치
명령이 부른다. 판본 쓰기 켜짐은 ``record_clock`` 행의 존재다(I-05).
"""

from __future__ import annotations

import re
import secrets
import sqlite3
from functools import lru_cache

from opencrab.versions.read_sql import SQLITE_READ_INDEX_DDL

# 개정본 노드 id의 접두사. 기존 열거 읽기는 이 접두사로 개정본 노드와 그 엣지를 뺀다(#809 Q-09, 10.1절).
CONTENT_PREFIX = "vrev:"
RESERVED_PREFIXES = ("ver:", CONTENT_PREFIX, "evt:")
# 팩 구성 세대(#809 계약 9.2절). 배치 대조(``require_write_layout``)가 이 열을 받는다.
MEMBER_GEN_COLUMN = "member_gen INTEGER NOT NULL DEFAULT 0"
MEMBER_GEN_DDL = f"ALTER TABLE packs ADD COLUMN {MEMBER_GEN_COLUMN}"
MIN_US = -(2 ** 63)


def is_content_id(value: object) -> bool:
    """개정본 노드 id이면 참이다(#808 계약 W-07의 예약 접두사)."""
    return isinstance(value, str) and value.startswith(CONTENT_PREFIX)


def content_sql(col: str, *, negate: bool = False) -> str:
    """``col``이 개정본 노드 id라는 SQL 조건. ``negate``면 아니라는 조건이다(#809 10.1절).

    SQLite와 PostgreSQL에서 같은 바이트 비교다. ``LIKE``는 쓰지 않는다. SQLite의 ``LIKE``는 ASCII
    대소문자를 무시하기 때문이다. ``col``은 NOT NULL 열이어야 한다.
    """
    op = "<>" if negate else "="
    return f"substr({col}, 1, {len(CONTENT_PREFIX)}) {op} '{CONTENT_PREFIX}'"


def not_content_sql(col: str) -> str:
    """``col``이 개정본 노드 id가 아니라는 SQL 조건. 기존 열거 읽기의 제외 조건이다(#809 10.1절)."""
    return content_sql(col, negate=True)

# FK 삭제 순서(#807 모델 10.3절)와 같은 표 순서다.
DELETE_ORDER = (
    "state_evidence", "version_states", "content_sources", "content_revisions", "versions",
    "result_units", "logical_targets",
)
TABLES = ("record_tx", "record_clock", "logical_targets", "result_units", "versions",
          "content_revisions", "content_sources", "version_states", "state_evidence")

# by-pack 판본 입력 적재기의 팩별 빌드 기록(#808 계약 8.3절, #848). 판본 데이터가 아니므로 ``TABLES``와
# ``schema_state``의 기대 객체에 넣지 않는다. 그래서 이 표가 없는 기존 설치본도 ``installed``다. 설치 함수가
# 새 설치와 기존 설치 모두에서 없으면 만든다(``packs.member_gen``과 같은 방식). 적재기만 이 표를 요구한다.
LOADER_TABLE = "version_loader_builds"
LOADER_TABLE_DDL = (
    "CREATE TABLE version_loader_builds (pack_id TEXT PRIMARY KEY, build_id TEXT NOT NULL, "
    "built_at_us INTEGER NOT NULL, built_at TEXT NOT NULL)"
)

_RTX = "REFERENCES record_tx(seq) DEFERRABLE INITIALLY DEFERRED"
_KINDS = "('value', 'uncertain', 'unknown', 'unbounded')"


def _boundary_checks(side: str) -> str:
    k, us, hi = f"{side}_kind", f"{side}_us", f"{side}_hi_us"
    return (
        f"CHECK ({k} IS NOT NULL OR ({us} IS NULL AND {hi} IS NULL)), "
        f"CHECK ({k} IS NULL OR {k} <> 'value' OR ({us} IS NOT NULL AND {hi} IS NULL)), "
        f"CHECK ({k} IS NULL OR {k} <> 'uncertain' OR ({us} IS NOT NULL AND {hi} IS NOT NULL AND {hi} > {us})), "
        f"CHECK ({k} IS NULL OR {k} NOT IN ('unknown', 'unbounded') OR ({us} IS NULL AND {hi} IS NULL)), "
    )


TABLE_DDL = (
    "CREATE TABLE record_tx (seq INTEGER PRIMARY KEY, recorded_us INTEGER NOT NULL UNIQUE, "
    "recorded_by TEXT, channel TEXT CHECK (channel IS NULL OR channel IN ('mcp', 'rest', 'cli', 'loader')))",
    "CREATE TABLE record_clock (id INTEGER PRIMARY KEY CHECK (id = 1), epoch TEXT NOT NULL, "
    f"last_seq INTEGER NOT NULL {_RTX}, last_recorded_us INTEGER NOT NULL)",
    "CREATE TABLE logical_targets (logical_id TEXT PRIMARY KEY REFERENCES graph_nodes(node_id), "
    "pack_id TEXT NOT NULL, axis_kind TEXT NOT NULL CHECK (axis_kind IN ('valid', 'event')), "
    f"first_recorded_seq INTEGER NOT NULL {_RTX}, forked_from_id TEXT, UNIQUE (logical_id, pack_id))",
    "CREATE TABLE result_units (logical_id TEXT NOT NULL REFERENCES logical_targets(logical_id), "
    "jurisdiction TEXT NOT NULL, time_zone TEXT, PRIMARY KEY (logical_id, jurisdiction))",
    "CREATE TABLE versions (version_id TEXT PRIMARY KEY, logical_id TEXT NOT NULL, pack_id TEXT NOT NULL, "
    "jurisdiction TEXT NOT NULL, source_key TEXT NOT NULL, parallel_key TEXT NOT NULL, "
    f"version_key TEXT NOT NULL, first_recorded_seq INTEGER NOT NULL {_RTX}, "
    "FOREIGN KEY (logical_id, pack_id) REFERENCES logical_targets(logical_id, pack_id) ON UPDATE CASCADE, "
    "FOREIGN KEY (logical_id, jurisdiction) REFERENCES result_units(logical_id, jurisdiction), "
    "UNIQUE (logical_id, jurisdiction, source_key, parallel_key, version_key))",
    "CREATE TABLE content_revisions (content_id TEXT PRIMARY KEY REFERENCES graph_nodes(node_id), "
    "version_id TEXT NOT NULL REFERENCES versions(version_id), content_digest TEXT NOT NULL, "
    f"body_digest TEXT NOT NULL, first_recorded_seq INTEGER NOT NULL {_RTX}, "
    "UNIQUE (version_id, content_digest), UNIQUE (content_id, version_id))",
    "CREATE TABLE content_sources (content_id TEXT NOT NULL REFERENCES content_revisions(content_id), "
    "ordinal INTEGER NOT NULL CHECK (ordinal >= 0), role TEXT NOT NULL CHECK (role IN ('body', 'chunk')), "
    "source_id TEXT NOT NULL UNIQUE REFERENCES doc_sources(source_id), text_digest TEXT NOT NULL, "
    "PRIMARY KEY (content_id, ordinal), CHECK ((role = 'body') = (ordinal = 0)))",
    "CREATE TABLE version_states ("
    "version_id TEXT NOT NULL REFERENCES versions(version_id), "
    f"recorded_from_seq INTEGER NOT NULL {_RTX}, recorded_to_seq INTEGER {_RTX}, "
    "content_id TEXT NOT NULL, state_digest TEXT NOT NULL, "
    "never_effective INTEGER NOT NULL DEFAULT 0 CHECK (never_effective IN (0, 1)), "
    f"valid_from_kind TEXT CHECK (valid_from_kind IN {_KINDS}), valid_from_us INTEGER, "
    "valid_from_hi_us INTEGER, valid_from_precision TEXT, valid_from_original TEXT, "
    f"valid_to_kind TEXT CHECK (valid_to_kind IN {_KINDS}), valid_to_us INTEGER, "
    "valid_to_hi_us INTEGER, valid_to_precision TEXT, valid_to_original TEXT, "
    "end_kind TEXT CHECK (end_kind IN ('repealed', 'expired', 'invalidated', 'never_effective')), "
    "basis_kind TEXT CHECK (basis_kind IN ('article_explicit', 'law_default_checked', 'law_default_unchecked')), "
    "event_kind TEXT CHECK (event_kind IN ('value', 'unknown')), "
    "event_us INTEGER, event_end_us INTEGER, event_precision TEXT, event_original TEXT, "
    "predecessor_version_id TEXT REFERENCES versions(version_id), "
    "core_from_us INTEGER, core_to_us INTEGER, attrs TEXT NOT NULL DEFAULT '{}', "
    "PRIMARY KEY (version_id, recorded_from_seq), "
    "FOREIGN KEY (content_id, version_id) REFERENCES content_revisions(content_id, version_id), "
    "CHECK (recorded_to_seq IS NULL OR recorded_to_seq > recorded_from_seq), "
    "CHECK (never_effective = 0 OR (valid_from_kind IS NULL AND valid_to_kind IS NULL "
    "AND end_kind IS NOT NULL AND end_kind = 'never_effective' AND core_from_us IS NULL)), "
    "CHECK (end_kind IS NULL OR end_kind <> 'never_effective' OR never_effective = 1), "
    "CHECK ((core_from_us IS NULL) = (core_to_us IS NULL)), "
    "CHECK (core_from_us IS NULL OR core_from_us < core_to_us), "
    + _boundary_checks("valid_from") + _boundary_checks("valid_to")
    + "CHECK (event_kind IS NOT NULL OR (event_us IS NULL AND event_end_us IS NULL)), "
    "CHECK (event_kind IS NULL OR event_kind <> 'value' OR (event_us IS NOT NULL "
    "AND event_end_us IS NOT NULL AND event_end_us > event_us)), "
    "CHECK (event_kind IS NULL OR event_kind <> 'unknown' OR (event_us IS NULL AND event_end_us IS NULL)), "
    "CHECK (valid_from_kind IS NULL OR valid_to_kind IS NULL OR valid_from_kind <> 'value' "
    "OR valid_to_kind <> 'value' OR valid_from_us < valid_to_us))",
    "CREATE TABLE state_evidence (version_id TEXT NOT NULL, recorded_from_seq INTEGER NOT NULL, "
    "purpose TEXT NOT NULL CHECK (purpose IN ('valid_from', 'valid_to', 'end', 'basis', 'condition', 'event')), "
    "ordinal INTEGER NOT NULL CHECK (ordinal >= 0), "
    "source_id TEXT NOT NULL REFERENCES content_sources(source_id), offset_bytes INTEGER, length_bytes INTEGER, "
    "PRIMARY KEY (version_id, recorded_from_seq, purpose, ordinal), "
    "FOREIGN KEY (version_id, recorded_from_seq) REFERENCES version_states(version_id, recorded_from_seq))",
)

# 두 방언 공통 판본 색인. 방언별 읽기 색인은 ``read_sql``에 있다.
COMMON_INDEX_DDL = (
    "CREATE UNIQUE INDEX uq_version_states_current ON version_states(version_id) WHERE recorded_to_seq IS NULL",
    "CREATE INDEX idx_version_states_content ON version_states(content_id)",
    "CREATE INDEX idx_versions_pack ON versions(pack_id)",
    "CREATE INDEX idx_state_evidence_source ON state_evidence(source_id)",
    "CREATE INDEX idx_logical_targets_pack ON logical_targets(pack_id)",
    "CREATE INDEX idx_logical_targets_forked ON logical_targets(pack_id, forked_from_id) "
    "WHERE forked_from_id IS NOT NULL",
)
INDEX_DDL = COMMON_INDEX_DDL + SQLITE_READ_INDEX_DDL  # 판본 읽기 색인(#809 계약 12절)

# 판본 쓰기 트랜잭션만 연다. 시계 행을 올렸고 record_tx 행을 아직 넣지 않은 상태다(W-07, W-08).
MARKER_OPEN = (
    "(COALESCE((SELECT last_seq FROM record_clock WHERE id = 1), 0) > "
    "COALESCE((SELECT MAX(seq) FROM record_tx), 0))"
)
_LAST_SEQ = "(SELECT last_seq FROM record_clock WHERE id = 1)"


def _reserved(col: str) -> str:
    return "(" + " OR ".join(f"substr({col}, 1, {len(p)}) = '{p}'" for p in RESERVED_PREFIXES) + ")"


def reserved_sql(col: str) -> str:
    """``col``이 예약 접두사로 시작한다는 SQL 조건. 예약 id 트리거와 설치 점검이 같은 조건을 쓴다(#811 6.1절)."""
    return _reserved(col)


def _is_content(ref: str) -> str:
    return f"EXISTS (SELECT 1 FROM content_revisions WHERE content_id = {ref})"


def _is_target(ref: str) -> str:
    return f"EXISTS (SELECT 1 FROM logical_targets WHERE logical_id = {ref})"


def _is_source(ref: str) -> str:
    return f"EXISTS (SELECT 1 FROM content_sources WHERE source_id = {ref})"


def _version_pack(ref: str) -> str:
    return f"(SELECT pack_id FROM versions WHERE version_id = {ref})"


def _source_pack(ref: str) -> str:
    return ("(SELECT v.pack_id FROM content_sources cs JOIN content_revisions r ON r.content_id = cs.content_id "
            f"JOIN versions v ON v.version_id = r.version_id WHERE cs.source_id = {ref})")


def _node_pack(ref: str) -> str:
    return ("COALESCE((SELECT v.pack_id FROM content_revisions r JOIN versions v ON v.version_id = r.version_id "
            f"WHERE r.content_id = {ref}), (SELECT t.pack_id FROM logical_targets t WHERE t.logical_id = {ref}))")


class RuleDialect:
    """규칙 조건의 방언 차이(#807 모델 8.1절). 판정 조건은 두 방언이 같다."""

    name = "sqlite"
    # NULL을 값으로 다루는 다름 비교.
    distinct = "IS NOT"

    def pack(self, c: str) -> str:
        return f"json_extract({c}, '$.pack_id')"

    def nopack(self, c: str) -> str:
        return f"json_remove({c}, '$.pack_id')"

    def jtext(self, c: str) -> str:
        """JSON 열의 바이트 비교 형태. SQLite는 TEXT 열 그대로다."""
        return c

    def deleting(self, pack_expr: str) -> str:
        """같은 팩의 진행 중 삭제 작업(#808 계약 11.1절)."""
        return (f"EXISTS (SELECT 1 FROM pack_delete_operations o WHERE o.pack_id = {pack_expr} "
                "AND o.state = 'pending')")


SQLITE_RULES = RuleDialect()


_IMM, _HIST = "version_content_immutable", "version_history_immutable"
_OWN, _ENDP, _RES = "version_owner_mismatch", "version_edge_endpoint_mismatch", "reserved_id"


def _rules(dialect: RuleDialect = SQLITE_RULES) -> list[tuple[str, str, str, str, str]]:
    """(이름, 표, 사건, 조건, 오류). #807 모델 8.1절 표와 #808 계약 9.3절의 예약 id 규칙이다."""
    d = dialect.distinct
    _pack, _nopack, _deleting = dialect.pack, dialect.nopack, dialect.deleting
    return [
        # 예약 id(W-07). INSERT ... ON CONFLICT DO UPDATE도 BEFORE INSERT를 먼저 거친다.
        ("node_reserved", "graph_nodes", "INSERT", f"{_reserved('NEW.node_id')} AND NOT {MARKER_OPEN}", _RES),
        ("edge_reserved", "graph_edges", "INSERT", f"{_reserved('NEW.from_id')} AND NOT {MARKER_OPEN}", _RES),
        ("src_reserved", "doc_sources", "INSERT", f"{_reserved('NEW.source_id')} AND NOT {MARKER_OPEN}", _RES),
        ("docnode_reserved", "doc_nodes", "INSERT", f"{_reserved('NEW.node_id')} AND NOT {MARKER_OPEN}", _RES),
        # 원문.
        ("src_upd", "doc_sources", "UPDATE",
         f"{_is_source('OLD.source_id')} AND (NEW.source_id {d} OLD.source_id OR NEW.text {d} OLD.text "
         f"OR {_nopack('NEW.metadata')} {d} {_nopack('OLD.metadata')})", _IMM),
        ("src_own", "doc_sources", "UPDATE",
         f"{_is_source('OLD.source_id')} AND {_pack('NEW.metadata')} {d} {_source_pack('OLD.source_id')}", _OWN),
        ("src_del", "doc_sources", "DELETE", _is_source("OLD.source_id"), _IMM),
        ("integ_upd", "doc_source_integrity", "UPDATE", _is_source("OLD.source_id"), _IMM),
        ("integ_del", "doc_source_integrity", "DELETE", _is_source("OLD.source_id"), _IMM),
        # 그래프 노드.
        ("node_upd", "graph_nodes", "UPDATE",
         f"{_is_content('OLD.node_id')} AND (NEW.node_id {d} OLD.node_id OR NEW.node_type {d} OLD.node_type "
         f"OR NEW.space_id {d} OLD.space_id OR {_nopack('NEW.properties')} {d} {_nopack('OLD.properties')})", _IMM),
        ("node_own", "graph_nodes", "UPDATE",
         f"{_node_pack('OLD.node_id')} IS NOT NULL AND {_pack('NEW.properties')} {d} {_node_pack('OLD.node_id')}",
         _OWN),
        ("node_del", "graph_nodes", "DELETE", _is_content("OLD.node_id"), _IMM),
        ("node_target_del", "graph_nodes", "DELETE", _is_target("OLD.node_id"), _OWN),
        # 그래프 엣지. 끝점 노드 삭제와 유형 변경의 연쇄도 여기에 걸린다.
        ("edge_ins", "graph_edges", "INSERT", _is_content("NEW.from_id"), _IMM),
        ("edge_upd", "graph_edges", "UPDATE",
         f"({_is_content('OLD.from_id')} OR {_is_content('NEW.from_id')}) AND (NEW.from_id {d} OLD.from_id "
         f"OR NEW.relation {d} OLD.relation OR NEW.to_id {d} OLD.to_id OR NEW.from_type {d} OLD.from_type "
         f"OR NEW.to_type {d} OLD.to_type OR {_nopack('NEW.properties')} {d} {_nopack('OLD.properties')})", _IMM),
        ("edge_own", "graph_edges", "UPDATE",
         f"{_is_content('OLD.from_id')} AND {_pack('NEW.properties')} {d} {_node_pack('OLD.from_id')}", _OWN),
        ("edge_del", "graph_edges", "DELETE", _is_content("OLD.from_id"), _IMM),
        # 노드 문서.
        ("docnode_upd", "doc_nodes", "UPDATE",
         f"{_is_content('OLD.node_id')} AND (NEW.space {d} OLD.space OR NEW.node_id {d} OLD.node_id "
         f"OR NEW.node_type {d} OLD.node_type OR {_nopack('NEW.properties')} {d} {_nopack('OLD.properties')})",
         _IMM),
        ("docnode_own", "doc_nodes", "UPDATE",
         f"{_node_pack('OLD.node_id')} IS NOT NULL AND {_pack('NEW.properties')} {d} {_node_pack('OLD.node_id')}",
         _OWN),
        ("docnode_del", "doc_nodes", "DELETE", _is_content("OLD.node_id"), _IMM),
        # 등록 트리거.
        ("rev_own", "content_revisions", "INSERT",
         f"(SELECT {_pack('n.properties')} FROM graph_nodes n WHERE n.node_id = NEW.content_id) "
         f"{d} {_version_pack('NEW.version_id')}", _OWN),
        ("rev_endpoint", "content_revisions", "INSERT",
         "EXISTS (SELECT 1 FROM graph_edges e LEFT JOIN graph_nodes n ON n.node_id = e.to_id "
         "WHERE e.from_id = NEW.content_id AND (n.node_id IS NULL "
         f"OR {_pack('n.properties')} {d} {_version_pack('NEW.version_id')} "
         f"OR {_pack('e.properties')} {d} {_version_pack('NEW.version_id')}))", _ENDP),
        ("rev_seq", "content_revisions", "INSERT",
         f"NEW.first_recorded_seq {d} {_LAST_SEQ} OR NOT {MARKER_OPEN}", _HIST),
        ("target_own", "logical_targets", "INSERT",
         "NOT EXISTS (SELECT 1 FROM graph_nodes n WHERE n.node_id = NEW.logical_id "
         f"AND {_pack('n.properties')} = NEW.pack_id)", _OWN),
        ("target_seq", "logical_targets", "INSERT",
         f"NEW.first_recorded_seq {d} {_LAST_SEQ} OR NOT {MARKER_OPEN}", _HIST),
        ("version_seq", "versions", "INSERT", f"NEW.first_recorded_seq {d} {_LAST_SEQ} OR NOT {MARKER_OPEN}", _HIST),
        ("unit_ins", "result_units", "INSERT", f"NOT {MARKER_OPEN}", _HIST),
        ("evidence_own", "state_evidence", "INSERT",
         f"{_source_pack('NEW.source_id')} {d} {_version_pack('NEW.version_id')}", _OWN),
        # 앞 트랜잭션의 개정본과 상태에 행을 더하지 못한다(#807 3회차 N4).
        ("src_seq", "content_sources", "INSERT",
         f"(SELECT first_recorded_seq FROM content_revisions WHERE content_id = NEW.content_id) {d} {_LAST_SEQ} "
         f"OR NOT {MARKER_OPEN}", _IMM),
        ("evidence_seq", "state_evidence", "INSERT", f"NEW.recorded_from_seq {d} {_LAST_SEQ} OR NOT {MARKER_OPEN}",
         _HIST),
        ("state_ins", "version_states", "INSERT", f"NEW.recorded_from_seq {d} {_LAST_SEQ} OR NOT {MARKER_OPEN}",
         _HIST),
        ("state_upd", "version_states", "UPDATE",
         f"OLD.recorded_to_seq IS NOT NULL OR NEW.recorded_to_seq {d} {_LAST_SEQ} OR NOT {MARKER_OPEN} "
         f"OR NEW.version_id {d} OLD.version_id OR NEW.recorded_from_seq {d} OLD.recorded_from_seq "
         f"OR NEW.content_id {d} OLD.content_id OR NEW.state_digest {d} OLD.state_digest "
         f"OR NEW.never_effective {d} OLD.never_effective "
         f"OR NEW.valid_from_kind {d} OLD.valid_from_kind OR NEW.valid_from_us {d} OLD.valid_from_us "
         f"OR NEW.valid_from_hi_us {d} OLD.valid_from_hi_us OR NEW.valid_from_precision {d} OLD.valid_from_precision "
         f"OR NEW.valid_from_original {d} OLD.valid_from_original OR NEW.valid_to_kind {d} OLD.valid_to_kind "
         f"OR NEW.valid_to_us {d} OLD.valid_to_us OR NEW.valid_to_hi_us {d} OLD.valid_to_hi_us "
         f"OR NEW.valid_to_precision {d} OLD.valid_to_precision OR NEW.valid_to_original {d} OLD.valid_to_original "
         f"OR NEW.end_kind {d} OLD.end_kind OR NEW.basis_kind {d} OLD.basis_kind "
         f"OR NEW.event_kind {d} OLD.event_kind OR NEW.event_us {d} OLD.event_us "
         f"OR NEW.event_end_us {d} OLD.event_end_us OR NEW.event_precision {d} OLD.event_precision "
         f"OR NEW.event_original {d} OLD.event_original "
         f"OR NEW.predecessor_version_id {d} OLD.predecessor_version_id "
         f"OR NEW.core_from_us {d} OLD.core_from_us OR NEW.core_to_us {d} OLD.core_to_us "
         f"OR {dialect.jtext('NEW.attrs')} {d} {dialect.jtext('OLD.attrs')}", _HIST),
        # 판본 표의 변경과 삭제. 삭제는 같은 팩의 진행 중 삭제 작업만 받는다.
        ("target_upd", "logical_targets", "UPDATE",
         f"NEW.logical_id {d} OLD.logical_id OR NEW.axis_kind {d} OLD.axis_kind "
         f"OR NEW.first_recorded_seq {d} OLD.first_recorded_seq OR NEW.forked_from_id {d} OLD.forked_from_id",
         _HIST),
        ("target_del", "logical_targets", "DELETE", f"NOT {_deleting('OLD.pack_id')}", _HIST),
        ("unit_upd", "result_units", "UPDATE", "1 = 1", _HIST),
        ("unit_del", "result_units", "DELETE",
         f"NOT {_deleting('(SELECT pack_id FROM logical_targets WHERE logical_id = OLD.logical_id)')}", _HIST),
        ("version_upd", "versions", "UPDATE",
         f"NEW.version_id {d} OLD.version_id OR NEW.logical_id {d} OLD.logical_id "
         f"OR NEW.jurisdiction {d} OLD.jurisdiction OR NEW.source_key {d} OLD.source_key "
         f"OR NEW.parallel_key {d} OLD.parallel_key OR NEW.version_key {d} OLD.version_key "
         f"OR NEW.first_recorded_seq {d} OLD.first_recorded_seq", _HIST),
        ("version_del", "versions", "DELETE", f"NOT {_deleting('OLD.pack_id')}", _HIST),
        ("rev_upd", "content_revisions", "UPDATE", "1 = 1", _HIST),
        ("rev_del", "content_revisions", "DELETE", f"NOT {_deleting(_version_pack('OLD.version_id'))}", _HIST),
        ("src_map_upd", "content_sources", "UPDATE", "1 = 1", _HIST),
        ("src_map_del", "content_sources", "DELETE",
         f"NOT {_deleting(_version_pack('(SELECT version_id FROM content_revisions WHERE content_id = OLD.content_id)'))}",
         _HIST),
        ("state_del", "version_states", "DELETE", f"NOT {_deleting(_version_pack('OLD.version_id'))}", _HIST),
        ("evidence_upd", "state_evidence", "UPDATE", "1 = 1", _HIST),
        ("evidence_del", "state_evidence", "DELETE", f"NOT {_deleting(_version_pack('OLD.version_id'))}", _HIST),
        ("rtx_ins", "record_tx", "INSERT",
         f"NEW.seq {d} {_LAST_SEQ} OR NOT {MARKER_OPEN} "
         "OR NEW.recorded_us <= (SELECT MAX(recorded_us) FROM record_tx)", _HIST),
        ("rtx_upd", "record_tx", "UPDATE", "1 = 1", _HIST),
        ("rtx_del", "record_tx", "DELETE", "1 = 1", _HIST),
        ("clock_upd", "record_clock", "UPDATE",
         f"NEW.id {d} OLD.id OR NEW.last_seq < OLD.last_seq OR NEW.last_recorded_us < OLD.last_recorded_us",
         _HIST),
        ("clock_del", "record_clock", "DELETE", "1 = 1", _HIST),
    ]


def trigger_ddl() -> tuple[str, ...]:
    return tuple(
        f"CREATE TRIGGER ver_trg_{name} BEFORE {event} ON {table} WHEN {cond} "
        f"BEGIN SELECT RAISE(ABORT, '{err}'); END"
        for name, table, event, cond, err in _rules()
    )


def _object_name(ddl: str) -> str:
    words = ddl.split()
    if words[1] == "UNIQUE":
        return words[3]
    return words[2]


def is_allowed_cascade(table: str, rows: list[tuple]) -> bool:
    """CASCADE 허용 목록의 외래 키 하나인가(#808 계약 11.2절).

    ``rows``는 ``PRAGMA foreign_key_list``의 같은 id 행들이다. 자식 ``versions``, 열 ``(logical_id,
    pack_id)``, 부모 ``logical_targets(logical_id, pack_id)``, ``ON UPDATE CASCADE``, ``ON DELETE NO ACTION``이
    모두 같을 때만 참이다.
    """
    if table.lower() != "versions":
        return False
    cols = sorted((int(r[1]), str(r[3]).lower(), str(r[4]).lower() if r[4] is not None else None) for r in rows)
    return (
        cols == [(0, "logical_id", "logical_id"), (1, "pack_id", "pack_id")]
        and all(str(r[2]).lower() == "logical_targets" for r in rows)
        and all(str(r[5]).upper() == "CASCADE" and str(r[6]).upper() == "NO ACTION" for r in rows)
    )


@lru_cache(maxsize=1)
def _expected_cached() -> dict[str, tuple[str, str, tuple[str, ...]]]:
    out: dict[str, tuple[str, str, tuple[str, ...]]] = {}
    for name, (kind, ddl) in _expected_raw().items():
        out[name] = (kind, ddl, _tokens(ddl))
    return out


def expected_objects() -> dict[str, tuple[str, str]]:
    """판본 객체 전체의 기대 목록. 이름 -> (종류, DDL)."""
    return {name: (kind, ddl) for name, (kind, ddl, _tok) in _expected_cached().items()}


def _expected_raw() -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    for ddl in TABLE_DDL:
        out[_object_name(ddl)] = ("table", ddl)
    for ddl in INDEX_DDL:
        out[_object_name(ddl)] = ("index", ddl)
    for ddl in trigger_ddl():
        out[_object_name(ddl)] = ("trigger", ddl)
    return out


def expected_triggers() -> dict[str, str]:
    return {name: ddl for name, (kind, ddl) in expected_objects().items() if kind == "trigger"}


@lru_cache(maxsize=256)
def _tokens(sql: str) -> tuple[str, ...]:
    """DDL 문장의 비교 토큰. 같은 문자열의 결과를 기억한다.

    ``schema_state``는 판본 읽기(#840)와 ``ontology_get_node``의 판본 필드(#841)마다 불린다.
    저장된 DDL 문장은 거의 바뀌지 않으므로 토큰화를 매번 다시 하지 않는다. 비교 자체는 매번 한다.
    """
    from opencrab.stores._single_file import _schema_tokens

    return _schema_tokens(sql)


def matches_expected_trigger(name: str, sql: str | None) -> bool:
    expected = _expected_cached().get(name.lower())
    return expected is not None and expected[0] == "trigger" and _tokens(sql or "") == expected[2]


class VersionSchemaState:
    ABSENT = "absent"
    INSTALLED = "installed"
    PARTIAL = "partial"


def schema_state(conn: sqlite3.Connection) -> str:
    """판본 객체가 전부 있고 기대와 같으면 installed, 하나도 없으면 absent, 그 밖은 partial이다."""
    state = shape_state(conn)
    if state == VersionSchemaState.INSTALLED and not base_rows_present(conn):
        return VersionSchemaState.PARTIAL
    return state


def shape_state(conn: sqlite3.Connection) -> str:
    """``schema_state``에서 객체의 정의만 본 상태. 스키마 판 번호가 같으면 답도 같다(#1077)."""
    expected = _expected_cached()
    found = {
        str(name).lower(): (kind, sql)
        for kind, name, sql in conn.execute(
            "SELECT type, name, sql FROM main.sqlite_master WHERE type IN ('table', 'index', 'trigger', 'view')"
        )
        if str(name).lower() in expected or str(name).lower().startswith("ver_trg_")
    }
    if not found:
        return VersionSchemaState.ABSENT
    if set(found) != set(expected):
        return VersionSchemaState.PARTIAL
    for name, (kind, _ddl, tokens) in expected.items():
        got_kind, got_sql = found[name]
        if got_kind != kind or _tokens(got_sql or "") != tokens:
            return VersionSchemaState.PARTIAL
    return VersionSchemaState.INSTALLED


def base_rows_present(conn: sqlite3.Connection) -> bool:
    """판본 표에 늘 있어야 하는 행이 있는가. 이 행은 스키마 판 번호에 나타나지 않는다."""
    row = conn.execute("SELECT count(*) FROM main.record_clock").fetchone()
    if row is None or row[0] != 1:
        return False
    return conn.execute("SELECT 1 FROM main.record_tx WHERE seq = 0").fetchone() is not None


def is_installed(conn: sqlite3.Connection) -> bool:
    return schema_state(conn) == VersionSchemaState.INSTALLED


def tables_present(conn: sqlite3.Connection) -> bool:
    """판본 표가 하나라도 있는가. 이관 도구의 시작 거부가 쓴다(#808 계약 10.4절)."""
    names = {str(r[0]).lower() for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
    return bool(names & set(TABLES))


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def packs_columns(conn: sqlite3.Connection) -> set[str]:
    """``main.packs``의 열 이름. SQLite 식별자 규칙과 같이 ASCII 대문자만 소문자로 접는다(#866).

    ``PRAGMA table_xinfo``는 선언한 표기를 그대로 돌려준다. ``MEMBER_GEN``으로 선언한 열도 SQLite에서는
    ``member_gen``과 같은 열이다. ``table_info``는 생성 열을 빼므로 ``table_xinfo``를 쓴다.
    """
    return {str(r[1]).translate(_ASCII_LOWER) for r in conn.execute("PRAGMA main.table_xinfo(packs)")}


def has_member_gen(conn: sqlite3.Connection) -> bool:
    return "member_gen" in packs_columns(conn)


class LoaderTableState:
    ABSENT = "absent"
    OK = "ok"
    MISMATCH = "mismatch"


def loader_table_state(conn: sqlite3.Connection) -> str:
    """적재 기록 표의 상태. 없으면 absent, 정의가 기대와 같으면 ok, 다르면 mismatch다."""
    row = conn.execute(
        "SELECT type, sql FROM main.sqlite_master WHERE name = ? COLLATE NOCASE", (LOADER_TABLE,)).fetchone()
    if row is None:
        return LoaderTableState.ABSENT
    if row[0] != "table" or _tokens(row[1] or "") != _tokens(LOADER_TABLE_DDL):
        return LoaderTableState.MISMATCH
    return LoaderTableState.OK


def install(conn: sqlite3.Connection) -> None:
    """판본 객체를 만든다(내부 함수). 호출자가 쓰기 트랜잭션을 연다.

    예약 접두사 id 점검과 운영 잠금은 #811 V1의 설치 명령이 맡는다. ``packs.member_gen``이 없으면
    더한다(#809 계약 9.2절, #811 6.2절 4번). 판본 팩 이동이 원천과 대상 팩의 값을 올린다(#808 U3).
    적재 기록 표(``LOADER_TABLE``)가 없으면 만든다. 정의가 다른 표가 있으면 거부한다(#848).
    """
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError("version schema requires PRAGMA foreign_keys=ON")
    state = schema_state(conn)
    if state == VersionSchemaState.PARTIAL:
        raise RuntimeError("version schema is partially installed")
    loader = loader_table_state(conn)
    if loader == LoaderTableState.MISMATCH:
        raise RuntimeError("version_loader_builds differs from the expected definition")
    if not has_member_gen(conn):
        conn.execute(MEMBER_GEN_DDL)
    if loader == LoaderTableState.ABSENT:
        conn.execute(LOADER_TABLE_DDL)
    if state == VersionSchemaState.INSTALLED:
        return
    for ddl in TABLE_DDL:
        conn.execute(ddl)
    for ddl in INDEX_DDL:
        conn.execute(ddl)
    conn.execute("INSERT INTO record_tx (seq, recorded_us, recorded_by, channel) VALUES (0, ?, NULL, NULL)",
                 (MIN_US,))
    conn.execute("INSERT INTO record_clock (id, epoch, last_seq, last_recorded_us) VALUES (1, ?, 0, ?)",
                 (secrets.token_hex(16), MIN_US))
    for ddl in trigger_ddl():
        conn.execute(ddl)


_GRAPH_WORD = re.compile(r"\bgraph_(nodes|edges)\b")


def mentions_graph(sql: str) -> bool:
    return bool(_GRAPH_WORD.search(sql or ""))
