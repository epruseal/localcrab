"""물은 조문 자신이 첫 결과 바로 뒤에 온다 (#1384).

번호가 한 자리인 조문은 다른 조문이 많이 인용하고, 노드 색인이 인용한 글과 가르지 못해 뒤로 밀린다.
"""

from __future__ import annotations

import unicodedata
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from _vec_helpers import build_vector_store

from opencrab.ontology import article_refs
from opencrab.ontology import query as query_module
from opencrab.ontology.query import HybridQuery
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests._version_env import PACK
from tests.test_issue1301_same_text import SECOND, _node
from tests.test_issue1301_same_text import dep as dep  # noqa: F401
from tests.test_issue1343_source_pack import _chunk, _load
from tests.test_issue1458_asked_articles import (
    GUIDE_TITLES,
    GUIDES,
    TOPIC,
    _fill,
    _first,
    _ids,
    _nothing,
    _pairs,
    _query,
    _titles_only,
    _whole,
)
from tests.test_issue1458_asked_articles import pytestmark as pytestmark

WORDS = "안전조치 보고 점검 교육 허가 취소 위임 협의회 기록 검사 비용 신고 표시 보관".split()


def _title(kind: str, n: int) -> str:
    return f"제{n}조({WORDS[n % 14]})" if kind == "조" else f"[별표 {n}]"


def _own(kind: str, n: int) -> str:
    if kind == "조":
        return f"{_title(kind, n)} ① 온실의 관리자는 {WORDS[n * 5 % 14]} 계획을 세운다."
    return f"{_title(kind, n)} {WORDS[n % 14]}의 기준. 온실의 {WORDS[n * 5 % 14]} 항목을 적는다."


@pytest.fixture(params=["nodes", "both", "sources"])
def ask(request, tmp_path):
    """조문이나 별표 160개와, ``n``을 인용하는 다른 조문 12개. 글은 노드에만, 둘 다에, 원문에만 있다."""
    stores: list[Any] = []

    def store(kind: str, n: int) -> HybridQuery:
        path = tmp_path / str(len(stores))
        path.mkdir()
        vec, docs = build_vector_store("sqlite-vec", path, 512, ef=_pairs), LocalSQLDocStore(str(path / "doc.db"))
        cited = f"제{n}조제1항" if kind == "조" else f"별표{n}2"
        titles = {f"own{k}": _title(kind, k) for k in range(1, 161)} | {f"cite{k}": f"제{161 + k}조({WORDS[k]})" for k in range(12)}
        texts = {f"own{k}": _own(kind, k) for k in range(1, 161)} | {
            f"cite{k}": f"제{161 + k}조({WORDS[k]}) {cited}에 따른 {WORDS[k * 5 % 14]}은 관리자가 정한다." for k in range(12)}
        for key, text in texts.items():
            docs.upsert_node_doc("evidence", "Evidence", key, {"text": titles[key] if request.param == "sources" else text, "pack_id": "a"})
            if request.param != "nodes":
                docs.upsert_source(key, text, {"pack_id": "a", "space": "evidence", "node_id": key})
        vec.upsert_texts([*texts.values()], [{"pack_id": "a", "space": "evidence", "node_id": key} for key in texts], [*texts])
        docs.node_bm25_sync_pending()
        stores.append((HybridQuery(vec, MagicMock(available=False), doc_store=docs), docs, vec))
        return stores[-1][0]

    yield store
    for hq, docs, vec in stores:
        hq.stop_bm25_worker(timeout=10)
        docs.close()
        vec.close()


@pytest.mark.parametrize(("kind", "numbers", "questions"), [
    ("조", (3, 8, 38, 138), ("제{}조는 무엇을 정하나", "제{}조 제1항은 무엇을 정하나", "제{}조제1항은 무엇을 정하나")),
    ("별표", (1, 3, 13), ("별표 {}", "별표 {}의 기준은 무엇인가")),
])
def test_the_table_of_the_issue(ask, monkeypatch, kind, numbers, questions):
    for n in numbers:
        hq = ask(kind, n)
        for question in questions:
            got = _ids(hq.query(question.format(n), pack_ids=["a"], limit=10))
            with monkeypatch.context() as change:
                change.setattr(query_module, "_with_asked_articles", _nothing)
                before = _ids(hq.query(question.format(n), pack_ids=["a"], limit=10))
            place, cites = got.index(f"own{n}"), [at for at, key in enumerate(got) if key.startswith("cite")]
            assert place < 2 and got[0] == before[0], (n, question)
            assert place <= (before.index(f"own{n}") if f"own{n}" in before else 10)
            assert bool(cites) == any(key.startswith("cite") for key in before)
            assert kind == "조" or not cites or place < cites[0]


