"""판본 저장의 검증 질의(#807 모델 16.2절, #808 계약 13.1절).

결과는 항목별 위반 수다. 모두 0이어야 한다. 순번 구간은 이어짐을 요구하지 않는다(철회 뒤 복구의 빈 구간).
"""

from __future__ import annotations

import hashlib
from typing import Any


class Dialect:
    """검증 질의의 방언 차이. 질의는 이름 있는 자리표시자(``:name``)로 쓴다."""

    name = "sqlite"
    ne = "IS NOT"

    def pack(self, col: str) -> str:
        return f"json_extract({col}, '$.pack_id')"

    def rows(self, conn: Any, sql: str, params: dict[str, Any] | None = None) -> list[tuple]:
        return [tuple(r) for r in conn.execute(sql, params or {}).fetchall()]

    def has_table(self, conn: Any, name: str) -> bool:
        return conn.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() \
            is not None


class PgDialect(Dialect):
    """PostgreSQL. 호출자가 연결의 검색 경로를 저장소 스키마로 둔다(``pg_schema.bind_path``)."""

    name = "postgres"
    ne = "IS DISTINCT FROM"

    def pack(self, col: str) -> str:
        return f"({col} ->> 'pack_id')"

    def rows(self, conn: Any, sql: str, params: dict[str, Any] | None = None) -> list[tuple]:
        from sqlalchemy import text

        return [tuple(r) for r in conn.execute(text(sql), params or {}).fetchall()]

    def has_table(self, conn: Any, name: str) -> bool:
        return bool(self.rows(conn, "SELECT 1 FROM pg_class c WHERE c.oid = to_regclass(:n)", {"n": name}))


SQLITE = Dialect()
POSTGRES = PgDialect()


def verify(conn: Any, vector_table: str | None = None, dialect: Dialect = SQLITE) -> dict[str, int]:
    """위반 수를 낸다. 판본 표가 없으면 빈 결과다."""
    if not dialect.has_table(conn, "content_sources"):
        return {}
    pack_expr = dialect.pack("{}")

    def _count(_conn: Any, sql: str, params: dict[str, Any] | None = None) -> int:
        # 질의는 SQLite의 NULL 안전 비교 ``IS NOT``으로 쓴다. 방언의 같은 연산자로 바꾸고 ``IS NOT NULL``은 둔다.
        sql = sql.replace(" IS NOT ", f" {dialect.ne} ").replace(f" {dialect.ne} NULL", " IS NOT NULL")
        return int(dialect.rows(_conn, sql, params)[0][0])

    out: dict[str, int] = {}
    out["target_node_pack"] = _count(conn, (
        "SELECT count(*) FROM logical_targets t LEFT JOIN graph_nodes n ON n.node_id = t.logical_id "
        f"WHERE n.node_id IS NULL OR {pack_expr.format('n.properties')} IS NOT t.pack_id"))
    out["version_target_pack"] = _count(conn, (
        "SELECT count(*) FROM versions v JOIN logical_targets t ON t.logical_id = v.logical_id "
        "WHERE v.pack_id IS NOT t.pack_id"))
    out["content_node_pack"] = _count(conn, (
        "SELECT count(*) FROM content_revisions r JOIN versions v ON v.version_id = r.version_id "
        "LEFT JOIN graph_nodes n ON n.node_id = r.content_id "
        f"WHERE n.node_id IS NULL OR {pack_expr.format('n.properties')} IS NOT v.pack_id"))
    out["content_doc_node_pack"] = _count(conn, (
        "SELECT count(*) FROM content_revisions r JOIN versions v ON v.version_id = r.version_id "
        "LEFT JOIN doc_nodes d ON d.node_id = r.content_id "
        f"WHERE d.node_id IS NULL OR {pack_expr.format('d.properties')} IS NOT v.pack_id"))
    out["content_source_pack"] = _count(conn, (
        "SELECT count(*) FROM content_sources cs JOIN content_revisions r ON r.content_id = cs.content_id "
        "JOIN versions v ON v.version_id = r.version_id LEFT JOIN doc_sources s ON s.source_id = cs.source_id "
        f"WHERE s.source_id IS NULL OR {pack_expr.format('s.metadata')} IS NOT v.pack_id"))
    out["content_edge_pack"] = _count(conn, (
        "SELECT count(*) FROM graph_edges e JOIN content_revisions r ON r.content_id = e.from_id "
        "JOIN versions v ON v.version_id = r.version_id LEFT JOIN graph_nodes n ON n.node_id = e.to_id "
        f"WHERE n.node_id IS NULL OR {pack_expr.format('e.properties')} IS NOT v.pack_id "
        f"OR {pack_expr.format('n.properties')} IS NOT v.pack_id"))
    out["current_state_count"] = _count(conn, (
        "SELECT count(*) FROM (SELECT version_id FROM version_states WHERE recorded_to_seq IS NULL "
        "GROUP BY version_id HAVING count(*) > 1) dup"))
    out["state_interval_overlap"] = _count(conn, (
        "SELECT count(*) FROM version_states a JOIN version_states b ON a.version_id = b.version_id "
        "AND a.recorded_from_seq < b.recorded_from_seq "
        "WHERE a.recorded_to_seq IS NULL OR a.recorded_to_seq > b.recorded_from_seq"))
    out["evidence_pack"] = _count(conn, (
        "SELECT count(*) FROM state_evidence e JOIN versions sv ON sv.version_id = e.version_id "
        "JOIN content_sources cs ON cs.source_id = e.source_id "
        "JOIN content_revisions r ON r.content_id = cs.content_id JOIN versions rv ON rv.version_id = r.version_id "
        "WHERE sv.pack_id IS NOT rv.pack_id"))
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
    if vector_table is not None:
        sources = {str(r[0]): (str(r[1]), str(r[2])) for r in dialect.rows(
            conn, "SELECT cs.source_id, s.text, v.pack_id FROM content_sources cs "
            "JOIN doc_sources s ON s.source_id = cs.source_id JOIN content_revisions r ON r.content_id = cs.content_id "
            "JOIN versions v ON v.version_id = r.version_id")}
        missing = mismatched = 0
        for source_id, (text, pack) in sources.items():
            got = dialect.rows(conn, f"SELECT document, pack_id FROM {vector_table} WHERE node_id = :sid",  # noqa: S608
                               {"sid": source_id})
            row = got[0] if got else None
            if row is None:
                missing += 1
            elif row[0] != text or row[1] != pack:
                mismatched += 1
        out["source_vector_missing"] = missing
        out["source_vector_mismatch"] = mismatched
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
