"""Obsidian 가져오기의 위키링크 엣지는 노트의 처리 순서와 상관없이 저장된다(#1159)."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from opencrab.common.graph_identity import NodeIdentityConflict
from tests._data_folder import add_empty_content_files, add_first_user
from tests._version_env import embed
from tests.test_factory_single_file import _fresh_single_registry as single_registry  # noqa: F401
from tests.test_issue973_new_install import init, new  # noqa: F401


@pytest.fixture(params=["five", "single"])
def folder(request, new, monkeypatch):  # noqa: F811
    from opencrab.config import get_settings
    from opencrab.stores import factory

    monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda settings: embed)
    if request.param == "five":
        add_first_user(new)
        add_empty_content_files(new)
    else:
        assert init()[0] == 0
    get_settings.cache_clear()
    yield new
    assert (new / "single.db").exists() is (request.param == "single")


def _vault(folder, **notes: str):
    vault = folder.parent / "vault"
    vault.mkdir()
    for name, text in notes.items():
        (vault / f"{name}.md").write_text(text)
    return vault


def _links(folder) -> set[tuple[str, str]]:
    name = "single.db" if (folder / "single.db").exists() else "graph.db"
    with closing(sqlite3.connect(folder / name)) as conn:
        titles = {node_id: json_name for node_id, json_name in conn.execute(
            "SELECT node_id, json_extract(properties, '$.obsidian_rel_path') FROM graph_nodes WHERE node_type = 'Topic'")}
        return {(titles[a], titles[b]) for a, b in conn.execute(
            "SELECT from_id, to_id FROM graph_edges WHERE relation = 'related_to'")}


def test_notes_that_link_to_each_other_are_stored_in_one_import(folder) -> None:
    from scripts.import_obsidian_vault import import_vault

    result = import_vault(_vault(folder, a="[[b]]", b="[[a]]"), folder)
    assert (result["edge_write_failures"], result["notes_failed"]) == (0, 0), result
    assert _links(folder) == {("a.md", "b.md"), ("b.md", "a.md")}


def test_only_the_link_to_an_isolated_note_fails(folder, monkeypatch) -> None:
    from opencrab.ontology.builder import OntologyBuilder
    from scripts.import_obsidian_vault import import_vault

    real = OntologyBuilder.add_node

    def add_node(self, *args, **kwargs):
        if kwargs.get("properties", {}).get("source_path") == "c.md":
            raise NodeIdentityConflict("another pack has c.md")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(OntologyBuilder, "add_node", add_node)
    result = import_vault(_vault(folder, a="[[c]] [[b]]", b="[[a]]", c="[[a]]"), folder)
    assert [item["item"] for item in result["failed_notes"]] == ["note:c.md"]
    assert result["edge_write_failures"] == 1, result
    assert _links(folder) == {("a.md", "b.md"), ("b.md", "a.md")}


def test_a_link_to_a_note_of_another_pack_does_not_stop_the_other_links(folder) -> None:
    from opencrab.auth import require_local_principal
    from opencrab.config import get_settings
    from opencrab.pack.ownership import create_pack
    from opencrab.stores.factory import make_sql_store
    from scripts.import_obsidian_vault import import_vault

    with closing(make_sql_store(get_settings())) as sql:
        create_pack(sql, require_local_principal().user_id, "other-pack")
    vault = _vault(folder, old="old")
    assert import_vault(vault, folder, "other-pack")["notes_failed"] == 0
    (vault / "x.md").write_text("[[old]] [[y]]")
    (vault / "y.md").write_text("[[x]]")
    result = import_vault(vault, folder)
    assert [item["item"] for item in result["failed_notes"]] == ["note:old.md"], result
    assert [item["item"] for item in result["failed_items"]] == ["link:x.md-[related_to]->old"], result
    assert result["edge_write_failures"] == 0
    assert _links(folder) == {("x.md", "y.md"), ("y.md", "x.md")}
