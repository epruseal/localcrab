"""#990: 데이터 폴더가 없는 기계에서 README의 첫 설치 순서가 그대로 성공한다.

다른 init 시험은 폴더가 이미 있는 자리에서 시작한다. 여기서는 실제 명령을 하위 프로세스로 띄우고,
데이터 폴더를 만드는 일을 init에 맡긴다.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

_CLI = [sys.executable, "-c", "from opencrab.cli import main; main()"]
_REQUESTS = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ontology_manifest", "arguments": {}}},
]


def _run(tmp_path: Path, *args: str, stdin: str = "", **extra: str) -> subprocess.CompletedProcess[str]:
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir(exist_ok=True)
    work.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "EMBEDDING_BACKEND": "openai",
        **extra,
    }
    return subprocess.run([*_CLI, *args], cwd=work, env=env, input=stdin, capture_output=True, text=True, timeout=120)


def _rows(folder: Path, table: str) -> int:
    conn = sqlite3.connect(folder / "opencrab.db")
    try:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize("nested", [False, True], ids=["default_folder", "nested_folder"])
def test_init_then_serve_works_without_a_data_folder(tmp_path, nested) -> None:
    folder = tmp_path / "a" / "b" / "data" if nested else tmp_path / "home" / ".local" / "share" / "localcrab"
    extra = {"LOCAL_DATA_DIR": str(folder)} if nested else {}

    first = _run(tmp_path, "init", **extra)
    assert first.returncode == 0, first.stdout + first.stderr
    assert "Bootstrap token" in first.stdout

    again = _run(tmp_path, "init", **extra)
    assert again.returncode == 0, again.stdout + again.stderr
    assert "already bootstrapped" in again.stdout
    assert (_rows(folder, "users"), _rows(folder, "api_tokens")) == (1, 1)

    served = _run(tmp_path, "serve", stdin="".join(json.dumps(r) + "\n" for r in _REQUESTS), **extra)
    assert served.returncode == 0, served.stderr
    answers = {answer["id"]: answer for answer in map(json.loads, served.stdout.splitlines())}
    assert "serverInfo" in answers[1]["result"]
    assert answers[2]["result"].get("isError", False) is False
    assert answers[2]["result"]["content"]


def test_init_names_the_folder_when_a_file_takes_its_place(tmp_path) -> None:
    taken = tmp_path / "taken"
    taken.write_text("keep", encoding="utf-8")
    for folder in (taken, taken / "data"):
        done = _run(tmp_path, "init", LOCAL_DATA_DIR=str(folder))
        assert done.returncode == 1
        assert f"Cannot create the data folder {folder}: " in done.stderr
        assert "LOCAL_DATA_DIR" in done.stderr
        assert "Traceback" not in done.stderr
        assert "Bootstrap token" not in done.stdout
    assert taken.read_text(encoding="utf-8") == "keep"


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs enforced directory permissions")
def test_init_names_the_folder_when_the_parent_is_read_only(tmp_path) -> None:
    parent = tmp_path / "locked"
    parent.mkdir(mode=0o500)
    folder = parent / "data"
    try:
        done = _run(tmp_path, "init", LOCAL_DATA_DIR=str(folder))
    finally:
        parent.chmod(0o700)
    assert done.returncode == 1
    assert f"Cannot create the data folder {folder}: Permission denied" in done.stderr
    assert not folder.exists()


@pytest.mark.parametrize("single", [False, True], ids=["removed_mode", "single_file"])
def test_refused_setup_does_not_leave_a_new_folder(tmp_path, single) -> None:
    folder = tmp_path / "data"
    extra = {"SINGLE_SQLITE_FILE": str(folder / "single.db")} if single else {"STORAGE_MODE": "docker"}
    done = _run(tmp_path, "init", LOCAL_DATA_DIR=str(folder), **extra)
    assert done.returncode != 0
    assert not folder.exists()
    assert not (tmp_path / "work" / ".env").exists()


def test_a_read_command_does_not_create_the_data_folder(tmp_path) -> None:
    """경로를 잘못 적은 읽기 명령이 빈 폴더와 빈 DB를 남기지 않게, 폴더는 init만 만든다."""
    folder = tmp_path / "mistyped"
    done = _run(tmp_path, "user", "list", LOCAL_DATA_DIR=str(folder))
    assert done.returncode != 0
    assert not folder.exists()
