"""새 설치가 단일 파일로 시작한다(#973 단계 3b). ``init``, 플러그인의 첫 시작, 벡터 표의 "아직 없음" 표식."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.test_factory_single_file import (
    _authorized_and_pointed,
    _close_all,
    _make_four,
    _plain_table_counts,
    _point_at,
)
from tests.test_factory_single_file import _fresh_single_registry as single_registry  # noqa: F401
from tests.test_first_install import _run
from tests.test_issue973_new_root import (
    LOCKS,
    ROOT_FILES,
    STEPS,
    Killed,
    assert_closed,
    killer,
    patched,
    restore,
    settings_for,
    snapshot,
)

PENDING = "vector_table_pending"


def names(folder: Path) -> set[str]:
    return set(os.listdir(folder)) - LOCKS


def rows(folder: Path, query: str) -> list[tuple]:
    with closing(sqlite3.connect(f"{(folder / 'single.db').as_uri()}?mode=ro", uri=True)) as conn:
        return conn.execute(query).fetchall()


def users(folder: Path) -> list[str]:
    return [row[0] for row in rows(folder, "SELECT user_id FROM users")]


@pytest.fixture
def new(tmp_path, monkeypatch):
    """비어 있는 데이터 폴더를 가리킨다. 명령은 다른 작업 폴더에서 돈다."""
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("EMBED_DIM", "4")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    folder = tmp_path / "data"
    folder.mkdir()
    _point_at(monkeypatch, folder)
    return folder


@pytest.fixture
def embedding_server():
    """하위 프로세스가 쓸 임베딩 서버. 차원은 4다."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            texts = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["input"]
            data = [{"index": number, "embedding": [1.0, 2.0, 3.0, float(len(text))]} for number, text in enumerate(texts)]
            body = json.dumps({"data": data}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"OPENAI_API_BASE": f"http://127.0.0.1:{server.server_port}/v1", "EMBED_DIM": "4"}
    server.shutdown()
    server.server_close()


def init() -> tuple[int, str]:
    from click.testing import CliRunner

    from opencrab.cli import main

    result = CliRunner().invoke(main, ["init"])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    return result.exit_code, result.output


def first_start(monkeypatch):
    from opencrab.auth import maybe_bootstrap_on_empty

    monkeypatch.setenv("OPENCRAB_BOOTSTRAP_ON_EMPTY", "1")
    return maybe_bootstrap_on_empty()


# ---------------------------------------------------------------------------
# 처음부터 끝까지
# ---------------------------------------------------------------------------


def test_the_first_steps_of_the_readme_use_one_file(tmp_path, embedding_server) -> None:
    from opencrab.auth import verify_token
    from opencrab.stores import factory

    folder = tmp_path / "home" / ".local" / "share" / "localcrab"
    first = _run(tmp_path, "init")
    assert first.returncode == 0, first.stdout + first.stderr
    assert names(folder) == ROOT_FILES
    token = next(word for word in first.stdout.split() if word.startswith("lc_"))
    with closing(factory.make_auth_sql_store(settings_for(tmp_path).at_folder(folder))) as sql:
        assert verify_token(sql, token).user_id == users(folder)[0]

    calls = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ontology_add_node", "arguments": {
            "space": "resource", "node_type": "Document", "node_id": "d1", "properties": {"title": "one"}}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ontology_get_node", "arguments": {
            "node_id": "d1"}}},
    ]
    served = _run(tmp_path, "serve", stdin="".join(json.dumps(call) + "\n" for call in calls), **embedding_server)
    answers = {answer["id"]: answer for answer in map(json.loads, served.stdout.splitlines())}
    assert answers[2]["result"].get("isError", False) is False, answers[2]
    assert "one" in json.dumps(answers[3]["result"]), answers[3]
    assert names(folder) == ROOT_FILES
    status = _run(tmp_path, "status")
    assert status.returncode == 0, status.stdout + status.stderr
    again = _run(tmp_path, "init")
    assert again.returncode == 0 and "already bootstrapped" in again.stdout
    assert len(users(folder)) == 1 and names(folder) == ROOT_FILES


