"""#1062: 영문이나 코드에 조사가 붙은 질의도 그 낱말이 적힌 문서를 찾는다.

색인을 만드는 ``tokenize``는 그대로 두고 질의를 나누는 쪽만 낱말을 더한다. 자료는 지어낸 것이다. 한 글자만 다른
이름에 조사가 붙은 문서를 함께 둔다. 조각이 여러 개 맞는 그런 문서가 정답을 이기는 것이 이 결함의 한 모습이다.
"""

from __future__ import annotations

import random
import re
import sqlite3

import pytest

from opencrab.ontology.bm25 import BM25Index
from opencrab.ontology.pack_registry import PackInfo, _choose_by_content, choose_packs, score_pack
from opencrab.ontology.reranker import Reranker
from opencrab.ontology.text_cues import (
    names_before_particles,
    query_tokens,
    tokenize,
    without_particles,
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
    ("ZX-4는 2026의", ["4", "2026"], "ZX-4 2026"),
    # 조사가 아닌 말이 붙으면 다른 이름이다. 단위로도 쓰는 "만"과 "도"는 다른 조사 뒤에서만 조사다.
    ("LG전자 GM대우 ZX90R용 ZX90R의미", [], None),
    ("360도 100만 2026년 제23조의2에서 3가지", [], None),
    ("360도에서 신형ZX90R에서", [], None),
    ("ZX90R에서만 ZX90R에서도", ["ZX90R", "ZX90R"], "ZX90R ZX90R"),
    # 다른 글자와 붙은 조각은 낱말이 아니다.
    ("café에서 naïve는 별자리를 하하ㅋㅋ", [], None),
    ("ZX90R manual, page 3", [], None),
    ("", [], None),
])
def test_names_before_particles(text, names, bare):
    assert names_before_particles(text) == names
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


@pytest.mark.parametrize("text", ["건축 설계의 변경 이유", "ZX90R manual page 3", "제23조의2 2026년 개정", "혈자리를 찾는다", ""])
def test_queries_without_a_joined_word_do_not_change(text):
    assert query_tokens(text) == tokenize(text)
    assert phrases(text) == [f'"{t}"' for t in re.findall(r"\w+", text)]


@pytest.mark.parametrize("text,expected", [
    ("AB는", ["ab는", "ab"]),
    ("C에서", ["c에서", "c"]),
    ("GPX의", ["gpx의", "gp", "px", "gpx", "gpx", "gpx"]),
    ("ZX-4는", ["zx", "4는", "4"]),
    # 조사가 아닌 말이 붙은 낱말은 조각을 그대로 두고 영문 낱말을 한 번 더한다.
    ("LG전자", [*tokenize("LG전자"), "lg"]),
    ("신형ZX90R", [*tokenize("신형ZX90R"), "zx90r"]),
    # 숫자만 있는 부분과 다른 글자와 붙은 조각은 더하지 않는다.
    ("2026년 café에서 T맵", tokenize("2026년 café에서 T맵")),
])
def test_query_tokens(text, expected):
    assert query_tokens(text) == expected


@pytest.mark.parametrize("name", ["zx90r", "qntalox", "internationalization"])
def test_the_name_outweighs_every_fragment_of_a_similar_name(name):
    """비슷한 이름의 문서는 조각을 나누어 갖는다. 서로 다른 낱말의 수는 전보다 늘지 않는다."""
    old, new = tokenize(f"{name}에서"), query_tokens(f"{name}에서")
    fragments = [t for t in new if t in name and t != name]
    assert new.count(name) == len(fragments) + 1
    assert set(new) - set(old) == {name}
    assert len(set(new)) <= len(set(old))


# ---------------------------------------------------------------------------
# 검색
# ---------------------------------------------------------------------------


def _similar(name: str, i: int) -> str:
    """이름의 첫 글자부터 차례로 한 자리만 다른 이름."""
    at = [k for k, c in enumerate(name) if c.isalnum()][-1 - i % len(name.replace("-", "").replace("_", ""))]
    return name[:at] + ("7" if name[at].isdigit() else "g" if name[at].islower() else "G") + name[at + 1:]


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


