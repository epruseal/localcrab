"""새 폴더에 단일 root를 만드는 복원과 배치의 자동 판별(#973 단계 3a)."""

from __future__ import annotations

import contextlib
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
    """파일마다 내용의 해시. 잠금 파일은 쥔 쪽의 기록이 바뀌므로 이름만 본다."""
    if not folder.exists():
        return {"": "missing"}

    def content(path: Path) -> str:
        if not path.is_file() or path.name.endswith(".lock"):
            return "folder" if path.is_dir() else "lock"
        return hashlib.sha256(path.read_bytes()).hexdigest()

    return {str(path.relative_to(folder)): content(path) for path in sorted(folder.rglob("*"))}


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
    "ledger.json", "single.db", "opencrab.db", "vectors.db", "single.db-wal", "single.db.lifetime.lock",
    "single.db.restore-saved-1", "data-dir-id", "delete-pack-journals", "packs/a.json", "graph.kuzu", "notes.txt",
    "single-root.new", "single-root.new/MANIFEST.json", "single-root.new/single.db", "write.lock/a.txt", "billing.db.lock/a.txt",
])
def test_a_folder_with_any_other_file_is_not_new(lost, name):
    target = lost.folder / name
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")
    before = snapshot(lost.folder)
    for apply in (False, True):
        rc, said = restore(lost.set_dir, settings_for(lost.folder), apply=apply)
        assert rc == 1, said
        assert snapshot(lost.folder) == before
    if name != "single.db":  # single.db만 있으면 기존 root의 점검이 거부한다.
        assert name.split("/")[0] in said


def test_a_set_inside_the_new_folder_is_kept(lost):
    """임시 폴더의 이름에 둔 세트도 지우지 않는다."""
    lost.folder.mkdir()
    for name in ("sets", "single-root.new"):
        inside = lost.folder / name
        shutil.copytree(lost.set_dir, inside)
        before = snapshot(lost.folder)
        rc, said = restore(inside, settings_for(lost.folder))
        assert rc == 1 and name in said and snapshot(lost.folder) == before
        shutil.rmtree(inside)


def test_a_link_at_the_staging_name_is_kept(lost):
    mine = lost.folder.parent / "mine"
    mine.mkdir()
    lost.folder.mkdir()
    (lost.folder / "single-root.new").symlink_to(mine)
    assert restore(lost.set_dir, settings_for(lost.folder))[0] == 1
    assert (lost.folder / "single-root.new").is_symlink()


def test_empty_leftovers_do_not_stop_a_new_root(lost):
    """잠금 파일과, 표식을 쓰기 전에 끊긴 빈 임시 폴더는 새 폴더의 것이다. 폴더 밖의 벡터 파일은 상관없다."""
    lost.folder.mkdir()
    (lost.folder / "write.lock").touch()
    (lost.folder / "single-root.new").mkdir()
    outside = lost.folder.parent / "elsewhere.db"
    outside.write_bytes(b"x")
    rc, said = restore(lost.set_dir, settings_for(lost.folder, VECTOR_DB_FILE=str(outside)))
    assert rc == 0, said
    assert set(os.listdir(lost.folder)) - LOCKS == ROOT_FILES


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


def test_a_set_that_lost_a_table_leaves_the_folder_new(lost):
    from tests.test_single_restore import _rewrite_manifest_hashes

    conn = sqlite3.connect(lost.set_dir / "single.db")
    try:
        conn.execute("DROP TABLE doc_nodes")
        conn.commit()
    finally:
        conn.close()
    _rewrite_manifest_hashes(lost.set_dir)
    rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 1 and "doc_nodes" in said, said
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


def patched(monkeypatch, module, name, before=None, after=None):
    """``module.name``의 앞뒤에 할 일을 끼운다."""
    real = getattr(module, name)

    def wrapper(*args, **kwargs):
        if before:
            before()
        result = real(*args, **kwargs)
        if after:
            after()
        return result

    monkeypatch.setattr(module, name, wrapper)


def test_a_file_made_during_the_copy_is_refused(lost, monkeypatch):
    from opencrab.stores import _single_layout as layout

    patched(monkeypatch, layout, "seal", after=lambda: (lost.folder / "opencrab.db").write_bytes(b"x"))
    rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 1 and "opencrab.db" in said
    assert set(os.listdir(lost.folder)) - LOCKS == {"opencrab.db"}


