"""
성능 특성 테스트. LocalSQLDocStore 의 성능 계약을 검증한다.

pytest-benchmark 없이 time 모듈로 직접 측정한다. 공유 CI 러너에서도 판정이
흔들리지 않도록 단언을 세 층으로 나눈다(#157, #275).

1. 결정적 단언: EXPLAIN QUERY PLAN 과 sqlite3 trace callback 으로 "정렬을
   인덱스 워크로 처리한다", "행 수와 무관하게 문장 1건이다" 같은 계약을 시계와
   무관하게 고정한다.
2. CPU 시간 단언: 알고리즘 비용(선형 스케일, 행당 비용 예산)은
   ``time.process_time()`` 최솟값으로 잰다. 다른 프로세스가 CPU 를 빼앗는
   가산 지연은 CPU 시간에 더해지지 않고, 주파수 저하 같은 곱셈 감속은 같은
   경로 두 크기의 비율을 보존한다.
3. 벽시계 단언: sleep, 락 대기처럼 CPU 시간에 잡히지 않는 지연은
   ``time.perf_counter()`` 최솟값으로 잡는다. 상한 숫자는 원래 파일의 값을
   그대로 두고 단발 측정만 5회 최솟값으로 바꿨다. 최솟값은 위쪽 극값에
   영향받지 않으므로 스케줄링 한 번으로는 깨지지 않는다.

검출력 증명(역변이 R1~R9)과 부하 시뮬레이션 재현 절차는 PR 본문에 있다.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import pytest

from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

SAMPLES = 5
SMALL_N = 1000
LARGE_N = 16000

# 같은 경로를 1k 와 16k 행에서 잰 CPU 시간 비율의 상한. 선형이면 16 이고 캐시
# 효과가 얹히면 20 안팎이다. O(n²) 는 행마다 전체 행을 한 번 더 훑기만 해도
# 150 을 넘는다. 60 은 크기별 차등 감속을 3배 허용하면서 O(n²) 를 3배 여유로
# 잡는다.
SCALING_RATIO_MAX = 60.0

# CPU 예산: 행당 CPU 비용이 자릿수 단위로 늘어나는 회귀를 잡는다. 정상 구현은
# 각 예산의 1/20 이하다.
LIST_16K_CPU_BUDGET_S = 2.0
LIST_1K_CPU_BUDGET_S = 0.2
UPSERT_1K_CPU_BUDGET_S = 2.0

# 벽시계 상한: 원래 파일의 값 그대로다. sleep 과 락 대기 같은 비 CPU 지연을
# 잡는다.
LIST_1K_WALL_MAX_S = 0.2
GET_WALL_MAX_S = 0.05
UPSERT_1K_WALL_MAX_S = 5.0

# upsert_node_doc 1건은 BEGIN, INSERT ... ON CONFLICT, COMMIT 의 문장 3개다.
UPSERT_STATEMENTS = 3


def _in_node_index_sync(statement: str) -> bool:
    """True for a statement of the #541 node index sync in an upsert."""
    return (
        "node_bm25" in statement
        or "doc_nodes_bm25" in statement
        or statement.startswith("-- ")  # FTS5 internal statements of the index
        or statement.startswith(
            "SELECT space, node_id, node_type, properties, updated_at FROM doc_nodes"
        )
    )


def _props(i: int) -> dict[str, Any]:
    return {"key": i, "name": f"Node {i}"}


def _seed_sql(path: str, n: int) -> LocalSQLDocStore:
    store = LocalSQLDocStore(path)
    for i in range(n):
        store.upsert_node_doc("sp", "T", f"node_{i}", _props(i))
    return store


def _min_of(
    fn: Callable[[], Any], clock: Callable[[], float], n: int = SAMPLES
) -> tuple[Any, float]:
    """fn 을 n회 실행해 (마지막 결과, clock 기준 최솟값 소요 시간) 을 돌려준다."""
    best = float("inf")
    result = None
    for _ in range(n):
        start = clock()
        result = fn()
        best = min(best, clock() - start)
    return result, best


def _statements(store: LocalSQLDocStore, fn: Callable[[], Any]) -> tuple[Any, list[str]]:
    """fn 실행 중 SQLite 가 실제로 실행한 문장(바인딩 값이 치환된 텍스트)을 모은다."""
    statements: list[str] = []
    conn = store._conn
    conn.set_trace_callback(statements.append)
    try:
        result = fn()
    finally:
        conn.set_trace_callback(None)
    return result, statements


