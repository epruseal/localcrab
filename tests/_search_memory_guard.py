"""#542 하네스가 장치 전체의 여유 메모리 때문에 멈춘 시험을 건너뛴다(#563)."""

from __future__ import annotations

import subprocess

import pytest


def skip_if_memory_was_low(done: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
    """감시 스레드가 ``mem_available``로 끝낸 실행이면 까닭과 함께 건너뛴다. 다른 중단은 그대로 돌려준다."""
    if done.returncode == 3 and "ABORTED mem_available" in done.stderr.splitlines():
        pytest.skip("the search harness stopped: the memory available on this machine is below its guard (mem_available)")
    return done
