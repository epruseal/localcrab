"""#542 장애 하네스의 신호 주입이 실행기의 속도에 기대지 않는지 본다(#596, #597, #931)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys

import pytest

from tests._search_faults_s0 import REPO_ROOT, failed_checks, prepare_s0
from tests._search_memory_guard import skip_if_memory_was_low


def _ignore_signals() -> None:
    """셸의 ``&``나 nohup처럼 신호를 무시하는 처분을 물려준다(#931)."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)


@pytest.mark.parametrize(("ro_delay", "budget_scale", "scenarios", "before"), [
    pytest.param("0.5", "1", "C3,K1", None, id="parent_stall"),
    pytest.param("0", "50", "C3", None, id="fast_runner"),
    pytest.param("5", "1", "K3", None, id="parent_stall_drain"),
    pytest.param("0", "1", "C3", _ignore_signals, id="ignoring_parent"),
])
def test_signal_injection_does_not_depend_on_runner_speed(tmp_path, ro_delay, budget_scale, scenarios, before):
    """#596, #597: the C3, K1 and K3 signals land on a live child when the parent stalls or the runner is fast.

    The child script stalls the parent after every progress read by ``ro_delay``
    seconds and scales the --max-seconds budget by ``budget_scale``. The harness
    has to confirm the injection of every selected scenario anyway. #931: also when
    the harness inherits ignored signals (``before``).
    """
    corpus, work = prepare_s0(tmp_path)
    report_path = tmp_path / "faults.json"
    tmp = tmp_path / "tmp"
    tmp.mkdir(exist_ok=True)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", TMPDIR=str(tmp))
    ran = skip_if_memory_was_low(subprocess.run(
        [sys.executable, str(REPO_ROOT / "tests" / "search_faults_timing_child_596.py"), ro_delay, budget_scale,
         "run", "--corpus", str(corpus), "--work", str(work), "--run-root", str(tmp_path / "faults"),
         "--out", str(report_path), "--scenarios", scenarios],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=1500, preexec_fn=before))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["verdict"] == "COMPLETE", (report.get("reasons"), failed_checks(report),
                                             ran.stdout[-3000:], ran.stderr[-3000:])
    values = {s["id"]: s["value"] for s in report["scenarios"]}
    assert set(values) == set(scenarios.split(","))
    assert all(v != "not_injected" for v in values.values()), values
