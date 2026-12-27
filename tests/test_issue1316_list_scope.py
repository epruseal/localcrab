"""목록을 읽는 동안 비공개로 바뀐 팩은 행과 집계에 남지 않는다."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import apps.api.main as api
from opencrab.mcp import tools
from opencrab.pack.ownership import set_visibility
from opencrab.services.settled_scope import MAX_COMPUTATIONS
from tests.test_node_listing_583 import FAMILY, FOREIGN, world  # noqa: F401

ENTRIES = ["ontology_list_nodes", "ontology_list_edges", "list_nodes", "list_edges"]


def _ask(env, entry, **kwargs):
    if entry.startswith("ontology_"):
        return env.call(entry, **kwargs)
    return getattr(api, entry)(SimpleNamespace(principal=env.alice), env)


def _scope(entry):
    return (tools, "_current_read_scope") if entry.startswith("ontology_") else (api, "read_scope")


@pytest.mark.parametrize("entry,options", [
    *((entry, {}) for entry in ENTRIES),
    ("ontology_list_nodes", {"order_by": "title"}),
    ("ontology_list_edges", {"node_id": "start"}),
    ("ontology_list_edges", {"pack_id": FAMILY}),
    ("ontology_list_edges", {"pack_family": FAMILY}),
])
def test_withdrawal_discards_the_whole_page(world, monkeypatch, entry, options):  # noqa: F811
    world.add(FAMILY, "start", title="first")
    world.add(FOREIGN, "end", title="second")
    world.graph.upsert_edge("Document", "start", "cites", "Document", "end", {"pack_id": FAMILY})
    expected = _ask(world, entry, **options)
    set_visibility(world.sql, world.bob, FOREIGN, "public-read")
    assert _ask(world, entry, **options) != expected

    module, name = _scope(entry)
    read = getattr(module, name)
    calls = []

    def withdraw(*args):
        scope = read(*args)
        if not calls:
            set_visibility(world.sql, world.bob, FOREIGN, "private")
            world.add(FOREIGN, "private", title="private text")
            world.graph.upsert_edge("Document", "start", "cites", "Document", "private", {"pack_id": FAMILY})
        calls.append(scope)
        return scope

    monkeypatch.setattr(module, name, withdraw)
    assert _ask(world, entry, **options) == expected
    assert FOREIGN in calls[0] and FOREIGN not in calls[-1]
    before = len(calls)
    assert _ask(world, entry, **options) == expected
    assert len(calls) == before + 2


@pytest.mark.parametrize("entry", ENTRIES)
def test_continuous_withdrawals_fail_the_list(world, monkeypatch, entry):  # noqa: F811
    scopes = [frozenset(map(str, range(n))) for n in range(MAX_COMPUTATIONS, -1, -1)]
    module, name = _scope(entry)
    monkeypatch.setattr(module, name, lambda *args: scopes.pop(0))
    if module is api:
        with pytest.raises(HTTPException) as raised:
            _ask(world, entry)
        assert raised.value.status_code == 503
        body = raised.value.detail
    else:
        body = _ask(world, entry)
    assert body["error"] == "read_scope_changed" and not scopes


def test_a_second_read_keeps_the_node_and_the_offset(world, monkeypatch):  # noqa: F811
    """다시 읽을 때도 처음에 고른 노드의 같은 쪽을 낸다 (#1340)."""
    for name in ("start", "one", "two", "three"):
        world.add(FAMILY, name)
    world.add(FOREIGN, "end")
    for start, end in (("start", "one"), ("start", "two"), ("start", "three"), ("one", "two"), ("start", "end")):
        world.graph.upsert_edge("Document", start, "cites", "Document", end, {"pack_id": FAMILY})
    options = {"node_id": "start", "offset": 1, "limit": 2}
    expected = world.call("ontology_list_edges", **options)
    assert expected["total"] == 2 and "truncated" not in expected and expected["node_id_filter"] == "start"
    set_visibility(world.sql, world.bob, FOREIGN, "public-read")
    assert world.call("ontology_list_edges", **options) != expected
    read, calls = tools._current_read_scope, []

    def withdraw(ctx):
        calls.append(read(ctx))
        if len(calls) == 1:
            set_visibility(world.sql, world.bob, FOREIGN, "private")
        return calls[-1]

    monkeypatch.setattr(tools, "_current_read_scope", withdraw)
    assert world.call("ontology_list_edges", **options) == expected
    assert FOREIGN in calls[0] and FOREIGN not in calls[-1]
