"""#973 단계 2, #700, #702: 모든 명령이 같은 폴더를 같은 검사로 본다."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from opencrab.cli import main
from opencrab.config import Settings, get_settings
from opencrab.stores import factory
from opencrab.stores._data_folder import MissingStoreFileError
from opencrab.stores._single_file import UnreadableFolderError
from opencrab.stores.backup import BackupError, backup_data_dir, backup_single_root
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.sql_store import SQLStore
from scripts.import_obsidian_vault import import_vault
from tests.test_issue973_first_start import (
    _CLI,
    _SERVERS,
    _drop,
    _files,
    _folder_with_pack,
    _init_only,
    _settings,
    _start,
)

_ROOT = Path(__file__).resolve().parents[1]
# 파일 하나만 읽고 그 파일이 없으면 먼저 끝난다. 다른 파일이 없어져도 계획을 낸다.
_ONE_FILE = ("packs backfill-pack-id", "packs document-indexes", "packs incoming-edge-index", "packs source-fts-orphans",
             "packs source-fts-refresh", "packs prune-audit")
_OPENS_STORES = (
    "status", "user list", "user add", "user enable", "user disable", "token issue", "token list", "token revoke",
    "packs list", "packs show", "packs register", "packs repair-registry", "packs repair-anchors", "query", "ingest", "claim-status",
    "packs bm25-index status", "packs bm25-index verify", "packs bm25-index backfill", "packs bm25-index drop --yes",
)


def _env(home: Path, **extra: str) -> dict[str, str]:
    home.mkdir(exist_ok=True)
    return {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "PYTHONPATH": str(_ROOT), "COLUMNS": "2000",
            "LOCALCRAB_ENV_FILE": os.devnull, "OPENAI_API_BASE": "http://127.0.0.1:9/v1", **extra}


def _every_command(base: Path, state: str) -> dict[str, dict]:
    done = subprocess.run([sys.executable, "-m", "tests._every_command", str(base), state], cwd=_ROOT,
                          env=_env(base / "home"), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads((base / "report.json").read_text(encoding="utf-8"))


def _command(home: Path, data: str | Path, *args: str) -> tuple[int, str]:
    done = subprocess.run([*_CLI, *args], cwd=home.parent, env=_env(home, LOCAL_DATA_DIR=str(data)),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    return done.returncode, " ".join((done.stdout + done.stderr).split())


# ---------------------------------------------------------------------------
# 새 폴더와 파일이 없어진 폴더
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["absent", "empty"])
def test_only_init_makes_a_database_in_a_new_folder(tmp_path, state) -> None:
    """다른 명령이 빈 파일을 만들면 다음 ``init``이 단일 파일로 시작하지 못한다."""
    report = _every_command(tmp_path, state)
    assert {name: r["refusal"] for name, r in report.items() if r["refusal"]} == {}
    assert {name: r["made"] for name, r in report.items() if r["made"]} == {}
    for name in _OPENS_STORES:
        got = report[name]
        reason = "local_principal" if name == "packs register" else "opencrab init"
        assert got["code"] == 1 and reason in got["output"] and got["crash"] == "", (name, got)
    folders = [path for path in tmp_path.glob("*/data") if any(path.glob("*.db*"))]
    assert len(folders) == 1 and (folders[0] / "single.db").exists()  # init의 폴더다.


@pytest.mark.parametrize("missing", ["opencrab.db", "graph.db", "doc_store.db"])
def test_no_command_hides_a_lost_file(tmp_path, missing) -> None:
    template = tmp_path / "template"
    _folder_with_pack(template)
    _drop(template, missing)
    report = _every_command(tmp_path, "template")
    init = report.pop("init")
    assert init["code"] == 0 and init["made"] == (["opencrab.db"] if missing == "opencrab.db" else [])
    assert {name: r["made"] for name, r in report.items() if r["made"]} == {}
    assert {name: r["crash"] for name, r in report.items() if r["crash"]} == {}
    for name in _OPENS_STORES:
        assert report[name]["code"] == 1 and missing in report[name]["output"] and "missing" in report[name]["output"], (name, report[name])
    kept = "doc_store.db" if missing == "graph.db" else "graph.db"
    for name in _ONE_FILE:
        uses_kept = name in (_ONE_FILE[0], _ONE_FILE[2]) if kept == "graph.db" else name in (_ONE_FILE[1], *_ONE_FILE[3:])
        if uses_kept:
            assert report[name]["code"] == 0, (name, report[name])
            assert report[f"{name} --apply"]["made"] == []


def test_init_restores_the_registry_of_an_old_folder(tmp_path) -> None:
    """등록부가 없던 옛 설치의 절차다. init 다음에 packs register가 된다(docs/migrations.md)."""
    data, home = tmp_path / "data", tmp_path / "home"
    _folder_with_pack(data)
    _drop(data, "opencrab.db")
    assert _command(home, data, "init")[0] == 0
    code, text = _command(home, data, "packs", "register", "user-pack-a", "--apply")
    assert code == 0, text


def test_claim_data_dir_leaves_a_single_root_alone(tmp_path, monkeypatch) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "ledger.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("LOCAL_DATA_DIR", str(root))
    monkeypatch.setenv("VECTOR_BACKEND", "pgvector")
    get_settings.cache_clear()
    monkeypatch.setattr(factory, "_get_pg_engine", lambda url: None)
    monkeypatch.setattr("opencrab.stores._pg_data_dir.binding", lambda *a: {"bound_to": "unbound"})
    monkeypatch.setattr("opencrab.stores._pg_data_dir.claim", lambda *a: None)
    before = _files(root)
    got = CliRunner().invoke(main, ["claim-data-dir", "--apply"])
    assert got.exit_code == 1 and "SINGLE_SQLITE_FILE" in got.output, got.output
    assert _files(root) == before


# ---------------------------------------------------------------------------
# 경로(#702)
# ---------------------------------------------------------------------------


def _two_meanings(tmp_path: Path) -> tuple[str, Path, Path]:
    """``b/link/../data``는 링크를 풀면 a/data, 글자로 접으면 b/data다."""
    real, folded = tmp_path / "a/data", tmp_path / "b/data"
    (tmp_path / "a/sub").mkdir(parents=True)
    (tmp_path / "b").mkdir()
    real.mkdir()
    folded.mkdir()
    (tmp_path / "b/link").symlink_to(tmp_path / "a/sub")
    return f"{tmp_path}/b/link/../data", real, folded


@pytest.mark.parametrize("args", [("init",), ("status",), ("user", "list")])
def test_a_folder_value_with_two_meanings_is_refused(tmp_path, args) -> None:
    value, real, folded = _two_meanings(tmp_path)
    code, text = _command(tmp_path / "home", value, *args)
    assert code == 1 and "can mean two folders" in text and "migrations.md" in text
    assert list(real.iterdir()) == list(folded.iterdir()) == []


@pytest.mark.parametrize("before", ["", "absent/../"])
def test_a_link_that_cannot_be_read_does_not_choose_a_folder(tmp_path, before) -> None:
    """살펴볼 수 없는 링크 뒤의 ``..``는 글자로 풀린다. 전에는 다른 폴더에 등록부를 만들었다."""
    if os.geteuid() == 0:
        pytest.skip("root는 권한 없는 폴더도 읽는다")
    (tmp_path / "a/sub/n").mkdir(parents=True)
    (tmp_path / "a/data").mkdir()
    (tmp_path / "b/data").mkdir(parents=True)
    blocked = tmp_path / "b/blocked"
    blocked.mkdir()
    (blocked / "link").symlink_to(tmp_path / "a/sub/n")
    blocked.chmod(0)
    try:
        code, text = _command(tmp_path / "home", f"{tmp_path}/{before}b/blocked/link/../../data", "user", "list")
    finally:
        blocked.chmod(0o755)
    assert code == 1 and "can mean two folders" in text
    assert list((tmp_path / "a/data").iterdir()) == list((tmp_path / "b/data").iterdir()) == []


def test_a_link_to_a_folder_with_a_question_mark_still_works(tmp_path) -> None:
    """링크를 풀면 링크 이름에 없던 ``?``가 나타난다. 그래도 그 폴더의 파일을 연다(#1279)."""
    (tmp_path / "data?old").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "data?old")
    for args in (("init",), ("status",), ("packs", "list")):
        code, text = _command(tmp_path / "home", tmp_path / "link", *args)
        assert code == 0, text[-3000:]
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env", "data?old", "home", "link"]
    assert {"single.db", "billing.db", "write.lock"} <= set(_files(tmp_path / "data?old"))


