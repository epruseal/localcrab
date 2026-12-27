"""#585: name a family of packs with one value (``pack_family``).

Design: docs/issue-585-pack-family.md.

A family ``F`` covers every pack the caller can read whose id is ``F`` or
starts with ``F`` followed by ``-``, ``.`` or ``_``. The members are computed
from the caller's read scope only, so a query by family must return what the
same query by ``pack_ids`` over the same members returns, and a pack outside
the scope never joins a family.

The stores here are real SQLite stores. The scope predicate is SQL, and a mock
store would pass a query whose WHERE clause was deleted.
"""

from __future__ import annotations

import json
import re
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("fastapi")

from apps.api import main as api  # noqa: E402
from opencrab.auth import Principal, create_user, principal_scope  # noqa: E402
from opencrab.pack.ownership import create_pack, set_visibility  # noqa: E402
from opencrab.services import pack_selection  # noqa: E402
from tests._vec_helpers import build_vector_store  # noqa: E402

TERM = "zyxfamilyterm"
OTHER_TERM = "qwvotherterm"
FAMILY = "conv"
# Every pack alice owns. The first four are the members of FAMILY.
MEMBERS = ["conv", "conv-a", "conv.b", "conv_c"]
NON_MEMBERS = ["convx", "conversation-a", "other"]
FOREIGN_PRIVATE = "conv-secret"
FOREIGN_PUBLIC = "conv-shared"


def _node(world: dict[str, Any], pack_id: str, node_id: str, text: str) -> None:
    props = {"pack_id": pack_id, "node_id": node_id, "title": f"title {node_id}", "text": text}
    world["graph"].upsert_node("Document", node_id, dict(props), space_id="resource")
    world["docs"].upsert_node_doc("resource", "Document", node_id, dict(props))


def _build(tmp_path, *, with_foreign_private: bool) -> dict[str, Any]:
    from opencrab.stores.local_graph_store import LocalGraphStore
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
    from opencrab.stores.sql_store import SQLStore

    world: dict[str, Any] = {
        "vec": build_vector_store("sqlite-vec", tmp_path),
        "graph": LocalGraphStore(str(tmp_path / "graph.db")),
        "docs": LocalSQLDocStore(str(tmp_path / "doc.db")),
        "sql": SQLStore(f"sqlite:///{tmp_path / 'registry.db'}"),
    }
    sql = world["sql"]
    alice = Principal(user_id=create_user(sql, "Alice"), is_local=False, disabled=False)
    bob = Principal(user_id=create_user(sql, "Bob"), is_local=False, disabled=False)
    carol = Principal(user_id=create_user(sql, "Carol"), is_local=False, disabled=False)
    world.update(alice=alice, bob=bob, carol=carol)
    for pack_id in MEMBERS + NON_MEMBERS:
        create_pack(sql, alice.user_id, pack_id, title=f"pack {pack_id}")
        _node(world, pack_id, f"n-{pack_id}", f"body {TERM}")
    _node(world, "other", "n-other-only", f"body {OTHER_TERM}")
    create_pack(sql, carol.user_id, FOREIGN_PUBLIC, title="shared")
    set_visibility(sql, carol, FOREIGN_PUBLIC, "public-read")
    _node(world, FOREIGN_PUBLIC, f"n-{FOREIGN_PUBLIC}", f"body {TERM}")
    if with_foreign_private:
        create_pack(sql, bob.user_id, FOREIGN_PRIVATE, title="secret")
        _node(world, FOREIGN_PRIVATE, f"n-{FOREIGN_PRIVATE}", f"body {TERM}")
    return world


def _close(world: dict[str, Any]) -> None:
    for closer in (world["vec"].close, world["graph"].close, world["docs"].close):
        try:
            closer()
        except Exception:  # noqa: BLE001 -- a test may have closed it already
            pass
    world["sql"]._engine.dispose()


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENCRAB_BM25_DEBOUNCE", "0")
    w = _build(tmp_path, with_foreign_private=True)
    try:
        yield w
    finally:
        _close(w)


@pytest.fixture
def world_without_foreign(tmp_path, monkeypatch):
    path = tmp_path / "second"
    path.mkdir()
    monkeypatch.setenv("OPENCRAB_BM25_DEBOUNCE", "0")
    w = _build(path, with_foreign_private=False)
    try:
        yield w
    finally:
        _close(w)


