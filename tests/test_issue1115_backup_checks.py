"""#1115: 단일 파일 백업은 사본의 무결성을 한 번만 검사한다. 줄인 검사가 놓치는 바이트가 없어야 한다."""
from __future__ import annotations

import errno
import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from opencrab.stores import backup as bk
from tests.test_factory_single_file import (
    _authorized_and_pointed,
    _single_env,
    _single_settings,
)
from tests.test_factory_single_file import (
    _fresh_single_registry as _fresh_single_registry,  # noqa: F401
)
from tests.test_live_backup_510 import _set_dir, _Settings
from tests.test_live_backup_510 import live_dir as live_dir  # noqa: F401
from tests.test_single_restore import (
    _rewrite_manifest_hashes,
    _zero_page_that_only_integrity_check_sees,
)

FILES = ["billing.db", "single.db"]


@pytest.fixture
def checks(monkeypatch):
    """``integrity_check``를 실행한 파일의 이름. 어느 코드가 실행했든 센다."""
    seen: list[str] = []
    connect = sqlite3.connect

    def traced(database, *args, **kwargs):
        conn = connect(database, *args, **kwargs)
        name = Path(str(database).split("?")[0]).name
        conn.set_trace_callback(lambda sql: seen.append(name) if "integrity_check" in sql.lower() else None)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    return seen


@pytest.fixture
def built(tmp_path, monkeypatch):
    return _authorized_and_pointed(tmp_path, monkeypatch)


def _backup(built, dest: Path):
    dest.mkdir(exist_ok=True)
    return bk.backup_single_root(built.root, dest, settings=_single_settings(built.root))


def _edit(set_dir: Path, change) -> None:
    path = set_dir / bk.MANIFEST_NAME
    manifest = json.loads(path.read_text(encoding="utf-8"))
    change(manifest)
    path.write_text(json.dumps(manifest), encoding="utf-8")


def _damaged(set_dir: Path, target: Path) -> Path:
    """표는 읽히고 검사만 실패하는 세트. ``sha256``과 표시는 손상된 바이트에 맞다."""
    shutil.copytree(set_dir, target)
    _zero_page_that_only_integrity_check_sees(set_dir / "single.db", target / "single.db")
    _rewrite_manifest_hashes(target)
    return target


def test_one_backup_checks_each_copy_once(built, tmp_path, checks):
    outcome = _backup(built, tmp_path / "bk")
    assert sorted(checks) == FILES
    assert {rel: meta["integrity_check"] for rel, meta in outcome.manifest["files"].items()} == dict.fromkeys(FILES, "ok")

    checks.clear()
    report = bk.verify_backup_set(outcome.set_dir, trust_recorded_check=True)
    assert checks == [] and report["files_verified"] == 2
    assert report["sqlite_integrity_checked"] == [] and sorted(report["sqlite_integrity_recorded"]) == FILES

    report = bk.verify_backup_set(outcome.set_dir)
    assert sorted(checks) == FILES
    assert sorted(report["sqlite_integrity_checked"]) == FILES and report["sqlite_integrity_recorded"] == []


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("moment", ["during the check", "after the check", "after the manifest", "after the last hash"])
def test_a_copy_that_changes_after_its_hash_is_not_published(built, tmp_path, monkeypatch, moment, name):
    """검사 앞에서 계산한 sha256을 적으므로, 검사가 보지 못한 바이트에 표시가 붙지 않는다.

    마지막 sha256 대조 뒤의 변경은 파일의 상태(크기와 시각 등)로 찾는다."""
    dest = tmp_path / "bk"

    def spoil(path: Path) -> None:
        # 표를 더한 파일도 integrity_check를 통과한다. 크기나 sha256만 다르다.
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE added_later(a)")
        conn.close()

    if moment == "during the check":
        original = bk._readonly_integrity

        def check(path):
            original(path)
            if path.name == name:
                spoil(path)

        monkeypatch.setattr(bk, "_readonly_integrity", check)
    elif moment == "after the check":
        original_finish = bk._finish_jobs

        def finish(jobs, pins, staging, *args, **kwargs):
            original_finish(jobs, pins, staging, *args, **kwargs)
            spoil(staging / name)

        monkeypatch.setattr(bk, "_finish_jobs", finish)
    elif moment == "after the last hash":
        original_recovery = bk._verify_single_db_recovery

        def recovery(staging, *args):
            original_recovery(staging, *args)
            spoil(staging / name)

        monkeypatch.setattr(bk, "_verify_single_db_recovery", recovery)
    else:
        original_write = bk._write_manifest

        def write(staging, *args, **kwargs):
            manifest = original_write(staging, *args, **kwargs)
            spoil(staging / name)
            return manifest

        monkeypatch.setattr(bk, "_write_manifest", write)
    reason = {
        "during the check": f"{name} changed during its check",
        "after the last hash": f"changed during the verification: {name}",
    }.get(moment, rf"{name}: (size|sha256) differs")
    with pytest.raises(bk.BackupError, match=reason):
        _backup(built, dest)
    assert list(dest.iterdir()) == []


