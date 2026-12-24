"""The article and annex numbers of a question that no result has (#664).

The search gives the nearest results also when the asked article is not stored. The neighbour
"제99조" or "제99조의4" then looks like an answer to a question about "제99조의5". A number is
there or not, so this needs no model and no threshold. A doubtful case gives no line.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator
from typing import Any

# One or two results often leave out a number that the next results have.
MIN_WINDOW = 3

# A counter after a number: "별표 2개", "제3조의 2가지 요건". "개정" and "개요" are other words.
_COUNTED = r"(?P<counted>\s*가지|개(?![가-힣])|개(?=[의를가는은와도로]))?"
_ARTICLE = re.compile(
    rf"(?P<named>제\s*)?(?<![0-9])(?P<main>[0-9]+)\s*조(?:(?P<joint>\s*의\s*)(?P<branch>[0-9]+){_COUNTED})?"
)
_ANNEX = re.compile(rf"별표\s*(?P<main>[0-9]+)(?:(?P<joint>\s*의\s*)(?P<branch>[0-9]+))?{_COUNTED}")

# ("조", "99", "5") for 제99조의5. The last one is "" without a branch number.
Number = tuple[str, str, str]


def _digits(written: str | None) -> str:
    return (written or "").lstrip("0") or ("0" if written else "")


def _numbers(text: str) -> Iterator[tuple[re.Match[str], str, list[Number]]]:
    """Each match with its kind and the numbers that it can mean."""
    text = unicodedata.normalize("NFKC", text)
    for kind, pattern in (("조", _ARTICLE), ("별표", _ANNEX)):
        for match in pattern.finditer(text):
            main, joint = _digits(match["main"]), match["joint"]
            numbers: list[Number] = [(kind, main, _digits(match["branch"]))]
            if joint and (joint != "의" or match["counted"]):  # "제3조의 2가지 요건" speaks of 제3조.
                numbers.append((kind, main, ""))
            yield match, kind, numbers


def asked(question: str) -> dict[str, list[Number]]:
    """The numbers of the question, as written there, with what each can mean.

    "3조" alone can be money or a work shift. So an article needs "제", or a branch number
    without a space and without a counter ("99조의5").
    """
    out: dict[str, list[Number]] = {}
    for match, kind, numbers in _numbers(question):
        if kind == "별표":
            reads = match["joint"] is not None or not match["counted"]
        else:
            reads = match["named"] is not None or (match["joint"] == "의" and not match["counted"])
        if reads:
            written = match.group(0)[: match.start("counted") - match.start() if match["counted"] else None]
            out.setdefault(re.sub(r"\s+", " ", written), numbers)
    return out


def strings(value: Any) -> Iterator[str]:
    """Each string inside ``value``, the keys of a mapping included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, each in value.items():
            yield from strings(key)
            yield from strings(each)
    elif isinstance(value, (list, tuple)):
        for each in value:
            yield from strings(each)


def missing(question: str, texts: Iterable[str]) -> list[str]:
    """The numbers of ``question`` that no text has, as the question writes them.

    ``texts`` is read only as far as a number is still missing, and not at all without a number.
    """
    wanted = asked(question)
    texts = iter(texts)
    while wanted and (text := next(texts, None)) is not None:
        held = {number for _match, _kind, numbers in _numbers(text) for number in numbers}
        wanted = {written: numbers for written, numbers in wanted.items() if held.isdisjoint(numbers)}
    return list(wanted)
