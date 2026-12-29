"""#1373: 우리말로 물으면 영어 글은 얻을 수 없는 낱말 점수의 일부를 의미 검색의 자리로 받는다. 거기서 앞선 글은 넘지 못한다.

저장소는 실제이고 임베딩은 글마다 유사도를 정한 가짜다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import math
import sqlite3
from typing import Any

import pytest

from opencrab.ontology import reranker
from opencrab.ontology.reranker import Reranker, _has_names, _is_english_prose, mix_similarity
from tests import _version_search_env
from tests._version_env import PACK
from tests._version_pg_env import PG_URL
from tests._version_search_env import SearchEnv
from tests.test_issue1258_similarity import _Env
from tests.test_vector_store_parity import _drop_pg_table

QUESTION = "추운 날 자전거 배터리가 빨리 닳는 까닭"
RIGHT = ("Lithium cells lose usable capacity in the cold because the internal resistance of the cell rises. "
         "The effect is larger for old cells, and it goes away when the battery is warm again.")
MUSEUM = "The museum of the city is open to the public and it is free for children on the first day of the month."
TEXTS = {
    "right": RIGHT, "museum": MUSEUM,
    "tyre": "자전거 타이어가 빨리 닳는 까닭은 공기압이 낮아서다", "coat": "추운 날 자전거를 탈 때 입는 옷",
    "lock": "자전거 배터리를 훔쳐 가지 못하게 잠그는 방법", "asked": QUESTION, "near": "기온이 낮으면 전지의 내부 저항이 커져 쓸 수 있는 용량이 준다",
}
ROOMS = {f"room{n}": f"{MUSEUM} Room {n}." for n in range(5)}
EXAMPLE = {"vector": ("right", "lock"), "bm25": ("lock", "tyre"), "keyword": ("tyre", "coat")}


def _rank(legs: dict[str, tuple[str, ...]], question: str = QUESTION, **texts: str) -> Any:
    known = {**TEXTS, **ROOMS, **texts}
    lists = [[{"node_id": n, "text": known[n], "source": source, "score": 1.0, "metadata": {}} for n in found] for source, found in legs.items()]
    return Reranker().rerank(question, lists, top_k=None)


def _scores(*args: Any, **kw: Any) -> dict[str, float]:
    return {item["node_id"]: item["rerank_score"] for item in _rank(*args, **kw)}


@pytest.fixture
def before(monkeypatch):
    """보정이 없는 제품의 답을 준다. 대조군이다."""
    def ask(run: Any, *args: Any, **kw: Any) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(reranker, "_english_scores", lambda *_: {})
            return run(*args, **kw)

    return ask


# ───────────────────── 점수 ─────────────────────


def test_only_the_english_text_gets_a_higher_score(before, monkeypatch):
    old = before(_scores, EXAMPLE)
    assert min(old, key=old.get) == "right", "의미 검색의 1위가 맨 뒤다"
    assert _scores(EXAMPLE) == {**old, "right": 0.6932}
    monkeypatch.setattr(reranker, "_ENGLISH_SHARE", 0)
    assert _scores(EXAMPLE) == old


@pytest.mark.parametrize(("legs", "score"), [
    ({"vector": ("right",), "bm25": ("coat",)}, 0.77),                                          # 낱말 검색 하나만 돌았다.
    ({"vector": ("right",), "bm25": ("coat",), "keyword": ()}, 0.77),                           # 다른 하나는 결과가 없다.
    ({"vector": ("right",), "bm25": ("coat",), "graph": ("coat",)}, 0.5825),                    # 그래프는 낱말 검색이 아니다.
    ({"vector": ("room0", "room1", "room2", "right"), "bm25": ("coat",), "keyword": ("coat",)}, 0.7548),  # 의미 검색의 4위
    ({"vector": ("right", "lock", "right"), "bm25": ("lock",), "keyword": ("lock",)}, 0.5427),  # 한 글이 두 번 나오면 앞의 자리로 한 번만 센다.
    ({"vector": ("lock", "right"), "bm25": ("lock", "coat", "right"), "keyword": ("lock",)}, 0.631),   # 찾은 검색의 몫은 더 주지 않는다.
    ({"vector": ("room0", "right"), "bm25": ("lock",), "keyword": ("coat",)}, 0.7779),          # 두 검색이 함께 찾은 글이 없다.
    # 우리말 글 하나가 질문의 낱말을 절반 넘게 담으면(cover 0.6) 그만큼 덜 채운다.
    ({"vector": ("room0", "right"), "bm25": ("tyre",), "keyword": ("lock",)}, 0.7229),
])
def test_the_share_follows_the_place_and_the_searches_that_found_something(legs, score):
    assert _scores(legs)["right"] == score


def test_a_text_that_words_found_well_keeps_its_place():
    """두 검색이 함께 찾은 글이 없으면 가장 큰 등수의 합이 작다. 그 값만으로 나누면 상관없는 영어 글이 1.5를 받는다."""
    found = _rank({"vector": ("room0", "museum", "near"), "bm25": ("asked",), "keyword": ("lock",)})
    assert {i["node_id"]: i["rerank_score"] for i in found}.items() >= {"asked": 1.0, "museum": 0.4919}.items()
    assert mix_similarity(found, {"near": 0.7, "museum": 0.45, "asked": 0.8, "lock": 0.6}, found.cover)[0]["node_id"] == "asked"


@pytest.mark.parametrize("legs", [
    {"vector": ("asked",), "bm25": ("asked", "lock"), "keyword": ("asked", "lock")},   # 세 검색이 찾았다.
    {"vector": (), "bm25": ("asked",), "keyword": ("asked", "lock")},                  # 의미 검색은 찾지 못했다.
])
@pytest.mark.parametrize("parts", [1, 2, 4, 8])
def test_many_parts_of_an_english_text_are_no_more_reason(legs, parts):
    """긴 글은 의미 검색에 조각마다 나온다. 조각마다 등수를 더하면 상관없는 영어 글이 질문의 낱말을 다 담은 글을 앞지른다."""
    found = _rank({**legs, "vector": ("museum",) * parts + legs["vector"]})
    first = mix_similarity(found, {"museum": 0.6, "asked": 0.58, "lock": 0.45}, found.cover)[0]
    assert first["node_id"] == "asked", [(i["node_id"], i["rerank_score"]) for i in found]


def test_next_to_a_text_with_each_word_there_is_nothing_to_make_up_for(before):
    """의미 검색이 찾지 못하고 낱말 검색 하나만 찾은 글이어도, 질문의 낱말을 다 담았으면 상관없는 영어 글이 앞지르지 않는다."""
    legs = {"vector": ("room0", "museum", "lock"), "bm25": ("asked",), "keyword": ("lock",)}
    found = _rank(legs)
    assert found.cover == 1 and _scores(legs) == before(_scores, legs)
    assert found[0]["node_id"] == "asked"


def test_a_row_without_a_node_is_not_a_text():
    row = {"node_id": None, "text": RIGHT, "source": "vector", "score": 1.0, "metadata": {}}
    legs = [[row, {**row, "node_id": "right"}], [{**row, "node_id": "coat", "text": TEXTS["coat"], "source": "bm25"}]]
    assert {i["node_id"]: i["rerank_score"] for i in Reranker().rerank(QUESTION, legs)}["right"] == 0.7579


def test_the_rank_part_is_at_most_one_and_gets_no_boost():
    """관계를 묻는 질문에서 그래프도 찾은 글이다. 가산을 곱하면 0.88이고, 상한이 없으면 1.16이다."""
    legs = {"vector": ("right",), "bm25": ("tyre",), "keyword": ("tyre",), "graph": ("right",)}
    assert _scores(legs, "자전거 배터리와 추위의 관계")["right"] == 0.79


def test_a_higher_score_of_today_stays(before):
    legs = {"vector": ("valve", "lock"), "bm25": ("valve",), "keyword": ("valve",)}
    valve = f"The KT4417 valve. {MUSEUM}"
    assert _scores(legs, "KT4417 자리", valve=valve) == before(_scores, legs, "KT4417 자리", valve=valve)


# ───────────────────── 앞선 글 ─────────────────────


def _order(legs: dict[str, tuple[str, ...]], cosine: dict[str, float], cover: float) -> list[str]:
    return [item["node_id"] for item in mix_similarity(_rank(legs), cosine, cover)]


@pytest.mark.parametrize("cover", [0.3, 0.6, 1.0])
@pytest.mark.parametrize("gap", [0.02, 0.05, 0.1])
def test_english_texts_do_not_pass_a_nearer_korean_answer(before, gap, cover):
    """질문의 낱말이 없는 우리말 답 뒤에 상관없는 영어 글 다섯이 있다. 가두지 않으면 답이 2~4위에서 7~9위로 밀린다."""
    legs = {"vector": ("near", *ROOMS, "tyre", "coat", "lock"), "bm25": ("tyre", "coat", "lock"), "keyword": ("tyre", "coat", "lock")}
    cosine = {"near": 0.62, **{room: 0.62 - gap - n / 1000 for n, room in enumerate(ROOMS)}, "tyre": 0.45, "coat": 0.42, "lock": 0.39}
    old, got = before(_order, legs, cosine, cover), _order(legs, cosine, cover)
    assert got.index("near") == old.index("near") < min(map(got.index, ROOMS)), (old, got)


@pytest.mark.parametrize("cover", [0.3, 0.6])
@pytest.mark.parametrize("ahead", [0, 1, 3])
def test_an_english_answer_does_not_pass_the_korean_texts_before_it(ahead, cover):
    """앞선 글이 없으면 첫 자리에 온다. 있으면 그 글들의 뒤에 머문다. 가두지 않으면 늘 첫 자리다."""
    cold = {"near": TEXTS["near"], "volt": "전지는 영하에서 전압이 먼저 떨어진다", "slow": "겨울에는 충전 속도도 느려진다"}
    first = tuple(cold)[:ahead]
    legs = {"vector": (*first, "right", "tyre", "coat", "lock"), "bm25": ("tyre", "coat", "lock"), "keyword": ("tyre", "coat", "lock")}
    cosine = {**{n: 0.64 - at / 1000 for at, n in enumerate(first)}, "right": 0.62, "tyre": 0.42, "coat": 0.4, "lock": 0.39}
    got = [item["node_id"] for item in mix_similarity(_rank(legs, **cold), cosine, cover)]
    assert all(got.index(node) < got.index("right") for node in first), got
    assert ahead or got[0] == "right"


def test_the_lowest_text_before_it_is_the_limit(before):
    """앞선 글마다 견준다. 뒤의 글과 보정을 받은 다른 영어 글은 막지 않는다."""
    words = {"bm25": ("tyre", "lock"), "keyword": ("tyre", "lock")}
    for first in (("near", "tyre"), ("tyre", "near")):
        got = _scores({"vector": (*first, "right"), **words})
        assert got["right"] == got["near"] < got["tyre"]
    free = _scores({"vector": ("coat", "room0", "right", "near"), "bm25": ("coat", "lock", "right"), "keyword": ("coat", "lock")})
    assert (free["right"], free["room0"]) == (0.6252, 0.5319)
    # 질문의 영문 이름이 없는 영어 글은 보정을 받지 않으므로 다른 글처럼 막는다.
    legs, question, right = {"vector": ("room0", "right"), **words}, f"BMS {QUESTION}", f"BMS. {RIGHT}"
    named = _scores(legs, question, right=right)
    assert named == before(_scores, legs, question, right=right) and named["right"] > named["room0"]


def test_a_text_counts_at_its_first_place():
    """긴 글은 조각마다 한 번씩 나온다. 뒤의 조각이 앞의 조각을 끌어내리지 않는다."""
    words = {"bm25": ("tyre",), "keyword": ("tyre",)}
    once, twice = (_scores({"vector": found, **words}) for found in (("right", "near"), ("right", "near", "right")))
    assert twice["right"] >= once["right"] > twice["near"]


def test_the_limit_does_not_lower_a_score_of_today(before):
    legs = {"vector": ("near", "right"), "bm25": ("right", "tyre"), "keyword": ("right", "tyre")}
    old, got = (run(_scores, legs, right=f"{RIGHT} 배터리") for run in (before, lambda ask, *a, **k: ask(*a, **k)))
    assert got == old and got["right"] > got["near"]


# ───────────────────── 보정하지 않는 후보 ─────────────────────


@pytest.mark.parametrize(("question", "text"), [
    ("cold battery", RIGHT),                                                   # 한글이 없는 질문
    (QUESTION, TEXTS["near"]),                                                 # 우리말 글
    (QUESTION, "id: cell_07, type: battery, unit: Ah, state: cold, in: rack"),  # 이름의 나열
    (QUESTION, f"{RIGHT} {TEXTS['near']}"),                                    # 우리말이 섞인 글
    (f"BMS {QUESTION}", RIGHT),                                                # 질문의 영문 이름이 없는 글
])
def test_another_question_or_text_stays_the_same(before, question, text):
    assert _scores(EXAMPLE, question, right=text) == before(_scores, EXAMPLE, question, right=text)


def test_a_question_of_numbers_stays_the_same(before):
    """영문 낱말도 한글도 없는 질문이다. 숫자는 영어 글에도 있을 수 있으므로 없다는 것에 뜻이 있다."""
    texts = {"lock": "2024 자전거 보관함의 자물쇠"}
    assert 0 < _rank(EXAMPLE, "2024 1117", **texts).cover < 1
    assert _scores(EXAMPLE, "2024 1117", **texts) == before(_scores, EXAMPLE, "2024 1117", **texts)


def test_a_text_that_the_vector_search_did_not_find_stays_the_same(before):
    legs = {"vector": ("lock",), "bm25": ("lock", "tyre"), "keyword": ("tyre", "right")}
    assert _scores(legs) == before(_scores, legs)
    assert _scores({**legs, "vector": ()}) == before(_scores, {**legs, "vector": ()})


def test_without_any_word_there_is_nothing_to_make_up_for(before):
    legs = {"vector": ("near", "right")}
    question = "겨울철 전동차 주행거리"
    assert _rank(legs, question).cover == 0
    assert _scores(legs, question) == before(_scores, legs, question)


@pytest.mark.parametrize(("text", "prose"), [
    (RIGHT, True), (RIGHT.upper(), True), ("", False), (TEXTS["near"], False),
    ("the of and to in", True), ("the of and to", False), ("the of and to the of", False),         # 다섯 가지여야 한다.
    ("the of and to in " + "a" * 28 + "가" * 4, True), ("the of and to in " + "a" * 27 + "가" * 4, False),  # 한글 하나에 영문 열
])
def test_english_prose(text, prose):
    assert _is_english_prose(text) is prose


@pytest.mark.parametrize("form", ["KT-4417", "KT 4417", "KT4417", "kt_4417"])
def test_a_code_counts_in_any_form_and_only_as_a_whole(form):
    """#1332: 답이 질문의 표기에 따라 달라지지 않는다."""
    question = f"{form} 밸브의 수명"
    assert all(_has_names(question, f"Replace the {each} valve") for each in ("KT-4417", "KT 4417", "KT4417", "kt_4417"))
    assert not any(_has_names(question, f"Replace the {each} valve") for each in ("KT-5500", "KT5500", "KT-44171", "XR-9", "KT"))