def _query_plan(store: LocalSQLDocStore, statement: str) -> str:
    rows = store._conn.execute("EXPLAIN QUERY PLAN " + statement).fetchall()
    return "\n".join(str(row[3]) for row in rows)


@pytest.fixture(scope="module")
def scaled_stores(tmp_path_factory: pytest.TempPathFactory) -> dict[int, Any]:
    """1k, 16k 스토어. 읽기 전용으로만 쓴다(행 수가 단언 대상이다)."""
    root = tmp_path_factory.mktemp("perf")
    return {n: _seed_sql(str(root / f"sql_{n}.db"), n) for n in (SMALL_N, LARGE_N)}


# ----------------------------------------------------------------------
# 1. 결정적 단언
# ----------------------------------------------------------------------


def test_list_nodes_plan_and_statement_count(scaled_stores):
    """space 미지정 list_nodes 는 문장 1건이고, 정렬을 idx_doc_nodes_updated_tiebreak
    인덱스 워크로 처리한다(임시 B-tree 정렬 없음, PR #100 의 설계)."""
    store = scaled_stores[SMALL_N]

    result, statements = _statements(store, lambda: store.list_nodes(limit=50000))

    assert len(result) == SMALL_N
    assert len(statements) == 1, statements
    plan = _query_plan(store, statements[0])
    assert "USING INDEX idx_doc_nodes_updated_tiebreak" in plan, plan
    assert "TEMP B-TREE" not in plan, plan


def test_list_nodes_space_plan_and_statement_count(scaled_stores):
    """space-filtered list_nodes uses its ordered range index without a sort."""
    store = scaled_stores[SMALL_N]

    result, statements = _statements(store, lambda: store.list_nodes(space="sp", limit=50000))

    assert len(result) == SMALL_N
    assert len(statements) == 1, statements
    plan = _query_plan(store, statements[0])
    assert "USING INDEX idx_doc_nodes_space_updated_tiebreak" in plan, plan
    assert "TEMP B-TREE" not in plan, plan


def test_get_node_doc_plan_and_statement_count(scaled_stores):
    """get_node_doc 는 문장 1건이고 PK 인덱스 SEARCH 다(전체 SCAN 아님)."""
    store = scaled_stores[SMALL_N]

    result, statements = _statements(store, lambda: store.get_node_doc("sp", "node_500"))

    assert result is not None
    assert len(statements) == 1, statements
    plan = _query_plan(store, statements[0])
    assert "SEARCH doc_nodes" in plan, plan
    assert "SCAN" not in plan, plan


def test_upsert_is_single_statement_transaction(tmp_path):
    """upsert 1건은 문장 3개(BEGIN, INSERT ... ON CONFLICT, COMMIT)이며 테이블
    크기와 무관하다. 상대 비교가 아니라 절대 형상을 단언해 "항상 추가 조회를
    한 번 더 한다" 같은 회귀도 잡는다."""
    empty = LocalSQLDocStore(str(tmp_path / "empty.db"))
    seeded = _seed_sql(str(tmp_path / "seeded.db"), SMALL_N)

    counts: list[int] = []
    for store in (empty, seeded):
        _, statements = _statements(
            store, lambda store=store: store.upsert_node_doc("sp", "T", "node_extra", _props(-1))
        )
        # #541: the node index sync runs inside the same transaction, between
        # SAVEPOINT and RELEASE. Its statement count is fixed per key, so the
        # upsert shape still does not depend on the table size.
        # The trace callback repeats the outer INSERT text once per trigger
        # program step (the #541 pending triggers), so consecutive repeats
        # count as one statement.
        core: list[str] = []
        for st in statements:
            if not _in_node_index_sync(st) and (not core or core[-1] != st):
                core.append(st)
        assert len(core) == UPSERT_STATEMENTS, statements
        # FTS5's own internal statements ("-- ...") vary with its segment
        # merges; the statements this code issues do not vary with table size.
        counts.append(len([st for st in statements if not st.startswith("-- ")]))
    assert counts[0] == counts[1], counts


# ----------------------------------------------------------------------
# 2. CPU 시간 단언
# ----------------------------------------------------------------------


