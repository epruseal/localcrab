"""새 폴더에 단일 root를 만드는 복원과 배치의 자동 판별(#973 단계 3a)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_factory_single_file import (
    _DIM,
    _authorized_and_pointed,
    _close_all,
    _make_four,
    _plain_table_counts,
    _point_at,
)
from tests.test_factory_single_file import _fresh_single_registry as single_registry  # noqa: F401
from tests.test_single_backup import _backup

# 저장소를 열거나 명령을 돌리면 정상으로 생기는 이름이다.
LOCKS = {"write.lock", "bootstrap.lock", "billing.db.lock", "single.db-wal", "single.db-shm"}
ROOT_FILES = {"ledger.json", "manifest.json", "marker.json", "single.db", "billing.db", "single.db.lifetime.lock"}


class Killed(BaseException):
    """강제 종료를 흉내 낸다. ``except Exception``의 정리가 돌지 않는다."""


def settings_for(folder: Path, **overrides):
    from opencrab.config import Settings

    return Settings(**{"STORAGE_MODE": "sqlite", "LOCAL_DATA_DIR": str(folder), "EMBED_DIM": _DIM, **overrides})


def snapshot(folder: Path) -> dict[str, str]:
    if not folder.exists():
        return {"": "missing"}
    return {
        str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "folder"
        for path in sorted(folder.rglob("*"))
    }


def restore(set_dir, settings, *, apply=True) -> tuple[int, str]:
    from opencrab.stores.single_restore import restore_single

    lines: list[str] = []
    return restore_single(set_dir, settings, apply=apply, on_event=lines.append), "\n".join(lines)


def metadata(folder: Path) -> tuple:
    conn = sqlite3.connect(f"{(folder / 'single.db').as_uri()}?mode=ro", uri=True)
    try:
        return conn.execute("SELECT root, database_path, db_uuid, generation FROM single_file_metadata").fetchone()
    finally:
        conn.close()


@pytest.fixture
def lost(tmp_path, monkeypatch):
    """백업 세트를 만들고 원래 root를 지운 뒤, 비어 있는 새 폴더를 가리킨다."""
    built = _authorized_and_pointed(tmp_path, monkeypatch)
    built.set_dir = _backup(built, tmp_path / "backups").set_dir
    built.old = metadata(built.root)
    shutil.rmtree(built.root)
    built.folder = tmp_path / "again"
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    _point_at(monkeypatch, built.folder)
    return built


@pytest.mark.parametrize("explicit", [False, True], ids=["found", "set"])
def test_a_set_makes_a_root_in_a_new_folder(lost, explicit):
    from opencrab.auth import get_local_user
    from opencrab.stores.backup import backup_single_root, verify_backup_set
    from opencrab.stores.sql_store import shared_write_unit

    path = lost.folder / "single.db"
    settings = settings_for(lost.folder, **({"SINGLE_SQLITE_FILE": str(path)} if explicit else {}))
    rc, said = restore(lost.set_dir, settings, apply=False)
    assert rc == 0 and "dry-run" in said and not lost.folder.exists()

    rc, said = restore(lost.set_dir, settings)
    assert rc == 0, said
    assert set(os.listdir(lost.folder)) - LOCKS == ROOT_FILES
    # 복원을 부른 프로세스가 이미 쥔 설정도 새 root를 본다.
    assert settings.single_sqlite_file == str(path) and settings.single_file_detected is not explicit
    for name in ("single.db", "billing.db"):
        assert _plain_table_counts(lost.folder / name) == _plain_table_counts(lost.set_dir / name)
    root, database, uuid, generation = metadata(lost.folder)
    assert (root, database) == (str(lost.folder), str(path))
    assert uuid != lost.old[2] and generation != lost.old[3]

    fresh = settings_for(lost.folder)
    assert fresh.single_sqlite_file == str(path)
    stores = _make_four(fresh)
    try:
        graph, docs, vec, sql = stores
        assert graph.get_node("Entity", "n1") and docs.get_source("src1")["text"] == "source text one"
        assert vec.count() == 1 and get_local_user(sql).user_id == lost.owner
        with shared_write_unit(sql):
            sql.shared_file.validate_pack_writes({lost.pack_id: lost.incarnations[0]})
            graph.upsert_node("Entity", "n2", {"pack_id": lost.pack_id, "name": "node two"})
        assert graph.get_node("Entity", "n2")
    finally:
        _close_all(stores)
    dest = lost.folder.parent / "backups2"
    dest.mkdir()
    made = backup_single_root(lost.folder, dest, settings=fresh).set_dir
    assert verify_backup_set(made)

    # 이미 있는 root의 복원은 지금 그대로다. 옛 파일을 보존 이름으로 남긴다.
    rc, said = restore(made, settings_for(lost.folder))
    assert rc == 0 and any(".restore-saved-" in name for name in os.listdir(lost.folder)), said


def test_a_set_with_versions_gets_a_new_epoch(tmp_path, monkeypatch):
    from opencrab.versions import admin

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    old = settings_for(built.root)
    assert admin.install_apply(old)["result"] == "installed"
    before = admin.verify_store(old, file=None)
    set_dir = _backup(built, tmp_path / "backups").set_dir
    folder = tmp_path / "again"
    _point_at(monkeypatch, folder)
    assert restore(set_dir, settings_for(folder))[0] == 0
    after = admin.verify_store(settings_for(folder), file=None)
    assert after["ok"] and after["digest"] == before["digest"]
    assert after["record_line"]["epoch"] != before["record_line"]["epoch"]


@pytest.mark.parametrize("name", [
    "ledger.json", "manifest.json", "marker.json", "single.db", "graph.db", "doc_store.db", "opencrab.db", "vectors.db",
    "billing.db", "single.db-wal", "opencrab.db-journal", "delete-pack-journals/a.json", "graph.kuzu",
])
def test_a_folder_with_any_product_file_is_not_new(lost, name):
    target = lost.folder / name
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")
    before = snapshot(lost.folder)
    for apply in (False, True):
        rc, said = restore(lost.set_dir, settings_for(lost.folder), apply=apply)
        assert rc == 1, said
        assert snapshot(lost.folder) == before
    if name != "single.db":  # single.db만 있으면 기존 root의 점검이 거부한다.
        assert name.split("/")[0].split(".kuzu")[0] in said or "removed backend" in said


def test_other_files_do_not_stop_a_new_root(lost):
    lost.folder.mkdir()
    (lost.folder / "notes.txt").write_text("mine")
    (lost.folder / "delete-pack-journals").mkdir()
    assert restore(lost.set_dir, settings_for(lost.folder))[0] == 0
    assert (lost.folder / "notes.txt").read_text() == "mine"


@pytest.mark.parametrize("bad", [
    {"STORAGE_MODE": "pg"}, {"VECTOR_BACKEND": "pgvector"}, {"SINGLE_SQLITE_FILE": "{folder}/other.db"},
], ids=["pg", "pgvector", "other-name"])
def test_a_setting_that_cannot_use_one_file_is_refused(lost, bad):
    values = {key: value.format(folder=lost.folder) for key, value in bad.items()}
    rc, said = restore(lost.set_dir, settings_for(lost.folder, **values))
    assert rc == 1 and not lost.folder.exists(), said


def test_a_path_that_sqlite_urls_cut_is_refused(lost, monkeypatch):
    real = lost.folder.parent / "data?old"
    real.mkdir()
    lost.folder.symlink_to(real)
    rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 1 and "'?'" in said and os.listdir(real) == []


def test_a_damaged_set_leaves_the_folder_new(lost):
    with open(lost.set_dir / "billing.db", "ab") as handle:
        handle.write(b"x")
    assert restore(lost.set_dir, settings_for(lost.folder))[0] == 1
    assert not lost.folder.exists()


def test_a_copy_that_differs_from_the_set_is_refused(lost, monkeypatch):
    """세트는 온전한데 복사가 어긋난 경우다. 사용량 DB의 빈 자리라서 행 수로는 드러나지 않는다."""
    from opencrab.stores import single_restore

    real = single_restore._copy_file

    def damaged(source, target):
        real(source, target)
        if target.name == "billing.db":
            with open(target, "ab") as handle:
                handle.write(b"\0" * 4096)

    monkeypatch.setattr(single_restore, "_copy_file", damaged)
    rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 1 and "sha256" in said and "billing.db" in said
    assert set(os.listdir(lost.folder)) <= LOCKS


def test_a_failure_before_the_first_move_leaves_nothing(lost, monkeypatch):
    from opencrab.stores import _single_layout as layout

    def full(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(layout, "_bind_database", full)
    rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 1 and "No space left" in said
    assert set(os.listdir(lost.folder)) <= LOCKS


def test_the_folder_is_checked_again_inside_the_lock(lost, monkeypatch):
    from opencrab.stores import single_restore

    real = single_restore._set_files

    def slow(set_dir):
        lost.folder.mkdir(exist_ok=True)
        (lost.folder / "graph.db").write_bytes(b"x")  # 점검과 잠금 사이에 다른 프로세스가 만들었다.
        return real(set_dir)

    monkeypatch.setattr(single_restore, "_set_files", slow)
    rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 1 and "graph.db" in said
    assert (lost.folder / "graph.db").read_bytes() == b"x" and "ledger.json" not in os.listdir(lost.folder)


def test_a_busy_layout_lock_is_refused(lost, monkeypatch):
    from opencrab.stores import single_restore

    lost.folder.mkdir()
    monkeypatch.setattr(single_restore, "_WRITE_LOCK_TIMEOUT", 0.2)
    code = (
        "import sys; from opencrab.locking import file_lock\n"
        "with file_lock('bootstrap.lock', sys.argv[1]):\n    print('held', flush=True); sys.stdin.readline()\n"
    )
    holder = subprocess.Popen([sys.executable, "-c", code, str(lost.folder)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        assert restore(lost.set_dir, settings_for(lost.folder))[0] == 1
        assert os.listdir(lost.folder) == ["bootstrap.lock"]
    finally:
        holder.communicate("\n")


# ---------------------------------------------------------------------------
# 끊긴 뒤의 재실행
# ---------------------------------------------------------------------------

RENAMES = 1 + len(ROOT_FILES)  # 목록을 적는 이름 바꾸기 하나와 파일 여섯


def killer(monkeypatch, at: int, *, after: bool):
    """``at``번째 이름 바꾸기의 앞이나 뒤에서 죽는다."""
    from opencrab.stores import _single_layout as layout

    real, seen = os.rename, []

    def rename(source, target):
        seen.append(target)
        if len(seen) == at and not after:
            raise Killed
        real(source, target)
        if len(seen) == at:
            raise Killed

    monkeypatch.setattr(layout.os, "rename", rename)


def other_set(lost) -> Path:
    """내용이 다른 유효한 세트. 다시 실행한 명령이 어느 세트를 썼는지 가른다."""
    from tests.test_single_restore import _rewrite_manifest_hashes

    other = lost.set_dir.parent / "other"
    shutil.copytree(lost.set_dir, other)
    conn = sqlite3.connect(other / "single.db")
    try:
        conn.execute("CREATE TABLE zz_other(a)")
        conn.commit()
    finally:
        conn.close()
    _rewrite_manifest_hashes(other)
    return other


def assert_closed(folder: Path) -> None:
    """옮기는 도중의 폴더는 설정이 있든 없든 열리지 않고 아무 파일도 생기지 않는다."""
    from opencrab.stores import factory

    before = snapshot(folder)
    found = settings_for(folder)
    assert found.single_sqlite_file == ""
    for make in (factory.make_graph_store, factory.make_sql_store, factory.make_doc_store, factory.make_vector_store):
        with pytest.raises(RuntimeError, match="Run the same command again"):
            store = make(found)
            if not store.available:  # SQL 저장소는 거부를 비가용으로 알린다.
                store.close()
                raise RuntimeError("Run the same command again")
    with pytest.raises((RuntimeError, OSError)):
        factory.make_sql_store(settings_for(folder, SINGLE_SQLITE_FILE=str(folder / "single.db")))
    after = snapshot(folder)
    assert {name for name in after if name not in before} <= LOCKS


@pytest.mark.parametrize("after", [False, True], ids=["before", "after"])
@pytest.mark.parametrize("at", range(1, RENAMES + 1))
def test_a_run_killed_at_any_move_is_finished_by_the_next(lost, monkeypatch, at, after):
    other = other_set(lost)
    with monkeypatch.context() as patch:
        killer(patch, at, after=after)
        with pytest.raises(Killed):
            restore(lost.set_dir, settings_for(lost.folder))
    moved = at + after - 2  # 옮긴 파일의 수. 목록을 적는 이름 바꾸기는 세지 않는다.
    if 0 < moved < len(ROOT_FILES):
        assert_closed(lost.folder)

    # 다른 세트로 다시 실행한다. 첫 파일을 옮기기 전이면 새 세트를, 옮긴 뒤이면 끊긴 명령의 파일을 쓴다.
    rc, said = restore(other, settings_for(lost.folder))
    assert rc == 0, said
    assert set(os.listdir(lost.folder)) - LOCKS == ROOT_FILES
    assert ("zz_other" in _plain_table_counts(lost.folder / "single.db")) is (moved <= 0)
    _close_all(_make_four(settings_for(lost.folder)))


@pytest.mark.parametrize("second", range(1, 5))
def test_the_finishing_run_can_be_killed_too(lost, monkeypatch, second):
    with monkeypatch.context() as patch:
        killer(patch, 3, after=False)
        with pytest.raises(Killed):
            restore(lost.set_dir, settings_for(lost.folder))
    with monkeypatch.context() as patch:
        killer(patch, second, after=True)
        with pytest.raises(Killed):
            restore(lost.set_dir, settings_for(lost.folder))
    rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 0, said
    assert set(os.listdir(lost.folder)) - LOCKS == ROOT_FILES
    _close_all(_make_four(settings_for(lost.folder)))


def test_a_real_kill_leaves_the_same_state(lost, monkeypatch):
    code = (
        "import os, signal, sys\n"
        "from opencrab.config import Settings\n"
        "from opencrab.stores.single_restore import restore_single\n"
        "real, seen = os.rename, []\n"
        "def rename(a, b):\n"
        "    real(a, b); seen.append(b)\n"
        "    if len(seen) == 4: os.kill(os.getpid(), signal.SIGKILL)\n"
        "os.rename = rename\n"
        "restore_single(sys.argv[1], Settings(LOCAL_DATA_DIR=sys.argv[2]), apply=True)\n"
    )
    done = subprocess.run([sys.executable, "-c", code, str(lost.set_dir), str(lost.folder)], capture_output=True)
    assert done.returncode == -signal.SIGKILL, done.stderr
    assert_closed(lost.folder)
    assert restore(lost.set_dir, settings_for(lost.folder))[0] == 0
    assert set(os.listdir(lost.folder)) - LOCKS == ROOT_FILES


def test_an_unexpected_file_at_the_target_stops_the_move(lost, monkeypatch):
    with monkeypatch.context() as patch:
        killer(patch, 3, after=False)
        with pytest.raises(Killed):
            restore(lost.set_dir, settings_for(lost.folder))
    (lost.folder / "billing.db").write_bytes(b"someone else")
    rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 2 and "billing.db" in said
    assert (lost.folder / "billing.db").read_bytes() == b"someone else"
    (lost.folder / "billing.db").unlink()
    assert restore(lost.set_dir, settings_for(lost.folder))[0] == 0


# ---------------------------------------------------------------------------
# 배치의 판별
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("state, files, found", [
    ("authorized", ("single.db",), True),
    ("ready", ("single.db",), False),
    (None, ("single.db",), False),
    ("authorized", (), False),
    ("authorized", ("single.db", "graph.db"), False),
    ("authorized", ("single.db", "opencrab.db"), False),
    ("authorized", ("single.db", "vectors.db"), True),  # 다섯 파일의 표지가 아니다. 폴더 밖을 가리킬 수도 있다.
])
def test_which_folders_are_read_as_one_file(tmp_path, monkeypatch, state, files, found):
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    folder = tmp_path / "data"
    folder.mkdir()
    link = tmp_path / "link"
    link.symlink_to(folder)
    if state:
        (folder / "ledger.json").write_text(json.dumps({"state": state}))
    for name in files:
        (folder / name).write_bytes(b"")
    before = snapshot(folder)
    for given in (folder, link):
        settings = settings_for(given)
        assert settings.single_sqlite_file == (str(folder / "single.db") if found else "")
        assert settings.single_file_detected is found
    assert settings_for(folder, STORAGE_MODE="pg").single_sqlite_file == ""
    named = settings_for(folder, SINGLE_SQLITE_FILE="/elsewhere/single.db")
    assert named.single_sqlite_file == "/elsewhere/single.db" and not named.single_file_detected
    assert snapshot(folder) == before


@pytest.mark.parametrize("raw", [b"", b"[]", b"{", b"\xff"])
def test_a_ledger_that_cannot_be_read_is_not_a_root(tmp_path, monkeypatch, raw):
    from opencrab.stores import factory

    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    (tmp_path / "ledger.json").write_bytes(raw)
    (tmp_path / "single.db").write_bytes(b"")
    settings = settings_for(tmp_path)
    assert settings.single_sqlite_file == ""
    with pytest.raises(RuntimeError, match="single SQLite root"):
        factory.make_graph_store(settings)
    assert set(os.listdir(tmp_path)) == {"ledger.json", "single.db"}


def test_the_refusal_names_a_store_file_beside_the_single_database(tmp_path, monkeypatch):
    from opencrab.stores import factory

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    (built.root / "opencrab.db").write_bytes(b"")
    with pytest.raises(RuntimeError, match="opencrab.db must not be in the folder"):
        factory.make_graph_store(settings_for(built.root))


def test_init_accepts_a_found_root_and_keeps_it(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from opencrab.cli import main

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "none.env"))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    counts = _plain_table_counts(built.root / "single.db")
    result = CliRunner().invoke(main, ["init"])
    assert result.exit_code == 0 and "already bootstrapped" in result.output, result.output
    assert _plain_table_counts(built.root / "single.db") == counts
    assert not {"graph.db", "opencrab.db"} & set(os.listdir(built.root))


@pytest.mark.parametrize("given", ["single", "five"])
def test_backup_reads_the_layout_of_the_folder_it_is_given(tmp_path, monkeypatch, capsys, given):
    """``--data-dir``이 설정의 폴더와 다르면 준 폴더의 배치를 따른다."""
    from opencrab.stores.backup import _main

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "none.env"))
    five = tmp_path / "live"
    target, default = (built.root, five) if given == "single" else (five, built.root)
    _point_at(monkeypatch, default)
    dest = tmp_path / "sets"
    dest.mkdir()
    monkeypatch.delenv("LOCAL_DATA_DIR")
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "default.env"))
    (tmp_path / "default.env").write_text(f"LOCAL_DATA_DIR={default}\nEMBED_DIM={_DIM}\n")
    from opencrab.config import get_settings

    get_settings.cache_clear()
    assert get_settings().local_data_dir == str(default)
    assert _main(["--data-dir", str(target), "--to", str(dest)]) == 0, capsys.readouterr().err
    (made,) = dest.iterdir()
    assert (made / "single.db").exists() is (given == "single")
    assert (made / "graph.db").exists() is (given == "five")
