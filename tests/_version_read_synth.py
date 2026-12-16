"""판본 읽기 실행 계획 시험의 합성 규모 자료(#840 Q-T18).

판본 쓰기 함수로 수만 행을 넣으면 시험이 너무 오래 걸린다. 그래서 시험 전용으로 판본 보호 트리거를 잠시
빼고 SQL로 행을 만든다. 행 모양은 판본 표의 CHECK 제약을 지킨다. PostgreSQL 대역은 같은 식을
``generate_series``로 만든다.

논리 대상 ``i``마다 판본 하나와 상태 하나를 둔다. 짝수는 유효 축, 홀수는 사건 축이다. 열 개 가운데 하나는
다른 팩이다. 기록 순번은 1부터 100까지 돈다.
"""

from __future__ import annotations

from typing import Any

N = 20_000
SEQS = 100
BASE_US = 1_767_225_600_000_000  # 2026-01-01T00:00:00Z
DAY = 86_400_000_000


def _exprs(i: str, fmt: Any, js: Any) -> dict[str, str]:
    half = f"(({i}) / 2)"
    return {
        "tid": fmt("syn:t:", i),
        "vid": fmt("ver:syn", i),
        "cid": fmt("vrev:syn", i),
        "pack": f"(CASE WHEN ({i}) % 10 = 3 THEN 'p2' ELSE 'p1' END)",
        "axis": f"(CASE WHEN ({i}) % 2 = 0 THEN 'valid' ELSE 'event' END)",
        "jur": f"(CASE WHEN ({i}) % 2 = 0 THEN 'KR' ELSE '' END)",
        "zone": f"(CASE WHEN ({i}) % 2 = 0 THEN 'Asia/Seoul' ELSE NULL END)",
        "seq": f"(1 + ({i}) % {SEQS})",
        "vf_kind": (f"(CASE WHEN ({i}) % 2 = 1 THEN NULL WHEN {half} % 20 = 0 THEN 'unknown' "
                    f"WHEN {half} % 20 = 1 THEN 'unbounded' WHEN {half} % 20 = 2 THEN 'uncertain' ELSE 'value' END)"),
        "vf_us": (f"(CASE WHEN ({i}) % 2 = 1 OR {half} % 20 IN (0, 1) THEN NULL "
                  f"ELSE {BASE_US} + ((({i}) * 7919) % 100000) * 1000000 END)"),
        "vf_hi": (f"(CASE WHEN ({i}) % 2 = 0 AND {half} % 20 = 2 "
                  f"THEN {BASE_US} + ((({i}) * 7919) % 100000) * 1000000 + {DAY} ELSE NULL END)"),
        "vt_kind": f"(CASE WHEN ({i}) % 2 = 0 THEN 'unbounded' ELSE NULL END)",
        "ev_kind": f"(CASE WHEN ({i}) % 2 = 0 THEN NULL WHEN ({i}) % 50 = 1 THEN 'unknown' ELSE 'value' END)",
        "ev_us": (f"(CASE WHEN ({i}) % 2 = 0 OR ({i}) % 50 = 1 THEN NULL "
                  f"ELSE {BASE_US} + ((({i}) * 104729) % 100000) * 1000000 END)"),
        "ev_end": (f"(CASE WHEN ({i}) % 2 = 0 OR ({i}) % 50 = 1 THEN NULL "
                   f"ELSE {BASE_US} + ((({i}) * 104729) % 100000) * 1000000 + 1000000 END)"),
        "props": js(i),
    }


