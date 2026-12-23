"""#773: 옛 이름 STORAGE_MODE=local의 경고는 표준 오류로만 나간다.

명령의 표준 출력을 읽는 정기 작업과 표준 출력이 통신 자리인 MCP stdio가 있다. 경고가 어디로 나가는지는
명령마다의 로깅 설정이 정하므로 실제 명령을 하위 프로세스로 띄워 본다.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

# 질의는 임베딩을 부른다. conftest의 mock_embedding은 하위 프로세스에 닿지 않으므로 같은 가짜를 여기서 넣는다(#698).
_CLI = [sys.executable, "-c", (
    "from opencrab.stores import factory; from tests._vec_helpers import MockEF; "
    "factory._make_kure_embedding_function = lambda settings: MockEF(settings.embed_dim); "
    "from opencrab.cli import main; main()"
)]
_WARNING = "STORAGE_MODE=local is the old name"


@pytest.fixture
def run(tmp_path):
    (tmp_path / "data").mkdir()
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "PYTHONPATH": root,
        "LOCAL_DATA_DIR": str(tmp_path / "data"),
        "COLUMNS": "300",
    }

    def _run(mode: str, *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        done = subprocess.run(
            [*_CLI, *args], cwd=tmp_path, env={**env, "STORAGE_MODE": mode}, input=stdin, capture_output=True, text=True, timeout=120,
        )
        assert done.returncode == 0, done.stderr
        return done

    _run("sqlite", "init")
    return _run


_PING = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"


@pytest.mark.parametrize(
    ("args", "stdin", "warns"),
    [
        (["query", "anything", "--json-envelope"], "", True),
        (["status"], "", True),
        # stdio 서버는 표준 오류에도 ERROR 이상만 남긴다.
        (["serve"], _PING, False),
    ],
    ids=["query", "status", "stdio"],
)
def test_old_mode_name_changes_nothing_on_stdout(run, args, stdin, warns) -> None:
    old, new = run("local", *args, stdin=stdin), run("sqlite", *args, stdin=stdin)
    assert (_WARNING in old.stderr) is warns
    assert _WARNING not in new.stderr
    assert old.stdout.strip()
    assert old.stdout == new.stdout
