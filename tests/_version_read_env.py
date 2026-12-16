"""판본 읽기 시험 환경(#840, #809 R1).

판본 쓰기 시험 환경(``_version_env``) 위에서 실제 ``dispatch_tool``로 ``ontology_versions``를 부른다.
질의 시작 시각은 고정한다. 그래서 두 백엔드의 응답을 그대로 비교할 수 있다. 합성 자료만 쓴다.
"""

from __future__ import annotations

from typing import Any

from opencrab.auth import Principal, principal_scope
from opencrab.versions import coords
from tests._version_env import VersionEnv

# 질의 시작 시각(2030-01-01T00:00:00Z). 모든 시험 자료의 기록 시각보다 늦다.
FIXED_NOW_US = 1_893_456_000_000_000


def fix_clock(monkeypatch, us: int = FIXED_NOW_US) -> None:
    monkeypatch.setattr(coords, "now_us", lambda: us)


class ReadEnv(VersionEnv):
    def __init__(self, d, monkeypatch, **kw: Any) -> None:
        super().__init__(d, monkeypatch, **kw)
        self.monkeypatch = monkeypatch
        fix_clock(monkeypatch)

    def context(self) -> dict[str, Any]:
        return {"neo4j": self.graph, "mongo": self.docs, "chroma": self.vec, "sql": self.sql}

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


def ver(env: VersionEnv, out: dict[str, Any], i: int = 0) -> str:
    return out["items"][i]["version_id"]
