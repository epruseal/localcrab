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
def test_every_file_belongs_to_exactly_one_shard(shards):
    """시간표에 없는 새 파일도 한 조각에 들고, 새 파일들이 한 조각에 몰리지 않는다."""
    plugins = [_shard._Shard(f"{shard}/{shards}", None, _REPO_ROOT) for shard in range(1, shards + 1)]
    timed = json.loads(_shard.DURATIONS.read_text(encoding="utf-8"))
    new = [f"tests/새 폴더/test_new_{i}.py" for i in range(100)]
    for file in [*timed, *new]:
        assert sum(plugin.owns(_REPO_ROOT / file) for plugin in plugins) == 1, file
    for plugin in plugins:
        assert any(plugin.owns(_REPO_ROOT / file) for file in new)
    # 시간표에 있는 파일은 시간으로 고르게 나눈 조각에 든다.
    for plugin, group in zip(plugins, _shard.split(timed, shards), strict=True):
        assert all(plugin.owns(_REPO_ROOT / file) for file in group)


def test_split_balances_by_duration():
    durations = {"d": 10.0, "a": 60.0, "b": 30.0, "c": 20.0}
    assert _shard.split(durations, 2) == [["a"], ["b", "c", "d"]]
    # 시간이 같으면 이름 순이다. 조각마다 다른 프로세스에서 나누므로 순서가 프로세스에 기대면 안 된다.
    assert _shard.split(dict.fromkeys("hgfedcba", 1.0), 2) == [list("aceg"), list("bdfh")]


def test_check_accepts_a_complete_run_and_names_each_gap():
    suite = ["a::1", "a::2", "b::1"]
    assert _shard.problems(suite, _records(["a::1", "a::2"], ["b::1"])) == []
    assert _shard.problems(suite, _records(["a::1", "a::2"], [])) == ["돌지 않은 시험 1건: ['b::1']"]
    twice = _shard.problems(suite, _records(["a::1", "a::2"], ["a::1", "b::1"]))
    assert twice == ["두 번 이상 돌거나 전체 목록에 없는 시험 1건: ['a::1']"]
    assert "하나씩이 아니다" in _shard.problems(["a::1"], _records(["a::1"], [])[:1])[0]
    assert _shard.problems([], _records([], [])) == ["전체 목록이 비었다"]


def test_a_stale_table_is_reported_but_does_not_fail(tmp_path, monkeypatch, capsys):
    """#1259: 시간표에 없는 새 파일이 쌓이면 CI가 경고로 알린다."""
    monkeypatch.setattr(_shard, "DURATIONS", tmp_path / "durations.json")
    _shard.DURATIONS.write_text('{"a": 1.0, "b": 1.0}', encoding="utf-8")
    listing = tmp_path / "suite.txt"
    listing.write_text("a::1\nb::1\nnew::1\n", encoding="utf-8")

    def check(a: float, b: float, new: float) -> str:
        records = _records(["a::1"], ["b::1", "new::1"])
        records[0]["seconds"], records[1]["seconds"] = {"a": a}, {"b": b, "new": new}
        paths = [tmp_path / "1.json", tmp_path / "2.json"]
        for path, record in zip(paths, records, strict=True):
            path.write_text(json.dumps(record), encoding="utf-8")
        assert _shard.main(["check", str(listing), *map(str, paths)]) == 0
        return capsys.readouterr().out

    assert "::warning" not in check(80, 10, 10)
    assert "\n::warning title=시험의 시간표가 낡았다::시간표에 없는 파일이 11초를 썼다. 전체의 10%를" in check(80, 9, 11)


def test_durations_takes_the_median_of_the_runs(tmp_path, monkeypatch):
    """실행기마다 속도가 달라 실행 하나의 시간만 쓰면 균형이 틀어진다."""
    monkeypatch.setattr(_shard, "DURATIONS", tmp_path / "durations.json")
    paths = []
    for run, seconds in enumerate([{"b": 10.0, "a": 0.5}, {"b": 30.0, "a": 0.6}, {"b": 12.04, "new": 3.0}]):
        paths.append(tmp_path / f"{run}.json")
        paths[-1].write_text(json.dumps({"shard": 1, "shards": 1, "ran": [], "seconds": seconds}), encoding="utf-8")
    assert _shard.main(["durations", *map(str, paths)]) == 0
    assert json.loads(_shard.DURATIONS.read_text(encoding="utf-8")) == {"b": 12.0, "new": 3.0}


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

    refused = run_shards_and_check("--ignore=test_b.py")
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
    ((), "abcde", 10),
    (("test_a.py", "test_b.py::test_one", "sub"), "abcd", 7),
    (("-k", "two"), "abcde", 5),
    (("sub", "linked"), "cde", 6),
])
def test_shards_run_the_selected_tests_once_and_import_only_their_own_files(suite, tmp_path, args, imported, count):
    """폴더, 링크한 폴더, 파일, 시험 이름과 ``-k``로 고른 실행도 정확히 한 번씩 돌고, 폴더에서 찾은 남의 파일은
    import하지 않는다."""
    folder, run = suite
    (folder / "sub").mkdir()
    (tmp_path / "outside").mkdir()
    (folder / "linked").symlink_to(tmp_path / "outside", target_is_directory=True)
    for path in ("test_a.py", "test_b.py", "sub/test_c.py", "sub/test_d.py", "linked/test_e.py"):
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
        seen.append(log.read_text(encoding="utf-8"))
    checked = _check(run, tmp_path / "suite.txt", *records, args=args)
    assert checked.returncode == 0, checked.stderr
    assert f"전체 시험 {count}건을 모두 한 번씩" in checked.stdout
    # 이름을 적은 파일은 pytest가 거를지 묻지 않으므로 두 조각이 모두 읽는다.
    named = [arg[5] for arg in args if arg.startswith("test_")]
    assert sorted(seen[0] + seen[1]) == sorted([*imported, *named])
