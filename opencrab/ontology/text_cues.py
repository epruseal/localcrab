"""
Shared tokenisation and intent-cue constants for the query/BM25/reranker stack.

Centralises pieces that used to be duplicated verbatim between bm25.py and
reranker.py (the Hangul-aware BM25 tokenizer), and the relation/multi-hop
"intent cue" word lists that query.py uses to widen retrieval depth and that
reranker.py uses to boost graph/keyword sources during rerank.

NOTE: ``QUERY_RELATION_CUES`` (query.py's former ``_RELATION_QUERY_CUES``) and
``RERANK_RELATION_CUES`` (reranker.py's former ``_RELATION_CUES``) were
near-duplicates that predate this extraction: the query-side list had
"applicable" where the rerank-side list had "because" instead. Unified
2026-07-06 by user decision (recall-favoring) into one canonical
``RELATION_CUES`` tuple; both names are now aliases of it. Both modules find the
cues in a text with ``found_cues`` (#1436).
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Sequence
from typing import Any, NamedTuple

from opencrab.ontology.article_refs import index_words
from opencrab.ontology.code_spell import (
    BEFORE_SPACE,
    code_particles,
    codes,
    spaced_codes,
    split_names,
)

HANGUL_RE = re.compile(r"[가-힣]")
_JAMO_RE = re.compile(r"[가-힣]?[\u1100-\u11ff]+")


def join_jamo(text: str) -> str:
    """자모로 나눠 적은 한글을 완성형으로 합친다(#1173).

    글 전체를 NFC로 바꾸지 않는다. 호환용 한자(U+F900대)와 단위 기호가 다른 글자가 되어, 같은 글자로 적힌 글을 찾지 못한다.
    """
    return _JAMO_RE.sub(lambda run: unicodedata.normalize("NFC", run[0]), text)


def tokenize(text: str) -> list[str]:
    """Lowercase, strip punctuation, split on whitespace.

    Korean construction benchmarks contain many compound nouns and short
    relation cues ("변경 이유", "적용 불가", "개정"). Whitespace tokenisation
    alone misses those matches, so Hangul tokens also contribute 2- and 3-char
    n-grams. This keeps exact English behaviour while making Korean recall
    much less brittle.
    """
    text = text.lower()
    text = re.sub(r"[^\w\s]", " ", text)
    tokens: list[str] = []
    for token in text.split():
        if not token:
            continue
        tokens.append(token)
        if HANGUL_RE.search(token) and len(token) >= 3:
            for n in (2, 3):
                tokens.extend(token[i : i + n] for i in range(0, len(token) - n + 1))
    return tokens


def count_terms(
    text: str, want: Container[str] | None = None, stored: Callable[[str], str] = str,
) -> tuple[int, Counter[str]]:
    """The length of ``tokenize(text)`` and the counts of its terms, only of those in ``want`` when it is given (#1427).

    A word that the text repeats is split one time. ``stored`` gives the form of a word in the index. The pieces of a
    word are too short to have another form there.
    """
    length = 0
    counts: Counter[str] = Counter()
    for word, times in Counter(re.findall(r"\w+", text.lower())).items():
        length += times
        term = stored(word)
        if want is None or term in want:
            counts[term] += times
        if len(word) >= 3 and HANGUL_RE.search(word):
            pieces = [word[i : i + n] for n in (2, 3) for i in range(len(word) - n + 1)]
            length += times * len(pieces)
            for piece in pieces:
                if want is None or piece in want:
                    counts[piece] += times
    return length, counts


# 질의에만 쓰는 규칙(#1062). "ZX90R에서"는 문서의 낱말 "zx90r"과 다른 낱말이 된다. 색인은 ``tokenize``로 만들므로
# 그 함수를 고치면 색인을 다시 만들어야 한다. 그래서 질의를 나누는 쪽에서 이름을 더한다.
# 이름은 하이픈과 점으로 이은 코드까지 한 덩어리로 보고, 영문 글자가 있는 두 글자 이상만 센다. 숫자만 있으면 조사와 단위를
# 가를 수 없다("3과", "360도", "2024부터"). 빈칸으로 나눈 코드("KT 4417로")도 이름이다(#1332).
_NAME = (
    r"(?<!\w)(?<![A-Za-z0-9_][.-])(?=[0-9_.-]{0,64}[A-Za-z])(?=[A-Za-z0-9_.-]{2})"
    rf"({BEFORE_SPACE}(?:[A-Za-z0-9_]+[.-])*([A-Za-z0-9_]+))"
)
_AFTER_NAME = (
    r"에게서|에게|에서|에|으로서|으로써|으로|로서|로써|로|이랑|랑|이나|나|이라는|라는|이라고|라고|이란|란|이며|하고"
    r"|부터|까지|처럼|보다|마다|와|과|은|는|이|가|을|를|의|도|만|인"
)
_LAST = r"(?:부터|까지|는|은|도|만|의|을|이)?(?!\w)"
_NAME_AND_PARTICLE_RE = re.compile(rf"{_NAME}(?:{_AFTER_NAME}){_LAST}")
# 한글과 붙은 영문 낱말. 다른 글자와 붙은 조각("café는"의 "caf")은 낱말이 아니다.
_ASCII_PART_RE = re.compile(r"(?<![^\W가-힣])(?=[0-9_]*[a-z])[a-z0-9_]{2,}(?![^\W가-힣])")
# 이름의 다른 꼴이 이름 하나에 견주어 갖는 몫. 조각은 모두 합쳐서 센다. 붙은 꼴은 여럿이어도 큰 것 하나만 센다(``Form``).
# 0.7은 재서 정했다. 0.5면 이름이 붙은 꼴로 한 번 적힌 정답이 비슷한 이름의 문서에 지고, 1.0이면 이름을 여러 조사와 함께
# 적은 문서가 질의의 나머지 낱말이 맞는 문서를 이긴다.
FRAGMENTS_WEIGHT = 0.5
JOINED_WEIGHT = 0.7
# "PB라면"이라고 적은 글이 있을 때 이름 "PB"의 몫(#1379). 짧은 글은 길이 보정을 더 받으므로 낮게 둔다. "PB라면"의 글도 받는다.
OTHER_WEIGHT = 0.35
# 문서가 이름 뒤에 흔히 붙이는 조사. 질의의 조사와 달라도 같은 이름이다.
_COMMON_PARTICLES = ("은", "는", "이", "가", "을", "를", "의", "에", "로", "으로", "와", "과", "도", "만", "에서",
                     "에는", "에서는", "까지", "부터", "처럼", "보다", "라는", "이라는", "이란", "란", "이나", "나")


# "이다"의 꼴(#1368). 영문이 든 줄기에만 붙인다. 한글 뒤에서는 다른 낱말이 되고("피고인"), 수 뒤에서는 뜻이 갈린다("4인", "3면").
# 문서의 꼴을 만들 때와 질문에서 뗄 때(#1379) 함께 쓴다. 한글 낱말에서 떼는 조사(``PARTICLES``)와는 다르다. 실제 글에서 흔한 것만 골랐다.
# "용"은 넣지 않고 질문에서 떼기만 한다. "KT4417용 필터"는 필터의 글이라, 그런 글이 많으면 KT4417을 설명한 글을 밀어낸다.
_NAME_ENDINGS = ("이다", "다", "입니다", "인", "이고", "이면", "면", "이므로", "이라", "라", "이었다", "였다", "이지만", "인데",
                 "이라면", "라면")


# 질문에서 값이나 이름 뒤에 붙는 말(#1379): "이다"의 꼴, "일 때"의 "일", "용", "짜리". 뒤의 둘에는 조사와 "이다"의 꼴이 또 붙는다.
_ENDING = "|".join((*_NAME_ENDINGS, "일"))
_NAME_AND_ENDING_RE = re.compile(rf"{_NAME}(?:(?:용|짜리)(?:{_AFTER_NAME}|{_ENDING})?|{_ENDING}){_LAST}")
_NAME_AND_WORD_RE = re.compile(rf"{_NAME}[가-힣]\w*")


def _name_endings(stem: str) -> tuple[str, ...]:
    return _NAME_ENDINGS if re.search(r"[A-Za-z0-9]$", stem) and re.search(r"[A-Za-z]", stem) else ()


def _has_name(match: re.Match[str], text: str) -> bool:
    """Whether the name of ``match`` is one. A number after a word and a space is one only in a code: not in "CPU 90도" (#1332)."""
    number = match[1].rpartition(" ")[2]
    return number == match[1] or match[1] in spaced_codes(text) or re.search(r"[A-Za-z]", number) is not None


def words_and_names(text: str) -> list[tuple[str, str | None]]:
    """Return each ``\\w+`` token of a QUERY, with the ASCII name in it when a Korean particle follows the name.

    "ABC-1234에서 측정" gives ``("ABC", None)``, ``("1234에서", "1234")`` and
    ``("측정", None)``. Hangul that is not a particle can be a part of the name,
    so "LG전자" has no name. A number alone has none either.
    """
    names = {m.start(2): m.group(2) for m in _NAME_AND_PARTICLE_RE.finditer(text) if _has_name(m, text)}
    return [(m.group(), names.get(m.start())) for m in re.finditer(r"\w+", text)]


def names_before_endings(text: str) -> dict[str, str]:
    """The ``\\w+`` tokens of a QUERY that are a name and an ending which is no particle, with the name (#1379).

    "250kg이면 10kW용은" gives ``{"250kg이면": "250kg", "10kW용은": "10kW"}``. The ending can also be a part of the
    word ("A4면"), so the caller looks for the token too. A number is a name only at the end of a code
    ("KT-4417인데", #1332), not in "30분이면".
    """
    asked = {code.asked for code in codes(text)}
    return {text[m.start(2):m.end()]: m[2] for m in _NAME_AND_ENDING_RE.finditer(text)
            if is_name(m[2]) and (m[1] in asked or re.search(r"[A-Za-z]", m[2])) and not _NAME_AND_PARTICLE_RE.match(text, m.start())}


def names_before_words(text: str) -> dict[str, str]:
    """``names_before_endings``, also with the end of each code before any other Hangul (#1332).

    "KT-4417급 KT4418급" gives ``{"4417급": "4417", "KT4418급": "KT4418"}``. A document can write such a name
    in a form that no search counts ("MP3" in "MP3플레이어"), so its absence says nothing (#1335).
    """
    asked = {code.asked for code in codes(text)}
    return {text[m.start(2):m.end()]: m[2] for m in _NAME_AND_WORD_RE.finditer(text)
            if m[1] in asked and is_name(m[2]) and not _NAME_AND_PARTICLE_RE.match(text, m.start())} | names_before_endings(text)


# 원문 키워드 검색이 한 낱말로 보는 끝(#1063). 질의에서 뗄 때와 꼴을 만들 때 같은 목록을 쓴다. "인"은 넣지 않는다.
# "피고"와 "피고인"은 다른 낱말이다.
PARTICLES = (*_COMMON_PARTICLES, "에게", "에게는", "에게서", "에도", "에서도", "에서의", "로는", "으로는", "로부터", "으로부터",
             "로서", "으로서", "로써", "으로써", "와의", "과의", "와는", "과는", "까지의", "마다", "만을", "랑", "이랑", "라고", "이라고", "이며")


# 조사 뒤에 조사가 또 붙은 꼴("서울에서만", "까지는"). 목록에는 흔한 것만 있어, 나머지는 긴 낱말의 근거와 헷갈린다.
# "로"와 "과" 뒤에는 "가"나 "를"이 오지 않으므로 "고속도로를"과 "정신과를"은 "고속도로"와 "정신과"의 근거다.
_AFTER_ANY = ("은", "는", "도", "만", "만을", "의", "나", "이나", "까지", "까지의", "부터", "처럼", "보다",
              "라는", "이라는", "이란", "란", "라고", "이라고", "이며")
_AFTER_MOST = (*_AFTER_ANY, "이", "가", "을", "를", "로", "으로", "로는", "으로는", "에", "에는")
_STACKS = {**dict.fromkeys(("로", "으로", "로서", "으로서", "로써", "으로써", "와", "과", "랑", "이랑"), _AFTER_ANY),
           **dict.fromkeys(("에", "에서", "에게", "에게서", "까지", "부터", "만", "처럼", "보다", "마다", "라고", "이라고"), _AFTER_MOST)}
_ENDINGS = frozenset((*PARTICLES, *(first + second for first, after in _STACKS.items() for second in after)))


def _fits(stem: str, particle: str) -> bool:
    """Tell if ``particle`` can follow the sound at the end of ``stem``. The sound of a Latin letter is not known."""
    if stem.isdecimal():
        return particle[0] not in "만도과"  # Units: "4만", "4도", "4과".
    if not "가" <= stem[-1] <= "힣":
        return True
    final = (ord(stem[-1]) - ord("가")) % 28  # 0: no final consonant, 8: "ㄹ"
    if particle.startswith("으로"):
        return final not in (0, 8)
    if particle.startswith("로"):
        return final in (0, 8) and stem[-1] != "으"  # "으로" is one particle.
    if particle[0] in "은이을과":
        return final != 0
    return particle[0] not in "는가를와나랑라란" or final == 0


def _joined(name: str) -> list[str]:
    """The forms of a name of the question that a document can write with Hangul after it. A number here is the end of a code (#1332)."""
    if name.isdecimal():
        return [name + end for end in (*_COMMON_PARTICLES, *_NAME_ENDINGS) if _fits(name, end)]
    return [name + end for end in (*_COMMON_PARTICLES, *_name_endings(name))]


def word_forms(stem: str) -> list[str]:
    """``stem`` alone and with each particle that can follow it. A stem with a Latin letter also gets ``_NAME_ENDINGS``."""
    return [stem, *(stem + particle for particle in PARTICLES if _fits(stem, particle)), *(stem + end for end in _name_endings(stem))]


def stacked_forms(stem: str) -> set[str]:
    """``stem`` with two particles, where the second one can follow the first."""
    return {stem + first + second for first, after in _STACKS.items() if _fits(stem, first) for second in after}


def can_follow(stem: str, ending: str) -> bool:
    """Tell if ``ending`` makes a form of ``stem``: nothing, one particle, or two."""
    if ending not in _ENDINGS:
        return not ending
    return (ending in PARTICLES and _fits(stem, ending)) or any(
        ending.startswith(first) and ending[len(first):] in after and _fits(stem, first) for first, after in _STACKS.items())


class Word(NamedTuple):
    """A word of a question for the source keyword search (#1063).

    ``stems`` holds each reading of ``token``, the longest first: ``token``
    itself, then ``token`` without each particle that its end can be. The end
    can also be a part of the word ("고양이", "고속도로는"), so the caller
    compares the forms of the stems with the documents that it may read. A name
    has one stem, the name. ``stems`` is empty when only ``token`` counts.
    """

    token: str
    stems: tuple[str, ...]


# 하이픈과 점으로 이은 코드("ABC-1234에서")는 조사까지 한 덩어리다.
_UNIT_RE = re.compile(rf"(?:(?<!\w){BEFORE_SPACE})?\w+(?:[.-]\w+)*")


def _stems(token: str) -> tuple[str, ...]:
    # A number can have a unit after it ("360도"). Most particles can also be a part of a longer word after
    # one syllable ("수", "수도").
    if len(token) < 2 or not re.search(r"[^\W\d_]", token):
        return ()
    shorter = {token[:-len(p)] for p in PARTICLES if token.endswith(p) and _fits(token[:-len(p)] or "가", p)}
    return (token, *sorted((s for s in shorter if re.search(r"\w[가-힣]$", s)), key=len, reverse=True))


class Reading(NamedTuple):
    """One stem of a ``Word`` and how the documents can show it (``readings``)."""

    forms: list[str]  # ``word_forms`` of the stem.
    shown: list[str]  # The forms that no shorter stem explains. One of them in scope chooses this reading.
    unclear: list[str]  # The forms that are also a shorter stem with two particles ("서울에서만"). They choose nothing.


def readings(stems: tuple[str, ...]) -> Iterator[Reading]:
    """The readings of a word, the longest first. The last one needs no form in the documents."""
    for i, stem in enumerate(stems):
        shorter = {form for other in stems[i + 1:] for form in word_forms(other)}
        stacked = {form for other in stems[i + 1:] for form in stacked_forms(other)}
        forms = word_forms(stem)
        own = [form for form in forms if form not in shorter]  # The word as written is in ``shorter``.
        yield Reading(forms, [form for form in own if form not in stacked], [form for form in own if form in stacked])


def question_words(text: str) -> list[Word]:
    """Return each ``\\w+`` token of a QUERY with its readings, in query order (#1063)."""
    out: list[Word] = []
    spaced = spaced_codes(text)
    lengths = {len(code) for code in spaced}  # A question can have many codes, but they have few lengths.
    for unit in (unit for found in _UNIT_RE.findall(text)
                 for unit in ([found] if any(found[:n] in spaced for n in lengths) else found.split(" "))):
        out += [Word(token, (name,) if name else _stems(token)) for token, name in words_and_names(unit)]
        number = out[-1].token
        if number != unit and number.isdecimal() and re.search(r"[A-Za-z]", unit):
            out[-1] = Word(number, (number,))  # The number is a part of a code, so what follows is no unit.
    return out


def without_particles(text: str) -> str:
    """Return ``text`` without the particles that ``words_and_names`` finds."""
    return _NAME_AND_PARTICLE_RE.sub(lambda match: match[1] if _has_name(match, text) else match[0], text)


# #1218: a name that this many documents of the searched packs hold, or fewer, points to its documents.
RARE_NAME_DOCS = 10
# The key of a BM25 or FTS hit that holds such a name of the question. It is absent when the hit holds
# none, and when the search cannot tell (PostgreSQL). It never reaches a QueryResult.
RARE_NAME = "_rare_name"
_NAME_RE = re.compile(r"(?=_*[A-Za-z0-9])[A-Za-z0-9_]{2,200}")


def is_name(word: str) -> bool:
    """Whether a word of the question is an identifier: ASCII letters, digits and ``_``, two or more.

    The upper limit keeps the three searches equal: the node index stores a very long word as a hash.
    """
    return _NAME_RE.fullmatch(word) is not None


def question_names(text: str) -> set[str]:
    """The identifiers of a QUESTION in lower case, also the ones joined to Hangul.

    ``tokenize`` cuts a word with Hangul into fragments ("2024년" gives "024"). A fragment is not a word
    of the question, so it is not here. A number joined to Hangul is a quantity or a date, not a name, and so is an ordinal.
    """
    found: set[str] = set()
    for token, name in words_and_names(text.lower()):
        found.update([name] if name else _ASCII_PART_RE.findall(token) if HANGUL_RE.search(token) else [token])
    found.update(names_before_words(text.lower()).values())
    return {word for word in found if is_name(word) and not is_ordinal(word)} | split_names(text)


# The key of a BM25 or FTS hit that holds a rare sure name of the question (``sure_names``), with the names (#1322).
# As ``RARE_NAME``, it is absent when the search cannot tell and it never reaches a QueryResult.
SURE_NAMES = "_sure_names"
# #1322: so many hits of each word search with such a name are raised, and are found for it.
SURE_NAME_HITS = 2
_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_SURE_NAME_RE = re.compile(r"(?=.*[A-Za-z])(?:.*[0-9]|.*[^_]_+[^_]|.*[a-z][A-Z])")
# A number with one of these is a measure, as a number joined to Hangul is ("2024년"). The list is closed: "7Zip" and "2FA" are names.
_ORDINAL_RE = re.compile(r"[0-9]*(?:(?<!1)(?:1st|2nd|3rd)|(?:1[1-3]|[04-9])th)", re.IGNORECASE)
_MEASURE_RE = re.compile(
    r"[0-9]++(?:[mk]?v|m?ah?|[mk]?w|k?wh|k?va|[kmg]?hz|[mk]?g|[kmcnu]?m|m?l|[mnu]?s|h|hrs?|min|[kmgt]i?b|[kmg]?bps"
    r"|k?n|[kmh]?pa|bar|psi|db|lm|lx|k?cal|k?j|[fr]pm|fps|dpi|px|pt|r?em|[cfkpix]|cc|bit)", re.IGNORECASE)


def is_measure(word: str) -> bool:
    """Whether ``word`` is a number with a unit or an ordinal ("220V", "2nd")."""
    return _MEASURE_RE.fullmatch(word) is not None or is_ordinal(word)


def is_ordinal(word: str) -> bool:
    """Whether ``word`` is an English ordinal ("2nd", "11th"), and not a model like "1000ST" (#1433)."""
    return _ORDINAL_RE.fullmatch(word) is not None


def sure_names(text: str) -> set[str]:
    """The names of a QUESTION that no common word looks like, in lower case (#1322).

    Such a name has letters and digits ("KT4417"), an underscore inside ("lantern_sync") or a
    capital after a small letter ("lanternSync"). An acronym, an English word and a number, also
    one with a unit ("220V"), are not sure. "KT-4417" gives "kt4417" (#1332).
    """
    names = question_names(text)
    return {word.lower() for word in _WORD_RE.findall(text) if word.lower() in names and _SURE_NAME_RE.match(word)
            and not is_measure(word)} | split_names(text)


def name_finder(question: str) -> Callable[[str, str], bool] | None:
    """A check if a text or a node id has a sure name of ``question`` (#1424). None if the question has no such name.

    A name as the question writes it can have Hangul around it: "AB125" is in "신형AB125는" and not in "AB1250". The other
    forms of a code follow #1332: "AB-125" is in "AB125는" and not in "AB125호". A code with a space has no written form,
    because a space joins any word and number. In an id "_" joins words, so it is a hyphen: "scooter_ab125_2010".
    """
    names = sure_names(question)
    if not names:
        return None
    forms = [code for code in codes(question) if code.sure or not names.isdisjoint(_WORD_RE.findall(code.asked.lower()))]

    written = names - split_names(question) | {code.asked.lower() for code in forms if " " not in code.asked}

    def either(words: Iterable[str]) -> re.Pattern[str]:
        return re.compile(rf"(?<![a-z0-9_])(?:{'|'.join(map(re.escape, words)) or '(?!)'})(?![a-z0-9_])")

    in_text, in_id = either(written), either(name.replace("_", "-") for name in written)

    def has_name(text: str, node_id: str) -> bool:
        words = node_id.replace("_", "-")
        return in_text.search(text.lower()) is not None or in_id.search(words.lower()) is not None or any(
            all(number in where for number in code.digits) and any(code.mentions(where))  # The numbers first: most texts lack them.
            for code in forms for where in (text, words))

    return has_name


WordCounts = tuple[int, Mapping[str, int]]


def code_phrases(question: str, *, mixed: bool = True) -> dict[str, set[tuple[str, ...]]]:
    """The other forms of the codes of ``question`` in the node index (#1332), as phrases: the last word and the words before it.

    The last word has each particle and ending that can follow it. A split code that is a sure name has its own
    form here too, because the search must count the documents with it. ``mixed`` adds ``Code.mixed_forms``.
    """
    before: dict[str, set[tuple[str, ...]]] = {}  # A code has many forms and few last words.
    for code in codes(question):
        for *words, last in (*code.node_forms, *(code.mixed_forms if mixed else []), *([code.node_words] if code.sure else [])):
            before.setdefault(last, set()).add(tuple(words))
    found: dict[str, set[tuple[str, ...]]] = {}
    for last, phrases in before.items():
        for form in code_ends(last):
            found[form] = found[form] | phrases if form in found else phrases
    return found


def code_ends(last: str) -> list[str]:
    """``word_forms`` of the last word of a code. An ending can follow its number too, as nothing else is before it ("KT-4417입니다")."""
    return [*word_forms(last), *((last + ending for ending in (*_NAME_ENDINGS, *code_particles(last))) if last.replace("_", "").isdecimal() else ())]


class WordHits(list[Any]):
    """The hits of a word search, with what the search counted in the requested packs (#1305).

    ``counts`` is ``(documents, {term of the question: documents with it})``. A term that no
    document has can be absent. The reranker weighs the words of the question with it. A plain
    list has no counts, so each word then has the same weight.

    ``absent_names`` has the names of the question, in lower case, that no document has, alone or
    in a form that the search counts (#1302). It is None when the search cannot tell. A search
    without a hit can still have counted the names.

    #1322: ``more`` has the hits behind the limit with a rare sure name, best first. ``common_names`` has the sure names that are not rare in the requested packs.
    A search that cannot count has neither.
    """

    counts: WordCounts = (0, {})
    absent_names: frozenset[str] | None = None
    more: Sequence[Any] = ()
    common_names: frozenset[str] = frozenset()

    def __init__(
        self, hits: Iterable[Any] = (), counts: WordCounts = (0, {}), absent_names: frozenset[str] | None = None,
        more: Sequence[Any] = (), common_names: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(hits)
        self.counts, self.absent_names, self.more, self.common_names = counts, absent_names, more, common_names

    def changed(self, change: Callable[[Sequence[Any]], list[Any]]) -> WordHits:
        """The same search after ``change`` of its hits and of ``more``."""
        return WordHits(change(self), self.counts, self.absent_names, change(self.more), self.common_names)


class Form(NamedTuple):
    """Another form of a name (#1062) or of a Hangul word (#1154) of the question.

    A document gets one share for a name or a word: the largest one of the name
    alone, the best reading, and the best joined form plus the fragments
    (``bm25.add_up``).
    """

    name: str
    weight: float
    joined: bool     # the name with a particle, or the ASCII part of the word; False is a fragment
    reading: bool = False  # the word without a particle
    other: bool = False    # "250kg은" for "250kg이면": it counts when no document has the written word (#1379, ``bm25.query_idf``)


def query_terms(text: str) -> tuple[list[str], dict[str, Form]]:
    """``tokenize`` for a QUERY. The second value holds the terms that are other forms of a name or a word.

    A name with a particle ("ZX90R에서") counts as the name, as it does without
    the particle. Its other forms find the documents that write the name only
    with Hangul after it: the name with each common particle or ending, and the fragments
    of the name. They count less than the name (``query_idf``), so a similar
    name, which has some of the fragments, stays below the name. A name of two
    or three characters is a fragment itself and needs only the joined form
    that the question has.

    A name with another ending ("250kg이면", #1379) stays one word, because the ending can be a part of it
    ("A4면"). It is a form of itself, not one of ``tokens``, because a document with it gets a share for the name too.
    The joined forms of the name are forms of that word when no document has the word itself.

    A name without a particle gets the joined forms too, when the question has
    Hangul (#1063). In a question without Hangul only a sure name gets them
    (``sure_names``, #1331): "KT4417 error" finds "KT4417은". Its other words stay
    as ``tokenize`` gives them. Else each would cost a search for each particle. The
    last word of a code gets the forms in each question (#1332): "KT-4417" finds "KT-4417은".

    ``tokenize`` counts each piece of a Hangul word as a word, so one common
    verb would have the weight of four to six words (#1154). Here the pieces are
    other forms of the word: its readings without a particle (``_stems``), its
    ASCII words ("LG전자"), and its pieces of two characters. A document with a
    piece of three characters has the two in it too, except in a number, which
    has no pieces in the index. So the same documents are found. One piece
    weighs ``2 * FRAGMENTS_WEIGHT / (pieces + 1)``, which is one part in as many
    as the word has characters, unless a piece repeats. So all the pieces
    together stay below the word. A form that two words or names have is a form
    of neither: it counts on its own, with the larger weight. Else the order of
    the words in the question would change the ranking.

    Never use this function for documents: the stored index holds ``tokenize``
    output.
    """
    sure = sure_names(text)  # A capital can make a name sure.
    text = text.lower()
    last = {word for code in codes(text) if len(word := code.node_words[-1]) > 3}  # The index has a shorter one as a piece.
    tokens: list[str] = []
    forms: dict[str, Form] = {}
    korean = HANGUL_RE.search(text)
    ended = names_before_words(text)
    named = {name or token for token, name in words_and_names(text)}  # These bring their own forms.

    def add(term: str, form: Form) -> None:
        other = forms.setdefault(term, form)
        if other.name != form.name:
            forms[term] = Form(term, max(other.weight, form.weight), False)

    def add_ended(token: str, name: str) -> None:
        """Add the word of a name and an ending, the word with a particle, and the name with one (#1379)."""
        add(token, Form(token, 1 + OTHER_WEIGHT, False))  # A document with the word has the name too.
        if len(token) > 3:
            stem = _stems(token)[-1]  # "10kw용" for "10kw용은"
            for particle in _COMMON_PARTICLES:
                add(stem + particle, Form(token, JOINED_WEIGHT, True))
        if name.isdecimal():  # The number of a code: "4417" in "4417인데".
            add(name, Form(token, JOINED_WEIGHT, True, other=True))
        if len(name) > 3 and name not in named:
            for form in _joined(name):
                add(form, Form(token, JOINED_WEIGHT, True, other=True))
        named.add(name)

    for token, name in words_and_names(text):
        if name is None:
            words = tokenize(token)
            parts = _ASCII_PART_RE.findall(token) if HANGUL_RE.search(token) else []
            if token in ended:
                add_ended(token, ended[token])
            else:
                tokens.append(token)
            for part in parts:
                add(part, Form(token, JOINED_WEIGHT, True))
            pieces = {w for w in words if len(w) == 2 or len(w) == 3 and not HANGUL_RE.search(w)}
            if pieces:
                for stem in _stems(token)[1:]:
                    add(stem, Form(token, JOINED_WEIGHT, True, reading=True))
            for piece in pieces:
                add(piece, Form(token, 2 * FRAGMENTS_WEIGHT / (len(pieces) + 1), False))
            if token in last or (korean or token in sure) and len(token) > 3 and _ASCII_PART_RE.fullmatch(token):
                # Documents can hold the name only with a particle ("JSON을").
                for form in _joined(token):
                    add(form, Form(token, JOINED_WEIGHT, True))
            continue
        tokens.append(name)
        add(token, Form(name, JOINED_WEIGHT, True))
        if len(name) > 3:
            for form in _joined(name):
                add(form, Form(name, JOINED_WEIGHT, True))
            fragments = {name[i:i + n] for n in (2, 3) for i in range(len(name) - n + 1)}
            for fragment in fragments:
                add(fragment, Form(name, FRAGMENTS_WEIGHT / len(fragments), False))
    # The article is a word of its own in "제38조제1항" (#1369). In "제38조는" and "제38조의2에서" it is a reading of the word.
    # "별표1" is not added: the index has it as a piece of "별표12" too, so the wrong annexes would get the points.
    for article in (each for each in index_words(text) if " " not in each and (each.startswith("제") or len(each) > 3)):
        words = [t for t in tokens if t.startswith(article) and can_follow(article, t[len(article):])]
        for word in words:
            add(article, Form(word, JOINED_WEIGHT, True, reading=True))
        if not words:
            tokens.append(article)
    # A word that the question also has on its own is not a form.
    for token in tokens:
        forms.pop(token, None)
    return tokens + sorted(forms), forms


# Canonical relation-cue set. Widens vector/bm25/graph limits and graph_depth
# in query.py, and boosts graph/keyword sources during rerank.py's rerank —
# both consumers share this single word list (see module note above).
RELATION_CUES = (
    "why",
    "reason",
    "rationale",
    "change",
    "revision",
    "background",
    "cannot",
    "because",
    "applicable",
    "risk",
    "law",
    "regulation",
    "이유",
    "변경",
    "개정",
    "배경",
    "불가",
    "불가능",
    "위험",
    "법규",
    "조합",
    "관계",
    "연결",
)

# Back-compat aliases for the existing per-module import names.
QUERY_RELATION_CUES = RELATION_CUES

# query.py: additionally widens graph_depth up to 3 for multi-hop questions.
QUERY_MULTIHOP_CUES = (
    "connect",
    "relationship",
    "multi",
    "chain",
    "cause",
    "effect",
    "연결",
    "관계",
    "원인",
    "영향",
    "단계",
    "구분",
)

RERANK_RELATION_CUES = RELATION_CUES

# 낱말을 이루는 영문 글자(악센트 글자와 따로 적은 악센트 포함)와 숫자. 붙은 한글과 기호는 낱말을 나눈다("law는").
_LETTERS = r"A-Za-z0-9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f\u0300-\u036f\u1e00-\u1eff"
_CUE_WORD_RE = re.compile(rf"[{_LETTERS}_]+")
# 단서로 시작하지만 뜻이 다른 낱말. "law"만 짧아서 "lawn"이나 사람 이름의 앞머리와 겹치므로 이어질 말을 정한다.
_NOT_CUE_RE = re.compile(r"law(?!s?$|ful|less|giv|break|mak|suit|yer)|changeling|connecticut|causeway|chainsaw")


def _is_word(cue: str, text: str, lowered: str) -> bool:
    # 뒤보기는 "openclaw"가 많은 글을 빨리 지나가게 할 뿐이다. 앞의 경계는 아래에서 정한다.
    for hit in re.finditer(rf"{cue}(?<![{_LETTERS}]{cue})", lowered):
        before = hit.start()
        while before and text[before - 1] == "_":
            before -= 1
        if _CUE_WORD_RE.match(text[before - 1:before]):  # "claim_law"는 이름이고, 강조한 "_law_"는 낱말이다.
            continue
        word = _CUE_WORD_RE.match(text, hit.start())[0].rstrip("_")  # type: ignore[index]
        if not _SURE_NAME_RE.match(word) and not _NOT_CUE_RE.match(word.lower()):
            return True
    return False


def found_cues(text: str, cues: Sequence[str]) -> list[str]:
    """``cues`` 가운데 ``text``에 있는 단서(#1436). 질문의 판정과 결과의 가산이 함께 쓴다.

    한글 단서는 조사와 복합어가 붙으므로 어디에 있어도 맞는다. 영문 단서는 낱말의 처음에서만 맞고 뒤는 이어져도
    된다("changes"). 그래서 "openclaw"는 "law"가 아니다. 이름("change_log", "riskScore")은 물은 대상이므로 보지 않는다.
    결과의 글은 길이에 상한이 없어 온 글을 낱말로 나누지 않고 단서가 있는 자리만 본다.
    """
    lowered = text.replace("İ", "i").lower()  # 이 글자만 소문자가 두 글자라 뒤의 자리가 밀린다.
    return [cue for cue in cues if cue in lowered and (not cue.isascii() or _is_word(cue, text, lowered))]