def _mcp_ctx(world, monkeypatch):
    from opencrab.mcp import tools

    monkeypatch.setattr(tools, "_context", {})
    return tools._assemble_context(
        world["graph"], world["vec"], world["docs"], world["sql"], world["sql"]
    )


def _rest_ctx(world, monkeypatch):
    monkeypatch.setattr(api, "make_graph_store", lambda s: world["graph"])
    monkeypatch.setattr(api, "make_vector_store", lambda s: world["vec"])
    monkeypatch.setattr(api, "make_doc_store", lambda s: world["docs"])
    monkeypatch.setattr(api, "make_sql_store", lambda s: world["sql"])
    return api._build_context()


def _mcp_ask(ctx, principal, question, **kw):
    from opencrab.mcp import tools

    with principal_scope(principal), patch.object(tools, "_get_context", return_value=ctx):
        return tools.ontology_query(question=question, **kw)


def _rest_ask(ctx, principal, question, **kw):
    auth = api.AuthContext(user_id=principal.user_id, tier="free", principal=principal)
    try:
        return api.query_ontology(api.QueryRequest(question=question, **kw), auth, ctx)
    finally:
        ctx.records.close()  # the test closes the stores itself (#949)


def _ids(response) -> list[str]:
    """결과와, 글이 같아 접힌 구성원(#1303)."""
    return [each["node_id"] for r in response["results"]
            for each in (r, *r["metadata"].get("folded_duplicates", {}).get("members", []))]


def _readable_members(world) -> list[str]:
    return sorted(MEMBERS + [FOREIGN_PUBLIC])


# ---------------------------------------------------------------------------
# Membership rule (unit, no store)
# ---------------------------------------------------------------------------


class TestMembershipRule:
    SCOPE = frozenset(
        {"conv", "conv-a", "conv.b", "conv_c", "convx", "conversation-a", "other",
         "대화", "대화-1", "대화방"}
    )

    def _resolve(self, *, pack_ids=None, auto_pack=False, pack_family=None):
        return pack_selection.resolve_packs(pack_ids, auto_pack, False, scope=self.SCOPE, pack_family=pack_family)

    def test_exact_id_and_three_separators_are_members(self):
        sel = self._resolve(pack_family="conv")
        assert sel.effective_pack_ids == ["conv", "conv-a", "conv.b", "conv_c"]
        assert sel.warnings == []

    def test_prefix_without_separator_is_not_a_member(self):
        sel = self._resolve(pack_family="conv")
        assert "convx" not in sel.effective_pack_ids
        assert "conversation-a" not in sel.effective_pack_ids

    def test_non_ascii_ids_follow_the_same_rule(self):
        sel = self._resolve(pack_family="대화")
        assert sel.effective_pack_ids == ["대화", "대화-1"]

    def test_family_and_pack_ids_are_unioned(self):
        sel = self._resolve(pack_family="conv", pack_ids=["other"])
        assert sel.effective_pack_ids == ["conv", "conv-a", "conv.b", "conv_c", "other"]

    def test_empty_family_searches_nothing_and_warns(self):
        sel = self._resolve(pack_family="nosuchfamily")
        assert sel.effective_pack_ids == []
        assert [w.code for w in sel.warnings] == [pack_selection.PACK_FAMILY_EMPTY]

    def test_empty_family_with_out_of_scope_pack_ids_keeps_both_warnings(self):
        sel = self._resolve(pack_family="nosuchfamily", pack_ids=["absent"])
        assert sel.effective_pack_ids == []
        codes = {w.code for w in sel.warnings}
        assert codes == {pack_selection.PACK_FAMILY_EMPTY, pack_selection.PACK_IDS_OUT_OF_SCOPE}

    def test_empty_family_with_readable_pack_ids_searches_those(self):
        sel = self._resolve(pack_family="nosuchfamily", pack_ids=["other"])
        assert sel.effective_pack_ids == ["other"]
        # The family still matched nothing, even though pack_ids left something to search.
        assert [w.code for w in sel.warnings] == [pack_selection.PACK_FAMILY_EMPTY]
        assert sel.family_matched_nothing is True

    def test_family_with_members_did_not_match_nothing(self):
        assert self._resolve(pack_family="conv").family_matched_nothing is False
        assert self._resolve(pack_ids=["other"]).family_matched_nothing is False

    @pytest.mark.parametrize(
        ("family", "codes"),
        [
            ("conv", [pack_selection.PACK_FAMILY_OVERRIDE_AUTO]),
            ("nosuchfamily", [pack_selection.PACK_FAMILY_EMPTY,
                              pack_selection.PACK_FAMILY_OVERRIDE_AUTO]),
        ],
    )
    def test_family_turns_auto_pack_off(self, family, codes):
        sel = self._resolve(pack_family=family, auto_pack=True)
        assert sel.auto_pack_active is False
        # The warning names the argument actually given: no pack_ids warning here.
        assert [w.code for w in sel.warnings] == codes

    def test_no_family_keeps_the_whole_scope(self):
        sel = self._resolve()
        assert sel.effective_pack_ids == sorted(self.SCOPE)
        sel = self._resolve(pack_ids=[])
        assert sel.effective_pack_ids == sorted(self.SCOPE)

    @pytest.mark.parametrize("bad", ["", "conv-", "conv.", "conv_", 5, ["conv"], True])
    def test_invalid_family_is_rejected(self, bad):
        with pytest.raises(ValueError):
            self._resolve(pack_family=bad)

    def test_every_new_code_has_both_wordings(self):
        for code in (pack_selection.PACK_FAMILY_EMPTY, pack_selection.PACK_FAMILY_OVERRIDE_AUTO):
            warning = pack_selection.PackWarning(code)
            assert pack_selection.mcp_warning_text(warning)
            assert pack_selection.cli_warning_text(warning)


