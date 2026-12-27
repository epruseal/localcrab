"""#1152: 같은 세션의 판들은 검색 결과 한 칸만 쓰고, 제목만 바꾼 재전송은 본문을 다시 저장하지 않는다.

저장은 ``pack_ingest``로, 읽기는 ``ontology_query``로 한다. 저장소는 실제 단일 파일이다.
"""

from __future__ import annotations

import json

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.query import _fold_identical_bodies, _reserve_leg_tops
from opencrab.pack.fork_remap import derive_text_id, remap_id, text_id_source
from opencrab.services import result_caps
from tests._version_env import OTHER, PACK
from tests.test_query_text_1068 import LEGS, _call, _edge, _fork, _node
from tests.test_query_text_1068 import env as env  # noqa: F401 -- fixture

TURNS = [f"zz-near turn {i} of the session\n" for i in range(5)]
LOG = {"space": "evidence", "node_type": "LogEntry", "node_id": "s1", "properties": {"title": "zz-near session"}}


def _ingest(env, text, source_id="s1", title=None, pack=PACK, **kw):  # noqa: F811
    return _call(env, "pack_ingest", who=env.principal, pack_id=pack, text=text, source_id=source_id,
                 title=title, **kw)


def _session(env, source_id="s1", turns=4, pack=PACK) -> list[str]:  # noqa: F811
    """이어진 세션을 턴마다 다시 저장한다. 판의 id를 저장한 순서로 준다."""
    made = [_ingest(env, "".join(TURNS[:n]), source_id, pack=pack) for n in range(1, turns + 1)]
    assert all(out["status"] == "ok" and out["added_nodes"] == 1 for out in made), made
    return [out["evidence_node"] for out in made]


def _others(env, count=6) -> list[str]:  # noqa: F811
    ids = [f"other-{i}" for i in range(count)]
    for i, key in enumerate(ids):
        _node(env, key, {"text": f"zz-near unrelated note {i}"}, "evidence", "TextUnit")
    return ids


def _query(env, **args):  # noqa: F811
    out = env.query("zz-near turn", **args)
    assert "error" not in out, out
    return out["results"]


def _folded(result) -> dict:
    return result["metadata"].get("folded_duplicates", {"count": 0, "members": []})


def _cells(results, ids) -> list[dict]:
    return [r for r in results if r["node_id"] in ids]


# ---- 읽기 ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("legs", LEGS)
@pytest.mark.parametrize("log", [False, True])
def test_the_versions_of_a_session_take_one_place(env, legs, log):  # noqa: F811
    if legs == "bm25":
        env.monkeypatch.setattr(env.vec, "query", lambda **_kw: [])
    if log:  # Codex 세션은 <id>에 LogEntry를 둔다.
        assert _call(env, "pack_ingest", who=env.principal, pack_id=PACK, nodes=[LOG])["status"] == "ok"
    ids = _session(env)
    assert ids[0] == ("s1#text" if log else "s1") and len(set(ids)) == 4
    ids += ["s1"] * log
    others = _others(env)
    results = _query(env, limit=5, **LEGS[legs])
    [cell] = _cells(results, ids)
    folded = _folded(cell)
    assert {v["node_id"] for v in folded["versions"]} == set(ids) - {cell["node_id"]}
    assert folded["count"] == len(ids) - 1 and folded["members"] == []
    assert all(set(v) == {"node_id", "score"} and v["score"] <= cell["score"] for v in folded["versions"])
    assert len(results) == 5 and len(_cells(results, others)) >= 3
    for key in ids:  # 접힌 판도 id로 읽는다.
        assert _call(env, "ontology_get_node", who=env.principal, node_id=key)["found"]


def test_rest_and_cli_give_the_same_fold(env):  # noqa: F811
    ids = _session(env)
    want = _folded(_cells(_query(env), ids)[0])["versions"]
    rest = env.rest("zz-near turn")["results"]
    cli = json.loads(env.cli("zz-near turn").output)["results"]
    for results in (rest, cli):
        [cell] = _cells(results, ids)
        assert _folded(cell)["versions"] == want


