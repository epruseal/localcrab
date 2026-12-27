"""#1062: 영문이나 코드에 조사가 붙은 질의도 그 낱말이 적힌 문서를 찾는다.

색인을 만드는 ``tokenize``는 그대로 두고 질의를 나누는 쪽만 고친다. 자료는 지어낸 것이다. 두 가지를 함께 본다.
이름이 답인 질의에서는 한 글자만 다른 이름에 조사가 붙은 문서가 이기지 못해야 한다. 이름이 곁가지인 질의에서는
이름만 적힌 문서가 나머지 낱말이 맞는 문서를 이기지 못해야 한다.
"""

from __future__ import annotations

import random
import re
import sqlite3
import time

import pytest

from opencrab.ontology.bm25 import BM25Index, bm25_idf, bm25_score, name_slots, query_idf
from opencrab.ontology.pack_registry import (
    PackInfo,
    score_pack,
    score_packs,
)
from opencrab.ontology.reranker import Reranker, _cross_scores
from opencrab.ontology.text_cues import (
    FRAGMENTS_WEIGHT,
    JOINED_WEIGHT,
    Form,
    query_terms,
    tokenize,
    without_particles,
    words_and_names,
)
from opencrab.stores import _node_bm25_prune as prune
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores._source_fts_rank import phrases
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.test_doc_store_equivalence import pg_store as pg_store  # noqa: PLC0414  (고정물이다)

NAMES = ["ZX90R", "QNTAL", "ABC-1234", "ZX-4", "my_code"]
needs_node_bm25 = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                                     reason="FTS5 contentless_delete needs SQLite 3.43 or newer")


# ---------------------------------------------------------------------------
# 나누는 규칙
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text,names,bare", [
    ("ZX90R에서 각 문자가 뜻하는 것", ["ZX90R"], "ZX90R 각 문자가 뜻하는 것"),
    ("QNTAL을 쓰는 법과 zx90r의 차이", ["QNTAL", "zx90r"], "QNTAL 쓰는 법과 zx90r 차이"),
    ("ABC-1234에서는, my_code를", ["1234", "my_code"], "ABC-1234, my_code"),
    ("ZX-4는 v2.1은 3M의 신형-ZX90R이", ["4", "1", "3M", "ZX90R"], "ZX-4 v2.1 3M 신형-ZX90R"),
    ("ZX90R도 ZX90R만 ZX90R에서도 ZX90R로부터 ZX90R이라는", ["ZX90R"] * 5, "ZX90R ZX90R ZX90R ZX90R ZX90R"),
    # 조사가 아닌 말이 붙으면 다른 이름이다.
    ("LG전자 GM대우 ZX90R용 ZX90R의미 신형ZX90R에서", [], None),
    # 숫자만 있으면 조사와 단위를 가를 수 없다. 글자 하나는 이름으로 보지 않는다.
    ("3과 360도 100만 2024부터 2026년 제23조의2에서 3.5는 C는 _에서", [], None),
    # 다른 글자와 붙은 조각은 낱말이 아니다.
    ("café에서 naïve는 별자리를 하하ㅋㅋ", [], None),
    ("ZX90R manual, page 3", [], None),
    ("", [], None),
])
def test_words_and_names(text, names, bare):
    pairs = words_and_names(text)
    assert [token for token, _name in pairs] == re.findall(r"\w+", text)
    assert [name for _token, name in pairs if name] == names
    assert all(token.startswith(name) and token != name for token, name in pairs if name)
    assert without_particles(text) == (text if bare is None else bare)


def _old_tokenize(text: str) -> list[str]:
    """이 변경 앞의 ``tokenize``를 그대로 옮긴 것."""
    text = re.sub(r"[^\w\s]", " ", text.lower())
    tokens: list[str] = []
    for token in text.split():
        tokens.append(token)
        if re.search(r"[가-힣]", token) and len(token) >= 3:
            for n in (2, 3):
                tokens.extend(token[i:i + n] for i in range(0, len(token) - n + 1))
    return tokens


