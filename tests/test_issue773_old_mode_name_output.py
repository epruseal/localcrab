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

_CLI = [sys.executable, "-c", "from opencrab.cli import main; main()"]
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
        # 임베딩 서버도 내려받기도 없이 돈다. 빈 저장소의 질의는 결과 없이 끝난다.
        "OPENAI_API_BASE": "http://127.0.0.1:1/v1",
        "LOCAL_GGUF_PATH": str(tmp_path / "absent.gguf"),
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
    if args == ["status"]:
        assert old.stdout == new.stdout
    else:
        # 응답에는 시각이 들어갈 수 있어 줄마다 JSON 객체의 키를 비교한다. 다른 글이 섞이면 읽기부터 실패한다.
        shape = [[sorted(json.loads(text)) for text in _documents(done.stdout)] for done in (old, new)]
        assert shape[0] == shape[1]


def _documents(stdout: str) -> list[str]:
    """MCP는 한 줄이 문서 하나이고, 질의 응답은 출력 전체가 문서 하나다."""
    return stdout.splitlines() if '"jsonrpc"' in stdout else [stdout]