def test_a_new_root_takes_writes_search_backup_and_restore(new, monkeypatch) -> None:
    from opencrab.config import get_settings
    from opencrab.stores.backup import backup_single_root
    from scripts import seed_ontology

    code, said = init()
    assert code == 0, said
    get_settings.cache_clear()
    assert seed_ontology.seed() == 0
    settings = settings_for(new)
    stores = _make_four(settings)
    try:
        graph, docs, vec, _sql = stores
        assert graph.get_nodes_by_id("con-error-rate") and vec.count() > 0
        assert vec.query("error rate", n_results=3)
    finally:
        _close_all(stores)
    dest = new.parent / "backups"
    dest.mkdir()
    made = backup_single_root(new, dest, settings=settings).set_dir
    again = new.parent / "again"
    _point_at(monkeypatch, again)
    rc, told = restore(made, settings_for(again))
    assert rc == 0, told
    assert _plain_table_counts(again / "single.db") == _plain_table_counts(new / "single.db")


def test_a_backup_of_an_unused_root_can_be_restored(new, monkeypatch) -> None:
    from opencrab.stores import factory
    from opencrab.stores.backup import backup_single_root

    assert init()[0] == 0
    dest = new.parent / "backups"
    dest.mkdir()
    made = backup_single_root(new, dest, settings=settings_for(new)).set_dir
    again = new.parent / "again"
    _point_at(monkeypatch, again)
    rc, told = restore(made, settings_for(again))
    assert rc == 0, told
    assert users(again) == users(new) and rows(again, f"SELECT count(*) FROM {PENDING}")
    factory.make_vector_store(settings_for(again)).close()


def test_a_new_root_has_the_objects_of_a_converted_one(new, tmp_path, monkeypatch) -> None:
    """처음 쓴 뒤에는 전환한 설치와 표, 색인, 트리거의 정의가 같다. 첫 쓰기가 만드는 색인도 생긴다."""
    from opencrab.stores.sql_store import shared_write_unit

    assert init()[0] == 0
    stores = _make_four(settings_for(new))
    try:
        graph, docs, _vec, sql = stores
        (pack, incarnation), = rows(new, "SELECT pack_id, incarnation FROM packs")
        with shared_write_unit(sql):
            sql.shared_file.validate_pack_writes({pack: incarnation})
            graph.upsert_node("Entity", "n1", {"pack_id": pack, "name": "one"})
            docs.upsert_source("s1", "text", {"pack_id": pack})
    finally:
        _close_all(stores)
    query = "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_stat%'"
    made = set(rows(new, query))
    (tmp_path / "other").mkdir()
    assert made == set(rows(_authorized_and_pointed(tmp_path / "other", monkeypatch).root, query))


# ---------------------------------------------------------------------------
# 어떤 폴더와 설정이 단일 파일로 시작하는가
# ---------------------------------------------------------------------------


def test_other_files_do_not_stop_a_new_root(new) -> None:
    (new / ".env").write_text("LOG_LEVEL=INFO\n")
    (new / "packs").mkdir()
    (new / "packs" / "a.json").write_text("{}")
    (new / "delete-pack-journals").mkdir()
    (new / "single-root.new").mkdir()
    code, said = init()
    assert code == 0, said
    assert names(new) == ROOT_FILES | {".env", "packs", "delete-pack-journals"}
    assert (new / "packs" / "a.json").read_text() == "{}"


@pytest.mark.parametrize("start", ["init", "first_start"])
@pytest.mark.parametrize("user", [False, True], ids=["empty", "with_user"])
def test_a_folder_with_five_files_stays_as_it_is(new, monkeypatch, start, user) -> None:
    from opencrab.auth import bootstrap_local_user
    from opencrab.stores import factory

    settings = settings_for(new)
    for make in (factory.make_sql_store, factory.make_graph_store, factory.make_doc_store):
        with closing(make(settings)) as store:
            if user and make is factory.make_sql_store:
                bootstrap_local_user(store, issue_token=False)
    before = names(new)
    if start == "init":
        code, said = init()
        assert code == 0 and ("already bootstrapped" in said) is user, said
    else:
        assert first_start(monkeypatch).is_local
    assert names(new) == before
    with closing(sqlite3.connect(new / "opencrab.db")) as conn:
        assert conn.execute("SELECT count(*) FROM users").fetchone() == (1,)