def test_the_index_side_does_not_change():
    """색인에 든 낱말이 바뀌면 배포만으로 적용할 수 없다."""
    assert tokenize("ZX90R에서") == [
        "zx90r에서", "zx", "x9", "90", "0r", "r에", "에서", "zx9", "x90", "90r", "0r에", "r에서"]
    rng = random.Random(1062)
    letters = "aZ9_-. 가에서는조é한ㅋ,\n"
    for _ in range(2000):
        text = "".join(rng.choice(letters) for _ in range(rng.randrange(0, 30)))
        assert tokenize(text) == _old_tokenize(text)
    assert nbm.FORMAT == "1"
    node = {"node_id": "n", "node_type": "T", "properties": {"text": "ZX90R에서"}}
    assert "zx90r" not in " ".join(nbm.node_terms(node, None)).split()


@pytest.mark.parametrize("text", ["건축 설계의 변경 이유", "JSON manual page 3", "제23조의2 2026년 개정", "혈자리를 찾는다", ""])
def test_queries_without_a_joined_word_count_each_word_once(text):
    """한글 낱말의 다른 꼴은 조각과 조사를 뗀 꼴뿐이다(#1154)."""
    terms, forms = query_terms(text)
    words = re.findall(r"\w+", text.lower())
    assert [t for t in terms if t not in forms] == words
    assert all(form.name in words and (form.reading or not form.joined) for form in forms.values())
    assert [w.token for w in phrases(text)] == re.findall(r"\w+", text)


@pytest.mark.parametrize("text,tokens", [
    ("ZX90R에서", ["zx90r"]),
    ("ABC-1234에서 측정", ["abc", "1234", "측정"]),
    # 조사가 아닌 말이 붙은 낱말은 온 낱말이 한 몫이다. 영문 부분과 조각은 그 낱말의 다른 꼴이다(#1154).
    ("LG전자", ["lg전자"]),
    ("신형ZX90R", ["신형zx90r"]),
    ("2026년형LG전자", ["2026년형lg전자"]),
    ("2026년 café에서 T맵", ["2026년", "café에서", "t맵"]),
])
def test_the_words_that_count_in_full(text, tokens):
    terms, forms = query_terms(text)
    assert [t for t in terms if t not in forms] == tokens
    assert not set(tokens) & set(forms)


def test_the_other_forms_of_a_name():
    """조사가 붙은 낱말은 하나마다, 조각은 모두 합쳐서 이름보다 가볍다."""
    terms, forms = query_terms("ZX90R에서")
    assert terms == ["zx90r", *sorted(forms)]
    assert {form.name for form in forms.values()} == {"zx90r"}
    fragments = {t: form.weight for t, form in forms.items() if not form.joined}
    assert set(fragments) == {"zx", "x9", "90", "0r", "zx9", "x90", "90r"}
    assert sum(fragments.values()) == pytest.approx(FRAGMENTS_WEIGHT)
    joined = set(forms) - set(fragments)
    assert {"zx90r에서", "zx90r은", "zx90r의"} <= joined
    assert all(t.startswith("zx90r") and forms[t].weight == JOINED_WEIGHT for t in joined)
    # 조사의 조각("에서")은 같은 조사를 쓴 모든 문서와 맞으므로 없다.
    assert not {"에서", "r에", "r에서"} & set(forms)
    # 두세 글자 이름은 색인에 조각으로 들어 있어 다른 꼴이 필요 없다.
    assert query_terms("RX7에서") == (["rx7", "rx7에서"], {"rx7에서": Form("rx7", JOINED_WEIGHT, True)})
    # 질의에 따로 있는 낱말은 온전히 센다.
    assert "90" not in query_terms("ZX90R에서 90 번")[1]
    # 같은 글자라도 앞의 낱말에는 이름이 없다.
    assert words_and_names("360도 ABC-360도") == [("360도", None), ("ABC", None), ("360도", "360")]
    terms, forms = query_terms("360도 ABC-360도")
    assert terms[0] == "360도" and "360" in terms and "360도" not in forms


