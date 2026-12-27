"""포크한 사본에서 도구가 만든 글의 id와 제목이 원본의 이름을 말하지 않는다 (#1232)."""

from __future__ import annotations

import json
import re
from unittest import mock

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.mcp import tools
from opencrab.ontology.bm25 import _node_text
from opencrab.pack.audit import text_differs
from opencrab.pack.fork_remap import (
    NODE_ID_COLUMN_LIMIT,
    derive_text_id,
    own_text_id,
    own_text_root,
)
from opencrab.pack.ownership import anchor_node_id
from tests._version_env import batch, law_item
from tests._write_entry_env import Deployment
from tests.test_issue1171_fork import _edge, _fork, _node, dep  # noqa: F401 -- dep is a fixture
from tests.test_pack_audit import World, _hits

SOURCE, TITLE, TEXT = "secret-src", "숨길 제목", "밸브를 잠근다"
SALT = "0123456789ab"
OWN = re.compile(r"open:doc:[0-9a-f]{12}(#text)?~[0-9a-f]{12}")


def _rows(dep, pack_id):  # noqa: F811
    """팩의 노드, 원문, 벡터의 id와 속성. 앵커는 뺀다."""
    nodes = {row["props"]["id"]: row["props"] for row in dep.graph.export_nodes_scoped([pack_id], 100)}
    sources = {row["source_id"]: row["metadata"] for row in dep.docs.list_sources_scoped([pack_id], 100)}
    vectors = {row["id"]: row["metadata"] for row in dep.vec.export_pack_vectors(pack_id)}
    for rows in (nodes, vectors):
        rows.pop(anchor_node_id(pack_id), None)
    return nodes, sources, vectors


def _sent(dep, name, **arguments):  # noqa: F811
    out = dep.mcp(name, **arguments)
    assert out.get("status") == "ok", out
    return out


def _answers(dep, question):  # noqa: F811
    """다른 사용자가 읽는 도구와 REST의 답."""
    import apps.api.main as api

    reader = Principal(user_id=create_user(dep.sql, "reader", is_local=False), is_local=False, disabled=False)

    def ask(name, **arguments):
        with mock.patch.object(tools, "_get_context", lambda: dep.context), principal_scope(reader):
            out = tools.dispatch_tool(name, arguments)
        assert "error" not in out, out
        return out

    listed = ask("ontology_list_nodes", pack_id="open")
    yield listed
    for node in listed["nodes"]:
        yield ask("ontology_get_node", node_id=node["node_id"])
    yield ask("ontology_list_edges", pack_id="open")
    yield ask("content_pack_list")
    for more in ({}, {"use_rerank": False}, {"include_canonical_ids": True}):
        found = ask("ontology_query", question=question, limit=20, **more)
        assert TEXT in json.dumps(found, ensure_ascii=False), found
        yield found
    for name, store in (("graph", dep.graph), ("vector", dep.vec), ("doc", dep.docs), ("sql", dep.sql)):
        dep.patch.setattr(api, f"make_{name}_store", lambda _settings, store=store: store)
    dep.patch.setattr(api, "HybridQuery", dep.make_hybrid)
    ctx = api._build_context()
    try:
        auth = api.AuthContext(user_id=reader.user_id, tier="free", principal=reader)
        yield api.list_nodes(auth, ctx)
        yield api.query_ontology(api.QueryRequest(question=question), auth, ctx)
    finally:
        ctx.records.close()


@pytest.mark.parametrize("as_node", [True, False])
@pytest.mark.parametrize("tool", ["pack_create", "pack_ingest"])
def test_another_user_never_reads_the_name_of_the_source(dep, tool, as_node):  # noqa: F811
    more = {"text": TEXT, "text_as_node": as_node}
    _sent(dep, "pack_create", pack_id=SOURCE, title=TITLE, **(more if tool == "pack_create" else {}))
    if tool == "pack_ingest":
        _sent(dep, "pack_ingest", pack_id=SOURCE, title="내 글", **more)
    before = _rows(dep, SOURCE)
    forked = _sent(dep, "pack_fork", pack_id=SOURCE, new_pack_id="open", title="자료", description="")
    assert forked["unverified_refs"] == 0
    assert _rows(dep, SOURCE) == before
    nodes, sources, vectors = _rows(dep, "open")
    assert nodes and set(nodes) == set(vectors) and all(map(OWN.fullmatch, [*nodes, *sources]))
    assert (set(sources) == set(nodes)) is not as_node
    titles = {props["title"] for props in (*nodes.values(), *sources.values(), *(vectors.values() if sources else ()))}
    assert titles == {"자료" if tool == "pack_create" else "내 글"}  # pack_ingest의 제목은 사용자가 정했다.
    assert "error" not in dep.mcp("pack_publish", pack_id="open", visibility="public-read")
    for answer in _answers(dep, TEXT):
        shown = json.dumps(answer, ensure_ascii=False, default=str)
        assert SOURCE not in shown and TITLE not in shown, answer


