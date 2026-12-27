"""Obsidian 가져오기의 위키링크 엣지는 노트의 처리 순서와 상관없이 저장된다(#1159)."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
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
            "SELECT node_id, coalesce(json_extract(properties, '$.obsidian_rel_path'), "
            "json_extract(properties, '$.obsidian_target')) FROM graph_nodes WHERE node_type = 'Topic'")}
        return {(titles[a], titles[b]) for a, b in conn.execute(
            "SELECT from_id, to_id FROM graph_edges WHERE relation = 'related_to'")}


def _stubs(folder):
    name = "single.db" if (folder / "single.db").exists() else "graph.db"
    with closing(sqlite3.connect(folder / name)) as conn:
        return {target for target, in conn.execute(
            "SELECT json_extract(properties, '$.obsidian_target') FROM graph_nodes "
            "WHERE json_extract(properties, '$.obsidian_kind') = 'wikilink_stub'")}


def test_a_bare_name_reaches_the_only_note_with_that_name(folder):
    """이름만 적은 링크는 그 이름의 노트가 하나일 때만 그 노트로 간다."""
    from scripts.import_obsidian_vault import import_vault

    vault = _vault(folder, a="[[only]] [[twice]]")
    for path in ("one/only.md", "one/twice.md", "two/twice.md"):
        (vault / path).parent.mkdir(exist_ok=True)
        (vault / path).write_text("본문", encoding="utf-8")
    assert import_vault(vault, folder)["skipped_links"] == 0
    assert _links(folder) == {("a.md", "one/only.md"), ("a.md", "twice")}
    assert _stubs(folder) == {"twice"}


def test_unreadable_path_never_redirects_to_a_namesake(folder):
    from scripts.import_obsidian_vault import import_vault

    vault = _vault(folder, a="[[one/index.md#절]]", b="[[two/index]]")
    for sub in ("one", "two"):
        (vault / sub).mkdir()
    bad = vault / "one/index.md"
    bad.write_bytes(b"\xff")
    (vault / "two/index.md").write_text("둘", encoding="utf-8")
    result = import_vault(vault, folder)
    assert _links(folder) == {("b.md", "two/index.md")}
    assert _stubs(folder) == set()
    assert result["notes_failed"] == result["skipped_links"] == 1

    bad.write_text("하나", encoding="utf-8")
    result = import_vault(vault, folder)
    assert result["notes_failed"] == result["skipped_links"] == 0
    assert _links(folder) == {("a.md", "one/index.md"), ("b.md", "two/index.md")}
    assert _stubs(folder) == set()


def test_unreadable_basename_blocks_fallback_and_stubs(folder, monkeypatch, capsys):
    from scripts.import_obsidian_vault import main

    vault = _vault(folder, a="[[index]] [[other/index]] [[missing]]")
    for sub in ("one", "two"):
        (vault / sub).mkdir()
    (vault / "one/index.md").write_bytes(b"\x00")
    (vault / "two/index.md").write_text("둘", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["import", "--vault-root", str(vault), "--local-data-dir", str(folder)])
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 3
    result = json.loads(capsys.readouterr().out)
    assert _links(folder) == {("a.md", "missing")}
    assert _stubs(folder) == {"missing"}
    assert result["skipped_links"] == 2


def test_permission_error_skips_each_link_and_keeps_old_edges(folder, monkeypatch):
    from scripts import import_obsidian_vault as script

    vault = _vault(folder, a="[[only]] [[only|별칭]]", only="본문")
    read = script.read_text_file

    def deny(path):
        if path.name == "only.md":
            raise PermissionError("denied")
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(script, "read_text_file", deny)
        result = script.import_vault(vault, folder)
    assert _stubs(folder) == _links(folder) == set()
    assert result["notes_failed"] == 1 and result["skipped_links"] == 2

    result = script.import_vault(vault, folder)
    assert result["notes_failed"] == result["skipped_links"] == 0
    assert _links(folder) == {("a.md", "only.md")}
    monkeypatch.setattr(script, "read_text_file", deny)
    assert script.import_vault(vault, folder)["skipped_links"] == 2
    assert _links(folder) == {("a.md", "only.md")}
    assert _stubs(folder) == set()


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


def test_invalid_vault_root_exits_one(folder, monkeypatch, capsys):
    from scripts.import_obsidian_vault import main

    plain = folder.parent / "plain"
    plain.write_text("파일", encoding="utf-8")
    for value in (str(folder.parent / "absent"), str(plain), ""):
        monkeypatch.setattr(sys, "argv", ["import", "--vault-root", value, "--local-data-dir", str(folder)])
        with pytest.raises(SystemExit) as stopped:
            main()
        output = capsys.readouterr()
        assert stopped.value.code == 1 and "--vault-root" in output.err and not output.out


def test_cli_distinguishes_root_and_subfolder_errors(folder, monkeypatch, capsys):
    from scripts.import_obsidian_vault import main

    vault = _vault(folder, a="[[missing]]")
    sub = vault / "sub"
    sub.mkdir()
    scan = os.scandir

    def deny(path):
        if path == str(blocked):
            raise PermissionError(13, "denied", path)
        return scan(path)

    monkeypatch.setattr(os, "scandir", deny)
    monkeypatch.setattr(sys, "argv", ["import", "--vault-root", str(vault), "--local-data-dir", str(folder)])
    blocked = vault
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 1 and "--vault-root" in capsys.readouterr().err
    blocked = sub
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 3
    out = json.loads(capsys.readouterr().out)
    assert out["failed_notes"][0]["item"] == "folder:sub" and out["notes"] == out["skipped_links"] == 1
    assert not _stubs(folder)


def test_cli_counts_then_deletes_missing_notes(folder, monkeypatch, capsys):
    from scripts.import_obsidian_vault import main

    vault = _vault(folder, a="[[b]]", b="본문")
    argv = ["import", "--vault-root", str(vault), "--local-data-dir", str(folder)]
    monkeypatch.setattr(sys, "argv", argv)
    main()
    capsys.readouterr()
    (vault / "a.md").unlink()
    main()
    assert json.loads(capsys.readouterr().out)["notes_missing"] == 1 and _links(folder)
    monkeypatch.setattr(sys, "argv", [*argv, "--prune"])
    main()
    assert json.loads(capsys.readouterr().out)["sources_deleted"] == 1 and not _links(folder)
