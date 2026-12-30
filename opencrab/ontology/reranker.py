"""
Result Reranker — score-fusion and BM25-based cross-reranking.

Takes a mixed list of QueryResult objects (from vector + BM25 + graph sources)
and produces a unified ranking using reciprocal rank fusion (RRF) as the
primary method, with an optional BM25 cross-score pass for text-heavy queries.

Approach:
  - Reciprocal Rank Fusion (RRF): robust, parameter-free, handles multiple
    result lists without needing to normalise scores across different scales.
  - BM25 cross-score: when the original query text is available, additionally
    scores each result's text against the query using in-memory BM25.
  - Final score = alpha * rrf_score + (1-alpha) * bm25_cross_score
  - English prose (#1373): for a question in Korean, an English text gets a part of the word score that it cannot have.
  - Similarity (#1258): ``mix_similarity`` then takes a weighted mean of that score and the cosine
    similarity of each result to the question. The similarity weight rises from 1 to 7 as word coverage falls (#1338, #1432).
  - Language (#1314): ``by_similarity`` then places the Korean texts for a question without Hangul.
  - Name (#1292): ``raise_named`` then raises the result whose name is nearly the question.
  - Identifier (#1322): ``raise_sure`` then raises the results that hold a rare sure name of the question.

RRF constant k=60 (standard, prevents high-rank docs dominating).
"""

from __future__ import annotations

import logging
import math
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator, Mapping
from statistics import median
from typing import Any

from opencrab.common.provenance import text_properties
from opencrab.observability.search_trace import observed
from opencrab.ontology.bm25 import bm25_score, name_slots, query_idf
from opencrab.ontology.code_spell import as_asked, named_codes
from opencrab.ontology.text_cues import HANGUL_RE, WordCounts, count_terms, found_cues
from opencrab.ontology.text_cues import RELATION_CUES as _RELATION_CUES
from opencrab.ontology.text_cues import query_terms as _query_terms

logger = logging.getLogger(__name__)

_RRF_K = 60
_ALPHA = 0.5   # weight for RRF vs BM25 cross-score (#1305)
# #1257: the cross score reads only this many first characters of a text. The time to tokenise
# follows the length, and the texts of a query have no limit. The answer keeps the whole text.
_CROSS_CHARS = 4000
# #1338: the similarity weighs this much more than 1 when no text has a word of the question (#1432).
_NO_WORDS = 6
# #1373: an English text gets at most this part of the word score that a question in Korean cannot give it.
_ENGLISH_SHARE = 0.5
# #1373: a text is English prose when it has this many different words of the list below, and for
# each Hangul letter at least ten Latin ones. A list of names, a table or a log has fewer of them.
_PROSE_WORDS = 5
_FUNCTION_WORDS = frozenset(
    "the of and to in is are was were for with that this by from as on at or be it an not which their can".split())
_LATIN_NAME_RE = re.compile(r"(?<![a-z0-9])[a-z][a-z0-9]+")
# #1292: a name must be more alike to the question than this to raise its result.
_ALIKE = 0.5
# #1292: this many results of one pack with one name are records of one thing, not the thing itself.
_COMMON_NAME = 3
# #1322: a result with a rare sure name of the question gets this much more.
_SURE_NAME = 0.3
_NOT_LETTERS = re.compile(r"[\W_]+")
_LAST_BRACKETS = re.compile(r"\([^()]*\)\s*$")


_SOURCE_WEIGHTS = {
    "keyword": 1.3,  # FTS5 본문 키워드(약어·표준번호·다중어 정확매칭) 강하게 우대
    "bm25": 1.08,
    "vector": 1.0,
    "graph": 0.96,
    "hybrid": 1.0,
}


def _strings(value: Any) -> Iterator[str]:
    """``value`` 안의 키와 값. dict를 통째로 글로 바꾸면 줄바꿈이 ``\\n``으로 적혀 다음 낱말에 붙는다(#1436)."""
    if isinstance(value, Mapping):
        for key, inner in value.items():
            yield str(key)
            yield from _strings(inner)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for inner in value:
            yield from _strings(inner)
    else:
        yield str(value)


def _item_text(item: dict[str, Any]) -> str:
    parts = [str(item.get("text") or "")]
    metadata = item.get("metadata") or {}
    graph_context = item.get("graph_context") or {}
    # edge_endpoints carries raw node ids for provenance only. Leaving it in
    # the haystack would let a parent node's id accidentally match a relation
    # cue and shift ranking — a provenance field must not change scores.
    if "edge_endpoints" in graph_context:
        graph_context = {k: v for k, v in graph_context.items() if k != "edge_endpoints"}
    # The same holds for the origin of the text (#1092).
    metadata = text_properties(metadata)
    try:
        parts.extend(_strings(metadata))
        parts.extend(_strings(graph_context))
    except Exception:
        pass
    return " ".join(parts)