def _statements(src: str, e: dict[str, str]) -> list[str]:
    return [
        f"INSERT INTO record_tx (seq, recorded_us, recorded_by, channel) SELECT i + 1, {BASE_US} + (i + 1) * 1000000, "
        f"NULL, 'loader' FROM {src.replace('{N}', str(SEQS))}",
        f"UPDATE record_clock SET last_seq = {SEQS}, last_recorded_us = {BASE_US} + {SEQS} * 1000000 WHERE id = 1",
        f"INSERT INTO graph_nodes (node_type, node_id, space_id, properties) SELECT 'Document', {e['tid']}, "
        f"'resource', {e['props']} FROM {src}",
        f"INSERT INTO graph_nodes (node_type, node_id, space_id, properties) SELECT 'Document', {e['cid']}, "
        f"'resource', {e['props']} FROM {src}",
        f"INSERT INTO logical_targets (logical_id, pack_id, axis_kind, first_recorded_seq, forked_from_id) "
        f"SELECT {e['tid']}, {e['pack']}, {e['axis']}, {e['seq']}, NULL FROM {src}",
        f"INSERT INTO result_units (logical_id, jurisdiction, time_zone) SELECT {e['tid']}, {e['jur']}, {e['zone']} "
        f"FROM {src}",
        f"INSERT INTO versions (version_id, logical_id, pack_id, jurisdiction, source_key, parallel_key, version_key, "
        f"first_recorded_seq) SELECT {e['vid']}, {e['tid']}, {e['pack']}, {e['jur']}, 's', '', 'k', {e['seq']} "
        f"FROM {src}",
        f"INSERT INTO content_revisions (content_id, version_id, content_digest, body_digest, first_recorded_seq) "
        f"SELECT {e['cid']}, {e['vid']}, 'c', 'b', {e['seq']} FROM {src}",
        f"INSERT INTO version_states (version_id, recorded_from_seq, recorded_to_seq, content_id, state_digest, "
        f"never_effective, valid_from_kind, valid_from_us, valid_from_hi_us, valid_to_kind, event_kind, event_us, "
        f"event_end_us, attrs) SELECT {e['vid']}, {e['seq']}, NULL, {e['cid']}, 'x', 0, {e['vf_kind']}, "
        f"{e['vf_us']}, {e['vf_hi']}, {e['vt_kind']}, {e['ev_kind']}, {e['ev_us']}, {e['ev_end']}, '{{}}' FROM {src}",
    ]


def seed_sqlite(env: Any) -> None:
    from opencrab.versions import schema as vschema

    src = "(WITH RECURSIVE n(i) AS (SELECT 0 UNION ALL SELECT i + 1 FROM n WHERE i < {N} - 1) SELECT i FROM n)"
    e = _exprs("i", lambda p, i: f"printf('{p}%06d', {i})",
               lambda i: f"json_object('pack_id', CASE WHEN ({i}) % 10 = 3 THEN 'p2' ELSE 'p1' END)")
    with env.shared.unit_of_work() as conn:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' "
                                            "AND name LIKE 'ver_trg_%'")]
        for name in names:
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute("DELETE FROM record_tx WHERE seq > 0")
        for stmt in _statements(src, e):
            conn.execute(stmt.replace("{N}", str(N)))
        for ddl in vschema.trigger_ddl():
            conn.execute(ddl)
        conn.execute("ANALYZE")


def seed_pg(mirror: Any) -> None:
    src = "generate_series(CAST(0 AS BIGINT), {N} - 1) AS g(i)"
    e = _exprs("i", lambda p, i: f"('{p}' || lpad(({i})::text, 6, '0'))",
               lambda i: f"jsonb_build_object('pack_id', CASE WHEN ({i}) % 10 = 3 THEN 'p2' ELSE 'p1' END)")
    with mirror.engine.begin() as conn:
        conn.execute(mirror.text(f'SET LOCAL search_path TO "{mirror.schema}"'))
        conn.execute(mirror.text("DELETE FROM record_tx WHERE seq > 0"))
        for stmt in _statements(src, e):
            conn.execute(mirror.text(stmt.replace("{N}", str(N))))
    with mirror.engine.connect() as conn:
        conn = conn.execution_options(isolation_level="AUTOCOMMIT")
        for table in ("record_tx", "graph_nodes", "logical_targets", "result_units", "versions",
                      "content_revisions", "version_states", "packs"):
            conn.execute(mirror.text(f'ANALYZE "{mirror.schema}".{table}'))
