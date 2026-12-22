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
    "stdio": [*_CLI, "serve"],
    "module": [sys.executable, "-m", "opencrab.mcp.server"],
    # 포트 0은 운영체제가 빈 포트를 고르게 한다. 거부가 사라져도 다른 서비스와 부딪치지 않는다.
    "http": [*_CLI, "serve", "--transport", "http", "--host", "127.0.0.1"],
    "rest": [sys.executable, "-m", "uvicorn", "apps.api.main:app", "--host", "127.0.0.1", "--port", "0"],
}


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


@pytest.mark.parametrize("entry", sorted(_ENTRIES))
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


def test_unmigrated_chroma_vectors_stop_the_server(tmp_path) -> None:
    (tmp_path / "data" / "chroma").mkdir(parents=True)
    old = tmp_path / "data" / "chroma" / "chroma.sqlite3"
    conn = sqlite3.connect(old)
    conn.execute("CREATE TABLE embeddings (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO embeddings VALUES (1)")
    conn.commit()
    conn.close()
    before = old.read_bytes()
    done = _start("stdio", tmp_path)
    assert done.returncode != 0
    assert "docs/migrations.md section 6" in " ".join(done.stderr.split())
    assert old.read_bytes() == before
    assert [p.name for p in old.parent.iterdir()] == ["chroma.sqlite3"]


@pytest.mark.parametrize("entry", sorted(_ENTRIES))
def test_unmigrated_kuzu_data_stops_every_server(tmp_path, entry) -> None:
    (tmp_path / "data").mkdir()
    old = tmp_path / "data" / "graph.kuzu"
    old.write_bytes(b"kuzu")
    done = _start(entry, tmp_path)
    assert done.returncode != 0
    # rich 콘솔은 긴 줄을 접으므로 공백을 하나로 줄여 비교한다.
    assert "docs/migrations.md section 8" in " ".join(done.stderr.split())
    assert old.read_bytes() == b"kuzu"