def test_what_starts_with_separate_files(new) -> None:
    from opencrab.stores.single_create import starts_as_one_file

    assert starts_as_one_file(settings_for(new)) and starts_as_one_file(settings_for(new, VECTOR_DB_FILE=""))
    for values in ({"VECTOR_BACKEND": "pgvector"}, {"STORAGE_MODE": "pg"}, {"SINGLE_SQLITE_FILE": str(new / "single.db")}):
        assert not starts_as_one_file(settings_for(new, **values)), values


def test_status_does_not_make_the_folder(new) -> None:
    from click.testing import CliRunner

    from opencrab.cli import main

    new.rmdir()
    result = CliRunner().invoke(main, ["status"])
    assert result.exit_code == 1 and "opencrab init" in result.output, result.output
    assert not new.exists()


def test_the_settings_in_hand_see_the_new_root(new) -> None:
    from opencrab.stores.single_create import create_root

    settings = settings_for(new)
    assert create_root(settings, issue_token=False) and settings.single_sqlite_file == str(new / "single.db")


@pytest.mark.parametrize("start", ["init", "first_start", "status"])
@pytest.mark.parametrize("name", ["mine.db", "vectors.db", "billing.db-journal", "delete-pack-journals/a", "manifest.json"])
def test_a_folder_that_lost_its_databases_is_refused(new, monkeypatch, start, name) -> None:
    """이 제품의 다른 파일만 남은 폴더에 빈 저장소를 만들면 유실을 가린다."""
    from click.testing import CliRunner

    from opencrab.cli import main

    monkeypatch.setenv("VECTOR_DB_FILE", "mine.db")
    (new / name).parent.mkdir(exist_ok=True)
    (new / name).write_bytes(b"")
    before = {**snapshot(new), "bootstrap.lock": "lock"}
    if start == "first_start":
        with pytest.raises(RuntimeError, match="move the named files away"):
            first_start(monkeypatch)
    else:
        result = CliRunner().invoke(main, [start])
        assert result.exit_code == 1 and name.split("/")[0] in result.output, result.output
    assert {**snapshot(new), "bootstrap.lock": "lock"} == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root는 권한 없는 폴더도 읽는다")
def test_a_name_that_cannot_be_inspected_counts_as_data(new) -> None:
    from opencrab.stores.single_create import starts_as_one_file

    locked = new / "locked"
    locked.mkdir()
    (locked / "custom.db").write_bytes(b"x")
    locked.chmod(0)
    try:
        with pytest.raises(RuntimeError, match="locked/custom.db"):
            starts_as_one_file(settings_for(new, VECTOR_DB_FILE="locked/custom.db"))
    finally:
        locked.chmod(0o755)
    (new / "opencrab.db").write_bytes(b"")
    journals = new / "delete-pack-journals"
    journals.mkdir()
    journals.chmod(0)
    try:
        code, said = init()
    finally:
        journals.chmod(0o755)
    assert code == 0 and "single.db" not in names(new), said


def test_a_platform_or_path_without_one_file_starts_with_separate_files(new, monkeypatch) -> None:
    from opencrab.stores.single_create import starts_as_one_file

    real = new.parent / "a?b"
    real.mkdir()
    link = new.parent / "link"
    link.symlink_to(real)
    assert not starts_as_one_file(settings_for(link))
    assert starts_as_one_file(settings_for(new))
    monkeypatch.delattr(os, "O_DIRECTORY")
    assert not starts_as_one_file(settings_for(new))


