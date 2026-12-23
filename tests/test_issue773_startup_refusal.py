"""#773: 지운 백엔드의 설정이나 데이터로는 어느 서버도 뜨지 않는다.

설정 검증과 팩토리 단위 시험은 ``test_factory_storage_modes.py``에 있다. 여기서는 실제 시작 명령을
하위 프로세스로 띄워, 거부가 0이 아닌 종료와 이유로 운영자에게 닿는지 본다.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys

import pytest

_CLI = [sys.executable, "-c", "from opencrab.cli import main; main()"]
_ENTRIES = {
    "init": [*_CLI, "init"],
    "status": [*_CLI, "status"],
    "stdio": [*_CLI, "serve"],
    "module": [sys.executable, "-m", "opencrab.mcp.server"],
    # 포트 0은 운영체제가 빈 포트를 고르게 한다. 거부가 사라져도 다른 서비스와 부딪치지 않는다.
    "http": [*_CLI, "serve", "--transport", "http", "--host", "127.0.0.1"],
    "rest": [sys.executable, "-m", "uvicorn", "apps.api.main:app", "--host", "127.0.0.1", "--port", "0"],
}
_SERVERS = ["http", "module", "rest", "stdio"]


def _start(entry: str, tmp_path, **extra: str) -> subprocess.CompletedProcess[str]:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path / "home"),
        "PYTHONPATH": root,
        "LOCAL_DATA_DIR": str(tmp_path / "data"),
        "MCP_HTTP_PORT": "0",
        **extra,
    }
    (tmp_path / "home").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    # 입력을 닫아 두므로 거부하지 않는 stdio 서버는 0으로 끝난다. HTTP 서버는 시한에 걸린다.
    return subprocess.run(
        _ENTRIES[entry], cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
    )


@pytest.mark.parametrize("entry", _SERVERS)
def test_removed_storage_mode_stops_every_server(tmp_path, entry) -> None:
    done = _start(entry, tmp_path, STORAGE_MODE="docker", POSTGRES_URL="postgresql://u:hidden-pw@127.0.0.1:1/x")
    assert done.returncode != 0
    assert "STORAGE_MODE=docker was removed" in done.stderr
    assert "docs/migrations.md section 8" in done.stderr
    assert "hidden-pw" not in done.stdout + done.stderr
    assert list((tmp_path / "data").iterdir()) == []


@pytest.mark.parametrize(("name", "value"), [("VECTOR_BACKEND", "chroma"), ("EMBEDDING_BACKEND", "local")])
def test_removed_vector_setting_stops_the_server(tmp_path, name, value) -> None:
    """네 시작 명령은 같은 Settings를 만든다. 명령마다의 전달은 위 시험이 보므로 하나만 띄운다."""
    done = _start("stdio", tmp_path, **{name: value})
    assert done.returncode != 0
    assert f"{name}={value} was removed" in done.stderr
    assert "docs/migrations.md section 6" in done.stderr
    assert list((tmp_path / "data").iterdir()) == []


def _kuzu(data) -> None:
    (data / "graph.kuzu").write_bytes(b"kuzu")


def _chroma(data) -> None:
    (data / "chroma").mkdir()
    conn = sqlite3.connect(data / "chroma" / "chroma.sqlite3")
    conn.execute("CREATE TABLE embeddings (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO embeddings VALUES (1)")
    conn.commit()
    conn.close()


def _files(data) -> dict[str, bytes]:
    return {str(p.relative_to(data)): p.read_bytes() for p in data.rglob("*") if p.is_file()}


_LEGACY = pytest.mark.parametrize(("make", "section"), [(_kuzu, 8), (_chroma, 6)], ids=["kuzu", "chroma"])


@_LEGACY
@pytest.mark.parametrize("entry", _SERVERS)
def test_unmigrated_data_stops_every_server(tmp_path, entry, make, section) -> None:
    data = tmp_path / "data"
    data.mkdir()
    make(data)
    before = _files(data)
    done = _start(entry, tmp_path)
    assert done.returncode != 0
    # rich 콘솔은 긴 줄을 접으므로 공백을 하나로 줄여 비교한다.
    assert f"docs/migrations.md section {section}" in " ".join(done.stderr.split())
    assert _files(data) == before


@_LEGACY
@pytest.mark.parametrize("entry", ["stdio", "module"])
def test_refusal_leaves_no_file_next_to_an_existing_user(tmp_path, entry, make, section) -> None:
    """사용자가 있으면 사용자 안내를 지나 저장소를 연다. SQL 저장소를 먼저 열면 거부하면서 잠금 파일을 남긴다."""
    from opencrab.auth import bootstrap_local_user
    from opencrab.stores.sql_store import SQLStore

    data = tmp_path / "data"
    data.mkdir()
    sql = SQLStore(f"sqlite:///{data / 'opencrab.db'}")
    bootstrap_local_user(sql, issue_token=False)
    sql.close()
    (data / "write.lock").unlink(missing_ok=True)
    make(data)
    before = _files(data)
    done = _start(entry, tmp_path)
    assert done.returncode != 0
    assert f"docs/migrations.md section {section}" in " ".join(done.stderr.split())
    assert _files(data) == before


@_LEGACY
@pytest.mark.parametrize("entry", ["init", "stdio", "module", "status"])
def test_unmigrated_data_is_reported_before_the_user_setup(tmp_path, entry, make, section) -> None:
    """사용자가 없다는 안내를 먼저 하면, 안내대로 init을 실행한 사람이 옛 데이터 옆에 빈 저장소를 만든다."""
    data = tmp_path / "data"
    data.mkdir()
    make(data)
    before = _files(data)
    done = _start(entry, tmp_path, OPENCRAB_BOOTSTRAP_ON_EMPTY="1")
    assert done.returncode != 0
    assert f"docs/migrations.md section {section}" in " ".join(done.stderr.split())
    assert "opencrab init" not in " ".join(done.stderr.split())
    assert _files(data) == before
    assert not (tmp_path / ".env").exists()


def test_status_still_reports_an_unreachable_database(tmp_path) -> None:
    """옛 데이터 검사의 연결 실패가 status를 멈추면 운영자가 어느 저장소가 죽었는지 볼 수 없다."""
    (tmp_path / "data").mkdir()
    _kuzu(tmp_path / "data")
    done = _start("status", tmp_path, STORAGE_MODE="pg", POSTGRES_URL="postgresql://u:hidden-pw@127.0.0.1:1/x", COLUMNS="300")
    assert done.returncode == 0, done.stderr
    assert done.stdout.count("UNAVAILABLE") == 4
    assert "hidden-pw" not in done.stdout + done.stderr


@pytest.mark.parametrize("force", [False, True], ids=["new_env", "forced_env"])
def test_init_checks_the_folder_that_the_new_env_file_names(tmp_path, force) -> None:
    """init은 새 .env가 가리키는 폴더에 사용자를 만든다. 지금 설정의 폴더만 보면 그 폴더의 옛 데이터를 놓친다."""
    planned, current = tmp_path / "planned", tmp_path / "data"
    planned.mkdir()
    current.mkdir()
    (planned / "graph.kuzu").write_bytes(b"kuzu")
    (tmp_path / ".env.example").write_text(f"LOCAL_DATA_DIR={planned}\n", encoding="utf-8")
    if force:
        (tmp_path / ".env").write_text(f"LOCAL_DATA_DIR={current}\n", encoding="utf-8")
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.abspath(__file__)))}
    done = subprocess.run(
        [*_CLI, "init", *(["--force"] if force else [])], cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 1
    assert "docs/migrations.md section 8" in " ".join(done.stderr.split())
    assert [p.name for p in planned.iterdir()] == ["graph.kuzu"]
    assert list(current.iterdir()) == []
    assert (tmp_path / ".env").exists() is force
    if force:
        assert (tmp_path / ".env").read_text(encoding="utf-8") == f"LOCAL_DATA_DIR={current}\n"
