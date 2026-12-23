"""#1063: the source keyword search counts a word and the word with a particle as one word."""

from __future__ import annotations

import pytest

from opencrab.ontology.bm25 import BM25Index
from opencrab.ontology.pack_registry import _accumulate, _read_question
from opencrab.ontology.text_cues import question_words, word_forms
from opencrab.stores import _source_fts_rank as frank
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests.test_doc_store_equivalence import pg_store as pg_store  # noqa: PLC0414  (고정물이다)


@pytest.fixture
def store(tmp_path):
    made = LocalSQLDocStore(str(tmp_path / "docs.db"))
    if not made.supports_keyword:
        pytest.skip("FTS5 unavailable in this SQLite build")
    return made


def _fill(store, **texts):
    for name, text in texts.items():
        store.upsert_source(name, text, {"pack_id": "secret" if name.startswith("secret") else "p"})


def _search(store, question):
    return {r["source_id"]: r["score"] for r in store.keyword_search(question, pack_ids=["p"], limit=50)}


@pytest.mark.parametrize("token, stems", [
    ("해고", ["해고"]), ("해고를", ["해고를", "해고"]), ("해고수당", ["해고수당"]), ("ZX90R에서", ["ZX90R"]),
    ("근로자에게는", ["근로자에게는", "근로자에게", "근로자"]), ("제3조의", ["제3조의", "제3조"]), ("LG전자를", ["LG전자를", "LG전자"]),
    # 나눌 자리가 둘이면 둘 다 후보다.
    ("고양이", ["고양이", "고양"]), ("어린이나", ["어린이나", "어린이", "어린"]), ("고속도로는", ["고속도로는", "고속도로", "고속도"]),
    # 받침과 맞지 않는 끝은 조사가 아니다.
    ("상한가", ["상한가"]), ("오토바이", ["오토바이"]), ("서울로", ["서울로", "서울"]), ("서울으로", ["서울으로"]), ("부산로", ["부산로"]),
    # 남는 것이 한 글자이거나 숫자이면 떼지 않는다. "인"은 떼지 않는다.
    ("회의", ["회의"]), ("법은", ["법은"]), ("2024부터", ["2024부터"]), ("3과", ["3과"]), ("피고인", ["피고인"]),
    # 한 글자와 숫자는 적힌 꼴로만 찾는다.
    ("수", []), ("C", []), ("2024", []),
])
def test_the_readings_of_a_word(token, stems):
    assert question_words(token) == [(token, tuple(stems))]


@pytest.mark.parametrize("stem, found, lost", [
    ("해고", ["해고는", "해고가", "해고를", "해고와", "해고로", "해고라는"], ["해고은", "해고이", "해고을", "해고과", "해고으로", "해고이라는"]),
    ("규정", ["규정은", "규정이", "규정을", "규정과", "규정으로", "규정이라는"], ["규정는", "규정가", "규정를", "규정와", "규정로", "규정라는"]),
    ("서울", ["서울은", "서울로", "서울로부터"], ["서울는", "서울으로"]),
    ("JSON", ["JSON은", "JSON는", "JSON로", "JSON으로"], ["JSON수"]),
])
def test_a_form_fits_the_sound_of_the_stem(stem, found, lost):
    forms = word_forms(stem)
    assert forms[0] == stem and {*found, stem + "의", stem + "에서"} <= set(forms) and not set(lost) & set(forms)


@pytest.mark.parametrize("word", ["해고", "GLIMMER"])
@pytest.mark.parametrize("asked", ["", "를", "에서"])
def test_a_question_finds_every_form(store, word, asked):
    _fill(store, bare=f"{word} 기준", subject=f"{word}가 끝났다", object=f"{word}를 다툰다", compound=f"{word}수당 지급",
          other="다른 이야기")
    assert set(_search(store, word + asked)) == {"bare", "subject", "object"}


def test_a_code_with_a_number_keeps_the_number(store):
    _fill(store, bare="ABC-1234 규정", joined="ABC-1234에서 규정", other="ABC-1235에서 규정")
    got = _search(store, "ABC-1234에서")
    assert got["bare"] == got["joined"] > got["other"]


def test_the_documents_show_whether_the_end_is_a_particle(store):
    _fill(store, city="고양은 넓다", cat="고양이 사진")
    assert set(_search(store, "고양이")) == {"city", "cat"}
    # 요청하지 않은 팩의 문서는 근거가 아니다.
    _fill(store, secret="고양이가 잔다")
    assert set(_search(store, "고양이")) == {"city", "cat"}
    _fill(store, cats="고양이가 잔다")
    assert set(_search(store, "고양이")) == {"cat", "cats"}


