"""판본 읽기 인자 검사와 도구 등록 시험(#840, #809 계약 Q-T16, 설계 14절).

순수 인자 오류는 저장소를 열지 않는다. 상태 의존 오류는 선행 조회만 읽고 결과 페이지와 확장 질의를
읽지 않는다. 실행기가 남긴 질의 꼬리표로 확인한다.
"""

from __future__ import annotations

import pytest

from opencrab.auth import principal_scope
from opencrab.mcp import tools
from opencrab.mcp.tools import TOOLS, ToolArgumentError
from opencrab.mcp.tools._registry import _REGISTRY
from opencrab.versions import cursor as vcursor
from opencrab.versions import read_args, read_tx
from tests import _version_read_cases as cases
from tests._version_env import law_item
from tests._version_read_env import ReadEnv


def nosync() -> None:
    return None


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = ReadEnv(tmp_path / "store", monkeypatch)
    yield e
    e.close()


@pytest.fixture
def tags(monkeypatch):
    seen: list[str] = []
    opened: list[bool] = []
    original_rows = read_tx.Reader.rows
    original_open = read_tx.open_reader

    def rows(self, tag, sql, params=None):
        seen.append(tag)
        return original_rows(self, tag, sql, params)

    def open_reader(**kw):
        opened.append(True)
        return original_open(**kw)

    monkeypatch.setattr(read_tx.Reader, "rows", rows)
    monkeypatch.setattr(read_tx, "open_reader", open_reader)
    return seen, opened


PURE = [
    ({}, "mode_required"),
    ({"mode": "now"}, "invalid_mode"),
    ({"mode": "history", "valid_at": "2026-01-01"}, "argument_not_allowed_for_mode"),
    ({"mode": "as_of", "axis": "event"}, "argument_not_allowed_for_mode"),
    ({"mode": "timeline", "axis": "event", "expand": "none"}, "argument_not_allowed_for_mode"),
    ({"mode": "as_of", "direction": "asc"}, "argument_not_allowed_for_mode"),
    ({"mode": "as_of", "valid_at": "2026-01-01", "valid_window": {"*": {"from": "a", "to": "b"}}},
     "conflicting_coordinates"),
    ({"mode": "as_of", "known_at": "2026-01-01T00:00:00Z", "known_seq": 1, "epoch": "e"},
     "conflicting_coordinates"),
    ({"mode": "as_of", "known_seq": 1}, "conflicting_coordinates"),
    ({"mode": "as_of", "epoch": "e"}, "conflicting_coordinates"),
    ({"mode": "timeline"}, "axis_required"),
    ({"mode": "timeline", "axis": "space"}, "invalid_axis"),
    ({"mode": "as_of", "valid_at": "2026-07-01T00:00:00"}, "time_zone_required"),
    ({"mode": "timeline", "axis": "event", "range": {"from": "2026-07-01"}}, "time_zone_required"),
    ({"mode": "as_of", "valid_at": "July 1"}, "invalid_time_value"),
    ({"mode": "as_of", "known_at": "2026-03-05"}, "invalid_time_value"),
    ({"mode": "timeline", "axis": "event", "range": {"from": "2026-07-01", "time_zone": "Mars/Base"}},
     "invalid_time_zone"),
    ({"mode": "timeline", "axis": "event", "range": {"from": "2026-07-02T00:00:00Z", "to": "2026-07-01T00:00:00Z"}},
     "invalid_range"),
    ({"mode": "as_of", "valid_window": {"*": {"from": "2026-07-02T00:00:00.000000Z",
                                              "to": "2026-07-01T00:00:00.000000Z"}}}, "invalid_range"),
    ({"mode": "as_of", "known_seq": -1, "epoch": "e"}, "invalid_known_seq"),
    ({"mode": "as_of", "limit": 0}, "invalid_limit"),
    ({"mode": "as_of", "limit": read_args.MAX_LIMIT + 1}, "invalid_limit"),
    ({"mode": "as_of", "limit": "5"}, "invalid_limit"),
    ({"cursor": "not-a-cursor"}, "invalid_cursor"),
    ({"cursor": vcursor.encode({"mode": "as_of"})}, "invalid_cursor"),
    ({"cursor": "abc", "mode": "as_of"}, "cursor_with_arguments"),
    ({"mode": "history", "pack_ids": ["p" * 1000 + str(i) for i in range(200)]}, "request_too_large"),
    # 상한은 UTF-8 바이트다. 문자 수로는 상한 아래인 비ASCII 요청도 거부한다.
    ({"mode": "history", "logical_ids": ["\uac00" * 200 + f"{i:06d}" for i in range(300)]}, "request_too_large"),
    ({"mode": "history", "logical_ids": []}, "invalid_argument"),
    ({"mode": "as_of", "source_keys": []}, "invalid_argument"),
    ({"mode": "history", "logical_ids": ["law:L:1\x00x"]}, "invalid_argument"),
    ({"mode": "as_of", "valid_at": "0001-01-01T00:00:00+01:00"}, "invalid_time_value"),
    ({"mode": "as_of", "valid_at": "9999-12-31T23:59:59.999999Z"}, "invalid_time_value"),
]


