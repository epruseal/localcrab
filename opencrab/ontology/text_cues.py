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
``RELATION_CUES`` tuple; both names are now aliases of it.
"""

from __future__ import annotations

import re
from typing import NamedTuple

HANGUL_RE = re.compile(r"[가-힣]")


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


# 질의에만 쓰는 규칙(#1062). "ZX90R에서"는 문서의 낱말 "zx90r"과 다른 낱말이 된다. 색인은 ``tokenize``로 만들므로
# 그 함수를 고치면 색인을 다시 만들어야 한다. 그래서 질의를 나누는 쪽에서 이름을 더한다.
# 이름은 하이픈과 점으로 이은 코드까지 한 덩어리로 보고, 영문 글자가 있는 두 글자 이상만 센다. 숫자만 있으면 조사와 단위를
# 가를 수 없다("3과", "360도", "2024부터").
_NAME_AND_PARTICLE_RE = re.compile(
    r"(?<!\w)(?<![A-Za-z0-9_][.-])(?=[0-9_.-]{0,64}[A-Za-z])(?=[A-Za-z0-9_.-]{2})"
    r"((?:[A-Za-z0-9_]+[.-])*([A-Za-z0-9_]+))"
    r"(?:에게서|에게|에서|에|으로서|으로써|으로|로서|로써|로|이랑|랑|이나|나|이라는|라는|이라고|라고|이란|란|이며|하고"
    r"|부터|까지|처럼|보다|마다|와|과|은|는|이|가|을|를|의|도|만|인)"
    r"(?:부터|까지|는|은|도|만|의|을|이)?(?!\w)"
)
# 한글과 붙은 영문 낱말. 다른 글자와 붙은 조각("café는"의 "caf")은 낱말이 아니다.
_ASCII_PART_RE = re.compile(r"(?<![^\W가-힣])(?=[0-9_]*[a-z])[a-z0-9_]{2,}(?![^\W가-힣])")
# 이름의 다른 꼴이 이름 하나에 견주어 갖는 몫. 조각은 모두 합쳐서 센다. 붙은 꼴은 여럿이어도 큰 것 하나만 센다(``Form``).
# 0.7은 재서 정했다. 0.5면 이름이 붙은 꼴로 한 번 적힌 정답이 비슷한 이름의 문서에 지고, 1.0이면 이름을 여러 조사와 함께
# 적은 문서가 질의의 나머지 낱말이 맞는 문서를 이긴다.
FRAGMENTS_WEIGHT = 0.5
JOINED_WEIGHT = 0.7
# 문서가 이름 뒤에 흔히 붙이는 조사. 질의의 조사와 달라도 같은 이름이다.
_COMMON_PARTICLES = ("은", "는", "이", "가", "을", "를", "의", "에", "로", "으로", "와", "과", "도", "만", "에서",
                     "에는", "에서는", "까지", "부터", "처럼", "보다", "라는", "이라는", "이란", "란", "이나", "나")


def words_and_names(text: str) -> list[tuple[str, str | None]]:
    """Return each ``\\w+`` token of a QUERY, with the ASCII name in it when a Korean particle follows the name.

    "ABC-1234에서 측정" gives ``("ABC", None)``, ``("1234에서", "1234")`` and
    ``("측정", None)``. Hangul that is not a particle can be a part of the name,
    so "LG전자" has no name. A number alone has none either.
    """
    names = {m.start(2): m.group(2) for m in _NAME_AND_PARTICLE_RE.finditer(text)}
    return [(m.group(), names.get(m.start())) for m in re.finditer(r"\w+", text)]


def without_particles(text: str) -> str:
    """Return ``text`` without the particles that ``words_and_names`` finds."""
    return _NAME_AND_PARTICLE_RE.sub(r"\1", text)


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
    of the question, so it is not here. A number joined to Hangul is a quantity or a date, not a name.
    """
    found: set[str] = set()
    for token, name in words_and_names(text.lower()):
        found.update([name] if name else _ASCII_PART_RE.findall(token) if HANGUL_RE.search(token) else [token])
    return {word for word in found if is_name(word)}


class Form(NamedTuple):
    """Another form of a name of the question (#1062).

    A document gets one share for a name: the larger one of the name alone, and
    the best joined form plus the fragments (``bm25.add_up``).
    """

    name: str
    weight: float
    joined: bool     # the name with a particle; False is a fragment of the name


def query_terms(text: str) -> tuple[list[str], dict[str, Form]]:
    """``tokenize`` for a QUERY. The second value holds the terms that are other forms of a name.

    A name with a particle ("ZX90R에서") counts as the name, as it does without
    the particle. Its other forms find the documents that write the name only
    with Hangul after it: the name with each common particle, and the fragments
    of the name. They count less than the name (``query_idf``), so a similar
    name, which has some of the fragments, stays below the name. A name of two
    or three characters is a fragment itself and needs only the joined form
    that the question has.

    Hangul that is not a particle can be a part of the name ("LG전자"). Such a
    token keeps the ``tokenize`` output, and its ASCII words are added.

    Never use this function for documents: the stored index holds ``tokenize``
    output.
    """
    text = text.lower()
    tokens: list[str] = []
    forms: dict[str, Form] = {}
    for token, name in words_and_names(text):
        if name is None:
            tokens += tokenize(token)
            if HANGUL_RE.search(token):
                tokens += _ASCII_PART_RE.findall(token)
            continue
        tokens.append(name)
        forms[token] = Form(name, JOINED_WEIGHT, True)
        if len(name) > 3:
            forms.update((name + particle, Form(name, JOINED_WEIGHT, True)) for particle in _COMMON_PARTICLES)
            fragments = {name[i:i + n] for n in (2, 3) for i in range(len(name) - n + 1)}
            for fragment in fragments:
                forms.setdefault(fragment, Form(name, FRAGMENTS_WEIGHT / len(fragments), False))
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
