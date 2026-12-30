"""다섯 파일 폴더를 단일 파일로 옮기고 되돌린다(#973 단계 3c). ``opencrab storage import``."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._cli_run_log import BROKEN, events_for, run_cli
from tests.test_factory_single_file import _close_all, _make_four
from tests.test_factory_single_file import _fresh_single_registry as single_registry  # noqa: F401
from tests.test_issue973_new_install import init, new  # noqa: F401
from tests.test_issue973_new_root import (
    LOCKS,
    Killed,
    assert_closed,
    patched,
    settings_for,
    snapshot,
)

KEPT = "five-files.before-import"
OLD = ("graph.db", "doc_store.db", "opencrab.db", "vectors.db")
_ENV = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "LOCALCRAB_ENV_FILE": os.devnull}


def names(folder: Path) -> set[str]:
    return set(os.listdir(folder)) - LOCKS


def command(*args: str) -> tuple[int, str]:
    from click.testing import CliRunner

    from opencrab.cli import main
    from opencrab.config import get_settings

    get_settings.cache_clear()
    result = CliRunner().invoke(main, ["storage", "import", *args])
    assert result.exception is None or isinstance(result.exception, SystemExit), repr(result.exception)
    return result.exit_code, " ".join(result.output.split())


@contextmanager
def permission(folder: Path, mode: int):
    """폴더의 실제 권한을 잠시 바꾼다. ``0300``은 이름을 아는 파일만 열고 ``0``은 아무것도 보지 못한다."""
    if os.geteuid() == 0:
        pytest.skip("root는 권한 없는 폴더도 읽는다")
    before = folder.stat().st_mode
    folder.chmod(mode)
    try:
        yield
    finally:
        folder.chmod(before)


def tables(paths: list[Path]) -> dict[str, list]:
    """가상 표와 그 그림자를 뺀 모든 표의 행. 팩의 세대 열은 단일 파일에만 있어 뺀다."""
    from opencrab.stores.single_merge import inspect_source

    found = {}
    for path in paths:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
            for name in _plain(path, inspect_source):
                columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{name}")') if row[1] != "incarnation"]
                found[name] = sorted(conn.execute(f"SELECT {', '.join(columns)} FROM \"{name}\"").fetchall(), key=repr)
    return found


def _plain(path: Path, inspect_source) -> list[str]:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        single = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'pack_delete_operations'").fetchone()
        if not single:
            return inspect_source(path, immutable=False)["regular"]
        rows = conn.execute("SELECT name, sql LIKE 'CREATE VIRTUAL%' FROM sqlite_master WHERE type = 'table'").fetchall()
        skip = {"single_file_metadata", "pack_delete_operations", "pack_delete_active"}
        shadows = ("sqlite_", *(f"{name}_" for name, virtual in rows if virtual))
        return [name for name, virtual in rows if not virtual and name not in skip and not name.startswith(shadows)]


@pytest.fixture
def five(new):  # noqa: F811
    """내용이 있는 다섯 파일 폴더. 사용자, 토큰, 팩, 그래프, 문서, 벡터, 사용량이 하나씩 있다."""
    return fill(new)


def fill(folder: Path, **settings) -> SimpleNamespace:
    from opencrab.auth import create_user, issue_token
    from opencrab.billing.hooks import BillingHooks
    from opencrab.pack.ownership import ensure_default_pack
    from opencrab.stores import factory

    cfg = settings_for(folder, **settings)
    stores = _make_four(cfg)
    graph, docs, vec, sql = stores
    billing = factory.make_billing_sql_store(cfg, sql)
    try:
        owner = create_user(sql, "owner", is_local=True)
        pack = ensure_default_pack(sql, owner)
        token = issue_token(sql, owner)[1]
        graph.upsert_node("Entity", "n1", {"pack_id": pack, "name": "node one"})
        docs.upsert_source("src1", "source text one", {"pack_id": pack})
        vec.upsert_texts(["vector text one"], metadatas=[{"pack_id": pack}], ids=["v1"])
        BillingHooks(billing).on_query("default", owner, "first")
    finally:
        _close_all([*stores, billing])
    return SimpleNamespace(folder=folder, owner=owner, pack=pack, token=token)


def check_content(made: SimpleNamespace, *, single: bool, **settings) -> None:
    from opencrab.auth import get_local_user, verify_token

    cfg = settings_for(made.folder, **settings)
    assert bool(cfg.single_sqlite_file) is single
    stores = _make_four(cfg)
    try:
        graph, docs, vec, sql = stores
        assert graph.get_node("Entity", "n1")["name"] == "node one"
        assert docs.get_source("src1")["text"] == "source text one"
        assert [hit["id"] for hit in vec.query("vector text one", n_results=3)] == ["v1"]
        assert get_local_user(sql).user_id == made.owner and verify_token(sql, made.token).user_id == made.owner
    finally:
        _close_all(stores)


def usage(folder: Path) -> int:
    with closing(sqlite3.connect(folder / "billing.db")) as conn:
        return conn.execute("SELECT count(*) FROM billing_events").fetchone()[0]


def use_it(folder: Path) -> None:
    """단일 파일이 된 폴더에 노드 하나와 사용량 하나를 더 쓴다."""
    from opencrab.billing.hooks import BillingHooks
    from opencrab.stores import factory
    from opencrab.stores.sql_store import shared_write_unit

    cfg = settings_for(folder)
    stores = _make_four(cfg)
    graph, _docs, _vec, sql = stores
    billing = factory.make_billing_sql_store(cfg, sql)
    try:
        with closing(sqlite3.connect(folder / "single.db")) as conn:
            pack, incarnation = conn.execute("SELECT pack_id, incarnation FROM packs").fetchone()
        with shared_write_unit(sql):
            sql.shared_file.validate_pack_writes({pack: incarnation})
            graph.upsert_node("Entity", "later", {"pack_id": pack, "name": "later"})
        BillingHooks(billing).on_query("default", None, "second")
    finally:
        _close_all([*stores, billing])


def node_ids(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as conn:
        return {row[0] for row in conn.execute("SELECT node_id FROM graph_nodes")}


# ---------------------------------------------------------------------------
# 옮기기와 되돌리기
# ---------------------------------------------------------------------------


def test_the_content_moves_into_one_file_and_back(five) -> None:
    folder = five.folder
    before, old = snapshot(folder), tables([folder / name for name in OLD])
    (folder / "notes.txt").write_text("mine")
    (folder / "vectors.db.vectors_kure.anncache").write_bytes(b"cache")

    code, said = command()
    assert code == 0 and "Nothing was changed" in said and all(str(folder / name) in said for name in OLD), said
    assert {name: snapshot(folder)[name] for name in before} == before and not (folder / KEPT).exists()

    code, said = command("--apply")
    assert code == 0 and KEPT in said, said
    assert names(folder) == {"ledger.json", "manifest.json", "marker.json", "single.db.lifetime.lock", "single.db",
                             "billing.db", "notes.txt", KEPT}
    assert set(os.listdir(folder / KEPT)) == set(OLD)
    assert tables([folder / "single.db"]) == old
    check_content(five, single=True)
    code, said = command("--apply")
    assert code == 1 and "already uses one file" in said

    use_it(folder)
    code, said = command("--undo")
    assert code == 0 and "stays only in" in said and (folder / "single.db").exists(), said
    code, said = command("--undo", "--apply")
    assert code == 0, said
    aside = next(name for name in names(folder) if name.startswith("single-root.undone-"))
    assert names(folder) == {*OLD, "billing.db", "notes.txt", aside}
    assert set(os.listdir(folder / aside)) == {"ledger.json", "manifest.json", "marker.json", "single.db.lifetime.lock", "single.db"}
    check_content(five, single=False)
    assert node_ids(folder / "graph.db") == {"n1"} and node_ids(folder / aside / "single.db") == {"n1", "later"}
    assert usage(folder) == 2
    code, said = command("--undo", "--apply")
    assert code == 1 and "does not use one file" in said and not (folder / "single.db.lifetime.lock").exists()

    # 되돌린 폴더는 다시 옮길 수 있다.
    assert command("--apply")[0] == 0
    check_content(five, single=True)


def test_a_folder_that_only_ran_init_is_imported(new) -> None:  # noqa: F811
    """등록부만 있고 아직 쓴 적이 없는 폴더. 벡터 표는 옮긴 뒤 처음 열 때 만든다."""
    from tests._data_folder import add_first_user

    add_first_user(new)
    assert names(new) == {"opencrab.db"}
    (new / "graph.db").touch()  # 빈 파일은 SQLite의 빈 DB다.
    code, said = command()
    assert code == 0 and f"no vector database at {new / 'vectors.db'}" in said, said
    code, said = command("--apply")
    assert code == 0, said
    assert set(os.listdir(new / KEPT)) == {"opencrab.db", "graph.db"} and usage(new) == 0
    with closing(sqlite3.connect(new / "single.db")) as conn:  # 표가 없어진 DB와 아직 만들지 않은 DB를 가르는 표식이다.
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'vector_table_pending'").fetchone()
    stores = _make_four(settings_for(new, EMBED_DIM=8))
    try:
        assert [store.available for store in stores] == [True] * 4
    finally:
        _close_all(stores)
    assert command("--undo", "--apply")[0] == 0
    assert {name for name in names(new) if not name.startswith("single-root.undone-")} == {"opencrab.db", "graph.db", "billing.db"}


@pytest.mark.parametrize("where", ["nested/vectors.db", "{outside}/vectors.db", "doc_store.db"])
def test_the_vector_file_can_be_in_another_place(new, monkeypatch, where) -> None:  # noqa: F811
    outside = new.parent / "outside"
    outside.mkdir()
    file = where.format(outside=outside)
    monkeypatch.setenv("VECTOR_DB_FILE", file)
    if where.startswith("nested"):
        (new / "nested").mkdir()
    made = fill(new, VECTOR_DB_FILE=file)
    before = snapshot(outside)
    code, said = command("--apply")
    assert code == 0, said
    check_content(made, single=True, VECTOR_DB_FILE=file)
    assert snapshot(outside) == before
    kept = {str(path.relative_to(new / KEPT)) for path in (new / KEPT).rglob("*.db")}
    assert kept == {"graph.db", "doc_store.db", "opencrab.db"} | ({"nested/vectors.db"} if "nested" in where else set())
    assert command("--undo", "--apply")[0] == 0
    check_content(made, single=False, VECTOR_DB_FILE=file)
    assert not (new / KEPT).exists()


# ---------------------------------------------------------------------------
# 거부하면 그대로 둔다
# ---------------------------------------------------------------------------


def _journal(folder, _patch):
    (folder / "delete-pack-journals").mkdir()
    (folder / "delete-pack-journals" / "a.json").write_text("{}")


def _lost_graph(folder, _patch):
    with closing(sqlite3.connect(folder / "opencrab.db")) as conn:
        conn.execute("UPDATE packs SET ingested_at = '2026-01-01'")
        conn.commit()
    (folder / "graph.db").unlink()


def _kept_file(folder, _patch):
    (folder / KEPT).mkdir()
    (folder / KEPT / "graph.db").write_bytes(b"old")


def _hard_link(folder, _patch):
    os.link(folder / "graph.db", folder.parent / "graph-too.db")


def _linked_vectors(folder, _patch):
    os.rename(folder / "vectors.db", folder.parent / "elsewhere.db")
    (folder / "vectors.db").symlink_to(folder.parent / "elsewhere.db")


def _no_space(_folder, patch):
    patch.setattr(shutil, "disk_usage", lambda _path: SimpleNamespace(free=1024 * 1024))


def _full_disk(_folder, patch):
    def full(*_args, **_options):
        raise OSError(28, "No space left on device")

    patch.setattr("opencrab.stores.single_import.merge_files", full)


def _wrong_copy(_folder, patch):
    patch.setattr("opencrab.stores.single_merge.verify", lambda *_args, **_options: {"ok": False})


def _old_graph(folder, _patch):
    from tests.issue80_migration import FixtureHandle

    with FixtureHandle.create() as fixture:
        shutil.copyfile(fixture.create_legacy(), folder / "graph.db")


def _unknown_graph(folder, _patch):
    with closing(sqlite3.connect(folder / "graph.db")) as conn:
        conn.executescript(
            "DROP TABLE graph_edges; DROP TABLE graph_nodes;"
            "CREATE TABLE graph_nodes (node_type TEXT NOT NULL, node_id TEXT NOT NULL, properties TEXT, space_id TEXT,"
            " PRIMARY KEY (node_type, node_id));"
            "CREATE TABLE graph_edges (from_type TEXT, from_id TEXT, relation TEXT, to_type TEXT, to_id TEXT, properties TEXT,"
            " PRIMARY KEY (from_type, from_id, relation, to_type, to_id));"
        )


@pytest.mark.parametrize("change,reason", [(_old_graph, "scripts/migrate_graph_identity.py"), (_unknown_graph, "columns")])
def test_merge_and_import_refuse_the_same_graph(five, tmp_path, capsys, change, reason):
    """계획과 적용은 같은 이유로 거부한다. 원본을 바꾸거나 결과를 만들지 않는다."""
    from opencrab.stores import single_import, single_merge
    from opencrab.stores._single_layout import LayoutError

    change(five.folder, None)
    before = snapshot(five.folder)
    with pytest.raises(LayoutError) as error:
        single_import.check_import(settings_for(five.folder))
    assert reason in str(error.value)
    if change is _unknown_graph:
        assert "migrate_graph_identity.py" not in str(error.value)
    out = tmp_path / "merged.db"
    for options in ([], ["--apply", "--verify"]):
        assert single_merge.main(["--source-dir", str(five.folder), "--out", str(out),
                                  "--min-free-gib", "0", *options]) == 2
        assert str(error.value) in capsys.readouterr().err
        assert not out.exists() and not (tmp_path / "merged.db.partial").exists()
        assert snapshot(five.folder) == before


def _no_links(_folder, patch):
    patch.setattr("opencrab.stores.single_import.has_links", lambda _folder: False)


def _file(name):
    def change(folder, _patch):
        (folder / name).write_bytes(b"mine")

    change.__name__ = name
    return change


def _linked_billing(folder, _patch):
    os.rename(folder / "billing.db", folder.parent / "usage.db")
    (folder / "billing.db").symlink_to(folder.parent / "usage.db")


def _other_file_system(folder, patch):
    from opencrab.stores import single_import

    real = single_import._regular
    patch.setattr(single_import, "_regular", lambda path: SimpleNamespace(
        st_dev=real(path).st_dev + (path.name == "vectors.db"), st_size=real(path).st_size))


# 사본을 만들어 보아야 아는 것
LATE = (_full_disk, _wrong_copy, _no_links, {"EMBED_DIM": "8"}, {"VECTOR_COLLECTION": "other"})


def _staging_of_another(folder, _patch):
    (folder / "single-root.new").mkdir()
    (folder / "single-root.new" / "mine.txt").write_text("mine")


def _without_user(folder, _patch):
    with closing(sqlite3.connect(folder / "opencrab.db")) as conn:
        for table in ("api_tokens", "packs", "users"):
            conn.execute(f"DELETE FROM {table}")
        conn.commit()


@pytest.mark.parametrize("change, reason", [
    (_journal, "Run the pack deletion"), (_lost_graph, "graph.db"), (_kept_file, KEPT), (_hard_link, "graph.db"),
    (_linked_vectors, "vectors.db"), (_no_space, "bytes free"), (_full_disk, "No space left"), (_no_links, "hard links"),
    (_wrong_copy, "differs from its sources"), (_old_graph, "migrate_graph_identity.py"),
    (_unknown_graph, "columns"),
    (_staging_of_another, "single-root.new"), (_without_user, "opencrab init"),
    *((_file(name), name) for name in ("manifest.json", "single.db.lifetime.lock", "single.db-wal", KEPT)),
    (_linked_billing, "billing.db"), (_other_file_system, "another file system"),
    ({"VECTOR_DB_FILE": "custom.db"}, "vectors.db"), ({"VECTOR_DB_FILE": "billing.db"}, "VECTOR_DB_FILE"),
    ({"EMBED_DIM": "8"}, "EMBED_DIM"), ({"VECTOR_COLLECTION": "other"}, "VECTOR_COLLECTION"),
    ({"VECTOR_BACKEND": "pgvector"}, "VECTOR_BACKEND"), ({"SINGLE_SQLITE_FILE": "{folder}/single.db"}, "SINGLE_SQLITE_FILE"),
], ids=lambda value: value.__name__ if callable(value) else None)
def test_a_folder_that_cannot_be_imported_stays_as_it_is(five, monkeypatch, change, reason) -> None:
    if callable(change):
        change(five.folder, monkeypatch)
    else:
        for name, value in change.items():
            monkeypatch.setenv(name, value.format(folder=five.folder))
    before = snapshot(five.folder)
    if change not in LATE:
        code, said = command()
        assert code == 1 and reason in said, said
    code, said = command("--apply")
    assert code == 1 and reason in said, said
    after = {name: value for name, value in snapshot(five.folder).items() if name not in LOCKS}
    assert after == {name: value for name, value in before.items() if name not in LOCKS}


@pytest.mark.parametrize("child", ["", "nested"])
@pytest.mark.parametrize("args", [(), ("--apply",), ("--apply", "--accept-unowned")])
def test_a_kept_folder_that_cannot_be_listed_stops_the_import(five, child, args) -> None:
    """읽지 못한 보존 폴더는 빈 폴더가 아니다(#1468). 잠금 파일도 만들지 않는다."""
    unread = five.folder / KEPT / child
    unread.mkdir(parents=True)
    (unread / "graph.db").write_bytes(b"old")
    before = snapshot(five.folder)
    with permission(unread, 0o300):
        code, said = command(*args)
    assert code == 1 and "Permission denied" in said and str(unread) in said, said
    assert snapshot(five.folder) == before


@pytest.mark.parametrize("place", ["nested", "empty", "unread"])
def test_a_folder_link_in_the_kept_folder_stops_the_import(five, monkeypatch, place) -> None:
    """링크를 따라 옮기면 하나뿐인 벡터 파일을 지우거나, 볼 수 없는 폴더에서 도중에 멈춘다(#1468)."""
    folder, target = five.folder, five.folder / place
    (folder / "nested").mkdir()
    os.rename(folder / "vectors.db", folder / "nested" / "search.db")
    monkeypatch.setenv("VECTOR_DB_FILE", "nested/search.db")
    target.mkdir(exist_ok=True)
    (folder / KEPT).mkdir()
    (folder / KEPT / "nested").symlink_to(f"../{place}")
    before = snapshot(folder)
    with permission(target, 0o300 if place == "unread" else 0o700):
        for args in ((), ("--apply",)):
            code, said = command(*args)
            assert code == 1 and f"{KEPT} is there from an earlier import" in said, said
    assert snapshot(folder) == before
    check_content(five, single=False, VECTOR_DB_FILE="nested/search.db")


@pytest.mark.parametrize("child", ["", "nested"])
def test_an_empty_kept_folder_does_not_stop_the_import(five, child) -> None:
    (five.folder / KEPT / child).mkdir(parents=True)
    assert command()[0] == 0
    assert command("--apply")[0] == 0
    check_content(five, single=True)


@pytest.mark.parametrize("late", [False, True], ids=["before", "after"])
@pytest.mark.parametrize("name", ["nested/search.db", "nested/link/../../search.db"])
def test_a_vector_file_that_cannot_be_inspected_stops_the_import(new, monkeypatch, name, late) -> None:  # noqa: F811
    """조회하지 못한 벡터 파일은 없는 파일이 아니다(#1478). 잠금을 기다린 뒤에도 같다.

    링크를 풀지 못한 채 ``..``를 접으면 벡터 파일이 없는 다른 폴더가 나온다.
    """
    from opencrab.stores import single_import

    monkeypatch.setenv("VECTOR_DB_FILE", name)
    (new / "nested").mkdir()
    (new / "deep" / "one" / "two").mkdir(parents=True)
    (new / "nested" / "link").symlink_to(new / "deep" / "one" / "two")
    made = fill(new, VECTOR_DB_FILE=name)
    assert (new / ("deep/search.db" if "link" in name else name)).is_file()
    before = {name: value for name, value in snapshot(new).items() if name not in LOCKS}
    with permission(new / "nested", 0o700), monkeypatch.context() as patch:
        if late:
            patched(patch, single_import, "_import", before=lambda: (new / "nested").chmod(0))
        else:
            (new / "nested").chmod(0)
            with pytest.raises(single_import.layout.LayoutError, match="search.db cannot be inspected"):
                single_import.check_import(settings_for(new, VECTOR_DB_FILE=name))
            code, said = command()
            assert code == 1 and "search.db cannot be inspected (Permission denied)" in said, said
        code, said = command("--apply")
    assert code == 1 and "search.db cannot be inspected (Permission denied)" in said, said
    assert {name: value for name, value in snapshot(new).items() if name not in LOCKS} == before
    assert command("--apply")[0] == 0
    check_content(made, single=True, VECTOR_DB_FILE=name)


@pytest.mark.parametrize("args", [(), ("--apply",), ("--undo",), ("--undo", "--apply")])
def test_the_first_reason_is_told_when_the_folder_cannot_be_inspected(five, monkeypatch, args) -> None:
    """도중에 멈춘 폴더인지 보다가 난 오류가 처음의 까닭을 가리지 않는다(#1478)."""
    from opencrab.stores import single_import

    def stop(*_args, **_options):
        five.folder.chmod(0)
        raise single_import.layout.LayoutError("the first reason")

    with permission(five.folder, 0o700):
        for name in ("check_import", "check_undo"):
            monkeypatch.setattr(single_import, name, stop)
        code, said = command(*args)
    assert code == 1 and said.count("Cannot change") == 1 and "the first reason" in said, said
    assert "cannot be inspected" not in said, said


def test_a_vector_file_that_is_hidden_after_the_check_is_one_error(five, monkeypatch) -> None:
    from opencrab.stores import single_import

    nested = five.folder / "nested"
    nested.mkdir()
    (five.folder / "vectors.db").rename(nested / "search.db")
    monkeypatch.setenv("VECTOR_DB_FILE", "nested/search.db")
    with permission(nested, 0o700):
        patched(monkeypatch, single_import, "missing_vectors", before=lambda: nested.chmod(0))
        code, said = command()
    assert code == 1 and said.startswith("Cannot change") and "search.db cannot be inspected" in said, said


@pytest.mark.parametrize("linked", ["old", "new"])
def test_a_move_through_a_folder_link_does_not_delete_the_only_file(tmp_path, linked) -> None:
    """원본과 놓을 자리가 한 파일이면 지울 것이 없다(#1468). 링크를 걸고 끊긴 파일은 링크가 둘이다."""
    from opencrab.stores import _single_layout as layout

    real, link = ("new", "old") if linked == "old" else ("old", "new")
    (tmp_path / real).mkdir()
    (tmp_path / real / "search.db").write_bytes(b"only")
    (tmp_path / link).symlink_to(real)
    with pytest.raises(layout.LayoutError, match="another process made new/search.db"):
        layout._move_all(tmp_path, layout.IMPORT, [{"from": "old/search.db", "to": "new/search.db"}])
    assert (tmp_path / real / "search.db").read_bytes() == b"only"


@pytest.mark.parametrize("name", ["graph.db", "graph.db-wal", "opencrab.db-journal", "vectors.db"])
def test_undo_does_not_mix_with_a_file_in_the_way(five, name) -> None:
    """남은 ``-wal``은 제자리로 돌아온 DB에 섞인다."""
    assert command("--apply")[0] == 0
    (five.folder / name).write_bytes(b"mine")
    before = snapshot(five.folder / KEPT)
    for args in (("--undo",), ("--undo", "--apply")):
        code, said = command(*args)
        assert code == 1 and name in said, said
    assert snapshot(five.folder / KEPT) == before and (five.folder / "single.db").exists()


@pytest.mark.parametrize("name", ["custom.db-wal", "vectors.db"])
def test_undo_with_a_custom_vector_file_sees_what_is_in_the_way(new, monkeypatch, name) -> None:  # noqa: F811
    monkeypatch.setenv("VECTOR_DB_FILE", "custom.db")
    made = fill(new, VECTOR_DB_FILE="custom.db")
    assert command("--apply")[0] == 0
    (new / name).write_bytes(b"mine")
    code, said = command("--undo", "--apply")
    assert code == 1 and name in said and (new / "single.db").exists(), said
    (new / name).unlink()
    assert command("--undo", "--apply")[0] == 0
    check_content(made, single=False, VECTOR_DB_FILE="custom.db")


@pytest.mark.parametrize("name,tag", [
    ("opencrab.db", None), ("opencrab.db", "registered"), ("opencrab.db", "notes.txt"),
    ("doc_store.db", None), ("vectors.db", None), ("graph.db", None),
])
def test_a_journal_that_a_killed_writer_left_is_rolled_back(five, name, tag) -> None:
    """확인은 저널을 보존한다. 적용은 저널을 되돌린 뒤 소유와 그래프 형식을 검사한다."""
    if tag:
        with closing(sqlite3.connect(five.folder / "doc_store.db")) as conn:
            metadata = {"source": five.pack if tag == "registered" else tag}
            conn.execute("UPDATE doc_sources SET metadata=?", (json.dumps(metadata),))
            conn.commit()
    writer = ("import os, signal, sqlite3, sys\n"
              "conn = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
              "conn.execute('PRAGMA journal_mode=DELETE')\n"
              "conn.execute('PRAGMA cache_size=1')\n"
              "conn.execute('BEGIN')\n"
              "conn.execute('CREATE TABLE zz_torn(a)')\n"
              "for _ in range(500): conn.execute('INSERT INTO zz_torn VALUES (?)', ('x' * 500,))\n"
              "os.kill(os.getpid(), signal.SIGKILL)\n")
    old = five.folder / name
    subprocess.run([sys.executable, "-c", writer, str(old)])
    assert Path(f"{old}-journal").read_bytes()[:8].hex() == "d9d505f920a163d7"
    before = snapshot(five.folder)
    code, said = command()
    assert code == 0 and snapshot(five.folder) == before, said
    if tag or name != "opencrab.db":
        assert f"{name}-journal" in said and "--apply" in said and "roll back" in said, said
        assert ("graph schema" if name == "graph.db" else "count owner packs") in said, said
    code, said = command("--apply")
    if tag == "notes.txt":
        assert code == 1 and "Rows without an owner pack" in said and "doc_sources=1" in said, said
        assert not (five.folder / KEPT).exists() and not (five.folder / "single.db").exists()
        code, said = command("--apply", "--accept-unowned")
        assert "doc_sources=1" in said, said
    assert code == 0, said
    assert "zz_torn" not in tables([five.folder / "single.db"])
    assert set(os.listdir(five.folder / KEPT)) == set(OLD) and f"{name}-journal" not in names(five.folder)
    check_content(five, single=True)


@pytest.mark.parametrize("name", ["doc_store.db", "vectors.db"])
def test_owner_check_names_an_unreadable_database(five, name):
    """깨진 파일의 이름을 알린다. 저널 복구로 미루지 않는다."""
    (five.folder / name).write_bytes(b"broken database")
    before = snapshot(five.folder)
    for args in ((), ("--apply",)):
        code, said = command(*args)
        assert code == 1 and f"{name}: file is not a database" in said, said
        assert snapshot(five.folder) == before


def test_owner_check_does_not_defer_a_registry_schema_error(five):
    """등록부의 열이 없으면 원문 파일과 구별해서 알린다. 적용할 때까지 미루지 않는다."""
    with closing(sqlite3.connect(five.folder / "doc_store.db")) as conn:
        conn.execute("UPDATE doc_sources SET metadata=?", (json.dumps({"source": five.pack}),))
        conn.commit()
    with closing(sqlite3.connect(five.folder / "opencrab.db")) as conn:
        conn.executescript("DROP TABLE packs; CREATE TABLE packs (name TEXT);")
    before = snapshot(five.folder)
    for args in ((), ("--apply",)):
        code, said = command(*args)
        assert code == 1 and "opencrab.db: no such column: pack_id" in said, said
        assert snapshot(five.folder) == before


def test_import_can_accept_a_vector_table_without_a_pack_partition(five):
    """팩 파티션이 없으면 셀 수 없다고 알린다. 허용해야 옮긴다."""
    from opencrab.versions import admin

    table = settings_for(five.folder).vector_collection
    with closing(admin._connect_write(five.folder / "vectors.db")) as conn:
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"CREATE VIRTUAL TABLE {table} USING vec0(node_id TEXT PRIMARY KEY, "
                     "embedding float[4] distance_metric=cosine, +document TEXT, +metadata TEXT)")
        conn.execute(f"INSERT INTO {table}(node_id, embedding, document, metadata) VALUES (?, ?, ?, ?)",
                     ("v1", "[1.0, 2.0, 3.0, 4.0]", "sample", "{}"))
    before = snapshot(five.folder)
    for args, expected in (((), 0), (("--apply",), 1), (("--apply", "--accept-unowned"), 0)):
        code, said = command(*args)
        assert code == expected and "Cannot count vector owners" in said and "--accept-unowned" in said, said
        assert "vectors=0" not in said, said
        if "--accept-unowned" not in args:
            assert snapshot(five.folder) == before
    with closing(admin.connect_read(five.folder / "single.db", immutable=False)) as conn:
        assert conn.execute(f"SELECT node_id, document FROM {table}").fetchall() == [("v1", "sample")]