@pytest.mark.parametrize("name", ["opencrab.db", "vectors.db", "notes.txt", "single-root.new/notes.txt"])
def test_a_file_made_during_the_moves_is_reported(lost, monkeypatch, name):
    """마지막 확인 뒤에 다른 프로세스가 파일을 만들면 성공이라고 하지 않는다. 치우고 다시 실행하면 끝난다."""
    from opencrab.stores import _single_layout as layout

    with monkeypatch.context() as patch:
        patched(patch, layout, "_move_all", before=lambda: (lost.folder / name).write_bytes(b"x"))
        rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 2 and name in said
    assert (lost.folder / name).read_bytes() == b"x"
    (lost.folder / name).unlink()
    rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 0, said
    assert set(os.listdir(lost.folder)) - LOCKS == ROOT_FILES


def test_a_copy_that_disappears_before_its_move_is_reported(lost, monkeypatch):
    from opencrab.stores import _single_layout as layout

    patched(monkeypatch, layout, "_move_all", before=lambda: (lost.folder / "single-root.new" / "billing.db").unlink())
    rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 2 and "billing.db is missing" in said


def test_the_exit_code_tells_whether_a_file_was_placed(lost, monkeypatch):
    """첫 파일의 자리를 남이 먼저 차지하면 1, 모두 놓은 뒤에 잠금을 풀다 실패하면 2다."""
    from opencrab.stores import _single_layout as layout
    from opencrab.stores import single_restore

    with monkeypatch.context() as patch:
        patched(patch, layout, "_move_all", before=lambda: (lost.folder / "ledger.json").write_text("mine"))
        rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 1 and "ledger.json" in said
    assert set(os.listdir(lost.folder)) - LOCKS == {"ledger.json"} and (lost.folder / "ledger.json").read_text() == "mine"
    (lost.folder / "ledger.json").unlink()

    @contextlib.contextmanager
    def failing_release(*_args, **_kwargs):
        yield
        raise OSError("release failed")

    with monkeypatch.context() as patch:
        patch.setattr(single_restore, "file_lock", failing_release)
        rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 2 and "release failed" in said
    _close_all(_make_four(settings_for(lost.folder)))


def test_a_root_that_is_not_found_after_the_moves_is_not_a_success(lost, monkeypatch):
    """잠금을 푼 뒤 결속을 확인하기 전에 다른 프로세스가 다섯 파일을 만든 경우다."""
    from opencrab.stores import _single_layout as layout

    patched(monkeypatch, layout, "place", after=lambda: (lost.folder / "opencrab.db").write_bytes(b"x"))
    rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 2 and "opencrab.db must not be" in said


def test_a_file_made_right_before_a_move_is_not_overwritten(lost, monkeypatch):
    from opencrab.stores import _single_layout as layout

    real = os.link

    def link(source, target):
        if Path(target).name == "billing.db":
            Path(target).write_bytes(b"someone else")
        real(source, target)

    monkeypatch.setattr(layout.os, "link", link)
    rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 2 and "billing.db" in said
    assert (lost.folder / "billing.db").read_bytes() == b"someone else"


def test_init_waits_for_a_restore_and_uses_its_root(lost, monkeypatch):
    """복원과 ``init``이 같은 새 폴더에서 겹치면 뒤의 것이 앞의 결과를 쓴다."""
    from click.testing import CliRunner

    from opencrab import cli, locking

    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(lost.folder.parent / "none.env"))
    work = lost.folder.parent / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    real, restored = locking.file_lock, []

    def file_lock(name, *args, **kwargs):
        if name == "bootstrap.lock" and not restored:  # init이 잠금을 기다리는 동안 복원이 끝났다.
            restored.append(True)
            restored.append(restore(lost.set_dir, settings_for(lost.folder)))
        return real(name, *args, **kwargs)

    monkeypatch.setattr(locking, "file_lock", file_lock)
    result = CliRunner().invoke(cli.main, ["init"])
    assert restored[1][0] == 0, restored
    assert result.exit_code == 0 and "already bootstrapped" in result.output, result.output
    assert "opencrab.db" not in os.listdir(lost.folder)