def test_a_folder_argument_with_two_meanings_is_refused(tmp_path) -> None:
    """백업과 가져오기는 폴더를 인자로도 받는다. 전에는 읽는 폴더와 잠그는 폴더가 갈렸다."""
    value, real, folded = _two_meanings(tmp_path)
    five, single = _settings(real), SimpleNamespace(single_sqlite_file=str(real / "single.db"))
    with pytest.raises(BackupError, match="can mean two folders"):
        backup_data_dir(value, tmp_path, settings=five)
    with pytest.raises(BackupError, match="can mean two folders"):
        backup_single_root(value, tmp_path, settings=single)
    with pytest.raises(ValueError, match="can mean two folders"):
        import_vault(tmp_path, Path(value))
    assert list(real.iterdir()) == list(folded.iterdir()) == []


@pytest.mark.parametrize("form", ["link", "relative", "absent_parent"])
def test_every_store_and_the_lock_use_one_folder(tmp_path, monkeypatch, form) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "link").symlink_to(data)
    monkeypatch.chdir(tmp_path)
    value = {"link": f"{tmp_path}/link", "relative": "data", "absent_parent": f"{tmp_path}/absent/../data"}[form]
    cfg = Settings(_env_file=None, LOCAL_DATA_DIR=value)
    assert cfg.local_data_dir == str(tmp_path / ("link" if form == "link" else "data"))
    for make in (factory.make_graph_store, factory.make_doc_store, factory.make_vector_store, factory.make_sql_store):
        make(cfg).close()
    with closing(factory.make_billing_sql_store(cfg, None)) as billing:
        assert billing.ping()
    assert {"graph.db", "doc_store.db", "vectors.db", "opencrab.db", "billing.db", "write.lock"} <= set(_files(data))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["data", "link"]