def test_an_id_of_the_user_and_its_references_do_not_change(dep):  # noqa: F811
    theirs = [f"{SOURCE}:doc:manual", f"{SOURCE}:doc:0123456789abc", f"x{SOURCE}:doc:0123456789ab", "a"]
    _sent(dep, "pack_create", pack_id=SOURCE, title=TITLE, nodes=[
        {**_node(key, source_id=theirs[0]), "properties": {"name": "이름", "title": TITLE, "source": "pack_create",
                                                           "source_id": theirs[0]}} for key in theirs])
    _sent(dep, "pack_ingest", pack_id=SOURCE, text=TEXT, source_id="mine", title=TITLE)
    _sent(dep, "pack_fork", pack_id=SOURCE, new_pack_id="open", title="자료")
    nodes, _sources, _vectors = _rows(dep, "open")
    salt = next(key for key in nodes if key.startswith("a~"))[1:]
    assert set(nodes) == {f"{key}{salt}" for key in (*theirs, "mine")}
    assert {props["title"] for props in nodes.values()} == {TITLE}
    assert {nodes[f"{key}{salt}"]["source_id"] for key in theirs} == {f"{theirs[0]}{salt}"}


def test_the_title_follows_the_writer_that_the_source_pack_names(dep):  # noqa: F811
    """id나 새 팩 id가 도구의 이름과 같으면 참조를 바꾼 뒤의 ``source``로는 가릴 수 없다."""
    _sent(dep, "pack_create", pack_id=SOURCE, title=TITLE, text=TEXT, nodes=[_node("pack_create")])
    _sent(dep, "pack_fork", pack_id=SOURCE, new_pack_id="open", title="자료")
    _sent(dep, "pack_fork", pack_id="open", new_pack_id="open2", title="둘")
    for pack_id, title in (("open", "자료"), ("open2", "둘")):
        [text] = [props for props in _rows(dep, pack_id)[0].values() if "text" in props]
        assert (text["title"], text["source"]) == (title, "pack_create")


@pytest.mark.parametrize("tool", ["pack_create", "pack_ingest"])
def test_a_pack_with_the_name_of_a_tool(dep, tool):  # noqa: F811
    """원본의 팩 id가 ``source``의 도구 이름과 같다. 사본의 사본에서도 누가 쓴 글인지 안다."""
    more = {"text": TEXT, "text_as_node": False}
    other = "pack_ingest" if tool == "pack_create" else "pack_create"
    _sent(dep, "pack_create", pack_id=tool, title=TITLE, **(more if tool == "pack_create" else {}))
    if tool == "pack_ingest":
        _sent(dep, "pack_ingest", pack_id=tool, title="내 글", **more)
    for source, pack_id, title in ((tool, other, "하나"), (other, "open", "둘")):
        _sent(dep, "pack_fork", pack_id=source, new_pack_id=pack_id, title=title)
        shown = {(row["title"], row["source"]) for rows in _rows(dep, pack_id) for row in rows.values()}
        assert shown == {(title if tool == "pack_create" else "내 글", tool)}


def test_a_text_that_the_user_put_beside_a_copy(dep):  # noqa: F811
    """접미사 뒤에 ``#text``를 붙인 id는 도구가 만들지 않는다. 출처의 노드는 바뀐 이름을 쓴다."""
    _sent(dep, "pack_create", pack_id=SOURCE, title=TITLE, text=TEXT)
    _sent(dep, "pack_fork", pack_id=SOURCE, new_pack_id="middle", title="하나")
    [source] = _rows(dep, "middle")[0]
    beside = {"space": "evidence", "node_type": "TextUnit", "node_id": f"{source}#text",
              "properties": {"text": "둘째", "source_id": source}}
    _sent(dep, "pack_ingest", pack_id="middle", nodes=[beside])
    _sent(dep, "pack_fork", pack_id="middle", new_pack_id="open", title="둘")
    nodes, _sources, _vectors = _rows(dep, "open")
    [copy] = [props["source_id"] for props in nodes.values() if props["text"] == "둘째"]
    assert copy in nodes and copy.startswith("open:doc:")


