"""#1063: the source keyword search counts a word and the word with a particle as one word."""

from __future__ import annotations

import os
import sqlite3
import uuid

import pytest

from opencrab.ontology.bm25 import BM25Index
from opencrab.ontology.text_cues import question_words, word_forms
from opencrab.stores import _source_fts_rank as frank
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

PG_URL = os.environ.get("OPENCRAB_PG_TEST_URL")


@pytest.fixture
def store(tmp_path):
    made = LocalSQLDocStore(str(tmp_path / "docs.db"))
    if not made.supports_keyword:
        pytest.skip("FTS5 unavailable in this SQLite build")
    return made


@pytest.fixture(params=["sqlite", "pg"])
def both(request):
    """The rules of a word that the two stores share (#1113)."""
    if request.param == "sqlite":
        yield request.getfixturevalue("store")
        return
    if not PG_URL:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    from sqlalchemy import create_engine, text

    from opencrab.stores.pg_doc_store import PgDocStore

    schema = f"forms_{uuid.uuid4().hex[:12]}"
    engine = create_engine(PG_URL)
    try:
        yield PgDocStore(engine, schema=schema)
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def _fill(store, **texts):
    for name, text in texts.items():
        store.upsert_source(name, text, {"pack_id": "secret" if name.startswith("secret") else "p"})


def _search(store, question):
    return {r["source_id"]: r["score"] for r in store.keyword_search(question, pack_ids=["p"], limit=50)}


def _same(store, first, second):
    """PostgreSQL adds a very small part for the texts of the same words."""
    return first == second if isinstance(store, LocalSQLDocStore) else first == pytest.approx(second, abs=1e-4)


def _answer(store, question):
    """The hits in order, as the caller gets them."""
    return store.keyword_search(question, pack_ids=["p"], limit=50)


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
def test_a_question_finds_every_form(both, word, asked):
    _fill(both, bare=f"{word} 기준", subject=f"{word}가 끝났다", object=f"{word}를 다툰다", compound=f"{word}수당 지급",
          other="다른 이야기")
    assert set(_search(both, word + asked)) == {"bare", "subject", "object"}


def test_a_code_with_a_number_keeps_the_number(both):
    _fill(both, bare="ABC-1234 규정", joined="ABC-1234에서 규정", other="ABC-1235에서 규정")
    assert question_words("ABC-1234 1234") == [("ABC", ("ABC",)), ("1234", ("1234",)), ("1234", ())]
    got = _search(both, "ABC-1234에서")
    assert _same(both, got["bare"], got["joined"]) and got["joined"] > got["other"]


def test_the_documents_show_whether_the_end_is_a_particle(both):
    _fill(both, city="고양은 넓다", cat="고양이 사진")
    assert set(_search(both, "고양이")) == {"city", "cat"}
    # 요청하지 않은 팩의 문서는 근거가 아니다.
    _fill(both, secret="고양이가 잔다")
    assert set(_search(both, "고양이")) == {"city", "cat"}
    _fill(both, cats="고양이가 잔다")
    assert set(_search(both, "고양이")) == {"cat", "cats"}


@pytest.mark.parametrize("asked, right, wrong", [
    ("어린이나", ["어린이가 온다"], ["어린 나이"]),
    ("고속도로는", ["고속도로에서 달린다", "고속도로를 넓힌다"], ["고속도 열차"]),
    ("상한가", ["상한가를 쳤다"], ["상한을 정한다"]),
    # 알려진 한계: 두 뜻이 함께 있으면 긴 줄기만 쓴다.
    ("공시가", ["공시가를 산정했다"], ["공시를 미뤘다"]),
])
def test_the_longest_reading_in_the_documents_wins(both, asked, right, wrong):
    _fill(both, **{f"right{i}": t for i, t in enumerate(right)}, **{f"wrong{i}": t for i, t in enumerate(wrong)})
    assert set(_search(both, asked)) == {f"right{i}" for i in range(len(right))}


def test_a_reading_needs_a_document_of_the_asked_packs(both):
    _fill(both, young="어린 나이", secret="어린이가 온다")
    assert set(_search(both, "어린이나")) == {"young"}
    _fill(both, child="어린이가 온다")
    assert set(_search(both, "어린이나")) == {"child"}