def test_accept_unowned_only_applies_to_imports(five):
    """확인만 할 수 있다. 되돌리기와 함께 쓰면 사용법을 알린다."""
    before = snapshot(five.folder)
    assert command("--accept-unowned")[0] == 0
    for args in (("--undo",), ("--undo", "--apply")):
        code, said = command("--accept-unowned", *args)
        assert code == 2 and "Usage:" in said and "--accept-unowned" in said and "--undo" in said, said
    assert snapshot(five.folder) == before


def test_undo_needs_every_old_file(five) -> None:
    assert command("--apply")[0] == 0
    (five.folder / KEPT / "doc_store.db").unlink()
    before = snapshot(five.folder)
    for args in (("--undo",), ("--undo", "--apply")):
        code, said = command(*args)
        assert code == 1 and f"{KEPT}/doc_store.db is missing" in said, said
        assert snapshot(five.folder) == before
    check_content(five, single=True)


def test_the_old_files_alone_are_not_a_new_folder(five) -> None:
    """단일 파일을 잃고 보존 폴더만 남았으면 빈 저장소로 시작하지 않는다."""
    assert command("--apply")[0] == 0
    for name in names(five.folder) - {KEPT}:
        (five.folder / name).unlink()
    code, said = init()
    assert code == 1 and KEPT in said and names(five.folder) == {KEPT}, said


