"""The codes of a question that a text can write in another form (#1332).

A code is a name with letters and digits. "KT-4417", "KT 4417", "KT4417" and "kt_4417" are one code, but both word
indexes split a text at a hyphen and at a space, so the forms have no word in common. The indexes stay as they are.
A search looks for the other forms as phrases and then reads the text as if it had the form of the question.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterator
from functools import lru_cache
from typing import NamedTuple

# The first part before a space: "RTX 5090". Only letters, and a digit must come next.
BEFORE_SPACE = r"(?:[A-Za-z]{2,8}(?:-[A-Za-z]{1,4})? (?=[0-9]))?"
_CODE_RE = re.compile(rf"(?<!\w)(?<![A-Za-z0-9_][.-]){BEFORE_SPACE}[A-Za-z0-9]+(?:[-_.\u2010-\u2013][A-Za-z0-9]+)*(?![A-Za-z0-9_])")
_SPACED_RE = re.compile(r"[A-Za-z] [0-9]")
_PART_RE = re.compile(r"[a-z]+|[0-9]+")
_HYPHENS = r"-_\s\u2010-\u2013"
_OPEN, _CUT, _SPLIT = rf"[{_HYPHENS}]?", rf"[{_HYPHENS}]", r"[^A-Za-z0-9가-힣]{1,2}"
_MOST_FORMS = 32
_MOST_MIXED = 4  # With more parts a code has too many forms with hyphens and underscores.
_MOST_CODES = 16  # The first ones of a question. Each costs a pattern and many phrases.
_MOST_OPEN = 4  # With more places a code splits only where the question splits it.
# A short English word before a number is no part of a code ("from 110 to 730 volts"), only in capitals ("IS 300").
_WORDS = frozenset(
    "a i an the in on at to of by or and for from with than over under about into no not is are was as up per if so do be it its we he"
    " all any via".split())
_GAPS = {(False, True): _OPEN, (True,): _SPLIT, (False,): ""}
_LAST_WORD_RE = re.compile(r"\b\w+$")
_HANGUL_WORD_RE = re.compile(r"[가-힣]\w*")
# What makes the number before it a quantity or a time (#1437): "90 ℃", "3.5", "17:35". A standard also has a colon: "ISO 9001:2015".
_QUANTITY_RE = re.compile(r"[^\S\n]*[%‰℃℉°]|[.,][0-9]|(?:(?<=\s[0-9])|(?<=\s[0-9]{2})):[0-5][0-9](?![0-9])")
# "1000만 원" and "16 GB", with the Hangul after it. After a space few units are no word: "KT 4417 A", "RTX 4090 FPS", "CentOS 7 RPM" and
# "Windows 11 KB" name a model or a version. A number or a separator after the unit starts the next code: "ISO 9001 GB/T 19001".
_UNIT_AFTER_RE = re.compile(
    r"(?:만\s+(원|달러|유로|엔|위안)|[^\S\n]+([mgt]i?b|[kmg]?hz|kg)(?!/[tz](?![a-z])|[-\u2010-\u2013]\w|\s[0-9]))"
    r"([가-힣]*)(?!\w)", re.IGNORECASE)
_AMOUNT_TAIL_RE = re.compile(r"[은는이가을를의에](?!\w)|짜리|대|씩|이[하상]|미만|가량|정도")
_MONEY_RANGE_RE = re.compile(r"(?:USD|KRW|EUR|JPY|CNY)\s[0-9]+\s?[-~\u2010-\u2013]\s?[0-9]", re.IGNORECASE)


def code_particles(stem: str) -> tuple[str, ...]:
    """네 자리 이상인 코드의 끝에서만 수량과 겹치는 조사를 허용한다. 연도는 제외한다."""
    if len(stem) >= 4 and stem.isdecimal() and not re.fullmatch(r"(?:19|20)[0-9]{2}", stem):
        return ("과", "도", "만")
    return ()


def _can_end(stem: str, tail: str, spaced: bool) -> bool:
    """Whether the Hangul word ``tail`` after a code leaves it a code: a particle, "이다", "급" or "용", not a counter ("90도")."""
    from opencrab.ontology.text_cues import (  # That module imports this one.
        _NAME_ENDINGS,
        can_follow,
    )

    if can_follow(stem, tail) or tail in code_particles(stem) or tail.startswith(("급", "용")):
        return True
    return tail in _NAME_ENDINGS and not (spaced and tail in ("인", "면"))  # "100인" is 100 persons, "3면" three sides.


def _is_quantity(text: str, match: re.Match[str]) -> bool:
    """Whether what is around ``match``, a word and a number, makes the number an amount, a time or a measure (#1437)."""
    if _QUANTITY_RE.match(text, match.end()) or _MONEY_RANGE_RE.match(text, match.start()):
        return True
    unit = _UNIT_AFTER_RE.match(text, match.end())
    if unit is None:
        return False
    money, measure, tail = unit.groups()  # "KT 4417 GB형" is a model, and "KT 4417만 원인" the cause of one.
    return _AMOUNT_TAIL_RE.match(tail) is not None or _can_end(money or measure, tail, bool(money))


def _is_code(text: str, match: re.Match[str]) -> tuple[bool, bool]:
    """Whether ``match`` in a question or a text is a code, and whether the word after it leaves the code alone.

    A space joins a word and a number of any sentence, so there the words around tell: "a 730 page book",
    "the company's 47 stores", "CPU 90도" and "CPU 90%" have no code.
    """
    after = _HANGUL_WORD_RE.match(text, match.end())
    word, space, _rest = re.match(r"([A-Za-z]*)(\s?)(.*)", match[0], re.DOTALL).groups()  # type: ignore[union-attr]
    spaced = re.search(r"\s", match[0]) is not None
    stem = _LAST_WORD_RE.search(match[0])[0] if spaced else "a"  # type: ignore[index]  # After "KT-4417" also "도" is a particle.
    alone = after is None or _can_end(stem, after[0], spaced)
    if not spaced:
        return True, alone
    if not alone or _is_quantity(text, match):
        return False, False
    if word and space:
        if (word.lower() in _WORDS and not (len(word) > 1 and word.isupper())) or (
                re.fullmatch(r"[a-z]\s[0-9]+", match[0])):  # "k 1200 r" is a code.
            return False, False
        if re.search(r"\w['\u2019]$", text[max(0, match.start() - 2):match.start()]):
            return False, False
    return True, True


class Code(NamedTuple):
    """A code of a question. A form is the words that an index makes from it."""

    asked: str                           # as the question writes it
    name: str                            # in one word
    node_words: tuple[str, ...]          # ``asked`` in the node index, where "_" is a letter
    source_words: tuple[str, ...]        # ``asked`` in the source index
    node_forms: list[tuple[str, ...]]    # the other forms
    mixed_forms: list[tuple[str, ...]]   # the ones with both signs, only in the node index: "QX_7-R20" (#1438)
    source_forms: list[tuple[str, ...]]
    pattern: re.Pattern[str]             # any form in a text
    sure: bool                           # a split code that no common words look like (#1322)
    digits: tuple[str, ...]              # each number of it, which every form has
    is_loose: bool                       # with a space it looks like common words: "A100" and "a 100 percent"

    def found(self, text: str) -> Iterator[re.Match[str]]:
        """Each place of ``text`` that writes the code in any form."""
        return (match for match in self.pattern.finditer(text) if _is_code(text, match)[0])

    def said(self, text: str) -> set[str]:
        """The forms, in lower case, in which ``text`` names the code: "KT-4417" and "KT-4417은", not "KT-4417호"."""
        return {match[0].lower() for match in self.mentions(text)}

    def mentions(self, text: str) -> Iterator[re.Match[str]]:
        """글이 이름을 말하는 자리만 돌려준다. 같은 이름이 여러 번 나올 수 있다."""
        return (match for match in self.pattern.finditer(text) if all(_is_code(text, match)))

    def read(self, text: str) -> str:
        """``text`` with the form of the question in the place of each form."""
        if not all(number in text for number in self.digits):  # Much faster than the pattern.
            return text
        return self.pattern.sub(lambda match: self.asked if _is_code(text, match)[0] else match[0], text)


def _forms(parts: list[str], ways: list[tuple[bool, ...]]) -> set[tuple[str, ...]]:
    """Every way to join ``parts``. ``ways`` tells for each place whether it can be a split, a join (false), or both."""
    found = set()
    for splits in itertools.product(*ways):
        words = parts[:1]
        for part, split in zip(parts[1:], splits):
            words = [*words, part] if split else [*words[:-1], words[-1] + part]
        found.add(tuple(words))
    return found


def _is_name(asked: str) -> bool:
    """Whether ``asked`` has the letters and digits of a code. A number with letters after it is a measure ("220V")."""
    parts = _PART_RE.findall(asked.lower())
    return 3 <= sum(map(len, parts)) <= 24 and len(parts) <= 6 and not re.fullmatch("[0-9]+[a-z]*|[a-z]+", "".join(parts))


def _code(asked: str) -> Code:
    text = asked.lower()
    found = list(_PART_RE.finditer(text))
    parts = [match[0] for match in found]
    name = "".join(parts)
    gaps = [text[one.end():two.start()] for one, two in itertools.pairwise(found)]
    is_open = ["." not in gap and not (one.isdigit() and two.isdigit()) for gap, one, two in zip(gaps, parts, parts[1:])]
    many = sum(is_open) > _MOST_OPEN
    ways = [(True,) if not each else (False,) if many and not gap else (False, True) for each, gap in zip(is_open, gaps)]
    forms = _forms(parts, ways)
    # Letters can have one more place with one or two of them behind it: "YZXR1" and "YZX-R1".
    inner = [(i, at) for i, part in enumerate(parts) if part.isalpha() and 3 <= len(part) <= 5 for at in range(max(2, len(part) - 2), len(part))]
    if len(forms) * (1 + len(inner)) > _MOST_FORMS:
        inner = []
    for i, at in inner:
        forms |= _forms([*parts[:i], parts[i][:at], parts[i][at:], *parts[i + 1:]], [*ways[:i], (False, True), *ways[i:]])
    pattern = ""
    for i, part in enumerate(parts):
        cut = [part[:at] + _CUT + part[at:] for j, at in inner if j == i]
        pattern += ("" if i == 0 else _GAPS[ways[i - 1]]) + f"(?:{'|'.join([part, *cut])})"
    node_words, source_words = tuple(re.findall(r"\w+", text)), tuple(re.findall(r"[a-z0-9]+", text))
    capitals = re.match("[A-Z]{2}", asked) and re.match("[A-Za-z]*", asked)[0].isupper()  # type: ignore[index]
    sure = (len(node_words) > 1 and "." not in asked and (" " not in asked or bool(capitals))
            and not re.search(r"(?<![0-9])(?:19|20)[0-9]{2}$| [0-9]$", asked))  # "ABS 2007" has a year, "PC 2" a count.
    node_forms = {*forms, *(("_".join(form),) for form in forms), node_words}
    mixed = set()
    if len(parts) <= _MOST_MIXED:  # "_" joins two words of the node index.
        signs = itertools.product(*((" ", "_") if way == (True,) else ("", " ", "_") for way in ways))
        mixed = {tuple("".join(map(str.__add__, parts, (*each, ""))).split()) for each in signs} - node_forms
    return Code(asked, name, node_words, source_words, sorted(node_forms - {node_words}), sorted(mixed), sorted(forms - {source_words}),
                re.compile(rf"(?<!\w){pattern}(?![A-Za-z0-9_])", re.IGNORECASE), sure,
                tuple(part for part in parts if part.isdigit()), len(parts) == 2 and (len(parts[0]) == 1 or parts[0] in _WORDS))


def _places(question: str) -> Iterator[tuple[str, bool]]:
    """Each code of ``question`` as written, and whether the word after it leaves it alone."""
    from opencrab.ontology.text_cues import is_measure  # That module imports this one.

    at = 0
    while (match := _CODE_RE.search(question, at)) is not None:
        at = match.end()
        is_code, alone = _is_code(question, match)
        if " " in match[0] and not (is_code and not is_measure(match[0].rpartition(" ")[2])):
            at = match.start() + match[0].index(" ") + 1  # "the 3M1234": the number can start a code of its own.
        elif _is_name(match[0]):
            yield match[0], alone


def _single_forms(question: str, limit: int | None = None) -> Iterator[tuple[str, bool]]:
    """두 꼴이 함께 나온 이름은 제외한다. 상한 뒤에 나온 다른 꼴도 확인하되 패턴은 만들지 않는다."""
    first: dict[str, str] = {}
    multiple: set[str] = set()
    places = []
    for index, (asked, alone) in enumerate(_places(question)):
        spelling = asked.lower()
        key = "".join(_PART_RE.findall(spelling))
        if key in first and first[key] != spelling:
            multiple.add(key)
        if limit is None or (index < limit and key not in first):
            first[key] = spelling
            places.append((key, asked, alone))
    return ((asked, alone) for key, asked, alone in places if key not in multiple)


@lru_cache(maxsize=256)
def codes(question: str) -> tuple[Code, ...]:
    """The codes of a QUESTION. A code that the question writes in two forms is left out: it finds both."""
    return tuple(_code(asked) if alone else _code(asked)._replace(sure=False)
                 for asked, alone in _single_forms(question, _MOST_CODES))


@lru_cache(maxsize=256)
def named_codes(question: str) -> tuple[Code, ...] | None:
    """The codes that a QUESTION names, or None for too many. ``codes`` leaves out one in two forms (#1373)."""
    found = [asked for asked, _alone in itertools.islice(_places(question), _MOST_CODES + 1)]
    return None if len(found) > _MOST_CODES else tuple(map(_code, found))


@lru_cache(maxsize=256)
def spaced_codes(question: str) -> frozenset[str]:
    """The codes that ``question`` writes with a space, as written."""
    if not _SPACED_RE.search(question):
        return frozenset()
    return frozenset(asked for asked, _alone in _single_forms(question) if " " in asked)


def as_asked(question: str, text: str) -> str:
    """``text`` with each code of ``question`` in the form that the question has."""
    for code in codes(question):
        text = code.read(text)
    return text


def split_names(question: str) -> set[str]:
    """The sure codes of ``question`` that are more than one word, each in one word: "kt4417" for "KT-4417"."""
    return {code.name for code in codes(question) if code.sure}