def _rows(*numbers: int) -> dict[str, str]:
    return {f"a{n}": f"제{n}조(신고)\n{n}일" for n in numbers}


def test_only_the_places_change(dep, tmp_path):  # noqa: F811
    """창의 글과 점수의 값은 그대로이고, 점수는 자리마다 내려간다. 더 찾지 않는다."""
    _fill(dep, tmp_path, {**GUIDES, **_rows(71, 72, 73)})
    window = ("guide0", "guide1", "a73", "guide2", "a72")

    def ask(question: str) -> Any:
        with _first(dep.hybrid, *window):
            return dep.hybrid.query(f"{TOPIC} {question}", pack_ids=[PACK], limit=5)

    with patch.object(query_module, "_with_asked_articles", _nothing):
        before = ask("제72조 제73조")
        plain = ask("신고 안내")
    with patch.object(dep.hybrid, "_search", wraps=dep.hybrid._search) as search:
        got = ask("제72조 제73조")
        assert search.call_count == 1
    assert _ids(before) == [*window] and _ids(got) == ["guide0", "a72", "a73", "guide1", "guide2"]
    assert [r.score for r in got.results] == sorted((r.score for r in before.results), reverse=True)
    assert _whole(ask("신고 안내")) == _whole(plain)
    window = ("guide0", "a72", "guide1", "a73")
    with patch.object(query_module, "_with_asked_articles", _nothing):
        before = ask("제72조")
    assert _whole(ask("제72조")) == _whole(before)


def test_an_article_that_is_not_sure_stays(dep, tmp_path):  # noqa: F811
    """줄인 이름에 맞는 조문과 어느 법인지 적혀 있지 않은 조문은 옮기지 않는다. 같은 번호가 둘이면 앞의 것을 옮긴다."""
    _fill(dep, tmp_path, {**GUIDES, "bare": "제4조(신고)\n신고", "safe": "산업안전보건법 제4조(정부)\n정부", "a5": "제5조(신고)\n신고", "b5": "제5조(등록)\n등록"})
    for key in ("bare", "safe"):
        with _first(dep.hybrid, "guide0", "guide1", key):
            got, _warnings = _query(dep, "산안법 제4조")
        assert [*got] == ["guide0", "guide1", key]
    with _first(dep.hybrid, "guide0", "guide1", "b5", "a5"):
        got, _warnings = _query(dep, "제5조")
    assert [*got] == ["guide0", "b5", "guide1", "a5"]


def test_a_comment_with_the_article_in_it_does_not_take_its_place(dep, tmp_path):  # noqa: F811
    note = "온실관리법 해설\n신고를 자세히 풀이한다.\n제72조(신고)\n72일"
    _fill(dep, tmp_path, {**GUIDES, **_rows(72), "note": note})
    with _first(dep.hybrid, "guide0", "guide1", "note", "a72"):
        got, _warnings = _query(dep, "제72조")
    assert [*got] == ["guide0", "a72", "guide1", "note"]


def test_the_search_takes_the_article_and_not_a_comment(dep, tmp_path):  # noqa: F811
    """둘 다 창 밖이면 낱말 검색에서 해설이 앞서도 조문을 넣는다. 조문이 다른 팩에 있어도 같다."""
    note = "해설서\n온실관리법 제72조(신고) 풀이\n온실관리법 제73조(등록) 풀이\n온실관리법 제72조 제73조"
    long = "\n" + "관리자는 바뀐 것을 관청에 알리고 기록을 남긴다. " * 12
    _fill(dep, tmp_path, {**GUIDES, "note": note, "own": f"온실관리법 제72조(신고){long}"})
    _fill(dep, tmp_path, {"other": f"온실관리법 제73조(등록){long}"}, pack=SECOND)
    for number, wanted in (("제72조", "own"), ("제73조", "other")):
        with _first(dep.hybrid):
            got, _warnings = _query(dep, f"온실관리법 {number}", pack_ids=[PACK, SECOND], auto_pack=False)
        assert [*got][1] == wanted and "note" not in got


