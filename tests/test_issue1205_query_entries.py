"""#1205: MCP, REST, CLI는 앞세운 팩을 같은 방법으로 쓰고, 팩을 거르지 않았다고 알린다.

저장소와 입구는 진짜이고 자료는 지어낸 것이다.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest

from tests._version_env import OTHER, PACK
from tests._version_search_env import SearchEnv

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                                reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

ASKED = "신고 기한"


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = SearchEnv(tmp_path / "s", monkeypatch, install=False)
    # 첫 결과는 PACK의 것이고, 앞의 열 가운데 많은 것은 OTHER의 것이다.
    for n in range(3):
        e.seed_source(f"src:p{n}", f"신고 기한 {n}", node_id=f"x{n}")
    for n in range(12):
        e.seed_source(f"src:o{n}", f"신고 기한과 다른 여러 가지 이야기가 길게 이어지는 글 {n}", pack=OTHER, node_id=f"o{n}")
    yield e
    e.close()


def _mcp(e: SearchEnv, question: str = ASKED, **kw: Any) -> dict[str, Any]:
    return e.query(question, **{"pack_ids": None, "auto_pack": True, **kw})


def _rest(e: SearchEnv, question: str = ASKED, **kw: Any) -> dict[str, Any]:
    return e.rest(question, **{"pack_ids": None, "auto_pack": True, **kw})


def _cli(e: SearchEnv, question: str = ASKED, *args: str) -> dict[str, Any]:
    got = e.cli(question, "--auto-pack", *args, pack=None)
    assert got.exit_code == 0, got.output
    assert f"info: auto-pack prefers '{OTHER}'" in got.stderr
    return json.loads(got.stdout)


def _ids(response: dict[str, Any]) -> list[str]:
    return [r["node_id"] for r in response["results"]]


def test_the_three_entries_give_the_same_results_and_the_same_choice(env):
    responses = [_mcp(env, limit=8), _rest(env, limit=8), _cli(env, ASKED, "--limit", "8")]
    assert _ids(responses[0]) == _ids(responses[1]) == _ids(responses[2])
    for response in responses:
        assert [p["pack_id"] for p in response["selected_packs"]] == [OTHER]
        got = response["pack_filter"]
        assert got["pack_ids"] is None and got["scope"] == "all_readable" and got["preferred_pack"] == OTHER
        assert got["pack_count"] >= 2 and got["auto_pack"] is True


def test_the_first_place_stays_and_the_preferred_pack_takes_the_next(env):
    plain, preferred = _ids(_mcp(env, auto_pack=False, limit=8)), _ids(_mcp(env, limit=8))
    own = _ids(_mcp(env, auto_pack=False, pack_ids=[OTHER], limit=8))
    assert plain[0][0] == "x" and {node_id[0] for node_id in own} == {"o"}
    assert preferred[:2] == [plain[0], own[0]]
    assert {*plain[:4], *own[:4]} <= set(preferred)


def test_a_call_that_names_no_pack_and_no_choice_prefers_a_pack(env):
    got = [env.query(ASKED, pack_ids=None, limit=8), env.rest(ASKED, pack_ids=None, limit=8),
           json.loads(env.cli(ASKED, "--limit", "8", pack=None).stdout)]
    assert [_ids(g) for g in got] == [_ids(_mcp(env, limit=8))] * 3
    assert [g["pack_filter"]["preferred_pack"] for g in got] == [OTHER] * 3


def test_one_constant_is_the_default_of_the_three_entries(env, monkeypatch):
    from opencrab.services import pack_selection

    for default in (True, False):
        monkeypatch.setattr(pack_selection, "AUTO_PACK_DEFAULT", default)
        plain = env.cli(ASKED, pack=None)
        got = [env.query(ASKED, pack_ids=None), env.rest(ASKED, pack_ids=None), json.loads(plain.stdout)]
        assert [bool(g["selected_packs"]) for g in got] == [g["pack_filter"]["auto_pack"] for g in got] == [default] * 3
        # 팩을 준 질의에서는 꺼진다. 호출자가 켜 달라고 하지 않았으므로 경고도 없다.
        named = env.query(ASKED, pack_ids=[PACK])["pack_filter"]
        assert named == {"pack_ids": [PACK], "auto_pack": False, "include_unpackaged": False}
    monkeypatch.setattr(pack_selection, "AUTO_PACK_DEFAULT", True)
    off = [env.query(ASKED, pack_ids=None, auto_pack=False), env.rest(ASKED, pack_ids=None, auto_pack=False),
           json.loads(env.cli(ASKED, "--no-auto-pack", pack=None).stdout)]
    assert [g["selected_packs"] for g in off] == [[]] * 3


def test_the_question_is_embedded_once(env, monkeypatch):
    asked: list[str] = []
    real = env.vec._ef

    def count(texts: list[str]) -> Any:
        asked.extend(texts)
        return real(texts)

    monkeypatch.setattr(env.vec, "_ef", count)
    _mcp(env)
    assert asked == [ASKED]


def test_a_failed_embedding_is_not_asked_again_for_the_second_search(env, monkeypatch):
    asked: list[str] = []

    def fail(texts: list[str]) -> Any:
        asked.extend(texts)
        raise RuntimeError("멈춤")

    monkeypatch.setattr(env.vec, "_ef", fail)
    plain = _mcp(env, auto_pack=False)
    once = len(asked)
    preferred = _mcp(env)
    assert len(asked) == 2 * once and preferred["selected_packs"] and plain["warnings"] == preferred["warnings"]


def test_the_windows_of_one_ranking_do_not_overlap(env):
    """REST의 ``limit``은 순위의 깊이이고 ``offset``은 그 안의 자리다."""
    whole = _ids(_rest(env, limit=8))
    assert _ids(_rest(env, limit=8, offset=3)) == whole[3:]


def test_the_preferred_pack_is_in_the_read_scope(env):
    """읽을 수 없는 팩의 글이 더 많이 맞아도 고르지 않고, 있다는 것도 알리지 않는다."""
    from opencrab.auth import Principal, create_user
    from opencrab.pack.ownership import set_visibility

    set_visibility(env.sql, env.principal, PACK, "public-read")
    reader = Principal(user_id=create_user(env.sql, "reader"), is_local=False, disabled=False)
    got = _mcp(env, principal=reader, limit=12)
    assert got["pack_filter"]["preferred_pack"] == PACK
    assert _ids(got) and {node_id[0] for node_id in _ids(got)} == {"x"}
    assert OTHER not in json.dumps(got, ensure_ascii=False)


def test_the_results_with_the_name_of_the_question_choose_the_pack(env):
    """#1424: 앞의 열 가운데 많은 것은 OTHER의 것이지만 질문의 이름은 PACK의 글에만 있다."""
    env.seed_source("src:named", "Alba AB125 제원", node_id="named")
    question = f"AB125 {ASKED}"
    responses = [_mcp(env, question, limit=8), _rest(env, question, limit=8)]
    cli = env.cli(question, "--auto-pack", "--limit", "8", pack=None)
    responses.append(json.loads(cli.stdout))
    assert _ids(responses[0]) == _ids(responses[1]) == _ids(responses[2])
    for response in responses:
        assert response["selected_packs"] == [{"pack_id": PACK, "score": 1.0}]
        assert response["pack_filter"]["preferred_pack"] == PACK
    assert f"info: auto-pack prefers '{PACK}' (share of the votes=1.00)" in cli.stderr


def test_a_name_in_a_pack_that_the_caller_cannot_read_changes_nothing(env):
    from opencrab.auth import Principal, create_user
    from opencrab.pack.ownership import set_visibility

    set_visibility(env.sql, env.principal, PACK, "public-read")
    reader = Principal(user_id=create_user(env.sql, "reader"), is_local=False, disabled=False)
    question = f"AB125 {ASKED}"
    before = _mcp(env, question, principal=reader, limit=8)
    env.seed_source("src:hidden", "Alba AB125 제원", pack=OTHER, node_id="hidden")
    got = _mcp(env, question, principal=reader, limit=8)
    assert got["selected_packs"] == before["selected_packs"] and _ids(got) == _ids(before)
    assert got["pack_filter"]["preferred_pack"] == PACK and OTHER not in json.dumps(got, ensure_ascii=False)
