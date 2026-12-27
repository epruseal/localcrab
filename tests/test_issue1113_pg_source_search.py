"""#1113, #559: the PostgreSQL source keyword search finds the forms of each word, and any word is enough.

The rules of one word that both stores share are in ``test_issue1063_word_forms.py``.
"""

from __future__ import annotations

import os
import random
import uuid

import pytest

from opencrab.stores import _source_fts_rank as frank
from opencrab.stores import pg_doc_store
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

PG_URL = os.environ.get("OPENCRAB_PG_TEST_URL")


@pytest.fixture
def pg():
    if not PG_URL:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    from sqlalchemy import create_engine, text

    schema = f"kw1113_{uuid.uuid4().hex[:12]}"
    engine = create_engine(PG_URL)
    try:
        yield pg_doc_store.PgDocStore(engine, schema=schema)
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def _fill(store, texts, **metadata):
    for key, text in texts.items():
        store.upsert_source(key, text, {"pack_id": "p", **metadata})


def _ids(store, question, limit=50, packs=("p",), **more):
    return [h["source_id"] for h in store.keyword_search(question, pack_ids=list(packs), limit=limit, **more)]


def test_a_word_finds_its_other_particles_and_no_longer_word(pg):
    _fill(pg, {"bare": "근로자", "subject": "근로자가", "of": "근로자의", "longer": "근로자대표", "other": "사용자"})
    for question in ("근로자를", "근로자", "근로자가 누구"):
        assert set(_ids(pg, question)) == {"bare", "subject", "of"}


@pytest.mark.parametrize("question", ["통상임금 산정기준 알려주세요", "통상임금 산정기준 좀 알려주세요"])
def test_a_short_word_does_not_change_the_rule(pg, question):
    _fill(pg, {"right": "통상임금 산정기준", "other": "퇴직금 지급기한"})
    assert _ids(pg, question) == ["right"]


def test_a_source_with_every_word_comes_first(pg):
    _fill(pg, {"common": "통상임금 " * 40, "rare": "산정기준 " * 40, "all": "통상임금 " + "다른 이야기 " * 200 + "산정기준",
               **{f"more{i}": "통상임금 안내" for i in range(8)}})
    assert _ids(pg, "통상임금의 산정기준은")[:2] == ["all", "rare"]  # 다음은 드문 낱말이다.


def test_an_underscore_is_no_wildcard(pg):
    _fill(pg, {"right": "설정값 a_b 설명", "wrong": "설정값 axb 설명"})
    for question in ("a_b AI", "a_b", "AI a_b를"):
        assert _ids(pg, question) == ["right"]


@pytest.mark.parametrize("name", [
    "ABC-1234", "TCP/UDP", "manual.txt", "v1.2.3", "node.js", "lantern_sync/main.py", "/usr/local/bin", "3.14", "A/S", "HTTP/1.1",
    "https://example.com/a/b?x=1", "/".join(f"w{i}" for i in range(80)),
])
def test_a_joined_name_is_found_as_written(pg, name):
    """PostgreSQL이 한 토큰으로 두거나 수의 부호로 읽는 이름도 질문과 원문에서 같은 이름이다."""
    _fill(pg, {"bare": f"새 {name} 설명", "joined": f"새 {name}에서 확인", "other": "새 장치 설명"})
    for question in (name, f"{name}에서", f"({name})", f"{name}를?"):
        assert set(_ids(pg, question)) == {"bare", "joined"}


@pytest.mark.parametrize("name", ["-123.456", "+150", "-15도", "~abc", "/mcp", "./run.sh", "C++"])
def test_a_name_with_a_sign_is_found_as_written(pg, name):
    _fill(pg, {"right": f"새 {name} 설명", "first": f"{name} 설명", "other": "새 장치 설명"})
    assert set(_ids(pg, name)) == {"right", "first"}


@pytest.mark.parametrize("plain, same", [
    ("해고를", "해고를, 해고를,"), ("해고를", "(해고를)"), ("TCP/UDP", "TCP/UDP TCP/UDP"), ("해고 징계", "해고/징계"),
])
def test_a_part_of_the_question_and_its_words_count_once(pg, plain, same):
    _fill(pg, {"a": "해고는 어렵다", "b": "징계 해고", "c": "TCP/UDP 설명", "d": "UDP 설명", "e": "TCP 해고"})
    scores = [{h["source_id"]: round(h["score"], 3) for h in pg.keyword_search(q, pack_ids=["p"], limit=9)} for q in (plain, same)]
    assert scores[0] == scores[1] != {}