@pytest.mark.parametrize("state", ["stopped", "busy"])
def test_init_refuses_a_folder_that_a_restore_is_making(lost, monkeypatch, state):
    from click.testing import CliRunner

    from opencrab import cli, locking

    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(lost.folder.parent / "none.env"))
    work = lost.folder.parent / "work"
    work.mkdir()
    monkeypatch.chdir(work)

    def file_lock(*_args, **_kwargs):
        if state == "busy":
            raise TimeoutError("timed out waiting for bootstrap.lock")
        (lost.folder / "ledger.json").write_text("{}")
        return contextlib.nullcontext()

    monkeypatch.setattr(locking, "file_lock", file_lock)
    result = CliRunner().invoke(cli.main, ["init"])
    assert result.exit_code == 1 and "Cannot set up" in result.output, result.output
    assert not {"opencrab.db", "graph.db"} & set(os.listdir(lost.folder))
    assert os.listdir(work) == []  # 데이터 폴더에서 실행할 수도 있으므로 .env도 잠금 안에서만 만든다.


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

# 목록을 적는 이름 바꾸기 하나, 파일마다 링크와 지우기, 임시 폴더의 목록과 표식 지우기다.
STEPS = 1 + 2 * len(ROOT_FILES) + 2


def killer(monkeypatch, at: int, *, after: bool):
    """임시 폴더의 파일에 하는 ``at``번째 이름 바꾸기, 링크, 지우기의 앞이나 뒤에서 죽는다."""
    from opencrab.stores import _single_layout as layout

    seen = []

    def killing(real):
        def step(source, *rest, **options):
            if "single-root.new" not in str(source):
                return real(source, *rest, **options)
            seen.append(source)
            if len(seen) == at and not after:
                raise Killed
            real(source, *rest)
            if len(seen) == at:
                raise Killed

        return step

    for name in ("rename", "link", "unlink"):
        monkeypatch.setattr(layout.os, name, killing(getattr(os, name)))
    return seen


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
    with pytest.raises((RuntimeError, OSError, ValueError)):
        factory.make_sql_store(settings_for(folder, SINGLE_SQLITE_FILE=str(folder / "single.db")))
    after = snapshot(folder)
    assert {name for name in after if name not in before} <= LOCKS
    assert {name: after.get(name) for name in before} == before


@pytest.mark.parametrize("after", [False, True], ids=["before", "after"])
@pytest.mark.parametrize("at", range(1, STEPS + 1))
def test_a_run_killed_at_any_move_is_finished_by_the_next(lost, monkeypatch, at, after):
    other = other_set(lost)
    with monkeypatch.context() as patch:
        killer(patch, at, after=after)
        with pytest.raises(Killed):
            restore(lost.set_dir, settings_for(lost.folder))
    done = at + after - 2  # 끝낸 링크와 지우기의 수. 목록을 적는 이름 바꾸기는 세지 않는다.
    midway = 0 < done < 2 * len(ROOT_FILES)
    if midway:
        assert_closed(lost.folder)
        before = snapshot(lost.folder)
        assert restore(other, settings_for(lost.folder), apply=False)[0] == 0 and snapshot(lost.folder) == before

    # 다른 세트로 다시 실행한다. 첫 파일을 옮기기 전이면 새 세트를, 옮긴 뒤이면 끊긴 명령의 파일을 쓴다. 목록까지
    # 지운 뒤이면 이미 있는 root의 복원이라, 식별자가 다른 세트를 거부한다. 어느 쪽이든 root는 온전하다.
    rc, said = restore(other, settings_for(lost.folder))
    assert rc == (1 if done > 2 * len(ROOT_FILES) else 0), said
    left = set(os.listdir(lost.folder)) - LOCKS
    assert left == ROOT_FILES or (rc == 1 and left == ROOT_FILES | {"single-root.new"})
    assert ("zz_other" in _plain_table_counts(lost.folder / "single.db")) is (done <= 0)
    _close_all(_make_four(settings_for(lost.folder)))


def test_dropping_an_old_copy_can_be_killed(lost, monkeypatch):
    """앞의 임시 폴더를 버리는 도중에 끊겨도 그 폴더는 여전히 자기 것이다."""
    for at in (1, 2, 3):
        with monkeypatch.context() as patch:
            killer(patch, at, after=False)
            with pytest.raises(Killed):
                restore(lost.set_dir, settings_for(lost.folder))
    assert "single-root.new" in os.listdir(lost.folder)
    rc, said = restore(lost.set_dir, settings_for(lost.folder))
    assert rc == 0, said
    assert set(os.listdir(lost.folder)) - LOCKS == ROOT_FILES


