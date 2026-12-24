"""서버 기록의 ``tool_call`` 줄을 도구마다 모아 시간을 보인다(#573).

``python scripts/tool_call_times.py <기록 파일> [--since 2026-01-01T09:00]``

파일을 읽기만 한다. ``--since``는 그 시각이나 그 뒤에 시작한 호출만 센다. 시간대가 없으면
이 장치의 시간대로 읽는다. ``largest``는 호출 하나에 평균으로 가장 오래 걸린 단계다. 다른
단계를 품는 단계(``query``는 ``query.vector`` 등을 품는다)는 뺀다. 줄의 뜻은
``docs/observability-rules.md``의 "도구 호출의 경계"에 있다.
"""
from __future__ import annotations

import argparse
import math
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

from opencrab.config import user_path

_PHASE = r"[^\s:,]+:[\d.]+x\d+"
_LINE = re.compile(
    r"tool_call id=\d+ at=(?P<at>\S+) tool=(?P<tool>\S+) seconds=(?P<seconds>[\d.]+) "
    rf"status=(?P<status>\S+) results=\S+ warnings=\d+ phases=(?P<phases>-|{_PHASE}(?:,{_PHASE})*)$"
)


@dataclass(frozen=True)
class Call:
    at: datetime
    tool: str
    seconds: float
    status: str
    phases: dict[str, float]


def read_calls(lines: Iterable[str]) -> Iterator[Call]:
    """``tool_call`` 줄만 읽는다. 끝이 잘린 줄과 다른 기록은 건너뛴다."""
    for line in lines:
        match = _LINE.search(line.rstrip("\r\n"))
        if match is None:
            continue
        phases = {}
        if match["phases"] != "-":
            for part in match["phases"].split(","):
                name, _, spent = part.rpartition(":")
                phases[name] = float(spent.partition("x")[0])
        yield Call(datetime.fromisoformat(match["at"]), match["tool"], float(match["seconds"]),
                   match["status"], phases)


def summary(calls: Iterable[Call]) -> list[str]:
    """도구마다 한 줄. 쓴 시간의 합이 큰 도구가 앞에 온다."""
    by_tool: dict[str, list[Call]] = defaultdict(list)
    for call in calls:
        by_tool[call.tool].append(call)
    rows = [f"{'tool':<32} {'calls':>6} {'median':>8} {'p95':>8}  largest"]
    for tool, own in sorted(by_tool.items(), key=lambda item: -sum(call.seconds for call in item[1])):
        seconds = sorted(call.seconds for call in own)
        spent: Counter[str] = Counter()
        for call in own:
            spent.update(call.phases)
        inner = {name: total for name, total in spent.items()
                 if not any(other.startswith(f"{name}.") for other in spent)}
        largest = max(inner, key=inner.__getitem__, default=None)
        states = Counter(call.status for call in own if call.status != "ok")
        rows.append(
            f"{tool:<32} {len(own):>6} {statistics.median(seconds):>8.3f} "
            f"{seconds[math.ceil(len(seconds) * 0.95) - 1]:>8.3f}  "
            + ("-" if largest is None else f"{largest} {inner[largest] / len(own):.3f}")
            + "".join(f"  {status}={count}" for status, count in sorted(states.items()))
        )
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="서버 기록의 tool_call 줄을 도구마다 모아 시간을 보인다.")
    parser.add_argument("log", type=user_path)
    parser.add_argument("--since", type=datetime.fromisoformat, help="이 시각이나 그 뒤에 시작한 호출만 센다")
    args = parser.parse_args(argv)
    since = args.since.astimezone(UTC) if args.since else None
    with args.log.open(encoding="utf-8", errors="replace") as lines:
        calls = [call for call in read_calls(lines) if since is None or call.at >= since]
    if not calls:
        print("tool_call 줄이 없다")
        return 1
    print("\n".join(summary(calls)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