@pytest.mark.parametrize("start", ["init", "first_start"])
def test_a_file_system_without_hard_links_starts_with_separate_files(new, monkeypatch, start) -> None:
    """이름 바꾸기로 대신하면 그 사이에 생긴 파일을 덮어쓴다."""
    def link(*_args, **_options):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", link)
    if start == "init":
        code, said = init()
        assert code == 0 and "lc_" in said, said
    else:
        assert first_start(monkeypatch).is_local
    assert names(new) == {"opencrab.db"}


def test_the_work_folder_does_not_depend_on_the_temporary_folder(new, monkeypatch) -> None:
    """SQLite URL은 ``?``에서 끊긴다. 시스템의 임시 폴더에 만들면 다른 DB를 연다."""
    outside = new.parent / "t?x"
    outside.mkdir()
    (new.parent / "t").write_bytes(b"")
    monkeypatch.setattr("tempfile.tempdir", str(outside))
    code, said = init()
    assert code == 0, said
    assert names(new) == ROOT_FILES and (new.parent / "t").read_bytes() == b""


@pytest.mark.parametrize("name", ["write.lock", "bootstrap.lock"])
@pytest.mark.parametrize("link", [os.symlink, os.link], ids=["symlink", "hard_link"])
def test_a_lock_name_that_is_a_link_is_refused_first(new, name, link) -> None:
    (new.parent / "elsewhere").write_bytes(b"")
    link(new.parent / "elsewhere", new / name)
    code, said = init()
    assert code == 1 and "Bootstrap token" not in said, said
    assert names(new) == set()


def test_a_failure_before_the_first_move_leaves_no_root(new, monkeypatch) -> None:
    from opencrab.stores import _single_layout as layout

    def full(*_args):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(layout, "_bind_database", full)
        code, said = init()
    assert code == 1 and "No space left" in said and "Bootstrap token" not in said
    assert names(new) == set()
    assert init()[0] == 0 and names(new) == ROOT_FILES


def test_a_database_error_is_a_message(new, monkeypatch) -> None:
    from opencrab.stores import single_create

    def full(*_args, **_options):
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(single_create, "merge_files", full)
        with pytest.raises(RuntimeError, match="disk is full"):
            first_start(patch)
        code, said = init()
    assert code == 1 and "disk is full" in said
    assert names(new) == set()


@pytest.mark.skipif(os.geteuid() == 0, reason="root는 권한 없는 폴더도 읽는다")
@pytest.mark.parametrize("name", [".", "single-root.new"])
def test_a_folder_that_cannot_be_listed_is_a_message(new, monkeypatch, name) -> None:
    (new / name).mkdir(exist_ok=True)
    (new / name).chmod(0o300)
    try:
        with pytest.raises(RuntimeError, match="Permission denied"):
            first_start(monkeypatch)
        code, said = init()
    finally:
        (new / name).chmod(0o700)
    assert code == 1 and "Permission denied" in said, said
    assert names(new) <= {"single-root.new"}


@pytest.mark.parametrize("start", ["init", "first_start"])
@pytest.mark.parametrize("name", ["opencrab.db", "vectors.db", "delete-pack-journals/a"])
def test_a_store_file_made_during_the_moves_is_reported(new, monkeypatch, name, start) -> None:
    from opencrab.stores import _single_layout as layout

    (new / name).parent.mkdir(exist_ok=True)
    shown = name.split("/")[0]
    with monkeypatch.context() as patch:
        patched(patch, layout, "_move_all", before=lambda: (new / name).write_bytes(b"x"))
        if start == "init":
            code, said = init()
            assert code == 1 and shown in said
        else:
            with pytest.raises(RuntimeError, match=shown):
                first_start(patch)
    (new / name).unlink()
    code, said = init()
    assert code == 0 and "stopped command" in said, said
    assert names(new) - {"delete-pack-journals"} == ROOT_FILES and len(users(new)) == 1