def test_a_list_left_beside_a_used_root_is_not_a_stopped_command(lost, monkeypatch):
    """다 옮긴 뒤에 끊기고 그 root를 이미 썼으면, 복원은 준 세트로 되돌린다. 목록은 막지 않는다."""
    with monkeypatch.context() as patch:
        killer(patch, STEPS - 1, after=False)
        with pytest.raises(Killed):
            restore(lost.set_dir, settings_for(lost.folder))
    assert (lost.folder / "single-root.new" / "moves.json").exists()
    conn = sqlite3.connect(lost.folder / "single.db")
    try:
        conn.execute("CREATE TABLE zz_later(a)")
        conn.commit()
    finally:
        conn.close()
    from opencrab.stores.backup import backup_single_root

    dest = lost.folder.parent / "later"
    dest.mkdir()
    settings = settings_for(lost.folder)
    made = backup_single_root(lost.folder, dest, settings=settings).set_dir
    rc, said = restore(made, settings)
    assert rc == 0 and any(".restore-saved-" in name for name in os.listdir(lost.folder)), said


def test_the_steps_are_all_counted(lost, monkeypatch):
    seen = killer(monkeypatch, 0, after=False)
    assert restore(lost.set_dir, settings_for(lost.folder))[0] == 0
    assert len(seen) == STEPS
    assert set(os.listdir(lost.folder)) - LOCKS == ROOT_FILES


@pytest.mark.parametrize("second", range(1, 7))
def test_the_finishing_run_can_be_killed_too(lost, monkeypatch, second):
    with monkeypatch.context() as patch:
        killer(patch, 6, after=False)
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
        "real, seen = os.link, []\n"
        "def link(a, b):\n"
        "    real(a, b); seen.append(b)\n"
        "    if len(seen) == 4: os.kill(os.getpid(), signal.SIGKILL)\n"
        "os.link = link\n"
        "restore_single(sys.argv[1], Settings(LOCAL_DATA_DIR=sys.argv[2]), apply=True)\n"
    )
    done = subprocess.run([sys.executable, "-c", code, str(lost.set_dir), str(lost.folder)], capture_output=True)
    assert done.returncode == -signal.SIGKILL, done.stderr
    assert_closed(lost.folder)
    assert restore(lost.set_dir, settings_for(lost.folder))[0] == 0
    assert set(os.listdir(lost.folder)) - LOCKS == ROOT_FILES


def stop_midway(lost, monkeypatch):
    """대장과 매니페스트를 옮기고 끊긴 폴더를 만든다."""
    with monkeypatch.context() as patch:
        killer(patch, 6, after=False)
        with pytest.raises(Killed):
            restore(lost.set_dir, settings_for(lost.folder))
    assert {"ledger.json", "manifest.json"} == set(os.listdir(lost.folder)) - LOCKS - {"single-root.new"}


def damage_waiting(folder):
    with open(folder / "single-root.new" / "billing.db", "ab") as handle:
        handle.write(b"\0")


def link_waiting(folder):
    waiting = folder / "single-root.new" / "billing.db"
    shutil.copy(waiting, folder.parent / "copy.db")
    waiting.unlink()
    waiting.symlink_to(folder.parent / "copy.db")


def change_ledger(folder):
    ledger = json.loads((folder / "ledger.json").read_text())
    (folder / "ledger.json").write_text(json.dumps({**ledger, "state": "ready"}))


def empty_list(folder):
    (folder / "single-root.new" / "moves.json").write_text('{"command": "restore", "files": {}}')


def lose_waiting(folder):
    (folder / "single-root.new" / "marker.json").unlink()


def add_a_file_to_the_copies(folder):
    (folder / "single-root.new" / "notes.txt").write_text("mine")


def link_the_list(folder):
    moves = folder / "single-root.new" / "moves.json"
    shutil.copy(moves, folder.parent / "moves.json")
    moves.unlink()
    moves.symlink_to(folder.parent / "moves.json")


def folder_as_the_marker(folder):
    marker = folder / "single-root.new" / "made-by-localcrab"
    marker.unlink()
    marker.mkdir()