@pytest.mark.parametrize(("question", "text", "named"), [
    (QUESTION, "", True), ("BMS와 API의 차이", "the bms has an API", True), ("BMS와 API의 차이", "the BMS", False),
    ("API를 쓰는 법", "capital", False), ("5 V 전원", "a lamp", True), ("5kg 넘는 짐", "a lamp", True),
    ("KT-4417 또는 KT 4417의 뜻", "the KT4417 lamp", True), ("KT-4417 또는 KT 4417의 뜻", "the KT-5500 lamp", False),
    (" ".join(f"ZX-{n}" for n in range(1000, 1016)), " ".join(f"ZX-{n}" for n in range(1000, 1016)), True),
    # 열여섯이 넘는 코드는 번호를 다 확인하지 않으므로 보정하지 않는다.
    (" ".join(f"ZX-{n}" for n in range(1000, 1017)), " ".join(f"ZX-{n}" for n in range(1000, 1016)), False),
    ("KT-4417 BMS", "the KT4417 lamp", False), ("KT-4417과 QX-21의 차이", "the KT4417 lamp", False),
])
def test_each_latin_word_of_the_question_must_be_there(question, text, named):
    assert _has_names(question, text) is named


@pytest.mark.parametrize(("start", "end", "raised"), [
    (3993, "KT-4417 a", True), (3993, "KT-44170 a", False), (3993, "KT 44170", False), (3994, "KT-44170", False),
    (3993, "KT-4417", False),   # 여러 검색의 글을 합치면서 여기에서 잘렸을 수 있다.
    (3992, "KT-4417", True), (4001, "KT-4417 a", False),
    (200, "\nKT4417\n" + "valve\n" * 680, True), (3993, "KT-4417\na", True),   # 줄바꿈도 낱말을 나눈다.
])
def test_a_name_that_the_limit_cuts_is_not_a_name(before, start, end, raised):
    """앞 4,000자만 읽는다. 상한에 걸린 끝의 낱말은 온전한지 알 수 없다."""
    question = f"KT-4417 {QUESTION}"
    text = RIGHT.ljust(start) + end
    got, old = (run(_scores, EXAMPLE, question, right=text)["right"] for run in (lambda ask, *a, **k: ask(*a, **k), before))
    assert (got > old) is raised