# ---------------------------------------------------------------------------
# MCP, against real stores
# ---------------------------------------------------------------------------


class TestMcpFamilyQuery:
    def test_family_equals_pack_ids_over_the_same_members(self, world, monkeypatch):
        ctx = _mcp_ctx(world, monkeypatch)
        family = _mcp_ask(ctx, world["alice"], TERM, pack_family=FAMILY)
        listed = _mcp_ask(ctx, world["alice"], TERM, pack_ids=_readable_members(world))
        assert family["results"], "no result; the comparison below would be vacuous"
        assert family["results"] == listed["results"]
        assert family["pack_filter"]["pack_ids"] == listed["pack_filter"]["pack_ids"]
        assert family["pack_filter"]["pack_family"] == FAMILY
        assert "pack_family" not in listed["pack_filter"]

    def test_members_and_only_members_are_searched(self, world, monkeypatch):
        ctx = _mcp_ctx(world, monkeypatch)
        got = set(_ids(_mcp_ask(ctx, world["alice"], TERM, pack_family=FAMILY, limit=25)))
        assert {f"n-{p}" for p in _readable_members(world)} <= got
        assert not got & {f"n-{p}" for p in NON_MEMBERS}

    def test_foreign_private_pack_never_joins_the_family(self, world, monkeypatch):
        ctx = _mcp_ctx(world, monkeypatch)
        alice = _mcp_ask(ctx, world["alice"], TERM, pack_family=FAMILY, limit=25)
        assert f"n-{FOREIGN_PRIVATE}" not in _ids(alice)
        assert FOREIGN_PRIVATE not in alice["pack_filter"]["pack_ids"]
        # Positive control: the owner's same query does reach it.
        bob = _mcp_ask(ctx, world["bob"], TERM, pack_family=FAMILY, limit=25)
        assert f"n-{FOREIGN_PRIVATE}" in _ids(bob)

    def test_foreign_private_pack_present_or_absent_selects_the_same(
        self, world, world_without_foreign, monkeypatch
    ):
        # The selection (pack_filter), the results with their order and scores, and
        # the warnings do not depend on someone else's private pack. #781: the BM25
        # statistics come from the searched packs, not from the whole index.
        # The one pack that alice can read with OTHER_TERM is "other". The foreign pack has more of it.
        for i in range(3):
            _node(world, FOREIGN_PRIVATE, f"n-secret-{i}", f"body {OTHER_TERM}")
        with_ctx = _mcp_ctx(world, monkeypatch)
        without_ctx = _mcp_ctx(world_without_foreign, monkeypatch)

        def pack_filter(response):
            # Each world has its own random default pack id. The whole scope has no list (#1068).
            found = response["pack_filter"]
            return {**found, "pack_ids": [re.sub(r"^default-.+", "default", p) for p in found["pack_ids"] or []]}

        # Only one readable pack has OTHER_TERM, so auto_pack prefers it (#1205).
        for term, chosen, kwargs in (
            (TERM, None, {"pack_family": FAMILY}),
            (TERM, None, {"pack_ids": _readable_members(world)}),
            (TERM, None, {"auto_pack": True}),
            (OTHER_TERM, "other", {"auto_pack": True}),
            (TERM, None, {}),
        ):
            with_resp = _mcp_ask(with_ctx, world["alice"], term, limit=25, **kwargs)
            without_resp = _mcp_ask(
                without_ctx, world_without_foreign["alice"], term, limit=25, **kwargs
            )
            assert with_resp["results"], kwargs
            assert with_resp["results"] == without_resp["results"], kwargs
            assert with_resp.get("warnings") == without_resp.get("warnings"), kwargs
            assert pack_filter(with_resp) == pack_filter(without_resp), kwargs
            assert with_resp.get("selected_packs") == without_resp.get("selected_packs"), kwargs
            if chosen is not None:
                assert with_resp["pack_filter"]["preferred_pack"] == chosen

    def test_foreign_public_pack_joins_the_family(self, world, monkeypatch):
        ctx = _mcp_ctx(world, monkeypatch)
        resp = _mcp_ask(ctx, world["alice"], TERM, pack_family=FAMILY, limit=25)
        assert FOREIGN_PUBLIC in resp["pack_filter"]["pack_ids"]
        assert f"n-{FOREIGN_PUBLIC}" in _ids(resp)

    def test_empty_family_does_not_widen_to_the_scope(self, world, monkeypatch):
        ctx = _mcp_ctx(world, monkeypatch)
        # Control: the term is readable in alice's scope.
        assert _ids(_mcp_ask(ctx, world["alice"], TERM))
        resp = _mcp_ask(ctx, world["alice"], TERM, pack_family="nosuchfamily")
        assert resp["results"] == []
        assert resp["pack_filter"]["pack_ids"] == []
        assert resp["pack_filter"]["warnings"] == [
            pack_selection.mcp_warning_text(
                pack_selection.PackWarning(pack_selection.PACK_FAMILY_EMPTY)
            )
        ]

    @pytest.mark.parametrize("provenance", [True, False])
    @pytest.mark.parametrize(("kwargs", "codes"), [
        ({"pack_family": "nosuchfamily"}, [pack_selection.PACK_FAMILY_EMPTY]),
        ({"pack_ids": ["conv", "nosuchpack"]}, [pack_selection.PACK_IDS_OUT_OF_SCOPE]),
        ({"pack_ids": ["conv", FOREIGN_PRIVATE]}, [pack_selection.PACK_IDS_OUT_OF_SCOPE]),
        ({"pack_ids": ["nosuchpack"], "pack_family": "nosuchfamily"},
         [pack_selection.PACK_IDS_OUT_OF_SCOPE, pack_selection.PACK_FAMILY_EMPTY]),
        ({"pack_ids": ["nosuchpack"], "limit": 5, "offset": 5}, [pack_selection.PACK_IDS_OUT_OF_SCOPE]),
        ({"pack_ids": ["conv"]}, []), ({"pack_family": FAMILY}, []), ({}, []),
    ])
    def test_a_wrong_pack_is_told_without_the_pack_filter(self, world, monkeypatch, provenance, kwargs, codes):
        """#1299: 0건의 까닭은 ``pack_filter``를 빼도 남는다. 질의의 경고는 옛 키와 그대로 같다."""
        ctx = _mcp_ctx(world, monkeypatch)
        resp = _mcp_ask(ctx, world["alice"], TERM, include_pack_provenance=provenance, **kwargs)
        told = [pack_selection.mcp_warning_text(pack_selection.PackWarning(code)) for code in codes]
        assert resp.get("warnings", []) == told + resp.get("spaces_filter_warnings", [])
        assert ("pack_filter" in resp) is provenance
        if provenance:
            assert resp["pack_filter"].get("warnings", []) == told

    def test_explicit_null_reads_like_omission(self, world, monkeypatch):
        ctx = _mcp_ctx(world, monkeypatch)
        omitted = _mcp_ask(ctx, world["alice"], TERM)
        null = _mcp_ask(ctx, world["alice"], TERM, pack_family=None)
        assert null == omitted

    def test_response_keys_without_family_are_unchanged(self, world, monkeypatch):
        ctx = _mcp_ctx(world, monkeypatch)
        resp = _mcp_ask(ctx, world["alice"], TERM)
        # #1068: no pack is named, so the filter tells the size of the scope.
        assert set(resp["pack_filter"]) == {
            "pack_ids", "pack_count", "scope", "preferred_pack", "auto_pack", "include_unpackaged"}
        assert "pack_family" not in resp["pack_filter"]

    @pytest.mark.parametrize("params", [{}, {"pack_family": "conv"}, {"pack_family": None}])
    def test_published_schema_accepts_omission_string_and_null(self, params):
        # A client that validates arguments against the published inputSchema
        # must be able to send an explicit null (the same as omission).
        jsonschema = pytest.importorskip("jsonschema")
        from opencrab.mcp.tools._registry import tools_for_principal

        principal = Principal(user_id="u", is_local=True, disabled=False)
        (schema,) = [
            t["inputSchema"] for t in tools_for_principal(principal)
            if t["name"] == "ontology_query"
        ]
        validator = jsonschema.Draft202012Validator(schema)
        assert [e.message for e in validator.iter_errors({"question": "q", **params})] == []

    def test_provenance_off_hides_pack_filter(self, world, monkeypatch):
        ctx = _mcp_ctx(world, monkeypatch)
        resp = _mcp_ask(
            ctx, world["alice"], TERM, pack_family="nosuchfamily", include_pack_provenance=False
        )
        assert "pack_filter" not in resp
        assert "selected_packs" not in resp


