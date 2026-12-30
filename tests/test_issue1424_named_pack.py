"""#1424: 앞세울 팩은 질문의 확실한 이름이 든 결과가 있으면 그 결과들만으로 고른다.

저장소는 실제이고 임베딩은 글마다 유사도를 정한 가짜다. 자료는 지어낸 것이다.
"""

from __future__ import annotations

import math
import sqlite3
from typing import Any
from unittest.mock import MagicMock

import pytest
from _vec_helpers import build_vector_store

from opencrab.ontology import query as query_module
from opencrab.ontology.query import HybridQuery, _vote
from opencrab.ontology.text_cues import RARE_NAME, SURE_NAMES
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from tests._version_pg_env import PG_URL
from tests._version_search_env import SearchEnv
from tests.test_issue1322_sure_names import _add

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

QUESTION = "AB125 브레이크 패드 부품 번호"
NAMED, OTHER, ETC = "scooter-catalog", "bike-manual", "etc"
MODELS = ["Corvo 900", "Corvo 750", "Dune 600", "Dune 450", "Ember 300", "Ember 250", "Fjord 1000", "Fjord 800"]


def _rows(named: int) -> dict[str, dict[str, str]]:
    """팩마다 노드 id와 글. 질문의 이름은 ``named``개의 글에만 있고 나머지 낱말은 다른 팩의 글에 있다."""
    return {
        NAMED: {f"spec{i}": f"Alba AB125 ({2001 + i}) 제원: 배기량 125cc, 앞 브레이크 디스크, 무게 {100 + i}kg" for i in range(named)},
        OTHER: {f"pad{i}": f"{model} 설명서: 브레이크 패드 부품 번호 표 {i}" for i, model in enumerate(MODELS)},
        ETC: {f"etc{i}": f"고양이 사료 {i}번 봉투를 햇볕에 말린다" for i in range(60)},
    }


def _embedder(dim: int) -> Any:
    def cosine(text: str) -> float:
        return 1.0 if text.endswith("패드 부품 번호") else 0.6 if "패드" in text else 0.4 if "제원" in text else 0.1

    return lambda texts: [[c := cosine(text), math.sqrt(1 - c * c), *[0.0] * (dim - 2)] for text in texts]


@pytest.fixture(params=["nodes", "sources", "single", "pg"])
def layout(request):
    """``nodes``와 ``sources``는 파일을 나눈 배치, ``single``은 한 파일, ``pg``는 PostgreSQL이다."""
    return request.param


@pytest.fixture
def fill(layout, tmp_path, monkeypatch):
    """자료를 넣은 검색을 만든다."""
    if layout == "pg" and not PG_URL:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    closing: list[Any] = []

    def _fill(rows: dict[str, dict[str, str]]) -> HybridQuery:
        if layout in ("nodes", "sources"):
            vec = build_vector_store("sqlite-vec", tmp_path, 2, ef=_embedder(2))
            hq = HybridQuery(vec, MagicMock(available=False), doc_store=LocalSQLDocStore(str(tmp_path / "doc.db")))
            closing.extend([lambda: hq.stop_bm25_worker(timeout=10), hq._doc_store.close, vec.close])
            for pack, texts in rows.items():
                _add(hq, *((texts,) if layout == "nodes" else ({}, texts)), pack=pack)
            return hq
        from opencrab.pack.ownership import create_pack

        if layout == "pg":
            from tests._version_search_pg_env import PgSearchEnv

            env: Any = PgSearchEnv(tmp_path / "s", monkeypatch, install=False)
            env.vec._ef = _embedder(3)
        else:
            env = SearchEnv(tmp_path / "s", monkeypatch, install=False)
            env.vec._ef = _embedder(4)
        closing.append(env.close)
        for pack, texts in rows.items():
            create_pack(env.sql, env.user_id, pack)
            for key, text in texts.items():
                env.seed_source(f"src:{key}", text, pack=pack, node_id=key)
        return env.hybrid

    yield _fill
    for close in closing:
        close()


def _ask(hq: HybridQuery, question: str = QUESTION, **kw: Any) -> Any:
    return hq.query(question, **{"pack_ids": [NAMED, OTHER, ETC], "limit": 10, "prefer_pack": True, **kw})


def _ids(outcome: Any) -> list[str]:
    return [r.node_id for r in outcome.results]


def _without_the_rule(monkeypatch: Any, ask: Any) -> Any:
    with monkeypatch.context() as patch:
        patch.setattr(query_module, "name_finder", lambda question: None)
        return ask()


# ───────────────────── 실제 저장소의 답 ─────────────────────