def add_a_registry(folder):
    (folder / "opencrab.db").write_bytes(b"")


@pytest.mark.parametrize("change", [
    damage_waiting, link_waiting, change_ledger, empty_list, lose_waiting, add_a_registry, add_a_file_to_the_copies,
    link_the_list, folder_as_the_marker,
], ids=lambda change: change.__name__)
def test_a_changed_folder_is_not_finished(lost, monkeypatch, change):
    stop_midway(lost, monkeypatch)
    change(lost.folder)
    before = snapshot(lost.folder)
    for apply, code in ((False, 1), (True, 2)):
        rc, said = restore(lost.set_dir, settings_for(lost.folder), apply=apply)
        assert rc == code, said
        assert snapshot(lost.folder) == before


def test_an_unexpected_file_at_the_target_stops_the_move(lost, monkeypatch):
    stop_midway(lost, monkeypatch)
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


@pytest.mark.parametrize("raw", [b"", b"[]", b"{", b"\xff", "fifo", "link"])
def test_a_ledger_that_cannot_be_read_is_not_a_root(tmp_path, monkeypatch, tmp_path_factory, raw):
    from opencrab.stores import factory

    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    if raw == "fifo":
        os.mkfifo(tmp_path / "ledger.json")
    elif raw == "link":
        real = tmp_path_factory.mktemp("real") / "ledger.json"
        real.write_text('{"state": "authorized"}')
        (tmp_path / "ledger.json").symlink_to(real)
    else:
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


@pytest.mark.parametrize("vectors", ["vectors.db", "nested/vectors.db", "{outside}/vectors.db"])
def test_no_vector_file_is_made_for_a_folder_that_is_not_ready(tmp_path, monkeypatch, vectors):
    from opencrab.stores import factory

    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    folder, outside = tmp_path / "data", tmp_path / "outside"
    for made in (folder / "nested", outside):
        made.mkdir(parents=True)
    (folder / "ledger.json").write_text("{}")
    before = snapshot(tmp_path)
    with pytest.raises(RuntimeError, match="single SQLite root"):
        factory.make_vector_store(settings_for(folder, VECTOR_DB_FILE=vectors.format(outside=outside)))
    assert snapshot(tmp_path) == before


def test_the_vault_import_uses_the_folder_it_is_given(tmp_path, monkeypatch):
    """설정의 폴더가 단일 root여도 받은 다섯 파일 폴더에 쓴다. 단일 root를 주면 거부한다."""
    from opencrab.config import get_settings
    from scripts import import_obsidian_vault as script

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    get_settings.cache_clear()
    assert get_settings().single_file_detected
    five = tmp_path / "five"
    five.mkdir()
    seen = []

    class SeenError(Exception):
        pass

    def make(settings):
        seen.append(settings)
        raise SeenError

    monkeypatch.setattr(script, "make_graph_store", make)
    with pytest.raises(SeenError):
        script._import_vault_unlocked(tmp_path, five, [])
    assert (seen[0].local_data_dir, seen[0].single_sqlite_file) == (str(five), "")
    before = snapshot(built.root)
    with pytest.raises(RuntimeError, match="single SQLite root"):
        script.import_vault(tmp_path, built.root)
    assert snapshot(built.root) == before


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


@pytest.mark.parametrize("where", ["file", "environment"])
@pytest.mark.parametrize("given", ["single", "five"])
def test_backup_reads_the_layout_of_the_folder_it_is_given(tmp_path, monkeypatch, capsys, given, where):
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
    if where == "file":
        monkeypatch.delenv("LOCAL_DATA_DIR")
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "default.env"))
    (tmp_path / "default.env").write_text(f"LOCAL_DATA_DIR={default}\nEMBED_DIM={_DIM}\n")
    from opencrab.config import get_settings

    get_settings.cache_clear()
    assert get_settings().local_data_dir == str(default)
    assert _main(["--data-dir", str(target), "--list"]) == 0
    listed = capsys.readouterr().out
    assert ("graph.db" in listed, "single.db" in listed) == (given == "five", given == "single")
    assert _main(["--data-dir", str(target), "--to", str(dest)]) == 0, capsys.readouterr().err
    (made,) = dest.iterdir()
    assert (made / "single.db").exists() is (given == "single")
    assert (made / "graph.db").exists() is (given == "five")