class TestMcpInvalidFamily:
    @pytest.mark.parametrize("bad", ["", "conv-", 5, ["conv"]])
    def test_invalid_family_is_an_error_without_search_or_billing(self, bad):
        from opencrab.mcp import tools

        hybrid = MagicMock()
        billing = MagicMock()
        sql = MagicMock()
        ctx = {
            "graph": MagicMock(), "vector": MagicMock(), "docs": MagicMock(), "sql": sql,
            "builder": MagicMock(), "impact": MagicMock(),
            "hybrid": hybrid, "billing": billing,
        }
        principal = Principal(user_id="u", is_local=True, disabled=False)
        with principal_scope(principal), patch.object(tools, "_get_context", return_value=ctx), \
                patch.object(tools, "_current_read_scope", return_value=frozenset({"conv"})):
            resp = tools.ontology_query(question="q", pack_family=bad)
        assert set(resp) == {"error"}
        hybrid.query.assert_not_called()
        billing.on_query.assert_not_called()


# ---------------------------------------------------------------------------
# REST, against real stores
# ---------------------------------------------------------------------------


class TestRestFamilyQuery:
    def test_family_equals_pack_ids_over_the_same_members(self, world, monkeypatch):
        ctx = _rest_ctx(world, monkeypatch)
        family = _rest_ask(ctx, world["alice"], TERM, pack_family=FAMILY)
        listed = _rest_ask(ctx, world["alice"], TERM, pack_ids=_readable_members(world))
        assert family["results"]
        assert family["results"] == listed["results"]
        assert family["pack_filter"]["pack_family"] == FAMILY

    def test_keyword_fallback_matches_pack_ids_for_a_non_empty_family(self, world, monkeypatch):
        ctx = _rest_ctx(world, monkeypatch)
        family = _rest_ask(ctx, world["alice"], OTHER_TERM, pack_family=FAMILY)
        listed = _rest_ask(ctx, world["alice"], OTHER_TERM, pack_ids=_readable_members(world))
        assert family["results"] == listed["results"] == []
        assert family["keyword_fallback"], "fallback empty; the comparison would be vacuous"
        assert family["keyword_fallback"] == listed["keyword_fallback"]

    def test_empty_family_runs_no_keyword_fallback(self, world, monkeypatch):
        ctx = _rest_ctx(world, monkeypatch)
        # Control: without a family the same question reaches the fallback.
        control = _rest_ask(ctx, world["alice"], OTHER_TERM, pack_ids=["absent"])
        assert control["keyword_fallback"]
        resp = _rest_ask(ctx, world["alice"], OTHER_TERM, pack_family="nosuchfamily")
        assert resp["results"] == []
        assert resp["keyword_fallback"] == []

    def test_empty_family_with_readable_pack_ids_runs_no_keyword_fallback(
        self, world, monkeypatch
    ):
        ctx = _rest_ctx(world, monkeypatch)
        # Control: "conv" holds no OTHER_TERM, so pack_ids alone widens to the fallback.
        control = _rest_ask(ctx, world["alice"], OTHER_TERM, pack_ids=["conv"])
        assert control["results"] == []
        assert control["keyword_fallback"]
        resp = _rest_ask(
            ctx, world["alice"], OTHER_TERM, pack_ids=["conv"], pack_family="nosuchfamily"
        )
        assert resp["pack_filter"]["pack_ids"] == ["conv"]
        assert resp["results"] == []
        assert resp["keyword_fallback"] == []

    @pytest.mark.parametrize("bad", ["", "conv-", 5, ["conv"]])
    def test_invalid_family_is_rejected_by_the_request_model(self, bad):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            api.QueryRequest(question="q", pack_family=bad)

    def test_explicit_null_is_omission(self):
        assert api.QueryRequest(question="q", pack_family=None).pack_family is None

    def test_response_keys_without_family_are_unchanged(self, world, monkeypatch):
        ctx = _rest_ctx(world, monkeypatch)
        resp = _rest_ask(ctx, world["alice"], TERM)
        assert set(resp["pack_filter"]) == {
            "pack_ids", "pack_count", "scope", "preferred_pack", "auto_pack", "include_unpackaged"}


