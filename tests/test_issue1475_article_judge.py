"""#1475: 다른 법의 조문과 인용한 문장은 물은 조문의 자리에 오지 않고, 저장된 조문은 적은 꼴이 달라도 찾는다.

저장소와 낱말 검색은 실제이고 임베딩은 가짜다. 법과 조문은 모두 지어낸 것이다.
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import patch

import pytest

from opencrab.ontology import article_refs
from tests.test_issue1424_named_pack import fill as fill  # noqa: F401
from tests.test_issue1424_named_pack import layout as layout  # noqa: F401
from tests.test_issue1458_asked_articles import GUIDES, TOPIC, _first
from tests.test_issue1458_asked_articles import pytestmark as pytestmark

RED, BLUE = "붉은 새싹관리법 제72조(허가)\n허용한다.", "푸른 새싹관리법 제72조(허가)\n거절한다."
LONG = "\n" + "관리자는 바뀐 것을 관청에 알리고 기록을 남긴다. " * 12
G0, G1, G2 = [*GUIDES][:3]


def _ask(hq: Any, question: str, *shown: str, packs: tuple[str, ...] = ("a",), **kw: Any) -> tuple[list[str], list[str], int]:
    """결과의 id, ``question:`` 경고, 따로 찾은 횟수. 주제가 든 질문의 순위는 ``shown``이다."""
    with _first(hq, *(shown or GUIDES)), patch.object(hq, "_search", wraps=hq._search) as search:
        got = hq.query(f"{TOPIC} {question}", pack_ids=[*packs], **{"limit": 3, **kw})
    return [r.node_id for r in got.results], [w for w in got.warnings if w.startswith("question:")], search.call_count - 1


# ───────────────────── 이슈의 표 ─────────────────────


@pytest.mark.parametrize(("question", "rows", "shown", "wanted"), [
    pytest.param("푸른 새싹관리법 제72조", {"red": RED, "blue": BLUE}, (), [G0, "blue", G1], id="same-end"),
    pytest.param("푸른 새싹관리법 제72조", {"red": RED, "blue": BLUE}, (G0, "red", G1), [G0, "blue", "red"], id="same-end-in-the-window"),
    pytest.param("푸른 새싹관리법 제72조, 붉은 새싹관리법 제72조", {"red": RED, "blue": BLUE}, (), [G0, "blue", "red"], id="two-laws"),
    pytest.param("푸른 새싹관리법 시행령 제72조, 붉은 새싹관리법 시행령 제72조", {
        "red": RED.replace("법", "법 시행령"), "blue": BLUE.replace("법", "법 시행령")}, (), [G0, "blue", "red"], id="two-decrees"),
    pytest.param("푸른 새싹관리법 제72조", {"red": RED}, (), [G0, G1, "red"], id="only-another-law"),
    pytest.param("푸른 새싹관리법 제72조", {"end": "새싹관리법 제72조(허가)\n둔다.", "blue": BLUE}, (), [G0, "blue", G1], id="end-of-the-name"),
    pytest.param(", 보관 절차 새싹관리법 제72조", {"own": "새싹관리법 제72조(허가)" + LONG}, (), [G0, "own", G1], id="topic-before-the-name"),
    pytest.param("달꽃관리법제72조", {"star": "별꽃관리법 제72조(업무)\n날마다 한다."}, (), [G0, G1, G2], id="joined-another-law"),
    pytest.param("달꽃관리법제72조", {"star": "별꽃관리법 제72조(업무)\n날마다 한다.", "moon": "달꽃관리법 제72조(업무)\n한다."}, (), [G0, "moon", G1], id="joined"),
    pytest.param("달꽃관리\u200b법 제\u200b72조", {"moon": "달꽃관리법 제72조(업무)\n한다."}, (), [G0, "moon", G1], id="no-width"),
    pytest.param("제1조 제2조 제3조", {"book": "제1조(기한)\n하루\n제2조(신고)\n이틀", "copy": "제2조(신고)\n이틀", "last": "제3조(등록)\n사흘"}, (),
                 [G0, "book", "last"], id="found-together"),
    pytest.param("제72조", {"note": "담당자는 제72조(보관) 규정을 따른다.", "own": "제72조(보관)" + LONG}, (G0, "note", G1), [G0, "own", "note"], id="cited"),
    pytest.param("별표 2", {"own": "[별표 2] 과태료 부과 기준"}, (), [G0, "own", G1], id="fine"),
    pytest.param("제5조", {"own": "제5조(기본계획) 과학기술부장관은 해마다 계획을 세운다."}, (), [G0, "own", G1], id="ministry"),
    pytest.param("제72조", {"own": "제 72 조 (점검)\n점검한다."}, (), [G0, "own", G1], id="spaced"),
    pytest.param("야간 근무 편성표 제3조 조장 명단", {"law": "달꽃관리법 제3조(허가)\n신청한다."}, (), [G0, G1, G2], id="shift"),
])
def test_the_table_of_the_issue(fill, question, rows, shown, wanted):  # noqa: F811
    hq = fill({"a": {**GUIDES, **rows}})
    got, warnings, _searches = _ask(hq, question, *shown)
    assert got == wanted and not [w for w in warnings if "did not look" in w]


@pytest.mark.parametrize("prefer_pack", [True, False])
def test_an_article_without_a_law_gives_its_place_to_the_named_one(fill, prefer_pack):  # noqa: F811
    """팩이 여럿이면 어느 법인지 모르는 조문은 자리를 내준다. 그 법의 조문이 없으면 남고, 첫 결과이면 늘 남는다."""
    given, bare = {"given": "달꽃관리법 제71조(자료)\n신고"}, {"bare": "제72조(자료)\n신고"}
    hq = fill({"a": {**GUIDES, **given, **bare}, "b": {"right": "달꽃관리법 제72조(제출)" + LONG}})
    ask = {"packs": ("a", "b"), "prefer_pack": prefer_pack}
    assert _ask(hq, "달꽃관리법 제71조 제72조", G0, "given", "bare", **ask)[0] == [G0, "given", "right"]
    assert _ask(hq, "달꽃관리법 제71조 제72조", G0, "given", "bare", limit=4, **ask)[0] == [G0, "given", "right", "bare"]
    assert _ask(hq, "달꽃관리법 제71조 제72조", "bare", "given", limit=2, **ask)[0] == ["bare", "given"]
    assert _ask(hq, "농장관리법 제72조", G0, "bare", limit=2, **ask)[0] == [G0, "bare"]


def test_a_better_article_frees_the_place(fill):  # noqa: F811
    """한 번의 검색이 다른 번호의 더 나은 조문도 가져오면, 그 번호의 옛 자리는 다음 조문이 쓴다."""
    both = "달꽃관리법\n제71조(기한)\n하루\n제72조(신고)\n이틀"
    hq = fill({"a": {**GUIDES, "bare": "제72조(자료)\n신고"}, "b": {"both": both, "last": "달꽃관리법 제73조(등록)\n사흘"}})
    got = _ask(hq, "달꽃관리법 제71조 제72조 제73조", G0, "bare", G1, packs=("a", "b"), prefer_pack=False)
    assert got == ([G0, "both", "last"], [], 2)


def test_what_looks_like_another_law_does_not_come_second(fill):  # noqa: F811
    hq = fill({"a": {**GUIDES, "red": RED}})
    assert _ask(hq, "푸른 새싹관리법 제72조", limit=2)[0] == [G0, G1]
    assert _ask(hq, "푸른 새싹관리법 제72조", G0, G1, "red", limit=2)[0] == [G0, G1]
    assert _ask(hq, "붉은 새싹관리법 제72조", limit=2)[0] == [G0, "red"]


@pytest.mark.parametrize("shown", [(), (G0, "red", "red74")])
def test_what_looks_like_another_law_does_not_stop_the_other_searches(fill, shown):  # noqa: F811
    """끝말만 같은 법의 조문이 여럿이어도 자리를 차지하지 않아서, 그 법의 조문을 끝까지 찾는다."""
    rows = {"red": RED, "red74": RED.replace("72", "74"), "blue73": BLUE.replace("72", "73")}
    hq = fill({"a": {**GUIDES, **rows}})
    got, warnings, _searches = _ask(hq, "푸른 새싹관리법 제72조 제74조 제73조", *shown)
    assert got[:2] == [G0, "blue73"] and got[2] in ("red", "red74") and not [w for w in warnings if "did not look" in w]


def test_what_looks_like_another_law_does_not_go_up(fill):  # noqa: F811
    """창에 이미 있는 것과 새로 찾은 것이 함께 있어도, 끝말만 같은 법의 조문은 제 차례보다 앞으로 오지 않는다."""
    hq = fill({"a": {**GUIDES, "red": RED, "red74": RED.replace("72", "74")}})
    question = "푸른 새싹관리법 제72조 제74조"
    assert _ask(hq, question, G0, G1, "red")[0] == [G0, G1, "red"]
    assert _ask(hq, question, G0, G1, "red", limit=4)[0] == [G0, G1, "red", "red74"]
    assert _ask(hq, question, G0, G1, G2)[0][:2] == [G0, G1]
    assert _ask(hq, question, G0, "red", G1)[0] == [G0, "red", "red74"]


@pytest.mark.parametrize("prefer_pack", [True, False])
def test_the_only_law_is_found_behind_a_topic_word(fill, prefer_pack):  # noqa: F811
    """``보관 절차 새싹관리법``의 ``절차``는 주제이다. 하나뿐인 그 법의 조문은 팩이 여럿이어도 답에 든다."""
    hq = fill({"a": GUIDES, "b": {"blue": BLUE.replace("\n", LONG + "\n")}})
    got, _warnings, _searches = _ask(hq, ", 보관 절차 새싹관리법 제72조", packs=("a", "b"), prefer_pack=prefer_pack)
    assert got == [G0, G1, "blue"]


def test_an_article_of_a_law_that_is_not_asked_stays_in_two_places(fill):  # noqa: F811
    """질문이 법의 이름을 적지 않았으면 이름이 다른 조문도 물은 것일 수 있다."""
    hq = fill({"a": {**GUIDES, "own": "온실관리법 제72조(점검)\n점검은 해마다 한다."}})
    assert _ask(hq, "안전점검기준 제72조", limit=2)[0] == [G0, "own"]


@pytest.mark.parametrize("word", ["현행", "최신", "종전", "개정"])
def test_the_whole_name_goes_before_its_end(fill, word):  # noqa: F811
    hq = fill({"a": {**GUIDES, "end": f"{word} 새싹관리법 제72조(허가)\n둔다.", "blue": BLUE}})
    assert _ask(hq, "푸른 새싹관리법 제72조", G0, "end", "blue")[0] == [G0, "blue", "end"]
    [ref] = article_refs.references("새싹관리법 제72조")
    assert ref.fit(["새싹관리법 제72조(허가)"], []) == ref.fit([f"{word} 새싹관리법 제72조(허가)"], [])


# ───────────────────── 찾는 횟수 ─────────────────────


def test_a_found_article_is_not_searched_again(fill):  # noqa: F811
    book = "\n".join(f"달꽃관리법 제{n}조(기한)\n{n}일 안에 검사한다." for n in range(1, 13))
    hq = fill({"a": {**GUIDES, "book": book, "last": "달꽃관리법 제13조(기한)\n검사한다."}})
    question = "달꽃관리법 " + " ".join(f"제{n}조" for n in range(1, 14))
    with patch.object(article_refs.Reference, "fit", autospec=True, side_effect=article_refs.Reference.fit) as fit:
        assert _ask(hq, question) == ([G0, "book", "last"], [], 2)
    for call in fit.call_args_list:
        assert len(call.args[1]) == len(set(call.args[1])), "같은 본문을 한 판정에서 두 번 읽지 않는다"


def test_one_more_search_only_when_nothing_is_found(fill):  # noqa: F811
    hq = fill({"a": {**GUIDES, "own": "제72조(점검)\n점검한다.", "bare": "제73조(신고)\n신고"}})
    assert _ask(hq, "제72조")[2] == 1 and _ask(hq, "달꽃관리법 제72조")[2] == 1
    assert _ask(hq, "제99조")[2] == 3  # 둘레의 낱말과 함께, 번호만으로, 띄어 쓴 번호로
    assert _ask(hq, "별표 9")[2] == 2  # 별표는 두 꼴을 늘 함께 찾는다.
    # 창에 받아들일 조문이 있으면 더 나은 것이 없어도 띄어 쓴 번호를 찾지 않는다.
    assert _ask(hq, "안전점검기준 제73조, 달꽃관리법", G0, "bare")[2] == 1


def test_a_spaced_number_is_found_among_common_numbers(fill, layout):  # noqa: F811
    """``제``, ``3``, ``조``가 따로 든 글이 많아도 차례가 맞는 글을 찾는다."""
    if layout == "nodes":
        pytest.skip("노드 색인은 낱말의 차례를 보지 않는다")
    items = "\n" + "\n".join(f"{n} 관리자는 바뀐 것을 관청에 알린다." for n in range(1, 6))
    rows = {f"a{n}": f"달꽃관리법 제 {n} 조 (업무){items}" for n in range(4, 160)}
    hq = fill({"a": {**GUIDES, **rows, "own": f"달꽃관리법 제 3 조 (목적){items * 2}"}})
    for question in ("달꽃관리법 제3조", "달꽃관리법 제 3 조"):
        assert _ask(hq, question)[0] == [G0, "own", G1], question


def test_a_spaced_number_is_found_beside_another_law(fill):  # noqa: F811
    hq = fill({"a": {**GUIDES, "star": "별꽃관리법 제72조(업무)\n한다.", "own": "달꽃 관리법 제 72 조 (점검)\n점검한다."}})
    assert _ask(hq, "달꽃관리법 제72조", G0, "star", G1)[0] == [G0, "own", "star"]


def test_a_spaced_number_is_found_beside_the_same_end(fill):  # noqa: F811
    hq = fill({"a": {**GUIDES, "red": RED, "blue": "푸른새싹관리법 제 72 조 (허가)\n거절한다."}})
    assert _ask(hq, "푸른 새싹관리법 제72조")[0] == [G0, "blue", G1]
    assert _ask(hq, "푸른 새싹관리법 제72조", G0, "red", G1)[0] == [G0, "blue", "red"]


def test_a_spaced_number_is_found_behind_a_topic_word(fill, layout):  # noqa: F811
    """주제어까지 함께 찾으면 그 주제로 조문을 인용한 글이 앞을 채운다. 마지막 검색은 주제어를 뺀다."""
    if layout == "nodes":
        pytest.skip("노드 색인은 낱말의 차례를 보지 않는다")
    cites = {f"c{n}": f"보관 절차 안내 {n}. 보관 절차는 새싹관리법 제72조에 따른다. 담당자는 결과를 적고 자료를 {n}일 안에 낸다." for n in range(150)}
    laws = {f"a{n}": f"새싹관리법 제{n}조(점검)\n관리자는 계획을 세우고 결과를 관청에 알린다." for n in range(1, 60)}
    hq = fill({"a": {**GUIDES, **cites, **laws, "own": "새싹관리법 제72조(허가)\n관리자는 새싹을 옮기려면 관청의 허가를 받는다."}})
    assert _ask(hq, ", 보관 절차 새싹관리법 제72조")[0] == [G0, "own", G1]


@pytest.mark.parametrize("own", ["새싹관리법 제 72 조의2 (납부)", "제 72 조의2 (납부)"])
def test_a_spaced_branch_number_is_found_among_common_numbers(fill, layout, own):  # noqa: F811
    if layout == "nodes":
        pytest.skip("노드 색인은 낱말의 차례를 보지 않는다")
    rows = {f"a{n}": f"새싹관리법 제 72 조 (신고)\n{n}일 이내에 제출한다." for n in range(150)}
    hq = fill({"a": {**GUIDES, **rows, "own": f"{own}\n납세자는 기한 이내에 납부한다."}})
    assert _ask(hq, "새싹관리법 제72조의2" if own.startswith("새") else "제72조의2")[0] == [G0, "own", G1]


def test_an_annex_is_found_behind_a_topic_word(fill):  # noqa: F811
    cites = {f"c{n}": f"보관 절차 안내 {n}. 보관 절차는 새싹관리법 별표 2 에 따른다. 담당자는 결과를 적고 자료를 {n}일 안에 낸다." for n in range(150)}
    laws = {f"a{n}": f"새싹관리법 [별표 {n}] 점검\n관리자는 계획을 세우고 결과를 관청에 알린다." for n in range(3, 60)}
    hq = fill({"a": {**GUIDES, **cites, **laws, "own": "새싹관리법 [별표 2] 허가\n관리자는 새싹을 옮기려면 관청의 허가를 받는다."}})
    assert _ask(hq, ", 보관 절차 새싹관리법 별표 2")[0] == [G0, "own", G1]


def test_the_words_of_the_first_search_stay():
    """처음의 검색에는 띄어 쓴 번호의 구절이 없다. 그래서 질문의 첫 결과가 바뀌지 않는다."""
    for question in ("제 3 조", "달꽃관리법 제 3 조", "제3조", '안내 "제3조"', '안내 "제 3 조"'):
        assert article_refs.index_words(question) == ["제3조"], question
        [ref] = article_refs.references(question)
        assert {*map(tuple, map(article_refs.index_words, ref.queries))} == {("제3조",)}
        assert [article_refs.index_words(query) for query in ref.last] == [["제3조", "제 3 조"]]


# ───────────────────── 읽는 법 ─────────────────────


@pytest.mark.parametrize(("question", "body", "fit"), [
    # 끝말이 같은 법
    ("푸른 새싹관리법 제72조", "붉은 새싹관리법 제72조(허가)", 1.5), ("푸른 새싹관리법 제72조", "붉은 새싹관리법\n제72조(허가)\n한다.", 1.5),
    ("푸른 새싹관리법 시행령 제72조", "붉은 새싹관리법 시행령 제72조(허가)", 1.5), ("푸른 새싹관리법 제72조", "제72조(허가)", 2),
    ("푸른 새싹관리법 제72조", "푸른 새싹관리법 제72조(허가)", 4.5), ("푸른 새싹관리법 제72조", "푸른새싹관리법 제72조(허가)", 4.5),
    ("푸른새싹관리법 제72조", "푸른 새싹관리법 제72조(허가)", 4), ("푸른 새싹관리법 제72조", "새싹관리법 제72조(허가)", 4), ("푸른 새싹관리법 제72조", "종전 새싹관리법 제72조(허가)", 4),
    ("새싹관리법 제72조", "붉은 새싹관리법 제72조(허가)", 4), ("현행 새싹관리법 제72조", "붉은 새싹관리법 제72조(허가)", 4),
    ("보관 절차 새싹관리법 제72조", "새싹관리법 제72조(허가)", 4), ("보관 절차 새싹관리법 제72조", "최신 새싹관리법 제72조(허가)", 4), ("보관 절차 새싹관리법 제72조", "붉은 새싹관리법 제72조(허가)", 1.5),
    ("점검은 새싹관리법 제72조", "붉은 새싹관리법 제72조(허가)", 4), ("절차 푸른 새싹관리법 제72조", "개정 푸른 새싹관리법 제72조(허가)", 4.5),
    ("안전점검기준 제72조와 푸른 새싹관리법", "붉은 새싹관리법 제72조(허가)", 1),
    ("푸른 산 새싹관리법 제72조", "푸른산의 새싹관리법 제72조(허가)", 4.5),
    ("보관 푸른 새싹관리법, 감리기준 제3조", "푸른 새싹관리법 제3조(시기)", 3.5), ("보관 푸른 새싹관리법, 감리기준 제3조", "감리기준 제3조(시기)", 4),
    # 번호에 붙은 이름
    ("달꽃관리법제72조", "별꽃관리법 제72조(업무)", 1), ("달꽃관리법시행령제72조", "달꽃관리법 시행령 제72조(업무)", 4),
    ("달꽃관리법별표 2", "별꽃관리법 별표 2", 1), ("온실 감리기준제3조", "온실 감리기준 제3조(시기)", 4),
    ("달꽃관리\ufeff법 제72\u2060조", "별꽃관리법 제72조(업무)", 1),
    # 문장 속의 인용
    *(("제72조", f"{before} 제72조(보관) 규정", 0) for before in (
        "담당자는", "관련 규정은", "담당자가", "부장이", "기록을", "자료를", "당일에", "기준으로", "제3조(신고)와", "벌칙과", "부칙도", "창고에서",
        "제71조(신고) 및", "제3조에 따라", "담당자는 새싹관리법", "담당자는 푸른 산 새싹관리법", "담당자는 「새싹관리법」", "담당자는 새싹관리법 시행령", "담당자는 「푸른 새싹관리법」", "담당자가 「푸른 새싹관리법」", "2020-01-01",
        "제2장에서는 담당자가", "2020년")),
    ("제72조", "신구 대조표\n| 제72조(보관) | 제72조(기록) |", 0), ("제72조", "| 제72조(업무) | 날마다 한다. |", 4),
    ("제72조", "새싹관리법 | 제72조(업무) | 제72조(업무) 한다.", 4),
    ("제72조", "| 현행 | 푸른 새싹관리법 제72조(보관) | 푸른 새싹관리법 제72조(기록) |", 0),
    ("제72조", "담당자가 「온실의 안전에 관한 법률」 제72조(보관) 규정", 0), ("제72조", "담당자는 「온실의 안전에 관한 법률」 제72조(보관) 규정", 0),
    ("제72조", "어린이 새싹안전 관리법 제72조(보관) 누구든지 새싹을 보관한다.", 4),
    *(("제72조", f"{before} 제72조(보관)", 4) for before in (
        "온실관리 지침(고시)", "온실관리 지침", "온실관리법의", "달꽃관리법 > 제4장 시설 >", "제2절 허가", "제4장 시설 및 도로", "인사평가", "## 수수료 부과", "위임받은 사무 처리규정", "## 1-2", "온실 마을", "##", "**")),
    ("산업안전보건기준에 관한 규칙 제2조", "산업안전보건기준에 관한 규칙 제2조(적용)", 4),
    ("제72조", "제72조(보관) 삭제", 4), ("제72조", "제72조 삭제 <2020. 1. 1.>", 4),
    ("제72조", "제2절 허가 제72조(보관) 규정을 둔다.", 4), ("제72조", "## 수수료 부과 제72조(보관) 규정을 둔다.", 4),
    ("제3조", "제3조 조장 명단", 0), ("제3조", "제3조 2교대 근무표", 0), ("제3조", "제3조 조장하는 일", 4),
    ("별표 2", "별표 2 2교대 근무 기준", 4),
    # 조사와 첫 글자가 같은 낱말
    *(("별표 2", f"[별표 2] {word} 기준", 4) for word in ("과태료 부과", "과징금 부과", "에너지 사용", "와이어로프")),
    ("별표 2", "별표 2 과태료 부과 기준", 4), ("제5조", "제5조(신고) 과장은 신고한다.", 4),
    *(("제3조", f"제3조(보관){after}", 0) for after in (
        "과 제4조", " 과 제4조", " 와 제4조", " 및 제4조", "에 따른", " 에 따라", " 에따라", " 에의한", "에서", " 에서는", " 에", " 제1항에 따른", " 제1항 과 제2항")),
])
def test_what_is_the_article_itself(question, body, fit):
    [ref] = article_refs.references(question)
    assert ref.fit([body], []) == fit


@pytest.mark.parametrize(("question", "queries"), [
    ("푸른 새싹관리법 제72조, 붉은 새싹관리법 제72조", ["푸른 새싹관리법 제72조", "붉은 새싹관리법 제72조"]),
    ("푸른 새싹관리법 시행령 제72조와 법 제3조", ["푸른 새싹관리법 시행령 제72조", "푸른 새싹관리법 제3조"]),
    ("점검은 새싹관리법 제72조, 현행 새싹관리법 제72조", ["새싹관리법 제72조"]),
    ("달꽃관리법제72조와 제73조", ["달꽃관리법 제72조", "달꽃관리법 제73조"]),
])
def test_the_searches_of_a_question(question, queries):
    assert [ref.queries[0] for ref in article_refs.references(question)] == queries


def test_a_particle_that_is_joined_to_the_next_word_cites_the_number():
    results = [["달꽃관리법 안내"], ["제3조에서 정한다. 별꽃관리법 제3조와같이 한다."]]
    assert not article_refs.of_other_laws("달꽃관리법 제3조", results)
    assert article_refs.of_other_laws("달꽃관리법 제3조", [*results[:1], ["별꽃관리법 제3조 와이어로프"]])


def test_a_group_of_workers_is_no_article():
    for text in ("제3조 조장 명단", "제3조조장", "제3조 2교대", "제3조직 개편"):
        assert not article_refs.asked(text) and article_refs.missing("제3조", [text]) == ["제3조"], text
    for text in ("제3조(조장)", "제3조 직무", "제3조직무", "제3조 2항", "제3조 조장행위 금지"):
        assert [*article_refs.asked(text)] == ["제3조"], text


@pytest.mark.parametrize("unit", ["제3조 2교대 ", "제72조(보관) 과 ", "담당자는 새싹관리법 제72조(보관) ", "| 제72조(보관) ", "제72조 5 " + " " * 9, "담당자는 제72조(보관) 규정. "])
def test_a_long_line_is_read_in_a_short_time(unit):
    [ref] = article_refs.references("새싹관리법 제72조")

    def seconds(times: int) -> float:
        body = unit * times
        start = time.perf_counter()
        ref.fit([body], [])
        article_refs.missing("제99조", [body])
        return time.perf_counter() - start

    assert min(seconds(8000) for _ in range(3)) < 20 * min(seconds(1000) for _ in range(3))
