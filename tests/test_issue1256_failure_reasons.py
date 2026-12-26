"""#1256, #1261: 401의 까닭, SQLite 오류의 종류와 도구가 답한 오류의 이름이 운영 기록에 남는다.

응답은 그대로다. ``tool_call`` 줄의 시험은 ``test_issue573_tool_call_line.py``에 있다.
"""
from __future__ import annotations

import ast
import logging
import re
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from opencrab.common.error_name import ErrorName
from opencrab.grammar.meanings import GrammarNameError
from opencrab.mcp import http_app as http_mod
from opencrab.observability import auth_log
from opencrab.observability.db_errors import safe_error_text
from opencrab.pack.prepared_write import PACK_REPLACED
from opencrab.services.result_caps import response_too_large_error
from opencrab.versions import entry
from opencrab.versions.coords import ReadError
from opencrab.versions.errors import VersionWriteError
from opencrab.versions.fork import VersionForkError
from tests.test_mcp_auth_unavailable import (
    _TOOLS_LIST,
    REPO_ROOT,
    _assert_unavailable,
    _Gate,
    _point_at,
    _post,
    _run,
    _until,
)
from tests.test_mcp_auth_unavailable import env as mcp  # noqa: F401 -- fixture
from tests.test_rest_auth_unavailable import env as rest  # noqa: F401 -- fixture

JUNK = "sentinel1256-junk"


@pytest.fixture(autouse=True)
def _all_levels(caplog):
    caplog.set_level(logging.DEBUG)


def _lines(caplog) -> list[tuple[str, str]]:
    """제품의 기록 가운데 토큰 확인의 줄. 어느 줄에도 보낸 값이 없다."""
    ours = [r for r in caplog.records if r.name.startswith("opencrab")]
    assert not any(JUNK in r.getMessage() for r in ours)
    return [(r.levelname, r.getMessage()) for r in ours if " token " in r.getMessage()]


def _refused_by_mcp(headers, *, query: str = "", allow_query: bool = False) -> None:
    client = TestClient(http_mod.create_app(allow_query_token=allow_query))
    answer = client.post(f"/mcp{query}", json=_TOOLS_LIST, headers=headers)
    assert (answer.status_code, answer.json()) == (401, {"detail": "Unauthorized"})
    assert answer.headers["www-authenticate"] == "Bearer"
    assert answer.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(("header", "reason"), [
    (None, "no_credential"),
    ("", "empty_token"), ("Bearer", "empty_token"), ("bearer   ", "empty_token"),
    (f"Basic {JUNK}", "bad_header"), (JUNK, "bad_header"),
    (f"Bearer {JUNK}", "unknown_token"),
])
@pytest.mark.parametrize("server", ["mcp", "rest"])
def test_each_401_leaves_its_reason(request, caplog, server, header, reason):
    env = request.getfixturevalue(server)
    headers = {} if header is None else {"Authorization": header}
    if server == "mcp":
        _refused_by_mcp(headers)
    else:
        answer = env.client.get("/api/manifest", headers=headers)
        assert (answer.status_code, answer.json()) == (401, {"detail": "Invalid or missing bearer token."})
        assert answer.headers["www-authenticate"] == "Bearer"
    assert _lines(caplog) == [("INFO", f"{server.upper()} token refused ({reason}); answering 401")]


@pytest.mark.parametrize(("headers", "query", "allowed", "reason"), [
    ({}, "?token=", True, "empty_token"),
    ({}, f"?token={JUNK}", True, "unknown_token"),
    ({}, f"?token={JUNK}", False, "no_credential"),
    ({"Authorization": "Basic x"}, "?token=", True, "bad_header"),
])
def test_a_query_token_counts_only_where_it_is_allowed(mcp, caplog, headers, query, allowed, reason):  # noqa: F811
    _refused_by_mcp(headers, query=query, allow_query=allowed)
    assert _lines(caplog)[-1] == ("INFO", f"MCP token refused ({reason}); answering 401")


def test_a_401_that_the_server_must_fix_is_a_warning(mcp, tmp_path, monkeypatch, caplog):  # noqa: F811
    with sqlite3.connect(mcp.db_path) as conn:
        conn.execute("DROP TABLE api_tokens")
    _refused_by_mcp(mcp.headers)
    empty = tmp_path / "empty"
    empty.mkdir()
    _point_at(empty, monkeypatch)
    _refused_by_mcp(mcp.headers)
    assert _lines(caplog) == [
        ("WARNING", "MCP token refused (lookup_failed: OperationalError [SQLITE_ERROR]); answering 401"),
        ("WARNING", "MCP token refused (no_store); answering 401"),
    ]