def test_the_source_of_such_a_text_counts_too(dep):  # noqa: F811
    """출처의 노드가 팩에 없다. 그 이름을 사본의 다른 글이 받으면 이 글이 그것을 가리킨다."""
    _sent(dep, "pack_create", pack_id=SOURCE, title=TITLE, text=TEXT)
    _sent(dep, "pack_fork", pack_id=SOURCE, new_pack_id="middle", title="하나")
    [copy] = _rows(dep, "middle")[0]
    absent = copy.replace("middle", "open")
    _sent(dep, "pack_ingest", pack_id="middle", nodes=[
        {"space": "evidence", "node_type": "TextUnit", "node_id": f"{absent}#text",
         "properties": {"text": "둘째", "source_id": absent}}])
    assert _fork(dep, "middle", "open")["error"].endswith("choose a different new_pack_id")
    _sent(dep, "pack_fork", pack_id="middle", new_pack_id="open2")


def test_a_node_of_another_type_keeps_its_id(dep):  # noqa: F811
    mine = f"{SOURCE}:doc:{SALT}"
    _sent(dep, "pack_create", pack_id=SOURCE, title=TITLE, nodes=[
        _node(mine), {"space": "evidence", "node_type": "TextUnit", "node_id": f"{mine}#text",
                      "properties": {"text": TEXT, "source_id": mine}}])
    _sent(dep, "pack_fork", pack_id=SOURCE, new_pack_id="open", title="자료")
    nodes, _sources, _vectors = _rows(dep, "open")
    [salt] = {key[-13:] for key in nodes}
    assert set(nodes) == {f"{mine}{salt}", f"{mine}#text{salt}"}
    assert nodes[f"{mine}#text{salt}"]["source_id"] == f"{mine}{salt}"


@pytest.mark.parametrize("beside", [False, True])
def test_two_texts_do_not_get_one_name(dep, beside):  # noqa: F811
    """원본에 새 팩 id로 시작하는 같은 지문의 id가 있다. ``beside``이면 거부된 노드의 id라 파생 본문만 있다."""
    made = _sent(dep, "pack_create", pack_id=SOURCE, title=TITLE, text=TEXT)["evidence_node"]
    theirs = made.replace(SOURCE, "open")
    refused = [{**_node(theirs), "space": "evidence", "node_type": "NoSuchType"}] if beside else []
    dep.mcp("pack_ingest", pack_id=SOURCE, nodes=refused, text="다른 글", source_id=theirs)
    assert set(_rows(dep, SOURCE)[0]) == {made, f"{theirs}#text" if beside else theirs}
    out = _fork(dep, SOURCE, "open")
    assert out["error"].endswith("choose a different new_pack_id"), out
    assert dep.rows("SELECT COUNT(*) FROM packs WHERE forked_from IS NOT NULL")[0][0] == 0
    _sent(dep, "pack_fork", pack_id=SOURCE, new_pack_id="open2")
    assert len(_rows(dep, "open2")[0]) == 2


@pytest.mark.parametrize("first", ["text", "version"])
def test_a_text_with_versions_keeps_its_name_with_the_texts_beside_it(tmp_path, monkeypatch, first):
    """판본의 행은 원본의 이름을 지닌다. 파생 본문의 이름만 바꾸면 둘이 짝을 잃는다."""
    dep = Deployment(tmp_path / "store", monkeypatch, "single")  # noqa: F811
    try:
        made = _sent(dep, "pack_create", pack_id=SOURCE, title=TITLE, text=TEXT)["evidence_node"]
        item = law_item(made, body="고친 글")
        item["target"] = {"logical_id": made, "space": "evidence", "node_type": "TextUnit"}
        item["content"].update(node_type="TextUnit", properties={"title": "개정본"})
        steps = [lambda: dep.mcp("pack_ingest", pack_id=SOURCE, text="이어진 글", source_id=made),
                 lambda: dep.mcp("ontology_record_versions", batch=batch(item, pack=SOURCE))]
        for step in steps if first == "text" else reversed(steps):
            assert "error" not in step()
        _sent(dep, "pack_ingest", pack_id=SOURCE, text="판본이 없는 글")
        _sent(dep, "pack_fork", pack_id=SOURCE, new_pack_id="open", title="자료")
        nodes, _sources, _vectors = _rows(dep, "open")
        [beside] = [key for key in nodes if "#text" in key]
        source = nodes[beside]["source_id"]
        assert source in nodes and beside == derive_text_id(source) and source.startswith(f"{made}~")
        assert len([key for key in nodes if OWN.fullmatch(key)]) == 1
        again = _sent(dep, "pack_ingest", pack_id="open", text="이어진 글", source_id=source)
        assert again["evidence_node"] == beside and set(_rows(dep, "open")[0]) == set(nodes)
    finally:
        dep.close()