@pytest.mark.parametrize("form", ["를", "용", "시리즈"])
@pytest.mark.parametrize("name", ["ZX90R", "QNTAL"])
def test_a_document_with_only_the_joined_form_is_still_found(name, form):
    """조각을 질의에서 빼면 잃는 문서다."""
    index = BM25Index.build(_nodes(name, form))
    assert index.search(JOINED.format(name), limit=3, pack_ids=["p"])[0]["node_id"] == "right"


def test_a_noun_joined_to_the_name_keeps_the_exact_document_first():
    """조사가 아닌 말까지 무게를 주면 "Bluetooth"만 적힌 문서가 "Bluetooth장치"를 이긴다."""
    texts = {"exact": "Bluetooth장치", "word": "Bluetooth"}
    index = BM25Index.build([{"node_id": k, "space": "s", "node_type": "Note", "pack_id": "p", "properties": {"text": t}}
                             for k, t in texts.items()])
    assert [h["node_id"] for h in index.search("Bluetooth장치", limit=3, pack_ids=["p"])] == ["exact", "word"]


def test_a_short_similar_document_does_not_win():
    """설계 판정의 반례. 첫 글자가 다르고 같은 조사가 붙은 짧은 문서다."""
    texts = {"right": "ZX90R 제품 사양 설명서", "similar": "YX90R에서"}
    index = BM25Index.build([{"node_id": k, "space": "s", "node_type": "Note", "pack_id": "p", "properties": {"text": t}}
                             for k, t in texts.items()])
    assert index.search("ZX90R에서", limit=3, pack_ids=["p"])[0]["node_id"] == "right"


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
                hits, _warnings = store.node_bm25_search(question, pack_ids=[pack], spaces=None, limit=5, per_pack=False)
                assert hits[0]["node_id"] == f"{pack}:right"
                memory = index.search(question, limit=5, pack_ids=[pack])
                assert [(h["node_id"], h["score"]) for h in hits] == [(h["node_id"], h["score"]) for h in memory]
        assert bool(calls) == pruned
    finally:
        store.close()


@pytest.fixture(params=["sqlite", "pg"])
def sources(request, tmp_path):
    if request.param == "pg":
        yield request.getfixturevalue("pg_store")
        return
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    yield store
    store.close()


# 짧은 낱말이 있으면 PostgreSQL은 ILIKE로 찾는다. 없으면 모든 낱말을 요구하는 tsquery로 찾는다.
@pytest.mark.parametrize("tail", ["각 문자가", "표기"])
@pytest.mark.parametrize("name", ["ZX90R", "QNTAL", "ABC-1234"])
def test_source_search_finds_the_named_source(sources, name, tail):
    if tail == "표기":
        tail = "국물 표기해설"
    for key, text in _bodies(name, " ").items():
        sources.upsert_source(key, f"{text} 표기해설", {"pack_id": "p"})
    found = {}
    for question in (f"{name}에서 {tail}", f"{name} {tail}"):
        hits = sources.keyword_search(question, pack_ids=["p"], limit=3)
        found[question] = hits[0]["source_id"]
    assert set(found.values()) == {"right"}


def test_the_strict_postgresql_query_keeps_the_joined_form(pg_store):
    """이름이 붙은 꼴로만 적힌 원문은 전처럼 찾는다. 나머지 낱말은 여전히 모두 맞아야 한다."""
    pg_store.upsert_source("joined", "ZX90R에서 측정값 확인", {"pack_id": "p"})
    pg_store.upsert_source("apart", "ZX90R 장치의 측정값", {"pack_id": "p"})
    pg_store.upsert_source("partial", "ZX90R 장치의 온도계", {"pack_id": "p"})
    hits = pg_store.keyword_search("ZX90R에서 측정값", pack_ids=["p"], limit=10)
    assert {h["source_id"] for h in hits} == {"joined", "apart"}