def test_a_word_of_one_syllable_is_searched_as_written(both):
    """"수"와 "수도"처럼, 한 글자에 조사를 붙인 꼴은 대개 다른 낱말이다."""
    _fill(both, bare="법 조문", topic="법은 어렵다")
    assert set(_search(both, "법")) == {"bare"}
    assert set(_search(both, "법은")) == {"topic"}


def test_a_longer_particle_does_not_show_a_word(both):
    _fill(both, topic="회사로는 부족하다", bare="회사 규정")
    assert set(_search(both, "회사로")) == {"topic", "bare"}
    _fill(both, defined="규정이란 무엇인가", subject="규정은 넓다")  # "이란", not "규정이" and "란".
    assert set(_search(both, "규정이")) >= {"defined", "subject"}


@pytest.mark.parametrize("asked, stacked", [
    ("서울에서", "서울에서만"), ("회사로는", "회사로도"), ("근로자에게", "근로자에게도"), ("근로자로서", "근로자로서의"),
    ("계약만", "계약만으로"), ("휴가까지", "휴가까지는"), ("창고에", "창고에만"),
])
def test_two_particles_do_not_show_a_word(both, asked, stacked):
    """목록에 없는 조사 결합이 문서 하나에 있어도 조사만 다른 문서를 잃지 않는다. 그 문서도 찾는다."""
    word = question_words(asked)[0].stems[-1]
    _fill(both, bare=f"{word} 안내", of=f"{word}의 안내", stacked=f"{stacked} 다룬다", other="다른 이야기")
    assert set(_search(both, asked)) == {"bare", "of", "stacked"}


@pytest.mark.parametrize("asked, longer, shorter", [("고속도로는", "고속도로를", "고속도의"), ("정신과에서", "정신과를", "정신의")])
def test_a_word_that_ends_like_a_particle_stays_whole(both, asked, longer, shorter):
    _fill(both, longer=f"{longer} 찾는다", unclear=f"{longer[:-1]}만 있다", shorter=f"{shorter} 이야기")
    assert set(_search(both, asked)) == {"longer", "unclear"}


def test_a_letter_that_python_folds_in_another_way(both):
    _fill(both, city="İstanbul 안내", other="다른 이야기")
    assert set(_search(both, "İstanbul")) == {"city"}


def test_a_name_that_ends_with_an_underscore_counts_once(both):
    """FTS5는 밑줄을 버리므로 이름의 구절이 붙은 꼴에도 맞는다."""
    _fill(both, bare="__init__ 실행 설명", joined="__init__을 실행")
    got = _search(both, "__init__")
    assert got["bare"] == got["joined"]


def test_a_number_of_a_code_is_no_amount(both):
    _fill(both, code="GPT-4는 모델이다", money="요금은 4만 원", heat="기온은 4도")
    assert set(_search(both, "GPT-4")) == {"code"}


def test_the_forms_add_up_to_one_word(store):
    _fill(store, one="해고 해고 해고 가나 다라", three="해고는 해고를 해고의 가나 다라", once="해고는 가나 다라 마바 사아", none="가나 다라 마바 사아 자차")
    got = _search(store, "해고")
    assert got["one"] == got["three"] > got["once"]


def test_a_rare_form_does_not_weigh_more(both):
    _fill(both, rare="해고까지 가나", **{f"d{i}": "해고를 가나" for i in range(6)}, **{f"n{i}": "마바 사아" for i in range(12)})
    got = _search(both, "해고까지")
    assert len(got) == 7 and _same(both, max(got.values()), min(got.values()))


def test_documents_outside_the_packs_change_nothing(both, caplog):
    _fill(both, a="해고는 어렵다", b="해고 수당", c="고양이 고양은")
    before = {q: _answer(both, q) for q in ("해고를", "고양이", "해고에서 고양이는")}
    _fill(both, **{f"secret{i}": "해고에서 해고를가 고양이가 고양이는 해고" for i in range(9)})
    assert {q: _answer(both, q) for q in before} == before and not caplog.records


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