def test_a_folded_member_does_not_make_the_first_line():
    """접힌 구성원이 조문으로 시작해도, 보이는 글이 다른 글이면 조문 자신보다 앞서지 않는다."""
    parts = {key: query_module._result_text.ResultParts(bodies=[(text, None)]) for key, text in (
        ("session", "점검 대화"), ("text", "제38조(신고)\n신고"), ("own", "온실관리법\n제38조(신고)\n신고"))}
    refs = article_refs.references("제38조")
    folded = {"node_id": "session", query_module._FOLDED_MEMBERS: [{"node_id": "text"}]}
    fits = [query_module._article_fits(refs, item, parts.get, lambda _node_id: None) for item in (folded, {"node_id": "own"})]
    assert fits == [[(4, False)], [(4, True)]]


def test_a_number_without_a_law_in_several_packs(dep, tmp_path):  # noqa: F811
    """어느 법의 것인지 모르므로 따로 찾은 조문은 끝에 둔다. 원래 답에 있던 조문은 앞으로 온다."""
    _fill(dep, tmp_path, {**GUIDES, **_rows(71)}, GUIDE_TITLES)
    _fill(dep, tmp_path, {"b72": "제72조(신고)\n신고"}, pack=SECOND)
    for packs, wanted in (([PACK, SECOND], ["guide0", "a71", "guide1", "b72"]), ([PACK], ["guide0", "a71", "guide1", "guide2"])):
        with _first(dep.hybrid, "guide0", "guide1", "guide2", "a71"):
            got, _warnings = _query(dep, "제71조 제72조", pack_ids=packs, auto_pack=False)
        assert [*got] == wanted
    # 답에 있던 노드에 찾은 조각을 더한 것도 따로 찾은 것이다.
    _node(dep, "book", {"title": f"{TOPIC} 책"})
    _load(dep, tmp_path, PACK, [_chunk("book1", "머리말", "book"), _chunk("book74", "제74조(신고)\n신고", "book")])
    for packs, wanted in (([PACK, SECOND], ["guide0", "guide1", "book"]), ([PACK], ["guide0", "book", "guide1"])):
        with _first(dep.hybrid, "guide0", "guide1", "book"), _titles_only(dep.hybrid):
            got, _warnings = _query(dep, "제74조", pack_ids=packs, auto_pack=False)
        assert [*got] == wanted and "제74조(신고)" in got["book"]["text"]


def test_the_words_around_the_number_choose_the_law(dep, tmp_path):  # noqa: F811
    laws = {f"law{n}": f"보기{'가나다라마바사아자차'[n]}법 제60조(신고)\n신고는 해마다 한다." for n in range(10)}
    _fill(dep, tmp_path, {**GUIDES, **laws, "leave": "근로법 제60조(휴가)\n근로한 사람에게 휴가를 며칠 준다. 휴가의 일수는 해마다 하루씩 는다."})
    with _first(dep.hybrid):
        got, warnings = _query(dep, "제60조 휴가 일수")
        assert [*got][1] == "leave" and not warnings
    with patch.object(dep.hybrid, "_fts_search", wraps=dep.hybrid._fts_search) as search, _first(dep.hybrid):
        got, _warnings = _query(dep, "제60조 휴가 일수와 제60조 신고")  # 두 번 적은 조문은 한 번만 찾는다.
        assert search.call_count == 2 and [*got][1] in {*laws, "leave"}


def test_a_number_alone_is_asked_once_in_each_form(dep, tmp_path):  # noqa: F811
    _fill(dep, tmp_path, GUIDES)
    with patch.object(dep.hybrid, "_fts_search", wraps=dep.hybrid._fts_search) as search:
        dep.hybrid.query("제99조", pack_ids=[PACK], limit=4)
    assert [call.args[0] for call in search.call_args_list] == ["제99조", "제99조", "\x1f제 99 조"]