@pytest.mark.parametrize("joined,apart", [("AI에서 사용법", "AI 사용법"), ("ZX90R에서 오류", "ZX90R 오류")])
def test_postgresql_ranks_both_questions_alike(pg_store, joined, apart):
    """짧은 이름은 조사가 붙어도 같은 길로 찾고, 순위도 조사를 뺀 질의로 매긴다."""
    for key, text in {"name": "AI", "right": "ZX90R 오류 설명서", "similar": "ZX90S에서 오류", "both": "AI 사용법"}.items():
        pg_store.upsert_source(key, text, {"pack_id": "p"})
    order = [h["source_id"] for h in pg_store.keyword_search(apart, pack_ids=["p"], limit=10)]
    assert order
    assert [h["source_id"] for h in pg_store.keyword_search(joined, pack_ids=["p"], limit=10)] == order


def test_the_cross_score_of_the_reranker_uses_the_word():
    results = [{"node_id": key, "text": text, "source": "vector", "score": 0.5}
               for key, text in reversed(_bodies("ZX90R", " ").items())]
    ranked = Reranker().rerank(JOINED.format("ZX90R"), [results], top_k=None, use_bm25_cross=True)
    scores = {r["node_id"]: r["rerank_score"] for r in ranked}
    assert scores["right"] > max(scores[f"similar{i}"] for i in range(5))


# ---------------------------------------------------------------------------
# 팩 자동 선택
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["pack_id", "title", "source_label"])
@pytest.mark.parametrize("name", ["ZX90R", "ABC-1234"])
def test_a_pack_with_the_name_is_chosen_with_and_without_a_particle(field, name):
    named = PackInfo(**{"pack_id": "named", field: name})
    other = PackInfo(pack_id="other", title="바다", description="문자 표기를 모은 팩")
    apart = choose_packs(f"{name} 문자 표기", [other, named])
    assert [c[0] for c in apart] == [named]
    joined = choose_packs(f"{name}에서 문자 표기", [other, named])
    assert [(c[0], c[1]) for c in joined] == [(c[0], c[1]) for c in apart]


def test_a_noun_after_the_name_does_not_open_the_gate():
    """"LG전자"는 "LG"와 다른 이름이다. 관문이 열리면 본문에 "LG전자"가 있는 팩을 찾는 탐침이 돌지 않는다."""
    lg = PackInfo(pack_id="a", title="LG", keywords=["LG"])
    assert score_pack("LG전자 냉장고", lg) == (0.0, [])
    turn = PackInfo(pack_id="turn", title="360도")
    assert [c[0] for c in choose_packs("360도", [PackInfo(pack_id="360"), turn])] == [turn]


def test_a_title_with_an_underscore():
    pack = PackInfo(pack_id="p", title="A_BC")
    assert score_pack("A_BC에서", pack) == score_pack("A_BC", pack)
    assert score_pack("A_BC", pack)[0] > 50


def test_hangul_fragments_still_do_not_open_the_gate():
    """#400이 막은 조각은 그대로 막힌다."""
    pack = PackInfo(pack_id="p2", title="자리", description="자리", keywords=["자리"])
    for question in ("x자리", "ab자리", "혈1자리", "혈자리를"):
        assert score_pack(question, pack) == (0.0, [])


@needs_node_bm25
def test_the_content_probe_finds_the_pack_that_holds_the_name(tmp_path):
    store = LocalSQLDocStore(str(tmp_path / "doc.db"))
    try:
        store.upsert_node_doc("s", "Note", "r", {"text": "ZX90R 표기 해설", "pack_id": "small"})
        for i in range(30):
            store.upsert_node_doc("s", "Note", f"o{i}", {"text": f"ZX90{'GHJ'[i % 3]}에서 바다 {i}", "pack_id": "big"})
        fts = {p: store.keyword_search("ZX90R에서", pack_ids=[p], limit=50) for p in ("small", "big")}

        class Probe:
            def _bm25_search(self, question, spaces, limit, *, pack_ids):
                return store.node_bm25_search(question, pack_ids=pack_ids, spaces=spaces, limit=limit, per_pack=False)[0]

            def _fts_search(self, question, spaces, limit, *, pack_ids):
                return fts[pack_ids[0]]

        packs = [PackInfo(pack_id="big"), PackInfo(pack_id="small")]
        chosen, _truncated = _choose_by_content("ZX90R에서", packs, Probe(), None)
        assert [(c[0].pack_id, c[2]) for c in chosen] == [("small", ["zx90r"])]
    finally:
        store.close()