def test_the_references_of_a_made_id_follow_it(dep):  # noqa: F811
    made = _sent(dep, "pack_create", pack_id=SOURCE, title=TITLE, text=TEXT)["evidence_node"]
    _sent(dep, "pack_ingest", pack_id=SOURCE, nodes=[
        _node("a", source_id=made), _node("b"), _node("r", space="lever", node_type="Lever"),
        _node("o", space="outcome", node_type="Outcome"),
    ], edges=[
        {"from_space": "evidence", "from_id": made, "relation": "mentions", "to_space": "concept", "to_id": "a"},
        _edge("a", "b", source_id=made),
        {"from_space": "lever", "from_id": "r", "relation": "raises", "to_space": "outcome", "to_id": "o",
         "properties": {"method": "source_claim", "evidence_ids": [made]}},
    ])
    forked = _sent(dep, "pack_fork", pack_id=SOURCE, new_pack_id="open", title="자료")
    assert forked["unverified_refs"] == 0 and forked["copied"]["edges"] == 3
    nodes, _sources, _vectors = _rows(dep, "open")
    [copy] = filter(OWN.fullmatch, nodes)
    assert next(props for key, props in nodes.items() if key.startswith("a~"))["source_id"] == copy
    edges = {row["relation"]: row for row in dep.graph.export_edges_scoped(["open"], 100)}
    assert edges["mentions"]["source_props"]["id"] == edges["related_to"]["rel_props"]["source_id"] == copy
    assert edges["raises"]["rel_props"]["evidence_ids"] in ([copy], json.dumps([copy]))


def test_a_copy_of_the_copy_and_a_text_beside_a_refused_node(dep):  # noqa: F811
    first = _sent(dep, "pack_create", pack_id=SOURCE, title=TITLE, text=TEXT)["evidence_node"]
    refused = {**_node(first), "space": "evidence", "node_type": "NoSuchType"}
    _sent(dep, "pack_create", pack_id="other", title=TITLE)
    beside = {**refused, "node_id": first.replace(SOURCE, "other")}
    out = dep.mcp("pack_ingest", pack_id="other", nodes=[beside], text=TEXT, source_id=beside["node_id"])
    assert out["evidence_node"] == f"{beside['node_id']}#text"
    for pack_id, tail in ((SOURCE, ""), ("other", "#text")):
        _sent(dep, "pack_fork", pack_id=pack_id, new_pack_id=f"{pack_id}-1", title="하나")
        _sent(dep, "pack_fork", pack_id=f"{pack_id}-1", new_pack_id=f"{pack_id}-2", title="둘")
        [(key, props)] = _rows(dep, f"{pack_id}-2")[0].items()
        digest = first.rpartition(":")[2]
        salts = key.removeprefix(f"{pack_id}-2:doc:{digest}{tail}")
        assert re.fullmatch("(~[0-9a-f]{12}){2}", salts), key
        if tail:
            assert props["source_id"] == f"other-2:doc:{digest}{salts}"
        else:
            assert props["title"] == "둘"


def test_a_text_beside_a_text_beside_a_made_id(dep):  # noqa: F811
    """이어진 글의 ``source_id``로 파생 id를 다시 보내면 꼬리가 겹친다."""
    places = [_sent(dep, "pack_create", pack_id=SOURCE, title=TITLE, text=TEXT)["evidence_node"]]
    for text in ("둘째 글", "셋째 글"):
        places.append(_sent(dep, "pack_ingest", pack_id=SOURCE, text=text, source_id=places[-1])["evidence_node"])
    assert places[2] == f"{places[0]}#text#text"
    _sent(dep, "pack_fork", pack_id=SOURCE, new_pack_id="open", title="자료")
    nodes, _sources, _vectors = _rows(dep, "open")
    first, second, third = sorted(nodes, key=len)
    salt = first[-13:]
    assert [first, second, third] == [f"{key.replace(SOURCE, 'open')}{salt}" for key in places]
    assert (nodes[second]["source_id"], nodes[third]["source_id"]) == (first, second)


