"""판본 읽기 페이지 질의의 실행 계획 시험(#840 Q-T18).

합성 규모 자료(``_version_read_synth``)를 넣고 실제 도구 호출이 내는 페이지 질의를 붙잡는다. 같은 읽기
트랜잭션에서 그 질의의 실행 계획을 읽고 두 성질을 확인한다.

* 정렬을 색인 순서로 얻는다. SQLite는 ``USE TEMP B-TREE``가 없고, PostgreSQL은 ``Sort`` 노드가 없다.
  계약의 대상(세 축의 ``known`` 묶음과 ``as_of`` 단위 페이지)은 이 규칙을 그대로 따른다. 더 본 ``history``는
  판본 순서를 색인으로 얻고 같은 판본 안의 상태만 나눠 정렬하는 부분 정렬(SQLite ``LAST TERM``,
  PostgreSQL ``Incremental Sort``)을 허용한다. 범위 전체 정렬과 큰 표의 색인 없는 전체 읽기는 어느 쪽도 허용하지 않는다.
* 질의 축에 맞는 읽기 색인을 쓴다.

첫 페이지와 커서로 이어 읽은 페이지를 모두 본다. 시간 측정은 하지 않는다.
"""

from __future__ import annotations

from typing import Any

import pytest

from opencrab.auth import principal_scope
from opencrab.pack.ownership import create_pack
from opencrab.versions import read_tx
from tests import _version_read_synth as synth
from tests._version_read_env import ReadEnv
from tests._version_read_pg import PG_URL, PgMirror

PAGE_TAGS = ("page:known", "page:unknown", "page:units", "page:states")
LIMIT = 50

# (질의 인자, 페이지 질의 꼬리표, 기대 색인 이름의 일부, 부분 정렬 허용)
SCENARIOS = [
    ({"mode": "timeline", "axis": "event"}, "page:known", "idx_version_states_event", False),
    ({"mode": "timeline", "axis": "event", "direction": "desc"}, "page:known", "idx_version_states_event", False),
    ({"mode": "timeline", "axis": "valid_from"}, "page:known", "idx_version_states_valid_from", False),
    ({"mode": "timeline", "axis": "recorded"}, "page:known", "idx_versions_first_seq", False),
    ({"mode": "as_of", "valid_at": "2026-06-01"}, "page:units", "idx_versions_unit_seq", False),
    ({"mode": "history"}, "page:states", "idx_versions_first_seq", True),
    ({"mode": "history", "direction": "desc"}, "page:states", "idx_versions_first_seq", True),
]
IDS = ["event", "event-desc", "valid_from", "recorded", "as_of", "history", "history-desc"]


def _capture(monkeypatch, explain) -> list[tuple[str, str]]:
    """페이지 질의마다 (꼬리표, 실행 계획 문자열)을 모은다."""
    seen: list[tuple[str, str]] = []
    original = read_tx.Reader.rows

    def rows(self, tag, sql, params=None):
        if tag in PAGE_TAGS:
            seen.append((tag, explain(self, sql, dict(params or {}))))
        return original(self, tag, sql, params)

    monkeypatch.setattr(read_tx.Reader, "rows", rows)
    return seen


def _sqlite_plan(reader: Any, sql: str, params: dict[str, Any]) -> str:
    return "\n".join(str(r[-1]) for r in reader.conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall())


def _pg_plan(reader: Any, sql: str, params: dict[str, Any]) -> str:
    from sqlalchemy import text

    return "\n".join(str(r[0]) for r in reader.conn.execute(text("EXPLAIN " + sql), params).fetchall())


def _two_pages(call, args: dict[str, Any]) -> None:
    first = call(limit=LIMIT, **args)
    assert "error" not in first, first
    assert first["next_cursor"], args
    second = call(cursor=first["next_cursor"], limit=LIMIT)
    assert "error" not in second, second
    assert len(second["items"]) > 0


BIG_TABLES = ("version_states", "versions", "state_evidence", "graph_nodes", "logical_targets",
              "content_revisions", "result_units")


def _sqlite_sorts(plan: str, partial_ok: bool) -> list[str]:
    """범위 전체 정렬과 색인 없는 전체 읽기 줄."""
    bad = []
    for line in plan.splitlines():
        text = line.strip()
        if "USE TEMP B-TREE" in text and not (partial_ok and ("LAST TERM" in text or "RIGHT-MOST" in text)):
            bad.append(line)
        if text.startswith("SCAN ") and "USING" not in text and "json_each" not in text:
            bad.append(line)
    return bad


def _pg_sorts(plan: str, partial_ok: bool) -> list[str]:
    """정렬 노드와 큰 표의 순차 읽기 노드. ``Sort Key:`` 같은 속성 줄은 노드가 아니다."""
    bad = []
    for line in plan.splitlines():
        node = line.strip().removeprefix("->").strip()
        if node.startswith("Sort  (") or (node.startswith("Incremental Sort  (") and not partial_ok):
            bad.append(line)
        if any(node.startswith(f"Seq Scan on {name} ") for name in BIG_TABLES):
            bad.append(line)
    return bad


def _check(plans: list[tuple[str, str]], tag: str, index: str, partial_ok: bool, sorts) -> None:
    mine = [p for t, p in plans if t == tag]
    assert len(mine) >= 2, plans  # 첫 페이지와 이어 읽은 페이지
    for plan in mine:
        assert sorts(plan, partial_ok) == [], plan
        assert index in plan, plan


def _seeded(tmp_path, monkeypatch) -> ReadEnv:
    env = ReadEnv(tmp_path / "store", monkeypatch)
    create_pack(env.sql, env.user_id, "p1")
    create_pack(env.sql, env.user_id, "p2")
    return env


@pytest.mark.parametrize("args,tag,index,partial_ok", SCENARIOS, ids=IDS)
def test_qt18_sqlite_pages_use_index_order(tmp_path, monkeypatch, args, tag, index, partial_ok):
    env = _seeded(tmp_path, monkeypatch)
    try:
        synth.seed_sqlite(env)
        plans = _capture(monkeypatch, _sqlite_plan)
        _two_pages(env.call, {**args, "pack_ids": ["p1", "p2"]})
        _check(plans, tag, index, partial_ok, _sqlite_sorts)
    finally:
        env.close()


@pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
@pytest.mark.parametrize("args,tag,index,partial_ok", SCENARIOS, ids=IDS)
def test_qt18_postgres_pages_use_index_order(tmp_path, monkeypatch, args, tag, index, partial_ok):
    env = _seeded(tmp_path, monkeypatch)
    mirror = PgMirror(env, incarnation=True)
    try:
        synth.seed_pg(mirror)
        plans = _capture(monkeypatch, _pg_plan)
        from opencrab.mcp import tools

        monkeypatch.setattr(tools, "_get_context", mirror.context)

        def call(**a: Any) -> dict[str, Any]:
            with principal_scope(env.principal):
                return tools.dispatch_tool("ontology_versions", a)

        _two_pages(call, {**args, "pack_ids": ["p1", "p2"]})
        _check(plans, tag, index, partial_ok, _pg_sorts)
    finally:
        mirror.close()
        env.close()
