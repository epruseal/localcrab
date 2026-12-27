"""The codes of a question that a text can write in another form (#1332).

A code is a name with letters and digits. "KT-4417", "KT 4417", "KT4417" and "kt_4417" are one code, but both word
indexes split a text at a hyphen and at a space, so the forms have no word in common. The indexes stay as they are.
A search looks for the other forms as phrases and then reads the text as if it had the form of the question.
"""

from __future__ import annotations

import itertools
import re
from functools import lru_cache
from typing import NamedTuple

# A split code is a sure name too (``Code.sure``).
SPLIT_IS_SURE = True

# The first part before a space: "RTX 5090". Only letters, and a digit must come next.
BEFORE_SPACE = r"(?:[A-Za-z]{2,8}(?:-[A-Za-z]{1,4})? (?=[0-9]))?"
_CODE_RE = re.compile(rf"(?<!\w)(?<![A-Za-z0-9_][.-]){BEFORE_SPACE}[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*(?![A-Za-z0-9_])")
_PART_RE = re.compile(r"[a-z]+|[0-9]+")
_HYPHENS = r"-_\s\u2010-\u2013"
_OPEN, _CUT, _SPLIT = rf"[{_HYPHENS}]?", rf"[{_HYPHENS}]", r"[^A-Za-z0-9가-힣]{1,2}"
_MOST_FORMS = 64


class Code(NamedTuple):
    """A code of a question. A form is the words that an index makes from it."""

    asked: str                           # as the question writes it
    name: str                            # in one word
    node_words: tuple[str, ...]          # ``asked`` in the node index, where "_" is a letter
    source_words: tuple[str, ...]        # ``asked`` in the source index
    node_forms: list[tuple[str, ...]]    # the other forms
    source_forms: list[tuple[str, ...]]
    pattern: re.Pattern[str]             # any form in a text
    sure: bool                           # a split code that no common words look like (#1322)

    def read(self, text: str) -> str:
        """``text`` with the form of the question in the place of each form."""
        return self.pattern.sub(lambda _match: self.asked, text)


def _forms(parts: list[str], is_open: list[bool]) -> set[tuple[str, ...]]:
    """Every way to join ``parts`` at the open places. A place that is not open is always a split."""
    found = set()
    for splits in itertools.product(*((False, True) if each else (True,) for each in is_open)):
        words = parts[:1]
        for part, split in zip(parts[1:], splits):
            words = [*words, part] if split else [*words[:-1], words[-1] + part]
        found.add(tuple(words))
    return found


def _code(asked: str) -> Code | None:
    text = asked.lower()
    found = list(_PART_RE.finditer(text))
    parts = [match[0] for match in found]
    name = "".join(parts)
    # A number with letters after it is a measure ("220V").
    if not (3 <= len(name) <= 24 and len(parts) <= 6 and re.search("[a-z]", name)) or re.fullmatch("[0-9]+[a-z]*|[a-z]+", name):
        return None
    gaps = [text[one.end():two.start()] for one, two in itertools.pairwise(found)]
    is_open = ["." not in gap and not (one.isdigit() and two.isdigit()) for gap, one, two in zip(gaps, parts, parts[1:])]
    forms = _forms(parts, is_open)
    # Letters can have one more place with one or two of them behind it: "YZXR1" and "YZX-R1".
    inner = [(i, at) for i, part in enumerate(parts) if part.isalpha() and 3 <= len(part) <= 5 for at in range(max(2, len(part) - 2), len(part))]
    if len(forms) * (1 + len(inner)) > _MOST_FORMS:
        inner = []
    for i, at in inner:
        forms |= _forms([*parts[:i], parts[i][:at], parts[i][at:], *parts[i + 1:]], [*is_open[:i], True, *is_open[i:]])
    pattern = ""
    for i, part in enumerate(parts):
        cut = [part[:at] + _CUT + part[at:] for j, at in inner if j == i]
        pattern += ("" if i == 0 else _OPEN if is_open[i - 1] else _SPLIT) + f"(?:{'|'.join([part, *cut])})"
    node_words, source_words = tuple(re.findall(r"\w+", text)), tuple(re.findall(r"[a-z0-9]+", text))
    capitals = re.match("[A-Z]{2}", asked) and re.match("[A-Za-z]*", asked)[0].isupper()  # type: ignore[index]
    sure = (SPLIT_IS_SURE and len(node_words) > 1 and "." not in asked and (" " not in asked or bool(capitals))
            and not re.search(r"(?<![0-9])(?:19|20)[0-9]{2}$", asked))  # "ABS 2007" has a year.
    return Code(asked, name, node_words, source_words,
                sorted((forms | {("_".join(form),) for form in forms}) - {node_words}), sorted(forms - {source_words}),
                re.compile(rf"(?<!\w){pattern}(?![A-Za-z0-9_])", re.IGNORECASE), sure)


@lru_cache(maxsize=256)
def codes(question: str) -> tuple[Code, ...]:
    """The codes of a QUESTION. A code that the question writes in two forms is left out: it finds both."""
    found: dict[str, dict[str, Code]] = {}
    for match in _CODE_RE.finditer(question):
        if (code := _code(match[0])) is not None:
            found.setdefault(code.name, {}).setdefault(code.asked.lower(), code)
    return tuple(code for same in found.values() if len(same) == 1 for code in same.values())


def as_asked(question: str, text: str) -> str:
    """``text`` with each code of ``question`` in the form that the question has."""
    for code in codes(question):
        text = code.read(text)
    return text


def split_names(question: str) -> set[str]:
    """The sure codes of ``question`` that are more than one word, each in one word: "kt4417" for "KT-4417"."""
    return {code.name for code in codes(question) if code.sure}