@pytest.mark.parametrize("named", [3, 14])
@pytest.mark.parametrize("rerank", [True, False])
def test_the_pack_with_the_name_of_the_question_is_preferred(fill, layout, named, rerank):
    """이름이 드물어 앞에 온 때와, 흔해서 뒤쪽 자리에만 있는 때다. 나머지 자리는 다른 차의 부품 글이 채운다."""
    got = _ask(fill(_rows(named)), use_rerank=rerank)
    assert [p["pack_id"] for p in got.selected_packs] == [NAMED], _ids(got)
    places = [n for n, node in enumerate(_ids(got), 1) if node.startswith("spec")]
    if named == 14:
        assert len(places) >= 4, _ids(got)
    elif rerank and layout != "pg":  # 드문 이름의 글을 앞에 두는 규칙(#1322)이 있는 순위다.
        assert places[2] <= 5, _ids(got)
    else:  # 그 규칙이 없으면 둘째 순위의 1, 2, 3위가 2, 4, 6째 자리에 온다.
        assert places == [2, 4, 6], _ids(got)
    assert any(node.startswith("pad") for node in _ids(got)), "다른 팩의 결과는 그대로 남는다"


@pytest.mark.parametrize("question", ["브레이크 패드 부품 번호", "ZQ77 브레이크 패드 부품 번호", "AB1250 브레이크 패드 부품 번호"])
def test_a_question_without_a_found_name_has_the_same_answer(fill, monkeypatch, question):
    hq = fill(_rows(3))
    got, before = _ask(hq, question), _without_the_rule(monkeypatch, lambda: _ask(hq, question))
    assert got == before and got.selected_packs[0]["pack_id"] == OTHER


@pytest.mark.parametrize("written", ["신형AB-125", "AB-125모델", "AB-125"])
def test_a_text_with_the_code_as_asked_votes(fill, written):
    """바른 팩의 글 여섯과 다른 팩의 글 하나가 질문과 같은 꼴을 적었다. 여섯을 놓치면 하나가 팩을 고른다."""
    rows = {NAMED: {f"spec{i}": f"{written} 브레이크 패드 부품 번호 표 {i}" for i in range(6)},
            "flea-market": {"ask0": "중고 AB-125 패드 나눔합니다", **{f"ask{i}": f"중고 의자 나눔합니다 {i}" for i in range(1, 6)}},
            ETC: _rows(0)[ETC]}
    got = _ask(fill(rows), "AB-125 브레이크 패드 부품 번호", pack_ids=[*rows])
    assert [p["pack_id"] for p in got.selected_packs] == [NAMED], _ids(got)


def test_the_name_of_a_pack_does_not_vote(fill):
    rows = {OTHER: _rows(0)[OTHER], ETC: _rows(0)[ETC], "ab125-notes": {f"memo{i}": f"창고 브레이크 점검 일지 {i}" for i in range(6)}}
    got = _ask(fill(rows), pack_ids=[*rows])
    assert [p["pack_id"] for p in got.selected_packs] == [OTHER], _ids(got)


# ───────────────────── 표를 세는 규칙 ─────────────────────


