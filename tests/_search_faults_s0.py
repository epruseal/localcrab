"""S0 말뭉치로 #542 장애 하네스를 끝까지 돌리는 시험들이 함께 쓰는 도구."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from scripts import search_faults as faults
from tests._search_memory_guard import skip_if_memory_was_low

REPO_ROOT = Path(__file__).resolve().parents[1]

# 시험을 나누는 단위가 파일이라(tests/_shard.py) 묶음마다 파일이 하나씩 있다(#1259). 묶음마다 말뭉치를 만들고
# 싣는 준비를 되풀이하므로 잘게 나누지 않는다. 묶음이 모든 시나리오를 덮는지는 test_search_faults.py가 본다.
GROUPS = {
    "timeout_cancel": ("timeout", "cancel"),
    "disk_index": ("disk_full", "index_error"),
    "resume_restart": ("resume", "restart"),
}


def scenarios(group: str) -> list[str]:
    return [sid for fault in GROUPS[group] for sid in faults.FAULTS[fault]]


def run_script(args: list[str], tmp_path: Path, script: str) -> subprocess.CompletedProcess:
    tmp = tmp_path / "tmp"
    tmp.mkdir(exist_ok=True)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", TMPDIR=str(tmp))
    return skip_if_memory_was_low(subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / script), *args],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=1500,
    ))


def failed_checks(report: dict) -> list[tuple[str, str, str, object]]:
    """Return the failed checks of each scenario step, so a CI failure names the step that missed its injection."""
    return [(sc["id"], st["name"], c["name"], c["detail"])
            for sc in report.get("scenarios", []) for st in sc["steps"] for c in st["checks"] if not c["ok"]]


def failure(report: dict, ran: subprocess.CompletedProcess) -> str:
    """실패 문장. 글자열이 아닌 값은 pytest가 짧게 줄여 멈춘 자리의 스택이 CI 기록에 남지 않는다(#1185)."""
    lines = [f"{sid} / {step} / {name}: {detail}" for sid, step, name, detail in failed_checks(report)]
    return "\n".join([str(report.get("reasons")), *lines, ran.stdout[-3000:], ran.stderr[-3000:]])


def prepare_s0(tmp_path: Path) -> tuple[Path, Path]:
    corpus = tmp_path / "corpus"
    generated = run_script(["generate", "--preset", "S0", "--seed", "542", "--out", str(corpus)],
                           tmp_path, "search_corpus.py")
    assert generated.returncode == 0, generated.stdout + generated.stderr
    work = tmp_path / "work"
    loaded = run_script(["load", "--corpus", str(corpus), "--work", str(work)], tmp_path, "search_baseline.py")
    assert loaded.returncode == 0, loaded.stdout + loaded.stderr
    return corpus, work


def check_group(tmp_path: Path, group: str) -> None:
    """한 묶음의 시나리오를 돌리고 장애가 모두 실제로 일어났는지 본다."""
    corpus, work = prepare_s0(tmp_path)
    report_path = tmp_path / "faults.json"
    ran = run_script(["run", "--corpus", str(corpus), "--work", str(work), "--run-root", str(tmp_path / "faults"),
                      "--out", str(report_path), "--scenarios", ",".join(scenarios(group))], tmp_path, "search_faults.py")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["verdict"] == "COMPLETE", failure(report, ran)
    assert ran.returncode == 0
    values = {s["id"]: s["value"] for s in report["scenarios"]}
    assert set(values) == set(scenarios(group))
    # Product verdicts are observations (design 7); only the injection is asserted.
    assert all(v != "not_injected" for v in values.values()), values
    assert all(v != "unavailable" or sid == "D1b" for sid, v in values.items()), values
    for scenario in report["scenarios"]:
        assert (tmp_path / "faults" / scenario["id"] / "result.json").exists()
