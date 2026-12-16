"""판정의 두 형태 동등 시험(H-T18, #810 계약 5.2절, 5.3절, #840 설계 13절).

같은 자료에서 파이썬 형태(``judge.accepts``), SQL 행 조건(``acceptance_condition``), SQL 집합
(``accepted_ids_query``)이 같은 수용 집합을 내는지 본다. 경계 종류 넷의 위치 조합, 기록 기간의 앞과 뒤,
철회, 내용 정정, 사건 축, 다른 팩, 예약 접두사가 아닌 행, 개정본을 찾지 못하는 행, 순간과 분과 날짜
구간을 덮는다. PostgreSQL 쪽은 ``OPENCRAB_PG_TEST_URL``이 있을 때 같은 자료를 대역 스키마에서 본다.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from opencrab.versions import coords, judge
from tests import _version_read_cases as cases
from tests._version_env import OTHER, PACK, event_item, law_item
from tests._version_read_env import ReadEnv
from tests._version_read_pg import PG_URL, PgMirror

BACKENDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(not PG_URL, reason="no PG test URL"))]


def _seed(env, sync) -> None:
    cases.rec(env, sync,
              law_item("law:H:1", "a", valid_from="2026-01-01", valid_to="2026-07-01", body="h1a"),
              law_item("law:H:1", "b", valid_from="2026-07-01", body="h1b"),
              law_item("law:H:2", "a", valid_from={"kind": "uncertain", "lo": "2026-03-01", "hi": "2026-04-01"},
                       valid_to={"kind": "uncertain", "lo": "2026-09-01", "hi": "2026-10-01"}, body="h2",
                       chunks=["h2 chunk"]),
              law_item("law:H:3", "a", valid_from={"kind": "unknown"}, valid_to={"kind": "unknown"}, body="h3"),
              law_item("law:H:4", "a", valid_from={"kind": "unbounded"}, valid_to="2026-05-01T10:20:30+09:00",
                       body="h4"),
              cases.never_item("law:H:5", "n", decided="2025-01-01", body="h5"),
              event_item("hev", event_at="2026-03-01T10:00:00Z", body="hev"))
    h1a = env.scalar("SELECT version_id FROM versions WHERE logical_id = 'law:H:1' AND version_key = 'a'")
    cases.rec(env, sync, law_item("law:H:1", "a", valid_from="2026-01-01", valid_to="2026-07-01", body="h1a fixed",
                                  expected=cases.expected(env, h1a)))
    h4 = env.scalar("SELECT version_id FROM versions WHERE logical_id = 'law:H:4'")
    cases.rec(env, sync, law_item("law:H:4", "a", op="retract", expected=cases.expected(env, h4)))
    env.record(cases.batch(law_item("law:H:9", "a", valid_from="2026-01-01", body="other pack"), pack=OTHER))
    sync()
    env.seed_node("plain-node")
    sync()


def _boundary_windows(env) -> list[dict[str, tuple[int, int]]]:
    """저장된 경계 값 x마다 창 셋: 끝이 x인 창, 시작이 x인 창, x를 가운데 둔 창. 판본 시작이 창 끝과 같은
    위치처럼 등호 하나로 갈리는 위치를 모두 덮는다(설계 13절의 경계 위치 조합)."""
    values: set[int] = set()
    for col in ("valid_from_us", "valid_from_hi_us", "valid_to_us", "valid_to_hi_us"):
        values.update(r[0] for r in env.conn.execute(f"SELECT {col} FROM version_states WHERE {col} IS NOT NULL"))
    out = []
    for x in sorted(values):
        out += [{"*": (x - 1, x)}, {"*": (x, x + 1)}, {"*": (x - 1, x + 1)}]
    return out


def _windows() -> list[dict[str, tuple[int, int]]]:
    out: list[dict[str, tuple[int, int]]] = []
    for text in ("2026-02-01T00:00:00Z", "2026-03-15T00:00:00Z", "2026-06-30T15:00:00Z", "2026-09-15T00:00:00Z",
                 "2026-05-01T01:20:30Z", "2025-06-01T00:00:00Z"):
        us = coords.instant_us(coords.parse_value(text))[0]
        out.append({"*": (us, us + 1)})
    minute = coords.instant_us(coords.parse_value("2026-05-01T10:20+09:00"))
    out.append({"*": minute})
    for day in ("2026-07-01", "2026-03-15", "2026-10-01"):
        out.append({"Asia/Seoul": coords.date_window(coords.parse_value(day), "Asia/Seoul")})
    out.append({"Europe/Paris": coords.date_window(coords.parse_value("2026-07-01"), "Europe/Paris")})
    return out


def _python(env, ids: list[str], b: int, window, *, node: bool) -> set[str]:
    conn = env.conn
    accepted = set()
    for rid in ids:
        if node:
            content = rid if conn.execute("SELECT 1 FROM content_revisions WHERE content_id = ?",
                                          (rid,)).fetchone() else None
        else:
            row = conn.execute("SELECT content_id FROM content_sources WHERE source_id = ?", (rid,)).fetchone()
            content = row[0] if row else None
        state = axis = zone = None
        if content is not None:
            info = conn.execute(
                "SELECT v.version_id, t.axis_kind, ru.time_zone FROM content_revisions cr "
                "JOIN versions v ON v.version_id = cr.version_id JOIN logical_targets t ON t.logical_id = v.logical_id "
                "LEFT JOIN result_units ru ON ru.logical_id = v.logical_id AND ru.jurisdiction = v.jurisdiction "
                "WHERE cr.content_id = ?", (content,)).fetchone()
            axis, zone = info[1], info[2]
            cur = conn.execute(
                "SELECT never_effective, valid_from_kind, valid_from_us, valid_from_hi_us, valid_to_kind, valid_to_us, "
                "valid_to_hi_us FROM version_states WHERE version_id = ? AND content_id = ? AND recorded_from_seq <= ? "
                "AND (recorded_to_seq IS NULL OR recorded_to_seq > ?)", (info[0], content, b, b))
            got = cur.fetchone()
            if got is not None:
                state = dict(zip([d[0] for d in cur.description], got, strict=True))
        if judge.accepts(rid, content, state, axis, zone, window):
            accepted.add(rid)
    return accepted


class _Exec:
    def __init__(self, backend: str, env, mirror) -> None:
        self.backend, self.env, self.mirror = backend, env, mirror

    def table(self, name: str) -> str:
        return f'"{self.mirror.schema}".{name}' if self.backend == "postgres" else name

    def rows(self, sql: str, params: dict[str, Any]) -> set[str]:
        if self.backend == "sqlite":
            return {r[0] for r in self.env.conn.execute(sql, params)}
        with self.mirror.engine.connect() as conn:
            return {r[0] for r in conn.execute(self.mirror.text(sql), params)}


def _ids_sql(ids: list[str]) -> tuple[str, dict[str, Any]]:
    parts = [f"SELECT CAST(:i{n} AS TEXT) AS id" for n in range(len(ids))]
    return " UNION ALL ".join(parts), {f"i{n}": v for n, v in enumerate(ids)}


@pytest.mark.parametrize("backend", BACKENDS)
def test_ht18_python_row_and_set_forms_agree(tmp_path, monkeypatch, backend):
    env = ReadEnv(tmp_path / "store", monkeypatch)
    mirror = PgMirror(env, incarnation=True) if backend == "postgres" else None
    try:
        _seed(env, mirror.sync if mirror else (lambda: None))
        ex = _Exec(backend, env, mirror)
        sources = [r[0] for r in env.conn.execute("SELECT source_id FROM doc_sources ORDER BY source_id")]
        source_ids = sources + ["doc:not-a-revision", "vrev:missing"]
        nodes = [r[0] for r in env.conn.execute("SELECT node_id FROM graph_nodes ORDER BY node_id")] + ["vrev:none"]
        h = env.scalar("SELECT max(seq) FROM record_tx")
        scope = [r[0] for r in env.conn.execute(
            "SELECT cs.source_id FROM content_sources cs JOIN content_revisions cr ON cr.content_id = cs.content_id "
            "JOIN versions v ON v.version_id = cr.version_id WHERE v.pack_id = ?", (PACK,))]
        assert len(scope) > 5 and any(s.startswith("vrev:") for s in sources)
        checked = 0
        windows = _windows() + _boundary_windows(env)
        assert len(windows) > 30
        for window in windows:
            wsql, wparams = judge.window_values_sql(window)
            for b in range(h + 1):
                for kind, ids in (("source", source_ids), ("node", nodes)):
                    py = _python(env, ids, b, window, node=kind == "node")
                    cte, iparams = _ids_sql(ids)
                    cond = judge.acceptance_condition("x.id", kind, b_param=":b", window_sql=wsql, table=ex.table)
                    sql_rows = ex.rows(f"SELECT x.id FROM ({cte}) x WHERE {cond}", {**iparams, **wparams, "b": b})
                    assert sql_rows == py, (kind, b, window)
                    checked += 1
                pack_cond = "cv.pack_id = :pk"
                got = ex.rows(judge.accepted_ids_query(b_param=":b", window_sql=wsql, pack_condition=pack_cond,
                                                       table=ex.table), {**wparams, "b": b, "pk": PACK})
                assert got == _python(env, scope, b, window, node=False), (b, window)
        assert checked > 50
    finally:
        if mirror is not None:
            mirror.close()
        env.close()


@pytest.mark.parametrize("backend", BACKENDS)
def test_ht18_full_zone_dictionary(tmp_path, monkeypatch, backend):
    """IANA 시간대 전부를 담은 사전도 SQL 형태가 처리하고 파이썬 형태와 같다(SQLite 복합 SELECT 상한)."""
    import zoneinfo

    env = ReadEnv(tmp_path / "store", monkeypatch)
    mirror = PgMirror(env, incarnation=True) if backend == "postgres" else None
    try:
        _seed(env, mirror.sync if mirror else (lambda: None))
        ex = _Exec(backend, env, mirror)
        day = coords.date_window(coords.parse_value("2026-07-01"), "Asia/Seoul")
        window = {z: day for z in sorted(zoneinfo.available_timezones())}
        assert len(window) > 500
        wsql, wparams = judge.window_values_sql(window)
        scope = [r[0] for r in env.conn.execute(
            "SELECT cs.source_id FROM content_sources cs JOIN content_revisions cr ON cr.content_id = cs.content_id "
            "JOIN versions v ON v.version_id = cr.version_id WHERE v.pack_id = ?", (PACK,))]
        b = env.scalar("SELECT max(seq) FROM record_tx")
        got = ex.rows(judge.accepted_ids_query(b_param=":b", window_sql=wsql, pack_condition="cv.pack_id = :pk",
                                               table=ex.table), {**wparams, "b": b, "pk": PACK})
        assert got and got == _python(env, scope, b, window, node=False)
    finally:
        if mirror is not None:
            mirror.close()
        env.close()


def test_ht18_json_window_shape():
    wsql, params = judge.window_values_sql({"b": (1, 2), "a": (3, 4)})
    assert params == {"wz0": "a", "wa0": 3, "wb0": 4, "wz1": "b", "wa1": 1, "wb1": 2}
    empty, none = judge.window_values_sql({})
    assert none == {} and "1 = 0" in empty
    assert json.dumps(params)


# -- 레그용 리터럴 형태(#842, #810 HS1) ---------------------------------------------------
# 검색 레그는 바인드 형식이 서로 다르다. 그래서 같은 판정을 바인드 없는 리터럴 조각으로 넣는다
# (``search.inline_binds``, ``search.window_sql``). 그 조각도 파이썬 형태와 같은 집합을 내야 한다.


def test_ht18_literal_forms_agree(tmp_path, monkeypatch):
    from opencrab.versions import search

    env = ReadEnv(tmp_path / "store", monkeypatch)
    try:
        _seed(env, lambda: None)
        sources = [r[0] for r in env.conn.execute("SELECT source_id FROM doc_sources ORDER BY source_id")]
        source_ids = sources + ["doc:not-a-revision", "vrev:missing", "vrev:it's quoted"]
        nodes = [r[0] for r in env.conn.execute("SELECT node_id FROM graph_nodes ORDER BY node_id")] + ["vrev:none"]
        h = env.scalar("SELECT max(seq) FROM record_tx")
        scope = [r[0] for r in env.conn.execute(
            "SELECT cs.source_id FROM content_sources cs JOIN content_revisions cr ON cr.content_id = cs.content_id "
            "JOIN versions v ON v.version_id = cr.version_id WHERE v.pack_id = ?", (PACK,))]
        checked = 0
        for window in _windows() + _boundary_windows(env):
            wsql = search.window_sql(window)
            assert ":" not in wsql.replace("::", "")
            for b in range(h + 1):
                for kind, ids in (("source", source_ids), ("node", nodes)):
                    cond = judge.acceptance_condition("j.value", kind, b_param=str(b), window_sql=wsql)
                    got = {r[0] for r in env.conn.execute(f"SELECT j.value FROM json_each(?) j WHERE {cond}",
                                                          (json.dumps(ids),))}
                    assert got == _python(env, ids, b, window, node=kind == "node"), (kind, b, window)
                    checked += 1
                got = {r[0] for r in env.conn.execute(judge.accepted_ids_query(
                    b_param=str(b), window_sql=wsql, pack_condition=f"cv.pack_id = '{PACK}'"))}
                assert got == _python(env, scope, b, window, node=False), (b, window)
        assert checked > 50
    finally:
        env.close()


def test_inline_binds_quotes_values_and_keeps_unknown_names():
    from opencrab.versions import search

    assert search.inline_binds("a = :x AND b = :y AND c = :z", {"x": "it's", "y": 7}) == \
        "a = 'it''s' AND b = 7 AND c = :z"
    with pytest.raises(TypeError):
        search.inline_binds(":x", {"x": True})
    with pytest.raises(TypeError):
        search.inline_binds(":x", {"x": 1.5})
    sql, params = judge.window_values_sql({"b": (1, 2), "a": (3, 4)})
    assert search.window_sql({"b": (1, 2), "a": (3, 4)}) == search.inline_binds(sql, params)
    assert "1 = 0" in search.window_sql({})