def _intent_boost(cues: list[str], item: dict[str, Any]) -> float:
    """``cues``는 질문에 있는 관계 단서다. 하나도 없으면 가산이 없다."""
    if not cues:
        return 1.0

    source = str(item.get("source") or "hybrid")
    sources = set(item.get("sources") or [source])
    boost = max(_SOURCE_WEIGHTS.get(str(candidate), 1.0) for candidate in sources)
    matched_cues = len(found_cues(_item_text(item), cues))
    if matched_cues:
        boost += min(0.24, matched_cues * 0.08)
    if "graph" in sources:
        boost += 0.12

    return min(boost, 1.35)


def _merge_duplicate(existing: dict[str, Any], item: dict[str, Any]) -> None:
    """Merge duplicate node hits so consensus survives reranking."""
    existing_sources = set(existing.get("sources") or [existing.get("source", "hybrid")])
    existing_sources.add(item.get("source", "hybrid"))
    existing["sources"] = sorted(str(s) for s in existing_sources if s)
    if len(existing["sources"]) > 1:
        existing["source"] = "hybrid"

    existing["score"] = max(float(existing.get("score") or 0.0), float(item.get("score") or 0.0))

    # #482: the fold key of opencrab/ontology/query.py (_FOLD_BODIES) is the
    # set of stored bodies a node collected, so join both sets. The text
    # join below does not change the key.
    if item.get("_fold_bodies"):
        existing["_fold_bodies"] = (
            existing.get("_fold_bodies", frozenset()) | item["_fold_bodies"]
        )

    # This text is for the ranking only. A result shows the texts of its rows and its node (#1068).
    old_text = existing.get("text") or ""
    new_text = item.get("text") or ""
    if new_text and new_text not in old_text:
        existing["text"] = f"{old_text}\n{new_text}".strip()[:4000]

    # #57: leg 병합 순서(vector < bm25 < fts < graph)는 값의 신뢰도와 무관하다.
    # 무조건 update() 하면 후순위 leg 의 falsy 값(빈 문자열, None 등)이 앞선
    # leg 의 truthy 값을 지워 버린다(예: graph leg 의 pack_id="" 가 vector leg 의
    # 유효한 pack_id 를 덮음). 새 값이 falsy 하고 기존 값이 이미 truthy 하면
    # 채택하지 않는다. 그 외(새 값이 truthy 하거나, 기존 값이 falsy 하거나
    # 키가 부재한 경우)는 기존 동작대로 후순위 leg 값을 채택한다.
    metadata = dict(existing.get("metadata") or {})
    for key, value in (item.get("metadata") or {}).items():
        if value or not metadata.get(key):
            metadata[key] = value
    existing["metadata"] = metadata

    if not existing.get("graph_context") and item.get("graph_context"):
        existing["graph_context"] = item["graph_context"]


class _CrossScores(dict[str, float]):
    """The word score of each text, and the ``cover`` of the question by the best one (#1338)."""

    cover = 0.0


class Ranked(list[dict[str, Any]]):
    """The results of ``Reranker.rerank``.

    ``cover`` tells how much of the words of the question the best text has, from 0 to 1 (#1338).
    It is 1 when nobody measured it.
    """

    cover = 1.0


def _cross_scores(query: str, texts: Mapping[str, str], counts: WordCounts) -> _CrossScores:
    """How well the words of each text match the question, as a part of the best text (#1305).

    The function is the one of the node BM25 search, so a rare name counts more than a common
    word, and a word counts once whatever number of its pieces the text has. ``counts`` comes
    from that search. A word that no node has gets the largest weight: a source can have it.
    Without counts each word has the same weight. The mean length is that of ``texts``.
    A text with a code in another form reads as if it had the form of the question (#1332).

    A part of the best text does not tell whether that text is good: a text with one common word
    can be the best one. ``cover`` tells it (#1338). It is the score of the best text as a part of the
    score of a text of the mean length that has each word of the question.
    """
    terms, forms = _query_terms(query)
    if not terms:
        return _CrossScores(dict.fromkeys(texts, 0.0))
    documents, df = counts
    want = {*terms, *forms, *(form.name for form in forms.values())}
    words = {key: count_terms(as_asked(query, text[:_CROSS_CHARS]), want) for key, text in texts.items()}
    idf = query_idf(documents, {term: df.get(term, 0) for term in terms}, forms, set().union(*(own for _length, own in words.values())))
    mean = sum(length for length, _own in words.values()) / max(len(words), 1)
    slots = name_slots(forms)
    scores = {key: bm25_score(terms, own, idf, length, mean, slots) for key, (length, own) in words.items()}
    best = max(scores.values(), default=0.0)
    cross = _CrossScores({key: score / (best or 1.0) for key, score in scores.items()})
    ideal = bm25_score(terms, Counter(terms), idf, mean, mean, slots)
    cross.cover = min(1.0, best / ideal) if ideal else 0.0
    return cross