def test_a_form_never_says_more_than_the_name():
    forms = {"zx90r은": Form("zx90r", 0.7, True)}
    common = query_idf(100, {"zx90r": 40, "zx90r은": 1, "표기": 3}, forms)
    assert common == {"zx90r": bm25_idf(100, 40), "zx90r은": 0.7 * bm25_idf(100, 40), "표기": bm25_idf(100, 3)}
    only_joined = query_idf(100, {"zx90r은": 1}, forms)
    assert only_joined == {"zx90r은": 0.7 * bm25_idf(100, 1)}


def test_long_questions_stay_linear():
    """겹쳐 되짚는 정규식은 이 길이에서 몇 초가 걸린다."""
    started = time.perf_counter()
    for text in ("가" * 20_000, "1-" * 10_000, "1--" * 30_000, "a_" * 10_000 + "é", "12" * 10_000 + "가", "A-" * 10_000 + "는"):
        query_terms(text)
        without_particles(text)
    assert time.perf_counter() - started < 5


# ---------------------------------------------------------------------------
# 검색
# ---------------------------------------------------------------------------


def _similar(name: str, i: int) -> str:
    """이름의 첫 글자부터 차례로 한 자리만 다른 이름."""
    at = [k for k, c in enumerate(name) if c.isalnum()][-1 - i % len(name.replace("-", "").replace("_", ""))]
    other = "78" if name[at].isdigit() else "gh" if name[at].islower() else "GH"
    return name[:at] + other[name[at] == other[0]] + name[at + 1:]


def _bodies(name: str, form: str) -> dict[str, str]:
    """``form``은 정답 문서에 이름이 적힌 꼴이다."""
    filler = "국물 선반 점검 면적 형태 식물 법률 가방 나무 다리 라면 마당 바다 사과"
    out = {"right": f"{filler} {name}{form} 표기 {filler}"}
    for i in range(5):
        out[f"similar{i}"] = f"{filler} {_similar(name, i)}에서 표기 {filler}"
    for i in range(20):
        out[f"other{i}"] = f"{filler} 자동차 {i} 번호 문자 {filler}"
    return out


def _nodes(name: str, form: str) -> list[dict]:
    return [{"node_id": key, "space": "s", "node_type": "Note", "pack_id": "p", "properties": {"text": text, "pack_id": "p"}}
            for key, text in _bodies(name, form).items()]


JOINED = "{}에서 각 문자가 뜻하는 것"
APART = "{} 각 문자가 뜻하는 것"


@pytest.mark.parametrize("name", NAMES)
def test_memory_bm25_puts_the_named_document_first(name):
    index = BM25Index.build(_nodes(name, " "))
    for question in (JOINED, APART):
        assert index.search(question.format(name), limit=3, pack_ids=["p"])[0]["node_id"] == "right"


@pytest.mark.parametrize("form", ["를", "에서", "에서는"])
@pytest.mark.parametrize("name", ["ZX90R", "QNTAL", "RX7"])
def test_a_document_with_only_the_joined_form_is_still_found(name, form):
    """조사가 질의와 달라도 같은 이름이다. 조사를 뺀 이름만으로 찾으면 잃는 문서다."""
    index = BM25Index.build(_nodes(name, form))
    assert index.search(JOINED.format(name), limit=3, pack_ids=["p"])[0]["node_id"] == "right"


def test_the_joined_form_outweighs_a_similar_name_with_another_word():
    """붙은 꼴의 무게가 0.5이면 진다. 두 문서의 길이는 같다."""
    texts = {"right": "채움 " * 23 + "ZX90R은", "similar": "채움 " * 20 + "YX90R에서 표기",
             **{f"w{i}": "채움 " * 31 + "표기" for i in range(2)}, **{f"o{i}": "채움 " * 32 for i in range(26)}}
    assert _index(texts).search("ZX90R에서 표기", limit=3, pack_ids=["p"])[0]["node_id"] == "right"