def test_a_text_without_a_space_has_no_whole_word_at_the_limit(before):
    question, text = f"KT4417 {QUESTION}", "the/of/and/to/in/".ljust(3995, "/") + "KT44170"
    assert _scores(EXAMPLE, question, right=text) == before(_scores, EXAMPLE, question, right=text)


# ───────────────────── 저장소를 거치는 질의 ─────────────────────

KOREAN = {node: (TEXTS[node], 0.45) for node in ("tyre", "coat", "lock")}
CROWD = {f"crowd{n:02d}": (f"자전거 보관대 {n}번 안내", 0.3) for n in range(30)}
needs_fts = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")


@pytest.fixture(params=["five", "single", pytest.param("pg", marks=pytest.mark.skipif(not PG_URL, reason="no PG"))])
def load(request, tmp_path, monkeypatch):
    """``{노드: (글, 유사도)}``를 싣고 질문의 함수를 준다. 다섯 파일, 단일 파일, PostgreSQL 벡터다."""
    env: Any
    if request.param == "single":
        env, pack = SearchEnv(tmp_path / "single", monkeypatch, install=False), PACK

        def add(node: str, text: str, cosine: float) -> None:
            monkeypatch.setitem(_version_search_env.MARKS, text, [cosine, math.sqrt(1 - cosine * cosine), 0.0, 0.0])
            env.seed_source(node, text, node_id=node)
    else:
        env, pack = _Env(tmp_path, "pg" if request.param == "pg" else "sqlite-vec"), "a"

        def add(node: str, text: str, cosine: float) -> None:
            env.add(node, text, cosine, doc="both")

    def _load(texts: dict[str, tuple[str, float]]) -> Any:
        for node, row in texts.items():
            add(node, *row)

        def ask(question: str = QUESTION) -> list[tuple[str | None, float]]:
            if request.param == "single":
                monkeypatch.setitem(_version_search_env.MARKS, question, [1.0, 0.0, 0.0, 0.0])
            else:
                env.embed.cosine[question] = 1.0
            found = env.hybrid.query(question, pack_ids=[pack], limit=5, prefer_pack=False).results
            return [(r.node_id, r.score) for r in found]

        return ask

    yield _load
    env.close()
    if request.param == "pg":
        _drop_pg_table(env.vec)
    elif request.param == "five":
        env.vec.close()


