"""판본 읽기의 두 방언 질의 조각과 읽기 색인 DDL(#809 계약 12절).

단일 SQLite 색인은 ``schema.INDEX_DDL``에 있다. 설치와 스키마 대조가 함께 본다. PostgreSQL 색인은
아래 ``PG_INDEX_DDL``이다. 텍스트 열에 ``COLLATE "C"``를 붙인다. U5(#847)가 실제 표를 만들 때 그대로
쓴다. 시험이 두 목록의 대응을 고정한다.
"""

from __future__ import annotations

from opencrab.versions.judge import NEG_INF

# ``valid_from`` 축의 정렬 키(7.2절). 식 색인과 질의가 같은 식을 써야 색인을 탄다.
VALID_FROM_LO = f"(CASE WHEN {{a}}valid_from_kind = 'unbounded' THEN {NEG_INF} ELSE {{a}}valid_from_us END)"
VALID_FROM_HI = (
    f"(CASE {{a}}valid_from_kind WHEN 'uncertain' THEN {{a}}valid_from_hi_us WHEN 'unbounded' THEN {NEG_INF} "
    "ELSE {a}valid_from_us END)"
)


def lo(alias: str = "") -> str:
    return VALID_FROM_LO.format(a=f"{alias}." if alias else "")


def hi(alias: str = "") -> str:
    return VALID_FROM_HI.format(a=f"{alias}." if alias else "")


# 단일 SQLite 읽기 색인. ``schema.INDEX_DDL``의 끝 넷과 같아야 한다.
SQLITE_READ_INDEX_DDL = (
    "CREATE INDEX idx_version_states_event ON version_states(event_us, event_end_us, version_id)",
    f"CREATE INDEX idx_version_states_valid_from ON version_states({lo()}, {hi()}, version_id)",
    # 고유 색인이어야 SQLite가 이 순서를 구별 순서로 보고 안쪽 상태 순서까지 색인으로 얻는다.
    "CREATE UNIQUE INDEX idx_versions_first_seq ON versions(first_recorded_seq, version_id)",
    "CREATE INDEX idx_versions_unit_seq ON versions(logical_id, jurisdiction, first_recorded_seq)",
)


def pg_index_ddl(schema: str) -> tuple[str, ...]:
    """PostgreSQL 읽기 색인. 텍스트 열은 ``COLLATE "C"``다."""
    q = f'"{schema}".'
    return (
        f'CREATE INDEX idx_version_states_event ON {q}version_states(event_us, event_end_us, version_id COLLATE "C")',
        f"CREATE INDEX idx_version_states_valid_from ON {q}version_states({lo()}, {hi()}, "
        'version_id COLLATE "C")',
        f'CREATE UNIQUE INDEX idx_versions_first_seq ON {q}versions(first_recorded_seq, version_id COLLATE "C")',
        f'CREATE INDEX idx_versions_unit_seq ON {q}versions(logical_id COLLATE "C", jurisdiction COLLATE "C", '
        "first_recorded_seq)",
    )