OTHERS = {f"o{i}": f"{word} 신청 절차" for i, word in enumerate(["휴가", "회의실", "명함", "교육", "보안"])}
# (문서, 질의). 정답의 id는 right다. 설계 판정과 구현 판정이 찾은 반례가 들어 있다.
CASES = {
    "a short similar document": ({"right": "ZX90R 제품 사양 설명서", "similar": "YX90R에서"}, "ZX90R에서"),
    "a longer name": ({"right": "RX7", **{f"s{i}": f"RX7{i}에서" for i in range(4)}, **OTHERS}, "RX7에서"),
    "a noun is a part of the name": ({"right": "Bluetooth장치", "word": "Bluetooth"}, "Bluetooth장치"),
    "a noun is a part of the name in a sentence": (
        {key: f"{name} 설정 전원을 껐다가 다시 켜고 목록에서 이름을 고른다" for key, name in (("word", "Bluetooth"), ("right", "Bluetooth장치"))},
        "Bluetooth장치 설정"),
    "two names": ({"right": "Bluetooth WiFi", **{f"s{i}": "Bluetooth Bluetooth" for i in range(4)}, **OTHERS},
                  "Bluetooth와 WiFi"),
    "the name is beside the point": (
        {"right": "컨테이너 배포 실패 원인 정리", "a": "Docker 로고 색상 안내", "b": "Docker 요금제 비교",
         "c": "Docker 행사 후기", "d": "Docker에서 책 추천", **OTHERS}, "Docker에서 배포 실패 원인 정리"),
    "a particle on the other name": (
        {"right": "ZX90R 부품 교체", **{f"s{i}": f"OpenCrab {w}" for i, w in enumerate(["소개", "설치", "요금", "후기"])},
         "j": "OpenCrab에서 보기", **OTHERS}, "OpenCrab에서 ZX90R 부품 교체"),
    # 조사가 붙은 꼴마다 이름 하나의 몫을 주면, 꼴이 여섯인 글이 나머지 낱말이 맞는 글을 이긴다.
    "a name with many particles": (
        {"right": "배포 실패 사례 바다 사과 나무 가방", "name": "Docker 안내",
         **{f"s{i}": " ".join(f"Docker{p} 바다" for p in ("는", "를", "의", "로", "가", "와")) for i in range(3)},
         **{f"w{i}": f"{w} 모음" for i, w in enumerate(["원인", "정리", "배포", "실패"])},
         **{f"b{i}": f"표지 {i} 쪽" for i in range(40)}}, "Docker에서 배포 실패 원인 정리"),
    # 구현 재판정의 반례. 정답에도 이름이 따로 적혀 있다.
    "both forms in every document": (
        {"right": "Docker 안내 Docker에서 배포 설정",
         **{f"s{i}": "Docker 소개 Docker는 도구 Docker를 설치 Docker의 역사 Docker와 가상화" for i in range(4)},
         **{f"d{i}": "배포 안내" for i in range(12)}, **{f"o{i}": "기타 안내 설명" for i in range(3)}}, "Docker에서 배포"),
    # 이름만 적힌 정답도, 이름을 여러 꼴로 적은 글에 지지 않는다.
    "the name alone against many forms": (
        {"right": "Docker 배포 안내", **{f"s{i}": "Docker 소개 Docker는 Docker를 Docker의 Docker와" for i in range(4)},
         **{f"d{i}": "배포 안내" for i in range(12)}, **OTHERS}, "Docker에서 배포"),
    "a unit before a code": (
        {"right": "회전 360도 ABC-360 지원", "similar": "회전 360 ABC-360 지원", **{f"o{i}": "기타 안내 설명" for i in range(5)}},
        "회전 360도 ABC-360도 지원"),
    "a lesson number": ({"right": "한국어 3과 본문", "a": "한국어 3 단원", "b": "한국어 5과 본문"}, "한국어 3과"),
    "a year": ({"right": "건축 허가 기준 변경", **{f"s{i}": f"2024 {w}" for i, w in enumerate(["소개", "설치", "요금"])}, **OTHERS},
               "2024부터 건축 허가 기준 변경"),
}