def test_the_hash_and_the_check_cover_the_same_bytes(built, tmp_path, monkeypatch):
    """검사하는 동안만 다른 내용이었다가 돌아온 사본. ``sha256``은 앞뒤가 같다."""
    original = bk._readonly_integrity

    def check(path):
        held = path.read_bytes()
        path.write_bytes(held)
        original(path)

    monkeypatch.setattr(bk, "_readonly_integrity", check)
    dest = tmp_path / "bk"
    with pytest.raises(bk.BackupError, match="changed during its check"):
        _backup(built, dest)
    assert list(dest.iterdir()) == []


def test_the_default_checks_the_recovery_files_last(built, tmp_path, monkeypatch):
    """파일의 상태에 나타나지 않는 변경도, 복구 블록이 읽기 전이면 검사가 찾는다."""
    set_dir = _backup(built, tmp_path / "bk").set_dir
    broken = _damaged(set_dir, tmp_path / "broken") / "single.db"
    original = bk._verify_single_db_recovery

    def recovery(root, *args):
        shutil.copyfile(broken, root / "single.db")
        original(root, *args)

    monkeypatch.setattr(bk, "_stat_mark", lambda path: (0,))
    monkeypatch.setattr(bk, "_verify_single_db_recovery", recovery)
    with pytest.raises(bk.BackupError, match="integrity_check|does not open"):
        bk.verify_backup_set(set_dir)


@pytest.mark.parametrize("change", ["touch", "rewrite", "remove", "replace"])
@pytest.mark.parametrize("trust", [False, True])
def test_a_set_that_changes_during_a_verification_fails(built, tmp_path, monkeypatch, trust, change):
    """발행한 세트의 ``--verify``도 같은 함수다. 내용과 크기가 같아도 다른 파일이거나 다시 쓴 파일이면 실패한다."""
    set_dir = _backup(built, tmp_path / "bk").set_dir
    original = bk._verify_single_db_recovery

    def recovery(root, *args):
        original(root, *args)
        path = root / "billing.db"
        if change == "touch":
            path.touch()
        elif change == "rewrite":
            before = path.stat()
            path.write_bytes(path.read_bytes())
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        elif change == "remove":
            path.unlink()
        else:
            shutil.copy2(path, tmp_path / "same")
            (tmp_path / "same").replace(path)

    monkeypatch.setattr(bk, "_verify_single_db_recovery", recovery)
    with pytest.raises(bk.BackupError, match="changed during the verification"):
        bk.verify_backup_set(set_dir, trust_recorded_check=trust)


def test_a_file_that_changes_while_the_next_one_is_read_fails(built, tmp_path, monkeypatch):
    set_dir = _backup(built, tmp_path / "bk").set_dir
    original = bk._hash_file

    def hashed(path):
        digest = original(path)
        if path.name == "billing.db":
            path.touch()
        return digest

    monkeypatch.setattr(bk, "_hash_file", hashed)
    with pytest.raises(bk.BackupError, match="changed during the verification: billing.db"):
        bk.verify_backup_set(set_dir)


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize("moment", ["backup_sqlite", "_write_manifest", "verify_backup_set"])
def test_a_set_with_a_side_file_of_sqlite_is_not_published(built, tmp_path, monkeypatch, moment, suffix):
    """``-wal``이 있으면 SQLite가 읽는 내용이 검사한 파일과 다르다. 정상 WAL이 손상된 본체를 가리는 경우도 거부한다."""
    dest = tmp_path / "bk"
    original = getattr(bk, moment)

    def leave() -> None:
        (next(dest.glob(".backup-staging*")) / f"billing.db{suffix}").write_bytes(b"")

    def step(*args, **kwargs):
        if moment == "_write_manifest":  # 매니페스트에 함께 적힌다.
            leave()
        result = original(*args, **kwargs)
        if moment != "_write_manifest":
            leave()
        return result

    monkeypatch.setattr(bk, moment, step)
    with pytest.raises(bk.BackupError, match=f"unexpected files beside the copies: billing.db{suffix}"):
        _backup(built, dest)
    assert list(dest.iterdir()) == []


