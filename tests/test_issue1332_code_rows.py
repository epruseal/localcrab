"""#1332: 글에서 코드를 확인하고, 한 코드에서 읽을 원문 수는 한 번만 센다."""

from __future__ import annotations

import sqlite3

import pytest

from opencrab.ontology import code_spell
from opencrab.ontology.code_spell import as_asked, codes, spaced_codes
from opencrab.ontology.text_cues import SURE_NAMES, query_terms, question_words, word_forms
from opencrab.stores import _source_fts_rank as rank
from tests.test_issue1322_sure_names import make as make  # noqa: F401

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")


def _sources(hq, question):
    return hq._fts_search(question, None, 500, pack_ids=["a"])


def _nodes(hq, question):
    return hq._bm25_search_with_warnings(question, pack_ids=["a"], spaces=None, limit=500)[0]


@pytest.mark.parametrize(("asked", "bad"), [("kt_4417", "KT, 4417 부품"), ("a_730", "a 730 page book"), ("qx_7r", "qx.7r 부품")])
def test_underscore_needs_a_code(make, asked, bad):  # noqa: F811
    hq = make({}, {"bad": bad})
    hits = _sources(hq, asked)
    assert not hits and asked in hits.absent_names
    hits = _sources(make({}, {"bad": bad, "good": asked, "joined": asked.replace("_", "")}), asked)
    assert {h["node_id"] for h in hits if asked in h.get(SURE_NAMES, ())} == {"good", "joined"}


@pytest.mark.parametrize("over", [True, False])
def test_read_limit_per_code(make, monkeypatch, over):  # noqa: F811
    rows = {**{f"a{i}": "QX7-R20" for i in range(150)}, **{f"b{i}": "QX-7-R20" for i in range(150)}, "comma": "QX-7, R20"}
    if not over:
        rows["a0"] += " QX-7-R20"
        del rows["b0"]
    hq = make({}, rows)
    reads = []
    matched = set()
    code_rows = rank._Forms.code_rows

    def collect(self, code, phrases):
        result = code_rows(self, code, phrases)
        ids = dict(self._execute(f"SELECT id, c0 FROM {rank.CONTENT}", ()))
        for _phrase, positions in result.rows:
            matched.update(ids[rowid] for rowid in self._in_scope.rowids[positions].tolist())
        return result

    monkeypatch.setattr(rank._Forms, "code_rows", collect)
    execute = rank._Forms._execute

    def watch(self, sql, params):
        if "SELECT id, c1 FROM" in sql:
            reads.append(sql)
        return execute(self, sql, params)

    monkeypatch.setattr(rank._Forms, "_execute", watch)
    hits = _sources(hq, "QX7-R20")
    assert len(reads) == (0 if over else 1)
    # R20만 맞아도 낱말 검색 결과에 든다. 코드로 센 행은 구문 결과에서 확인한다.
    assert "comma" in {h["node_id"] for h in hits}
    assert matched == (set(rows) if over else set(rows) - {"comma"})


@pytest.mark.parametrize("tail", ["과", "도", "만"])
@pytest.mark.parametrize("memory", [False, True])
def test_particle_on_a_spaced_code(make, tail, memory):  # noqa: F811
    rows = {"split": f"KT 4417{tail} 같다", "joined": "KT4417 비교", "other": "KT 4418 비교"}
    hq = make(rows, rows, memory=memory)
    for question in ("KT4417", f"KT 4417{tail} KT 4418 비교"):
        for search in (_nodes, _sources):
            hits = search(hq, question)
            assert {h["node_id"] for h in hits if "kt4417" in h.get(SURE_NAMES, ())} == {"joined", "split"}, (question, search)


@pytest.mark.parametrize("first", ["KT4417", "KT-4417"])
def test_one_real_and_one_false_occurrence(make, first):  # noqa: F811
    rows = {"comma": f"{first} 부품. KT, 4417 개를 센다", "one": f"{first} 부품. LM, 4417 개를 센다", "two": f"{first} 부품. KT-4417 개를 센다"}
    hits = _sources(make({}, rows), "KT4417")
    scores = {h["node_id"]: h["score"] for h in hits}
    assert scores["comma"] == scores["one"] < scores["two"], scores


def test_one_document_with_two_spellings(make):  # noqa: F811
    rows = {"both": "KT4417은 KT-4417 부품", **{f"n{i}": "KT-4417 부품" for i in range(9)}}
    hq = make(rows, rows)
    found = []
    for h, search in ((hq, _nodes), (make(rows, memory=True), _nodes), (hq, _sources)):
        hits = search(h, "KT4417")
        found.append(sum("kt4417" in row.get(SURE_NAMES, ()) for row in hits))
    assert found == [10, 10, 10], found


