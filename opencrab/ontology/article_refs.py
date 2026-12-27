"""The article and annex numbers (#664) and the model names (#1302) of a question that no result has.

The search gives the nearest results also when the asked article is not stored. The neighbour
"제99조" or "제99조의4" then looks like an answer to a question about "제99조의5". A number is
there or not, so this needs no model and no threshold. A doubtful case gives no line. The name of the
law before a number counts too, because each law has its own "제9조".
"""

from __future__ import annotations

import functools
import re
import unicodedata
from collections.abc import Collection, Iterable, Iterator
from typing import Any

# One or two results often leave out a number that the next results have.
MIN_WINDOW = 3

# A counter after a number: "별표 2개만", "제3조의 2가지 요건". "개정" and "개요" are other words.
_COUNTED = (
    r"(?P<counted>\s*가지|\s*개(?![가-힣])|\s*개(?=[를만씩의가는은와도로나당]|월|뿐|까지|밖|이(?![가-힣])|이상|이하|정도)"
    r"|건|종|장|쪽|번째|년)?"
)
# "제23조의1항" is paragraph 1 of 제23조, and "제1조의2호" is item 2.
_BRANCH = r"(?P<joint>\s*의\s*)(?P<branch>[0-9]{1,5})(?![0-9]|[항호]|목(?!적))"
# "이제 3조" and "세액공제 5조 원" are other words before a number. "제1조합" is a union.
_ARTICLE = re.compile(
    rf"(?P<named>제|(?<![가-힣])제\s+)?(?<![0-9])(?P<main>[0-9]{{1,5}})\s*조(?!합)(?:{_BRANCH}{_COUNTED})?"
)
# "별표 제3호" is annex 3, or item 3 of the only annex.
_ANNEX = re.compile(
    rf"별표\s*(?:(?P<item>제)\s*)?(?P<main>[0-9]{{1,5}})(?![0-9])호?(?:{_BRANCH})?{_COUNTED}"
)
# "①" stays a sign. NFKC makes a digit from it, and "제99조의5①" would become 제99조의51.
_WIDE_DIGITS = {0xFF10 + digit: str(digit) for digit in range(10)}

# The name of a law ends with one of these. The two-letter ones are listed, because most such words are not laws.
_LAW = re.compile(r"[가-힣]*(?:[가-힣]{2}(?:법|령)|[가-힣](?:규칙|규정|조례|세칙))|[민상형헌세]법")
# Common words with the same endings.
_NO_LAW = re.compile(r".*(?:방법|기법|수법|용법|문법|요법|불법|위법|입법|사법|법령|명령|연령|수령|발령|통령|점령)")
# "「산림보호법」" in the text of an article is mostly the law that the article refers to.
_LAW_WORD = re.compile(r"(?<![가-힣「])[가-힣]+?(?=제\s*[0-9]|[^가-힣」]|$)")
# The words just before a number, without the marks around a name.
_BEFORE = re.compile(r"[^\s「」『』〈〉《》()\[\]\"'“”‘’]+")
_LONGEST_NAMES = 80

# A name like "QX1400R". "50kg" and "24V" are quantities, so a letter comes first.
_MODEL = re.compile(r"_*[a-z][a-z_]*[0-9][a-z0-9_]*")

# ("조", "99", "5") for 제99조의5. The last one is "" without a branch number.
Number = tuple[str, str, str]


def _digits(written: str | None) -> str:
    return (written or "").lstrip("0") or ("0" if written else "")


def _numbers(text: str) -> Iterator[tuple[re.Match[str], str, list[Number]]]:
    """Each match with its kind and the numbers that it can mean."""
    text = unicodedata.normalize("NFC", text).translate(_WIDE_DIGITS)
    for kind, pattern in (("조", _ARTICLE), ("별표", _ANNEX)):
        for match in pattern.finditer(text):
            main, joint = _digits(match["main"]), match["joint"]
            numbers: list[Number] = [(kind, main, _digits(match["branch"]))]
            if joint and (joint != "의" or match["counted"]):  # "제3조의 2가지 요건" speaks of 제3조.
                numbers.append((kind, main, ""))
            yield match, kind, numbers