@pytest.mark.parametrize("value", ["", "  "])
def test_a_blank_folder_is_not_resolved_to_the_working_directory(value) -> None:
    """init과 자동 생성이 빈 값을 거부한다. 절대 경로로 풀면 그 검사를 지나간다."""
    assert Settings(_env_file=None, LOCAL_DATA_DIR=value).local_data_dir == value


def test_a_loss_is_found_behind_an_absent_parent(tmp_path) -> None:
    """검사와 열기가 같은 폴더를 본다. 전에는 검사가 없는 폴더로 보고 열기가 등록부를 만들었다."""
    data = tmp_path / "data"
    _folder_with_pack(data)
    _drop(data, "opencrab.db")
    before = _files(data)
    code, text = _command(tmp_path / "home", f"{tmp_path}/absent/../data", "user", "list")
    assert code == 1 and "opencrab.db is missing" in text and _files(data) == before


def test_a_sqlite_url_is_checked_at_the_file_that_the_engine_opens(tmp_path) -> None:
    value, _real, folded = _two_meanings(tmp_path)
    with closing(sqlite3.connect(folded / "opencrab.db")) as conn:
        conn.execute("CREATE TABLE pack_delete_operations (x)")
    before = _files(folded)
    with pytest.raises(RuntimeError, match="requires shared connection"):
        SQLStore(f"sqlite:///{value}/opencrab.db")
    assert _files(folded) == before


def test_a_linked_database_file_still_opens(tmp_path) -> None:
    data, other = tmp_path / "data", tmp_path / "other"
    data.mkdir()
    other.mkdir()
    LocalGraphStore(str(other / "graph.db")).close()
    (data / "graph.db").symlink_to(other / "graph.db")
    with closing(factory.make_graph_store(_settings(data))) as graph:
        graph.upsert_node("Entity", "n1", {"name": "n1"}, space_id="concept")
    with closing(sqlite3.connect(other / "graph.db")) as conn:
        assert conn.execute("SELECT count(*) FROM graph_nodes").fetchone() == (1,)


