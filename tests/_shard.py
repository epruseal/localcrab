"""시험을 여러 작업으로 나누고, 나눈 실행이 전체를 정확히 한 번 돌렸는지 확인한다(이슈 #971).

pytest 플러그인으로 쓴다. 조각마다 파일 목록을 먼저 나누고 자기 몫의 파일만 읽는다(이슈 #1259)::

    python -m pytest -p tests._shard --shard 2/5 --shard-record=records/2.json tests/

나누는 단위는 시험 파일이다. ``durations.json``의 시간으로 고르게 나눈다. 거기 없는 파일은 짧은 파일로
보고 나누므로 새 파일도 반드시 한 조각에 든다. 오래된 시간표는 균형만 흐트러뜨린다. ``-k``와 ``--ignore``는
나눈 뒤에 듣는다. 그런 실행도 고른 시험을 한 번씩 돌리지만 조각이 고르지 않거나 빌 수 있다.

명령으로도 쓴다::

    python -m pytest --collect-only -q --disable-warnings -o addopts= tests/ > suite.txt
    python -m tests._shard check suite.txt records/*.json
    python -m tests._shard durations records/*.json

``check``는 조각과 따로 모은 전체 목록에 조각이 실제로 끝낸 시험을 견준다. ``durations``는 이번 실행의
시간으로 ``durations.json``을 다시 쓴다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from fnmatch import fnmatch
from pathlib import Path

import pytest

DURATIONS = Path(__file__).with_name("durations.json")
# 시간표에 적는 가장 짧은 시간(초)이다. 시간표에 없는 파일은 이만큼 걸린다고 본다.
SHORT = 1.0


def split(files: list[str], durations: dict[str, float], shards: int) -> list[list[str]]:
    """긴 파일부터 지금 가장 가벼운 조각에 넣는다. 같은 입력은 늘 같은 결과를 낸다."""
    groups: list[list[str]] = [[] for _ in range(shards)]
    loads = [0.0] * shards
    for file in sorted(set(files), key=lambda name: (-durations.get(name, SHORT), name)):
        lightest = loads.index(min(loads))
        groups[lightest].append(file)
        loads[lightest] += durations.get(file, SHORT)
    return groups


def problems(suite: list[str], records: list[dict]) -> list[str]:
    """조각들이 ``suite``의 시험을 빠짐없이 정확히 한 번 돌리지 않은 까닭을 모은다."""
    found = []
    parts = sorted((record["shard"], record["shards"]) for record in records)
    if parts != [(i, len(parts)) for i in range(1, len(parts) + 1)]:
        found.append(f"조각의 기록이 1부터 끝까지 하나씩이 아니다: {parts}")
    if not suite:
        found.append("전체 목록이 비었다")
    expected = Counter(suite)
    ran = Counter(test for record in records for test in record["ran"])
    for label, tests in (("돌지 않은 시험", expected - ran), ("두 번 이상 돌거나 전체 목록에 없는 시험", ran - expected)):
        if tests:
            found.append(f"{label} {tests.total()}건: {sorted(tests)[:20]}")
    return found


class _Shard:
    def __init__(self, spec: str, record: str | None) -> None:
        index, _, shards = spec.partition("/")
        self.shard, self.shards = int(index), int(shards)
        if not 1 <= self.shard <= self.shards:
            raise ValueError(spec)
        self.record = Path(record).resolve() if record else None
        self.mine: set[Path] = set()
        self.ran: list[str] = []
        self.seconds: Counter[str] = Counter()

    def pytest_sessionstart(self, session) -> None:
        files = {os.path.relpath(path, session.config.rootpath): path for path in _test_files(session.config)}
        durations = json.loads(DURATIONS.read_text(encoding="utf-8"))
        self.mine = {files[name] for name in split(list(files), durations, self.shards)[self.shard - 1]}

    def pytest_ignore_collect(self, collection_path) -> bool | None:
        """남의 파일은 import하지 않는다. 파일을 모두 import하는 데 드는 시간이 묶음마다 되풀이됐다."""
        return True if collection_path.is_file() and collection_path not in self.mine else None

    def pytest_collection_modifyitems(self, config, items) -> None:
        """명령에 이름을 적은 파일은 위에서 거르지 못하므로(pytest가 묻지 않는다) 모은 뒤에 뺀다."""
        config.hook.pytest_deselected(items=[item for item in items if item.path not in self.mine])
        items[:] = [item for item in items if item.path in self.mine]

    def pytest_runtest_logreport(self, report) -> None:
        self.seconds[_file(report.nodeid)] += report.duration

    def pytest_runtest_logfinish(self, nodeid) -> None:
        self.ran.append(nodeid)

    def pytest_sessionfinish(self) -> None:
        if self.record is not None:
            self.record.parent.mkdir(parents=True, exist_ok=True)
            record = {"shard": self.shard, "shards": self.shards, "ran": self.ran, "seconds": self.seconds}
            self.record.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")


def _test_files(config) -> set[Path]:
    """pytest가 이 명령에서 볼 시험 파일. 모든 조각이 같은 명령에서 같은 목록을 얻어야 한다."""
    patterns = config.getini("python_files")
    found = set()
    for arg in config.args:
        path = Path(os.path.abspath(config.invocation_params.dir / arg.split("::", 1)[0]))
        if path.is_dir():
            found.update(file for file in path.rglob("*.py") if any(fnmatch(file.name, p) for p in patterns))
        else:
            found.add(path)
    return found


def _file(nodeid: str) -> str:
    return nodeid.split("::", 1)[0]


def pytest_addoption(parser) -> None:
    group = parser.getgroup("shard", "시험을 여러 작업으로 나누기")
    group.addoption("--shard", metavar="K/N", help="N조각 가운데 K번째만 돌린다(1부터 센다)")
    group.addoption("--shard-record", metavar="FILE", help="끝낸 시험과 파일별 시간을 이 파일에 적는다")


def pytest_configure(config) -> None:
    spec = config.getoption("--shard")
    if spec is None:
        return
    try:
        config.pluginmanager.register(_Shard(spec, config.getoption("--shard-record")), "opencrab-shard")
    except ValueError as exc:
        raise pytest.UsageError(f"--shard는 1/N부터 N/N까지다: {spec!r}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests._shard")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="조각들이 전체를 정확히 한 번 돌렸는지 확인한다")
    check.add_argument("suite", type=Path, help="pytest --collect-only -q --disable-warnings의 출력")
    check.add_argument("records", nargs="+", type=Path)
    durations = commands.add_parser("durations", help="이 실행의 시간으로 durations.json을 다시 쓴다")
    durations.add_argument("records", nargs="+", type=Path)
    args = parser.parse_args(argv)
    records = [json.loads(path.read_text(encoding="utf-8")) for path in args.records]
    if args.command == "durations":
        seconds = {file: spent for record in records for file, spent in record["seconds"].items()}
        table = {file: round(spent, 1) for file, spent in sorted(seconds.items()) if spent > SHORT}
        DURATIONS.write_text(json.dumps(table, indent=1) + "\n", encoding="utf-8")
        return 0
    suite = [line for line in args.suite.read_text(encoding="utf-8").splitlines() if "::" in line]
    if found := problems(suite, records):
        print("\n".join(found), file=sys.stderr)
        return 1
    for record in sorted(records, key=lambda r: r["shard"]):
        print(f"조각 {record['shard']}/{record['shards']}: 시험 {len(record['ran'])}건, "
              f"{sum(record['seconds'].values()):.0f}초")
    print(f"전체 시험 {len(suite)}건을 모두 한 번씩 돌렸다")
    return 0


if __name__ == "__main__":
    sys.exit(main())