def test_other_sessions_packs_and_look_alikes_keep_their_places(env):  # noqa: F811
    first = _session(env, "s1", 2)
    second = [_ingest(env, f"zz-near turn {n} of another session", "s2")["evidence_node"] for n in range(2)]
    _node(env, "s3", {"text": "zz-near turn in this pack"}, "evidence", "TextUnit")
    _node(env, "s3#text", {"text": "zz-near turn in another pack", "source_id": "s3"}, "evidence", "TextUnit",
          pack=OTHER)
    alike = {
        "doc": {}, "doc#text": {}, "doc#text-0123456789abcdef": {"source_id": "elsewhere"},
        "doc#text-notes": {"source_id": "doc"}, "doc#textual": {"source_id": "doc"},
    }
    for i, (key, props) in enumerate(alike.items()):
        _node(env, key, {"text": f"zz-near turn look alike {i}", **props}, "evidence", "TextUnit")
    results = _query(env, limit=20, pack_ids=[PACK, OTHER])
    shown = {r["node_id"] for r in results}
    assert len(_cells(results, first)) == len(_cells(results, second)) == 1
    assert {"s3", "s3#text", *alike} <= shown
    assert sorted(_folded(r)["count"] for r in results if _folded(r)["count"]) == [1, 1]


@pytest.mark.parametrize("space, root_type, derived_type", [
    ("concept", "Concept", "Concept"), ("evidence", "TextUnit", "Evidence"), ("evidence", "Evidence", "TextUnit"),
])
def test_only_a_text_of_a_session_folds(env, space, root_type, derived_type):  # noqa: F811
    """id와 ``source_id``가 맞아도 저장할 때의 유형이 아니면 접지 않는다."""
    for key, kind, more in (("s1", root_type, {}), ("s1#text", derived_type, {"source_id": "s1"})):
        _node(env, key, {"name": key, "text": f"zz-near turn {key}", **more}, space, kind)
    assert {"s1", "s1#text"} <= {r["node_id"] for r in _query(env, limit=20)}


def test_a_node_of_another_pack_proves_no_version(env):  # noqa: F811
    """이 팩의 원문 행이 다른 팩의 파생 노드를 가리킨다."""
    from tests.test_query_text_1068 import _source

    _node(env, "s1", {"text": "zz-near turn"}, "evidence", "TextUnit")
    _node(env, "s1#text", {"text": "unrelated", "source_id": "s1"}, "evidence", "TextUnit", pack=OTHER)
    _source(env, "row", "zz-near turn in a source row", "s1#text")
    results = _query(env, limit=20, pack_ids=[PACK, OTHER])
    assert len(_cells(results, {"s1"})) == 1 and not any(_folded(r)["count"] for r in results), results


def test_a_source_id_of_the_derived_form_is_one_session(env):  # noqa: F811
    ids = _session(env, "s1#text", 3)
    assert ids[:2] == ["s1#text", "s1#text#text"]
    [cell] = _cells(_query(env, limit=20), ids)
    assert _folded(cell)["count"] == 2


def test_the_versions_fold_without_their_source_in_the_results(env):  # noqa: F811
    env.monkeypatch.setattr(env.vec, "query", lambda **_kw: [])
    _ingest(env, "nothing in common")
    ids = [_ingest(env, "".join(TURNS[:n]))["evidence_node"] for n in (1, 2, 3)]
    results = _query(env, limit=20)
    [cell] = _cells(results, ids)
    assert _folded(cell)["count"] == 2 and "s1" not in {r["node_id"] for r in results}


def test_an_unreadable_node_is_not_folded(env):  # noqa: F811
    ids = _session(env, turns=2)
    env.monkeypatch.setattr(env.graph, "get_node_by_id_scoped", lambda *_a, **_k: None)
    results = _query(env, use_bm25=False, use_fts=False)
    assert len(_cells(results, ids)) == 2