def test_content_in_the_wal_of_a_linked_file_counts_as_content(tmp_path) -> None:
    """SQLite는 ``-wal``을 링크가 가리키는 파일 옆에 둔다. 링크 옆만 보면 확정된 행을 놓친다."""
    data, other = tmp_path / "data", tmp_path / "other"
    _init_only(data)
    other.mkdir()
    (data / "doc_store.db").symlink_to(other / "doc_store.db")
    with closing(sqlite3.connect(other / "doc_store.db")) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE doc_sources (source_id TEXT)")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("INSERT INTO doc_sources VALUES ('s1')")
        conn.commit()
        with pytest.raises(MissingStoreFileError, match="graph.db"):
            factory.refuse_unready_folder(_settings(data))


# ---------------------------------------------------------------------------
# 그 밖의 입구
# ---------------------------------------------------------------------------


def test_the_promotion_command_does_not_hide_a_lost_file(tmp_path) -> None:
    data, package = tmp_path / "data", tmp_path / "package.json"
    _init_only(data)
    with closing(sqlite3.connect(data / "doc_store.db")) as conn:
        conn.execute("CREATE TABLE doc_sources (source_id TEXT)")
        conn.execute("INSERT INTO doc_sources VALUES ('s1')")
        conn.commit()
    package.write_text(json.dumps({"package_id": "p", "mission_id": "m", "run_id": "r", "nodes": [], "edges": []}),
                       encoding="utf-8")
    before = _files(data)
    env = _env(tmp_path / "home", LOCAL_DATA_DIR=str(data))
    env["PYTHONPATH"] = os.pathsep.join([str(_ROOT), str(_ROOT / "crabharness")])
    done = subprocess.run([sys.executable, "-m", "crabharness", "promotion-apply", str(package)], cwd=tmp_path, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert done.returncode == 1 and "graph.db missing from LOCAL_DATA_DIR" in done.stderr, done.stderr[-3000:]
    assert _files(data) == before


def test_status_makes_no_folder_for_a_single_file(tmp_path, monkeypatch) -> None:
    root = tmp_path / "absent"
    monkeypatch.setenv("LOCAL_DATA_DIR", str(root))
    monkeypatch.setenv("SINGLE_SQLITE_FILE", str(root / "single.db"))
    get_settings.cache_clear()
    assert CliRunner().invoke(main, ["status"]).exit_code == 1
    assert not root.exists()


@pytest.mark.parametrize("args", [("status",), ("user", "list"), ("packs", "repair-registry")])
def test_a_command_names_the_old_data_without_a_traceback(tmp_path, args) -> None:
    data = tmp_path / "data"
    _init_only(data)
    (data / "graph.kuzu").write_bytes(b"old")
    code, text = _command(tmp_path / "home", data, *args)
    assert code == 1 and "Kuzu graph" in text and "Traceback" not in text, text[-3000:]


# ---------------------------------------------------------------------------
# 살펴볼 수 없는 폴더(#700)
# ---------------------------------------------------------------------------


@pytest.fixture()
def unreadable(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root는 권한 없는 폴더도 읽는다")
    parent = tmp_path / "parent"
    (parent / "data").mkdir(parents=True)
    parent.chmod(0)
    yield parent / "data"
    parent.chmod(0o755)
    assert list((parent / "data").iterdir()) == []


@pytest.mark.parametrize("make_user", ["0", "1"])
@pytest.mark.parametrize("entry", _SERVERS)
def test_a_server_names_the_reason_for_an_unreadable_folder(tmp_path, unreadable, entry, make_user) -> None:
    code, text = _start(entry, tmp_path, LOCAL_DATA_DIR=str(unreadable), OPENCRAB_BOOTSTRAP_ON_EMPTY=make_user)
    assert code not in (0, None) and "cannot be inspected" in text, text[-3000:]
    if entry != "rest":  # Starlette는 lifespan의 거부에 traceback을 붙인다.
        assert "Traceback" not in text


@pytest.mark.parametrize("args", [("init",), ("status",), ("user", "list"), ("packs", "list")])
def test_a_command_names_the_reason_for_an_unreadable_folder(tmp_path, unreadable, args) -> None:
    code, text = _command(tmp_path / "home", unreadable, *args)
    assert code == 1 and "cannot be inspected" in text and "Traceback" not in text, text[-3000:]


def test_the_local_user_lookup_names_the_reason_for_an_unreadable_folder(unreadable) -> None:
    with pytest.raises(UnreadableFolderError, match="Permission denied"):
        factory.make_auth_sql_store(_settings(unreadable))