# #1148: ``dispatch_tool`` refuses these values with the schema of the tool, before the function runs.
SCHEMA_FIRST = [
    {"mode": "now"}, {"mode": "timeline", "axis": "space"}, {"mode": "as_of", "known_seq": -1, "epoch": "e"},
    {"mode": "as_of", "limit": 0}, {"mode": "as_of", "limit": "5"},
]


@pytest.mark.parametrize(("args", "error"), PURE)
def test_qt16_pure_argument_errors_read_nothing(env, tags, args, error):
    if args in SCHEMA_FIRST:
        with pytest.raises(ToolArgumentError, match="must be"):
            env.call(**args)
        with principal_scope(env.principal):  # The function keeps its own rule.
            resp = tools.ontology_versions(**args)
    else:
        resp = env.call(**args)
    assert resp["error"] == error and isinstance(resp["detail"], str)
    seen, opened = tags
    assert seen == [] and opened == []


def _state_cases(env):
    cases.rec(env, nosync, cases.zone_item("law:Z:1", "Pacific/Apia", version_key="a", valid_from="2010-01-01"),
              cases.zone_item("law:Z:2", "America/Havana", version_key="a", valid_from="2010-01-01",
                              jurisdiction="CU"),
              law_item("law:L:1", "a"))
    ep = cases.epoch(env)
    first = env.call(mode="history", limit=1)
    with env.shared.unit_of_work() as conn:
        conn.execute("UPDATE record_clock SET epoch = 'restored-line' WHERE id = 1")
    return ep, first


def test_qt16_state_dependent_errors_read_only_preliminaries(env, tags):
    old_epoch, first = _state_cases(env)
    seen, _opened = tags
    expect = [
        ({"mode": "as_of", "known_seq": 1, "epoch": old_epoch}, "epoch_mismatch"),
        ({"mode": "as_of", "known_seq": 99, "epoch": "restored-line"}, "known_seq_in_future"),
        ({"mode": "as_of", "known_at": "2099-01-01T00:00:00Z"}, "known_at_in_future"),
        ({"mode": "as_of", "valid_at": "2011-12-30", "pack_ids": ["p1"]}, "time_nonexistent"),
        ({"mode": "as_of", "valid_window": {"Asia/Seoul": {"from": "2026-01-01T00:00:00.000000Z",
                                                           "to": "2026-01-02T00:00:00.000000Z"}}},
         "valid_window_zone_missing"),
        ({"cursor": first["next_cursor"]}, "cursor_stale"),
    ]
    for args, error in expect:
        seen.clear()
        resp = env.call(**args)
        assert resp["error"] == error, (args, resp)
        assert seen and not any(t.startswith("page:") or t == "total" for t in seen), (error, seen)


def test_qt16_ambiguous_midnight_reads_only_preliminaries(env, tags):
    cases.rec(env, nosync, cases.zone_item("law:Z:2", "America/Havana", version_key="a", valid_from="2010-01-01",
                                           jurisdiction="CU"))
    seen, _ = tags
    seen.clear()
    assert env.call(mode="as_of", valid_at="2020-11-01")["error"] == "time_zone_ambiguous"
    assert not any(t.startswith("page:") or t == "total" for t in seen)