def test_a_number_is_found_when_many_texts_of_the_topic_cite_it(dep, tmp_path):  # noqa: F811
    """둘레의 낱말로 찾지 못하면 번호만으로 찾는다."""
    cites = {f"cite{n}": f"시기 절차 계획서 보고서 {n}번은 제3조 에 따라 낸다" for n in range(90)}
    _fill(dep, tmp_path, {**GUIDES, **cites, "own": "제3조(목적)\n" + "온실을 안전하게 돌보는 데 필요한 일을 정한다. " * 12})
    with _first(dep.hybrid):
        got, _warnings = _query(dep, "제3조")
    assert [*got][1] == "own"


def test_the_text_of_a_node_can_be_in_another_field(dep, tmp_path):  # noqa: F811
    _fill(dep, tmp_path, GUIDES)
    for at, name in enumerate(("summary", "description", "statement")):
        _node(dep, f"n{at}", {name: f"제{at + 1}조(신고)\n{at}일에 한다"})
    with _first(dep.hybrid, "guide0", "guide1", "n0", "n1", "n2"):
        got, _warnings = _query(dep, "제1조 제2조 제3조", limit=5)
    assert [*got] == ["guide0", "n0", "n1", "n2", "guide1"]


def test_a_list_of_titles_does_not_stop_the_search(dep, tmp_path):  # noqa: F811
    _fill(dep, tmp_path, {**GUIDES, "list": "관련 법규\n온실관리법 제71조(대상)\n온실관리법 제72조(점검)\n온실관리법 제73조(등록)", "own": "온실관리법 제72조(점검)\n점검한다."})
    with _first(dep.hybrid, "guide0", "list", "guide1", "guide2"):
        got, _warnings = _query(dep, "온실관리법 제72조")
        with patch.object(query_module, "_with_asked_articles", _nothing):
            before, _warnings = _query(dep, "온실관리법 제72조")
    assert [*got] == ["guide0", "own", "list", "guide1"]
    scores = [r["score"] for r in before.values()][:3]
    assert [r["score"] for r in got.values()] == sorted([*scores, min(scores)], reverse=True)  # 다른 검색의 점수는 견줄 수 없다.


def test_a_name_away_from_the_number_looks_for_its_article(dep, tmp_path):  # noqa: F811
    _fill(dep, tmp_path, {**GUIDES, "other": "온실관리법 제3조(정의)\n뜻을 정한다.", "own": "온실 점검기준 제3조(시기)\n해마다 한다."})
    with _first(dep.hybrid, "guide0", "other", "guide1", "guide2"):
        got, _warnings = _query(dep, ", 점검기준 가운데 시기를 정한 제3조")
    assert [*got] == ["guide0", "own", "other", "guide1"]


def test_an_article_without_a_law_does_not_join_the_one_that_is_there(dep, tmp_path):  # noqa: F811
    """떨어진 이름이 주제일 때, 답에 있는 조문으로 충분하면 어느 법인지 모르는 조문을 더 넣지 않는다."""
    _fill(dep, tmp_path, {**GUIDES, "own": "온실관리법 시행령 제72조(업체의 등록기준)\n업체는 등록한다."})
    _fill(dep, tmp_path, {"bare": "제72조(보안)\n보안"}, pack=SECOND)
    for window, wanted in ((("own", "guide0", "guide1", "guide2"),) * 2, (("guide0", "guide1", "guide2", "guide3"), None)):
        with _first(dep.hybrid, *window):
            got, _warnings = _query(dep, ", 등록기준 가운데 업체를 정한 제72조", pack_ids=[PACK, SECOND], auto_pack=False)
        assert (tuple(got) == wanted) if wanted else {"own", "bare"} & got.keys()


def test_begins():
    [ref] = article_refs.references("온실관리법 제72조")
    assert ref.begins(["해설\n제72조(업무)", "온실관리법 제72조(업무)\n한다."])
    assert not ref.begins(["해설\n제72조(업무)", "", "제72조에 따라 한다."])
    assert ref.begins([unicodedata.normalize("NFD", "온실관리법\n\n제72조(업무)\n한다.")])
