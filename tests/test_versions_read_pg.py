"""판본 읽기의 두 백엔드 등가 시험(#840 Q-T12, D-13).

같은 자료를 SQLite에 판본 쓰기 함수로 넣고 쓰기 하나마다 PostgreSQL 대역 스키마로 옮긴다. 두 스키마
형태(``packs``에 세대 열이 없는 지금 배치, ``incarnation``이 있는 U5 형태)에서 같은 질의를 부르고 비교한다.
U5 형태는 커서까지 같다. 지금 배치 형태는 digest가 다르므로 커서를 빼고 비교하고, 각 백엔드에서 따로
끝까지 재개한 순회 합을 비교한다. ``OPENCRAB_PG_TEST_URL``이 없으면 건너뛴다.
"""

from __future__ import annotations

from typing import Any

import pytest

from opencrab.auth import principal_scope
from opencrab.versions import cursor as vcursor
from opencrab.versions import identity as vid
from tests import _version_read_cases as cases
from tests._version_env import event_item, law_item
from tests._version_read_env import ReadEnv
from tests._version_read_pg import PG_URL, PgMirror

pytestmark = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")


class Pair:
    def __init__(self, tmp_path, monkeypatch) -> None:
        self.env = ReadEnv(tmp_path / "store", monkeypatch)
        self.monkeypatch = monkeypatch
        self.mirrors = [PgMirror(self.env, incarnation=False), PgMirror(self.env, incarnation=True)]

    def sync(self) -> None:
        for m in self.mirrors:
            m.sync()

    def pg_call(self, mirror: PgMirror, **args: Any) -> dict[str, Any]:
        from opencrab.mcp import tools

        self.monkeypatch.setattr(tools, "_get_context", mirror.context)
        with principal_scope(self.env.principal):
            return tools.dispatch_tool("ontology_versions", args)

    def pg_walk(self, mirror: PgMirror, limit: int, **args: Any) -> list[dict[str, Any]]:
        pages = [self.pg_call(mirror, limit=limit, **args)]
        while "error" not in pages[-1] and pages[-1]["next_cursor"]:
            pages.append(self.pg_call(mirror, cursor=pages[-1]["next_cursor"], limit=limit))
        return pages

    def compare(self, name: str, args: dict[str, Any], *, limit: int = 2) -> dict[str, Any]:
        lite = self.env.call(**args)
        lite_pages = [self.env.call(limit=limit, **args)]
        while "error" not in lite_pages[-1] and lite_pages[-1]["next_cursor"]:
            lite_pages.append(self.env.call(cursor=lite_pages[-1]["next_cursor"], limit=limit))
        for m in self.mirrors:
            pg = self.pg_call(m, **args)
            pg_pages = self.pg_walk(m, limit, **args)
            if m.incarnation:
                assert pg == lite, (name, "u5")
                assert pg_pages == lite_pages, (name, "u5 pages")
            else:
                assert _strip(pg) == _strip(lite), (name, "now")
                assert [_strip(p) for p in pg_pages] == [_strip(p) for p in lite_pages], (name, "now pages")
                if lite.get("next_cursor"):
                    a, b = vcursor.decode(lite["next_cursor"]), vcursor.decode(pg["next_cursor"])
                    assert a["digest"] != b["digest"]
                    assert {**a, "digest": None} == {**b, "digest": None}
        return lite

    def close(self) -> None:
        for m in self.mirrors:
            m.close()
        self.env.close()


def _strip(resp: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in resp.items() if k != "next_cursor"}


@pytest.fixture
def pair(tmp_path, monkeypatch):
    p = Pair(tmp_path, monkeypatch)
    yield p
    p.close()


@pytest.mark.parametrize("name", sorted(cases.AS_OF_CASES))
def test_qt12_as_of_cases_match(pair, name):
    queries = cases.AS_OF_CASES[name](pair.env, pair.sync)
    for qname, args in queries:
        resp = pair.compare(qname, args)
        assert "error" not in resp, (qname, resp)


def test_qt12_overlap_seed_matches(pair, monkeypatch):
    for qname, args in cases.e08_overlap(pair.env, pair.sync, monkeypatch):
        assert pair.compare(qname, args)["items"]


def test_qt12_timeline_and_history_match(pair):
    info = cases.e12(pair.env, pair.sync)
    cases.rec(pair.env, pair.sync, law_item("law:V:1", "a", valid_from="2026-03-01"),
              law_item("law:V:2", "a", valid_from={"kind": "uncertain", "lo": "2026-02-01", "hi": "2026-04-01"}),
              law_item("law:V:3", "a", valid_from={"kind": "unbounded"}),
              law_item("law:V:4", "a", valid_from={"kind": "unknown"}),
              cases.never_item("law:V:5", "n", decided="2025-01-01", body="never v5"),
              event_item("u1", event_at={"kind": "unknown"}, body="u1"),
              event_item("m1", event_at="2026-03-01T10:00+09:00", body="m1"))
    for axis in ("event", "valid_from", "recorded"):
        for direction in ("asc", "desc"):
            pair.compare(f"{axis}-{direction}", {"mode": "timeline", "axis": axis, "direction": direction})
            pair.compare(f"{axis}-{direction}-range", {
                "mode": "timeline", "axis": axis, "direction": direction,
                "range": {"from": "2026-02-15", "to": "2026-03-02", "time_zone": "Asia/Seoul"}})
    pair.compare("past", {"mode": "timeline", "axis": "event", "known_at": info["known_at"]})
    for direction in ("asc", "desc"):
        pair.compare(f"history-{direction}", {"mode": "history", "direction": direction}, limit=1)
    pair.compare("history-e1", {"mode": "history", "logical_ids": [info["e1"]]})