def test_qt16_unavailable_store(tmp_path, monkeypatch, tags):
    bare = ReadEnv(tmp_path / "bare", monkeypatch, install=False)
    try:
        resp = bare.call(mode="as_of")
        assert resp["error"] == "version_read_unavailable"
        seen, _ = tags
        assert seen == []
    finally:
        bare.close()


def test_dispatch_cursor_rules(env):
    cases.rec(env, nosync, law_item("law:L:1", "a"), law_item("law:L:2", "a"))
    first = env.call(mode="as_of", limit=1)
    assert first["next_cursor"]
    alone = env.call(cursor=first["next_cursor"])
    with_limit = env.call(cursor=first["next_cursor"], limit=1)
    # 커서는 limit을 싣지 않는다. 커서만 주면 기본 limit으로 나머지를 읽는다.
    assert alone["items"][:len(with_limit["items"])] == with_limit["items"] and alone["mode"] == "as_of"
    assert len(alone["items"]) > len(with_limit["items"]) and alone["next_cursor"] is None
    assert env.call(cursor=first["next_cursor"], mode="as_of")["error"] == "cursor_with_arguments"
    assert env.call(cursor=first["next_cursor"], valid_at="2026-01-01")["error"] == "cursor_with_arguments"
    assert env.call(limit=3)["error"] == "mode_required"
    # 명시적 null은 생략과 같다(기존 도구와 같은 관례).
    assert env.call(mode="as_of", valid_at=None)["total"] == 2
    with pytest.raises(ToolArgumentError):
        env.call(mode="as_of", unknown_arg=1)


def _forge(token: str, **changes):
    body = vcursor.decode(token)
    body.pop("format")
    for key, value in changes.items():
        if key.startswith("args."):
            name = key[5:]
            if value is _DROP:
                body["args"].pop(name)
            else:
                body["args"][name] = value
        else:
            body[key] = value
    return vcursor.encode(body)


_DROP = object()


def test_qt16_forged_cursor_is_invalid_and_reads_nothing(env, tags):
    """9.1절. 형식이 깨진 커서는 저장소를 열기 전에 ``invalid_cursor``다."""
    cases.rec(env, nosync, law_item("law:L:1", "a"), law_item("law:L:2", "a"),
              law_item("law:L:3", "a"))
    as_of = env.call(mode="as_of", limit=1)["next_cursor"]
    hist = env.call(mode="history", limit=1)["next_cursor"]
    tl = env.call(mode="timeline", axis="valid_from", limit=1)["next_cursor"]
    assert as_of and hist and tl
    forged = [
        _forge(as_of, last=[1, 2, 3]),
        _forge(as_of, **{"args.logical_ids": 5}),
        _forge(as_of, **{"args.pack_family": 7}),
        _forge(as_of, mode="timeline"),
        _forge(as_of, valid_at={"original": None}),
        _forge(as_of, query_started_us=10 ** 30),
        _forge(hist, last=[1, "v"]),
        _forge(hist, **{"args.direction": "sideways"}),
        _forge(tl, **{"args.axis": _DROP}),
        _forge(tl, last=["known"]),
        _forge(tl, last=["other", 1, 2, "v"]),
        "!!!!" + tl,
        tl + "=",
        tl[:-2],
    ]
    seen, opened = tags
    seen.clear()
    opened.clear()
    for token in forged:
        assert env.call(cursor=token) == {"error": "invalid_cursor", "detail": "the cursor is malformed"}, token
    assert seen == [] and opened == []
    # 고치지 않은 커서는 그대로 이어 읽는다.
    assert "error" not in env.call(cursor=tl)


def test_tool_schema_golden():
    entry = next(t for t in TOOLS if t["name"] == "ontology_versions")
    schema = entry["inputSchema"]
    assert schema["required"] == []
    assert sorted(schema["properties"]) == sorted(read_args.ARG_NAMES)
    details = _REGISTRY["ontology_versions"].details
    assert "valid in its period" in details and "legal applicability" in details


def test_request_limit_admits_full_zone_window():
    from opencrab.versions.timevalue import _zone_names

    zones = sorted(_zone_names())
    window = {z: {"from": "2026-01-01T00:00:00.000000Z", "to": "2026-01-02T00:00:00.000000Z"} for z in zones}
    req = read_args.normalize({"mode": "as_of", "valid_window": window})
    assert len(req.args["valid_window"]) == len(zones)