def _index(texts: dict[str, str]) -> BM25Index:
    return BM25Index.build([{"node_id": k, "space": "s", "node_type": "Note", "pack_id": "p",
                             "properties": {"text": t, "pack_id": "p"}} for k, t in texts.items()])


@pytest.mark.parametrize("case", CASES)
def test_the_right_document_stays_first(case):
    texts, question = CASES[case]
    assert _index(texts).search(question, limit=3, pack_ids=["p"])[0]["node_id"] == "right"


# 이름의 일부만 있는 글은 한두 낱말뿐이면 길이가 짧아 앞에 올 수 있다. 문장이면 그렇지 않다.
@pytest.mark.parametrize("case", sorted(set(CASES) - {"a short similar document", "a noun is a part of the name"}))
def test_the_reranker_keeps_the_right_document_first(case):
    texts, question = CASES[case]
    results = [{"node_id": k, "text": t, "source": "vector", "score": 0.5} for k, t in texts.items()]
    counts = _index(texts).search(question, pack_ids=["p"]).counts
    assert Reranker().rerank(question, [results], top_k=None, counts=counts)[0]["node_id"] == "right"


@pytest.mark.parametrize("case", ["both forms in every document", "the name alone against many forms"])
def test_the_cross_score_gives_a_name_one_share(case):
    """재정렬의 순서는 레그의 순위와 섞이므로 교차 점수만 따로 본다."""
    texts, question = CASES[case]
    score = _cross_scores(question, texts, _index(texts).search(question, pack_ids=["p"]).counts)
    assert score["right"] > max(s for k, s in score.items() if k.startswith("s"))


def _ranked(hits: list[dict]) -> list[tuple[str, float]]:
    """점수와 문서. 같은 점수끼리의 순서는 두 색인의 문서 순서를 따르므로 보지 않는다."""
    return sorted(((h["node_id"], h["score"]) for h in hits), key=lambda x: (-x[1], x[0]))


@needs_node_bm25
@pytest.mark.parametrize("pruned", [False, True])
def test_the_stored_node_index_gives_the_same_result(tmp_path, monkeypatch, pruned):
    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", -1 if pruned else 10**9)
    monkeypatch.setenv("OPENCRAB_BM25_PRUNE", "1" if pruned else "0")
    calls: list[int] = []
    real = prune.select
    monkeypatch.setattr(prune, "select", lambda *a, **k: calls.append(1) or real(*a, **k))
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    try:
        for name in NAMES:
            for node in _nodes(name, " "):
                pack = "p" + name.replace("-", "")
                store.upsert_node_doc("s", "Note", f"{pack}:{node['node_id']}", {**node["properties"], "pack_id": pack})
        index = BM25Index.build(store.list_nodes(limit=10_000))
        for name in NAMES:
            pack = "p" + name.replace("-", "")
            for question in (JOINED.format(name), APART.format(name)):
                hits, _warnings = store.node_bm25_search(question, pack_ids=[pack], spaces=None, limit=5)
                assert hits[0]["node_id"] == f"{pack}:right"
                memory = index.search(question, limit=5, pack_ids=[pack])
                assert _ranked(hits) == _ranked(memory)
                everywhere = ["p" + n.replace("-", "") for n in NAMES]
                hits, _warnings = store.node_bm25_search(question, pack_ids=everywhere, spaces=None, limit=1000)
                assert _ranked(hits) == _ranked(index.search(question, limit=1000, pack_ids=everywhere))
                assert next(h for h in hits if h["pack_id"] == pack)["node_id"] == f"{pack}:right"
        assert bool(calls) == pruned
    finally:
        store.close()


