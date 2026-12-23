"""저장소를 여러 개 여는 경계는 뒤쪽 생성이 실패하면 앞서 연 저장소를 역순으로 닫는다."""

from __future__ import annotations

import pytest


class TestCliStores:
    def test_make_stores_closes_earlier_stores_when_a_later_one_fails(
        self, tmp_path, monkeypatch
    ):
        """엣지: 뒤쪽 팩토리가 실패하면 앞서 연 스토어를 닫는다.

        실패 원자성이 없으면 벡터 생성이 실패할 때 앞서 연 graph 가 열린 채
        남는다."""
        from opencrab import cli as cli_mod
        from opencrab.config import Settings
        from opencrab.stores import factory as factory_mod
        from tests._data_folder import add_empty_content_files

        closed: list[str] = []

        class FakeGraph:
            def close(self):
                closed.append("graph")

        monkeypatch.setattr(factory_mod, "make_graph_store", lambda cfg: FakeGraph())
        monkeypatch.setattr(
            factory_mod,
            "make_vector_store",
            lambda cfg: (_ for _ in ()).throw(RuntimeError("vector boom")),
        )
        add_empty_content_files(tmp_path)
        cfg = Settings(LOCAL_DATA_DIR=str(tmp_path))
        with pytest.raises(RuntimeError, match="vector boom"):
            cli_mod._make_stores(cfg, graph=True, vector=True)
        assert closed == ["graph"], "앞서 연 스토어가 닫히지 않았다"


class TestRestContextFailureAtomicity:
    def test_rest_build_context_closes_earlier_stores(self, tmp_path, monkeypatch):
        """엣지: REST 컨텍스트 빌더도 뒤쪽 팩토리 실패 시 앞을 닫는다.

        MCP 와 CLI 는 각자 고정돼 있는데 REST 만 없었다."""
        pytest.importorskip("fastapi")
        import apps.api.main as api_main

        closed: list[str] = []

        class Fake:
            def __init__(self, name: str) -> None:
                self._name = name

            def close(self) -> None:
                closed.append(self._name)

        monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(api_main, "make_graph_store", lambda s: Fake("graph"))
        monkeypatch.setattr(api_main, "make_vector_store", lambda s: Fake("vector"))
        monkeypatch.setattr(
            api_main,
            "make_doc_store",
            lambda s: (_ for _ in ()).throw(RuntimeError("doc boom")),
        )
        with pytest.raises(RuntimeError, match="doc boom"):
            api_main._build_context()
        assert closed == ["vector", "graph"], f"정리 순서가 다르다: {closed}"


class TestContextBoundariesCoverEngineConstruction:
    def test_rest_closes_stores_when_context_assembly_fails(
        self, tmp_path, monkeypatch
    ):
        """REST 정리 경계가 컨텍스트 생성까지 덮는다.

        마지막 실패 가능 지점인 ApiContext 생성에 주입한다. 엔진 실패만 보면
        경계를 거기까지만 넓힌 불완전한 수정도 통과한다."""
        pytest.importorskip("fastapi")
        import apps.api.main as api_main

        closed: list[str] = []

        class Fake:
            def __init__(self, name: str) -> None:
                self._name = name

            def close(self) -> None:
                closed.append(self._name)

        monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
        for attr, name in (
            ("make_graph_store", "graph"),
            ("make_vector_store", "vector"),
            ("make_doc_store", "docs"),
            ("make_sql_store", "sql"),
        ):
            monkeypatch.setattr(
                api_main, attr, (lambda n: lambda s: Fake(n))(name)
            )
        monkeypatch.setattr(
            api_main,
            "ApiContext",
            lambda **kw: (_ for _ in ()).throw(RuntimeError("context boom")),
        )
        with pytest.raises(RuntimeError, match="context boom"):
            api_main._build_context()
        assert closed == ["sql", "docs", "vector", "graph"], (
            f"전량 역순 정리가 되지 않았다: {closed}"
        )

    def test_mcp_closes_stores_when_billing_hooks_fail(self, tmp_path, monkeypatch):
        """MCP 정리 경계가 마지막 생성 지점까지 덮는다.

        BillingHooks 는 컨텍스트 공개 직전의 마지막 실패 가능 지점이다. 엔진
        실패만 보면 BillingHooks 가 경계 밖인 구현도 통과한다."""
        import opencrab.billing.hooks as hooks_mod
        import opencrab.mcp.tools as tools_mod
        from opencrab.stores import factory as factory_mod

        closed: list[str] = []

        class Fake:
            def __init__(self, name: str) -> None:
                self._name = name

            def close(self) -> None:
                closed.append(self._name)

        monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(tools_mod, "_context", {})
        for attr, name in (
            ("make_graph_store", "graph"),
            ("make_vector_store", "vector"),
            ("make_doc_store", "docs"),
            ("make_sql_store", "sql"),
        ):
            monkeypatch.setattr(
                factory_mod, attr, (lambda n: lambda cfg: Fake(n))(name)
            )
        monkeypatch.setattr(
            factory_mod, "make_billing_sql_store", lambda cfg, sql: Fake("billing_sql")
        )
        monkeypatch.setattr(
            hooks_mod,
            "BillingHooks",
            lambda s: (_ for _ in ()).throw(RuntimeError("billing boom")),
        )
        with pytest.raises(RuntimeError, match="billing boom"):
            tools_mod._get_context()
        assert closed == ["billing_sql", "sql", "docs", "vector", "graph"], (
            f"전량 역순 정리가 되지 않았다: {closed}"
        )