def test_the_word_list_changes_nothing(store, monkeypatch, caplog):
    """낱말 목록은 전용 읽기 연결에만 있다. 호출자의 트랜잭션에서는 꼴을 하나씩 찾는다."""
    _fill(store, a="해고는 어렵다 foo_bar를", b="해고 수당 café는", c="고양이가 고양은 해고수당은", d="ABC-1234에서 cafe를")
    questions = ("해고를", "고양이", "foo_bar", "foo_bar를", "foo_bar에서", "café", "CAFE의", "ABC-1234 해고", "해고수당")
    listed = {q: _answer(store, q) for q in questions}
    assert all(listed.values())
    with store._own_tx(store._conn):
        assert {q: _answer(store, q) for q in questions} == listed
    assert store._conn.execute("SELECT count(*) FROM temp.sqlite_master").fetchone()[0] == 0
    monkeypatch.setattr(frank._Forms, "_searched_rows", None)
    assert _answer(store, "해고를") == listed["해고를"]  # It needs no search per form.
    assert not caplog.records


def test_the_word_list_reads_the_snapshot_of_the_search(store, tmp_path, monkeypatch):
    """적힌 꼴을 찾은 뒤 다른 연결이 커밋해도 나머지 꼴은 같은 시점에서 읽는다."""
    _fill(store, a="해고의 기준", b="해고를 다툰다")
    before = _answer(store, "해고를")
    writer = LocalSQLDocStore(str(tmp_path / "docs.db"))
    read = frank._Forms._listed_rows

    def write_first(self, *args):
        writer.upsert_source("late", "해고는 어렵다", {"pack_id": "p"})
        return read(self, *args)

    monkeypatch.setattr(frank._Forms, "_listed_rows", write_first)
    assert _answer(store, "해고를") == before
    monkeypatch.undo()
    assert set(_search(store, "해고를")) == {"a", "b", "late"}
    writer.close()


def test_a_repeated_word_is_read_once(store, monkeypatch):
    _fill(store, a="해고의 기준")
    seen = []
    read = frank._Forms.word_rows
    monkeypatch.setattr(frank._Forms, "word_rows", lambda self, word: seen.append(word.token) or read(self, word))
    assert _search(store, "해고를 해고를 해고는")["a"] and seen == ["해고를", "해고는"]


def test_a_search_works_without_the_word_list(store, tmp_path, monkeypatch, caplog):
    """임시 표를 만들지 못하는 연결에서도 같은 답을 낸다."""
    _fill(store, bare="해고 기준", subject="해고가 끝났다", other="다른 이야기")
    listed = _search(store, "해고를")
    store.close()
    again = LocalSQLDocStore(str(tmp_path / "docs.db"))
    make = again._new_conn

    def read_only():
        conn = make()
        conn.execute("PRAGMA query_only=ON")
        return conn

    monkeypatch.setattr(again, "_new_conn", read_only)
    assert _search(again, "해고를") == listed and set(listed) == {"bare", "subject"}
    assert not frank.has_word_list(again._fts_read_conn()) and "no word list" in caplog.text
    again.close()


def test_a_name_without_a_particle_finds_the_joined_nodes():
    index = BM25Index.build([
        {"node_id": "joined", "space": "s", "node_type": "Note", "pack_id": "p", "properties": {"text": "GLIMMER를 켠다"}},
        {"node_id": "bare", "space": "s", "node_type": "Note", "pack_id": "p", "properties": {"text": "GLIMMER 설명"}},
        {"node_id": "other", "space": "s", "node_type": "Note", "pack_id": "p", "properties": {"text": "다른 이야기"}},
    ])
    assert [h["node_id"] for h in index.search("GLIMMER 고르기", limit=5, pack_ids=["p"])] == ["bare", "joined"]
    # 영어 질의는 낱말마다 꼴을 찾는 값이 커서 늘리지 않는다(알려진 한계).
    assert [h["node_id"] for h in index.search("GLIMMER", limit=5, pack_ids=["p"])] == ["bare"]


def test_a_question_with_many_names_fits_in_one_search(store):
    """이름 하나가 찾는 꼴이 많아도 문장 하나의 변수 수를 넘지 않는다."""
    store.upsert_node_doc("s", "Note", "n", {"text": "word59를 켠다", "pack_id": "p"})
    store._fts_read_conn().setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 40)
    hits, _warnings = store.node_bm25_search("해고 " + " ".join(f"word{i}" for i in range(60)), pack_ids=["p"], limit=5)
    assert [h["node_id"] for h in hits] == ["n"]
