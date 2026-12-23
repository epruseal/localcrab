"""#542 하네스가 장치 전체의 여유 메모리 때문에 멈춘 시험을 시험에서 뺀다(#563)."""

from __future__ import annotations

import subprocess

import pytest

from scripts import search_baseline as harness


def skip_if_memory_was_low(done: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
    """감시 스레드가 ``mem_available``로 끝낸 실행이면 까닭과 함께 건너뛴다. 다른 중단은 그대로 돌려준다."""
    if done.returncode == 3 and "ABORTED mem_available" in done.stderr.splitlines():
        pytest.skip("the search harness stopped: the memory available on this machine is below its guard (mem_available)")
    return done


def read_no_machine_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """하네스를 pytest 프로세스 안에서 부르는 시험에 쓴다. 감시 스레드가 장치 전체의 메모리를 읽지 못하게 한다.

    그 스레드는 ``os._exit(3)``으로 끝내므로 메모리가 모자라면 건너뛸 틈 없이 pytest 전체가 끝난다. 문턱은 그대로다.
    """
    read = harness._read_kib
    monkeypatch.setattr(harness, "_read_kib", lambda path, key: None if path == "/proc/meminfo" else read(path, key))
