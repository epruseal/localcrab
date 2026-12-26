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
    # 시간이 같으면 이름 순이다. 조각마다 다른 프로세스에서 나누므로 순서가 프로세스에 기대면 안 된다.
    assert _shard.split(list("hgfedcba"), {}, 2) == [list("aceg"), list("bdfh")]


def test_check_accepts_a_complete_run_and_names_each_gap():
    suite = ["a::1", "a::2", "b::1"]
    assert _shard.problems(suite, _records(["a::1", "a::2"], ["b::1"])) == []
    assert _shard.problems(suite, _records(["a::1", "a::2"], [])) == ["돌지 않은 시험 1건: ['b::1']"]
    twice = _shard.problems(suite, _records(["a::1", "a::2"], ["a::1", "b::1"]))
    assert twice == ["두 번 이상 돌거나 전체 목록에 없는 시험 1건: ['a::1']"]
    assert "하나씩이 아니다" in _shard.problems(["a::1"], _records(["a::1"], [])[:1])[0]
    assert _shard.problems([], _records([], [])) == ["전체 목록이 비었다"]


@pytest.fixture
def suite(tmp_path):
    """작은 스위트의 폴더와, 거기서 pytest를 새 프로세스로 돌리는 함수."""
    folder = tmp_path / "suite"
    folder.mkdir()
    (folder / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

    def run(*args: object, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "tests._shard", *map(str, args)],
            cwd=folder, env={**os.environ, "PYTHONPATH": str(_REPO_ROOT), **(env or {})},
            capture_output=True, text=True, timeout=120)

    return folder, run


def _check(run, listing: Path, *records: Path, args: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    listing.write_text(run("--collect-only", "--disable-warnings", *args).stdout, encoding="utf-8")
    return subprocess.run([sys.executable, "-m", "tests._shard", "check", str(listing), *map(str, records)],
                          cwd=_REPO_ROOT, capture_output=True, text=True, timeout=120)


def test_shards_run_the_whole_suite_once_and_a_dropped_file_fails_the_check(suite, tmp_path):
    """작은 스위트를 실제 pytest 두 조각으로 돌린다. 모든 조각이 같은 파일을 빼도 확인이 거부한다."""
    folder, run = suite
    for name in ("a", "b", "c"):
        (folder / f"test_{name}.py").write_text(
            "import warnings\n\nimport pytest\n\nwarnings.warn('수집 때의 경고::시험 이름이 아니다')\n\n"
            "@pytest.mark.parametrize('n', [1, 2])\ndef test_one(n):\n    pass\n\n"
            "def test_skipped():\n    pytest.skip('건너뛴 시험도 돈 것으로 센다')\n", encoding="utf-8")
    records = [tmp_path / "records" / "1.json", tmp_path / "records" / "2.json"]

    def run_shards_and_check(*args: str) -> subprocess.CompletedProcess:
        for shard, record in enumerate(records, 1):
            done = run("--shard", f"{shard}/2", f"--shard-record={record}", *args)
            assert done.returncode == 0, done.stdout + done.stderr
            assert json.loads(record.read_text(encoding="utf-8"))["ran"], "한 조각이 비었다"
        return _check(run, tmp_path / "suite.txt", *records)

    complete = run_shards_and_check()
    assert complete.returncode == 0, complete.stderr
    assert "전체 시험 9건을 모두 한 번씩" in complete.stdout

    refused = run_shards_and_check("--ignore=test_c.py")
    assert refused.returncode == 1
    assert "돌지 않은 시험 3건" in refused.stderr

    assert run("--shard", "3/2").returncode == pytest.ExitCode.USAGE_ERROR


def test_check_refuses_a_shard_that_stopped_early_with_exit_code_zero(suite, tmp_path):
    """모은 시험이 아니라 끝낸 시험을 견준다."""
    folder, run = suite
    (folder / "test_stop.py").write_text(
        "import pytest\n\ndef test_done():\n    pass\n\n"
        "def test_stops():\n    pytest.exit('멈춤', returncode=0)\n\ndef test_after():\n    pass\n", encoding="utf-8")
    record = tmp_path / "1.json"
    assert run("--shard", "1/1", f"--shard-record={record}").returncode == 0
    refused = _check(run, tmp_path / "suite.txt", record)
    assert refused.returncode == 1
    assert "돌지 않은 시험 2건" in refused.stderr


@pytest.mark.parametrize("args, imported, count", [
    ((), {"a", "b", "c", "d"}, 8),
    (("test_a.py", "test_b.py::test_one", "sub"), {"a", "b", "c", "d"}, 7),
    (("-k", "two"), {"a", "b", "c", "d"}, 4),
    (("sub",), {"c", "d"}, 4),
])
def test_shards_run_the_selected_tests_once_and_import_only_their_own_files(suite, tmp_path, args, imported, count):
    """폴더, 파일, 시험 이름과 ``-k``로 고른 실행도 정확히 한 번씩 돌고, 폴더에서 찾은 남의 파일은 import하지 않는다."""
    folder, run = suite
    (folder / "sub").mkdir()
    for path in ("test_a.py", "test_b.py", "sub/test_c.py", "sub/test_d.py"):
        (folder / path).write_text(
            "import os, pathlib\n\n"
            "if log := os.environ.get('IMPORT_LOG'):\n"
            "    with pathlib.Path(log).open('a') as out:\n        out.write(__name__[-1])\n\n"
            "def test_one():\n    pass\n\ndef test_two():\n    pass\n", encoding="utf-8")
    records, seen = [tmp_path / "1.json", tmp_path / "2.json"], []
    for shard, record in enumerate(records, 1):
        log = tmp_path / f"imported-{shard}"
        done = run("--shard", f"{shard}/2", f"--shard-record={record}", *args, env={"IMPORT_LOG": str(log)})
        assert done.returncode == 0, done.stdout + done.stderr
        seen.append(set(log.read_text(encoding="utf-8")))
    checked = _check(run, tmp_path / "suite.txt", *records, args=args)
    assert checked.returncode == 0, checked.stderr
    assert f"전체 시험 {count}건을 모두 한 번씩" in checked.stdout
    assert seen[0] | seen[1] == imported
    # 이름을 적은 파일은 pytest가 거르게 두지 않으므로 두 조각이 모두 읽는다.
    assert seen[0] & seen[1] == {arg[5] for arg in args if arg.startswith("test_")}