def test_the_length_of_the_new_id(dep):  # noqa: F811
    made = _sent(dep, "pack_create", pack_id=SOURCE, title=TITLE, text=TEXT)["evidence_node"]
    longest = NODE_ID_COLUMN_LIMIT - len(made) + len(SOURCE) - len("~" + SALT)
    out = _fork(dep, SOURCE, "a" * (longest + 1))
    assert "choose a shorter new_pack_id" in out["error"], out
    assert dep.rows("SELECT COUNT(*) FROM packs WHERE forked_from IS NOT NULL")[0][0] == 0
    assert _fork(dep, SOURCE, "a" * longest)["status"] == "ok"
    assert max(map(len, _rows(dep, "a" * longest)[0])) == NODE_ID_COLUMN_LIMIT
    # 다시 포크하면 앞의 팩 id가 바뀌므로 지금의 id에 접미사를 더한 길이로 재지 않는다.
    shorter = longest - len("~" + SALT)
    assert "choose a shorter new_pack_id" in _fork(dep, "a" * longest, "b" * (shorter + 1))["error"]
    assert _fork(dep, "a" * longest, "b" * shorter)["status"] == "ok"
    assert max(map(len, _rows(dep, "b" * shorter)[0])) == NODE_ID_COLUMN_LIMIT


def test_an_id_without_a_node_has_no_limit(dep):  # noqa: F811
    """긴 id의 원문은 노드를 만들지 않는다. 그 id에도 원본의 이름이 남지 않는다."""
    long_pack = "s" * 235
    _sent(dep, "pack_create", pack_id=long_pack, title=TITLE, text=TEXT, text_as_node=False)
    assert _rows(dep, long_pack)[0] == {}
    _sent(dep, "pack_fork", pack_id=long_pack, new_pack_id="open", title="자료")
    [(key, meta)] = _rows(dep, "open")[1].items()
    assert OWN.fullmatch(key) and meta["title"] == "자료"
    out = _sent(dep, "pack_fork", pack_id=long_pack)
    assert max(map(len, _rows(dep, out["pack_id"])[1])) > NODE_ID_COLUMN_LIMIT


@pytest.mark.parametrize("layout", ["single", "five"])
def test_the_audit_accepts_the_vector_of_a_copy(tmp_path, monkeypatch, layout):
    world = World(layout, tmp_path, monkeypatch).open()
    world.call("pack_create", pack_id=SOURCE, title=TITLE, text=TEXT)
    world.call("pack_ingest", pack_id=SOURCE, text="다른 글")
    world.call("pack_fork", pack_id=SOURCE, new_pack_id="open", title="자료")
    world.call("pack_fork", pack_id="open", new_pack_id="open2", title="자료")
    world.close()
    for pack_id in ("open", "open2"):
        out = world.audit(pack_id)
        assert _hits(out) == {}, out


def test_the_shape_of_a_made_id():
    made = own_text_id("p", "0123456789abcdef")
    assert made == "p:doc:0123456789ab" and own_text_root(made, "p") == own_text_root(f"{made}#text#text", "p") == made[1:]
    assert own_text_root(f"{derive_text_id(made)}~{SALT}", "p") == f"{made[1:]}~{SALT}"
    assert not any(own_text_root(key, "p") for key in ("p:doc:x", f"{made}0", f"q{made}", f"{made}~x", made.upper()))


@pytest.mark.parametrize("tail", ["", "#text", "#text-0123456789abcdef", "#text#text"])
def test_only_the_same_made_id_is_the_same_text(tail):
    made, copy = f"my-old_pack:doc:0123456789ab{tail}", f"open:doc:0123456789ab{tail}~{SALT}"

    def differs(node_id, text_id):
        return text_differs(node_id, _node_text({"node_id": text_id, "node_type": "TextUnit", "properties": {"text": TEXT}}), None)

    assert not differs(copy, made) and not differs(f"{copy}~{SALT}", f"{made}~{SALT}") and not differs(copy, copy)
    assert not differs(copy, made.replace("my-old_pack", "a" * 240))  # 겹친 이름에 붙은 접미사까지의 길이다.
    others = (made.replace("9ab", "9ac"), f"{made}#text", made.replace("my-old_pack", ""), f"{'a' * 300}{made}", "my-old_pack",
              f"x:doc:{SALT[::-1]}")
    assert all(differs(copy, other) for other in others)
    mention = {"node_id": "other", "node_type": "TextUnit", "properties": {"text": f"{made} 참조"}}
    assert text_differs(copy, _node_text(mention), None)  # 다른 노드의 본문이 원본의 id를 말한다.
    assert text_differs(copy, _node_text({**mention, "node_id": f"q:doc:{SALT[::-1]}", "properties": {"text": f"{made} TextUnit"}}), None)
    assert differs(copy.partition("~")[0], made)  # 포크하지 않은 노드다.