@needs_fts
def test_the_answer_in_english_comes_first(load, before):
    ask = load({**KOREAN, **CROWD, "right": (RIGHT, 0.64)})
    old, got = before(ask), ask()
    assert (old[0][0], got[0][0]) == ("tyre", "right"), (old, got)
    assert [score for _, score in got] == sorted((score for _, score in got), reverse=True)
    asked = "Why does a bicycle battery wear out in the cold?"
    assert ask(asked) == before(ask, asked), "한글이 없는 질문은 그대로다"


@needs_fts
def test_a_nearer_korean_answer_stays_before_the_english_texts(load, before):
    ask = load({**KOREAN, **CROWD, "near": (TEXTS["near"], 0.7), **{room: (text, 0.66 - n / 100) for n, (room, text) in enumerate(ROOMS.items())}})
    old, got = ([node for node, _ in found] for found in (before(ask), ask()))
    assert got.index("near") == old.index("near") < min(got.index(room) for room in ROOMS if room in got), (old, got)


@needs_fts
def test_a_store_without_english_stays_the_same(load, before):
    ask = load({**KOREAN, **CROWD})
    assert ask() == before(ask)


@needs_fts
def test_a_failed_vector_search_stays_the_same(tmp_path, before):
    env = _Env(tmp_path)
    try:
        for node, row in {**KOREAN, "right": (f"{RIGHT} 배터리", 0.6)}.items():
            env.add(node, *row, doc="both")
        env.embed.broken = True

        def ask() -> Any:
            found = env.hybrid.query(QUESTION, pack_ids=["a"], limit=5)
            return [(r.node_id, r.score) for r in found.results], found.warnings

        got = ask()
        assert got == before(ask) and "right" in dict(got[0]) and got[1]
    finally:
        env.close()
        env.vec.close()