@pytest.mark.parametrize(("amount", "ending"), [("100", "만 원 이하"), ("1000", "만 원 이하"), ("1000", "만원")])
def test_currency_is_not_a_code(make, amount, ending):  # noqa: F811
    question = f"TV {amount}{ending}"
    rows = {"price": question, "model": f"TV{amount} 제품"}
    hq = make(rows, rows)
    for search in (_sources, _nodes):
        assert not any(SURE_NAMES in h for h in search(hq, question))
        assert {h["node_id"] for h in search(hq, f"TV{amount}") if SURE_NAMES in h} == {"model"}
    assert not codes(question) and not spaced_codes(question)
    assert as_asked(f"TV{amount}", question) == question
    assert not any(word.stems == (amount,) for word in question_words(question))


@pytest.mark.parametrize("unit", ["원", "원까지", "달러", "유로", "엔", "위안"])
def test_explicit_currency_and_particle(unit):
    assert not codes(f"TV 1000만 {unit}")
    assert spaced_codes("KT 4417만 원한다") == {"KT 4417"}


def test_plain_numbers_keep_their_readings(make):  # noqa: F811
    rows = {"number": "4417", "unit": "4417도", "limit": "4417만", "with": "4417과"}
    hq = make(rows, rows)
    assert not set(word_forms("4417")).intersection({"4417도", "4417만", "4417과"})
    assert query_terms("4417") == (["4417"], {})
    for search in (_nodes, _sources):
        assert [hit["node_id"] for hit in search(hq, "4417")] == ["number"]
    for year in ("1998", "2026"):
        assert not codes(f"KT {year}도")


def test_particle_before_a_word_starting_with_currency(make):  # noqa: F811
    question = "KT 4417만 원인 분석"
    assert spaced_codes(question) == {"KT 4417"}
    assert as_asked("KT4417", question) == "KT4417만 원인 분석"
    rows = {"split": question, "joined": "KT4417 원인 분석", "price": "KT 4417만 원 이하"}
    hq = make(rows, rows)
    for search in (_nodes, _sources):
        for asked in (question, "KT4417"):
            assert {h["node_id"] for h in search(hq, asked) if "kt4417" in h.get(SURE_NAMES, ())} == {"split", "joined"}


@pytest.mark.parametrize("position", [16, 17])
@pytest.mark.parametrize("repeat", ["KT 4417", "kt 4417", "KT-4417"])
def test_duplicate_spelling_at_the_pattern_limit(monkeypatch, position, repeat):
    middle = [f"ZX{i}" for i in range(100, 100 + position - 2)]
    question = " ".join(["KT 4417", *middle, repeat, "LM 9900"])
    expected = list(middle) if repeat == "KT-4417" else ["KT 4417", *middle]
    made = []
    original = code_spell._code
    monkeypatch.setattr(code_spell, "_code", lambda asked: made.append(asked) or original(asked))
    codes.cache_clear()
    try:
        assert spaced_codes(question) == ({"LM 9900"} if repeat == "KT-4417" else {"LM 9900", "KT 4417", repeat})
        assert not made
        assert [code.asked for code in codes(question)] == expected
        assert made == expected
    finally:
        codes.cache_clear()


def test_underscore_counts_real_occurrences(make):  # noqa: F811
    rows = {"two": "KT_4417 KT_4417", "one": "KT_4417 KT, 4417", "other": "KT_4417 QX 4417"}
    scores = {h["node_id"]: h["score"] for h in _sources(make({}, rows), "KT_4417")}
    assert scores["two"] > scores["one"] == scores["other"]


@pytest.mark.parametrize(("asked", "form", "loose"), [("KT_4417", "KT-4417", False), ("A_730", "a 730 page book", True)])
def test_underscore_over_the_read_limit(make, asked, form, loose):  # noqa: F811
    rows = {f"row{i}": form for i in range(301)}
    rows["joined"] = asked.replace("_", "")
    hits = _sources(make({}, rows), asked)
    assert {hit["node_id"] for hit in hits} == ({"joined"} if loose else set(rows))


def test_two_forms_in_a_question_do_not_join_a_number(make):  # noqa: F811
    question = "AB-CD 12 대 AB-CD.12면 이하"
    rows = {"x": "12는", "y": "12", "z": "12면", "a": "AB-CD 12", "b": "AB-CD.12면 이하"}
    assert [h["node_id"] for h in _sources(make({}, rows), question)] == ["b", "a", "y", "z"]
