"""#1332: 코드를 질문과 다른 꼴로 적은 글도 질문의 꼴로 적은 것처럼 찾고 센다.

저장소는 실제이고 임베딩만 가짜다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import math
import random
import re
import sqlite3
from collections import Counter
from typing import Any
from unittest.mock import patch

import pytest

from opencrab.common.pack_anchor import CREATOR, FORK_CREATOR, FORK_SOURCE
from opencrab.ontology import bm25, code_spell
from opencrab.ontology import query as query_module
from opencrab.ontology.code_spell import as_asked, codes, split_names
from opencrab.ontology.pack_registry import PackInfo, score_packs
from opencrab.ontology.reranker import _cross_scores
from opencrab.ontology.text_cues import (
    JOINED_WEIGHT,
    RARE_NAME,
    SURE_NAMES,
    Form,
    Word,
    code_phrases,
    names_before_endings,
    names_before_words,
    query_terms,
    question_words,
    sure_names,
    tokenize,
    words_and_names,
)
from opencrab.stores import _node_bm25_sqlite as node_index
from opencrab.stores import _source_fts_rank as source_rank
from opencrab.stores._fts_words import known_words
from opencrab.stores._source_fts_rank import phrases
from tests import test_issue1322_sure_names as sure_tests
from tests.bm25_reference import in_use as reference_in_use
from tests.test_issue1322_sure_names import _add, _ask
from tests.test_issue1322_sure_names import make as make  # noqa: F401 -- fixture
from tests.test_issue1379_question_endings import store as store  # noqa: F401 -- fixture

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

OTHER = {f"other{i:03d}": f"고양이 사료 {i}번 봉투를 햇볕에 말린다" for i in range(40)}
NEAR = {"next": "KT-4418 표시는 전원이 꺼진 것이다", "apart": "KT 부품 상자에 4417 개를 센다"}


# ───────────────────── 코드로 읽는 것 ─────────────────────


@pytest.mark.parametrize(("question", "forms"), [
    ("KT4417 뜻", {("kt", "4417")}), ("KT-4417은", {("kt4417",)}), ("KT 4417", {("kt4417",)}), ("kt_4417", {("kt4417",)}),
    ("신형 KT4417급", {("kt", "4417")}),
    ("YZXR1", {("yzx", "r1"), ("yzxr", "1"), ("yz", "xr1"), ("yz", "xr", "1"), ("yzx", "r", "1")}),
    ("YZ-X12", {("yzx12",), ("yzx", "12"), ("yz", "x", "12")}),
    ("AB-12-34", {("ab12", "34")}),                     # 숫자와 숫자 사이는 늘 나눈다.
    ("QX2.1", {("qx", "2", "1")}), ("QX.21", set()),    # 점도 늘 나눈다.
    ("DR-Z 400", {("dr", "z400"), ("drz", "400"), ("drz400",)}),
])
def test_the_forms_of_a_code(question, forms):
    [code] = codes(question)
    assert set(code.source_forms) == forms
    assert set(code.node_forms) | {code.node_words} == {*forms, code.source_words, *(("_".join(form),) for form in (*forms, code.source_words))}
    assert all(len(form) > 1 and any("_" in word for word in form) for form in code.mixed_forms)  # #1438
    assert {tuple("_".join(form).split("_")) for form in code.mixed_forms} <= {*forms, code.source_words}


@pytest.mark.parametrize("question", [
    "", "이송 벨트가 멈추면", "lantern_sync error", "lanternSync", "API HTTP error", "2024년 12월 3일", "2024-12-03", "220V 5G 10kW용", "30분이면",
    "3.5", "M4", "A-3동", "A4면", "LG전자", "7Zip", "신형KT4417", "KT-4417 KT4417", "KT 4417은 kt-4417이다", "a1b2c3d4", "ABCDEFGHIJKLMNOPQRSTUVW123",
])
def test_no_code(question):
    """한 코드를 두 꼴로 적은 질문은 두 꼴을 이미 찾는다. 단위가 붙은 숫자와 너무 짧은 것은 코드가 아니다."""
    assert codes(question) == () and code_phrases(question) == {} and as_asked(question, "KT-4417 A 3") == "KT-4417 A 3"


def test_a_code_with_many_places_splits_only_where_the_question_splits_it():
    """꼴이 너무 많아지지 않게, 나눌 자리가 넷을 넘으면 질문이 나눈 자리에서만 잇거나 나눈다."""
    assert codes("AB12-CD34-E5")[0].source_forms == [("ab12", "cd34e5"), ("ab12cd34", "e5"), ("ab12cd34e5",)]
    assert len(codes("QX1-R20")[0].source_forms) == 2 ** 3 - 1
    assert len(codes("ABCDE1-FGHIJ1")[0].source_forms) == 2 ** 3 - 1, "영문의 안쪽 자리까지 나누면 너무 많다"
    assert [code.name for code in codes("the 3M1234")] == ["3m1234"]


def test_a_long_question_makes_few_patterns(monkeypatch):
    """코드마다 정규식과 구문이 든다. 팩 고르기는 빈칸으로 나눈 코드만 보므로 아무것도 만들지 않는다."""
    made: list[str] = []
    real = code_spell._code
    monkeypatch.setattr(code_spell, "_code", lambda asked: made.append(asked) or real(asked))
    question = " ".join(f"QX {i} ZX{i}" for i in range(4400, 4500))
    assert len(code_spell.spaced_codes(question)) == 100 and made == []
    assert len(codes(question)) == len(made) == code_spell._MOST_CODES


@pytest.mark.parametrize("question", [
    "CPU 90도 넘으면 위험해?", "TV 100만 원 이하", "GPU 8장", "API 30초", "MT 100인 이상", "CPU 90% 넘으면", "SSD 512GB", "SSD 512GB는",
    "LOG 17:35", "RAM 16 GB", "CPU 90 ℃", "USD 50-60", "KT 125cc", "KT 2nd",
    "in 2024", "from 110 to 730 volts", "The 300 a 730", "It's 300"])
def test_a_word_and_a_number_are_not_always_a_code(question):
    """빈칸 뒤의 숫자에 세는 말이나 단위가 붙거나 앞이 영어의 짧은 기능어이면 코드가 아니다. 낱말도 코드가 없을 때처럼 나눈다."""
    assert codes(question) == () and split_names(question) == set()
    assert not {name for _token, name in words_and_names(question) if name and name.isdecimal()}
    assert not [word for word in question_words(question) if word.token.isdecimal() and word.stems]


@pytest.mark.parametrize(("question", "sure"), [
    ("KT 4417로", True), ("KT 4417급", True), ("KT-4417도", True), ("KT-4417인", True), ("IS 300", True), ("PC 2 설정", False), ("AI 3 대 강국", False), ("PC-2 설정", True), ("PC 12", True), ("KT\u20114417", True), ("B-101호", False)])
def test_the_word_after_a_code_tells_whether_it_is_sure(question, sure):
    [code] = codes(question)
    assert code.sure == sure


@pytest.mark.parametrize(("question", "text", "read"), [
    ("A730", "a 730 page. A 730 page. A-730은 A730", "a 730 page. A 730 page. A730은 A730"),
    ("S47", "The company's 47 stores. COMPANY\u2019S 47. size s 47 S 47", "The company's 47 stores. COMPANY\u2019S 47. size s 47 S47"),
    ("NO47", "No 47 no 47 No.47 NO 47 no-47", "No 47 no 47 No.47 NO47 NO47"),
    ("CPU90", "CPU 90도 CPU 90% CPU 90.5 CPU 90은 CPU-90도", "CPU 90도 CPU 90% CPU 90.5 CPU90은 CPU90도"),
    ("K1200R", "k 1200 r, K 1200R", "K1200R, K1200R"),
    ("KT4417", "KT 4417개 KT 4417급 kt 4417, KT, 4417", "KT 4417개 KT4417급 KT4417, KT, 4417")])
def test_a_text_has_a_code_only_where_a_reader_sees_one(question, text, read):
    assert as_asked(question, text) == read


def test_a_text_without_each_number_of_a_code_costs_no_pattern():
    """숫자는 어느 꼴에서도 나뉘지 않는다. 그래서 숫자가 하나라도 없는 글은 정규식 없이 그대로다."""
    [code] = codes("QX7-R20")
    for text in ("", "숫자가 없는 글", "QX7만 있다", "R20만 있다", "7과 20", "QX 7 R20, qx7r20", "QX77 R200"):
        assert code.read(text) == code._replace(digits=()).read(text), text
    unread = code._replace(pattern=None)
    assert [unread.read(text) for text in ("숫자가 없는 글", "QX7만 있다", "R20만 있다")] == ["숫자가 없는 글", "QX7만 있다", "R20만 있다"]


@pytest.mark.parametrize(("question", "names"), [
    ("KT-4417", {"kt4417"}), ("kt-4417인데", {"kt4417"}), ("KT 4417로", {"kt4417"}), ("DR-Z 400", {"drz400"}), ("KT_4417", set()),
    ("kt 4417", set()), ("Kt 4417", set()), ("KT4417", set()),    # 붙여 쓴 것은 전부터 확실한 이름이다.
    ("ABS 2007", set()), ("ABS-2007", set()), ("ABS-12007", {"abs12007"}), ("QX2.1", set()),
])
def test_a_split_code_can_be_a_sure_name(question, names):
    assert split_names(question) == names <= sure_names(question)


def test_a_text_reads_in_the_form_of_the_question():
    text = "yzx-r1은 kt 4417, KT\u20134417급 kt_4417이다. KT-44170 XKT-4417 KT4417a KT.4417 KT, 4417 KT--4417"
    assert as_asked("KT4417 YZXR1", text) == "YZXR1은 KT4417, KT4417급 KT4417이다. KT-44170 XKT-4417 KT4417a KT.4417 KT, 4417 KT--4417"
    assert as_asked(r"QX-2.1", "qx2.1 QX 2 1 QX21") == "QX-2.1 QX-2.1 QX21"


def test_a_document_has_the_words_of_the_text_in_the_form_of_the_question():
    """코드의 낱말만 바꿔 세어도 바꾼 글을 처음부터 나눈 것과 같다."""
    rng = random.Random(1332)
    parts = ["KT-4417", "KT4417", "kt 4417", "KT_4417", "4417", "KT", "YZX-R1", "yzxr1", "QX.21", "qx 21", "은", "급이다", "제품", " ", " ", ", ", "\n", "-", "_", ".", "é", "Ab"]
    changed = 0
    for question in ("KT4417", "KT-4417 뜻", "kt_4417 YZXR1", "KT 4417은 QX.21 YZX-R1"):
        respelled = bm25.Respelled(question, tokenize(question))
        for n in range(400):
            text = "".join(rng.choices(parts, k=rng.randrange(1, 14)))
            respelled.add(n, tokenize(text), text)
            own, read = respelled.terms[n]
            assert (own, read) == (Counter(tokenize(text)), Counter(tokenize(as_asked(question, text)))), (question, text)
            changed += own != read
    assert changed > 100  # 바뀐 글이 충분히 있어야 견준 뜻이 있다.


# ───────────────────── 뒤에 붙은 한글 ─────────────────────


@pytest.mark.parametrize(("question", "endings", "words"), [
    ("KT-4417인데", {"4417인데": "4417"}, {}), ("KT-4417급", {}, {"4417급": "4417"}), ("KT4417급", {}, {"KT4417급": "KT4417"}),
    ("B-101호", {}, {"101호": "101"}), ("KT 4417급", {}, {"4417급": "4417"}), ("KT 4417이면", {"4417이면": "4417"}, {}),
    ("HTTP 30분이면", {}, {}), ("A-3동", {}, {}), ("A-3인데", {}, {}), ("KT-4417은", {}, {}), ("lanternSync모듈", {}, {}),
])
def test_the_end_of_a_code_before_hangul(question, endings, words):
    assert names_before_endings(question) == endings and names_before_words(question) == {**endings, **words}


@pytest.mark.parametrize(("question", "want"), [
    ("KT 4417로", [Word("KT", ("KT",)), Word("4417로", ("4417",))]),
    ("KT-4417급", [Word("KT", ("KT",)), Word("4417급", ("4417급",)), Word("4417", ("4417",))]),
    ("A-3동", question_words("A-3동")), ("KT-4417", [Word("KT", ("KT",)), Word("4417", ("4417",))]),
])
def test_the_words_of_the_source_search(question, want):
    assert phrases(question) == want


def test_the_number_of_a_code_before_hangul_is_a_form_of_the_word():
    terms, forms = query_terms("KT-4417급")
    assert forms["4417"] == forms["4417은"] == Form("4417급", JOINED_WEIGHT, True, other=True)
    assert [t for t in terms if t not in forms] == ["kt"]


def test_the_node_search_looks_for_the_last_word_with_particles():
    terms, forms = query_terms("What is KT-4417?")
    assert [t for t in terms if t not in forms] == ["what", "is", "kt", "4417"] and forms["4417은"].name == forms["4417이다"].name == "4417"
    assert not {"4417만", "4417도", "4417과", "kt은"} & forms.keys()  # "4417도"는 온도일 수 있다.
    assert query_terms("KT-417 page 3") == (["kt", "417", "page", "3"], {})  # 색인에는 "417은"의 조각 "417"이 있다.


# ───────────────────── 두 검색의 답 ─────────────────────

WRITTEN = ["KT-4417 표시는", "KT4417 표시는", "KT 4417을 보면", "KT4417은", "KT_4417 표시는", "KT-4417입니다"]
ASKED = ["KT4417 뜻", "KT4417", "KT-4417 뜻", "KT 4417로 멈춤", "KT 4417급", "KT 4417인데", "KT-4417인데", "KT-4417급", "KT4417급", "KT4417인데", "KT-4417 error"]


def _lines(outcome: Any) -> list[str]:
    return [line for line in outcome.warnings if line.startswith("question: ")]


@pytest.mark.parametrize("where", ["source", "node"])
@pytest.mark.parametrize("written", WRITTEN)
def test_every_form_finds_every_form(store, monkeypatch, where, written):  # noqa: F811
    rows = {**OTHER, **NEAR, "right": f"{written} 이송 벨트의 장력이 풀린 것이다"}
    of_sources, of_nodes, ask = store({}, rows) if where == "source" else store(rows, {})
    search = of_sources if where == "source" else of_nodes
    for question in ASKED:
        hits = {h["node_id"]: h for h in search(question)}
        assert hits["right"][SURE_NAMES] == ("kt4417",) and hits["right"][RARE_NAME], question
        assert search(question).absent_names.isdisjoint({"kt4417"}), question
        assert all(SURE_NAMES not in hits[near] for near in NEAR if near in hits), question
        outcome = ask(question)
        assert outcome.results[0].node_id == "right" and _lines(outcome) == [], question


@pytest.mark.parametrize("where", ["source", "node"])
@pytest.mark.parametrize(("forms", "near"), [
    (["LMNO-512", "LMNO512", "LMNO 512", "lmno_512"], ["LMNO-513 표시", "LMNO 상자에 512 개"]),
    (["QX7-R20", "QX7R20", "QX-7R20", "QX-7-R20", "QX 7R20"], ["QX7-R21 표시", "R20 부품 상자", "QX 부품"]),
    (["ZT-12", "ZT12", "ZT 12", "zt_12"], ["ZT-13 표시", "ZT 상자에 12 개"])])
def test_a_code_of_another_shape_is_found_in_every_form(store, where, forms, near):  # noqa: F811
    """글자가 넷인 코드, 조각이 넷인 코드, 숫자가 둘인 코드도 같다. ``QX7``과 ``R20``은 저마다도 확실한 이름이다."""
    for written in forms:
        rows = {**OTHER, **{f"near{i}": text for i, text in enumerate(near)}, "right": f"{written} 이송 벨트의 장력이 풀린 것이다"}
        of_sources, of_nodes, ask = store({}, rows) if where == "source" else store(rows, {})
        for asked in forms:
            name = asked.lower() if "_" in asked else re.sub(r"\W", "", asked).lower()
            hits = (of_sources if where == "source" else of_nodes)(f"{asked} 뜻")
            assert [hit["node_id"] for hit in hits if name in hit.get(SURE_NAMES, ())] == ["right"], (written, asked)
            outcome = ask(f"{asked} 뜻")
            assert outcome.results[0].node_id == "right" and _lines(outcome) == [], (written, asked)


def _told(hits: Any) -> Any:
    return [[(h["node_id"], h["score"], h.get(RARE_NAME), h.get(SURE_NAMES)) for h in part] for part in (hits, hits.more)], hits.common_names


def _nodes(hq: Any, question: str, limit: int = 5, **kw: Any) -> Any:
    return hq._bm25_search_with_warnings(question, pack_ids=["a"], spaces=kw.pop("spaces", None), limit=limit)[0]


@pytest.mark.parametrize("spaces", [None, ["evidence"]])
def test_the_ways_to_search_the_nodes_agree(make, monkeypatch, spaces):  # noqa: F811
    """배열의 계산, 참조 구현, 메모리 색인의 답이 같다. 찾는 범위 밖의 글은 답에 없고, 다른 공간의 글은 문서 빈도에 든다."""
    rows = {f"r{i}": f"{written} 벨트 {'참고 ' * i}" for i, written in enumerate(WRITTEN)}
    hq = make({**OTHER, **NEAR, **rows, "mixed": "KT 부품 KT4417 상자", "z": "ZX90R과 YZX-R1"})
    _add(hq, {"away": "KT 4417 다른 공간"}, space="resource")
    _add(hq, {f"secret{i}": f"KT 4417 다른 팩 {i}" for i in range(20)}, pack="secret")
    questions = [*ASKED, "KT 부품 KT4417", "kt 4417 벨트", "ZX-90R yzxr1", "KT4417 ZX90R YZXR1", "벨트 참고"]
    for limit in (1, 3, 50):
        for question in questions:
            cut = _told(_nodes(hq, question, limit, spaces=spaces))
            with reference_in_use():
                whole = _told(_nodes(hq, question, limit, spaces=spaces))
            with monkeypatch.context() as patch:
                patch.setattr(hq, "_node_index_store", lambda: None)
                memory = _told(_nodes(hq, question, limit, spaces=spaces))
            assert cut == whole == memory, (question, limit)
            found = {node for part in cut[0] for node, *_ in part}
            assert not any(node.startswith("secret") for node in found) and ("away" in found) <= (spaces is None)


def test_another_form_takes_no_score_from_a_document(make):  # noqa: F811
    """글을 질문의 꼴로 읽으면 "KT"와 "4417"이 없어지지만, 그 글은 본디의 점수를 잃지 않는다."""
    hq = make({**OTHER, "right": "KT-4417"})
    [before] = [h["score"] for h in _nodes(hq, "KT, 4417")]
    [after] = [h["score"] for h in _nodes(hq, "KT, 4417, KT4417")]
    assert after == before > 0


@pytest.mark.parametrize("memory", [False, True])
def test_a_document_counts_in_any_form(make, memory):  # noqa: F811
    """문서 빈도는 어느 꼴이든 그 코드가 든 글의 수다. 열한 글이면 질문의 꼴로 적은 글만 드문 이름을 가진 글이다."""
    forms = ["KT-4417", "KT4417", "KT 4417"]
    rows = {f"r{i}": f"{forms[i % 3]} 벨트 {i}" for i in range(10)}
    hq = make({**OTHER, **rows}, {**OTHER, **rows}, memory=memory)
    for question in ("KT4417", "KT-4417"):
        assert all(h[SURE_NAMES] == ("kt4417",) for hits in (_nodes(hq, question, 20), hq._fts_search(question, None, 20, pack_ids=["a"])) for h in hits)
    _add(hq, {"last": "KT 4417 끝"}, {"last": "KT 4417 끝"})
    if not memory:
        assert hq._doc_store.node_bm25_sync_pending() == 0
    for question, own in (("KT4417", {"r1", "r4", "r7"}), ("KT-4417", {"r0", "r3", "r6", "r9"})):
        for hits in ([] if memory else [_nodes(hq, question, 20)]) + [hq._fts_search(question, None, 20, pack_ids=["a"])]:
            assert {h["node_id"] for h in hits if SURE_NAMES in h} == own and len(hits) == 11 and hits.common_names == set()


@pytest.mark.parametrize("where", ["node", "memory", "source"])
@pytest.mark.parametrize(("asked", "other"), [("KT4417", "KT-4417"), ("KT4417", "KT_4417"), ("KT-4417", "KT4417"), ("KT-4417", "KT 4417"), ("KT4417용", "KT-4417")])
@pytest.mark.parametrize(("own", "others"), [(3, 12), (3, 7), (11, 0), (11, 5), (0, 12)])
def test_a_code_that_is_rare_as_the_question_writes_it_stays_rare(make, asked, other, own, others, where):  # noqa: F811
    """모든 꼴을 더하면 흔해도 질문의 꼴로 적은 글이 드물면, 그 글만 드문 이름을 가진 글이다. 상한 뒤에 더하는 글도 같다."""
    code = asked.removesuffix("용").upper()
    rows = {**OTHER, **{f"own{i:02d}": f"{code if i % 2 else code.lower()} 벨트 점검 {'장력 ' * i}" for i in range(own)},
            **{f"way{i:02d}": f"{other} 벨트 {i}" for i in range(others)}}
    hq = make(rows if where != "source" else {}, rows if where == "source" else {}, memory=where == "memory")
    marked = {f"own{i:02d}" for i in range(own)} | {f"way{i:02d}" for i in range(others)} if own + others <= 10 else {
        f"own{i:02d}" for i in range(own)} if 0 < own <= 10 else set()
    for limit in (1, 50):
        hits = hq._fts_search(f"{asked} 벨트", None, limit, pack_ids=["a"]) if where == "source" else _nodes(hq, f"{asked} 벨트", limit)
        for mark in (RARE_NAME, SURE_NAMES):
            assert {h["node_id"] for h in (*hits, *hits.more) if mark in h} == marked, (limit, mark)
        assert hits.common_names == (set() if marked else {"kt4417"}) and all(SURE_NAMES in h for h in hits.more)


@pytest.mark.parametrize("where", ["node", "source"])
def test_a_text_that_counts_with_a_code_does_not_name_it(make, where):  # noqa: F811
    """``both``는 다른 코드 때문에 읽는 글이다. 거기에 적힌 "KT-4417호"도 KT-4417이 아니다."""
    rows = {**OTHER, "right": "KT-4417 벨트", "unit": "KT-4417호 벨트", "joined": "KT4417호 벨트", "both": "KT-4417호 ZX9054 벨트"}
    hq = make(rows) if where == "node" else make({}, rows)
    hits = _nodes(hq, "KT-4417 벨트") if where == "node" else hq._fts_search("KT-4417 벨트", None, 5, pack_ids=["a"])
    assert [h["node_id"] for h in hits if SURE_NAMES in h] == ["right"]
    question = "KT-4417 ZX-9054"
    hits = _nodes(hq, question) if where == "node" else hq._fts_search(question, None, 5, pack_ids=["a"])
    assert {h["node_id"]: h[SURE_NAMES] for h in hits if SURE_NAMES in h} == {"right": ("kt4417",), "both": ("zx9054",)}


def test_the_text_that_the_question_names_stays_before_the_other_forms(make, monkeypatch):  # noqa: F811
    """다른 꼴의 글이 많아 코드가 흔해져도, 유사도만 높은 상관없는 글이 앞에 오지 않는다."""
    monkeypatch.setattr(sure_tests, "_embed", lambda texts: [[c, math.sqrt(1 - c * c)] for c in (
        0.1 if "KT" in text and "?" not in text else 1.0 for text in texts)])
    rows = {**OTHER, "right": "KT4417 표시는 장력이 풀린 것이다", **{f"way{i:02d}": f"KT-4417 점검 일지 {i}" for i in range(12)}}
    for hq in (make(rows), make(OTHER, rows)):
        assert _ask(hq, "What does KT4417 mean?").results[0].node_id == "right"


def test_the_words_of_an_index_are_the_same_in_one_read_and_one_by_one(make):  # noqa: F811
    """끝의 한글만 다른 낱말을 한 번에 읽어도 하나씩 찾은 것과 같다. 색인에 없는 앞부분의 구문을 빼도 찾는 글이 같다."""
    texts = ["KT4417은", "KT4417이다", "kt4417힣", "KT44170은", "KT_4417", "KT_4417인", "KT-4417", "4417은 4417입니다", "KT44 17", "YZX R1은", "YZX-R2", "yz xr1"]
    hq = make({**OTHER, **{f"r{i}": text for i, text in enumerate(texts)}}, {f"r{i}": text for i, text in enumerate(texts)})
    words = {word for question in ("KT4417", "KT-4417", "YZXR1") for end, before in code_phrases(question).items() for word in (end, *(w for each in before for w in each))}
    for conn, table in ((hq._doc_store._conn, node_index.VROW), (hq._doc_store._fts_read_conn(), f"temp.{source_rank.WORD_LIST}")):
        have = {word for word, in conn.execute(f"SELECT DISTINCT term FROM {table}")}
        assert known_words(conn.execute, table, words) == words & have and len(words & have) > 6
    for question, want in (("KT4417", {"r0", "r1", "r4", "r5", "r6"}), ("YZXR1", {"r9", "r11"})):
        for hits in (_nodes(hq, question, 50), hq._fts_search(question, None, 50, pack_ids=["a"])):
            assert {h["node_id"] for h in hits} - {"r2"} == want, question


def test_a_pack_outside_the_scope_changes_nothing(make):  # noqa: F811
    rows = {**OTHER, "right": "KT-4417 벨트"}
    alone, beside = make(rows, rows), make(rows, rows)
    secret = {f"secret{i}": text for i in range(12) for text in [f"KT4417 KT 4417 KT4499 {i}"]}
    _add(beside, secret, secret, pack="secret")
    for question in ("KT4417 벨트", "KT 4417", "KT4499", "KT-4499", "KT4499급"):
        for search in (_nodes, lambda hq, q: hq._fts_search(q, None, 5, pack_ids=["a"])):
            one, two = search(alone, question), search(beside, question)
            assert _told(one) == _told(two) and one.absent_names == two.absent_names
        assert _lines(_ask(alone, question)) == _lines(_ask(beside, question))


@pytest.mark.parametrize("memory", [False, True])
def test_too_many_documents_are_left_as_they_are(make, monkeypatch, memory):  # noqa: F811
    hq = make({**OTHER, "one": "KT-4417 벨트", "two": "KT 4417 상자"}, memory=memory)
    monkeypatch.setattr(bm25, "MOST_RESPELLED", 2)
    assert {h["node_id"] for h in _nodes(hq, "KT4417")} == {"one", "two"}
    monkeypatch.setattr(bm25, "MOST_RESPELLED", 1)
    hits = _nodes(hq, "KT4417")
    assert list(hits) == [] and not hits.absent_names, "읽지 않은 글에 있으므로 없다고 하지 않는다"
    if not memory:
        assert _nodes(hq, "KT4418").absent_names == {"kt4418"}


@pytest.mark.parametrize("where", ["source", "node"])
def test_a_missing_code_is_told_and_a_found_one_is_not(store, where):  # noqa: F811
    rows = {**OTHER, "right": "KT-4417 표시", "other": "KT4425 표시"}
    _, _, ask = store({}, rows) if where == "source" else store(rows, {})
    for question, told in (("KT4418 사료", True), ("KT4418인데 사료", True), ("KT4418급 사료", False), ("KT4417 사료", False), ("KT-4425 사료", False)):
        lines = _lines(ask(question))
        assert len(lines) == told and all("KT4418" in line for line in lines), question


def test_a_result_with_another_form_stops_the_warning(make, monkeypatch):  # noqa: F811
    """두 검색이 세지 못한 글이라도 답에 그 코드가 다른 꼴로 있으면 없다고 하지 않는다."""
    hq = make({**OTHER, "right": "KT-4417 표시"})
    for name in ("_bm25_search_with_warnings", "_fts_search"):
        search = getattr(hq, name)
        empty = sure_tests.WordHits(absent_names=frozenset({"kt4417", "kt4418"}))
        monkeypatch.setattr(hq, name, lambda *a, _pair=search.__name__.startswith("_bm25"), _empty=empty, **kw: (_empty, []) if _pair else _empty)
    assert _lines(_ask(hq, "KT4417 뜻", limit=50)) == []
    assert len(_lines(_ask(hq, "KT4418 뜻", limit=50))) == 1


@pytest.mark.parametrize("question", ["B-101호", "A-3동"])
def test_a_unit_after_a_code_is_still_found_alone(make, question):  # noqa: F811
    rows = {**OTHER, "room": f"{question.split('-')[1]}에서 만난다", "whole": f"{question}에서 만난다"}
    for hq, search in ((make(rows), _nodes), (make({}, rows), lambda hq, q: hq._fts_search(q, None, 5, pack_ids=["a"]))):
        assert {h["node_id"] for h in search(hq, question)[:2]} == {"whole", "room"}


@pytest.mark.parametrize("memory", [False, True])
def test_the_written_word_with_a_code_is_still_found(make, memory):  # noqa: F811
    hq = make({**OTHER, "joined": "MP3플레이어를 끈다"}, memory=memory)
    for question in ("MP3플레이어", "MP3플레이어를"):
        assert _nodes(hq, question)[0]["node_id"] == "joined"


def test_an_old_fork_anchor_with_another_form_stays(make):  # noqa: F811
    """원본 팩 id를 뺀 글이 코드를 다른 꼴로 담고 있으면 그 닻은 맞은 글이다(#1171)."""
    hq = make(OTHER)
    hq._doc_store.upsert_node_doc("evidence", "Evidence", "anchor", {
        "text": "KT-4417 표시", "pack_id": "a", FORK_SOURCE: "원본", CREATOR: FORK_CREATOR})
    assert hq._doc_store.node_bm25_sync_pending() == 0
    assert "anchor" in [r.node_id for r in _ask(hq, "KT4417").results]


def test_the_cross_score_reads_the_form_of_the_question():
    texts = {"same": "KT4417 벨트 장력", "split": "KT-4417 벨트 장력", "next": "KT-4418 벨트 장력"}
    scores = _cross_scores("KT4417 장력", texts, (0, {}))
    assert scores["same"] == scores["split"] == 1.0 > scores["next"] > 0


# ───────────────────── 코드로 보이기만 하는 글 ─────────────────────


@pytest.mark.parametrize("where", ["source", "node"])
@pytest.mark.parametrize(("question", "right", "wrong"), [
    ("CPU 90도 넘으면 위험해?", "CPU 90도 이상은 위험하다. 냉각을 점검한다", "CPU 90% 사용률 경고를 보낸다"),
    ("TV 100만 원 이하 추천", "TV 100만 원 이하 제품을 추천한다", "TV 100 인치 제품 목록이다")])
def test_a_measure_after_a_word_marks_no_text(store, where, question, right, wrong):  # noqa: F811
    """질문과 똑같이 적은 글을 두고 숫자만 같은 글이 드문 식별자의 몫을 받지 않는다."""
    rows = {**OTHER, "right": right, "wrong": wrong}
    of_sources, of_nodes, ask = store({}, rows) if where == "source" else store(rows, {})
    hits = (of_sources if where == "source" else of_nodes)(question)
    assert hits[0]["node_id"] == "right" and not any(SURE_NAMES in hit for hit in hits)
    assert ask(question).results[0].node_id == "right"


LOOKS = {  # 코드로 보이기만 하는 질문과, 답이 될 글. 뒤의 셋은 코드이지만 글에는 적힌 꼴만 있다.
    "CPU 90도 넘으면": "CPU 90도 이상은 위험하다", "TV 100만 원 이하": "TV 100만 원 이하 제품을 추천한다", "USD 100만 이상": "USD 100만 넘게 보낸다",
    "GPU 8장으로": "GPU 8장을 꽂는다", "API 3개": "API 3개를 연다", "CPU 90도": "CPU 90도 경고", "VIP 100인": "VIP 100인 초대", "PDF 12면": "PDF 12면을 연다",
    "HTTP 30초": "HTTP 30초 제한", "MT 100인 이상": "MT 100인 버스", "CPU 90% 넘으면": "CPU 90% 경고", "SSD 512GB는": "SSD 512GB를 단다",
    "from 110 to 730 volts": "It runs from 110 to 730 volts", "It's 300": "It's 300 now",
    "A100 GPU 메모리": "A100 GPU 메모리 용량", "S24 배터리": "S24 배터리 용량", "TO730 사료": "TO730 사료 봉투"}


@pytest.mark.parametrize("question", LOOKS)
def test_a_question_that_only_looks_like_a_code_keeps_its_answer(store, monkeypatch, question):  # noqa: F811
    """코드를 모를 때와 두 검색의 결과, 최종 답과 경고, 고른 팩이 모두 같다."""
    near = ["a 100 percent cotton shirt", "The men's 24 shops", "TV 100 화면", "CPU는 90 넘게", "GPU, 8", "PDF 1 2", "She wrote a 730 page book", "It goes to 730"]
    rows = {**OTHER, **{f"near{i}": text for i, text in enumerate(near)}, "right": LOOKS[question]}
    of_sources, of_nodes, ask = store(rows, rows)
    packs = [PackInfo(pack_id=f"p{i}", title=title) for i, title in enumerate(("명산 100 안내", "90 모음", "8 기 동문", "3 대 이야기", "12 간지", "300 용사", "512 마을"))]

    def answer() -> Any:
        outcome = ask(question)
        return (_told(of_sources(question)), of_sources(question).absent_names, _told(of_nodes(question)), of_nodes(question).absent_names,
                [(r.node_id, r.score) for r in outcome.results], outcome.warnings, score_packs(question, packs))

    now = answer()
    monkeypatch.setattr(code_spell, "_CODE_RE", re.compile("(?!)"))
    codes.cache_clear()
    try:
        assert now == answer()
    finally:
        codes.cache_clear()
    assert now[4][0][0] == "right" or not re.search("[가-힣]", question)  # 한글이 없는 질문은 유사도가 정한다(#1314).


def test_a_measure_after_a_word_chooses_no_pack():
    packs = [PackInfo(pack_id="hills", title="명산 100 안내")]
    assert score_packs("TV 100만 원 이하 추천", packs) == []


@pytest.mark.parametrize("where", ["source", "node"])
@pytest.mark.parametrize(("question", "text"), [
    ("S47 사료", "The company's 47 stores sell furniture"), ("A730 사료", "She wrote a 730 page book"), ("TO730 사료", "It runs from 110 to 730 volts"),
    ("KT4417 사료", "부품은 KT, 4417 개를 센다"), ("NO47 사료", "No.47 펌프를 점검한다"), ("CPU90 사료", "CPU 90도 이상은 위험하다")])
def test_a_text_that_only_has_the_words_of_a_code_does_not_hide_that_it_is_absent(store, where, question, text):  # noqa: F811
    rows = {**OTHER, "near": text}
    of_sources, of_nodes, ask = store({}, rows) if where == "source" else store(rows, {})
    name = question.split()[0]
    hits = (of_sources if where == "source" else of_nodes)(question)
    assert not any(SURE_NAMES in hit for hit in hits) and name.lower() in hits.absent_names
    assert [name in line for line in _lines(ask(question))] == [True]


@pytest.mark.parametrize("where", ["source", "node"])
@pytest.mark.parametrize(("question", "text"), [("TO-730 사료", "It runs from 110 to 730 volts"), ("KT-4417 사료", "부품은 KT, 4417 개를 센다")])
def test_a_text_with_the_words_of_a_split_code_is_not_marked(store, where, question, text):  # noqa: F811
    rows = {**OTHER, "near": text}
    of_sources, of_nodes, _ = store({}, rows) if where == "source" else store(rows, {})
    hits = (of_sources if where == "source" else of_nodes)(question, 50)
    assert "near" in {hit["node_id"] for hit in hits} and not any(SURE_NAMES in hit for hit in hits)


@pytest.mark.parametrize("where", ["source", "node"])
def test_other_texts_with_the_words_of_a_code_do_not_make_it_common(store, where):  # noqa: F811
    rows = {**OTHER, **{f"page{i:02d}": f"She wrote a 730 page book about region {i}" for i in range(12)}, "right": "A-730 가격은 비싸다"}
    of_sources, of_nodes, ask = store({}, rows) if where == "source" else store(rows, {})
    hits = (of_sources if where == "source" else of_nodes)("A730 가격")
    assert [hit["node_id"] for hit in hits if SURE_NAMES in hit] == ["right"] and hits.common_names == frozenset()
    assert ask("A730 가격").results[0].node_id == "right"


def test_too_many_sources_are_not_read(make, monkeypatch):  # noqa: F811
    """원문이 상한을 넘으면 글을 읽지 않고 구문이 맞은 행을 모두 받는다. 그 코드가 없다고 하지 않는다."""
    hq = make({}, {**OTHER, "one": "KT-4417 벨트", "two": "KT, 4417 상자"})
    found = []
    for most in (2, 1):
        monkeypatch.setattr(source_rank, "MOST_RESPELLED", most)
        hits = hq._fts_search("KT4417", None, 5, pack_ids=["a"])
        found.append({hit["node_id"] for hit in hits})
        assert not hits.absent_names
    assert found == [{"one"}, {"one", "two"}]


@pytest.mark.parametrize(("question", "text"), [("A100", "a 100 percent cotton shirt"), ("S240", "The men's 240 shops"), ("TO730", "It goes from 110 to 730 volts")])
def test_too_many_sources_with_only_the_words_of_a_code_are_left_out(make, monkeypatch, question, text):  # noqa: F811
    """빈칸이 들면 보통 말로 보이는 코드는 상한을 넘으면 붙여 적은 꼴만 센다. 읽지 않은 행이 많은 이름은 드문 이름이 아니다."""
    split = f"{question[:-3]}-{question[-3:]}"
    hq = make({}, {**OTHER, **{f"many{i:02d}": f"{text} {i}" for i in range(12)}, "right": f"{question} 부품", "under": f"{split.replace('-', '_')} 부품"})
    monkeypatch.setattr(source_rank, "MOST_RESPELLED", 11)
    hits = hq._fts_search(question, None, 50, pack_ids=["a"])
    assert {hit["node_id"] for hit in hits} == {"right"} and hits[0][SURE_NAMES] == (question.lower(),)
    apart = hq._fts_search(split, None, 50, pack_ids=["a"])
    assert "right" in {hit["node_id"] for hit in apart} and apart.common_names == {question.lower()} and not any(SURE_NAMES in hit for hit in apart)


def test_too_many_sources_with_a_longer_code_are_all_taken(make, monkeypatch):  # noqa: F811
    """조각이 셋이면 앞 조각이 한 글자여도 보통 말로 보이지 않는다."""
    hq = make({}, {**OTHER, **{f"many{i:02d}": f"K-1200-R 점검 {i}" for i in range(12)}})
    monkeypatch.setattr(source_rank, "MOST_RESPELLED", 11)
    assert len(hq._fts_search("K1200R", None, 50, pack_ids=["a"])) == 12


@pytest.mark.parametrize("question", ["kt_4417 뜻", "KT-4417 뜻", "KT 4417 뜻", "QX1-R20 뜻"])
def test_the_source_search_counts_a_code_once(make, monkeypatch, question):  # noqa: F811
    """낱말의 꼴로 이미 센 자리를 코드의 꼴로 또 세지 않는다. 다른 꼴을 찾지 않을 때와 점수가 같다."""
    asked = question.split(" 뜻")[0]

    def score(ending: str) -> float:
        [hit] = make({}, {**OTHER, "right": f"{asked}{ending} 부품"})._fts_search(question, None, 5, pack_ids=["a"])
        return hit["score"]

    found = {ending: score(ending) for ending in ("", "은", "이다")}
    if "_" in asked:
        monkeypatch.setattr(source_rank, "codes", lambda _q: ())
    else:
        monkeypatch.setattr(source_rank._Forms, "with_code", lambda self, rows, word, others: rows)
    assert set(found.values()) == {score("은")}


def test_a_part_of_a_code_in_too_many_documents_is_not_told_as_absent(make, monkeypatch):  # noqa: F811
    monkeypatch.setattr(bm25, "MOST_RESPELLED", 1)
    hq = make({**OTHER, "one": "QX1R20 벨트", "two": "QX1R20 상자"})
    assert _nodes(hq, "QX1-R20 사양").absent_names == frozenset()


# ───────────────────── 코드가 없는 질문 ─────────────────────


@pytest.mark.parametrize("question", ["이송 벨트가 멈추면", "lantern_sync error", "250kg이면", "CPU 90도 넘으면", "in 2024", "A-3동 LG전자", "제38조제1항 별표 13의", "신형KT4417"])
def test_a_question_without_a_code_reads_nothing_more(make, monkeypatch, question):  # noqa: F811
    hq = make({**OTHER, **NEAR}, {**OTHER, **NEAR})
    def never(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("코드가 없는 질문이 다른 꼴을 찾았다")

    monkeypatch.setattr(source_rank._Forms, "code_rows", never)
    monkeypatch.setattr(bm25.Respelled, "add", never)
    monkeypatch.setattr(bm25, "says_phrase", never)
    conn = hq._doc_store._conn
    seen: list[str] = []
    _nodes(hq, question)
    conn.set_trace_callback(seen.append)
    try:
        _nodes(hq, question)
    finally:
        conn.set_trace_callback(None)
    assert seen and not [sql for sql in seen if " OR " in sql and "MATCH" in sql]
    assert hq._fts_search(question, None, 5, pack_ids=["a"]) is not None
    monkeypatch.setattr(hq, "_node_index_store", lambda: None)
    _nodes(hq, question)


# ───────────────────── 유사도의 몫 (#1338) ─────────────────────


def _weighed(hq: Any, question: str) -> tuple[float, float, list[tuple[str | None, float]]]:
    """잰 덮은 정도, 섞을 때 쓴 덮은 정도, 답을 준다. 드문 식별자의 예외가 걸리면 둘째가 1이다."""
    with patch.object(query_module, "mix_similarity", wraps=query_module.mix_similarity) as mix:
        outcome = _ask(hq, question)
    items, _similarity, cover = mix.call_args.args
    return items.cover, cover, [(r.node_id, r.score) for r in outcome.results]


@pytest.mark.parametrize("where", ["node", "source"])
@pytest.mark.parametrize("question", ["What does KT4417 mean?", "What does KT-4417 mean?", "What does KT 4417 mean?", "what does kt_4417 mean?"])
def test_the_form_in_a_text_does_not_change_the_share_of_the_similarity(make, monkeypatch, question, where):  # noqa: F811
    """글이 코드를 어느 꼴로 적었든 덮은 정도, 드문 식별자의 예외, 차례와 점수가 질문의 꼴로 적은 글과 같다."""
    monkeypatch.setattr(sure_tests, "_embed", lambda texts: [[c, math.sqrt(1 - c * c)] for c in (
        0.1 if "장력" in text else 0.7 if "사료" in text else 1.0 for text in texts)])
    asked = codes(question)[0].asked
    for ending in (" 표시는", "은"):
        answers = []
        for written in (asked, "KT4417", "KT-4417", "KT 4417", "KT_4417"):
            right = {"right": f"{written}{ending} 이송 벨트의 장력이 풀린 것이다"}
            answers.append(_weighed(make({**OTHER, **right}) if where == "node" else make(OTHER, {**OTHER, **right}), question))
        assert all(answer == answers[0] for answer in answers[1:]), ending
        cover, used, results = answers[0]
        assert 0 < cover < 1
        assert used == 1.0 and results[0][0] == "right"


def test_a_code_has_the_words_that_the_question_writes():
    """덮은 정도에서 나눠 적은 코드는 두 낱말, 붙여 적은 코드는 한 낱말이다."""
    covers = {question: {_cross_scores(question, {"only": text}, (0, {})).cover for text in ("KT4417", "KT-4417", "KT 4417", "KT_4417")}
              for question in ("KT4417 error", "KT-4417 error", "KT 4417 error", "KT_4417 error")}
    assert {question: [round(c, 3) for c in found] for question, found in covers.items()} == {
        "KT4417 error": [0.5], "KT-4417 error": [0.667], "KT 4417 error": [0.667], "KT_4417 error": [0.5]}


@pytest.mark.parametrize("memory", [False, True])
@pytest.mark.parametrize(("asked", "other"), [("KT4417", "KT-4417"), ("KT-4417", "KT4417"), ("KT_4417", "KT4417")])
def test_a_code_that_too_many_documents_write_in_another_form_is_not_rare(make, monkeypatch, asked, other, memory):  # noqa: F811
    """다른 꼴의 글이 상한을 넘으면 읽지 않으므로, 나눠 적은 코드는 질문의 꼴로 적은 글이 몇인지도 모른다."""
    monkeypatch.setattr(bm25, "MOST_RESPELLED", 11)
    many = {f"many{i:02d}": f"{other} 점검 일지 {i}" for i in range(12)}
    hq = make({**OTHER, **many, "one": f"{asked} 표시", "rare": "ZX90R 표시"}, memory=memory)
    hits = _nodes(hq, f"{asked} 표시")
    cover, used, _ = _weighed(hq, f"What does {asked} mean?")
    both = _nodes(hq, f"{asked} ZX90R")
    if asked != "KT-4417":  # 붙여 쓴 꼴의 글은 색인이 센다. 다른 꼴을 읽지 않아도 전처럼 드문 이름이다.
        name = asked.lower()
        for found in (hits, both):
            assert [h["node_id"] for h in found if name in h.get(SURE_NAMES, ())] == ["one"] and found.common_names == set()
        assert used == 1.0 > cover
        return
    assert hits.common_names == {"kt4417"} and not any(SURE_NAMES in h for h in hits) and "one" in {h["node_id"] for h in hits}
    assert used == cover < 1
    assert both.common_names == set(), "어느 코드의 글이 많은지 모른다"
    assert [(h["node_id"], h[SURE_NAMES]) for h in both if SURE_NAMES in h] == [("rare", ("zx90r",))]
    assert _nodes(hq, "ZX90R")[0][SURE_NAMES] == ("zx90r",)


def test_split_numbers_in_extra_hits(store, make):  # noqa: F811
    """창이 차면 숫자 사이의 구분자까지 맞은 글만 더한다."""
    rows = {"joined": "KT4417", "split": "KT-44-17", "also": "KT44-17 참고", "near": "KT4417 참고"}
    sources, nodes, _ = store(rows, rows)
    memory = make(rows, memory=True)
    for search in (nodes, sources, lambda q, limit: _nodes(memory, q, limit)):
        hits = search("KT-44-17", 1)
        assert len(hits) == 1 and len(hits.more) == 1
        assert {h["node_id"] for h in (*hits, *hits.more)} == {"split", "also"}
        for limit in (1, 10):
            hits = search("KT-44-17 참고", limit)
            assert {h["node_id"] for h in (*hits, *hits.more) if SURE_NAMES in h} == {"split", "also"}
            assert all(h["score"] > 0 and SURE_NAMES in h for h in hits.more)


# ───────────────────── 구분자를 섞은 코드(#1438) ─────────────────────


MIXED = {
    "QX7R20": ["QX7R20", "QX-7-R20", "QX_7_R20", "QX7_R20", "QX-7 R20", "QX_7-R20", "QX-7_R20"],
    "STM32F103": ["STM32F103", "STM-32-F103", "STM_32-F103", "STM-32_F103", "STM32_F-103", "STM_32F-103"],
    "ABC-DEF-12-34": ["ABC-DEF-12-34", "ABC_DEF_12-34", "ABC_DEF-12_34", "ABC-DEF_12-34", "ABC_DEF12-34"],
    "XY-12-34": ["XY-12-34", "XY_12-34", "XY-12_34", "XY12_34", "XY_12_34"],
}
# 색인은 노드 id의 낱말도 담으므로 id에 코드를 적지 않는다.
MIXED_ROWS = {f"same{group}:{i}": f"{written} 표시" for group, each in enumerate(MIXED.values()) for i, written in enumerate(each)}
MIXED_NEAR = {"r21": "QX_7-R21 표시", "f104": "STM_32-F104 표시", "35": "ABC_DEF_12-35 표시", "36": "XY_12-36 표시", "long": "QX_7-R200 표시", "head": "NQX_7-R20 표시"}


def test_a_code_with_few_parts_has_each_mix_of_hyphens_and_underscores():
    """밑줄은 노드 색인에서만 낱말을 잇는다. 안쪽을 나눈 꼴이 많아도 섞은 꼴은 모두 있다."""
    for question, own in (("QX7R20", 3 ** 3), ("ABC-DEF-12-34", 3 * 3 * 2), ("XY-12-34", 3 * 2)):
        [code] = codes(question)
        forms = {form for form in (*code.node_forms, *code.mixed_forms, code.node_words) if "".join(form).replace("_", "") == code.name}
        parts = re.findall("[a-z]+|[0-9]+", code.name) if question == "QX7R20" else question.lower().split("-")
        whole = {form for form in forms if re.fullmatch("[ _]?".join(parts), " ".join(form))}
        assert len(whole) == own, question
        assert code.node_words not in (*code.node_forms, *code.mixed_forms) and not {*code.node_forms} & {*code.mixed_forms}
        assert not any("_" in word for form in code.source_forms for word in form), "원문 색인은 밑줄에서도 나눈다"
    [code] = codes("AB12CD34E")
    assert code.mixed_forms == [], "조각이 다섯이면 섞은 꼴을 찾지 않는다"


def _check_mixed(search: Any) -> None:
    """어느 꼴로 물어도 그 코드의 글이 모두, 그 글만 앞에 있고 이름의 표시가 있다."""
    for group, (name, all_written) in enumerate(MIXED.items()):
        rows = {key for key in MIXED_ROWS if key.startswith(f"same{group}:")}
        for question in (written for written in all_written if " " not in written):
            hits = search(question, 30)
            asked = question.lower() if re.fullmatch(r"\w+", question) else name.replace("-", "").lower()
            assert {h["node_id"] for h in hits if asked in h.get(SURE_NAMES, ())} == rows == {h["node_id"] for h in hits[:len(rows)]}, question


@pytest.mark.parametrize("where", ["source", "node"])
def test_each_mix_finds_each_mix(store, where):  # noqa: F811
    rows = {**OTHER, **MIXED_ROWS, **MIXED_NEAR}
    of_sources, of_nodes, _ask_all = store({}, rows) if where == "source" else store(rows, {})
    _check_mixed(of_sources if where == "source" else of_nodes)


def test_each_mix_finds_each_mix_in_memory(make):  # noqa: F811
    hq = make({**OTHER, **MIXED_ROWS, **MIXED_NEAR}, memory=True)
    _check_mixed(lambda question, limit: _nodes(hq, question, limit))


def test_each_mix_finds_each_mix_in_postgres(tmp_path, monkeypatch):
    """PostgreSQL의 노드는 메모리 색인으로 찾는다. 원문 검색은 #1332부터 다른 꼴을 찾지 않는다."""
    from tests._version_pg_env import PG_URL
    from tests._version_search_pg_env import PACK, PgSearchEnv

    if not PG_URL:
        pytest.skip("PostgreSQL 시험 주소가 없다.")
    env = PgSearchEnv(tmp_path, monkeypatch, install=False)
    try:
        for key, text in {**OTHER, **MIXED_ROWS, **MIXED_NEAR}.items():
            env.seed_node(key, props={"summary": text})
        _check_mixed(lambda question, limit: env.hybrid._bm25_search(question, None, limit, pack_ids=[PACK]))
    finally:
        env.close()


@pytest.mark.parametrize(("question", "written"), [
    (name, written) for name, written in (("QX7R20", "QX_7-R20"), ("QX7R20", "QX-7_R20"), ("STM32F103", "STM_32-F103"), ("ABC-DEF-12-34", "ABC_DEF_12-34"))
])
def test_a_mixed_form_ranks_as_the_hyphens_do(store, question, written):  # noqa: F811
    """첫 자리와 이름의 표시가 이음표로만 적은 글과 같고, 없다고 알리지 않는다."""
    def found(text: str) -> Any:
        _of_sources, of_nodes, ask = store({**OTHER, **MIXED_NEAR, "right": f"{text} 표시는 이송 벨트의 장력이 풀린 것이다"}, {})
        outcome = ask(f"{question}은 무슨 뜻인가")
        return ([(h["node_id"], h.get(RARE_NAME), h.get(SURE_NAMES)) for h in of_nodes(question)][:1],
                outcome.results[0].node_id, _lines(outcome))

    hyphens = "-".join(re.findall("[A-Z]+|[0-9]+", question))
    assert found(written) == found(hyphens)
    hits, first, told = found(written)
    assert hits == [("right", True, (question.replace("-", "").lower(),))] and first == "right" and not told


@pytest.fixture(params=["single", "five", "memory"])
def nodes_of(request, make, tmp_path, monkeypatch):  # noqa: F811
    """노드를 담고 찾는 함수를 주는 저장소 셋: SQLite의 두 배치와 메모리 색인."""
    from tests._version_env import PACK
    from tests._version_search_env import SearchEnv

    opened: list[Any] = []

    def load(rows: dict[str, str]) -> Any:
        if request.param != "single":
            hq = make(rows, memory=request.param == "memory")
            return lambda question, limit=50: _nodes(hq, question, limit)
        opened.append(env := SearchEnv(tmp_path / f"n{len(opened)}", monkeypatch, install=False))
        for key, text in rows.items():
            env.seed_node(key, props={"summary": text})
        return lambda question, limit=50: env.hybrid._bm25_search_with_warnings(question, pack_ids=[PACK], spaces=None, limit=limit)[0]

    yield load
    for env in opened:
        env.close()


def _surely(hits: Any) -> dict[str, Any]:
    return {h["node_id"]: h.get(SURE_NAMES) for h in hits}


@pytest.mark.parametrize("other", ["QX_7-R20", "QX_7, R20"])
def test_too_many_mixed_forms_hide_no_form_that_was_found_before(nodes_of, monkeypatch, other):
    """섞은 꼴까지 세어 상한을 넘으면 섞은 꼴만 빼고 다시 찾는다. 쉼표로 나눈 글은 구문에는 맞지만 코드가 아니다."""
    monkeypatch.setattr(bm25, "MOST_RESPELLED", 4)
    few, many = ({**OTHER, "hyphen": "QX-7-R20 표시", "kt": "KT-4417 표시", **{f"m{i}": f"{other} 표시" for i in range(n)}} for n in (3, 4))
    is_code = "," not in other
    search = nodes_of(few)
    assert _surely(search("QX7R20")) == {"hyphen": ("qx7r20",), **({f"m{i}": ("qx7r20",) for i in range(3)} if is_code else {})}, "상한과 같은 수는 모두 찾는다"
    search = nodes_of(many)
    hits = search("QX7R20")
    assert _surely(hits) == {"hyphen": ("qx7r20",)} and hits[0][RARE_NAME]
    assert _surely(search("KT4417 QX7R20")) == {"hyphen": ("qx7r20",), "kt": ("kt4417",)}
    assert not hits.absent_names and hits.common_names == set()


def test_too_many_forms_without_the_mixed_ones_are_left_as_they_are(nodes_of, monkeypatch):
    monkeypatch.setattr(bm25, "MOST_RESPELLED", 4)
    hits = nodes_of({**OTHER, **{f"h{i}": "QX-7-R20 표시" for i in range(5)}, "mixed": "QX_7-R20 표시"})("QX7R20")
    assert list(hits) == [] and not hits.absent_names
    hits = nodes_of({**OTHER, **{f"m{i}": "QX_7-R20 표시" for i in range(5)}})("QX7R20")
    assert list(hits) == [] and not hits.absent_names, "읽지 않은 글에 있으므로 없다고 하지 않는다"
    hits = nodes_of({**OTHER, **{f"m{i}": "QX_7-R20 표시" for i in range(5)}})("QX-7-R20")
    assert not hits.absent_names and hits.common_names == {"qx7r20"}, "메모리 색인은 없는 이름을 세지 않으므로 흔한 이름으로 본다"
    hits = nodes_of({**OTHER, "kt": "KT-4417 표시", **{f"m{i}": "QX_7-R20 표시" for i in range(5)}})("KT4417 QX7R20")
    assert _surely(hits) == {"kt": ("kt4417",)} and not hits.absent_names, "다른 코드의 글을 읽었어도 같다"


@pytest.mark.parametrize("ending", ["", "은", "이다", "입니다", "인데", "이면"])
def test_a_mixed_form_with_an_ending_is_found(nodes_of, ending):
    """밑줄로 이은 숫자(`9814_1`)의 뒤에도 "이다"의 꼴이 붙는다."""
    search = nodes_of({**OTHER, "ks": f"KS-9814_1{ending} 표시", "xy": f"XY-12_34{ending} 표시", "qx": f"QX_7-R20{ending} 표시"})
    for question, key in (("KS9814-1", "ks"), ("XY-12-34", "xy"), ("QX7R20", "qx")):
        hits = search(question)
        assert question.replace("-", "").lower() in (_surely(hits)[key] or ()) and not hits.absent_names, question