@needs_node_bm25
@pytest.mark.parametrize("limit", [1, 3, 10])
def test_pruning_keeps_the_full_order_when_a_name_has_many_forms(tmp_path, monkeypatch, limit):
    """부분 점수가 꼴마다 더해지면 실제 점수보다 커져서, 가지치기가 맞는 문서를 버린다."""
    rng = random.Random(1062)
    forms = ["Docker", "Docker는", "Docker를", "Docker에서", "Docker의", "Docker용", "Dock3r에서", "RX7", "RX7에서", "RX70에서"]
    words = "배포 실패 원인 정리 안내 설정 도구 바다 사과 가방".split()
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    real, calls, done = prune.select, [], []

    def select(*args, **kwargs):
        calls.append(1)
        stats: dict = {}
        out = real(*args, stats=stats, **kwargs)
        done.append(stats)
        return out

    monkeypatch.setattr(prune, "select", select)
    try:
        for i in range(150):
            text = " ".join(rng.choices(forms, k=rng.randrange(0, 7)) + rng.choices(words, k=rng.randrange(1, 12)))
            store.upsert_node_doc("s", "Note", f"n{i}", {"text": text, "pack_id": f"p{i % 3}"})
        packs = ["p0", "p1", "p2"]
        # 다시 토큰화하는 길은 정확한 점수를 바로 낸다. 비싸게 두면 부분 점수를 더하는 길로 간다.
        for retok in (prune.RETOK_BASE_US, 10.0**9):
            monkeypatch.setattr(prune, "RETOK_BASE_US", retok)
            for question in ("Docker에서 배포 실패", "Docker는 RX7에서 원인", "Docker에서 Docker 설정", "RX7에서 도구", "Docker에서"):
                got = []
                for limit_cf in (-1, 10**9):
                    monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", limit_cf)
                    monkeypatch.setenv("OPENCRAB_BM25_PRUNE", "1" if limit_cf < 0 else "0")
                    hits, _warnings = store.node_bm25_search(question, pack_ids=packs, spaces=None, limit=limit)
                    got.append([(h["node_id"], h["score"]) for h in hits])
                assert got[0] == got[1], (question, retok)
        assert len(done) == len(calls) == 10     # 전체 계산으로 물러난 질의가 없다
        assert any(s["retokenised"] for s in done[:5]) and all(s["postings"] and not s["retokenised"] for s in done[5:])
    finally:
        store.close()


def test_a_name_gets_one_share():
    """이름이 따로 적힌 문서는 다른 꼴이 몇 개 더 있어도 이름 하나의 몫을 받는다."""
    texts = {"alone": "Docker", "joined": "Docker는", "all": "Docker Docker는 Docker를 Docker의", "none": "바다"}
    index = BM25Index.build([{"node_id": k, "space": "s", "node_type": "N", "pack_id": "p",
                              "properties": {"text": " ".join(["채움"] * (9 - len(t.split())) + [t]), "pack_id": "p"}}
                             for k, t in texts.items()])
    scores = {h["node_id"]: h["score"] for h in index.search("Docker에서", limit=5, pack_ids=["p"])}
    bare = {h["node_id"]: h["score"] for h in index.search("Docker", limit=5, pack_ids=["p"])}
    assert set(scores) == {"alone", "joined", "all"} and set(bare) == {"alone", "all"}
    terms, forms = query_terms("Docker에서")
    one, three = ({"docker는": 1}, {"docker는": 1, "docker를": 1, "docker의": 1})
    idf = query_idf(10, dict.fromkeys(terms, 1), forms)
    assert bm25_score(terms, one, idf, 3, 3.0, name_slots(forms)) == bm25_score(terms, three, idf, 3, 3.0, name_slots(forms)) > 0
    assert scores["alone"] == bare["alone"]
    assert name_slots(query_terms("Docker에서")[1])["docker"][0] == "docker"


@pytest.fixture(params=["sqlite", "pg"])
def sources(request, tmp_path):
    if request.param == "pg":
        yield request.getfixturevalue("pg_store")
        return
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    yield store
    store.close()


# 짧은 낱말이 있어도 없어도 같은 규칙으로 찾는다(#1113).
@pytest.mark.parametrize("tail", ["각 문자가", "표기해설 시험자료"])
@pytest.mark.parametrize("name", ["ZX90R", "QNTAL", "ABC-1234"])
def test_source_search_finds_the_named_source(sources, name, tail):
    for key, text in _bodies(name, " ").items():
        sources.upsert_source(key, f"{text} 표기해설 시험자료", {"pack_id": "p"})
    found = {}
    for question in (f"{name}에서 {tail}", f"{name} {tail}"):
        hits = sources.keyword_search(question, pack_ids=["p"], limit=3)
        found[question] = hits[0]["source_id"]
    assert set(found.values()) == {"right"}