def test_a_forked_session_folds_in_the_fork(env):  # noqa: F811
    _session(env)
    fork = _fork(env, PACK)
    cells = [r for r in _query(env, pack_ids=[PACK, fork], limit=20) if r["node_id"].startswith("s1")]
    assert sorted(r["metadata"]["pack_id"] for r in cells) == sorted([PACK, fork])
    # 첫 자리는 자기 팩의 네 판과, 대표와 글이 같은 다른 팩의 판을 담는다(#1303). 나머지 세 판이 한 자리다.
    first, second = cells
    [copy] = _folded(first)["members"]
    assert copy["metadata"]["pack_id"] == second["metadata"]["pack_id"]
    assert copy["text"].count(" of the session") == first["text"].count(" of the session") > 0
    assert _folded(second)["members"] == []
    for cell, count in ((first, 3), (second, 2)):
        ids = [cell["node_id"], *(v["node_id"] for v in _folded(cell)["versions"])]
        assert len(ids) == count + 1 and {"~" in key for key in ids} == {cell["metadata"]["pack_id"] == fork}


def test_the_next_page_repeats_and_skips_nothing(env, monkeypatch):  # noqa: F811
    _session(env)
    _others(env)
    whole = env.query("zz-near turn", limit=6)
    monkeypatch.setattr(result_caps, "QUERY_RESPONSE_CHAR_BUDGET", result_caps._wire_length(whole) * 2 // 3)
    pages, offset = [], 0
    while offset is not None:
        page = env.query("zz-near turn", limit=6, offset=offset)
        assert page["results"], page
        pages.append([r["node_id"] for r in page["results"]])
        offset = page.get("next_offset")
    assert len(pages) > 1
    assert sum(pages, []) == [r["node_id"] for r in whole["results"]] and len(whole["results"]) == 6


def test_a_version_with_the_same_text_is_a_member(env):  # noqa: F811
    """접은 까닭을 가른다. 같은 본문은 ``members``에 결과로 남는다. 되풀이되는 글만 없다(#1323)."""
    _node(env, "s1", {"text": "zz-near turn"}, "evidence", "TextUnit")
    _node(env, "s1#text", {"text": "zz-near turn and more", "source_id": "s1"}, "evidence", "TextUnit")
    ids = {"s1", "s1#text", "copy"}
    env.seed_source("copy", "zz-near turn body")
    env.seed_source("copy-2", "zz-near turn body")
    results = _query(env, limit=20)
    [session] = _cells(results, ids - {"copy"})
    [copy] = _cells(results, {"copy", "copy-2"})
    assert len(_folded(session)["versions"]) == 1 and _folded(session)["members"] == []
    assert len(_folded(copy)["members"]) == 1 and "versions" not in _folded(copy)
    assert copy["text"] == "zz-near turn body" and "text" not in _folded(copy)["members"][0]


def _item(key, body=None, session=None, **metadata):
    item = {"node_id": key, "metadata": {"pack_id": PACK, **metadata}}
    if body:
        item["_fold_bodies"] = frozenset((body,))
    if session:
        item["_fold_session"] = (PACK, session)
    return item


def _shape(items) -> list[tuple]:
    return [(i["node_id"], [m["node_id"] for m in i.get("_folded_members", [])],
             [m["node_id"] for m in i.get("_folded_versions", [])]) for i in items]


@pytest.mark.parametrize("items, want", [
    # 접힌 판은 대표가 아니다. 그 본문을 가진 다른 노드는 자기 칸을 갖는다.
    ([_item("a", "S", "s"), _item("c", "T", "s"), _item("d", "T")], [("a", [], ["c"]), ("d", [], [])]),
    # 다른 노드에 접힌 판은 세션을 대표하지 않는다. 세션의 다음 판이 칸을 갖는다.
    ([_item("b", "S"), _item("a", "S", "s"), _item("c", "T", "s")], [("b", ["a"], []), ("c", [], [])]),
    # 같은 세션이고 본문도 같으면 같은 본문이다.
    ([_item("a", "S", "s"), _item("c", "S", "s"), _item("e", "T", "s")], [("a", ["c"], ["e"])]),
    # 세션을 먼저 본다. 판은 본문이 같은 다른 노드가 있어도 세션의 칸에 있다.
    ([_item("a", "S", "s"), _item("b", "T"), _item("c", "T", "s")], [("a", [], ["c"]), ("b", [], [])]),
    # 본문을 모르는 결과도 세션으로 접는다.
    ([_item("a", None, "s"), _item("c", None, "s"), _item("x")], [("a", [], ["c"]), ("x", [], [])]),
    # 호출자가 쓴 같은 이름의 값을 덮지 않는다.
    ([_item("a", None, "s", folded_duplicates="mine"), _item("c", None, "s")], [("a", [], []), ("c", [], [])]),
])
def test_the_two_folds_meet(items, want):
    before = [dict(item) for item in items]
    assert _shape(_fold_identical_bodies(items)) == want
    assert items == before


def test_a_leg_top_inside_a_folded_version_keeps_its_group():
    items = _fold_identical_bodies(
        [_item("x"), _item("y"), _item("a", None, "s"), _item("c", None, "s")])
    kept = _reserve_leg_tops(items, ["c"], 2)
    assert [i["node_id"] for i in kept[:2]] == ["x", "a"]


@pytest.mark.parametrize("source", ["s", "s#text", "a/b~0123456789ab", "줄\n바꿈", "s~0123456789ab~ba9876543210"])
@pytest.mark.parametrize("digest", [None, "0123456789abcdef"])
def test_the_id_rule_is_the_inverse_of_the_derived_id(source, digest):
    derived = derive_text_id(source, digest)
    assert text_id_source(derived) == source
    assert text_id_source(remap_id(derived, "aaaaaaaaaaaa")) == remap_id(source, "aaaaaaaaaaaa")


@pytest.mark.parametrize("node_id", ["s", "#text", "s#text-", "s#text-notes", "s#textual", "s#text ", "s~0123456789ab"])
def test_another_id_has_no_text_source(node_id):
    assert text_id_source(node_id) is None


# ---- 쓰기 ----------------------------------------------------------------------------------------------


def _nodes(env) -> dict[str, dict]:  # noqa: F811
    listed = _call(env, "ontology_list_nodes", who=env.principal, pack_id=PACK, limit=100)["nodes"]
    return {node["node_id"]: node["properties"] for node in listed}


@pytest.mark.parametrize("log", [False, True])
def test_a_resend_with_another_title_adds_no_node(env, log):  # noqa: F811
    if log:
        _call(env, "pack_ingest", who=env.principal, pack_id=PACK, nodes=[LOG])
    home = _ingest(env, "zz-near body", title="t1")["evidence_node"]
    long = _ingest(env, "zz-near body and more", title="t1")["evidence_node"]
    before, billed = _nodes(env), len(env.billing.calls)
    for text, key in (("zz-near body", home), ("zz-near body and more", long)):
        for title in ("t2", "t3", None):
            out = _ingest(env, text, title=title)
            assert out["status"] == "ok" and out["evidence_node"] == key, out
            assert out["text_ingested"] is True and out["added_nodes"] == 0, out
            assert len(out["warnings"]) == 1 and key in out["warnings"][0] and "title" in out["warnings"][0], out
    assert _nodes(env) == before and before[home]["title"] == before[long]["title"] == "t1"
    assert len(env.billing.calls) == billed
    third = _ingest(env, "zz-near body, more and more", title="t2")  # 다른 본문은 전처럼 새 벌이다.
    assert third["added_nodes"] == 1 and "warnings" not in third and third["evidence_node"] not in before


def test_stored_copies_stay_and_the_one_with_the_same_title_answers(env):  # noqa: F811
    _node(env, "s1", {"text": "zz-near body", "title": "t1"}, "evidence", "TextUnit")
    _node(env, "s1#text", {"text": "zz-near body", "title": "t2", "source_id": "s1"}, "evidence", "TextUnit")
    before = set(_nodes(env))
    assert _ingest(env, "zz-near body", title="t3")["evidence_node"] == "s1"
    same = _ingest(env, "zz-near body", title="t2")  # 두 노드에는 요청의 출처가 없다.
    assert same["evidence_node"] == "s1#text" and same["added_nodes"] == 0, same
    assert len(same["warnings"]) == 1 and "title and source did not change" in same["warnings"][0], same
    assert set(_nodes(env)) >= before and not [key for key in _nodes(env) if key.startswith("s1#text-")]


@pytest.mark.parametrize("key", ["s1", "s1#text"])
def test_a_stored_text_with_more_properties_is_the_same_text(env, key):  # noqa: F811
    """팩 파일로 적재한 노드에는 요청에 없는 속성이 있다."""
    if key != "s1":
        _node(env, "s1", {"text": "zz-near first"}, "evidence", "TextUnit")
    _node(env, key, {"text": "zz-near body", "title": "t1", "source": "pack_ingest", "label": "x",
                      **({"source_id": "s1"} if key != "s1" else {})},
          "evidence", "TextUnit")
    before = _nodes(env)
    out = _ingest(env, "zz-near body", title="t1")
    assert (out["status"], out["evidence_node"], out["text_ingested"]) == ("ok", key, True), out
    assert "warnings" not in out and {k: v for k, v in _nodes(env).items() if k in before} == before
    assert not [k for k in _nodes(env) if k.startswith("s1#text-")]


def test_a_node_of_another_source_is_not_the_stored_text(env):  # noqa: F811
    _node(env, "s1", {"text": "zz-near first"}, "evidence", "TextUnit")
    _node(env, "s1#text", {"text": "zz-near body"}, "evidence", "TextUnit")  # source_id가 없다.
    out = _ingest(env, "zz-near body", title="t1")
    assert out["evidence_node"].startswith("s1#text-") and out["added_nodes"] == 1, out


def test_a_node_that_cannot_be_written_again_is_named(env):  # noqa: F811
    """읽은 속성이 그래프의 것과 다르면(예: 앞 소유자의 id) 다시 쓰지 못했다고 알린다."""
    _ingest(env, "zz-near body", title="t1")
    real = env.graph.get_nodes_by_id
    env.monkeypatch.setattr(env.graph, "get_nodes_by_id", lambda key: [{**row, "note": "x"} for row in real(key)])
    out = _ingest(env, "zz-near body", title="t2")
    assert (out["status"], out["evidence_node"], out["added_nodes"]) == ("ok", "s1", 0), out
    assert len(out["warnings"]) == 2 and "other stores were not checked" in out["warnings"][0], out


def test_an_unreadable_text_makes_no_copy(env):  # noqa: F811
    """읽지 못한 노드는 다른 본문이 아니다. 다시 보내면 되는 실패로 답한다."""
    _ingest(env, "zz-near first", title="t1")
    _ingest(env, "zz-near body", title="t1")
    before, billed, real = _nodes(env), len(env.billing.calls), env.graph.get_nodes_by_id

    def read(key):
        if key == "s1#text":
            raise RuntimeError("busy")
        return real(key)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(env.graph, "get_nodes_by_id", read)
        out = _ingest(env, "zz-near body", title="t2")
    assert (out["status"], out["retryable"], out["text_ingested"], out["added_nodes"]) == ("partial", True, False, 0), out
    assert _nodes(env) == before and len(env.billing.calls) == billed
    assert _ingest(env, "zz-near body", title="t2")["evidence_node"] == "s1#text"


def test_a_source_that_cannot_be_read_again_makes_no_copy(env):  # noqa: F811
    """원본의 유형은 읽었고 본문을 읽다 실패했다. 첫 파생 id가 비어 있어도 쓰지 않는다."""
    from opencrab.mcp.tools import pack

    _ingest(env, "zz-near body", title="t1")
    before, fail = _nodes(env), []
    real, derivable = env.graph.get_nodes_by_id, pack._derivable_source

    def read(key):
        if fail:
            fail.clear()
            raise RuntimeError("busy")
        return real(key)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(env.graph, "get_nodes_by_id", read)
        patch.setattr(pack, "_derivable_source", lambda *args: [derivable(*args), fail.append(1)][0])
        out = _ingest(env, "zz-near body", title="t2")
    assert (out["status"], out["retryable"], out["added_nodes"]) == ("partial", True, 0), out
    assert _nodes(env) == before


@pytest.mark.parametrize("title, more", [("t1", {}), ("t2", {}), ("t1", {"label": "x"})])
def test_a_resend_completes_a_lost_vector(env, title, more):  # noqa: F811
    from opencrab.stores.sql_store import shared_write_unit

    _ingest(env, "zz-near first", title="t1")
    if more:
        _node(env, "s1#text", {"text": "zz-near body", "title": "t1", "source": "pack_ingest",
                                "source_id": "s1", **more}, "evidence", "TextUnit")
    else:
        assert _ingest(env, "zz-near body", title="t1")["evidence_node"] == "s1#text"
    with shared_write_unit(env.sql), principal_scope(env.principal):
        env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
        env.shared._uow.requested_pack = PACK
        env.vec.delete(["s1#text"], PACK)
    assert env.vec.get_by_id("s1#text") is None
    out = _ingest(env, "zz-near body", title=title)
    assert out["evidence_node"] == "s1#text" and ("warnings" in out) is (title == "t2"), out
    assert env.vec.get_by_id("s1#text") is not None


# ---- degree (#1155) ------------------------------------------------------------------------------------


def test_a_zero_degree_is_not_in_a_read_response(env):  # noqa: F811
    _node(env, "n-old", {"text": "zz-near turn old", "degree": 0}, "evidence", "TextUnit")
    _node(env, "n-none", {"text": "zz-near turn none"}, "evidence", "TextUnit")
    _node(env, "n-given", {"text": "zz-near turn given", "degree": 3}, "evidence", "TextUnit")
    _node(env, "c", {"name": "concept", "degree": 0}, "concept", "Concept")
    _edge(env, "evidence", "n-old", "mentions", "concept", "c")
    want = {"n-old": None, "n-none": None, "n-given": 3}
    listed = _nodes(env)
    assert {key: listed[key].get("degree") for key in want} == want
    for key, degree in want.items():
        got = _call(env, "ontology_get_node", who=env.principal, node_id=key)["properties"]
        assert got.get("degree") == degree and ("degree" in got) is (degree is not None)
    # 그래프로 닿은 결과의 metadata가 노드의 속성이다.
    env.monkeypatch.setattr(env.vec, "query", lambda real=env.vec.query, **kw: [
        hit for hit in real(**kw) if hit["id"] == "n-old"])
    [near] = _cells(_query(env, use_bm25=False), {"c"})
    assert "degree" not in near["metadata"]
    around = _call(env, "ontology_impact", who=env.principal, node_id="n-old")
    assert "degree" not in json.dumps(around)


def test_the_rest_node_list_has_no_zero_degree(env):  # noqa: F811
    import apps.api.main as api

    for key, degree in (("a", 0), ("b", 3)):
        _node(env, key, {"name": key, "degree": degree}, "concept", "Concept")
    _edge(env, "concept", "a", "related_to", "concept", "b")
    env.rest("a")  # 앱에 이 저장소를 넣는다.
    ctx = api._build_context()
    try:
        out = api.list_nodes(api.AuthContext(user_id=env.principal.user_id, tier="free", principal=env.principal), ctx)
    finally:
        ctx.records.close()
    nodes = {n["id"]: n for n in out["nodes"]}
    assert "degree" not in nodes["a"]["properties"] and nodes["a"]["degree_in_view"] == 1
    assert nodes["b"]["properties"]["degree"] == 3


def test_an_edge_keeps_its_own_zero_degree(env):  # noqa: F811
    for key in ("a", "b"):
        _node(env, key, {"name": key, "degree": 0}, "concept", "Concept")
    with principal_scope(env.principal):
        env.builder.add_edge("concept", "a", "related_to", "concept", "b", {"degree": 0}, pack_id=PACK)
    [edge] = _call(env, "ontology_list_edges", who=env.principal, pack_id=PACK)["edges"]
    assert edge["rel_props"]["degree"] == 0
    assert "degree" not in edge["source_props"] and "degree" not in edge["target_props"]


def test_conditions_and_order_use_the_stored_degree(env):  # noqa: F811
    """목록의 조건과 정렬은 저장된 값을 본다. 응답에 없는 0도 0으로 고르고 정렬한다."""
    for key, props in {"n-none": {}, "n-zero": {"degree": 0}, "n-two": {"degree": 2}}.items():
        _node(env, key, {"name": key, **props}, "concept", "Concept")

    def ids(**args):
        out = _call(env, "ontology_list_nodes", who=env.principal, pack_id=PACK, space="concept", **args)
        return [n["node_id"] for n in out["nodes"]]

    assert ids(where={"degree": 0}) == ["n-zero"]
    assert ids(order_by="degree") == ["n-two", "n-zero", "n-none"]
    assert ids(order_by="degree", direction="asc") == ["n-zero", "n-two", "n-none"]