def test_a_root_that_init_made_has_no_undo(new) -> None:  # noqa: F811
    assert init()[0] == 0
    code, said = command("--undo", "--apply")
    assert code == 1 and "was not made by" in said and (new / "single.db").exists()


# ---------------------------------------------------------------------------
# 함께 도는 프로세스
# ---------------------------------------------------------------------------

_HOLD = (
    "import sqlite3, sys\n"
    "conn = sqlite3.connect(sys.argv[1]); print(conn.execute('SELECT count(*) FROM sqlite_master').fetchone(), flush=True)\n"
    "sys.stdin.read()\n"
)


@pytest.mark.parametrize("name", ["graph.db", "doc_store.db", "vectors.db"])
def test_an_idle_process_that_has_a_database_open_stops_the_import(five, name) -> None:
    holder = subprocess.Popen([sys.executable, "-c", _HOLD, str(five.folder / name)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline()
        code, said = command("--apply")
        assert code == 1 and f"{name} is open in another process" in said, said
        assert set(OLD) <= names(five.folder) and not (five.folder / "ledger.json").exists()
    finally:
        holder.communicate("")
    assert command("--apply")[0] == 0


def test_no_process_opens_the_old_files_during_the_import(five, monkeypatch) -> None:
    """사본을 만든 뒤에 쓰면 그 내용은 옛 파일에만 남는다. 옮기기 직전까지 아무도 열지 못해야 한다."""
    from opencrab.stores import _single_layout as layout

    code = ("import sqlite3, sys\n"
            "for path in sys.argv[1:]:\n"
            "    try: sqlite3.connect(path, timeout=0).execute('SELECT * FROM sqlite_master').fetchone(); print('read')\n"
            "    except sqlite3.OperationalError as exc: print(exc)\n")
    said = []

    def try_all():
        paths = [str(five.folder / name) for name in OLD]
        said.append(subprocess.run([sys.executable, "-c", code, *paths], capture_output=True, text=True).stdout.splitlines())

    patched(monkeypatch, layout, "place", before=try_all)
    assert command("--apply")[0] == 0
    assert said == [["database is locked"] * len(OLD)]


@pytest.mark.parametrize("opened", [
    "from opencrab.stores.factory import make_sql_store; store = make_sql_store(Settings()); print(store.available, flush=True)",
    # 여는 도중의 프로세스는 수명 잠금만 쥐고 있다.
    "from opencrab.locking import acquire_file_lock; lock = acquire_file_lock('single.db.lifetime.lock', "
    "Settings().local_data_dir, shared=True, timeout=0); print(True, flush=True)",
], ids=["open", "opening"])
def test_an_open_single_file_stops_the_undo(five, opened) -> None:
    assert command("--apply")[0] == 0
    code = f"import sys\nfrom opencrab.config import Settings\n{opened}\nsys.stdin.read()\n"
    holder = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                              env={**_ENV, "LOCAL_DATA_DIR": str(five.folder), "EMBED_DIM": "4"})
    try:
        assert holder.stdout.readline().strip() == "True"
        code, said = command("--undo", "--apply")
        assert code == 1 and "single.db is open" in said and (five.folder / "single.db").exists(), said
    finally:
        holder.communicate("")
    assert command("--undo", "--apply")[0] == 0


def test_an_idle_registry_connection_cannot_use_the_moved_file(five) -> None:
    """``opencrab.db``만 연 프로세스는 가져오기가 알아보지 못한다. 옮긴 뒤에는 쓰지도, 새 파일을 만들지도 못한다."""
    from sqlalchemy import text

    from opencrab.stores import factory

    cfg = settings_for(five.folder)
    sql = factory.make_sql_store(cfg)
    billing = factory.make_billing_sql_store(cfg, sql)
    try:
        assert command("--apply")[0] == 0
        for store in (sql, billing):
            for _again in range(2):
                with pytest.raises(RuntimeError, match="single SQLite"), store._engine.begin() as conn:
                    conn.execute(text("CREATE TABLE zz_late(a)"))
            store._engine.dispose()
            with pytest.raises(RuntimeError, match="single SQLite"):
                store._engine.connect()
    finally:
        _close_all([sql, billing])
    assert "opencrab.db" not in names(five.folder)
    with closing(sqlite3.connect(five.folder / KEPT / "opencrab.db")) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'zz_late'").fetchone() is None


def once(folder: Path):
    """처음 부를 때만 가져온다."""
    from opencrab.stores.single_import import import_folder

    done = []

    def run() -> None:
        if not done:
            done.append(True)
            import_folder(settings_for(folder))

    return run


@pytest.mark.parametrize("make", ["make_graph_store", "make_doc_store", "make_vector_store"])
def test_a_store_that_waited_for_the_import_is_refused(five, monkeypatch, make) -> None:
    """저장소의 첫 연결은 write.lock을 쥐고 연다. 그 잠금을 기다리는 동안 가져오기가 끝난다."""
    from opencrab.stores import _sqlite_base, factory

    cfg = settings_for(five.folder)
    patched(monkeypatch, _sqlite_base._SqliteConnMixin, "_init_conn_state", after=once(five.folder))
    with pytest.raises(RuntimeError, match="single SQLite"):
        getattr(factory, make)(cfg)
    assert not set(OLD) & names(five.folder)
    check_content(five, single=True)


def test_a_store_that_is_opened_directly_does_not_make_an_old_file(five, monkeypatch) -> None:
    """스크립트는 factory를 거치지 않는다. 그런 저장소는 비가용이 된다."""
    from opencrab.stores import _sqlite_base
    from opencrab.stores.local_graph_store import LocalGraphStore

    patched(monkeypatch, _sqlite_base._SqliteConnMixin, "_init_conn_state", after=once(five.folder))
    with closing(LocalGraphStore(str(five.folder / "graph.db"))) as graph:
        assert not graph.available
    assert not set(OLD) & names(five.folder)


def test_vectors_outside_the_folder_are_refused_after_an_import(new, monkeypatch) -> None:  # noqa: F811
    from opencrab.stores import _sqlite_base, factory

    file = str(new.parent / "outside.db")
    monkeypatch.setenv("VECTOR_DB_FILE", file)
    fill(new, VECTOR_DB_FILE=file)
    cfg = settings_for(new, VECTOR_DB_FILE=file)
    done = []

    def run():
        from opencrab.stores.single_import import import_folder

        if not done:
            done.append(True)
            import_folder(settings_for(new, VECTOR_DB_FILE=file))

    patched(monkeypatch, _sqlite_base._SqliteConnMixin, "_init_conn_state", after=run)
    with pytest.raises(RuntimeError, match="single SQLite"):
        factory.make_vector_store(cfg)


def test_a_backup_that_waited_for_the_import_is_refused(five, monkeypatch, tmp_path) -> None:
    from opencrab import locking
    from opencrab.stores.backup import BackupError, backup_data_dir

    dest = tmp_path / "backups"
    dest.mkdir()
    cfg = settings_for(five.folder)
    patched(monkeypatch, locking, "write_lock", before=once(five.folder))
    with pytest.raises(BackupError, match="single SQLite"):
        backup_data_dir(five.folder, dest, settings=cfg)
    assert os.listdir(dest) == []
    assert (five.folder / "ledger.json").exists()


def test_a_pack_command_that_waited_for_the_import_is_refused(five, monkeypatch) -> None:
    from opencrab import cli, locking

    cfg = settings_for(five.folder)
    patched(monkeypatch, locking, "write_lock", before=once(five.folder))
    with pytest.raises(SystemExit), cli._pack_file(cfg, "graph.db", "test") as (path, _shared):
        raise AssertionError(path)


def test_an_audit_that_met_the_import_is_refused(five, monkeypatch) -> None:
    from opencrab.pack import audit
    from opencrab.versions.admin import AdminError

    cfg = settings_for(five.folder)
    patched(monkeypatch, audit, "_data_versions", before=once(five.folder))
    with pytest.raises(AdminError) as caught:
        audit.audit_packs(cfg, None)
    assert caught.value.error == "store_binding_refused"


# ---------------------------------------------------------------------------
# 끊긴 뒤의 재실행
# ---------------------------------------------------------------------------

MOVES = len(OLD) + 5  # 대장, 옛 파일, 매니페스트, 표식, 수명 잠금, DB. billing.db는 제자리다.
STEPS = 1 + 2 * MOVES + 2


def killer(monkeypatch, at: int, *, after: bool) -> list[str]:
    """목록을 적는 이름 바꾸기부터 세어 ``at``번째 이름 바꾸기, 링크, 지우기의 앞이나 뒤에서 죽는다."""
    from opencrab.stores import _single_layout as layout

    seen: list[str] = []

    def killing(kind, real):
        def step(source, *rest, **options):
            ours = os.path.isabs(str(source)) and "single-root.work-" not in str(source) and not options
            if not ours or not seen and not (kind == "rename" and str(rest[0]).endswith("moves.json")):
                return real(source, *rest, **options)
            seen.append(f"{kind} {source}")
            if len(seen) == at and not after:
                raise Killed
            real(source, *rest)
            if len(seen) == at:
                raise Killed

        return step

    for name in ("rename", "link", "unlink"):
        monkeypatch.setattr(layout.os, name, killing(name, getattr(os, name)))
    return seen


def run_killed(monkeypatch, work, at: int, *, after: bool) -> None:
    with monkeypatch.context() as patch:
        killer(patch, at, after=after)
        with pytest.raises(Killed):
            work()


def test_the_steps_are_all_counted(five, monkeypatch) -> None:
    from opencrab.stores.single_import import import_folder, undo_import

    for work in (import_folder, undo_import):
        with monkeypatch.context() as patch:
            seen = killer(patch, 0, after=False)
            work(settings_for(five.folder))
        assert len(seen) == STEPS, seen


@pytest.mark.parametrize("after,name", [(False, "vectors.db"), (True, "nested/search.db")], ids=["before", "after"])
@pytest.mark.parametrize("at", range(1, STEPS + 1))
@pytest.mark.parametrize("undo", [False, True], ids=["import", "undo"])
def test_a_run_killed_at_any_move_is_finished_by_the_next(five, monkeypatch, undo, at, after, name) -> None:
    """``at``번째의 앞과 그 앞 단계의 뒤는 같은 상태다. 그래서 뒤쪽은 이름을 바꾼 벡터 파일로 돌린다(#1478)."""
    from opencrab.stores.single_import import import_folder, undo_import

    folder = five.folder
    old = {*OLD[:3], name}
    (folder / name).parent.mkdir(exist_ok=True)
    (folder / "vectors.db").rename(folder / name)
    monkeypatch.setenv("VECTOR_DB_FILE", name)
    if undo:
        assert command("--apply")[0] == 0
        use_it(folder)
    work = undo_import if undo else import_folder
    run_killed(monkeypatch, lambda: work(settings_for(folder, VECTOR_DB_FILE=name)), at, after=after)
    done = at + after - 2
    args = ("--undo", "--apply") if undo else ("--apply",)
    if 0 < done < 2 * MOVES:
        assert_closed(folder)
        code, said = command(*args[:-1])
        assert code == 1 and f"opencrab storage import {' '.join(args)}" in said, said
        code, said = command(*(("--apply",) if undo else ("--undo", "--apply")))
        assert code != 0 and " ".join(args) in said, said
    code, said = command(*args)
    # 다 옮긴 뒤 목록까지 지우고 끊겼으면 할 일이 없다.
    assert code == (1 if done > 2 * MOVES else 0), said
    assert not any((folder / gone).exists() for gone in (("single.db", "ledger.json") if undo else old))
    check_content(five, single=not undo, VECTOR_DB_FILE=name)
    if undo:
        assert node_ids(folder / "graph.db") == {"n1"} and usage(folder) == 2 and not (folder / KEPT).exists()
    else:
        assert {str(path.relative_to(folder / KEPT)) for path in (folder / KEPT).rglob("*.db")} == old


def test_an_undo_that_stopped_before_the_first_move_takes_the_locks_again(five, monkeypatch) -> None:
    """아직 단일 파일인 폴더다. 서비스가 다시 연 DB를 치우지 않고, ``init``이 되돌리기를 마저 하지도 않는다."""
    from opencrab.stores.single_import import undo_import

    assert command("--apply")[0] == 0
    run_killed(monkeypatch, lambda: undo_import(settings_for(five.folder)), 1, after=True)
    code = ("import sys\nfrom opencrab.locking import acquire_file_lock\n"
            "lock = acquire_file_lock('single.db.lifetime.lock', sys.argv[1], shared=True, timeout=0)\n"
            "print(True, flush=True); sys.stdin.read()\n")
    holder = subprocess.Popen([sys.executable, "-c", code, str(five.folder)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, env=_ENV)
    try:
        assert holder.stdout.readline().strip() == "True"
        assert command("--undo", "--apply")[0] == 1
    finally:
        holder.communicate("")
    env = {**_ENV, "LOCAL_DATA_DIR": str(five.folder), "EMBED_DIM": "4"}
    done = subprocess.run([sys.executable, "-m", "opencrab.cli", "init"], cwd=five.folder.parent, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    check_content(five, single=True)
    assert command("--undo", "--apply")[0] == 0
    check_content(five, single=False)


def test_the_import_finishes_a_stopped_init_and_says_so(new, monkeypatch) -> None:  # noqa: F811
    run_killed(monkeypatch, init, 4, after=False)
    code, said = command("--apply")
    assert code == 0 and "stopped command was making (init)" in said and KEPT not in said, said


def test_an_interrupt_between_the_moves_is_reported_as_midway(five, monkeypatch) -> None:
    from opencrab.stores import _single_layout as layout

    calls = []

    def interrupt() -> None:
        calls.append(1)
        if len(calls) == 3:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patched(patch, layout, "_make_folder", before=interrupt)
        code, said = command("--apply")
    assert code == 2 and "interrupted" in said, said
    assert command("--apply")[0] == 0
    check_content(five, single=True)


@pytest.mark.parametrize("next_command", ["init", "restore"])
def test_another_command_knows_what_stopped(five, monkeypatch, tmp_path, next_command) -> None:
    """``init``은 끊긴 가져오기를 마저 한다. 복원은 끊긴 되돌리기 위에 쓰지 않는다."""
    from opencrab.stores.single_import import import_folder, undo_import
    from opencrab.stores.single_restore import restore_single

    if next_command == "init":
        run_killed(monkeypatch, lambda: import_folder(settings_for(five.folder)), 6, after=False)
        code, said = init()
        assert code == 0, said
        check_content(five, single=True)
        return
    assert command("--apply")[0] == 0
    run_killed(monkeypatch, lambda: undo_import(settings_for(five.folder)), 6, after=False)
    before, lines = snapshot(five.folder), []
    assert restore_single(tmp_path, settings_for(five.folder), apply=True, on_event=lines.append) == 1
    assert "--undo --apply" in "\n".join(lines) and snapshot(five.folder) == before


def test_an_old_file_that_changed_after_the_stop_is_not_moved(five, monkeypatch) -> None:
    from opencrab.stores.single_import import import_folder

    run_killed(monkeypatch, lambda: import_folder(settings_for(five.folder)), 4, after=False)
    with closing(sqlite3.connect(five.folder / "doc_store.db")) as conn:
        conn.execute("CREATE TABLE zz_late(a)")
        conn.commit()
    before = snapshot(five.folder)
    code, said = command("--apply")
    assert code == 2 and "doc_store.db" in said, said
    assert {name: snapshot(five.folder)[name] for name in before} == before


def test_a_file_made_during_the_moves_is_reported(five, monkeypatch) -> None:
    from opencrab.stores import _single_layout as layout

    with monkeypatch.context() as patch:
        patched(patch, layout, "drop_kept_folder")
        real = layout._fsync

        def late(path, *rest):
            if path == five.folder / KEPT:
                (five.folder / "graph.db").exists() or (five.folder / "opencrab.db-wal").write_bytes(b"x")
            return real(path, *rest)

        patch.setattr(layout, "_fsync", late)
        code, said = command("--apply")
    assert code == 2 and "opencrab.db-wal" in said, said
    (five.folder / "opencrab.db-wal").unlink()
    assert command("--apply")[0] == 0
    check_content(five, single=True)


def write_and_die(five) -> dict[str, str]:
    """노드 하나를 WAL에만 남기고 죽는 프로세스. 쓴 환경을 돌려준다."""
    wal = ("import os, signal, sys\n"
           "from opencrab.config import Settings\n"
           "from opencrab.stores.factory import make_graph_store\n"
           "graph = make_graph_store(Settings())\n"
           "graph.upsert_node('Entity', 'wal', {'pack_id': sys.argv[1], 'name': 'wal'})\n"
           "os.kill(os.getpid(), signal.SIGKILL)\n")
    env = {**_ENV, "LOCAL_DATA_DIR": str(five.folder), "EMBED_DIM": "4"}
    assert subprocess.run([sys.executable, "-c", wal, five.pack], env=env, capture_output=True).returncode == -signal.SIGKILL
    assert (five.folder / "graph.db-wal").stat().st_size > 0
    return env


def test_a_write_after_a_stop_before_the_first_move_is_imported(five, monkeypatch) -> None:
    """첫 파일을 옮기기 전에 끊긴 폴더는 아직 다섯 파일이다. 그 뒤의 쓰기가 앞의 사본 때문에 빠지지 않는다."""
    from opencrab.stores.single_import import import_folder

    run_killed(monkeypatch, lambda: import_folder(settings_for(five.folder)), 1, after=True)
    write_and_die(five)
    code, said = command("--apply")
    assert code == 0, said
    assert node_ids(five.folder / "single.db") == {"n1", "wal"}


def test_a_run_after_a_stop_before_the_first_move_waits_for_a_writer(five, monkeypatch) -> None:
    """대장을 놓기 전의 폴더에는 다섯 파일 서비스가 다시 시작해 쓸 수 있다. 잠금 없이 마저 옮기지 않는다."""
    from opencrab.stores import single_import

    run_killed(monkeypatch, lambda: single_import.import_folder(settings_for(five.folder)), 1, after=True)
    monkeypatch.setattr(single_import, "_LOCK_WAIT", 0.2)
    code = ("import sys\nfrom opencrab.locking import write_lock\n"
            "with write_lock(sys.argv[1]):\n    print(True, flush=True); sys.stdin.read()\n")
    writer = subprocess.Popen([sys.executable, "-c", code, str(five.folder)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, env=_ENV)
    try:
        assert writer.stdout.readline().strip() == "True"
        assert command("--apply")[0] == 1
        assert set(OLD) <= names(five.folder) and not (five.folder / "ledger.json").exists()
    finally:
        writer.communicate("")
    assert command("--apply")[0] == 0


def test_commits_that_are_only_in_the_wal_survive_a_real_kill(five) -> None:
    """앞의 프로세스가 WAL에만 남기고 죽었고, 가져오기도 옮기는 도중에 SIGKILL로 끊긴다."""
    folder = five.folder
    env = write_and_die(five)
    stop = ("import os, signal\n"
            "from opencrab.config import Settings\n"
            "from opencrab.stores import _single_layout\n"
            "from opencrab.stores.single_import import import_folder\n"
            "real, seen = os.link, []\n"
            "def link(a, b, **options):\n"
            "    real(a, b, **options)\n"
            "    seen.extend([b] if 'before-import' in str(b) else [])\n"
            "    if len(seen) == 2: os.kill(os.getpid(), signal.SIGKILL)\n"
            "os.link = link\n"
            "import_folder(Settings())\n")
    done = subprocess.run([sys.executable, "-c", stop], env=env, capture_output=True, text=True)
    assert done.returncode == -signal.SIGKILL, done.stderr
    assert_closed(folder)
    assert any(name.startswith("single-root.work-") for name in names(folder))
    code, said = command("--apply")
    assert code == 0, said
    assert node_ids(folder / "single.db") == node_ids(folder / KEPT / "graph.db") == {"n1", "wal"}
    assert json.loads((folder / "manifest.json").read_text())["moved"] == ["graph.db", "doc_store.db", "opencrab.db", "vectors.db"]
    assert command("--undo", "--apply")[0] == 0
    assert node_ids(folder / "graph.db") == {"n1", "wal"}
    check_content(five, single=False)


_IMPORT = ("storage", "import")


def test_import_and_undo_run_log(five):
    folder = five.folder
    plan = run_cli(folder, *_IMPORT)
    assert not plan.stderr and "Nothing was changed" in plan.stdout
    result = run_cli(folder, *_IMPORT, "--apply")
    assert "The folder uses one file now" in result.stdout
    events = events_for(result, "storage_import", ["start", "copy", "place", "check", "completed"])
    assert {row["mode"] for row in events} == {"import"}
    assert str(folder) not in result.stderr and five.pack not in result.stderr
    undo = run_cli(folder, *_IMPORT, "--undo", "--apply")
    assert "The separate files are back" in undo.stdout
    back = events_for(undo, "storage_import", ["start", "place", "completed"])
    assert {row["mode"] for row in back} == {"undo"}
    assert back[0]["run_id"] != events[0]["run_id"]


@pytest.mark.parametrize("error,end", [("LayoutError", "failed"), ("KeyboardInterrupt", "cancelled")])
@pytest.mark.parametrize("undo", [False, True])
def test_import_interruption_and_resume(five, error, end, undo):
    """첫 링크를 걸고 멈춘 뒤 같은 명령을 다시 부른다."""
    args = [*_IMPORT, "--apply"]
    if undo:
        from opencrab.stores.single_import import import_folder

        import_folder(settings_for(five.folder))
        args.append("--undo")
    setup = f"""
from opencrab.config import get_settings
from opencrab.stores import _single_layout as layout
from opencrab.stores._single_layout import LayoutError
sync = layout._fsync
def stop(*args, **kwargs):
    sync(*args, **kwargs)
    if layout.stopped_midway(get_settings().local_data_dir):
        raise {error}("private-error")
layout._fsync = stop
"""
    result = run_cli(five.folder, *args, setup=setup, code=2)
    events = events_for(result, "storage_import", ["start", end] if undo else ["start", "copy", end])
    assert not result.stdout and "private-error" in result.stderr
    assert events[-1]["error_type"] == ("StartedError" if error == "LayoutError" else error)
    for marker in (str(five.folder), five.pack, "private-error", "source text one"):
        assert marker not in json.dumps(events)
    resumed = run_cli(five.folder, *args)
    phases = ["start", "place", "completed"] if undo else ["start", "place", "check", "completed"]
    again = events_for(resumed, "storage_import", phases)
    assert again[0]["mode"] == ("undo" if undo else "import")
    assert all(row["mode"] == "resume" for row in again[1:])
    assert again[-1]["run_id"] != events[-1]["run_id"]


@pytest.mark.parametrize("setup", [
    "logging.getLogger('opencrab.stores.single_import').info = lambda *args: 1 / 0", BROKEN,
])
def test_import_log_error_preserves_result(five, setup):
    result = run_cli(five.folder, *_IMPORT, "--apply", setup=setup)
    assert not result.stderr and "The folder uses one file now" in result.stdout
    check_content(five, single=True)
    undo = run_cli(five.folder, *_IMPORT, "--undo", "--apply", setup=setup)
    assert not undo.stderr and "The separate files are back" in undo.stdout
    check_content(five, single=False)


@pytest.mark.parametrize("table,file", [
    ("doc_nodes", "vectors.db"), ("doc_sources", "vectors.db"),
    ("vectors", "vectors.db"), ("vectors", "doc_store.db"), ("vectors", "custom.db"),
])
def test_import_checks_owners_before_moving_any_file(new, monkeypatch, table, file):  # noqa: F811
    """한 표에만 소유 팩이 없다. 확인과 거부는 파일을 보존하고 강제 이관은 같은 수를 남긴다."""
    from opencrab.pack.audit import audit_packs

    monkeypatch.setenv("VECTOR_DB_FILE", file)
    fill(new, VECTOR_DB_FILE=file)
    cfg = settings_for(new, VECTOR_DB_FILE=file)
    stores = _make_four(cfg)
    try:
        _, docs, vec, _ = stores
        docs.upsert_node_doc("concept", "Entity", "old", {"pack_id": "[old]"})
        if table == "doc_nodes":
            docs.upsert_node_doc("concept", "Entity", "missing", {})
        elif table == "doc_sources":
            docs.upsert_source("missing", "sample", {})
        else:
            vec.upsert_texts(["sample"], metadatas=[{}], ids=["missing"])
    finally:
        _close_all(stores)

    counts = {name: int(name == table) for name in ("doc_nodes", "doc_sources", "vectors")}
    before = snapshot(new)
    for args, expected in (([], 0), (["--apply"], 1), (["--apply", "--accept-unowned"], 0)):
        code, said = command(*args)
        assert code == expected, said
        assert all(f"{name}={count}" in said for name, count in counts.items()), said
        if "--accept-unowned" not in args:
            assert "--accept-unowned" in said and "backfill-pack-id" in said and "reload" in said
            assert "nodes_skipped" in said and "--assume-pack-id" in said
            assert snapshot(new) == before
    tables = audit_packs(settings_for(new, VECTOR_DB_FILE=file), None)["checks"]["rows_without_pack"]["tables"]
    assert {name: tables.get(name, {}).get("count", 0) for name in counts} == counts


def test_import_rechecks_owners_after_taking_locks(five, monkeypatch):
    """사전 확인 뒤에 원문의 팩이 빠지면 잠근 원본에서 거부한다."""
    from opencrab.stores import single_import

    def change():
        with closing(sqlite3.connect(five.folder / "doc_store.db")) as conn:
            conn.execute("UPDATE doc_sources SET metadata = '{}'")
            conn.commit()

    patched(monkeypatch, single_import, "_held", before=change)
    code, said = command("--apply")
    assert code == 1 and "doc_sources=1" in said, said
    assert not (five.folder / KEPT).exists() and not (five.folder / "single.db").exists()


@pytest.mark.parametrize("case", ["registered", "filename", "array"])
def test_import_uses_registered_source_only_when_pack_id_is_absent(five, case):
    """등록된 팩을 source에 적은 옛 원문은 이관한 뒤에도 그 팩으로 다시 쓸 수 있다."""
    from opencrab.stores.sql_store import shared_write_unit

    metadata: dict[str, object] = {"source": "notes.txt" if case == "filename" else five.pack}
    if case == "array":
        metadata["pack_id"] = []
    with closing(sqlite3.connect(five.folder / "doc_store.db")) as conn:
        conn.execute("UPDATE doc_sources SET metadata = ? WHERE source_id = 'src1'", (json.dumps(metadata),))
        conn.commit()

    before = snapshot(five.folder)
    for args, expected in (((), 0), (("--apply",), 0 if case == "registered" else 1)):
        code, said = command(*args)
        assert code == expected, said
        if case == "registered":
            assert "Rows without" not in said, said
        else:
            assert "Rows without an owner pack" in said and "doc_sources=1" in said, said
            assert snapshot(five.folder) == before
    if case != "registered":
        return

    stores = _make_four(settings_for(five.folder))
    try:
        _, docs, _, sql = stores
        with shared_write_unit(sql):
            sql.shared_file.validate_pack_writes({five.pack: sql.shared_file.pack_incarnation(five.pack)})
            docs.upsert_source("src1", "revised text", {"pack_id": five.pack})
        assert docs.get_source("src1")["text"] == "revised text"
    finally:
        _close_all(stores)


# ---------------------------------------------------------------------------
# #1456: 사라진 원본 표, 끊긴 명령과 사용량 DB의 곁파일
# ---------------------------------------------------------------------------


def _drop_tables(path: Path, *lost: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        for table in lost:
            conn.execute(f"DROP TABLE {table}")


def test_a_registry_from_before_users_is_not_a_loss(five) -> None:
    """첫 판의 등록부에는 사용자, 토큰, 팩 표가 없다. 명령은 전처럼 사용자가 없다고 거부한다."""
    from opencrab.stores import single_import

    with closing(sqlite3.connect(five.folder / "doc_store.db")) as conn:
        conn.execute("UPDATE doc_sources SET metadata = ?", (json.dumps({"source": five.pack}),))
        conn.commit()
    _drop_tables(five.folder / "opencrab.db", "api_tokens", "packs", "users")
    before = snapshot(five.folder)
    for args in ((), ("--apply",)):
        code, said = command(*args)
        assert code == 1 and "No user exists" in said and "lost source tables" not in said, said
    cfg = settings_for(five.folder)
    sources = single_import._sources(cfg, five.folder)
    for item in sources:
        single_import._check_tables(item.name, item.path)
    assert "doc_sources=1" in single_import.owner_warning(cfg, sources)  # 등록된 팩이 없으므로 source로 메우지 않는다.
    assert snapshot(five.folder) == before


@pytest.mark.parametrize("undo", [False, True], ids=["import", "undo"])
@pytest.mark.parametrize("name,lost", [
    ("doc_store.db", ["doc_sources"]), ("doc_store.db", ["doc_nodes", "doc_sources", "audit_log"]), ("opencrab.db", ["packs"]),
])
def test_a_lost_source_table_stops_both_directions(five, undo, name, lost) -> None:
    """사본을 만들면 빠진 표가 빈 표로 생긴다. 그 전에 남은 표와 원문 무결성 기록으로 유실을 안다."""
    folder = five.folder
    if undo:
        assert command("--apply")[0] == 0
    _drop_tables((folder / KEPT if undo else folder) / name, *lost)
    before = snapshot(folder)
    for options in ((), ("--apply",)):
        code, said = command(*(("--undo",) if undo else ()), *options)
        assert code == 1 and f"{name} lost source tables: {', '.join(lost)}." in said, said
        assert snapshot(folder) == before


def test_a_table_lost_before_the_lock_stops_the_import(five, monkeypatch) -> None:
    from opencrab.stores import single_import

    patched(monkeypatch, single_import, "_held", before=lambda: _drop_tables(five.folder / "doc_store.db", "doc_sources"))
    code, said = command("--apply", "--accept-unowned")
    assert code == 1 and "doc_store.db lost source tables: doc_sources." in said, said
    assert not (five.folder / KEPT).exists() and not (five.folder / "single.db").exists()


def test_a_store_without_the_later_tables_moves_both_ways(five) -> None:
    """옛 판의 문서 DB에는 원문 무결성 표와 검색 색인이 없다."""
    _drop_tables(five.folder / "doc_store.db", "doc_source_integrity", "doc_sources_fts")
    for args in ((), ("--undo",)):
        code, said = command(*args, "--apply")
        assert code == 0, said
    check_content(five, single=False)


@pytest.mark.parametrize("mode,side", [("DELETE", "journal"), ("WAL", "wal")])
def test_undo_refuses_changes_beside_a_kept_file(five, mode, side) -> None:
    """되돌리기는 본체만 옮긴다. 저널과 WAL에만 있는 변경은 보존 폴더에 남는다."""
    assert command("--apply")[0] == 0
    kept = five.folder / KEPT / "doc_store.db"
    paths = [kept, Path(f"{kept}-{side}")]
    with closing(sqlite3.connect(kept, isolation_level=None)) as conn:
        conn.execute(f"PRAGMA journal_mode={mode}")
        conn.execute("PRAGMA cache_size=1")
        conn.execute("BEGIN")
        conn.execute("CREATE TABLE zz_more(a)")
        conn.executemany("INSERT INTO zz_more VALUES (?)", [("x" * 500,)] * 500)
        if mode == "WAL":
            conn.execute("COMMIT")
        killed = [path.read_bytes() for path in paths]
    for path, data in zip(paths, killed, strict=True):
        path.write_bytes(data)
    before = snapshot(five.folder)
    code, said = command("--undo", "--apply")
    assert code == 1 and f"{KEPT}/doc_store.db-{side} has changes" in said, said
    assert snapshot(five.folder) == before
    with closing(sqlite3.connect(kept)) as conn:  # 안내한 명령이 하는 일이다.
        assert "PRAGMA quick_check" in said and conn.execute("PRAGMA quick_check").fetchone() == ("ok",)
    assert not paths[1].exists()
    # 내용이 없는 WAL과 다 써서 머리를 지운 저널은 막지 않는다.
    paths[1].write_bytes(b"" if mode == "WAL" else bytes(512))
    code, said = command("--undo", "--apply")
    assert code == 0, said


def test_a_stopped_undo_refuses_changes_beside_a_kept_file(five, monkeypatch) -> None:
    from opencrab.stores.single_import import undo_import

    assert command("--apply")[0] == 0
    run_killed(monkeypatch, lambda: undo_import(settings_for(five.folder)), 2, after=True)
    side = five.folder / KEPT / "doc_store.db-wal"
    side.write_bytes(b"committed later")
    before = snapshot(five.folder)
    code, said = command("--undo", "--apply")
    assert code == 2 and f"{KEPT}/{side.name} has changes" in said and snapshot(five.folder) == before, said


def _stopped_with(five, monkeypatch, name: str, *, undo: bool, at: int) -> None:
    """벡터 파일의 이름이 ``name``인 폴더에서 가져오기나 되돌리기가 ``at``번째 단계 뒤에 끊긴 상태를 만든다."""
    from opencrab.stores.single_import import import_folder, undo_import

    folder = five.folder
    (folder / name).parent.mkdir(exist_ok=True)
    (folder / "vectors.db").rename(folder / name)
    if undo:
        import_folder(settings_for(folder, VECTOR_DB_FILE=name))
    work = undo_import if undo else import_folder
    run_killed(monkeypatch, lambda: work(settings_for(folder, VECTOR_DB_FILE=name)), at, after=True)


@pytest.mark.parametrize("undo,place", [(True, ""), (False, ""), (False, KEPT)], ids=["undo", "import", "import-kept"])
@pytest.mark.parametrize("name,suffix", [("search.db", "-wal"), ("nested/search.db", "-shm"), ("nested/search.db", "-journal")])
def test_a_stopped_command_does_not_mix_a_side_file_into_a_custom_vector_file(five, monkeypatch, undo, place, name, suffix) -> None:
    """옮길 목록의 이름으로 본다. 지금 설정의 ``VECTOR_DB_FILE``이 달라도 거부한다(#1478)."""
    folder, args = five.folder, ("--undo", "--apply") if undo else ("--apply",)
    _stopped_with(five, monkeypatch, name, undo=undo, at=3)
    side = folder / place / f"{name}{suffix}"
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_bytes(b"of another copy")
    before = snapshot(folder)
    code, said = command(*args)
    assert code == 2 and f"{side.relative_to(folder)} must not be" in said, said
    assert snapshot(folder) == before
    side.unlink()
    assert command(*args)[0] == 0
    check_content(five, single=not undo, VECTOR_DB_FILE=name)


def test_a_stopped_import_goes_on_beside_the_side_file_of_a_kept_file(five, monkeypatch) -> None:
    """보존 폴더에 이미 놓인 DB를 열어 본 프로세스가 남긴 것이다. 새 DB에는 섞이지 않는다."""
    _stopped_with(five, monkeypatch, "search.db", undo=False, at=1 + 2 * (1 + len(OLD)))
    kept = five.folder / KEPT / "search.db"
    assert kept.exists() and not (five.folder / "search.db").exists()
    Path(f"{kept}-wal").write_bytes(b"later")
    assert command("--apply")[0] == 0
    assert Path(f"{kept}-wal").read_bytes() == b"later"
    check_content(five, single=True, VECTOR_DB_FILE="search.db")


def test_an_undo_needs_the_billing_file_that_stays(five) -> None:
    """가져온 뒤에는 과금 파일이 늘 있다. 사라졌으면 첫 파일을 옮기기 전에 알린다."""
    (five.folder / "billing.db").unlink()  # 처음부터 없던 폴더는 가져오면서 만든다.
    assert command("--apply")[0] == 0
    (five.folder / "billing.db").rename(five.folder.parent / "billing.db")
    before = snapshot(five.folder)
    for args in (("--undo",), ("--undo", "--apply")):
        code, said = command(*args)
        assert code == 1 and "billing.db is missing" in said, said
    assert {name: value for name, value in snapshot(five.folder).items() if name not in LOCKS} == {
        name: value for name, value in before.items() if name not in LOCKS}
    (five.folder.parent / "billing.db").rename(five.folder / "billing.db")
    assert command("--undo", "--apply")[0] == 0
    check_content(five, single=False)


@pytest.mark.parametrize("undo", [False, True], ids=["import", "undo"])
def test_a_stopped_command_needs_the_billing_file_that_stays(five, monkeypatch, undo) -> None:
    """제자리에 둔 과금 파일이 사라졌으면 빈 파일로 대신하지 않는다."""
    folder, args = five.folder, ("--undo", "--apply") if undo else ("--apply",)
    _stopped_with(five, monkeypatch, "search.db", undo=undo, at=3)
    (folder / "billing.db").rename(folder.parent / "billing.db")
    before = snapshot(folder)
    code, said = command(*args)
    assert code == 2 and "billing.db is missing" in said and snapshot(folder) == before, said
    (folder.parent / "billing.db").rename(folder / "billing.db")
    assert command(*args)[0] == 0 and usage(folder) == 1


@pytest.mark.parametrize("undo", [False, True], ids=["import", "undo"])
def test_a_stopped_folder_that_cannot_be_inspected_is_not_a_lost_database(five, monkeypatch, undo) -> None:
    """목록을 볼 수 없으면 백업에서 되돌리라고 하지 않는다. 볼 수 있게 되면 이어 간다."""
    from opencrab.stores._single_file import UnreadableFolderError, reject_single_root

    folder, args = five.folder, ("--undo", "--apply") if undo else ("--apply",)
    _stopped_with(five, monkeypatch, "search.db", undo=undo, at=3)
    before = snapshot(folder)
    with permission(folder / "single-root.new", 0):
        code, said = command(*args)
        # 단일 root의 표식을 이미 보았다. 비가용으로 넘기는 형이 아니어야 한다.
        with pytest.raises(RuntimeError, match="requires SINGLE_SQLITE_FILE.*moves.json cannot be inspected") as refused:
            reject_single_root(str(folder))
    assert not isinstance(refused.value, UnreadableFolderError)
    assert code == 1 and said.count("cannot be inspected") == 1 and "Restore" not in said, said
    assert snapshot(folder) == before
    assert command(*args)[0] == 0
    check_content(five, single=not undo, VECTOR_DB_FILE="search.db")


def test_a_finished_import_does_not_need_the_staging_folder(five, monkeypatch) -> None:
    """파일을 다 놓은 뒤에는 임시 폴더를 치우지 못하거나 볼 수 없어도 끝난 전환이다."""
    from opencrab.stores import _single_layout as layout

    staging = five.folder / layout.STAGING
    with permission(five.folder, 0o700), monkeypatch.context() as patch:
        patched(patch, layout, "discard_staging",
                before=lambda: staging.chmod(0o400) if (five.folder / layout.SINGLE).exists() else None)
        code, said = command("--apply")
    try:
        assert code == 0 and staging.is_dir(), said
        check_content(five, single=True)
        assert not layout.unfinished(five.folder)
    finally:
        staging.chmod(0o700)
    assert command("--undo", "--apply")[0] == 0
    check_content(five, single=False)


@pytest.mark.parametrize("file", ["vectors.db", "doc_store.db"])
def test_the_name_of_the_vector_table_is_not_evidence(new, monkeypatch, file) -> None:  # noqa: F811
    monkeypatch.setenv("VECTOR_COLLECTION", "graph_migration_receipts")
    monkeypatch.setenv("VECTOR_DB_FILE", file)
    fill(new)
    for args in ((), ("--undo",)):
        code, said = command(*args, "--apply")
        assert code == 0, said


@pytest.mark.parametrize("undo", [False, True], ids=["import", "undo"])
@pytest.mark.parametrize("wal", [False, True], ids=["journal", "wal"])
def test_a_stopped_command_goes_on_beside_the_side_files_of_billing(five, monkeypatch, undo, wal) -> None:
    from opencrab.stores import single_import

    folder = five.folder
    if undo:
        assert command("--apply")[0] == 0

    def billing() -> dict[str, str]:
        return {name: value for name, value in snapshot(folder).items() if name.startswith("billing.db")}

    with closing(sqlite3.connect(folder / "billing.db", isolation_level=None)) as conn:
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE only_in_the_wal(a)")
        else:
            conn.execute("BEGIN")
            conn.execute("DELETE FROM billing_events")
        before = billing()
        assert {"billing.db-wal", "billing.db-shm"} <= set(before) if wal else "billing.db-journal" in before
        work = single_import.undo_import if undo else single_import.import_folder
        run_killed(monkeypatch, lambda: work(settings_for(folder)), 2, after=True)
        code, said = command(*(("--undo",) if undo else ()), "--apply")
        assert code == 0 and billing() == before, said
    assert usage(folder) == 1
    assert ("only_in_the_wal" in tables([folder / "billing.db"])) is wal


def test_a_stopped_command_needs_the_billing_file_of_the_side_files(five, monkeypatch) -> None:
    from opencrab.stores.single_import import import_folder

    run_killed(monkeypatch, lambda: import_folder(settings_for(five.folder)), 2, after=True)
    (five.folder / "billing.db").rename(five.folder / "billing.db-wal")
    before = snapshot(five.folder)
    code, said = command("--apply")
    assert code == 2 and "billing.db-wal must not be" in said and snapshot(five.folder) == before, said


@pytest.mark.parametrize("at", [2, 2 * MOVES + 1], ids=["before", "after"])
def test_a_new_billing_file_does_not_take_an_old_wal(five, monkeypatch, at) -> None:
    """새 파일을 놓기 앞과 뒤에 끊긴 명령 모두 남의 곁파일을 거부한다."""
    from opencrab.stores.single_import import import_folder

    (five.folder / "billing.db").unlink()
    side = five.folder / "billing.db-wal"
    side.write_bytes(b"old")
    before = snapshot(five.folder)
    code, said = command("--apply")
    assert code == 1 and side.name in said and snapshot(five.folder) == before, said
    side.unlink()
    run_killed(monkeypatch, lambda: import_folder(settings_for(five.folder)), at, after=True)
    assert (five.folder / "billing.db").exists() is (at > 2)
    side.write_bytes(b"old")
    code, said = command("--apply")
    assert code == 2 and side.name in said and side.read_bytes() == b"old", said
