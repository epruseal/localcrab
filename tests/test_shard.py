"""시험 나누기와 그 확인(``tests/_shard.py``, 이슈 #971)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import _shard

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _records(*ran: list[str]) -> list[dict]:
    return [{"shard": i, "shards": len(ran), "ran": part, "seconds": {}} for i, part in enumerate(ran, 1)]


@pytest.mark.parametrize("shards", [1, 3, 7])
def test_split_puts_every_file_in_exactly_one_group(shards):
    """시간표에 없는 새 파일도 한 조각에 들고, 시간표에만 있는 지운 파일은 들지 않는다."""
    files = [f"tests/test_{i}.py" for i in range(20)]
    durations = {file: float(i) for i, file in enumerate(files[:15])} | {"tests/test_gone.py": 99.0}
    groups = _shard.split(files + files, durations, shards)
    assert len(groups) == shards
    assert sorted(file for group in groups for file in group) == sorted(files)
    assert groups == _shard.split(files[::-1], durations, shards)


def test_split_balances_by_duration():
    durations = {"a": 60.0, "b": 30.0, "c": 20.0, "d": 10.0}
    assert _shard.split(["a", "b", "c", "d"], durations, 2) == [["a"], ["b", "c", "d"]]


def test_check_accepts_a_complete_run_and_names_each_gap():
    suite = ["a::1", "a::2", "b::1"]
    assert _shard.problems(suite, _records(["a::1", "a::2"], ["b::1"])) == []
    assert _shard.problems(suite, _records(["a::1", "a::2"], [])) == ["돌지 않은 시험 1건: ['b::1']"]
    twice = _shard.problems(suite, _records(["a::1", "a::2"], ["a::1", "b::1"]))
    assert twice == ["두 번 이상 돌거나 전체 목록에 없는 시험 1건: ['a::1']"]
    assert "하나씩이 아니다" in _shard.problems(["a::1"], _records(["a::1"], [])[:1])[0]
    assert _shard.problems([], _records([], [])) == ["전체 목록이 비었다"]


def test_shards_run_the_whole_suite_once_and_a_dropped_file_fails_the_check(tmp_path):
    """작은 스위트를 실제 pytest 두 조각으로 돌린다. 모든 조각이 같은 파일을 빼도 확인이 거부한다."""
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    for name in ("a", "b", "c"):
        (suite / f"test_{name}.py").write_text(
            "import pytest\n\n@pytest.mark.parametrize('n', [1, 2])\ndef test_one(n):\n    pass\n\n"
            "def test_skipped():\n    pytest.skip('건너뛴 시험도 돈 것으로 센다')\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(_REPO_ROOT)}

    def run(*args: object) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "tests._shard", *map(str, args)],
            cwd=suite, env=env, capture_output=True, text=True, timeout=120)

    records = [tmp_path / "records" / "1.json", tmp_path / "records" / "2.json"]

    def run_shards_and_check(*args: str) -> subprocess.CompletedProcess:
        for shard, record in enumerate(records, 1):
            done = run("--shard", f"{shard}/2", f"--shard-record={record}", *args)
            assert done.returncode == 0, done.stdout + done.stderr
            assert json.loads(record.read_text(encoding="utf-8"))["ran"], "한 조각이 비었다"
        return subprocess.run(
            [sys.executable, "-m", "tests._shard", "check", str(tmp_path / "suite.txt"), *map(str, records)],
            cwd=_REPO_ROOT, capture_output=True, text=True, timeout=120)

    (tmp_path / "suite.txt").write_text(run("--collect-only").stdout, encoding="utf-8")
    complete = run_shards_and_check()
    assert complete.returncode == 0, complete.stderr
    assert "전체 시험 9건을 모두 한 번씩" in complete.stdout

    refused = run_shards_and_check("--ignore=test_b.py")
    assert refused.returncode == 1
    assert "돌지 않은 시험 3건" in refused.stderr

    assert run("--shard", "3/2").returncode == pytest.ExitCode.USAGE_ERROR
