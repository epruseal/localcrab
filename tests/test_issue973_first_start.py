"""#973, #1006, #693: 덜 갖춰진 다섯 파일 폴더로 시작하지 않고, 거부할 때 파일을 남기지 않는다.

시작 명령은 하위 프로세스로 띄운다. 거부는 0이 아닌 종료, 이유, 폴더 전체의 바이트로 확인하고 정상 시작은
준비 완료 문장으로 확인한다.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from opencrab.auth import bootstrap_local_user, create_user
from opencrab.config import Settings
from opencrab.pack.ownership import create_pack
from opencrab.stores import factory
from opencrab.stores._data_folder import (
    MissingStoreFileError,
    UninitialisedFolderError,
    refuse_missing_registry,
    refuse_missing_store_files,
)
from opencrab.stores.sqlite_vec_store import VectorTableMismatchError

_CLI = [sys.executable, "-c", "from opencrab.cli import main; main()"]
_ENTRIES = {
    "init": [*_CLI, "init"],
    "status": [*_CLI, "status"],
    "stdio": [*_CLI, "serve"],
    "module": [sys.executable, "-m", "opencrab.mcp.server"],
    "http": [*_CLI, "serve", "--transport", "http", "--host", "127.0.0.1"],
    "rest": [sys.executable, "-m", "uvicorn", "apps.api.main:app", "--host", "127.0.0.1", "--port", "0"],
}
_SERVERS = ["http", "module", "rest", "stdio"]
_READY = "Application startup complete"
_CONTENT = ["graph.db", "doc_store.db"]


def _start(entry: str, tmp_path: Path, **extra: str) -> tuple[int | None, str]:
    """명령을 끝까지 돌리고 (종료 코드, 출력)을 준다. HTTP 서버가 준비되면 세우고 코드는 None이다."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", ""), "HOME": str(home), "PYTHONPATH": root, "COLUMNS": "2000",
        "LOCALCRAB_ENV_FILE": os.devnull, "LOCAL_DATA_DIR": str(tmp_path / "data"), "MCP_HTTP_PORT": "0", **extra,
    }
    log = tmp_path / "out.txt"
    with log.open("wb") as out:
        proc = subprocess.Popen(_ENTRIES[entry], cwd=home, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out)
        try:
            deadline = time.monotonic() + 120
            while proc.poll() is None:
                if _READY in log.read_text(encoding="utf-8", errors="replace"):
                    return None, log.read_text(encoding="utf-8", errors="replace")
                assert time.monotonic() < deadline, log.read_text(encoding="utf-8", errors="replace")[-3000:]
                time.sleep(0.05)
            return proc.returncode, " ".join(log.read_text(encoding="utf-8", errors="replace").split())
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=60)


def _assert_ready(entry: str, tmp_path: Path) -> None:
    code, text = _start(entry, tmp_path)
    # 입력을 닫아 두므로 거부하지 않은 stdio 서버는 0으로 끝난다.
    assert code == (None if entry in ("http", "rest") else 0), text[-3000:]


def _files(folder: Path) -> dict[str, bytes] | None:
    if not folder.exists():
        return None
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _settings(folder: Path, **extra) -> Settings:
    # LOCAL_DATA_DIR은 conftest가 환경에 넣는다. 같은 이름으로 주어야 그 값을 이긴다.
    return Settings(_env_file=None, LOCAL_DATA_DIR=str(folder), **{name.upper(): value for name, value in extra.items()})


def _init_only(folder: Path) -> str:
    folder.mkdir(exist_ok=True)
    with closing(factory.make_sql_store(_settings(folder))) as sql:
        return bootstrap_local_user(sql, issue_token=False)[0]


def _folder_with_pack(folder: Path) -> None:
    """다섯 파일을 여는 정상 순서로 만든다. 그래프와 문서에 행이 하나씩 있다."""
    folder.mkdir()
    cfg = _settings(folder)
    with closing(factory.make_graph_store(cfg)) as graph:
        graph.upsert_node("Entity", "n1", {"name": "n1", "pack_id": "user-pack-a"}, space_id="concept")
    with closing(factory.make_doc_store(cfg)) as docs:
        docs.upsert_node_doc("concept", "Entity", "n1", {"name": "n1", "pack_id": "user-pack-a"})
    user = _init_only(folder)
    with closing(factory.make_sql_store(cfg)) as sql:
        assert create_pack(sql, user, "user-pack-a") == "user-pack-a"