def test_the_check_reads_the_database_file_alone(built, tmp_path, monkeypatch):
    """사본의 유일한 검사는 ``immutable``이다. 다른 방식은 옆의 WAL을 함께 읽는다."""
    opened: list[str] = []
    connect = sqlite3.connect

    def traced(database, *args, **kwargs):
        conn = connect(database, *args, **kwargs)
        conn.set_trace_callback(lambda sql: opened.append(str(database)) if "integrity_check" in sql.lower() else None)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    _backup(built, tmp_path / "bk")
    assert len(opened) == 2 and all(uri.endswith("?mode=ro&immutable=1") for uri in opened)


def test_a_damaged_copy_is_not_published(built, tmp_path, monkeypatch):
    sound = _backup(built, tmp_path / "sound").set_dir
    broken = _damaged(sound, tmp_path / "broken") / "single.db"
    original = bk.backup_sqlite

    def copy(source, destination, **kwargs):
        original(source, destination, **kwargs)
        if destination.name == "single.db":
            shutil.copyfile(broken, destination)

    monkeypatch.setattr(bk, "backup_sqlite", copy)
    dest = tmp_path / "bk"
    with pytest.raises(bk.BackupError, match="integrity_check|does not open"):
        _backup(built, dest)
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("mark", [None, "", "failed", True, ["ok"]])
def test_a_set_without_the_mark_is_checked(built, tmp_path, checks, mark):
    """표시를 적지 않던 판이 만든 세트. 기록을 믿으라고 해도 검사한다."""
    set_dir = _backup(built, tmp_path / "bk").set_dir

    def change(manifest) -> None:
        for meta in manifest["files"].values():
            del meta["integrity_check"]
            if mark is not None:
                meta["integrity_check"] = mark

    _edit(set_dir, change)
    checks.clear()
    report = bk.verify_backup_set(set_dir, trust_recorded_check=True)
    assert sorted(checks) == FILES == sorted(report["sqlite_integrity_checked"])
    broken = _damaged(set_dir, tmp_path / "broken")
    with pytest.raises(bk.BackupError, match="integrity_check|does not open"):
        bk.verify_backup_set(broken, trust_recorded_check=True)


def test_the_default_does_not_believe_the_mark(built, tmp_path):
    broken = _damaged(_backup(built, tmp_path / "bk").set_dir, tmp_path / "broken")
    assert json.loads((broken / bk.MANIFEST_NAME).read_text())["files"]["single.db"]["integrity_check"] == "ok"
    with pytest.raises(bk.BackupError, match="integrity_check|does not open"):
        bk.verify_backup_set(broken)


@pytest.mark.parametrize("trust", [False, True])
def test_the_recovery_files_are_checked_without_their_entries(built, tmp_path, checks, trust):
    """매니페스트의 항목에 ``capture``가 없어도 복구 블록이 가리키는 두 파일은 검사를 받는다."""
    set_dir = _backup(built, tmp_path / "bk").set_dir
    _edit(set_dir, lambda manifest: [entry.pop("capture") for entry in manifest["entries"]])
    checks.clear()
    report = bk.verify_backup_set(set_dir, trust_recorded_check=trust)
    assert sorted(checks) == ([] if trust else FILES)
    assert sorted(report["sqlite_integrity_recorded" if trust else "sqlite_integrity_checked"]) == FILES


def test_a_repeated_entry_is_checked_once(live_dir, checks):  # noqa: F811
    outcome = bk.backup_data_dir(live_dir, settings=_Settings())
    copies = sorted(entry["path"] for entry in outcome.manifest["entries"] if "capture" in entry)
    set_dir = _set_dir(live_dir)
    _edit(set_dir, lambda manifest: manifest["entries"].extend(list(manifest["entries"])))
    checks.clear()
    assert sorted(bk.verify_backup_set(set_dir)["sqlite_integrity_checked"]) == copies == sorted(checks)