def test_list_nodes_scales_linearly(scaled_stores):
    """list_nodes 의 CPU 비용이 행 수에 대해 초선형으로 자라지 않는다.

    1k 와 16k 를 번갈아 재서 지속 감속이 두 크기에 같이 걸리게 하고, 각각의
    최솟값 비율을 단언한다."""
    small = scaled_stores[SMALL_N]
    large = scaled_stores[LARGE_N]
    small_cpu = large_cpu = float("inf")
    for _ in range(SAMPLES):
        _, t = _min_of(lambda: small.list_nodes(limit=50000), time.process_time, n=1)
        small_cpu = min(small_cpu, t)
        _, t = _min_of(lambda: large.list_nodes(limit=50000), time.process_time, n=1)
        large_cpu = min(large_cpu, t)

    ratio = large_cpu / max(small_cpu, 1e-4)
    print(f"\ncpu 1k={small_cpu:.4f}s 16k={large_cpu:.4f}s ratio={ratio:.1f}")
    assert ratio < SCALING_RATIO_MAX, (
        f"list_nodes CPU grew {ratio:.1f}x from {SMALL_N} to {LARGE_N} rows"
        f" (limit {SCALING_RATIO_MAX}); superlinear regression"
    )


def test_list_nodes_cpu_budget_16k(scaled_stores):
    """16k 행 list_nodes 의 CPU 시간 예산. 행당 CPU 비용이 자릿수 단위로 늘면 깨진다."""
    store = scaled_stores[LARGE_N]

    result, cpu = _min_of(lambda: store.list_nodes(limit=50000), time.process_time)

    assert len(result) == LARGE_N
    assert cpu < LIST_16K_CPU_BUDGET_S, (
        f"list_nodes({LARGE_N}) used {cpu:.3f}s CPU, budget {LIST_16K_CPU_BUDGET_S}s"
    )


def test_upsert_throughput_1k(tmp_path):
    """upsert_node_doc 1000건: CPU 예산 안이고(행당 비용 회귀), 벽시계 상한 안이다(커밋 대기)."""
    store = LocalSQLDocStore(str(tmp_path / "doc_store.db"))

    wall_start = time.perf_counter()
    cpu_start = time.process_time()
    for i in range(SMALL_N):
        store.upsert_node_doc("sp", "T", f"node_{i}", {"key": i})
    cpu = time.process_time() - cpu_start
    wall = time.perf_counter() - wall_start

    assert cpu < UPSERT_1K_CPU_BUDGET_S, (
        f"1000 upserts used {cpu:.3f}s CPU, budget {UPSERT_1K_CPU_BUDGET_S}s"
    )
    assert wall < UPSERT_1K_WALL_MAX_S, (
        f"1000 upserts took {wall:.3f}s, expected < {UPSERT_1K_WALL_MAX_S}s"
    )


# ----------------------------------------------------------------------
# 3. 벽시계 단언 (비 CPU 지연)
# ----------------------------------------------------------------------


def test_list_nodes_performance_1k(scaled_stores):
    """1k 노드 환경에서 list_nodes(50000)의 CPU 와 벽시계 최솟값이 각각 200ms 이내."""
    store = scaled_stores[SMALL_N]

    result, wall = _min_of(lambda: store.list_nodes(limit=50000), time.perf_counter)
    _, cpu = _min_of(lambda: store.list_nodes(limit=50000), time.process_time)

    assert len(result) == SMALL_N
    assert cpu < LIST_1K_CPU_BUDGET_S, f"list_nodes(1k) used {cpu:.3f}s CPU, budget {LIST_1K_CPU_BUDGET_S}s"
    assert wall < LIST_1K_WALL_MAX_S, (
        f"list_nodes(1k) took {wall:.3f}s, expected < {LIST_1K_WALL_MAX_S}s"
    )


def test_get_node_doc_performance(scaled_stores):
    """get_node_doc 단건 조회 벽시계 최솟값이 50ms 이내."""
    store = scaled_stores[SMALL_N]

    result, wall = _min_of(lambda: store.get_node_doc("sp", "node_500"), time.perf_counter)

    assert result is not None
    assert wall < GET_WALL_MAX_S, f"get_node_doc took {wall:.3f}s, expected < {GET_WALL_MAX_S}s"
