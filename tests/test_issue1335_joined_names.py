"""#1331, #1335: 확실한 식별자는 질문이나 글에서 한글과 붙어 있어도 두 낱말 검색이 찾는다.

저장소는 실제이고 임베딩만 가짜다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import math
import sqlite3
from typing import Any

import pytest

from opencrab.ontology.text_cues import (
    _COMMON_PARTICLES,
    _NAME_ENDINGS,
    JOINED_WEIGHT,
    RARE_NAME,
    SURE_NAMES,
    Form,
    Word,
    query_terms,
    question_words,
    tokenize,
)
from opencrab.stores._source_fts_rank import phrases
from tests import test_issue1322_sure_names as sure_tests
from tests._version_env import PACK
from tests._version_search_env import SearchEnv
from tests.test_issue1322_sure_names import _add, _ask
from tests.test_issue1322_sure_names import make as make  # noqa: F401 -- fixture

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

OTHER = {f"other{i:03d}": f"고양이 사료 {i}번 봉투를 햇볕에 말린다" for i in range(100)}
MARKED = "KT4417 표시는 이송 벨트의 장력이 풀렸다는 뜻이다"


# ───────────────────── 한글이 없는 질문 (#1331) ─────────────────────


@pytest.mark.parametrize(("text", "names"), [
    ("KT4417", ["kt4417"]), ("What does KT4417 mean?", ["kt4417"]), ("lantern_sync error", ["lantern_sync"]),
    ("lanternSync fails", ["lanternsync"]), ("KT4417 or ZX90R", ["kt4417", "zx90r"]),
])
def test_an_english_question_looks_for_a_sure_name_with_particles(text, names):
    terms, forms = query_terms(text)
    assert forms == {name + particle: Form(name, JOINED_WEIGHT, True) for name in names for particle in (*_COMMON_PARTICLES, *_NAME_ENDINGS)}
    assert [term for term in terms if term not in forms] == tokenize(text)


@pytest.mark.parametrize("text", ["What does the lantern do?", "API HTTP error", "2024 API", "220V 10kg query", "lanternsync", "_private 1_000", ""])
def test_an_english_question_without_a_sure_name_stays_the_same(text):
    assert query_terms(text) == (tokenize(text), {})


@pytest.fixture
def last(monkeypatch):
    """의미 검색에서 정답이 맨 뒤에 온다."""
    def embed(texts: list[str]) -> list[list[float]]:
        near = [0.1 if "장력" in text else 0.7 if "사료" in text else 1.0 for text in texts]
        return [[c, math.sqrt(1 - c * c)] for c in near]

    monkeypatch.setattr(sure_tests, "_embed", embed)


@pytest.mark.parametrize("memory", [False, True])
@pytest.mark.parametrize("question", ["KT4417", "KT4417 error", "What does KT4417 mean?", "KT4417 뜻", "KT4417이 뭐야"])
def test_a_node_with_only_the_joined_form_is_found(last, make, question, memory):  # noqa: F811
    node = {"right": "KT4417은 이송 벨트의 장력이 풀렸다는 표시다. KT4417을 보면 멈춘다."}
    hq = make({**OTHER, **node}, memory=memory)
    outcome = _ask(hq, question)
    assert outcome.results[0].node_id == "right"
    assert not [line for line in outcome.warnings if line.startswith("question: ")]
    hits, _ = hq._bm25_search_with_warnings(question, pack_ids=["a"], spaces=None, limit=5)
    [hit] = [h for h in hits if h["node_id"] == "right"]
    assert hit[RARE_NAME] and hit[SURE_NAMES] == ("kt4417",)
    assert "kt4417" not in (hits.absent_names or ())
    missing = _ask(hq, question.replace("KT4417", "KT4418"))
    # 정말 없는 이름은 전처럼 알린다. 메모리 색인은 셀 수 없어 알리지 않는다(#1302).
    assert bool([line for line in missing.warnings if "KT4418" in line]) is not memory


# ───────────────────── 조사가 아닌 말이 붙은 질문 (#1335) ─────────────────────


def _source_hits(hq: Any, question: str, limit: int = 5) -> Any:
    return hq._fts_search(question, None, limit, pack_ids=["a"])


def _told(hits: Any) -> Any:
    return ([(h["node_id"], h["score"], h.get(RARE_NAME), h.get(SURE_NAMES)) for h in hits], hits.absent_names, hits.common_names)


@pytest.mark.parametrize("end", ["인데", "이야", "인가요", "이라던데", "이에요", "급", "용", "고장", "이면"])
def test_any_end_finds_what_a_particle_finds(make, end):  # noqa: F811
    """재정렬의 낱말 점수는 노드 검색이 센 수만 쓰므로(``_word_counts``, #1305) 여기서 더한 낱말은 그 수를 바꾸지 않는다."""
    hq = make({}, {**OTHER, "right": MARKED, "joined": "벨트를 KT4417로 멈춘다"})
    want = _told(_source_hits(hq, "KT4417은"))
    assert {node for node, *_ in want[0]} == {"right", "joined"} and all(row[2:] == (True, ("kt4417",)) for row in want[0])
    assert want[1:] == (frozenset(), frozenset())
    assert _told(_source_hits(hq, f"KT4417{end}")) == want
    missing = _source_hits(hq, f"KT4418{end}")
    # #1379: 질문에서 떼는 말이 붙었으면 없는 이름을 알린다. 다른 한글은 이름의 한 부분일 수 있어 알리지 않는다.
    assert list(missing) == [] and missing.absent_names == ({"kt4418"} if end in ("인데", "용", "이면") else frozenset())


@pytest.mark.parametrize(("question", "text"), [
    ("lantern_sync인데", "lantern_sync를 다시 켠다"), ("lanternSync라서", "lanternSync가 멈춘다"), ("신형KT4417", MARKED),
    ("신형KT4417인데", "KT4417을 바꾼다"),
])
def test_other_kinds_of_names_are_found_too(make, question, text):  # noqa: F811
    hq = make({}, {**OTHER, "right": text})
    hits = _source_hits(hq, question)
    assert [h["node_id"] for h in hits] == ["right"] and SURE_NAMES in hits[0] and hits.absent_names == frozenset()


@pytest.mark.parametrize("question", ["MP3플레이어", "MP3플레이어를", "MP3플레이어는 어디"])
def test_a_name_written_together_with_hangul_is_still_found(make, question):  # noqa: F811
    """붙여 쓴 이름만 적힌 원문도 있으므로 식별자가 없다고 알리지 않는다. 알리면 거짓 경고다(#1302)."""
    hq = make({}, {**OTHER, "right": "MP3플레이어를 끈다"})
    hits = _source_hits(hq, question)
    assert [h["node_id"] for h in hits] == ["right"] and hits.absent_names == frozenset()
    _add(hq, {}, {"apart": "MP3 파일을 옮긴다"})
    assert {h["node_id"]: h.get(SURE_NAMES) for h in _source_hits(hq, question)} == {"right": None, "apart": ("mp3",)}
    assert _source_hits(make({}, OTHER), question).absent_names == _source_hits(make({}), question).absent_names == frozenset()
    assert _source_hits(make({}, OTHER), "MP3는").absent_names == {"mp3"}


@pytest.mark.parametrize("sources", [{}, OTHER], ids=["nodes", "both"])
@pytest.mark.parametrize(("text", "end"), [
    ("KT4417은 붉은 등이다. KT4417을 본다", "이야"), ("KT4417은 붉은 등이다", "이라던데"), ("KT4417급 부품 상자", "급")])
def test_a_name_that_only_a_node_holds_is_not_told_as_absent(make, sources, text, end):  # noqa: F811
    """노드 검색은 ``KT4417은``을 ``KT4417이야``의 이름으로 세어 그 노드를 찾는다(#1332). ``KT4417급``은 다른 낱말일 수 있어 이름으로 세지 않는다."""
    rest = "벨트가 멈추면 담당자는 전원을 켜나"
    hq = make({**OTHER, "right": text, **{f"near{i}": f"{rest} {i}" for i in range(30)}}, sources)
    outcome = _ask(hq, f"KT4417{end} {rest}", limit=3)
    assert ("right" in [r.node_id for r in outcome.results]) == (end != "급")
    assert not [line for line in outcome.warnings if line.startswith("question: ")]


def test_the_joined_word_does_not_make_the_name_common(make):  # noqa: F811
    """``KT4417급``이 든 원문은 많고 ``KT4417``이 든 원문은 하나다. 조사가 붙은 질문처럼 그 하나가 드문 이름의 글이다."""
    hq = make({}, {**OTHER, "right": "KT4417 점검", **{f"part{i}": f"KT4417급 부품 {i}" for i in range(12)}})
    for question in ("KT4417은", "KT4417급"):
        hits = _source_hits(hq, question, 20)
        assert {h["node_id"]: h[SURE_NAMES] for h in hits if SURE_NAMES in h} == {"right": ("kt4417",)}
        assert hits.common_names == frozenset() == hits.absent_names


@pytest.mark.parametrize(("question", "added"), [
    ("KT4417인데 왜 멈춰?", ["kt4417"]), ("ZX90R급 KT4417용", ["kt4417", "zx90r"]), ("KT4417은 KT4417인데", []), ("KT4417 인데", []),
    ("LG전자 360도 2024년형 API인데 220V용", ["220v", "api"]), ("KT-4417인데 A-3동 B-101호", ["101", "4417"]), ("벨트가 멈춤", []), ("", []),
])
def test_only_a_sure_name_without_its_own_word_is_added(question, added):
    assert phrases(question) == [*question_words(question), *(Word(name, (name,)) for name in added)]


def test_one_store_file_answers_without_a_false_warning(tmp_path, monkeypatch):
    env = SearchEnv(tmp_path / "s", monkeypatch, install=False)
    try:
        for key, text in {**OTHER, "right": MARKED, "player": "MP3플레이어를 끈다"}.items():
            env.seed_source(key, text, vector=False)
        env.seed_node("c1", space="claim", node_type="Claim", props={"name": "고양이"})
        for question, node in (("KT4417인데 왜", "right"), ("KT4417급", "right"), ("MP3플레이어 끄기", "player")):
            answer = env.query(question, pack_ids=[PACK])
            assert answer["results"][0]["node_id"] == node
            assert not [line for line in answer.get("warnings", []) if line.startswith("question: ")]
        assert [line for line in env.query("KT4418은 왜 KT4417", pack_ids=[PACK])["warnings"] if "KT4418" in line]
    finally:
        env.close()