def _is_english_prose(text: str) -> bool:
    """Whether the text is English sentences (#1373)."""
    words = re.findall("[a-z]+", text.lower())
    return (len(_FUNCTION_WORDS.intersection(words)) >= _PROSE_WORDS
            and 10 * len(HANGUL_RE.findall(text)) <= sum(map(len, words)))


def _has_names(question: str, text: str) -> bool:
    """Whether the text has each Latin word of the question, and each code of it in any form (#1332)."""
    asked = named_codes(question)
    if asked is None:
        return False
    for code in asked:
        question = code.pattern.sub(" ", question)
    words = set(_LATIN_NAME_RE.findall(question.lower()))
    return (not words or words <= set(_LATIN_NAME_RE.findall(text.lower()))) and all(any(code.found(text)) for code in asked)


def _whole_words(text: str) -> str:
    """The first part of the text. The last word goes when the limit can have cut it: "KT-44170" is not "KT-4417"."""
    return text if len(text) < _CROSS_CHARS else "".join((text[:_CROSS_CHARS + 1] + "-").rsplit(None, 1)[:-1])


def _english_scores(
    question: str, texts: Mapping[str, str], result_lists: list[list[dict[str, Any]]], max_rrf: float, cover: float,
    scores: Mapping[str, float],
) -> dict[str, float]:
    """The new ``scores`` of the English texts for a question with Hangul, as if words had found them in part (#1373).

    No Korean word of the question can be in an English text, so a missing word says nothing about it.
    A name in Latin letters can be there, so a text without one of them gets nothing here. Only a
    text of the vector search counts. For each word search that has results without it, it gets
    a share of the score at its place in the vector search. The word score is the same share of its rank score.
    The share is ``_ENGLISH_SHARE``, but not more than the part of the question that the best text does not ``cover``:
    next to a text with each word of the question, an English text has little to make up for. The rank score is
    at most 1, and each search counts for a text once, at its first place: many parts of one long text are not
    many reasons for it.
    The place in the vector search is all that speaks for such a text. So the new score is not more than that of
    any other text before it there. A score of today that is higher stays.
    When no text has a word of the question, there is nothing to make up for: call this only with a ``cover``.
    """
    if not HANGUL_RE.search(question):
        return {}
    share = min(_ENGLISH_SHARE, 1 - cover)
    places: dict[Any, dict[str, int]] = {}
    rrf: dict[str, float] = defaultdict(float)
    for found in result_lists:
        for place, item in enumerate(found, 1):
            own = places.setdefault(item.get("source"), {})
            if (nid := item.get("node_id")) and nid not in own:
                own[nid] = place
                rrf[nid] += 1 / (_RRF_K + place)
    legs = [places[source] for source in ("bm25", "keyword") if source in places]
    most = max(max_rrf, (1 + share * len(legs)) / (_RRF_K + 1))
    raised: dict[str, float] = {}
    ahead = math.inf
    for nid, place in places.get("vector", {}).items():
        if _is_english_prose(text := _whole_words(texts[nid])) and _has_names(question, text):
            missed = share * sum(nid not in leg for leg in legs)
            part = min(1.0, (rrf[nid] + missed / (_RRF_K + place)) / most)
            score = part * (_ALPHA + (1 - _ALPHA) * share) + min(0.1, 0.04 * missed)
            raised[nid] = max(scores[nid], min(ahead, round(score, 4)))
        else:
            ahead = min(ahead, scores[nid])
    return raised