@pytest.mark.parametrize("start", ["init", "first_start"])
def test_a_failed_last_sync_is_reported(new, monkeypatch, start) -> None:
    """root가 보여도 동기화하지 못했으면 성공이라고 하지 않는다. 다음 시작은 그 root를 쓴다."""
    from opencrab.stores import _single_layout as layout

    real = layout._fsync

    def fail_last(path, *flags) -> None:
        if path.name == layout.STAGING and not (path / "single.db").exists() and (new / "single.db").exists():
            raise OSError(errno.EIO, "Input/output error")
        real(path, *flags)

    with monkeypatch.context() as patch:
        patch.setattr(layout, "_fsync", fail_last)
        if start == "init":
            code, said = init()
            assert code == 1 and "Input/output error" in said, said
        else:
            with pytest.raises(RuntimeError, match="Input/output error"):
                first_start(patch)
    assert first_start(monkeypatch).user_id in users(new) and len(users(new)) == 1


# ---------------------------------------------------------------------------
# 끊김과 동시 실행
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("next_start", ["init", "first_start"])
@pytest.mark.parametrize("after", [False, True], ids=["before", "after"])
@pytest.mark.parametrize("at", range(1, STEPS + 1))
def test_a_start_killed_at_any_move_is_finished_by_the_next(new, monkeypatch, at, after, next_start) -> None:
    (new / "packs").mkdir()  # 다른 파일이 함께 있어도 이어서 한다.
    with monkeypatch.context() as patch:
        killer(patch, at, after=after)
        with pytest.raises(Killed):
            if next_start == "init":
                first_start(patch)
            else:
                from opencrab.stores.single_create import create_root

                create_root(settings_for(new), issue_token=True)
    if 0 < at + after - 2 < 2 * len(ROOT_FILES):
        assert_closed(new)
    if next_start == "init":
        code, said = init()
        assert code == 0, said
    else:
        assert first_start(monkeypatch).user_id in users(new)
    assert len(users(new)) == 1
    assert names(new) - {"single-root.new"} == ROOT_FILES | {"packs"}
    _close_all(_make_four(settings_for(new)))


@pytest.mark.parametrize("name", ["single-root.new/moves.json", "delete-pack-journals/a", "vectors.db"])
def test_a_changed_folder_is_not_finished(new, monkeypatch, name) -> None:
    with monkeypatch.context() as patch:
        killer(patch, 6, after=False)
        with pytest.raises(Killed):
            first_start(patch)
    (new / name).parent.mkdir(exist_ok=True)
    (new / name).write_text("{")
    before = snapshot(new)
    with pytest.raises(RuntimeError):
        first_start(monkeypatch)
    code, said = init()
    assert code == 1 and "Cannot set up" in said
    assert snapshot(new) == before and os.listdir(new.parent / "work") == []


def test_starts_at_the_same_time_make_one_user(tmp_path) -> None:
    code = "from opencrab.cli import main; main()"
    folder = tmp_path / "data"
    folder.mkdir()
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "LOCAL_DATA_DIR": str(folder),
           "PYTHONPATH": str(Path(__file__).resolve().parents[1]), "OPENCRAB_BOOTSTRAP_ON_EMPTY": "1"}
    running = []
    for number in range(6):
        work = tmp_path / f"work{number}"
        work.mkdir()
        running.append(subprocess.Popen([sys.executable, "-c", code, "init" if number % 2 else "serve"], cwd=work, env=env,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
    said = [proc.communicate(timeout=180)[0] for proc in running]
    assert [proc.returncode for proc in running] == [0] * 6, said
    assert names(folder) == ROOT_FILES and len(users(folder)) == 1


def test_the_first_start_serves_in_the_same_process(tmp_path, embedding_server) -> None:
    folder = tmp_path / "data"
    folder.mkdir()
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ontology_add_node", "arguments": {
        "space": "resource", "node_type": "Document", "node_id": "d1", "properties": {"title": "one"}}}}
    done = _run(tmp_path, "serve", stdin=json.dumps(call) + "\n", LOCAL_DATA_DIR=str(folder),
                OPENCRAB_BOOTSTRAP_ON_EMPTY="1", **embedding_server)
    assert done.returncode == 0 and "auto-bootstrapped local user" in done.stderr, done.stderr
    answer = json.loads(done.stdout.splitlines()[0])
    assert answer["result"].get("isError", False) is False, answer
    assert names(folder) == ROOT_FILES
    assert rows(folder, "SELECT node_id FROM graph_nodes") == [("d1",)]
    assert rows(folder, "SELECT count(*) FROM api_tokens") == [(0,)]


