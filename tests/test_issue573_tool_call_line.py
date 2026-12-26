"""#573: 도구 호출마다 시간과 단계별 합을 한 줄로 남긴다. 답과 예외는 그대로다.

저장소와 입구는 진짜이고 자료는 지어낸 것이다.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import sqlite3
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from opencrab.auth import principal_scope
from opencrab.locking import LifetimeLockWaitCancelledError, WriteLockWaitCancelledError
from opencrab.mcp import tools
from opencrab.mcp.server import MCPServer
from opencrab.mcp.tools._registry import _REGISTRY
from opencrab.observability import tool_calls
from opencrab.observability.search_trace import Trace, active, observe, span
from scripts import tool_call_times
from tests._version_env import OTHER, PACK
from tests._version_search_env import SearchEnv
from tests.test_issue932_http_shutdown import embedding, serve  # noqa: F401 -- fixtures
from tests.test_mcp_protocol_2026 import MODERN_META

needs_fts = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                               reason="FTS5 contentless_delete needs SQLite 3.43 or newer")
MARK = "표지낱말573"
LINE = re.compile(
    r"(?:error=[a-z_]+ )?tool_call id=\d+ at=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ tool=\S+ seconds=\d+\.\d{3} "
    r"status=(ok|tool_error|rejected|cancelled|exception) results=(\d+|-) warnings=\d+ phases=\S+"
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = SearchEnv(tmp_path / "s", monkeypatch, install=False)
    for n in range(3):
        e.seed_source(f"src:p{n}", f"{MARK} 기한 {n}", node_id=f"x{n}")
    for n in range(6):
        e.seed_source(f"src:o{n}", f"{MARK} 기한과 다른 이야기 {n}", pack=OTHER, node_id=f"o{n}")
    monkeypatch.setattr(tools, "_get_context", e.context)
    yield e
    e.close()


@pytest.fixture
def lines(caplog):
    caplog.set_level(logging.INFO, logger=tool_calls.logger.name)

    def read() -> list[dict[str, str]]:
        found = [r.getMessage() for r in caplog.records if r.name == tool_calls.logger.name]
        assert all(LINE.fullmatch(line) for line in found), found
        return [dict(part.split("=", 1) for part in line.split() if part != "tool_call") for line in found]

    return read


def _send(env: SearchEnv, era: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {"name": name, "arguments": arguments}
    if era == "modern":
        params["_meta"] = MODERN_META
    with principal_scope(env.principal):
        return MCPServer().handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})


def _replace(monkeypatch, fn) -> None:
    monkeypatch.setitem(_REGISTRY, "ontology_query", dataclasses.replace(_REGISTRY["ontology_query"], fn=fn))


def _raises(exc: BaseException):
    def run(*args, **kwargs):
        raise exc

    return run


@needs_fts
@pytest.mark.parametrize("era", ["legacy", "modern"])
def test_each_call_leaves_one_line_with_its_status(env, lines, monkeypatch, era):
    ask = {"question": MARK}
    answer = _send(env, era, "ontology_query", ask)["result"]
    total = json.loads(answer["content"][0]["text"])["total"]
    assert total > 0
    _send(env, era, "ontology_query", {**ask, MARK: 1})
    _send(env, era, "ontology_query", {**ask, "subject_id": MARK})
    _send(env, era, MARK, ask)
    for fn in (lambda **kw: {"error": MARK}, _raises(ValueError(MARK)), _raises(WriteLockWaitCancelledError(MARK)),
               _raises(LifetimeLockWaitCancelledError(MARK))):
        _replace(monkeypatch, fn)
        _send(env, era, "ontology_query", ask)
    got = [(line["tool"], line["status"], line["results"]) for line in lines()]
    assert got == [
        ("ontology_query", "ok", str(total)),
        ("ontology_query", "rejected", "-"),
        ("ontology_query", "rejected", "-"),
        ("unknown", "rejected", "-"),
        ("ontology_query", "tool_error", "-"),
        ("ontology_query", "exception", "-"),
        ("ontology_query", "cancelled", "-"),
        ("ontology_query", "cancelled", "-"),
    ]
    numbers = [int(line["id"]) for line in lines()]
    assert numbers == list(range(numbers[0], numbers[0] + len(numbers)))


@needs_fts
def test_a_cancelled_call_is_logged_and_still_cancelled(env, lines, monkeypatch):
    stopped = KeyboardInterrupt()
    _replace(monkeypatch, _raises(stopped))
    with principal_scope(env.principal), pytest.raises(KeyboardInterrupt) as caught:
        tools.dispatch_tool("ontology_query", {"question": MARK})
    assert caught.value is stopped
    assert [line["status"] for line in lines()] == ["cancelled"]


@needs_fts
def test_a_cancel_that_the_tool_answers_is_a_cancel(env, lines, monkeypatch):
    """판본 쓰기는 잠금의 취소를 오류 답으로 바꾼다."""
    monkeypatch.setattr(tools, "_planned_write_lock", _raises(WriteLockWaitCancelledError(MARK)))
    batch = {"pack_id": PACK, "items": []}
    with principal_scope(env.principal):
        assert "error" in tools.dispatch_tool("ontology_record_versions", {"batch": batch})
        monkeypatch.setattr(tools, "_planned_write_lock", _raises(ValueError(MARK)))
        assert "error" in tools.dispatch_tool("ontology_record_versions", {"batch": batch})
    assert [line["status"] for line in lines()] == ["cancelled", "tool_error"]


@needs_fts
@pytest.mark.parametrize(("auto_pack", "searches"), [(False, 1), (True, 2)])
def test_the_line_counts_the_searches_and_leaves_the_answer(env, lines, caplog, auto_pack, searches):
    def ask() -> str:
        return json.dumps(env.query(MARK, pack_ids=None, auto_pack=auto_pack), ensure_ascii=False)

    first = ask()
    (line,) = lines()
    caplog.set_level(logging.WARNING, logger=tool_calls.logger.name)
    assert ask() == first
    assert len(lines()) == 1
    phases = dict(part.rsplit(":", 1) for part in line["phases"].split(","))
    counts = {name: int(spent.split("x")[1]) for name, spent in phases.items()}
    assert counts["query"] == 1
    assert counts["query.vector"] == counts["query.bm25"] == counts["query.fts"] == searches
    assert float(phases["query.vector"].split("x")[0]) <= float(line["seconds"])


@needs_fts
def test_the_line_holds_no_text_pack_or_id(env, lines, caplog):
    env.query(MARK, pack_ids=[PACK, MARK])
    env.query(MARK, pack_ids=None, auto_pack=True)
    env.rest(MARK)
    assert len(lines()) == 3
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == tool_calls.logger.name)
    for secret in (MARK, PACK, OTHER, "src:", "x0", "o0", env.principal.user_id):
        assert secret not in text


@needs_fts
def test_the_rest_query_leaves_the_same_line(env, lines, monkeypatch):
    import apps.api.main as api
    from opencrab.services import result_caps

    total = env.rest(MARK)["total"]
    with pytest.raises(HTTPException):
        env.rest(MARK, valid_at="어제")
    # 깊은 행이 있는 답은 미리 직렬화되어 나간다(#1010). 그래도 결과를 센다.
    deep: dict[str, Any] = {}
    for _ in range(95):
        deep = {"a": deep}
    monkeypatch.setattr(result_caps, "apply_response_budget", lambda response, **kw: {**response, "deep": deep})
    assert isinstance(env.rest(MARK), api.Response)
    for code in (400, 503):
        monkeypatch.setattr(api, "_answer_query", _fails(code))
        with pytest.raises(HTTPException):
            env.rest(MARK)
    assert [(line["tool"], line["status"], line["results"]) for line in lines()] == [
        ("rest.query", "ok", str(total)), ("rest.query", "rejected", "-"), ("rest.query", "ok", str(total)),
        ("rest.query", "rejected", "-"), ("rest.query", "tool_error", "-"),
    ]


def _fails(code: int):
    def run(*args):
        raise HTTPException(status_code=code, detail=MARK)

    return run


def test_a_failed_log_changes_neither_the_answer_nor_the_error():
    class Broken(logging.Handler):
        def emit(self, record):
            raise OSError("기록 실패")

    handler, level = Broken(), tool_calls.logger.level
    tool_calls.logger.addHandler(handler)
    tool_calls.logger.setLevel(logging.INFO)
    answer, error = {"results": []}, ValueError(MARK)
    try:
        assert tool_calls.timed_call("t", lambda: answer) is answer
        with pytest.raises(ValueError, match=MARK) as caught:
            tool_calls.timed_call("t", lambda: _raises(error)())
    finally:
        tool_calls.logger.removeHandler(handler)
        tool_calls.logger.setLevel(level)
    assert caught.value is error


def test_the_phases_add_up_by_name(lines):
    def call():
        with span("outer"):
            for _ in range(3):
                with span("inner"):
                    time.sleep(0.01)
        with pytest.raises(ValueError, match="x"), span("failed"):
            raise ValueError("x")
        return {"edges": [1, 2], "warnings": ["w"]}

    tool_calls.timed_call("t", call)
    (line,) = lines()
    assert (line["results"], line["warnings"]) == ("2", "1")
    phases = {name: spent.split("x") for name, spent in (p.split(":") for p in line["phases"].split(","))}
    assert {name: count for name, (_, count) in phases.items()} == {"inner": "3", "outer": "1", "failed": "1"}
    assert 0.03 <= float(phases["inner"][0]) <= float(phases["outer"][0]) <= float(line["seconds"])


def test_a_phase_that_was_missed_hides_the_phases(lines, monkeypatch):
    def call():
        with span("first"):
            pass
        monkeypatch.setattr(tool_calls.PhaseTotals, "emit", _raises(OSError()))
        with span("second"):
            return {}

    tool_calls.timed_call("t", call)
    assert [(line["status"], line["phases"]) for line in lines()] == [("ok", "-")]


@pytest.mark.parametrize("key", ["results", "nodes", "edges", "packs"])
def test_the_line_counts_the_list_of_the_answer_and_starts_in_utc(lines, key):
    before = datetime.now(UTC).replace(microsecond=0)
    tool_calls.timed_call("t", lambda: {"total": 9, key: [1, 2, 3]})
    (line,) = lines()
    assert line["results"] == "3"
    assert before <= datetime.fromisoformat(line["at"]) <= datetime.now(UTC)


def test_a_higher_log_level_measures_nothing(caplog):
    caplog.set_level(logging.WARNING, logger=tool_calls.logger.name)
    assert tool_calls.timed_call("t", active) is None
    caplog.set_level(logging.INFO, logger=tool_calls.logger.name)
    assert tool_calls.timed_call("t", active) is not None


def test_an_observer_already_in_place_keeps_the_phases(lines):
    def call():
        with span("inner"):
            return {}

    trace = Trace("r")
    with observe(trace):
        tool_calls.timed_call("t", call)
    assert [event["operation"] for event in trace.events] == ["inner", "inner"]
    assert [line["phases"] for line in lines()] == ["-"]


def test_the_http_server_writes_the_line_and_the_reader_reads_it(serve, capsys):  # noqa: F811
    server = serve()
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "ontology_list_nodes", "arguments": {}}}
    assert server.post(body)[0] == 200
    assert server.post({**body, "params": {"name": MARK}})[0] == 200
    server.until(lambda: server.text().count("tool_call id=") == 2, "lines")
    assert tool_call_times.main([str(server.log)]) == 0
    printed = capsys.readouterr().out.splitlines()
    assert sorted(row.split()[:2] for row in printed[1:]) == [["ontology_list_nodes", "1"], ["unknown", "1"]]


@needs_fts
@pytest.mark.parametrize("era", ["legacy", "modern"])
def test_the_line_names_an_error_that_the_code_named(env, lines, caplog, era):
    """이름은 줄에 남고, 문장으로 된 오류는 남지 않는다. 답의 글은 그대로다(#1261)."""
    def answer(tool: str, arguments: dict[str, Any]) -> str:
        return _send(env, era, tool, arguments)["result"]["content"][0]["text"]

    bad = {"source_locator": {MARK: 1}, "offset_bytes": 0, "length_bytes": 1}
    assert json.loads(answer("ontology_get_source_range", bad)) == {"error": "invalid_source_locator"}
    assert json.loads(answer("ontology_versions", {}))["error"] == "mode_required"
    assert "error" in json.loads(answer("ontology_query", {"question": " "}))
    assert [(line["status"], line.get("error")) for line in lines()] == [
        ("tool_error", "invalid_source_locator"), ("tool_error", "mode_required"), ("tool_error", None),
    ]
    # 앞 판의 읽는 도구(#573)도 이름이 붙은 줄을 읽는다.
    old = re.compile(
        r"(?:^|[\s:])tool_call id=\d+ at=(?P<at>\S+) tool=(?P<tool>\S+) seconds=(?P<seconds>\d+\.\d{3}) "
        r"status=(?P<status>\S+) results=\S+ warnings=\d+ phases=\S+\n"
    )
    raw = [r.getMessage() + "\n" for r in caplog.records if r.name == tool_calls.logger.name]
    assert len(raw) == 3 and all(old.search(line) for line in raw)


def _line(at: str, tool: str, seconds: float, phases: str = "-", status: str = "ok") -> str:
    return (f"INFO:opencrab.observability.tool_calls:tool_call id=1 at={at} tool={tool} seconds={seconds:.3f} "
            f"status={status} results=1 warnings=0 phases={phases}\n")


def test_the_reader_shows_each_tool(tmp_path, capsys):
    log = tmp_path / "server.log"
    early, late = "2026-01-01T00:00:00Z", "2026-01-01T09:00:00Z"
    slow = "selection:0.100x1,query.vector:0.500x2,query.bm25:0.300x2,query:0.900x1"
    log.write_text(
        _line(early, "a", 9.0) + "INFO:other:tool_call\n"
        + "".join(_line(late, "a", n / 10, slow) for n in range(1, 21))
        + _line(late, "b", 0.5, status="tool_error") + _line(late, "b", 0.0, status="rejected")
        + _line(late, "b", 0.5, status="tool_error").replace("tool_call id", "error=not_here tool_call id")
        + _line(late, "b", 0.5).replace("tool_call id", "later=1 tool_call id")
        + _line(late, "c", 0.0, status="rejected") + _line(late, "b", 0.1, slow).rstrip("\n"),
        encoding="utf-8",
    )
    assert tool_call_times.main([str(log), "--since", "2026-01-01T09:00:00+00:00"]) == 0
    rows = [row.split() for row in capsys.readouterr().out.splitlines()[1:]]
    assert rows == [["a", "20", "1.050", "1.900", "query.vector", "0.500"],
                    ["b", "4", "0.500", "0.500", "-", "rejected=1", "tool_error=1", "tool_error(not_here)=1"],
                    ["c", "1", "-", "-", "-", "rejected=1"]]
    assert tool_call_times.main([str(log), "--since", "2027-01-01"]) == 1
    with pytest.raises(SystemExit) as refused:
        tool_call_times.main([str(log), "--since", "어제"])
    assert refused.value.code == 2