def test_a_five_file_set_that_changes_during_a_verification_fails(live_dir, monkeypatch):  # noqa: F811
    bk.backup_data_dir(live_dir, settings=_Settings())
    set_dir, original = _set_dir(live_dir), bk._readonly_integrity

    def check(path):
        original(path)
        path.touch()

    monkeypatch.setattr(bk, "_readonly_integrity", check)
    with pytest.raises(bk.BackupError, match="changed during the verification"):
        bk.verify_backup_set(set_dir)


def test_the_five_file_layout_is_as_before(live_dir, checks):  # noqa: F811
    outcome = bk.backup_data_dir(live_dir, settings=_Settings())
    assert not any("integrity_check" in meta for meta in outcome.manifest["files"].values())
    copies = sorted(entry["path"] for entry in outcome.manifest["entries"] if "capture" in entry)
    checks.clear()
    report = bk.verify_backup_set(_set_dir(live_dir), trust_recorded_check=True)
    assert sorted(checks) == copies == sorted(report["sqlite_integrity_checked"])
    assert report["sqlite_integrity_recorded"] == []


def test_the_command_says_what_it_did_not_repeat(built, tmp_path, monkeypatch, capsys):
    _single_env(monkeypatch, built.root)
    set_dir = _backup(built, tmp_path / "bk").set_dir
    assert bk._main(["--verify", str(set_dir), "--trust-recorded-check"]) == 0
    out = capsys.readouterr().out
    assert "0 SQLite file(s) pass" in out and all(f"not repeated (passed when the set was made): {rel}" in out for rel in FILES)
    assert bk._main(["--verify", str(set_dir)]) == 0
    out = capsys.readouterr().out
    assert "2 SQLite file(s) pass" in out and "not repeated" not in out
    assert bk._main(["--verify", str(set_dir), "--trust-recorded-check", "--json"]) == 0
    assert sorted(json.loads(capsys.readouterr().out)["sqlite_integrity_recorded"]) == FILES

    dest = tmp_path / "other"
    dest.mkdir()
    assert bk._main(["--to", str(dest), "--trust-recorded-check"]) == 1
    assert "--verify" in capsys.readouterr().err and list(dest.iterdir()) == []


# ---------------------------------------------------------------------------
# #1453: 파일 목록이 사본을 빠뜨린 세트
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("layout", ["five", "single"])
@pytest.mark.parametrize("step", ["_manifest_files", "_fsync_tree"])
def test_a_folder_that_cannot_be_listed_stops_the_backup(request, tmp_path, monkeypatch, layout, step):
    """``os.walk``는 목록을 읽지 못한 폴더를 조용히 건너뛴다."""
    dest = tmp_path / "bk"
    dest.mkdir()
    real, scandir = getattr(bk, step), os.scandir

    def unreadable(staging, *args):
        def once(path):
            monkeypatch.setattr(os, "scandir", scandir)
            raise OSError(errno.EIO, "directory read", str(path))

        monkeypatch.setattr(os, "scandir", once)
        return real(staging, *args)

    monkeypatch.setattr(bk, step, unreadable)
    with pytest.raises(bk.BackupError, match="no set was published.*directory read"):
        if layout == "single":
            _backup(request.getfixturevalue("built"), dest)
        else:
            bk.backup_data_dir(request.getfixturevalue("live_dir"), dest, settings=_Settings())
    assert os.scandir is scandir and list(dest.iterdir()) == []