def test_the_postgresql_search_puts_the_sources_with_every_word_first(pg_store):
    """이름이 붙은 꼴로만 적힌 원문도 이름이 적힌 원문과 같다. 일부만 맞는 원문은 그 뒤에 온다(#1113)."""
    pg_store.upsert_source("joined", "ZX90R에서 측정값 확인", {"pack_id": "p"})
    pg_store.upsert_source("apart", "ZX90R 장치의 측정값", {"pack_id": "p"})
    pg_store.upsert_source("partial", "ZX90R 장치의 온도계", {"pack_id": "p"})
    hits = [h["source_id"] for h in pg_store.keyword_search("ZX90R에서 측정값", pack_ids=["p"], limit=10)]
    assert set(hits[:2]) == {"joined", "apart"} and hits[2:] == ["partial"]


def test_the_source_index_counts_a_name_once(tmp_path):
    """이름의 두 꼴이 다 적힌 원문이 나머지 낱말까지 맞는 원문을 이기지 않는다."""
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    try:
        # 구현 재판정의 반례. 두 꼴만 있는 짧은 글이 정답을 이겼다.
        for key, text in {"right": "ZX90R 측정오류 원인 분석 및 대책", "both": "ZX90R에서 ZX90R",
                          "joined": "ZX90R에서 지원하는 기능", **{f"o{i}": "기타 안내 설명" for i in range(5)}}.items():
            store.upsert_source(key, text, {"pack_id": "p"})
        for question in ("ZX90R에서 측정오류", "ZX90R 측정오류", "ZX90R도 측정오류"):
            assert store.keyword_search(question, pack_ids=["p"], limit=3)[0]["source_id"] == "right"
        found = [h["source_id"] for h in store.keyword_search("ZX90R에서", pack_ids=["p"], limit=9)]
        assert set(found) == {"right", "both", "joined"}
    finally:
        store.close()


def test_a_rare_joined_form_weighs_as_much_as_the_name(tmp_path):
    """붙은 꼴은 이름보다 드물지만, 이름보다 많은 것을 말하지 않는다."""
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    try:
        for key, text in {"joined": "ZX90R에서 안내", **{f"n{i}": "ZX90R 안내" for i in range(9)},
                          **{f"o{i}": f"기타 설명 {i}" for i in range(40)}}.items():
            store.upsert_source(key, text, {"pack_id": "p"})
        found = [h["score"] for h in store.keyword_search("ZX90R에서", pack_ids=["p"], limit=20)]
        assert len(found) == 10 and len(set(found)) == 1
    finally:
        store.close()


@pytest.mark.parametrize("joined,apart", [
    ("AI에서 사용법", "AI 사용법"), ("ZX90R에서 오류", "ZX90R 오류"), ("ZX90R에서 측정값 보고서", "ZX90R 측정값 보고서")])
def test_postgresql_ranks_both_questions_alike(pg_store, joined, apart):
    """짧은 이름은 조사가 붙어도 같은 길로 찾고, 순위도 조사를 뺀 질의로 매긴다."""
    far = " ".join(f"낱말{i}" for i in range(40))
    for key, text in {
        "name": "AI", "right": "ZX90R 오류 설명서", "similar": "ZX90S에서 오류", "both": "AI 사용법",
        "near": "ZX90R 측정값 보고서", "far": f"ZX90R {far} 측정값 {far} 보고서 {far} 보고서 측정값 {far} 보고서 측정값",
    }.items():
        pg_store.upsert_source(key, text, {"pack_id": "p"})
    order = [h["source_id"] for h in pg_store.keyword_search(apart, pack_ids=["p"], limit=10)]
    assert order
    assert [h["source_id"] for h in pg_store.keyword_search(joined, pack_ids=["p"], limit=10)] == order


