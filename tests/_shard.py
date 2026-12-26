"""시험을 여러 작업으로 나누고, 나눈 실행이 전체를 정확히 한 번 돌렸는지 확인한다(이슈 #971).

pytest 플러그인으로 쓴다. pytest가 폴더에서 찾은 파일 가운데 남의 몫은 import하기 전에 거른다(이슈 #1259)::

    python -m pytest -p tests._shard --shard 2/5 --shard-record=records/2.json tests/

나누는 단위는 시험 파일이다. ``durations.json``에 있는 파일은 그 시간으로 고르게 나누고, 없는 파일은 이름의
해시로 정한다. 어느 파일이든 이름만으로 조각이 정해지므로 새 파일도 반드시 한 조각에 든다. 오래된 시간표는
균형만 흐트러뜨린다. 시험 몇 개만 고른 실행은 조각이 고르지 않거나 빌 수 있다.

명령으로도 쓴다::

    python -m pytest --collect-only -q --disable-warnings -o addopts= tests/ > suite.txt
    python -m tests._shard check suite.txt records/*.json
    python -m tests._shard durations records/*.json

``check``는 조각과 따로 모은 전체 목록에 조각이 실제로 끝낸 시험을 견준다. ``durations``는 주어진
실행들의 시간(파일마다 가운데값)으로 ``durations.json``을 다시 쓴다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import zlib
from collections import Counter
from pathlib import Path
from statistics import median

import pytest

DURATIONS = Path(__file__).with_name("durations.json")
# 시간표에 적는 가장 짧은 시간(초)이다.
SHORT = 1.0
# 시간표에 없는 파일이 전체 시간에서 이 몫을 넘으면 시간표가 낡은 것으로 본다(이슈 #1259).
STALE = 0.1


def split(durations: dict[str, float], shards: int) -> list[list[str]]:
    """긴 파일부터 지금 가장 가벼운 조각에 넣는다. 같은 입력은 늘 같은 결과를 낸다."""
    groups: list[list[str]] = [[] for _ in range(shards)]
    loads = [0.0] * shards
    for file in sorted(durations, key=lambda name: (-durations[name], name)):
        lightest = loads.index(min(loads))
        groups[lightest].append(file)
        loads[lightest] += durations[file]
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


def stale(records: list[dict]) -> str | None:
    """시간표에 없는 파일의 몫이 커졌으면 알릴 문장을 만든다. 실패로 보지 않는다.

    묶음의 시간을 견주지 않는다. 실행기마다 속도가 두 배 가까이 달라 시간표가 맞아도 크게 벌어진다.
    """
    durations = json.loads(DURATIONS.read_text(encoding="utf-8"))
    seconds = [(file, spent) for record in records for file, spent in record["seconds"].items()]
    unlisted = sum(spent for file, spent in seconds if file not in durations)
    if unlisted <= STALE * sum(spent for _, spent in seconds):
        return None
    return (f"시간표에 없는 파일이 {unlisted:.0f}초를 썼다. 전체의 {STALE:.0%}를 넘으므로 tests/durations.json을 "
            "다시 쓴다(docs/gate-recipes.md 4절)")


class _Shard:
    def __init__(self, spec: str, record: str | None, root: Path) -> None:
        index, _, shards = spec.partition("/")
        self.shard, self.shards = int(index), int(shards)
        if not 1 <= self.shard <= self.shards:
            raise ValueError(spec)
        self.record = Path(record).resolve() if record else None
        self.root = root
        durations = json.loads(DURATIONS.read_text(encoding="utf-8"))
        self.timed = {file: shard for shard, group in enumerate(split(durations, self.shards), 1) for file in group}
        self.ran: list[str] = []
        self.seconds: Counter[str] = Counter()

    def owns(self, path: Path) -> bool:
        file = Path(os.path.relpath(path, self.root)).as_posix()
        return self.timed.get(file, zlib.crc32(os.fsencode(file)) % self.shards + 1) == self.shard

    def pytest_ignore_collect(self, collection_path) -> bool | None:
        """남의 파일은 import하지 않는다. 파일을 모두 import하는 데 드는 시간이 묶음마다 되풀이됐다."""
        return True if collection_path.is_file() and not self.owns(collection_path) else None

    def pytest_collection_modifyitems(self, config, items) -> None:
        """명령에 이름을 적은 파일은 위에서 거르지 못하므로(pytest가 묻지 않는다) 모은 뒤에 뺀다."""
        config.hook.pytest_deselected(items=[item for item in items if not self.owns(item.path)])
        items[:] = [item for item in items if self.owns(item.path)]

    def pytest_runtest_logreport(self, report) -> None:
        self.seconds[_file(report.nodeid)] += report.duration

    def pytest_runtest_logfinish(self, nodeid) -> None:
        self.ran.append(nodeid)

    def pytest_sessionfinish(self) -> None:
        if self.record is not None:
            self.record.parent.mkdir(parents=True, exist_ok=True)
            record = {"shard": self.shard, "shards": self.shards, "ran": self.ran, "seconds": self.seconds}
            self.record.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")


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
        config.pluginmanager.register(_Shard(spec, config.getoption("--shard-record"), config.rootpath), "opencrab-shard")
    except ValueError as exc:
        raise pytest.UsageError(f"--shard는 1/N부터 N/N까지다: {spec!r}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests._shard")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="조각들이 전체를 정확히 한 번 돌렸는지 확인한다")
    check.add_argument("suite", type=Path, help="pytest --collect-only -q --disable-warnings의 출력")
    check.add_argument("records", nargs="+", type=Path)
    durations = commands.add_parser("durations", help="실행들의 시간으로 durations.json을 다시 쓴다")
    durations.add_argument("records", nargs="+", type=Path)
    args = parser.parse_args(argv)
    records = [json.loads(path.read_text(encoding="utf-8")) for path in args.records]
    if args.command == "durations":
        seconds: dict[str, list[float]] = {}
        for record in records:
            for file, spent in record["seconds"].items():
                seconds.setdefault(file, []).append(spent)
        table = {file: round(median(spent), 1) for file, spent in sorted(seconds.items()) if median(spent) > SHORT}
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
    if message := stale(records):
        print(f"::warning title=시험의 시간표가 낡았다::{message}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
