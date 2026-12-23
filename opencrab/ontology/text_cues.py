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
# "만"과 "도"는 숫자 뒤에서 단위로도 쓰이므로("100만", "360도") 다른 조사 뒤에 올 때만 조사로 본다.
_NAME_AND_PARTICLE_RE = re.compile(
    r"(?<!\w)([A-Za-z0-9_]+)"
    r"(?:에게서|에게|에서|에|으로|로|이랑|랑|이나|나|이란|란|부터|까지|처럼|보다|마다|와|과|은|는|이|가|을|를|의)"
    r"(?:는|도|의|만)?(?!\w)"
)
# 한글과 붙은 영문 낱말. 다른 글자와 붙은 조각("café는"의 "caf")은 낱말이 아니다.
_ASCII_PART_RE = re.compile(r"(?<![^\W가-힣])(?=\w*[a-z])[a-z0-9_]{2,}(?![^\W가-힣])")


def names_before_particles(text: str) -> list[str]:
    """Return each ASCII word of a QUERY that a Korean particle follows directly.

    The whole token must be the word and the particle. "LG전자" and "360도"
    are other names, so they give nothing. The case stays as written.
    """
    return _NAME_AND_PARTICLE_RE.findall(text)


def without_particles(text: str) -> str:
    """Return ``text`` with only the names that ``names_before_particles`` finds."""
    return _NAME_AND_PARTICLE_RE.sub(r"\1", text)


def query_tokens(text: str) -> list[str]:
    """``tokenize`` for a QUERY: also the ASCII words that are joined to Hangul.

    A name with a particle ("ZX90R에서") gives the token, the fragments of the
    name and the name itself. The fragments find documents that write the name
    only in a joined form. A similar name shares almost all of them, so the name
    is repeated once more than their number. The fragments of the particle are
    left out: they match every document that uses the same particle.

    Hangul that is not a particle can be a part of the name ("LG전자"). Such a
    token keeps its fragments, and its ASCII words are added once.

    Never use this function for documents: the stored index holds ``tokenize``
    output.
    """
    tokens: list[str] = []
    for token in re.sub(r"[^\w\s]", " ", text.lower()).split():
        joined = _NAME_AND_PARTICLE_RE.fullmatch(token)
        if joined:
            name = joined.group(1)
            fragments = [name[i:i + n] for n in (2, 3) if n < len(name) for i in range(len(name) - n + 1)]
            tokens += [token, *fragments, *[name] * (len(fragments) + 1)]
        else:
            tokens += tokenize(token)
            if HANGUL_RE.search(token):
                tokens += _ASCII_PART_RE.findall(token)
    return tokens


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