def test_qt12_non_ascii_ids_and_ties(pair, monkeypatch):
    """비ASCII 논리 대상 id와 판본 id의 동률. 판본 id는 시험 전용으로 바꾼 계산 함수가 만든다."""
    original = vid.version_id
    marks = {"k1": "ｱ", "k2": "\U0001f600", "k3": "가"}

    def fake(logical_id, jurisdiction, source_key, parallel_key, version_key):
        real = original(logical_id, jurisdiction, source_key, parallel_key, version_key)
        mark = marks.get(version_key)
        return real if mark is None else real[:4] + mark + real[4:]

    monkeypatch.setattr(vid, "version_id", fake)
    ids = ["law:가", "law:ｱ", "law:\U0001f600", "law:z"]
    items = [law_item(lid, "k1", valid_from="2031-01-01", source_key="s1") for lid in ids]
    items += [law_item("law:z", "k2", valid_from="2031-01-01", source_key="s2"),
              law_item("law:z", "k3", valid_from={"kind": "uncertain", "lo": "2031-01-01", "hi": "2031-02-01"},
                       source_key="s3")]
    cases.rec(pair.env, pair.sync, *items)
    monkeypatch.setattr(vid, "version_id", original)
    lite = pair.compare("list", {"mode": "as_of"})
    order = [r["logical_id"] for r in lite["items"] if r["row"] == "unit"]
    assert order == sorted(ids, key=lambda s: s.encode("utf-8"))
    pair.compare("timeline", {"mode": "timeline", "axis": "valid_from"}, limit=1)
    pair.compare("history", {"mode": "history", "direction": "desc"}, limit=1)


def test_qt12_locator_round_trip_on_both(pair, monkeypatch):
    from opencrab.mcp import tools

    cases.rec(pair.env, pair.sync, law_item("law:L:1", "a", body="locator body"))
    resp = pair.compare("hist", {"mode": "history"})
    loc = resp["items"][0]["body_locator"]
    monkeypatch.setattr(tools, "_current_read_scope", lambda ctx: frozenset({"p1"}))
    for ctx in [pair.env.context()] + [m.context() for m in pair.mirrors]:
        monkeypatch.setattr(tools, "_get_context", lambda c=ctx: c)
        with principal_scope(pair.env.principal):
            assert tools.ontology_get_source_range(loc, 0, 7)["text"] == "locator"


def test_qt10_recreate_detected_only_with_incarnation(pair):
    """PostgreSQL U5 형태는 같은 이름 팩 재생성을 잡는다. 지금 배치 형태는 잡지 못하는 대조군이다."""
    from sqlalchemy import text

    cases.rec(pair.env, pair.sync, law_item("law:C:1", "a"), law_item("law:C:2", "a"))
    now, u5 = pair.mirrors
    firsts = {id(m): pair.pg_call(m, mode="as_of", limit=1) for m in pair.mirrors}
    for m in pair.mirrors:
        with m.engine.begin() as conn:
            conn.execute(text(f'DELETE FROM "{m.schema}".packs WHERE pack_id = :p'), {"p": "p1"})
            extra = ", incarnation" if m.incarnation else ""
            value = ", :i" if m.incarnation else ""
            conn.execute(text(f'INSERT INTO "{m.schema}".packs (pack_id, owner_id, visibility, status{extra}) '
                              f"VALUES (:p, :o, 'private', 'ready'{value})"),
                         {"p": "p1", "o": pair.env.user_id, "i": "f" * 32})
    assert pair.pg_call(u5, cursor=firsts[id(u5)]["next_cursor"], limit=1) == {
        "error": "cursor_stale", "detail": "pack_changed"}
    assert "error" not in pair.pg_call(now, cursor=firsts[id(now)]["next_cursor"], limit=1)


def test_postgres_without_version_tables_is_unavailable(pair):
    """판본 표가 없는 PostgreSQL(운영 배치, S-13)은 세 모드 모두 ``version_read_unavailable``다."""
    from sqlalchemy import text

    from opencrab.versions import schema as vschema

    m = pair.mirrors[1]
    with m.engine.begin() as conn:
        for table in vschema.TABLES:
            conn.execute(text(f'DROP TABLE IF EXISTS "{m.schema}".{table} CASCADE'))
    for args in ({"mode": "as_of"}, {"mode": "history"}, {"mode": "timeline", "axis": "recorded"}):
        resp = pair.pg_call(m, **args)
        assert resp["error"] == "version_read_unavailable", resp
