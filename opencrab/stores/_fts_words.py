"""Which words an FTS5 index has (#1332)."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any

_HANGUL_END_RE = re.compile("[가-힣]+$")


def known_words(execute: Callable[[str, Any], Iterable[Any]], vocabulary: str, words: Iterable[str]) -> set[str]:
    """The ones of ``words`` that ``vocabulary`` (an ``fts5vocab`` table) has.

    A code has many forms that differ only in the Hangul at the end ("kt4417은", "kt4417이다"), and few texts have
    one. So one read of the words between "kt4417가" and "kt4417힣" costs less than a search for each form. A plain
    number has more of such words ("30분"), so its forms are searched one by one.
    """
    ends = defaultdict(set)
    for word in words:
        ends[_HANGUL_END_RE.sub("", word)].add(word)
    known, single = set(), []
    for stem, forms in ends.items():
        single += forms & {stem}
        if longer := forms - {stem}:
            if re.search("[a-z]", stem):
                known |= longer.intersection(term for term, in execute(
                    f"SELECT DISTINCT term FROM {vocabulary} WHERE term >= ? AND term < ?", (stem + "가", stem + "\ud7a4")))
            else:
                single += longer
    known.update(word for word, in execute(
        f"SELECT value FROM json_each(?) WHERE EXISTS (SELECT 1 FROM {vocabulary} WHERE term = value)", (json.dumps(sorted(single)),)))
    return known