# ---------------------------------------------------------------------------
# CLI, against real local stores
# ---------------------------------------------------------------------------


class TestCliFamilyQuery:
    @pytest.fixture
    def cli_world(self, tmp_path, monkeypatch):
        monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("STORAGE_MODE", "sqlite")
        monkeypatch.setenv("OPENCRAB_STORAGE_MODE", "sqlite")
        monkeypatch.setenv("OPENCRAB_BM25_DEBOUNCE", "0")
        from opencrab.auth import bootstrap_local_user
        from opencrab.config import get_settings
        from opencrab.stores import factory
        from tests._vec_helpers import MockEF

        get_settings.cache_clear()
        monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda settings: MockEF())
        cfg = get_settings()
        sql = factory.make_sql_store(cfg)
        graph = factory.make_graph_store(cfg)
        docs = factory.make_doc_store(cfg)
        user_id, _secret = bootstrap_local_user(sql)
        world = {"graph": graph, "docs": docs}
        for pack_id in MEMBERS + NON_MEMBERS:
            create_pack(sql, user_id, pack_id)
            _node(world, pack_id, f"n-{pack_id}", f"body {TERM}")
        for closer in (graph.close, docs.close):
            closer()
        sql._engine.dispose()
        yield
        get_settings.cache_clear()

    def _envelope(self, args):
        from click.testing import CliRunner

        from opencrab.cli import main

        result = CliRunner().invoke(main, ["query", TERM, "--json-envelope", *args])
        assert result.exit_code == 0, result.output
        return result, json.loads(result.stdout)

    def test_family_equals_pack_ids_over_the_same_members(self, cli_world):
        _, family = self._envelope(["--pack-family", FAMILY])
        listed_args = [arg for p in MEMBERS for arg in ("--pack-id", p)]
        _, listed = self._envelope(listed_args)
        assert family["results"]
        assert family["results"] == listed["results"]
        assert family["pack_filter"]["pack_family"] == FAMILY
        assert "pack_family" not in listed["pack_filter"]

    def test_empty_family_warns_on_stderr(self, cli_world):
        result, env = self._envelope(["--pack-family", "nosuchfamily"])
        assert env["results"] == []
        assert "--pack-family matched no packs you can read" in result.stderr
        # stdout holds only the JSON envelope, parsed above.
        assert "matched no packs" not in result.stdout

    def test_invalid_family_is_a_usage_error(self, cli_world):
        from click.testing import CliRunner

        from opencrab.cli import main

        result = CliRunner().invoke(main, ["query", TERM, "--pack-family", "conv-"])
        assert result.exit_code == 2
        # The rule's own message, not click's "no such option".
        assert "pack_family must not end with" in result.output
