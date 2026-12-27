"""하위 프로세스에서 CLI의 기본 기록과 명령 출력을 분리한다."""

import json
import os
import subprocess
import sys
from pathlib import Path

_BOOT = """
import logging
from opencrab.cli import main
from opencrab.stores import factory
from tests._version_env import embed
factory._make_kure_embedding_function = lambda settings: embed
"""

# 표준 오류를 읽는 쪽이 끊긴 파이프와, 읽지 않아 가득 찬 파이프.
BROKEN = """
import os
read, write = os.pipe()
os.dup2(write, 2)
os.close(read)
"""
FULL = """
import contextlib, os
read, write = os.pipe()
os.set_blocking(write, False)
with contextlib.suppress(BlockingIOError):
    while True:
        os.write(write, b"x" * 4096)
os.set_blocking(write, True)
os.dup2(write, 2)
"""


def run_cli(root, *args, setup="", level="INFO", code=0):
    """임베딩은 글자에서 만든 고정 벡터를 쓴다. 결함은 명령을 부르기 직전에 넣는다."""
    env = {"PATH": os.environ["PATH"], "LOCAL_DATA_DIR": str(root), "LOCALCRAB_ENV_FILE": os.devnull,
           "STORAGE_MODE": "sqlite", "EMBED_DIM": "4", "LOG_LEVEL": level, "OPENBLAS_NUM_THREADS": "1"}
    result = subprocess.run([sys.executable, "-B", "-c", _BOOT + setup + "\nmain()", *args],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == code, (result.stdout, result.stderr)
    return result


def events_for(result, event, phases):
    """명령의 오류 안내는 따로 둔다. 실행 기록은 허용한 칸만 담는다."""
    events = [json.loads(line) for line in result.stderr.splitlines() if line.startswith("{")]
    assert [row["phase"] for row in events] == phases
    first = events[0]
    assert first["run_id"] and all(row["run_id"] == first["run_id"] for row in events)
    assert all(row["schema"] == 1 and row["event"] == event for row in events)
    times = [row["elapsed"] for row in events]
    assert times == sorted(times) and times[0] >= 0
    fields = {"schema", "event", "run_id", "phase", "elapsed"}
    fields |= {"mode", "error_type"} if event == "storage_import" else {"deleted", "batches"}
    assert all(row.keys() <= fields for row in events)
    return events