@pytest.mark.parametrize("asked, right, wrong", [
    ("어린이나", ["어린이가 온다"], ["어린 나이"]),
    ("고속도로는", ["고속도로에서 달린다", "고속도로를 넓힌다"], ["고속도 열차"]),
    ("상한가", ["상한가를 쳤다"], ["상한을 정한다"]),
    # 알려진 한계: 두 뜻이 함께 있으면 긴 줄기만 쓴다.
    ("공시가", ["공시가를 산정했다"], ["공시를 미뤘다"]),
])
def test_the_longest_reading_in_the_documents_wins(store, asked, right, wrong):
    _fill(store, **{f"right{i}": t for i, t in enumerate(right)}, **{f"wrong{i}": t for i, t in enumerate(wrong)})
    assert set(_search(store, asked)) == {f"right{i}" for i in range(len(right))}


def test_a_reading_needs_a_document_of_the_asked_packs(store):
    _fill(store, young="어린 나이", secret="어린이가 온다")
    assert set(_search(store, "어린이나")) == {"young"}
    _fill(store, child="어린이가 온다")
    assert set(_search(store, "어린이나")) == {"child"}


def test_a_word_of_one_syllable_is_searched_as_written(store):
    """"수"와 "수도"처럼, 한 글자에 조사를 붙인 꼴은 대개 다른 낱말이다."""
    _fill(store, bare="법 조문", topic="법은 어렵다")
    assert set(_search(store, "법")) == {"bare"}
    assert set(_search(store, "법은")) == {"topic"}


def test_a_longer_particle_does_not_show_a_word(store):
    _fill(store, topic="회사로는 부족하다", bare="회사 규정")
    assert set(_search(store, "회사로")) == {"topic", "bare"}


def test_the_forms_add_up_to_one_word(store):
    _fill(store, one="해고 해고 해고 가나 다라", three="해고는 해고를 해고의 가나 다라", once="해고는 가나 다라 마바 사아", none="가나 다라 마바 사아 자차")
    got = _search(store, "해고")
    assert got["one"] == got["three"] > got["once"]


def test_a_rare_form_does_not_weigh_more(store):
    _fill(store, rare="해고까지 가나", **{f"d{i}": "해고를 가나" for i in range(6)}, **{f"n{i}": "마바 사아" for i in range(12)})
    got = _search(store, "해고까지")
    assert len(got) == 7 and len(set(got.values())) == 1


def test_documents_outside_the_packs_change_nothing(store):
    _fill(store, a="해고는 어렵다", b="해고 수당", c="고양이 고양은")
    before = {q: _search(store, q) for q in ("해고를", "고양이", "해고에서 고양이는")}
    _fill(store, **{f"secret{i}": "해고에서 해고를가 고양이가 고양이는 해고" for i in range(9)})
    assert {q: _search(store, q) for q in before} == before


@pytest.mark.parametrize("asked", ["해고", "해고를", "해고까지"])
def test_a_common_word_is_searched_as_written(store, monkeypatch, asked):
    monkeypatch.setattr(frank, "COMMON_ROWS", 6)
    _fill(store, a="해고 하나", b="해고를 둘", c="해고까지 셋", d="해고는 넷", e="해고는 다섯", **{f"n{i}": "마바 사아" for i in range(9)})
    # 요청하지 않은 팩에 아무리 많아도 흔한 낱말이 되지 않는다.
    _fill(store, **{f"secret{i}": "해고는 해고를 해고까지 해고" for i in range(9)})
    assert set(_search(store, asked)) == {"a", "b", "c", "d", "e"}
    _fill(store, f="해고의 여섯")
    assert set(_search(store, asked)) == {{"해고": "a", "해고를": "b", "해고까지": "c"}[asked]}


def test_the_rows_and_not_the_occurrences_make_a_word_common(store, monkeypatch):
    monkeypatch.setattr(frank, "COMMON_ROWS", 6)
    _fill(store, **{f"d{i}": "해고의 해고를 해고는" for i in range(5)})
    assert len(_search(store, "해고")) == 5


@pytest.mark.parametrize("size", [29, 30, 31])
def test_a_common_name_keeps_the_rows_without_the_particle(store, monkeypatch, size):
    monkeypatch.setattr(frank, "COMMON_ROWS", 30)
    _fill(store, **{f"d{i}": "JSON 안내" for i in range(size)}, **{f"n{i}": "마바 사아" for i in range(40)})
    assert len(_search(store, "JSON에서")) == size


@pytest.mark.parametrize("size", [29, 30, 31])
def test_a_rare_written_form_of_a_common_word_does_not_win(store, monkeypatch, size):
    """적힌 꼴이 드물다고 무게를 크게 주면, 그 꼴만 맞은 문서가 두 낱말이 맞은 문서를 이긴다."""
    monkeypatch.setattr(frank, "COMMON_ROWS", 30)
    _fill(store, written="해고의 기록", both="해고를 정당성", **{f"d{i}": "해고를 기록" for i in range(size - 2)},
          **{f"j{i}": "마바 정당성" for i in range(9)}, **{f"n{i}": "마바 사아" for i in range(60)})
    got = _search(store, "해고의 정당성")
    assert got["both"] == max(got.values()) > got["written"]