def _item(pack: str, text: str | None = "다른 글", node_id: str | None = "x", folded: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
    return {"node_id": node_id, "text": text, "metadata": {"pack_id": pack}, **({"_folded_members": [*folded]} if folded else {})}


def _counted(question: str, **last: Any) -> bool:
    """앞의 아홉은 이름이 없는 팩 z의 것이고 열째만 팩 a의 것이다. 열째에서 이름을 찾으면 a를 고른다."""
    chosen = _vote([*[_item("z", node_id=f"z{i}") for i in range(9)], _item("a", **last)], question)
    assert chosen is not None and (chosen["score"] == 1.0) is (chosen["pack_id"] == "a")
    return chosen["pack_id"] == "a"


@pytest.mark.parametrize(("question", "text", "found"), [
    ("AB125 패드", "AB125는 가볍다", True), ("AB125 패드", "신형ab125의 표", True), ("AB125는?", "(AB125)", True),
    ("AB125 패드", "AB1250은 무겁다", False), ("AB125 패드", "XAB125", False), ("AB125 패드", "AB125_old", False),
    ("AB125 패드", "", False),
    # 코드의 다른 꼴(#1332).
    ("AB125 패드", "AB-125는 가볍다", True), ("AB125 패드", "ab 125 제원", True), ("AB-125 패드", "AB125 제원", True),
    ("AB 125 패드", "AB-125 제원", True), ("ab_125 패드", "AB-125 제원", True), ("AB-125 패드", "AB-126 제원", False),
    ("AB125 패드", "신형AB-125", False), ("AB125 패드", "ab 125개", False), ("AB125 패드", "AB-125호", False),
    ("AB-125 패드", "AB125호", False), ("AB-125 패드", "신형AB125", False), ("AB-12-34 패드", "AB1234", False),
    # 질문에 적힌 꼴이면 앞뒤에 한글이 붙어도 센다. 빈칸은 어느 말과 수든 이으므로 뺀다.
    ("AB-125 패드", "신형AB-125", True), ("AB-125 패드", "AB-125모델", True), ("AB-12-34 패드", "신형ab-12-34", True),
    ("AB-125 패드", "XAB-125", False), ("AB 125 패드", "AB 125개", False), ("AB 125 패드", "다른 글", False),
    # 글에 코드의 뒤쪽만 있을 수 있다.
    ("QX-G991N 전지", "G991N 전지", True),
    # 숫자가 없는 이름.
    ("lantern_sync 오류", "lantern_sync가 멈춤", True), ("lantern_sync 오류", "lantern sync", False),
    ("lanternSync 오류", "LanternSync()", True), ("lanternSync 오류", "lanternSyncer", False),
    # 확실한 이름이 아닌 것은 찾지 않는다.
    ("Lantern 오류", "Lantern", False), ("220V 배선", "220V", False), ("ABS 2007 배선", "ABS 2007", False), ("AB125 ABS 2007 배선", "ABS 2007", False), ("", "AB125", False),
    ("AB-125(AB 125) 패드", "AB125", False),  # 두 꼴로 적은 코드는 이름으로 읽지 않는다(#1332).
    # 이름이 둘이면 하나만 있어도 된다.
    ("AB125 M8x40 볼트", "M8x40 토크", True), ("AB125 CD-250 볼트", "CD250 토크", True),
    # 팩 id와 주인의 id는 낱말 색인의 글에 있어도 노드의 글이 아니다.
    ("AB125 패드", "점검 일지 pack id ab125-notes owner id usr-ab125", False), ("AB125 패드", "pack id notes owner id usr AB125", True),
    ("AB125 패드", None, False),
])
def test_the_name_in_a_text(question, text, found):
    assert _counted(question, text=text) is found


@pytest.mark.parametrize(("question", "node_id", "found"), [
    ("AB125 패드", "scooter_ab125_2010", True), ("AB125 패드", "scooter:AB-125:2010", True), ("AB-125 패드", "scooter_ab_125", True),
    ("AB125 패드", "scooter_ab1250", False), ("AB125 패드", "scooter_125", False),
    ("lantern_sync 오류", "src_lantern_sync_v2", True), ("lantern_sync 오류", "src_lantern_syncer", False),
    ("lanternSync 오류", "src_LanternSync", True), ("AB-125 패드", "scooter_AB125", True), ("AB-125 패드", "scooter-ab-125", True),
    ("A100 전지", "a_100", True), ("A100 전지", "doc_a_100_2", True), ("AB 125 패드", "scooter_ab_125", True), ("AB125 패드", None, False),
])
def test_the_name_in_a_node_id(question, node_id, found):
    assert _counted(question, node_id=node_id) is found


def test_the_places_with_a_name_keep_the_weight_of_their_rank():
    """1위에는 이름이 없다. 이름이 든 2, 5, 6위만 제 순위의 무게로 센다."""
    items = [_item("z"), _item("a", "AB125"), _item("z"), _item("z"), _item("b", "AB125"), _item("b", "AB125")]
    a, b = 1 / 62, 1 / 65 + 1 / 66
    assert _vote(items, QUESTION) == {"pack_id": "b", "score": round(b / (a + b), 4)}
    assert _vote(items[:5], QUESTION) == {"pack_id": "a", "score": round(a / (a + 1 / 65), 4)}


@pytest.mark.parametrize("where", ["home", "member", "version"])
def test_a_folded_place_votes_for_each_of_its_packs(where):
    """접힌 글 하나에만 이름이 있어도 그 자리를 세고, 합이 같으면 먼저 나온 팩이다."""
    text = {key: "AB125" if key == where else "다른 글" for key in ("home", "member", "version")}
    place = _item("b", text["home"], folded=(_item("a", text["member"]),)) | {"_folded_versions": [_item("a", text["version"])]}
    assert _vote([_item("z"), _item("z"), place], QUESTION) == {"pack_id": "b", "score": 0.5}


def test_only_the_first_ten_places_count():
    items = [_item("z")] * 10 + [_item("a", "AB125")]
    assert _vote(items, QUESTION) == _vote(items) == {"pack_id": "z", "score": 1.0}


def test_a_name_in_every_place_changes_nothing():
    items = [_item(pack, "AB125") for pack in "abbab"]
    assert _vote(items, QUESTION) == _vote(items)


def test_a_name_in_a_place_without_a_pack_chooses_no_pack():
    """팩이 없는 결과는 읽기 범위 밖이라 실제 순위에는 없다."""
    assert _vote([{"node_id": "x", "text": "AB125"}], QUESTION) is None


@pytest.mark.parametrize("word", ["1st", "2nd", "3rd", "4th", "11th", "112th", "121st", "125cc", "64bit", "32bit", "90dB", "5ms"])
def test_an_ordinal_or_a_measure_is_no_name(word):
    """차례와 단위가 붙은 수는 혼자서도, 앞 낱말과 함께도 이름이 아니다(#1433)."""
    from opencrab.ontology.code_spell import codes, spaced_codes
    from opencrab.ontology.text_cues import is_measure, sure_names

    for token in (word, word.upper()):
        text = f"KT {token}"
        assert is_measure(token) and not sure_names(token)
        assert not sure_names(text) and not codes(text) and not spaced_codes(text)


@pytest.mark.parametrize("name", ["7Zip", "2FA", "AB125", "LM358N", "KT125cc", "KZ1000ST", "KZ 1000ST", "KZ 11ST"])
def test_a_name_with_a_number_stays_a_name(name):
    """수로 시작하는 이름과 붙여 쓴 품번은 이름이고, 붙여 쓴 품번은 띄어 쓴 글에서도 찾는다(#1433)."""
    from opencrab.ontology.text_cues import name_finder

    find = name_finder(name)
    assert find and find(f"새 {name}은", "")
    word, number = name[:2], name[2:].strip()
    assert name[0].isdigit() or find(f"{word} {number} 자료", "") and find(f"{word}{number} 자료", "")


def test_an_ordinal_does_not_raise_a_result_or_choose_a_pack(fill):
    """차례만 맞은 설명서는 이름의 자리(#1218, #1322)를 받거나 팩을 고르지 않는다(#1433)."""
    question, manual = "What is the 2nd law", "2nd edition of handbook 패드 부품 번호"  # 벡터 검색에서는 멀다
    hq = fill({NAMED: {"manual": manual}, OTHER: {f"law{i}": f"What is the law {i}" for i in range(12)}})
    nodes = hq._bm25_search_with_warnings(question, pack_ids=[NAMED, OTHER], spaces=None, limit=20)[0]
    sources = hq._fts_search(question, None, 20, pack_ids=[NAMED, OTHER])
    found = [h for h in (*nodes, *sources) if h["node_id"] == "manual"]
    assert found and not any(mark in h for h in found for mark in (RARE_NAME, SURE_NAMES))
    assert not _counted(question, text=manual)
    outcome = _ask(hq, question, limit=2)
    assert "manual" not in _ids(outcome) and outcome.selected_packs[0]["pack_id"] == OTHER


def test_a_measure_can_be_rare_and_is_no_sure_name(fill, layout):
    """단위가 붙은 수는 확실한 이름이 아니어도 드문 이름의 표시(#1218)를 받는다(#1433)."""
    if layout == "pg":
        pytest.skip("PostgreSQL gives no marks")
    hq = fill({NAMED: {"engine": "125cc engine"}, OTHER: {"law": "the law"}})
    nodes = hq._bm25_search_with_warnings("125cc", pack_ids=[NAMED, OTHER], spaces=None, limit=5)[0]
    sources = hq._fts_search("125cc", None, 5, pack_ids=[NAMED, OTHER])
    assert nodes or sources
    for hits in (nodes, sources):
        assert [(h["node_id"], RARE_NAME in h, SURE_NAMES in h) for h in hits] in ([], [("engine", True, False)])


@pytest.mark.parametrize("limit", [1, 10])
def test_numbers_with_a_separator_do_not_find_the_joined_code(fill, limit):
    """숫자 사이의 구분자는 이름의 일부다. "KT-44-17"은 "KT4417"만 적은 글을 찾지 않는다(#1437)."""
    hq = fill({NAMED: {"split": "KT-44-17 참고", "joined": "KT4417 자료"}, OTHER: {"far": "KT4417"}})
    nodes = hq._bm25_search_with_warnings("KT-44-17", pack_ids=[NAMED, OTHER], spaces=None, limit=limit)[0]
    sources = hq._fts_search("KT-44-17", None, limit, pack_ids=[NAMED, OTHER])
    assert {h["node_id"] for hits in (nodes, sources) for h in (*hits, *getattr(hits, "more", ()))} == {"split"}