def test_a_name_joined_to_hangul_is_not_the_name_alone(pg):
    _fill(pg, {"right": "LG전자는 크다", "wrong": "LG 세탁기"})
    assert _ids(pg, "LG전자를") == ["right"]


def test_the_number_of_a_code_is_found_alone(pg):
    _fill(pg, {"code": "ABC-1234 규정", "other": "ABC-1235 규정"})
    assert _ids(pg, "1234") == ["code"]


def test_words_joined_with_u318d_are_asked_apart(pg):
    """질문에서는 SQLite처럼 가른다. 원문에서는 한 낱말이라 적힌 그대로만 맞는다."""
    _fill(pg, {"joined": "해고\u318d징계 기준", "apart": "해고 기준", "other": "다른 기준"})
    assert set(_ids(pg, "해고\u318d징계")) == {"joined", "apart"}
    assert _ids(pg, "해고") == ["apart"]


def test_a_word_in_two_joined_names_finds_both(pg):
    _fill(pg, {"first": "TCP/UDP 설명", "second": "TCP/SCTP 설명", "other": "SCTP/IP 설명"})
    hits = pg.keyword_search("TCP/UDP와 TCP/SCTP", pack_ids=["p"], limit=9)
    assert {h["source_id"] for h in hits} == {"first", "second"}
    assert hits[0]["score"] == pytest.approx(hits[1]["score"], abs=1e-3)  # 두 이름 모두 낱말 TCP를 담는다.


def test_a_long_word_does_not_make_a_long_query():
    """서버 없이 돈다. 긴 낱말의 꼴을 모두 만들면 질문의 백 배가 넘는다."""
    for question in ("가" * 50_000, " ".join(f"a/x{i}" for i in range(5_000)), "a/" * 5_000):
        sizes = [len(text) for choices in pg_doc_store._search_words(question) for _shown, text in choices]
        assert max(sizes) < 3 * len(question) + 10_000


def test_many_long_names_of_one_word_are_searched(pg):
    """낱말 ``a``에 이은 이름을 다 모으면 서버가 "value is too big in tsquery"로 거부한다."""
    _fill(pg, {"right": "근로자", "other": "다른 이야기"})
    assert _ids(pg, "근로자 " + " ".join("a/" + "x" * 1000 + str(i) for i in range(1100))) == ["right"]


def test_words_that_are_long_together_are_searched(pg):
    """꼴까지 펼쳐 하나로 이으면 tsquery의 크기 한도(1MiB)를 넘는 질문이다."""
    _fill(pg, {"right": "근로자", "other": "다른 이야기"})
    many = [chr(97 + i) * size for size in (90, 1200) for i in range(26)] + [chr(97 + i) + "x" * 98 for i in range(26)]
    assert _ids(pg, " ".join(["근로자", *many, *(w[::-1] + "y" for w in many)])) == ["right"]


@pytest.mark.parametrize("question", [
    "근로자' | '사용자", "\\근로자\\", "근로자 & ! ( ) <-> :*", "근로자\x00를", "__ 근로자", "근로자 " + "가" * 3000,
    "근로자 " + "a/" * 200 + "b", "근로자 " + "a_" * 3000 + "b", "근로자" + ":" * 50 + "x", "근로자 " + " ".join(f"낱말{i}" for i in range(400)),
])
def test_no_question_breaks_the_search(pg, question):
    _fill(pg, {"right": "근로자", "other": "다른 이야기"})
    assert _ids(pg, question) == ["right"]


@pytest.mark.parametrize("question", ["", "  ", "?!", "__", "'"])
def test_a_question_without_a_word_finds_nothing(pg, question):
    _fill(pg, {"right": "근로자"})
    assert _ids(pg, question) == []