@pytest.mark.parametrize("layout,child", [("five", ""), ("five", "nested"), ("single", ""), ("single", "delete-pack-journals")])
def test_a_set_that_cannot_be_listed_is_not_verified(request, tmp_path, monkeypatch, capsys, layout, child):
    """이름을 아는 파일만 읽을 수 있으면 목록 밖의 파일을 찾지 못한다(#1478)."""
    from tests.test_issue973_import import permission
    from tests.test_issue973_new_root import patched, snapshot

    if layout == "single":
        folder = _backup(request.getfixturevalue("built"), tmp_path / "bk").set_dir
    else:
        (tmp_path / "bk").mkdir()
        folder = bk.backup_data_dir(request.getfixturevalue("live_dir"), tmp_path / "bk", settings=_Settings()).set_dir
    unread = folder / child
    unread.mkdir(exist_ok=True)
    if child != "delete-pack-journals":
        (unread / ("single.db-wal" if layout == "single" else "graph.db-wal")).write_bytes(b"of another copy")
    before = snapshot(folder)
    with permission(unread, unread.stat().st_mode), monkeypatch.context() as patch:
        if child == "delete-pack-journals":  # 세트의 목록은 읽고 저널의 목록만 읽지 못한다.
            patched(patch, bk, "_verify_single_db_recovery", before=lambda: unread.chmod(0o311))
        else:
            unread.chmod(0o311)
        capsys.readouterr()
        code = bk._main(["--verify", str(folder)])
    said = capsys.readouterr()
    assert code == 1 and said.out == "" and len(said.err.splitlines()) == 1, said
    assert "cannot be listed" in said.err and str(unread) in said.err, said
    assert snapshot(folder) == before


def test_a_journal_folder_that_cannot_be_examined_is_not_an_empty_one(tmp_path):
    """원본의 삭제 저널을 볼 수 없으면 저널이 없는 세트를 만들지 않는다. ``Path.exists``는 파이썬 판에 따라 거짓을 준다."""
    from tests.test_issue973_import import permission

    folder = tmp_path / "data"
    folder.mkdir()
    bk._require_no_delete_journals(folder)
    with permission(folder, 0), pytest.raises(bk.BackupError, match="cannot be examined"):
        bk._require_no_delete_journals(folder)


def test_a_backup_of_a_given_folder_does_not_need_the_configured_folder(live_dir, tmp_path, monkeypatch, capsys):  # noqa: F811
    """설정의 폴더를 볼 수 없어도 ``--data-dir``로 준 폴더는 백업한다."""
    from opencrab.config import get_settings
    from tests.test_issue973_import import permission

    hidden, dest = tmp_path / "hidden", tmp_path / "bk"
    (hidden / "data").mkdir(parents=True)
    dest.mkdir()
    monkeypatch.setenv("LOCAL_DATA_DIR", str(hidden / "data"))
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", os.devnull)
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    get_settings.cache_clear()
    try:
        with permission(hidden, 0):
            code = bk._main(["--data-dir", str(live_dir), "--to", str(dest)])
    finally:
        get_settings.cache_clear()
    assert code == 0 and len(list(dest.iterdir())) == 1, capsys.readouterr()


def test_a_manifest_without_a_copied_database_is_not_published(live_dir, tmp_path, monkeypatch):  # noqa: F811
    """이름표와 경로가 다른 벡터 DB 하나만 빠져도 발행하지 않는다."""
    vector = tmp_path / "other.db"
    shutil.copyfile(live_dir / "vectors.db", vector)
    dest = tmp_path / "bk"
    dest.mkdir()
    real = bk._manifest_files
    monkeypatch.setattr(bk, "_manifest_files", lambda *args: {
        rel: meta for rel, meta in real(*args).items() if rel != "external-vector/other.db"})
    with pytest.raises(bk.BackupError, match="external-vector/other.db: a copied database"):
        bk.backup_data_dir(live_dir, dest, settings=_Settings(vector_db_file=str(vector)))
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("damage", ["unlisted", "lost", "link"])
def test_verify_needs_every_copied_database(live_dir, damage):  # noqa: F811
    folder = bk.backup_data_dir(live_dir, settings=_Settings()).set_dir
    if damage != "unlisted":
        (folder / "graph.db").unlink()
    if damage == "link":
        (folder / "graph.db").symlink_to("billing.db")
        _edit(folder, lambda m: m["files"].update({"graph.db": {"symlink": True}}))
    else:
        _edit(folder, lambda m: m["files"].pop("graph.db"))
    with pytest.raises(bk.BackupError, match="graph.db: a copied database"):
        bk.verify_backup_set(folder)


@pytest.mark.parametrize("name", FILES)
def test_a_set_without_a_copied_database_is_not_restored(built, tmp_path, name):
    from tests.test_issue973_new_root import restore, snapshot

    folder = _backup(built, tmp_path / "bk").set_dir
    _edit(folder, lambda m: m["files"].pop(name))
    before = snapshot(built.root)
    code, said = restore(folder, _single_settings(built.root))
    assert code == 1 and f"{name}: a copied database" in said, said
    assert snapshot(built.root) == before