def _asked(question: str) -> Iterator[tuple[re.Match[str], str, list[Number]]]:
    """Each number of the question with its text there and what it can mean.

    "3조" alone can be money or a work shift. So an article needs "제", or a branch number
    without a space and without a counter ("99조의5").
    """
    for match, kind, numbers in _numbers(question):
        if kind == "별표":
            reads = not match["item"] and (match["joint"] is not None or not match["counted"])
        else:
            reads = match["named"] is not None or (match["joint"] == "의" and not match["counted"])
        if reads:
            written = match.group(0)[: match.start("counted") - match.start() if match["counted"] else None]
            yield match, re.sub(r"\s+", " ", written), numbers


def asked(question: str) -> dict[str, list[Number]]:
    """The numbers of the question, as written there, with what each can mean."""
    out: dict[str, list[Number]] = {}
    for _match, written, numbers in _asked(question):
        out.setdefault(written, numbers)
    return out


def _is_law(word: str) -> bool:
    return _LAW.fullmatch(word) is not None and _NO_LAW.fullmatch(word) is None


def _laws_before(text: str) -> list[str]:
    """The law names that end ``text``: ["온실관리법", "시행령"] for "점검 온실관리법 시행령 "."""
    names: list[str] = []
    for word in reversed(_BEFORE.findall(text[-_LONGEST_NAMES:])):
        name = word.removesuffix("의") if not names else word
        if not _is_law(name):
            break
        names.insert(0, name)
    return names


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


def missing(question: str, texts: Iterable[str], names: Iterable[str] = ()) -> list[str]:
    """The numbers of ``question`` and the ``names`` that no text has, as the question writes them.

    ``texts`` is read only as far as one is still missing, and not at all without any.
    """
    wanted = asked(question)
    left = list(names)
    texts = iter(texts)
    while (wanted or left) and (text := next(texts, None)) is not None:
        held = {number for _match, _kind, numbers in _numbers(text) for number in numbers} if wanted else set()
        wanted = {written: numbers for written, numbers in wanted.items() if held.isdisjoint(numbers)}
        left = [name for name in left if name.lower() not in text.lower()]
    return [*wanted, *left]


def of_other_laws(question: str, results: Iterable[Iterable[str]]) -> list[str]:
    """The numbers of ``question`` with a law name before them that only other laws have (#1302).

    ``results`` holds the texts of each result. A result has the article when it has the number and
    the name. A result with the number and no law name at all can be the article, so it counts too.
    When no result has the name, the question can have a short form of it, and only the number counts.
    """
    wanted: dict[str, tuple[list[str], list[Number]]] = {}
    for match, written, numbers in _asked(question):
        if names := _laws_before(match.string[:match.start()]):
            wanted.setdefault(f"{' '.join(names)} {written}", (names, numbers))
    named: set[str] = set()
    elsewhere: set[str] = set()
    if wanted:
        for texts in results:
            held: set[Number] = set()
            joined, tells_law = [], False
            for text in map(functools.partial(unicodedata.normalize, "NFC"), texts):
                held.update(number for _match, _kind, numbers in _numbers(text) for number in numbers)
                joined.append("".join(text.split()))
                tells_law = tells_law or any(map(_is_law, _LAW_WORD.findall(text)))
            for written, (names, numbers) in list(wanted.items()):
                has_name = all(any(name in text for text in joined) for name in names)
                if has_name:
                    named.add(written)
                if not held.isdisjoint(numbers):
                    elsewhere.add(written)
                    if has_name or not tells_law:
                        del wanted[written]
            if not wanted:
                break
    return [written for written in wanted if written in named & elsewhere]


def model_names(question: str, absent: Collection[str]) -> list[str]:
    """The names with a letter and then a digit among ``absent``, as the question writes them (#1302)."""
    found: dict[str, str] = {}
    for word in re.findall(r"[A-Za-z0-9_]+", question):
        found.setdefault(word.lower(), word)
    return [found[name] for name in found if name in absent and _MODEL.fullmatch(name)]