def test_other_packs_and_spaces_change_no_score(pg):
    """다른 팩의 행은 결과와 무게와 낱말의 읽기에 들지 않는다. space는 결과에서 행을 뺄 뿐이다."""
    _fill(pg, {"a": "해고 기준", "b": "해고는 어렵다", "c": "산정기준", "city": "고양은 넓다"}, space="s1")
    questions = ("해고의 산정기준", "고양이")
    before = [pg.keyword_search(q, pack_ids=["p"], limit=9) for q in questions]
    assert [h["source_id"] for h in before[1]] == ["city"]
    for i in range(9):
        pg.upsert_source(f"x{i}", "산정기준 해고 고양이가", {"pack_id": "q", "space": "s1"})
    assert [pg.keyword_search(q, pack_ids=["p"], limit=9) for q in questions] == before
    _fill(pg, {f"y{i}": "산정기준" for i in range(9)}, space="s2")
    both = pg.keyword_search(questions[0], pack_ids=["p"], limit=50, spaces=["s1", "s2"])
    assert len(both) == 12 and both == pg.keyword_search(questions[0], pack_ids=["p"], limit=50)
    one = [h for h in both if h["metadata"]["space"] == "s1"]
    assert pg.keyword_search(questions[0], pack_ids=["p"], limit=2, spaces=["s1"]) == one[:2]


def test_the_same_words_are_ordered_by_how_often_they_are_there(pg):
    _fill(pg, {"a": "해고 하나 둘 셋 넷", "b": "해고는 해고를 해고 셋 넷", "c": "해고 하나 둘 셋 넷"})
    hits = pg.keyword_search("해고", pack_ids=["p"], limit=9)
    assert [h["source_id"] for h in hits] == ["b", "a", "c"]
    assert hits[0]["score"] > hits[1]["score"] == hits[2]["score"]


def test_only_the_heaviest_rows_get_the_costly_rank(pg, monkeypatch):
    monkeypatch.setattr(pg_doc_store, "RANKED_ROWS", 3)
    _fill(pg, {**{f"a{i}": "통상임금 하나 둘 셋" for i in range(4)}, "0": "통상임금 " * 6, "c": "통상임금 하나 둘 셋 넷",
               "z": "통상임금 산정기준 " + "다른 이야기 " * 9})
    full = _ids(pg, "통상임금 산정기준")
    # "0"이 더 자주 적지만 길어서 순위를 받지 못한다. 나머지는 짧은 차례다.
    assert full == ["z", "a0", "a1", "a2", "a3", "c", "0"]


def test_the_order_is_the_same_for_each_limit_and_space(pg, monkeypatch):
    """상한은 한도와 space를 적용하기 전의 줄에 건다(#810 H-04)."""
    monkeypatch.setattr(pg_doc_store, "RANKED_ROWS", 3)
    rng = random.Random(7)
    for i in range(24):
        _fill(pg, {f"s{i:02}": " ".join(rng.choice(["해고", "해고", "임금", "기타"]) for _ in range(rng.randint(1, 6)))},
              space=f"s{i % 3}")
    for question in ("해고", "해고 임금"):
        full = pg.keyword_search(question, pack_ids=["p"], limit=50)
        for limit in (1, 2, 5, 9):
            assert pg.keyword_search(question, pack_ids=["p"], limit=limit) == full[:limit]
            for space in ("s0", "s1", "s2"):
                kept = [h for h in full if h["metadata"]["space"] == space][:limit]
                assert pg.keyword_search(question, pack_ids=["p"], limit=limit, spaces=[space]) == kept


def test_the_two_stores_find_the_same_sources(pg, tmp_path, monkeypatch):
    """한글 낱말의 규칙은 같다. 순위의 식은 다르다."""
    monkeypatch.setattr(frank, "COMMON_ROWS", 10_000)  # SQLite만 흔한 낱말을 적힌 꼴로만 찾는다.
    local = LocalSQLDocStore(str(tmp_path / "docs.db"))
    rng = random.Random(1113)
    stems = ["근로자", "고양이", "고양", "서울", "고속도로", "고속도", "임금", "규정", "회사", "수", "법", "어린이", "어린"]
    ends = ["", "", "를", "을", "은", "는", "이", "가", "의", "에서", "에서만", "로는", "나", "대표"]
    try:
        for i in range(120):
            text = " ".join(rng.choice(stems) + rng.choice(ends) for _ in range(rng.randint(1, 5)))
            for store in (local, pg):
                store.upsert_source(f"s{i}", text, {"pack_id": f"p{i % 3}"})
        for _ in range(60):
            question = " ".join(rng.choice(stems) + rng.choice(ends) for _ in range(rng.randint(1, 3)))
            packs = rng.sample(["p0", "p1", "p2"], rng.randint(1, 3))
            assert set(_ids(pg, question, 200, packs)) == set(_ids(local, question, 200, packs)), (question, packs)
    finally:
        local.close()
