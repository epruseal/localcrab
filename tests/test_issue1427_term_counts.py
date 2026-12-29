"""글을 모두 나누지 않고 센 길이와 낱말의 수가 ``tokenize``에서 센 것과 같다(#1427)."""

import random
from collections import Counter

import pytest

from opencrab.ontology import reranker
from opencrab.ontology.bm25 import bm25_score, name_slots, query_idf
from opencrab.ontology.code_spell import as_asked
from opencrab.ontology.text_cues import count_terms, query_terms, tokenize
from opencrab.stores import _node_bm25_sqlite as nbm

# 전각, 자모, 합성 문자, 대문자가 두 글자로 바뀌는 글자, 줄 구분자, 널 문자, 이모지, 결합 문자를 섞는다.
_CHARS = "가나다라힣ㄱㅏ\u1100\u1161\u11a8abZ09_-.,/ \t\n\r\x00\x1c\x1f\x85\u00a0\u2028\u3000ＡＢ１İßﬀéé\u0301\u200d😀漢豈"
_WORDS = ["steel", "KT-4417", "KT4417", "밸브의", "설계변경은", "설계변경", "250kg이면", "제38조의2제1항", "가" * 400, "a" * 1100, "b" * 1024, "펌프" * 3]


def _text(rng):
    parts = [rng.choice(_WORDS) if rng.random() < 0.4 else "".join(rng.choices(_CHARS, k=rng.randint(1, 9)))
             for _ in range(rng.randint(0, 30))]
    return rng.choice(["", " ", "\n"]).join(parts)


@pytest.mark.parametrize("seed", range(8))
def test_the_counts_are_those_of_tokenize(seed):
    rng = random.Random(seed)
    for _ in range(300):
        text = _text(rng)
        for stored in (str, nbm.fts_term):
            terms = [stored(term) for term in tokenize(text)]
            whole = Counter(terms)
            assert count_terms(text, stored=stored) == (len(terms), whole)
            want = {*rng.sample(sorted(whole), min(len(whole), rng.randint(0, 5))), "없는말"}
            assert count_terms(text, want, stored) == (len(terms), Counter({t: n for t, n in whole.items() if t in want}))


def test_the_node_counts_are_those_of_the_stored_terms():
    node = {"space": "claim", "node_id": "n1", "node_type": "Note", "properties": {"text": "설계변경은 " * 3 + "a" * 1100 + " steel steel"}}
    for limit in (None, 9):
        terms = nbm.node_terms(node, limit)
        want = {*terms[::2], "없는말"}
        assert nbm._node_counts(node, limit, want) == (len(terms), Counter(t for t in terms if t in want))


@pytest.mark.parametrize("question", ["KT4417 steel", "KT-4417 설계변경", "250kg이면 밸브", "펌프 steel", "제38조의2 설계변경은", "steel " * 3, "가" * 400])
def test_the_rerank_scores_keep_every_bit(question):
    rng = random.Random(question)
    for size in (0, 1, 12):
        for counts in ((0, {}), (500, {term: rng.randint(0, 40) for term in query_terms(question)[0]})):
            texts = {f"n{i}": _text(rng) + " " + rng.choice([question, "250kg은", "KT 4417", ""]) + " x" * rng.choice([0, 3000]) for i in range(size)}
            terms, forms = query_terms(question)
            words = {key: tokenize(as_asked(question, text[:reranker._CROSS_CHARS])) for key, text in texts.items()}
            idf = query_idf(counts[0], {term: counts[1].get(term, 0) for term in terms}, forms, set().union(*words.values()))
            mean, slots = sum(map(len, words.values())) / max(len(words), 1), name_slots(forms)
            scores = {key: bm25_score(terms, Counter(own), idf, len(own), mean, slots) for key, own in words.items()}
            best, ideal = max(scores.values(), default=0.0), bm25_score(terms, Counter(terms), idf, mean, mean, slots)
            got = reranker._cross_scores(question, texts, counts)
            assert dict(got) == {key: score / (best or 1.0) for key, score in scores.items()}
            assert got.cover == (min(1.0, best / ideal) if ideal else 0.0)