def _drop(folder: Path, name: str) -> None:
    for path in folder.glob(f"{name}*"):
        path.unlink()
    (folder / "write.lock").unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 사용자가 없는 폴더(#1006)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("folder", ["absent", "empty"])
@pytest.mark.parametrize("entry", _SERVERS)
def test_a_folder_without_a_user_stops_every_server(tmp_path, entry, folder) -> None:
    data = tmp_path / "data"
    if folder == "empty":
        data.mkdir()
    before = _files(data)
    code, text = _start(entry, tmp_path)
    assert code not in (0, None), text[-3000:]
    assert "Run 'opencrab init'" in text
    assert (str(data) in text) is (entry != "rest")
    assert "no such table" not in text and "backup" not in text
    assert _files(data) == before
    if entry != "rest":  # Starlette는 lifespan의 거부에 traceback을 붙인다.
        assert "Traceback" not in text


@pytest.mark.parametrize("entry", _SERVERS)
def test_every_server_starts_after_init(tmp_path, entry) -> None:
    """init만 한 폴더에는 graph.db와 doc_store.db가 없다. 기본 팩의 행을 유실의 근거로 세면 여기서 막힌다."""
    code, text = _start("init", tmp_path)
    assert code == 0, text
    assert not (tmp_path / "data" / "graph.db").exists()
    _assert_ready(entry, tmp_path)


def test_http_starts_with_a_user_that_is_not_local(tmp_path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    with closing(factory.make_sql_store(_settings(data))) as sql:
        create_user(sql, "remote")
    _assert_ready("http", tmp_path)


# ---------------------------------------------------------------------------
# 없어진 저장소 파일
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing", _CONTENT)
@pytest.mark.parametrize("entry", [*_SERVERS, "status"])
def test_a_missing_store_file_stops_the_start(tmp_path, entry, missing) -> None:
    data = tmp_path / "data"
    _folder_with_pack(data)
    _drop(data, missing)
    before = _files(data)
    code, text = _start(entry, tmp_path)
    assert code not in (0, None), text[-3000:]
    assert f"{missing} missing from LOCAL_DATA_DIR" in text and "Restore the missing file from a backup" in text
    assert _files(data) == before


@pytest.mark.parametrize("missing", _CONTENT)
def test_an_empty_file_lets_the_operator_continue(tmp_path, missing) -> None:
    data = tmp_path / "data"
    _folder_with_pack(data)
    _drop(data, missing)
    (data / missing).touch()
    _assert_ready("http", tmp_path)


@pytest.mark.parametrize("entry", [*_SERVERS, "status", "bootstrap"])
def test_a_missing_registry_is_not_replaced(tmp_path, entry) -> None:
    data = tmp_path / "data"
    _folder_with_pack(data)
    _drop(data, "opencrab.db")
    before = _files(data)
    extra = {"OPENCRAB_BOOTSTRAP_ON_EMPTY": "1"} if entry == "bootstrap" else {}
    code, text = _start("stdio" if entry == "bootstrap" else entry, tmp_path, **extra)
    assert code not in (0, None), text[-3000:]
    # 백업 안내가 init 안내보다 먼저 나온다.
    assert "restore it from a backup" in text.split("opencrab init", 1)[0], text[-3000:]
    assert _files(data) == before


def test_a_registry_that_was_made_again_still_names_the_backup(tmp_path) -> None:
    """이전 판은 없어진 등록부 자리에 빈 파일을 만들었다."""
    data = tmp_path / "data"
    _folder_with_pack(data)
    _drop(data, "opencrab.db")
    factory.make_sql_store(_settings(data)).close()
    code, text = _start("http", tmp_path)
    assert code == 1
    assert "restore it from a backup" in text.split("opencrab init", 1)[0], text[-3000:]


def _insert(folder: Path, *statements: str) -> None:
    with closing(sqlite3.connect(folder / "opencrab.db")) as conn:
        for statement in statements:
            conn.execute(statement)
        conn.commit()


_EVIDENCE = {
    "node": ("INSERT INTO ontology_nodes (space, node_type, node_id) VALUES ('concept', 'Entity', 'n1')",),
    "edge": ("INSERT INTO ontology_edges (from_space, from_id, relation, to_space, to_id) "
             "VALUES ('concept', 'a', 'r', 'concept', 'b')",),
    "ingested_default_pack": ("UPDATE packs SET ingested_at = datetime('now')",),
    "old_registry_without_ingested_at": (
        "ALTER TABLE packs DROP COLUMN ingested_at",
        "INSERT INTO ontology_nodes (space, node_type, node_id) VALUES ('concept', 'Entity', 'n1')",
    ),
    "other_pack_in_old_registry": ("ALTER TABLE packs DROP COLUMN ingested_at", "UPDATE packs SET is_default = 0"),
}


@pytest.mark.parametrize("statements", _EVIDENCE.values(), ids=_EVIDENCE)
@pytest.mark.parametrize("make", ["make_graph_store", "make_doc_store", "make_vector_store"])
def test_every_factory_refuses_content_without_its_files(tmp_path, statements, make) -> None:
    """기본 팩에만 내용이 있는 폴더와 옛 등록부도 가린다. 어느 저장소를 먼저 열어도 같다."""
    _init_only(tmp_path)
    _insert(tmp_path, *statements)
    (tmp_path / "write.lock").unlink()
    before = _files(tmp_path)
    with pytest.raises(MissingStoreFileError, match="graph.db and doc_store.db missing"):
        getattr(factory, make)(_settings(tmp_path))
    assert _files(tmp_path) == before


@pytest.mark.parametrize("statements", [(), ("ALTER TABLE packs DROP COLUMN ingested_at",)], ids=["new", "old"])
def test_an_initialised_folder_without_content_passes(tmp_path, statements) -> None:
    _init_only(tmp_path)
    _insert(tmp_path, *statements)
    refuse_missing_store_files(_settings(tmp_path))


def test_a_damaged_registry_is_not_evidence(tmp_path) -> None:
    """손상된 등록부는 SQL 저장소가 알린다. 근거 없이 다른 파일이 없어졌다고 하지 않는다."""
    (tmp_path / "opencrab.db").write_bytes(b"x" * 50)
    refuse_missing_store_files(_settings(tmp_path))


def test_the_vector_store_does_not_make_a_shared_document_file(tmp_path) -> None:
    data = tmp_path / "data"
    _folder_with_pack(data)
    _drop(data, "doc_store.db")
    with pytest.raises(MissingStoreFileError, match="doc_store.db missing"):
        factory.make_vector_store(_settings(data, vector_db_file="doc_store.db"))
    assert not (data / "doc_store.db").exists()


@pytest.mark.parametrize("kept", _CONTENT)
def test_a_missing_registry_is_found_from_either_store(tmp_path, kept) -> None:
    """남은 파일이 비어 있어도 등록부가 없는 것은 유실이다. 서버는 등록부를 먼저 만든다."""
    (tmp_path / kept).touch()
    with pytest.raises(MissingStoreFileError, match="opencrab.db is missing"):
        refuse_missing_registry(_settings(tmp_path))


@pytest.mark.parametrize("bootstrap", ["", "1"], ids=["plain", "bootstrap"])
@pytest.mark.parametrize("entry", ["http", "stdio", "module"])
def test_a_missing_file_is_named_before_any_user_is_made(tmp_path, entry, bootstrap) -> None:
    """로컬 사용자가 없는 폴더다. 사용자를 만들거나 init을 안내하기 전에 없어진 파일을 알린다."""
    data = tmp_path / "data"
    _folder_with_pack(data)
    _insert(data, "UPDATE users SET is_local = 0")
    _drop(data, "graph.db")
    before = _files(data)
    code, text = _start(entry, tmp_path, OPENCRAB_BOOTSTRAP_ON_EMPTY=bootstrap)
    assert code == 1, text[-3000:]
    assert "graph.db missing from LOCAL_DATA_DIR" in text and "opencrab init" not in text
    assert _files(data) == before


def test_a_missing_file_is_named_when_there_is_no_user(tmp_path) -> None:
    data = tmp_path / "data"
    _folder_with_pack(data)
    _insert(data, "PRAGMA foreign_keys = OFF", "DELETE FROM users")
    _drop(data, "graph.db")
    with pytest.raises(MissingStoreFileError, match="graph.db missing"):
        factory.refuse_unready_folder(_settings(data))


@pytest.mark.parametrize("missing", _CONTENT)
def test_the_other_content_file_is_evidence(tmp_path, missing) -> None:
    """원문만 있는 옛 기본 팩은 등록부에 흔적이 없다."""
    _init_only(tmp_path)
    _insert(tmp_path, "ALTER TABLE packs DROP COLUMN ingested_at")
    cfg = _settings(tmp_path)
    if missing == "graph.db":
        with closing(factory.make_doc_store(cfg)) as docs:
            docs.upsert_source("s1", "text", {})
    else:
        with closing(factory.make_graph_store(cfg)) as graph:
            graph.upsert_node("Entity", "n1", {"name": "n1"}, space_id="concept")
    with pytest.raises(MissingStoreFileError, match=f"{missing} missing"):
        factory.refuse_unready_folder(cfg)
    # 새 폴더에서 한 저장소에 쓴 뒤 다른 저장소를 처음 여는 스크립트는 막지 않는다.
    (factory.make_graph_store if missing == "graph.db" else factory.make_doc_store)(cfg).close()


_CRASH = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA cache_size = 1")
conn.execute("BEGIN IMMEDIATE")
for i in range(5000):
    conn.execute("INSERT INTO ontology_nodes (space, node_type, node_id) VALUES ('concept', 'Entity', ?)", (f"lost-{i}",))
os._exit(0)
"""


def test_a_registry_with_a_journal_to_roll_back_is_still_evidence(tmp_path) -> None:
    """읽기 전용 연결은 되돌릴 저널이 있는 파일을 읽지 못한다. 못 읽었다고 유실을 지나치지 않는다."""
    data = tmp_path / "data"
    _folder_with_pack(data)
    _drop(data, "graph.db")
    _drop(data, "doc_store.db")
    subprocess.run([sys.executable, "-c", _CRASH, str(data / "opencrab.db")], check=True, timeout=60)
    assert (data / "opencrab.db-journal").stat().st_size > 0
    with pytest.raises(MissingStoreFileError, match="show that this folder had content"):
        factory.make_graph_store(_settings(data))
    assert not (data / "graph.db").exists()


def test_a_locked_registry_does_not_pass_as_a_new_folder(tmp_path) -> None:
    data = tmp_path / "data"
    _folder_with_pack(data)
    _drop(data, "graph.db")
    _drop(data, "doc_store.db")
    with closing(sqlite3.connect(data / "opencrab.db", isolation_level=None)) as conn:
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("UPDATE packs SET title = 'x'")
        with pytest.raises(MissingStoreFileError, match="opencrab.db cannot be read"):
            factory.make_graph_store(_settings(data))
    assert not (data / "graph.db").exists()


def test_the_repair_commands_show_what_the_operator_must_do(tmp_path, capsys) -> None:
    from opencrab import cli

    data = tmp_path / "data"
    _folder_with_pack(data)
    _drop(data, "graph.db")
    assert cli._optional_store(_settings(data), "graph") is None
    assert "Restore the missing file from a backup" in " ".join(capsys.readouterr().out.split())


# ---------------------------------------------------------------------------
# 다른 거부와의 순서
# ---------------------------------------------------------------------------


def test_the_http_app_checks_the_folder_without_the_cli(tmp_path, monkeypatch) -> None:
    """다른 ASGI 서버가 앱을 직접 띄우면 lifespan의 검사만 남는다."""
    from opencrab.config import get_settings
    from opencrab.mcp.http_app import create_app

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    app = create_app()

    async def run() -> None:
        async with app.router.lifespan_context(app):
            raise AssertionError("the app started")

    with pytest.raises(UninitialisedFolderError):
        asyncio.run(run())
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("rows", [0, 1])
def test_old_chroma_vectors_are_compared_with_pgvector(tmp_path, monkeypatch, rows) -> None:
    from types import SimpleNamespace

    from opencrab.stores._legacy_data import UnmigratedDataError

    (tmp_path / "chroma").mkdir()
    with closing(sqlite3.connect(tmp_path / "chroma" / "chroma.sqlite3")) as conn:
        conn.executescript("CREATE TABLE embeddings (id INTEGER PRIMARY KEY); INSERT INTO embeddings VALUES (1);")
    vectors = SimpleNamespace(available=True, count=lambda: rows, close=lambda: None)
    monkeypatch.setattr(factory, "make_vector_store", lambda cfg: vectors)
    cfg = _settings(tmp_path, vector_backend="pgvector")
    if rows:
        factory.refuse_unmigrated_setup(cfg)
    else:
        with pytest.raises(UnmigratedDataError, match="section 6"):
            factory.refuse_unmigrated_setup(cfg)
    assert [p.name for p in tmp_path.iterdir()] == ["chroma"]


@pytest.mark.parametrize("entry", ["http", "rest", "stdio", "init"])
def test_a_single_root_is_not_told_to_run_init(tmp_path, entry) -> None:
    data = tmp_path / "data"
    _folder_with_pack(data)
    _drop(data, "opencrab.db")
    (data / "graph.kuzu").write_bytes(b"kuzu")
    (data / "ledger.json").write_text("{}")
    before = _files(data)
    code, text = _start(entry, tmp_path)
    assert code not in (0, None), text[-3000:]
    assert "single SQLite root requires SINGLE_SQLITE_FILE" in text and "opencrab init" not in text
    assert _files(data) == before
    assert not (tmp_path / "home" / ".env").exists()


@pytest.mark.parametrize("entry", ["http", "rest", "stdio"])
def test_the_old_data_check_leaves_no_lock_file(tmp_path, entry) -> None:
    """옮긴 그래프 옆에 Kuzu 파일이 남은 폴더다. 옛 데이터 검사는 통과하고 등록부가 없어서 거부된다."""
    data = tmp_path / "data"
    _folder_with_pack(data)
    _drop(data, "opencrab.db")
    (data / "graph.kuzu").write_bytes(b"kuzu")
    before = _files(data)
    code, text = _start(entry, tmp_path)
    assert code not in (0, None), text[-3000:]
    assert _files(data) == before


# ---------------------------------------------------------------------------
# 설정과 다른 벡터 표(#693)
# ---------------------------------------------------------------------------


@pytest.fixture(params=["sqlite", "pg"])
def vectors(request, tmp_path, monkeypatch):
    """벡터가 한 건 있는 vectors.db와, 같은 설정으로 저장소를 여는 함수. pg는 벡터만 sqlite-vec이다."""
    monkeypatch.setattr(factory, "_make_kure_embedding_function",
                        lambda cfg: lambda texts: [[1.0] + [0.0] * (cfg.embed_dim - 1) for _ in texts])

    def make(**extra):
        return factory.make_vector_store(_settings(
            tmp_path, **{"storage_mode": request.param, "vector_backend": "sqlite-vec", "embed_dim": 4, **extra}))

    with closing(make()) as store:
        store.upsert_texts(["a"], [{"pack_id": "p"}], ["id-1"])
    return tmp_path / "vectors.db", make


def _schema(db: Path) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn:
        return sorted(conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall(), key=repr)


@pytest.mark.parametrize(("change", "reason"), [
    ({"vector_collection": "other_vectors"}, "name"),
    ({"embed_dim": 8}, "dim"),
    ({"vector_collection": "vectors_kure_rowids"}, "kind"),
], ids=["name", "dim", "shadow_table"])
def test_a_vector_table_that_differs_from_the_settings_is_refused(vectors, change, reason) -> None:
    db, make = vectors
    before = _schema(db)
    with pytest.raises(VectorTableMismatchError) as caught:
        make(**change)
    assert caught.value.reason == reason
    assert "VECTOR_DB_FILE" in str(caught.value) and "게시" not in str(caught.value)
    assert _schema(db) == before


def test_the_operator_sees_which_setting_differs(vectors, capsys) -> None:
    from opencrab import cli
    from tests._data_folder import add_empty_content_files

    db, _ = vectors
    add_empty_content_files(db.parent)  # 명령은 등록부를 먼저 연다.
    cfg = _settings(db.parent, vector_backend="sqlite-vec", embed_dim=8)
    assert cli._optional_store(cfg, "vector") is None
    shown = "".join(capsys.readouterr().out.split())
    assert "EMBED_DIM=8" in shown and "VECTOR_DB_FILE" in shown


def test_the_same_settings_and_a_second_table_still_open(vectors) -> None:
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    db, make = vectors
    SqliteVecStore(str(db), lambda texts: [[1.0, 0, 0, 0] for _ in texts], 4, collection_name="second").close()
    for name, count in (("vectors_kure", 1), ("VECTORS_KURE", 1), ("second", 0)):
        with closing(make(vector_collection=name)) as store:
            assert store.available and store.count() == count