def test_a_repeated_reason_is_one_line_with_a_count(mcp, monkeypatch, caplog):  # noqa: F811
    now = [1000.0]
    monkeypatch.setattr(auth_log, "time", SimpleNamespace(monotonic=lambda: now[0]))
    _refused_by_mcp({"Authorization": "Basic x"})  # 다른 까닭은 따로 센다
    for seconds in (0, 20, 59.9, 60, 60, 130):
        now[0] = 1000.0 + seconds
        _refused_by_mcp({})
    assert [line for _, line in _lines(caplog)] == [
        "MCP token refused (bad_header); answering 401",
        "MCP token refused (no_credential); answering 401",
        "MCP token refused (no_credential); answering 401; 2 more since the last line",
        "MCP token refused (no_credential); answering 401; 1 more since the last line",
    ]


def test_a_request_that_got_a_503_is_not_a_401(mcp, monkeypatch, caplog):  # noqa: F811
    """조회가 시한 뒤에 모르는 토큰으로 끝나도, 요청은 이미 503을 받았다."""
    monkeypatch.setattr(http_mod, "_AUTH_DEADLINE_SECONDS", 0.2)
    gate = _Gate(monkeypatch)

    async def scenario(client):
        late = await _post(client, {"Authorization": f"Bearer {JUNK}"})
        gate.release.set()
        await _until(lambda: gate.active == 0, "the late lookup")
        gate.hold = False
        monkeypatch.setattr(http_mod, "_AUTH_DEADLINE_SECONDS", 30.0)
        return late, await _post(client, mcp.headers)  # 늦은 조회가 다 끝난 뒤에 답한다

    late, after = _run(scenario)
    _assert_unavailable(late)
    assert after.status_code == 200
    assert _lines(caplog) == [("WARNING", "MCP token check unavailable (deadline); answering 503")]


def test_a_failed_log_does_not_change_the_answer(mcp, monkeypatch):  # noqa: F811
    monkeypatch.setattr(http_mod._AUTH_LOG, "_logger", None)
    _refused_by_mcp({})


# ---------------------------------------------------------------------------
# SQLite 오류의 종류
# ---------------------------------------------------------------------------


def _busy(path):
    holder = sqlite3.connect(path)
    holder.execute("BEGIN IMMEDIATE")
    try:
        sqlite3.connect(path, timeout=0).execute("INSERT INTO t VALUES (1)")
    finally:
        holder.close()


def _full(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA max_page_count=2")
    conn.execute("INSERT INTO t VALUES (zeroblob(100000))")


def _readonly(path):
    sqlite3.connect(f"file:{path}?mode=ro", uri=True).execute("INSERT INTO t VALUES (1)")


def _not_a_db(path):
    path.write_bytes(b"not a database " * 100)
    sqlite3.connect(path).execute("SELECT * FROM t")


def _wrapped(path):
    with create_engine(f"sqlite:///file:{path}?mode=ro&uri=true").connect() as conn:
        conn.execute(text("INSERT INTO t VALUES (1)"))


@pytest.mark.parametrize(("fail", "expected"), [
    (_busy, "OperationalError [SQLITE_BUSY]"),
    (_full, "OperationalError [SQLITE_FULL]"),
    (_readonly, "OperationalError [SQLITE_READONLY]"),
    (_not_a_db, "DatabaseError [SQLITE_NOTADB]"),
    (_wrapped, "OperationalError [SQLITE_READONLY]"),
])
def test_the_text_names_the_kind_of_a_sqlite_error(tmp_path, fail, expected):
    path = tmp_path / "t.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v)")
    conn.close()
    with pytest.raises(Exception) as caught:  # noqa: PT011 -- the text is the check
        fail(path)
    assert safe_error_text(caught.value) == expected


def test_only_a_sqlite_error_gives_a_kind():
    class Unreadable(sqlite3.OperationalError):
        @property
        def sqlite_errorname(self):
            raise RuntimeError(JUNK)

    other = ValueError(JUNK)
    other.sqlite_errorname = JUNK
    assert safe_error_text(other) == "ValueError"
    assert safe_error_text(Unreadable(JUNK)) == "Unreadable"
    assert safe_error_text(sqlite3.OperationalError(JUNK)) == "OperationalError"


# ---------------------------------------------------------------------------
# 도구가 답한 오류의 이름
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("answer", [
    VersionWriteError("some_name").payload(), ReadError("some_name").payload(),
    VersionForkError("some_name", "").response(), GrammarNameError({}).payload(),
    entry.failure("mcp", ValueError()), response_too_large_error(), PACK_REPLACED,
], ids=lambda answer: str(answer["error"]))
def test_the_shared_error_answers_carry_the_mark(answer):
    assert isinstance(answer["error"], ErrorName)


def test_no_error_name_is_without_the_mark():
    """표지가 없는 이름은 기록에 남지 않는다. CLI의 출력은 도구의 답이 아니다."""
    bare = []
    for path in sorted((REPO_ROOT / "opencrab").rglob("*.py")):
        if path.name == "cli.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values, strict=True):
                if (isinstance(key, ast.Constant) and key.value == "error" and isinstance(value, ast.Constant)
                        and re.fullmatch(r"[a-z]+(_[a-z]+)+", str(value.value))):
                    bare.append(f"{path.name}:{value.lineno} {value.value}")
    assert bare == []