class Reranker:
    """
    Reranks a list of QueryResult dicts using RRF + optional BM25 cross-scoring.

    Input format: list of dicts with keys source, node_id, score, text, metadata.
    (Compatible with QueryResult.to_dict().)
    """

    @observed("rerank")
    def rerank(
        self,
        query: str,
        result_lists: list[list[dict[str, Any]]],
        top_k: int | None = 10,
        use_bm25_cross: bool = True,
        counts: WordCounts = (0, {}),
    ) -> Ranked:
        """
        Merge multiple result lists and rerank using RRF + BM25.

        Parameters
        ----------
        query:
            Original query string.
        result_lists:
            One list per source (e.g. [vector_results, bm25_results, graph_results]).
            Each item must have 'node_id' and optionally 'score', 'text'.
        top_k:
            Number of results to return. None returns every merged result,
            in score order (#482: the query pipeline applies its cap after
            the duplicate-body fold).
        use_bm25_cross:
            If True, supplement RRF with a BM25 cross-score over the first
            ``_CROSS_CHARS`` characters of the result texts.
        counts:
            The document counts of the node BM25 search (``WordHits.counts``), for the
            weights of the words in that cross-score.

        Returns
        -------
        Reranked list of result dicts with added 'rerank_score' field, and the ``cover`` of the question.
        """
        # Collect all unique results keyed by node_id
        all_results: dict[str, dict[str, Any]] = {}
        for results in result_lists:
            for item in results:
                nid = item.get("node_id")
                if not nid:
                    continue
                if nid not in all_results:
                    all_results[nid] = dict(item)
                    all_results[nid]["sources"] = [item.get("source", "hybrid")]
                else:
                    _merge_duplicate(all_results[nid], item)

        if not all_results:
            return Ranked()

        # RRF: accumulate reciprocal rank from each source list
        rrf_scores: dict[str, float] = defaultdict(float)
        for results in result_lists:
            for rank, item in enumerate(results):
                nid = item.get("node_id")
                if nid:
                    rrf_scores[nid] += 1.0 / (_RRF_K + rank + 1)

        # Normalise RRF scores to [0, 1]
        max_rrf = max(rrf_scores.values()) if rrf_scores else 1.0
        if max_rrf == 0:
            max_rrf = 1.0

        # BM25 cross-score (query vs each result's text)
        bm25_cross = _CrossScores()
        if use_bm25_cross:
            texts = {nid: item.get("text") or "" for nid, item in all_results.items()}
            bm25_cross = _cross_scores(query, texts, counts)

        # Final score fusion
        cues = found_cues(query, _RELATION_CUES)
        scores: dict[str, float] = {}
        for nid in all_results:
            rrf = rrf_scores.get(nid, 0.0) / max_rrf
            if use_bm25_cross:
                score = _ALPHA * rrf + (1 - _ALPHA) * bm25_cross[nid]
            else:
                score = rrf
            source_count = len(all_results[nid].get("sources") or [])
            if source_count > 1:
                score += min(0.1, 0.04 * (source_count - 1))
            score *= _intent_boost(cues, all_results[nid])
            scores[nid] = round(score, 4)
        if bm25_cross.cover:
            scores.update(_english_scores(query, texts, result_lists, max_rrf, bm25_cross.cover, scores))

        final = sorted(scores.items(), key=lambda x: x[1], reverse=True)

        output = Ranked()
        if use_bm25_cross:
            output.cover = bm25_cross.cover
        for nid, score in final[:top_k]:
            item = dict(all_results[nid])
            item["rerank_score"] = score
            output.append(item)

        return output


def mix_similarity(
    items: list[dict[str, Any]], similarity: Mapping[str, float], cover: float = 1.0,
) -> list[dict[str, Any]]:
    """Rank the results of ``Reranker.rerank`` again by a mean of their score and their similarity (#1258).

    The ranks of the legs do not tell a result that the vector search nearly found from one that
    is far from the question. ``similarity`` is the cosine similarity to the question by
    ``node_id``. A result without one counts as one in the middle: it gets the median of the others.
    Equal means keep their order. Without any similarity the items come back as they are.

    #1338: ``cover`` (``Ranked.cover``) sets the weight of the similarity. The score weighs 1.
    The similarity weighs 1 at full coverage and 7 at zero coverage (#1432).
    """
    known = [similarity[item["node_id"]] for item in items if item["node_id"] in similarity]
    if not known:
        return items
    middle = median(known)
    weight = 1 + _NO_WORDS * (1 - cover)
    mixed = [((item["rerank_score"] + weight * similarity.get(item["node_id"], middle)) / (1 + weight), item) for item in items]
    mixed.sort(key=lambda pair: pair[0], reverse=True)
    return [{**item, "rerank_score": round(score, 4)} for score, item in mixed]


