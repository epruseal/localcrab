"""판본 저장의 검증 질의(#807 모델 16.2절, #808 계약 13.1절).

결과는 항목별 위반 수다. 모두 0이어야 한다. 순번 구간은 이어짐을 요구하지 않는다(철회 뒤 복구의 빈 구간).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from opencrab.stores import _sql_dialect


class Dialect:
    """검증 질의의 방언 차이. 질의는 이름 있는 자리표시자(``:name``)로 쓴다."""

    name = "sqlite"
    sql = _sql_dialect.SQLITE
    prefix = "main."
    ne = "IS NOT"

    def pack(self, col: str, *, safe: bool = False) -> str:
        get = self.sql.json_get_safe if safe else self.sql.json_get
        return get(col, "pack_id")

    def rows(self, conn: Any, sql: str, params: dict[str, Any] | None = None) -> list[tuple]:
        return [tuple(r) for r in conn.execute(sql, params or {}).fetchall()]

    def has_table(self, conn: Any, name: str) -> bool:
        return conn.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() \
            is not None


class PgDialect(Dialect):
    """PostgreSQL. 호출자가 연결의 검색 경로를 저장소 스키마로 둔다(``pg_schema.bind_path``)."""

    name = "postgres"
    sql = _sql_dialect.POSTGRES
    prefix = ""
    ne = "IS DISTINCT FROM"

    def rows(self, conn: Any, sql: str, params: dict[str, Any] | None = None) -> list[tuple]:
        from sqlalchemy import text

        return [tuple(r) for r in conn.execute(text(sql), params or {}).fetchall()]

    def has_table(self, conn: Any, name: str) -> bool:
        return bool(self.rows(conn, "SELECT 1 FROM pg_class c WHERE c.oid = to_regclass(:n)", {"n": name}))


SQLITE = Dialect()
POSTGRES = PgDialect()


def pack_checks(conn: Any, vector_table: str | None, dialect: Dialect = SQLITE, *,
                targets: list[str] | None = None) -> dict[str, int]:
    """구성 행의 팩과 원문 벡터를 검사한다. SQLite 이동만 논리 대상 목록으로 범위를 좁힌다."""
    db = dialect.prefix
    pack = dialect.pack
    ne = dialect.ne
    params = {}
    target_scope = version_scope = doc_scope = ""
    ids = "(SELECT value FROM json_each(:ids))"
    if targets is not None:
        from opencrab.stores._sql_doc_base import node_spaces_cte

        params["ids"] = json.dumps(targets)
        target_scope = f"t.logical_id IN {ids} AND "
        version_scope = f"v.logical_id IN {ids} AND "
        doc_scope = f"AND d.space IN ({node_spaces_cte('main.doc_nodes')}SELECT s FROM spaces) "

    def count(sql: str) -> int:
        return int(dialect.rows(conn, sql, params)[0][0])

    revisions = f"FROM {db}versions v JOIN {db}content_revisions r ON {version_scope}r.version_id = v.version_id "
    sources = revisions + f"JOIN {db}content_sources cs ON cs.content_id = r.content_id "
    out = {}
    out["target_node_pack"] = count(
        f"SELECT count(*) FROM {db}logical_targets t LEFT JOIN {db}graph_nodes n ON n.node_id = t.logical_id "
        f"WHERE {target_scope}(n.node_id IS NULL OR {pack('n.properties')} {ne} t.pack_id)")
    out["target_doc_node_pack"] = count(
        f"SELECT count(*) FROM {db}logical_targets t JOIN {db}doc_nodes d ON d.node_id = t.logical_id {doc_scope}"
        f"WHERE {target_scope}{pack('d.properties', safe=True)} {ne} t.pack_id")
    out["version_target_pack"] = count(
        f"SELECT count(*) FROM {db}versions v JOIN {db}logical_targets t ON t.logical_id = v.logical_id "
        f"WHERE {version_scope}v.pack_id {ne} t.pack_id")
    out["content_node_pack"] = count(
        f"SELECT count(*) {revisions}LEFT JOIN {db}graph_nodes n ON n.node_id = r.content_id "
        f"WHERE n.node_id IS NULL OR {pack('n.properties')} {ne} v.pack_id")
    out["content_doc_node_pack"] = count(
        f"SELECT count(*) {revisions}LEFT JOIN {db}doc_nodes d ON d.node_id = r.content_id {doc_scope}"
        f"WHERE d.node_id IS NULL OR {pack('d.properties')} {ne} v.pack_id")
    out["content_source_pack"] = count(
        f"SELECT count(*) {sources}LEFT JOIN {db}doc_sources s ON s.source_id = cs.source_id "
        f"WHERE s.source_id IS NULL OR {pack('s.metadata')} {ne} v.pack_id")
    out["content_edge_pack"] = count(
        f"SELECT count(*) {revisions}JOIN {db}graph_edges e ON e.from_id = r.content_id "
        f"LEFT JOIN {db}graph_nodes n ON n.node_id = e.to_id "
        f"WHERE n.node_id IS NULL OR {pack('e.properties')} {ne} v.pack_id "
        f"OR {pack('n.properties')} {ne} v.pack_id")
    evidence = (
        f"SELECT count(*) FROM {db}state_evidence e JOIN {db}versions sv ON sv.version_id = e.version_id "
        f"JOIN {db}content_sources cs ON cs.source_id = e.source_id "
        f"JOIN {db}content_revisions r ON r.content_id = cs.content_id "
        f"JOIN {db}versions rv ON rv.version_id = r.version_id WHERE sv.pack_id {ne} rv.pack_id")
    if targets is None:
        out["evidence_pack"] = count(evidence)
    else:
        # 양쪽의 색인을 따로 쓴다. 두 쪽이 모두 선택 안에 있으면 상태 쪽에서만 센다.
        out["evidence_pack"] = count(evidence + f" AND sv.logical_id IN {ids}") + count(
            evidence + f" AND rv.logical_id IN {ids} AND sv.logical_id NOT IN {ids}")
    if vector_table is not None:
        table = vector_table.replace('"', '""')
        metadata_pack = pack("x.metadata", safe=True)
        missing, mismatched = dialect.rows(conn, (
            "SELECT count(CASE WHEN x.node_id IS NULL THEN 1 END), "
            "count(CASE WHEN x.node_id IS NOT NULL AND ("
            f"x.document {ne} s.text OR x.pack_id {ne} v.pack_id OR {metadata_pack} {ne} v.pack_id) THEN 1 END) "
            f"{sources}JOIN {db}doc_sources s ON s.source_id = cs.source_id "
            f'LEFT JOIN {db}"{table}" x ON x.node_id = cs.source_id'), params)[0]
        out["source_vector_missing"] = missing
        out["source_vector_mismatch"] = mismatched
    return out


def verify(conn: Any, vector_table: str | None = None, dialect: Dialect = SQLITE) -> dict[str, int]:
    """위반 수를 낸다. 판본 표가 없으면 빈 결과다."""
    if not dialect.has_table(conn, "content_sources"):
        return {}

    def _count(_conn: Any, sql: str, params: dict[str, Any] | None = None) -> int:
        # 질의는 SQLite의 NULL 안전 비교 ``IS NOT``으로 쓴다. 방언의 같은 연산자로 바꾸고 ``IS NOT NULL``은 둔다.
        sql = sql.replace(" IS NOT ", f" {dialect.ne} ").replace(f" {dialect.ne} NULL", " IS NOT NULL")
        return int(dialect.rows(_conn, sql, params)[0][0])

    out = pack_checks(conn, vector_table, dialect)
    out["current_state_count"] = _count(conn, (
        "SELECT count(*) FROM (SELECT version_id FROM version_states WHERE recorded_to_seq IS NULL "
        "GROUP BY version_id HAVING count(*) > 1) dup"))
    out["state_interval_overlap"] = _count(conn, (
        "SELECT count(*) FROM version_states a JOIN version_states b ON a.version_id = b.version_id "
        "AND a.recorded_from_seq < b.recorded_from_seq "
        "WHERE a.recorded_to_seq IS NULL OR a.recorded_to_seq > b.recorded_from_seq"))
    # 같은 팩에 원본 논리 대상과 그 fork 사본이 함께 있다(#808 계약 11.3절, #870).
    out["fork_copy_with_origin"] = _count(conn, (
        "SELECT count(*) FROM logical_targets c JOIN logical_targets o ON o.logical_id = c.forked_from_id "
        "WHERE o.pack_id = c.pack_id"))
    # 선행 판본은 같은 논리 대상의 판본이다(#807 모델 6절). 닫힌 기록 상태도 센다(#869).
    # ``predecessor_pack``은 팩 사이 참조만, ``predecessor_target``은 없는 판본과 다른 논리 대상 참조를 센다.
    out["predecessor_pack"] = _count(conn, (
        "SELECT count(*) FROM version_states s JOIN versions sv ON sv.version_id = s.version_id "
        "JOIN versions pv ON pv.version_id = s.predecessor_version_id WHERE pv.pack_id IS NOT sv.pack_id"))
    out["predecessor_target"] = _count(conn, (
        "SELECT count(*) FROM version_states s JOIN versions sv ON sv.version_id = s.version_id "
        "LEFT JOIN versions pv ON pv.version_id = s.predecessor_version_id "
        # 없는 판본이면 ``pv.logical_id``가 NULL이라 ``IS NOT``이 참이 되어 함께 센다.
        "WHERE s.predecessor_version_id IS NOT NULL AND pv.logical_id IS NOT sv.logical_id"))
    out["revision_without_body"] = _count(conn, (
        "SELECT count(*) FROM content_revisions r WHERE NOT EXISTS (SELECT 1 FROM content_sources cs "
        "WHERE cs.content_id = r.content_id AND cs.ordinal = 0 AND cs.role = 'body' AND cs.source_id = r.content_id)"))
    out["state_content_version"] = _count(conn, (
        "SELECT count(*) FROM version_states s LEFT JOIN content_revisions r ON r.content_id = s.content_id "
        "WHERE r.content_id IS NULL OR r.version_id IS NOT s.version_id"))
    digest_bad = 0
    for text_digest, text in dialect.rows(
        conn, "SELECT cs.text_digest, s.text FROM content_sources cs JOIN doc_sources s ON s.source_id = cs.source_id"
    ):
        if hashlib.sha256(str(text).encode("utf-8")).hexdigest() != text_digest:
            digest_bad += 1
    out["source_text_digest"] = digest_bad
    # PostgreSQL 원문 검색은 같은 트랜잭션의 GIN 색인이다(#808 계약 9.1절). 파생 색인 표가 없다.
    if dialect.has_table(conn, "doc_sources_fts"):
        out["fts_missing"] = _count(conn, (
            "SELECT count(*) FROM content_sources cs WHERE NOT EXISTS "
            "(SELECT 1 FROM doc_sources_fts f WHERE f.source_id = cs.source_id)"))
    if dialect.has_table(conn, "doc_nodes_bm25_pending"):
        out["bm25_pending"] = _count(conn, (
            "SELECT count(*) FROM doc_nodes_bm25_pending p JOIN content_revisions r ON r.content_id = p.node_id"))
        out["bm25_missing"] = _count(conn, (
            "SELECT count(*) FROM content_revisions r WHERE NOT EXISTS "
            "(SELECT 1 FROM doc_nodes_bm25_docs d WHERE d.node_id = r.content_id)"))
    return out


def violations(conn: Any, vector_table: str | None = None, dialect: Dialect = SQLITE) -> dict[str, int]:
    return {k: v for k, v in verify(conn, vector_table, dialect).items() if v}