def test_the_cross_score_of_the_reranker_uses_the_word():
    results = [{"node_id": key, "text": text, "source": "vector", "score": 0.5}
               for key, text in reversed(_bodies("ZX90R", " ").items())]
    scores = []
    for question in (JOINED, APART):
        ranked = Reranker().rerank(question.format("ZX90R"), [results], top_k=None, use_bm25_cross=True)
        scores.append({r["node_id"]: r["rerank_score"] for r in ranked})
    for found in scores:
        assert found["right"] > max(found[f"similar{i}"] for i in range(5))


# ---------------------------------------------------------------------------
# 목록 검색의 팩 점수
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["pack_id", "title", "source_label"])
@pytest.mark.parametrize("name", ["ZX90R", "ABC-1234"])
def test_a_pack_with_the_name_is_chosen_with_and_without_a_particle(field, name):
    named = PackInfo(**{"pack_id": "named", field: name})
    other = PackInfo(pack_id="other", title="바다", description="문자 표기를 모은 팩")
    apart = score_packs(f"{name} 문자 표기", [other, named])[:1]
    assert [c[0] for c in apart] == [named]
    joined = score_packs(f"{name}에서 문자 표기", [other, named])[:1]
    assert [(c[0], c[1]) for c in joined] == [(c[0], c[1]) for c in apart]


def test_a_noun_after_the_name_does_not_open_the_gate():
    """"LG전자"는 "LG"와 다른 이름이다. 관문이 열리면 이름이 다른 팩이 목록 검색의 답이 된다."""
    assert score_packs("LG전자 냉장고", [PackInfo(pack_id="a", title="LG", keywords=["LG"])]) == []


@pytest.mark.parametrize("title,short", [("360도", "360"), ("한국어 3과", "3"), ("AI와 건강", "ai")])
def test_a_particle_that_is_a_part_of_the_title(title, short):
    """질의에 적힌 그대로가 팩의 이름이면, 조사를 뺀 이름의 팩이 이기지 않는다."""
    exact = PackInfo(pack_id="exact", title=title)
    assert score_packs(f"{title} 요약", [PackInfo(pack_id=short), exact])[0][0] == exact


def test_the_particle_stays_out_when_no_title_has_it():
    """다른 팩의 이름이 질의에 있어도, 그 이름에 조사가 든 것이 아니면 조사를 뺀 질의도 본다."""
    named, other = PackInfo(pack_id="named", title="ZX90R"), PackInfo(pack_id="other", title="표기")
    assert [c[0] for c in score_packs("ZX90R에서 표기", [other, named])[:2]] == [named, other]


def test_the_title_and_the_label_are_read_apart():
    """맞은 것이 표지의 이름이면, 맞지 않은 제목에 조사 붙은 낱말이 있어도 조사를 뺀 질의를 본다."""
    packs = [PackInfo(pack_id="zx90r"), PackInfo(pack_id="other", title="ZX90R에서 발생한 오류", source_label="표기")]
    assert score_packs("ZX90R에서 표기", packs)[0][0].pack_id == score_packs("ZX90R 표기", packs)[0][0].pack_id == "zx90r"


def test_a_name_that_is_a_stop_word():
    packs = [PackInfo(pack_id="p", title="AS 접수")]
    assert score_packs("AS에서 접수", packs) == score_packs("AS 접수", packs) != []


def test_a_title_with_an_underscore():
    packs = [PackInfo(pack_id="p", title="A_BC")]
    assert score_packs("A_BC에서", packs) == score_packs("A_BC", packs)
    assert score_packs("A_BC", packs)[0][1] > 50


def test_hangul_fragments_still_do_not_open_the_gate():
    """#400이 막은 조각은 그대로 막힌다."""
    pack = PackInfo(pack_id="p2", title="자리", description="자리", keywords=["자리"])
    for question in ("x자리", "ab자리", "혈1자리", "혈자리를"):
        assert score_pack(question, pack) == (0.0, [])
        assert score_packs(question, [pack]) == []