def test_the_first_start_uses_the_root_made_while_it_waited(new, monkeypatch) -> None:
    from opencrab import locking

    real, made = locking.file_lock, []

    def file_lock(name, *args, **kwargs):
        if name == "bootstrap.lock" and not made:
            made.append(True)
            assert init()[0] == 0
        return real(name, *args, **kwargs)

    monkeypatch.setattr(locking, "file_lock", file_lock)
    assert [first_start(monkeypatch).user_id] == users(new)
    assert names(new) == ROOT_FILES


@pytest.mark.parametrize("start", ["init", "first_start"])
def test_a_root_made_during_the_checks_before_the_lock_is_used(new, monkeypatch, start) -> None:
    """잠금 앞의 거부 검사는 다른 프로세스가 방금 만든 root를 만날 수 있다."""
    from opencrab.stores import factory
    from opencrab.stores.single_create import create_root

    made = []

    def other() -> None:
        if not made:
            made.append(create_root(settings_for(new), issue_token=False)[0])

    patched(monkeypatch, factory, "refuse_unmigrated_setup", before=other)
    if start == "init":
        code, said = init()
        assert code == 0 and "already bootstrapped" in said, said
    else:
        assert first_start(monkeypatch).user_id == made[0]
    assert users(new) == made and names(new) == ROOT_FILES


# ---------------------------------------------------------------------------
# 벡터 표의 "아직 없음" 표식
# ---------------------------------------------------------------------------


def test_the_dimension_can_change_until_the_first_vector_store(new) -> None:
    from opencrab.stores import factory
    from opencrab.stores._source_tables import SourceTablesMissingError
    from opencrab.stores.sqlite_vec_store import VectorTableMismatchError

    assert init()[0] == 0
    with closing(factory.make_graph_store(settings_for(new))) as graph:  # 다른 저장소를 열어도 표식은 남는다.
        assert graph.available
    assert rows(new, f"SELECT count(*) FROM {PENDING}") == [(0,)]
    with closing(factory.make_vector_store(settings_for(new, EMBED_DIM=8))) as vec:
        assert vec.available
    assert not rows(new, f"SELECT 1 FROM sqlite_master WHERE name = '{PENDING}'")
    with pytest.raises(VectorTableMismatchError):
        factory.make_vector_store(settings_for(new))

    # 만든 표가 없어지면 새 표로 가리지 않는다.
    import sqlite_vec

    with closing(sqlite3.connect(new / "single.db")) as conn:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.execute("DROP TABLE vectors_kure")
        conn.commit()
    with pytest.raises(SourceTablesMissingError, match="vec0"):
        factory.make_graph_store(settings_for(new))


def test_the_marker_that_old_code_left_is_removed(new, monkeypatch) -> None:
    """2.0.0은 표식을 모르고 벡터 표만 만든다. 다음 열기가 지우지 않으면 그 뒤의 유실을 놓친다."""
    from opencrab.stores import factory
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    assert init()[0] == 0
    with monkeypatch.context() as patch:
        patch.setattr(SqliteVecStore, "_is_pending", lambda *_args: False)
        factory.make_vector_store(settings_for(new)).close()
    assert rows(new, f"SELECT count(*) FROM {PENDING}") == [(0,)]
    with closing(factory.make_vector_store(settings_for(new))) as vec:
        assert vec.available
    assert rows(new, "SELECT name FROM sqlite_master WHERE name IN ('vectors_kure', 'vector_table_pending')") == [("vectors_kure",)]