def test_the_share_of_the_rows_makes_a_word_common(store, monkeypatch):
    monkeypatch.setattr(frank, "COMMON_ROWS", 1)
    monkeypatch.setattr(frank, "COMMON_SHARE", 0.5)
    _fill(store, a="해고 하나", b="해고를 둘", c="마바", d="사아", e="자차")
    assert set(_search(store, "해고")) == {"a", "b"}
    _fill(store, f="해고는 셋")
    assert set(_search(store, "해고")) == {"a"}


def test_the_word_list_changes_nothing(store, monkeypatch):
    """낱말 목록은 전용 읽기 연결에만 있다. 호출자의 트랜잭션에서는 꼴을 하나씩 찾는다."""
    _fill(store, a="해고는 어렵다 foo_bar를", b="해고 수당 café는", c="고양이가 고양은 해고수당은", d="ABC-1234에서 cafe를")
    questions = ("해고를", "고양이", "foo_bar", "foo_bar를", "foo_bar에서", "café", "CAFE의", "ABC-1234 해고", "해고수당")
    listed = {q: _search(store, q) for q in questions}
    assert all(listed.values())
    with store._own_tx(store._conn):
        assert {q: _search(store, q) for q in questions} == listed
    assert store._conn.execute("SELECT count(*) FROM temp.sqlite_master").fetchone()[0] == 0
    monkeypatch.setattr(frank._Forms, "_searched_rows", None)
    assert _search(store, "해고를") == listed["해고를"]  # It needs no search per form.


@pytest.mark.parametrize("word", ["근로자", "GLIMMER"])
@pytest.mark.parametrize("asked", ["", "를", "에서"])
def test_postgresql_finds_every_form(pg_store, word, asked):
    _fill(pg_store, bare=f"{word} 규정집", subject=f"{word}가 규정집에서 바뀐다", object=f"규정집의 {word}를 다툰다",
          compound=f"{word}대표 규정집", half=f"{word}만 있다")
    # 모든 낱말이 세 글자 이상이면 낱말마다 꼴 하나는 있어야 한다.
    assert set(_search(pg_store, f"{word}{asked} 규정집은")) == {"bare", "subject", "object"}


def test_postgresql_finds_every_reading(pg_store):
    """PostgreSQL은 어느 쪽인지 문서로 확인하지 않고 모두 찾는다."""
    _fill(pg_store, road="고속도로에서 규정집", speed="고속도를 규정집", other="고속버스를 규정집")
    assert set(_search(pg_store, "고속도로는 규정집")) == {"road", "speed"}


def test_postgresql_keeps_a_code_with_a_hyphen(pg_store):
    _fill(pg_store, bare="ABC-1234 규정집", joined="ABC-1234에서 규정집", other="ABC-1235 규정집")
    assert set(_search(pg_store, "ABC-1234 규정집")) == {"bare", "joined"}
    assert set(_search(pg_store, "ABC-1234에서 규정집")) == {"bare", "joined"}
    # 코드의 앞부분을 따로 적어도 코드의 꼴을 모두 찾는다.
    _fill(pg_store, both="ABC의 ABC-1234에서 규정집")
    assert set(_search(pg_store, "ABC ABC-1234 규정집")) == {"bare", "joined", "both"}


def test_postgresql_looks_for_a_short_word_without_its_particle(pg_store):
    _fill(pg_store, bare="해고 기준", subject="해고가 끝났다", other="다른 이야기")
    assert set(_search(pg_store, "해고를")) == {"bare", "subject"}


def test_a_name_without_a_particle_finds_the_joined_nodes():
    index = BM25Index.build([
        {"node_id": "joined", "space": "s", "node_type": "Note", "pack_id": "p", "properties": {"text": "GLIMMER를 켠다"}},
        {"node_id": "bare", "space": "s", "node_type": "Note", "pack_id": "p", "properties": {"text": "GLIMMER 설명"}},
        {"node_id": "other", "space": "s", "node_type": "Note", "pack_id": "p", "properties": {"text": "다른 이야기"}},
    ])
    assert [h["node_id"] for h in index.search("GLIMMER", limit=5, pack_ids=["p"])] == ["bare", "joined"]


def test_the_pack_choice_drops_an_asking_word_with_a_particle():
    assert "언제부터" not in _read_question("언제부터 해고가 되는가").words


@pytest.mark.parametrize("asked", ["해고를 GLIMMER", "해고 GLIMMER에서", "해고는 GLIMMER의"])
def test_the_pack_choice_counts_every_form(asked):
    found = {}
    hits = [{"pack_id": "p", "text": "해고의 근거와 GLIMMER가 있다", "score": 1.0}]
    _accumulate(_read_question(asked), "p", hits, [], found, set())
    assert [len(words) for words in found["p"]] == [2]