def _is_korean(text: str) -> bool:
    """Whether more than half of the Hangul and Latin letters in the first part of the text are Hangul."""
    hangul, latin = (len(re.findall(letters, text[:_CROSS_CHARS])) for letters in ("[가-힣]", "[A-Za-z]"))
    return hangul > latin


def by_similarity(items: list[dict[str, Any]], question: str, similarity: Mapping[str, float]) -> list[dict[str, Any]]:
    """Give the Korean texts the place of their similarity, for a question without Hangul (#1314).

    No word of such a question can be in a Korean text, so a missing word says nothing about it.
    A Korean text goes just before the first of the other texts that are not more similar to the
    question, and takes its score. It keeps its own place when that is better. Korean texts at
    one place are in the order of their similarity. A text without a known similarity neither
    moves nor counts. The items are in the order of their ``rerank_score``.
    """
    if HANGUL_RE.search(question):
        return items
    korean = {item["node_id"] for item in items if item["node_id"] in similarity and _is_korean(item.get("text") or "")}
    others = [(place, item) for place, item in enumerate(items) if item["node_id"] in similarity and item["node_id"] not in korean]
    placed = []
    for place, item in enumerate(items):
        if (node_id := item["node_id"]) in korean:
            alike = similarity[node_id]
            passed = next(((at, each) for at, each in others if similarity[each["node_id"]] <= alike), None)
            if passed is not None and passed[0] < place:
                placed.append(((passed[0], 0, -alike), {**item, "rerank_score": passed[1]["rerank_score"]}))
                continue
        placed.append(((place, 1, 0.0), item))
    placed.sort(key=lambda pair: pair[0])
    return [item for _place, item in placed]


def raise_sure(items: list[dict[str, Any]], node_ids: Collection[str]) -> list[dict[str, Any]]:
    """Raise the results that hold a rare sure name of the question by ``_SURE_NAME`` (#1322). Equal scores keep their order."""
    if not node_ids:
        return items
    raised = [{**item, "rerank_score": round(item["rerank_score"] + _SURE_NAME, 4)} if item["node_id"] in node_ids else item
              for item in items]
    return sorted(raised, key=lambda item: item["rerank_score"], reverse=True)


def _letter_pairs(text: str) -> Counter[str]:
    return Counter(first + second for first, second in zip(text, text[1:]))


def raise_named(
    items: list[dict[str, Any]], question: str, bm25_hits: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Raise the result whose name is nearly the question (#1292).

    The ranks of the legs do not tell a clear first hit of BM25 from a narrow one, and the
    text of a source does not hold its title. So a question that is the name of a node can
    leave that node behind. The likeness is the Dice coefficient of the letter pairs, without spaces
    and signs. The names are ``name`` and ``title`` of the BM25 hits, each with or without a last
    part in brackets: the form that is more alike. Only the most alike result gets ``2 * (likeness - 0.5)``: the names of the
    neighbour articles differ by one number, and they are alike too. A name that three results
    of one pack have does not count, and their other names do. Equal scores keep their order.
    Without such a name the items come back as they are. A score can be more than 1.
    """
    asked = _letter_pairs(_NOT_LETTERS.sub("", question.lower()))
    size = asked.total()

    def likeness(name: str) -> float:
        own = len(name) - 1  # the number of its pairs
        if own >= 3 * size or size >= 3 * own:
            return 0.0  # The lengths alone say that it is 0.5 or less. A name has no limit of length.
        return 2 * (_letter_pairs(name) & asked).total() / (size + own)

    def best(name: str) -> str:
        return max((_NOT_LETTERS.sub("", each.lower()) for each in (name, _LAST_BRACKETS.sub("", name))), key=likeness)

    named: dict[str, set[tuple[Any, str]]] = {}
    for hit in bm25_hits:
        props = hit.get("properties") or {}
        pack = hit.get("pack_id") or props.get("pack_id")
        names = {(pack, best(name)) for name in (props.get("name"), props.get("title")) if isinstance(name, str)}
        if names:
            named.setdefault(hit["node_id"], names)
    shared = Counter(name for names in named.values() for name in names)
    alike = {
        node_id: max((likeness(name[1]) for name in names if shared[name] < _COMMON_NAME), default=0.0)
        for node_id, names in named.items()
    }
    top = max(alike.values(), default=0.0)
    if top <= _ALIKE:
        return items
    raised = [
        {**item, "rerank_score": round(item["rerank_score"] + 2 * (top - _ALIKE), 4)}
        if alike.get(item["node_id"]) == top else item
        for item in items
    ]
    return sorted(raised, key=lambda item: item["rerank_score"], reverse=True)
