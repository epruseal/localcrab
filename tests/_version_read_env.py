"""판본 읽기 시험 환경(#840, #809 R1).

판본 쓰기 시험 환경(``_version_env``) 위에서 실제 ``dispatch_tool``로 ``ontology_versions``를 부른다.
질의 시작 시각은 고정한다. 그래서 두 백엔드의 응답을 그대로 비교할 수 있다. 합성 자료만 쓴다.
"""

from __future__ import annotations

from typing import Any

import pytest

from opencrab.auth import Principal, principal_scope
from opencrab.versions import coords
from tests._version_env import VersionEnv

# 질의 시작 시각(2030-01-01T00:00:00Z). 모든 시험 자료의 기록 시각보다 늦다.
FIXED_NOW_US = 1_893_456_000_000_000


def fix_clock(monkeypatch, us: int = FIXED_NOW_US) -> None:
    monkeypatch.setattr(coords, "now_us", lambda: us)


class ReadEnv(VersionEnv):
    """쓰기는 늘 SQLite에 한다. ``mirror``가 있으면 읽기는 PostgreSQL 대역에서 한다.

    PostgreSQL 백엔드는 호출마다 SQLite 상태를 대역으로 옮긴 뒤 읽는다(트랜잭션 하나로 옮기므로 읽는 쪽은
    쓰기 전이나 뒤 하나만 본다). 읽기 도중 주입한 쓰기는 ``synced()``로 옮긴다.
    """

    mirror: Any = None

    def __init__(self, d, monkeypatch, **kw: Any) -> None:
        super().__init__(d, monkeypatch, **kw)
        self.monkeypatch = monkeypatch
        fix_clock(monkeypatch)

    @property
    def backend(self) -> str:
        return "sqlite" if self.mirror is None else "postgres"

    def context(self) -> dict[str, Any]:
        if self.mirror is not None:
            self.mirror.sync()
            return self.mirror.context()
        return {"neo4j": self.graph, "mongo": self.docs, "chroma": self.vec, "sql": self.sql}

    def synced(self) -> None:
        """읽기 도중 SQLite에 주입한 쓰기를 PostgreSQL 대역에 따로 커밋한다."""
        if self.mirror is not None:
            self.mirror.sync()

    def shutdown(self) -> None:
        """대역 스키마와 저장소를 닫는다. ``close()``는 ``reopen()``이 쓰므로 대역을 남긴다."""
        if self.mirror is not None:
            self.mirror.close()
            self.mirror = None
        self.close()

    def call(self, principal: Principal | None = None, **args: Any) -> dict[str, Any]:
        from opencrab.mcp import tools

        self.monkeypatch.setattr(tools, "_get_context", self.context)
        with principal_scope(principal or self.principal):
            return tools.dispatch_tool("ontology_versions", args)

    def walk(self, limit: int, principal: Principal | None = None, **args: Any) -> tuple[list[dict], list[dict]]:
        """커서로 끝까지 읽는다. (모든 행, 페이지 응답 목록)."""
        pages = [self.call(principal, limit=limit, **args)]
        while "error" not in pages[-1] and pages[-1]["next_cursor"] is not None:
            pages.append(self.call(principal, cursor=pages[-1]["next_cursor"], limit=limit))
        rows = [row for p in pages if "error" not in p for row in p["items"]]
        return rows, pages


def backend_params() -> list[Any]:
    """두 백엔드 매개변수. PostgreSQL은 ``OPENCRAB_PG_TEST_URL``이 있을 때만 돈다(Q-T12)."""
    from tests._version_read_pg import PG_URL

    return [pytest.param("sqlite"),
            pytest.param("postgres", marks=pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set"))]


def open_env(tmp_path, monkeypatch, backend: str) -> ReadEnv:
    env = ReadEnv(tmp_path / "store", monkeypatch)
    if backend == "postgres":
        from tests._version_read_pg import PgMirror

        env.mirror = PgMirror(env, incarnation=True)
    return env


def ver(env: VersionEnv, out: dict[str, Any], i: int = 0) -> str:
    return out["items"][i]["version_id"]