def test_a_first_table_that_is_not_committed_keeps_the_marker(new, monkeypatch) -> None:
    from opencrab.stores import factory
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    assert init()[0] == 0
    real = SqliteVecStore._own_tx

    @contextlib.contextmanager
    def failing(self, conn, begin="BEGIN"):
        with real(self, conn, begin):
            yield
            raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(SqliteVecStore, "_own_tx", failing)
        with closing(factory.make_vector_store(settings_for(new))) as vec:
            assert not vec.available
    assert rows(new, "SELECT name FROM sqlite_master WHERE name LIKE '%vector%'") == [(PENDING,)]
    with closing(factory.make_vector_store(settings_for(new))) as vec:
        assert vec.available


def test_versions_accept_a_root_without_vectors(new) -> None:
    from opencrab.versions import admin

    assert init()[0] == 0
    settings = settings_for(new)
    assert admin.install_apply(settings)["result"] == "installed"
    checked = admin.verify_store(settings, file=None)
    assert checked["ok"] and checked["problems"] == [], checked


# ---------------------------------------------------------------------------
# 스크립트
# ---------------------------------------------------------------------------


def test_the_example_data_needs_a_user_before_it_opens_a_store(new) -> None:
    from scripts import seed_ontology

    with pytest.raises(RuntimeError, match="opencrab init"):
        seed_ontology.seed()
    assert os.listdir(new) == []


@pytest.mark.parametrize("beside", [False, True], ids=["the_folder", "another_folder"])
def test_a_vault_goes_into_one_file(new, monkeypatch, beside) -> None:
    from opencrab.config import get_settings
    from opencrab.stores import factory
    from opencrab.stores.single_create import create_root
    from scripts.import_obsidian_vault import import_vault
    from tests._version_env import embed

    monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda settings: embed)
    assert init()[0] == 0
    target = new
    if beside:  # 설정의 폴더와 다른 단일 root를 준다. 사용자도 다르다.
        target = new.parent / "again"
        target.mkdir()
        create_root(settings_for(new).at_folder(target), issue_token=False)
        assert users(target) != users(new)
    vault = new.parent / "vault"
    vault.mkdir()
    (vault / "a.md").write_text("# A\n\n[[b]]\n")
    (vault / "b.md").write_text("# B\n\n[[a]] #tag\n")
    get_settings.cache_clear()
    result = import_vault(vault, target)
    assert result["notes"] == 2 and not result["notes_failed"], result
    assert (result["node_write_failures"], result["edge_write_failures"]) == (0, 0)
    assert names(target) == ROOT_FILES
    # 원문도 노드를 하나씩 만든다(#1212).
    assert rows(target, "SELECT count(*) FROM graph_nodes")[0][0] == result["nodes_written"] + result["notes"]
    if beside:
        assert rows(new, "SELECT count(*) FROM graph_nodes") == [(0,)]


def test_a_vault_needs_a_user_in_the_folder_that_takes_it(new) -> None:
    from opencrab.config import get_settings
    from scripts.import_obsidian_vault import import_vault

    assert init()[0] == 0
    get_settings.cache_clear()
    empty = new.parent / "empty"
    empty.mkdir()
    with pytest.raises(RuntimeError, match="opencrab init"):
        import_vault(new.parent / "work", empty)
    assert os.listdir(empty) == []


def test_a_vault_is_refused_by_a_root_that_is_not_ready(new) -> None:
    from opencrab.config import get_settings
    from scripts.import_obsidian_vault import import_vault

    assert init()[0] == 0
    get_settings.cache_clear()
    bad = new.parent / "bad"
    shutil.copytree(new, bad)
    ledger = json.loads((bad / "ledger.json").read_text())
    (bad / "ledger.json").write_text(json.dumps({**ledger, "state": "ready"}))
    (bad / "write.lock").unlink(missing_ok=True)  # 거부는 이 파일도 만들지 않는다.
    before = snapshot(bad)
    with pytest.raises(RuntimeError, match="single SQLite root"):
        import_vault(new.parent, bad)
    assert snapshot(bad) == before
