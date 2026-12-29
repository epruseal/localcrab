"""The article and annex numbers (#664) and the model names (#1302) of a question that no result has.

The search gives the nearest results also when the asked article is not stored. The neighbour
"제99조" or "제99조의4" then looks like an answer to a question about "제99조의5". A number is
there or not, so this needs no model and no threshold. A doubtful case gives no line. The name of the
law before a number counts too, because each law has its own "제9조".
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Any

# One or two results often leave out a number that the next results have.
MIN_WINDOW = 3

# A counter after a number: "별표 2개만", "제3조의 2가지 요건". "개정" and "개요" are other words.
_COUNT = (
    r"(?P<counted>\s*가지|\s*개(?![가-힣])|\s*개(?=[를만씩의가는은와도로나당]|월|뿐|까지|밖|이(?![가-힣])|이상|이하|정도)"
    r"|건|종|장|쪽|번째|년)"
)
_COUNTED = f"{_COUNT}?"
# "제23조의1항" is paragraph 1 of 제23조, and "제1조의2호" is item 2.
_BRANCH = r"(?P<joint>\s*의\s*)(?P<branch>[0-9]{1,5})(?![0-9]|[항호]|목(?!적))"
# "이제 3조" and "세액공제 5조 원" are other words before a number. "제1조합" is a union, and "세액공제3조원" is money.
# "제3조 조장" and "제3조 2교대" speak of a group of workers, and "제3조직" of an organization.
_WORKERS = r"[ \t]*조장(?![행하한할된되])|\s*[0-9]+\s*교대"
_ARTICLE = re.compile(
    r"(?P<named>제|(?<![가-힣])제\s+)?(?<![0-9])(?P<main>[0-9]{1,5})\s*조"
    rf"(?!합|원|직(?![무접권])|{_WORKERS}|\s*[0-9][0-9,.]*\s*(?:[십백천만]+\s*)?억)(?:{_BRANCH}{_COUNTED})?"
)
# "별표 제3호" is annex 3, or item 3 of the only annex.
_ANNEX = re.compile(
    rf"별표\s*(?:(?P<item>제)\s*)?(?P<main>[0-9]{{1,5}})(?![0-9])호?(?:{_BRANCH})?{_COUNTED}"
)
# "①" stays a sign. NFKC makes a digit from it, and "제99조의5①" would become 제99조의51.
# A copied text can have characters without a width in a name or a number, and they go away.
_WIDE_DIGITS = {0xFF10 + digit: str(digit) for digit in range(10)} | dict.fromkeys([0x200B, 0x2060, 0xFEFF], "")

# The name of a law ends with one of these. The two-letter ones are listed, because most such words are not laws.
_LAW = re.compile(r"[가-힣]*(?:[가-힣]{2}(?:법|령)|[가-힣](?:규칙|규정|조례|세칙))|[민상형헌세]법")
# Common words with the same endings, and words that point at a law without its name.
_NO_LAW = re.compile(
    r".*(?:(?<![예소국])방법|기법|사용법|법령|명령)"
    r"|(?:현행|관련|관계|해당|기존|종전|개정|상위|하위|같은|[동본당위이])법?(?:법|규칙|규정|조례|세칙|시행령|시행규칙|시행세칙)"
)
# These name no law without the law before them.
_UNDER_A_LAW = frozenset({"시행령", "시행규칙", "시행세칙"})
# "감리기준 제3조" names what the article is of (#1458). A topic ends the same way ("안전점검기준 제72조"), so such a
# name only puts its articles first and refuses no other one.
_MAYBE_LAW = re.compile(r"[가-힣]{2,}(?:기준|지침|고시|훈령|예규|요령)")
# "근로기준법" is a whole name. "진흥법" and "복무규정" are the ends of many names, so the words before them count.
_WHOLE_NAME = re.compile(r"[가-힣]{3,}법|[민상형헌]법")
# A name can end so after "에 관한": "산업안전보건기준에 관한 규칙".
_ACT = re.compile("법률|규칙|규정|조례|세칙")
# The words before a number, without the marks around a name. "「온실관리법」의" is the name too.
_BEFORE = re.compile(r"[^\s「」『』〈〉《》()\[\]\"'“”‘’]+")
_AFTER_MARK = re.compile(r"(?<=[」』〉》)\]\"'”’])\s*의\s*$")
_LONGEST_NAMES = 80
# "「산림보호법」 제9조" and "산림보호법 제9조에 따라" mostly refer to an article of another law.
_CITED = re.compile(r"[」』〉》]\s*(?:의\s*)?$")
# After a space, "과" and "에" are particles only as a word of their own: not in "제5조 과태료" and "[별표 3] 에너지".
_REFERS = re.compile(
    r"(?:\s*제\s*[0-9]+\s*[항호])*(?:[에와과]|\s*(?:에(?=[서는도의따]|[^가-힣]|$)|[와과](?=[는의]|[^가-힣]|$)|및|또는|내지|부터))")
# A line with only a name, as a title or a value of a node has it.
_NAME_LINE = re.compile(r"\s*(?:[가-힣]+ +){0,6}[가-힣]+\s*")
_LONGEST_LINE = 40

# A name like "QX1400R". "50kg" and "24V" are quantities, so a letter comes first.
_MODEL = re.compile(r"_*[a-z][a-z_]*[0-9][a-z0-9_]*")
# #1370: in "100 m2" the last word is a unit. The bolt size "M3" looks the same, so it gives no line either.
_AREA_OR_VOLUME = re.compile(r"(?:[mck]?m|ft|in|yd)[23]")
# "CO₂" and "CO²" are the name "CO2". A small digit after another digit ("KT4425²", "CO₂¹") is a footnote mark.
# Only the names use this: "제3조²" has such a mark after the number.
_SMALL_DIGITS = re.compile(r"(?<=[a-z])(?:[₀-₉]+|[⁰¹²³⁴-⁹]+)")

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


_SPACED = "\x1f"  # ``Reference.last`` has this space before a number that is a phrase too. No question has it.


def _words_of(match: re.Match[str], numbers: list[Number]) -> Iterator[str]:
    for kind, main, branch in numbers[-1:] if match["counted"] else numbers:  # "제3조의 2가지 요건" asks for 제3조.
        tail = f"의{branch}" if branch else ""
        yield from [f"제{main}조{tail}"] if kind == "조" else [f"별표 {main}{tail}", f"별표{main}{tail}"]
        if match.string[match.start() - 1:match.start()] == _SPACED and kind == "조":
            yield f"제 {main} 조{tail}"


def index_words(question: str) -> list[str]:
    """The articles and annexes of the question as the words and phrases of a text, for the word searches (#1369).

    The question can join a number to the next word ("제38조제1항") or to a particle ("별표 13의").
    An annex has two forms, because a text writes it with a space or without one.
    """
    return list(dict.fromkeys(word for match, _written, numbers in _asked(question) for word in _words_of(match, numbers)))


def _own_word(words: Iterable[str]) -> re.Pattern[str]:
    spaced = "|".join(
        r"\s*".join(re.findall(r"[0-9]+|[^0-9\s]", word)) + rf"(?!{_WORKERS})" * word.startswith("제") for word in words)
    return re.compile(rf"(?<!\w)(?:{spaced})(?!\w|{_BRANCH}(?!{_COUNT}))")


def has_own_word(question: str, texts: Iterable[str]) -> bool:
    """Whether a text has an article or annex of the question as a word of its own, not in "제38조제1항" (#1432).

    The text can have spaces between the parts: "제 38 조", "별표  13". "제38조 의2" is another article than 제38조,
    and "제38조 의 2가지 요건" is not.
    """
    if not (words := index_words(question)):
        return False
    own = _own_word(words)
    return any(own.search(text) for text in texts)


def _is_law(word: str) -> bool:
    return _LAW.fullmatch(word) is not None and _NO_LAW.fullmatch(word) is None


def _laws_before(text: str) -> list[str]:
    """The law name that ends ``text``: ["온실관리법", "시행령"] for "점검 온실관리법 시행령 "."""
    words = [word.removesuffix("의") for word in _BEFORE.findall(_AFTER_MARK.sub("", text[-_LONGEST_NAMES:]))[-2:]]
    if not words or not _is_law(words[-1]):
        return []
    if words[-1] not in _UNDER_A_LAW:
        return words[-1:]
    return words if len(words) > 1 and _is_law(words[0]) else []


def _full_name(names: list[str], text: str) -> list[str]:
    """``names`` of ``_laws_before`` with the word before them when many laws end so: "지방공무원 복무규정"."""
    words = _BEFORE.findall(text[-_LONGEST_NAMES:])[:-len(names)]
    joined = words and not _WHOLE_NAME.fullmatch(names[0]) and re.fullmatch("[가-힣]+", words[-1])
    return [words[-1] + names[0], *names[1:]] if joined else names


def _is_name_line(line: str) -> bool:
    """A short word like "정액법" on a line of its own is often not a law."""
    if len(line) > _LONGEST_LINE or not _NAME_LINE.fullmatch(line):
        return False
    names = _laws_before(line)
    return len("".join(names)) > 3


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
    # "QX1400RX" is another name than "QX1400R". "QX1400R용" and "QX1400R_V2" can be the same one.
    left = {name: re.compile(rf"(?<![a-z0-9]){re.escape(name.lower())}(?![a-z0-9])") for name in names}
    texts = iter(texts)
    while (wanted or left) and (text := next(texts, None)) is not None:
        held = {number for _match, _kind, numbers in _numbers(text) for number in numbers} if wanted else set()
        wanted = {written: numbers for written, numbers in wanted.items() if held.isdisjoint(numbers)}
        if left:
            lowered = text.lower()
            # The text as it is counts too: in "KT4425R²" the digit is a footnote mark.
            plain = _SMALL_DIGITS.sub(lambda run: unicodedata.normalize("NFKC", run[0]), lowered)
            left = {name: pattern for name, pattern in left.items() if not (pattern.search(lowered) or pattern.search(plain))}
    return [*wanted, *left]


def _is_of_another_law(
    texts: list[str], held: list[tuple[re.Match[str], list[Number]]], numbers: list[Number],
) -> bool | None:
    """Whether a result without the asked law name has ``numbers`` as an article of another law.

    ``held`` has the numbers of ``texts``. None without the asked ones. The name just before the number tells the law. A number without a
    name takes it from a heading of the same result, or from a line with only a name. Else its
    law is not known, and the answer is False.
    """
    bare = named = heading = False
    for match, meant in held:
        if not set(numbers).isdisjoint(meant):
            before = match.string[max(0, match.start() - _LONGEST_NAMES):match.start()]
            if not _laws_before(before):
                bare = True
            elif _CITED.search(before) or _REFERS.match(match.string, match.end()):
                named = True
            else:
                heading = True
    if not (bare or named or heading):
        return None
    return heading or not bare or any(_is_name_line(line) for text in texts for line in text.splitlines())


def of_other_laws(question: str, results: Iterable[Iterable[str]]) -> list[str]:
    """The numbers of ``question`` with a law name before them that only other laws have (#1302).

    ``results`` holds the texts of each result. A result has the article when it has the number and
    the name, or when it does not tell the law of the number. When no result has the name, the
    question can have a short form of it, and only the number counts.
    """
    wanted: dict[tuple[str, ...], tuple[list[str], list[Number]]] = {}
    for match, written, numbers in _asked(question):
        if names := _laws_before(before := match.string[:match.start()]):
            for each in (names, _full_name(names, before)):  # The word before can be a topic too.
                wanted.setdefault((f"{' '.join(names)} {written}", *each), (each, numbers))
    named: set[tuple[str, ...]] = set()
    elsewhere: set[tuple[str, ...]] = set()
    if not wanted:
        return []
    for result in results:
        texts = [unicodedata.normalize("NFC", text) for text in result]
        joined = ["".join(text.split()) for text in texts]
        held = [(match, numbers) for text in texts for match, _kind, numbers in _numbers(text)]
        for key, (names, numbers) in list(wanted.items()):
            has_name = all(any(name in text for text in joined) for name in names)
            if has_name:
                named.add(key)
            other = _is_of_another_law(texts, held, numbers)
            if other and not has_name:
                elsewhere.add(key)
            elif other is not None:
                del wanted[key]
        if not wanted:
            break
    return list(dict.fromkeys(key[0] for key in wanted if key in named & elsewhere))


# The number of the article itself has its title after it, or ends a title: "제72조(업무)", "[별표 2] 기준".
_TITLED = re.compile(r"\s*(?:\((?:[^()]|\([^()]*\))*\)|【[^】]*】|[\])】〉>])")
_ANY_NUMBER = re.compile(r"(?<!\w)(?:제\s*[0-9]+\s*조|별\s*표\s*[0-9]+)(?:\s*의\s*[0-9]+)?(?!\w)")
# "제72조 제1항의 신고는" and "제71조, 제72조의 규정은" cite the number at the start of a line.
_CITES = re.compile(r"\s*(?:,|각\s*호|단서|본문|[전후]단|(?:제\s*[0-9]+\s*[항호]\s*)*제\s*[0-9]+\s*[항호][가-힣])")
# "② 법 제12조(정의)" is in a sentence, and "산업안전보건기준에 관한 규칙 제12조(정의)" is a title.
# "담당자는 제72조(보관) 규정" and "담당자는 온실관리법 제72조(보관) 규정" cite it too.
_QUOTED = r"\s+[「『][^「」『』]+[」』]"
_NAMED = rf"(?:{_QUOTED}|\s+(?:[가-힣]+\s+){{0,2}}[가-힣]+(?:법|규칙|규정|조례)(?:\s+시행[가-힣]+)?)"
_IN_A_SENTENCE = re.compile(
    rf"[①-⑳.,;]|(?<![가-힣])(?<!한 )(?:법|영|규칙|조례)\s*$|(?:[은는를에와]|(?<!마)을|에서|에게|부터|까지|및|또는|따[라른]|[0-9]\s*[년월일]|[0-9]{{4}}-[0-9]+-[0-9]+)$"
    rf"|[가-힣]{{2}}(?:(?<![받같않높낮])은|(?<![하되])는){_NAMED}$")
# "담당자가 제72조(보관) 규정", but not a title: "제2절 허가 제72조(신청)", "인사평가 제72조(점검)".
_MAYBE_IN_A_SENTENCE = re.compile(rf"(?!#|.*제\s*[0-9]+\s*[편장절관]\s).*(?:[이가과로도]|[가-힣]{{2}}[이가]{_QUOTED})\n\s*[가-힣]")
# These before a law name are no part of it: "현행 근로기준법", "점검은 근로기준법".
_NO_PART = re.compile("현행|개정|기존|종전|최신|관련|해당|대한민국|및|또는|그리고|[가-힣]{2,}(?:[은는을를에와]|에서|따라|따른)")
_MARKS = re.compile(r"[「」『』〈〉《》\"'“”‘’]")


def _plain(words: list[str]) -> str:
    return "".join(word.removesuffix("의") for word in words)


def _word_before(words: list[str], name: tuple[str, ...]) -> list[str]:
    """The word of ``words`` before ``name`` at their end, when it can be a part of the name."""
    return [word for word in words[:-len(name)][-1:] if not _NO_PART.fullmatch(word)]


LIKE_ANOTHER = 1.5  # A ``fit`` that has a place only behind the others.


@dataclass(frozen=True)
class _Law:
    """A law name of the question. ``said`` has the words up to its end, because only they tell "건설기술 진흥법" from "소방산업 진흥법"."""

    end: int
    words: tuple[str, ...]
    said: list[str]

    def fit(self, name: list[str]) -> float:
        """4 when ``name`` is this law, 2 when this can be a short form of it, 0 for another law.

        4.5 when the asked word before a whole name is there too: "푸른 새싹관리법" goes before "새싹관리법" and "현행 새싹관리법".
        1.5 when another word is before the same end: "푸른 새싹관리법" is not "붉은 새싹관리법", but in "보관 절차 새싹관리법" the word is a topic.
        """
        plain, said = _plain(name), _plain(self.said)
        whole, end = _WHOLE_NAME.fullmatch(self.words[0]), "".join(self.words)
        asked, stored = _word_before(self.said, self.words), _word_before(name, self.words)
        full = 4.5 if whole and asked else 4
        if any(_plain(self.said[-n:]) == plain for n in range(1, len(self.said) + 1)):
            return full if len(plain) > len(end) else 4
        if any(_plain(name[-n:]) == said for n in range(1, len(name))):  # The question has only the end of the name.
            return full
        if whole and _plain(name[-len(self.words):]) == end:
            return 4 if not (asked and stored) else full if asked == stored else LIKE_ANOTHER
        # "산안법" is short for "산업안전보건법": each letter begins a part. "공공기관운영법" begins "공공기관의 운영에 관한 법률".
        short, *under = self.words
        long = ".+".join(short) if len(short) == 3 else short[:-1] + ".*에관한법"
        return 2 * (short[-1] == "법" and len(short) > 2 and re.fullmatch(long + "률?" + "".join(under), plain) is not None)

    def query(self, last: bool = False) -> list[str]:
        if _WHOLE_NAME.fullmatch(self.words[0]):
            return [*([] if last else _word_before(self.said, self.words)), *self.words]
        return self.said[-2 if _MAYBE_LAW.fullmatch(self.words[0]) else -5:]


@dataclass(frozen=True)
class Reference:
    """An article or annex of a question, to find the article itself (#1458)."""

    written: str
    word: re.Pattern[str]
    laws: tuple[_Law, ...]  # The name before the number, or before an earlier number. The best reading comes first.
    sure: bool              # The question names a law, so an article of another law is not the asked one.
    topic: bool             # The best reading can also be a topic: "안전점검기준 제72조".
    queries: tuple[str, ...]  # What the word searches look for, until one finds the article.
    last: tuple[str, ...]     # One more, for a number with spaces and without the word before the name. That can be a topic.

    def least(self, several: bool) -> int:
        """The lowest ``fit`` that can be the asked article. In several packs, one that does not tell its law can be of any law."""
        return 1 if not self.sure else 3 if several else 2

    def enough(self, several: bool) -> int:
        """The ``fit`` that needs no search for a better one."""
        return 4 if self.topic else self.least(several)

    def begins(self, bodies: Iterable[str]) -> bool:
        """Whether one of ``bodies`` starts with the article, after the law name. A comment on the article can have it further down."""
        for body in bodies:
            lines = [line for line in unicodedata.normalize("NFC", body).splitlines() if line.strip()]
            first = next((line for line in lines if not _of_name_lines([line])), "")
            if any(True for _title in _titles(self.word, first, first=True)):
                return True
        return False

    def fit(self, bodies: Iterable[str], values: Iterable[str]) -> float:
        """How well a result is the asked article itself.

        3 and more is the article, 2 does not tell its law for sure, 1.5 looks like another law with the same end of
        the name (``LIKE_ANOTHER``), 1 is of another law, and 0 is not the article.
        A text that only cites the number is not the article, and neither is a list of titles (#1384). ``bodies``
        are its texts and titles. ``values`` can tell the law of a bare "제72조(업무)".
        """
        own, names = False, []
        for body in bodies:
            lines = unicodedata.normalize("NFC", body).splitlines()
            for at, line in enumerate(lines):
                for before, after in _titles(self.word, line, first=not at):
                    follows = next((each for each in (after, *lines[at + 1:]) if re.search(r"[^\W\d_]", each)), None)
                    if _is_only_a_title(follows) if follows else any(map(_is_only_a_title, lines[:at])):
                        continue  # The next text is only the title of another article, so this is a list.
                    own = True
                    names += _names_before(before) or _nearest(_of_name_lines(lines[:at]))
        if not own or not self.laws:
            return 4 * own
        if not names:
            names = _of_name_lines(values)
        fits = [max(1, fit - at) for at, law in enumerate(self.laws) for name in names if (fit := law.fit(name))]
        # A value like "시설기준" can be a topic.
        return max(fits, default=1 if any(not _MAYBE_LAW.fullmatch(name[-1]) for name in names) else 2)


def _titles(word: re.Pattern[str], line: str, first: bool = False) -> Iterator[tuple[str, str]]:
    """What is before and after each ``word`` that is the title of an article, and not a part of a sentence."""
    found = [*word.finditer(line)]
    if len(found) > 1 and "|" in line[found[0].end():found[-1].start()] and not _of_name_lines([line.strip(" \t|").split("|")[0]]):
        return  # "| 제72조(보관) | 제72조(기록) |" compares two versions.
    marks = " \t[〔【「『<〈"
    begin = len(line) - len(line.lstrip(marks))
    for match in found:
        if match.start() - begin > 2 * _LONGEST_NAMES:  # A long line can have many numbers, and each one copies the line.
            break
        before, after = line[begin:match.start()].strip(marks), line[match.end():]
        title = _TITLED.match(after)
        after = after[title.end():] if title else after
        if (
            (title or not before or (first and not after.strip() and _names_before(before)))
            and len(before) <= _LONGEST_NAMES and not _IN_A_SENTENCE.search(before)
            and not _MAYBE_IN_A_SENTENCE.match(f"{before}\n{after}")
            and not (_REFERS.match(after) or (re.match("[가-힣]", after) if title else _CITES.match(after)))
        ):
            yield before, after


def _is_only_a_title(line: str) -> bool:
    """"제9조(등록) ... 12" and "온실관리법 별표 2", also before another number. "제9조 각 호의 시설은" is a text."""
    if (number := _ANY_NUMBER.search(line)) is None:
        return False
    name, after = line[:number.start()].strip(" \t[〔【「『<〈,·-*#"), line[number.end():]
    title = _TITLED.match(after)
    end = re.compile(r"[\W\d_]*(?:$|제\s*[0-9]+\s*조)" if title else r"[\W\d_]*$")
    return (not name or bool(_names_before(name))) and end.match(after, title.end() if title else 0) is not None


def _name_at_the_end(text: str) -> list[str]:
    """The law name that ends ``text``, with the Korean words before it, because a name can have many words."""
    words = re.split(r"[^\s가-힣]", _MARKS.sub(" ", text))[-1].split()
    last = words[-1].removesuffix("의") if words else ""
    return words if _is_law(last) or _MAYBE_LAW.fullmatch(last) or _is_act(words) else []


def _nearest(names: list[list[str]]) -> list[list[str]]:
    """The last law of ``names``, and the names after it that can also be a topic."""
    laws = [at for at, name in enumerate(names) if not _MAYBE_LAW.fullmatch(name[-1])]
    return names[max(laws, default=0):]


def _names_before(text: str) -> list[list[str]]:
    """The law of a path like "온실관리법 > 제4장 시설 > "."""
    return _nearest([name for part in re.split("[>›|/]", text) if (name := _name_at_the_end(part))])


def _of_name_lines(lines: Iterable[str]) -> list[list[str]]:
    return [name for line in lines if len(line) <= _LONGEST_LINE and _NAME_LINE.fullmatch(line) and (name := _name_at_the_end(line))]


def _is_act(words: list[str]) -> bool:
    """"시설물의 안전에 관한 법률", but not "관련 법률"."""
    return len(words) > 2 and _ACT.fullmatch(words[-1].removesuffix("의")) is not None and words[-2] in ("관한", "위한", "대한")


_WORDS = re.compile(r"[^\W\d_]{2,}")


def references(question: str) -> list[Reference]:
    """The articles and annexes of the question in its order.

    One without a law name takes the last one before it, or else the first one after it.
    """
    from opencrab.ontology.text_cues import _stems  # That module reads this one.

    asked = sorted(_asked(question), key=lambda each: each[0].start())
    if not asked:
        return []
    text = asked[0][0].string
    starts, ends = [match.start() for match, *_ in asked], [match.end() for match, *_ in asked]
    laws: list[_Law] = []
    near: list[_Law] = []  # "감리기준" just before a number
    far: list[_Law] = []   # "감리기준" in another place
    parent: _Law | None = None
    for token in re.finditer(r"(?<!\w)[가-힣]+", text):
        start = token.start()
        end = min([token.end(), *starts[(at := bisect_right(starts, start)):at + 1]])  # "온실관리법제72조"
        written = text[start:end]
        for word in dict.fromkeys((written, *_stems(written), *_stems(re.sub("상의?$", "", written)))):  # "시행령에서는", "시행령상"
            if _ACT.fullmatch(word) or _is_law(word) or _MAYBE_LAW.fullmatch(word):
                break
        else:
            if written in ("법", "동법") and parent:  # "시행령 제71조와 법 제58조"
                laws.append(replace(parent, end=end))
            continue
        # A name does not go over another number or a comma.
        cut = max(start - _LONGEST_NAMES, 0, *ends[:bisect_right(ends, start)][-1:])
        before = re.sub(r"^\w+", "", text[cut:start]) if cut else text[:start]  # "제3조와"
        said = [*re.findall("[가-힣]+", re.split("[,.;:?!]", before)[-1]), word]
        if word in _UNDER_A_LAW:
            if parent and laws[-1] is parent and not text[parent.end:start].strip():
                laws.pop()  # "온실관리법 시행령" is one name.
            laws.append(_Law(end, (parent.words[0], word), [*parent.said, word]) if parent else _Law(end, (word,), [word]))
        elif _is_law(word) or _is_act(said):
            parent = _Law(end, (word,), said)
            laws.append(parent)
        elif not _ACT.fullmatch(word):
            after = starts[bisect_left(starts, end):][:1]
            joins = after and not re.search(r"\w", _AFTER_MARK.sub("", text[end:after[0]]))
            (near if joins else far).append(_Law(end, (word,), said))
    out: dict[str, Reference] = {}
    for match, written, numbers in asked:
        def last(names: list[_Law], start: int = match.start()) -> list[_Law]:
            return names[:bisect_right(names, start, key=lambda name: name.end)][-1:]

        law, other = last(laws), last(near)
        if law and other and other[0].end < law[0].end:
            other = []
        law = law or laws[:1]
        names = other + law or last(far) or far[:1]
        words = list(_words_of(match, numbers))
        query = " ".join([*(word for name in names for word in name.query()), words[0]])
        queries = [query]
        last = re.sub("제([0-9]+)조", rf"{_SPACED}제 \1 조", " ".join([*(word for name in names for word in name.query(last=True)), words[0]]))
        if not names:  # Many laws have a 제60조, and the words around the number tell which one (#1384).
            start, end = match.span()
            about = [*_WORDS.findall(text[max(0, start - _LONGEST_NAMES):start])[-4:], *_WORDS.findall(text[end:end + _LONGEST_NAMES])[:8]]
            queries = [" ".join([*about, query]), *queries][not about:]
        out.setdefault(query, Reference(
            written, _own_word(words), tuple(names), bool(law), names != law, tuple(queries), (last,) * (last != query)))
    return list(out.values())


def model_names(question: str, absent: Collection[str]) -> list[str]:
    """The names with a letter and then a digit among ``absent``, as the question writes them (#1302). A unit is no name."""
    found: dict[str, str] = {}
    for word in re.findall(r"[A-Za-z0-9_]+", question):
        found.setdefault(word.lower(), word)
    return [found[name] for name in found if name in absent and _MODEL.fullmatch(name) and not _AREA_OR_VOLUME.fullmatch(name)]
