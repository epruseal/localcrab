"""벡터가 없는 원문의 id도 그 원문을 가진 팩의 것이다(#1401). 합성 자료와 가짜 임베딩만 쓴다."""

import json

import pytest

from opencrab.auth import principal_scope
from opencrab.pack.ownership import create_pack
from opencrab.pack.source_writer import write_source
from opencrab.pack.write_gate import IdentityWriteRejectedError
from tests._version_env import PACK
from tests.test_issue1090_claim_status import _rest
from tests.test_issue1165_vector_slot import full
from tests.test_prepared_load import SECOND, world  # noqa: F401
from tests.test_single_incremental_load import _chunk, _node

OWNERS = pytest.mark.parametrize("owner", [
    {"pack_id": PACK, "source": "다른 이름"}, {"source": PACK}, {"pack_id": "", "source": PACK}])
NODE = {"space": "resource", "node_type": "Document", "node_id": "c1", "properties": {"title": "남의 노드"}}


@pytest.fixture
def seeded(world, monkeypatch):  # noqa: F811
    """첫 팩의 원문 ``c1``만 있고 노드와 벡터는 없다. 둘째 팩의 주인은 같은 사용자다."""
    def make(owner):
        loads = world()
        dep = loads.dep
        dep.patch = monkeypatch
        create_pack(dep.sql, dep.user_id, SECOND)
        with loads.raw() as raw:
            raw.docs.upsert_source("c1", "본문 1", owner)
        return loads
    return make


def _untouched(dep, owner):
    source = dep.docs.get_source("c1")
    assert (source["text"], source["metadata"]) == ("본문 1", owner)
    assert dep.vec.get_by_id("c1") is None
    assert not dep.graph.get_nodes_by_id("c1") and dep.docs.get_node_doc("resource", "c1") is None


@OWNERS
@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize("incremental", [False, True])
def test_a_load_of_another_pack_cannot_take_the_id(seeded, owner, prepared, incremental):
    loads = seeded(owner)
    dep = loads.dep
    result = loads([_node("c1"), _node("n2")], [], prepared=prepared, incremental=incremental, pack=SECOND)[0]
    assert result[:5] == ((1, 0, 0, 1, 0) if incremental else (1, 1, 0))
    _untouched(dep, owner)
    assert dep.graph.get_node("Document", "n2")["pack_id"] == SECOND
    # 첫 팩은 그 원문을 계속 고칠 수 있다.
    changed = loads([], [_chunk(1, "새 본문")], prepared=False)[1]
    assert changed[4] == 0 and dep.docs.get_source("c1")["text"] == "새 본문"
    vector = dep.vec.get_by_id("c1")
    assert (vector["document"], vector["metadata"]["pack_id"]) == ("새 본문", PACK)


@OWNERS
def test_the_tools_and_rest_refuse_the_node_without_naming_the_pack(seeded, owner):
    dep = seeded(owner).dep
    out = dep.mcp("ontology_add_node", pack_id=SECOND, **NODE)
    rest = _rest(dep, lambda api, *args: api.add_node(api.NodeRequest(pack_id=SECOND, **NODE), *args))
    assert rest["code"] == 422, rest
    for answer in (out, rest):
        text = json.dumps(answer, ensure_ascii=False)
        assert "already attributed to a different pack" in text, answer
        assert f'"{PACK}"' not in text and "본문 1" not in text and "다른 이름" not in text
    _untouched(dep, owner)


@OWNERS
def test_write_source_of_another_pack_cannot_replace_the_text(seeded, owner):
    dep = seeded(owner).dep
    with principal_scope(dep.principal), pytest.raises(IdentityWriteRejectedError, match="different pack"):
        write_source(dep.sql, dep.hybrid, dep.docs, dep.vec, graph=dep.graph, text="남의 글", source_id="c1",
                     pack_id=SECOND)
    _untouched(dep, owner)


def test_the_pack_of_the_source_can_add_the_node(seeded):
    loads = seeded({"source": PACK})
    dep = loads.dep
    assert dep.mcp("ontology_add_node", pack_id=PACK, **NODE)["stores"]["graph"] == "ok"
    assert dep.graph.get_node("Document", "c1")["pack_id"] == PACK
    assert dep.docs.get_source("c1")["text"] == "본문 1" and dep.vec.get_by_id("c1") is None


@pytest.mark.parametrize("world", ["five"], indirect=True)
def test_a_source_without_an_owner_blocks_no_pack(seeded):
    dep = seeded({}).dep
    assert dep.mcp("ontology_add_node", pack_id=SECOND, **NODE)["stores"]["graph"] == "ok"
    assert dep.graph.get_node("Document", "c1")["pack_id"] == SECOND


def test_a_node_that_is_already_there_can_be_written_again(world):  # noqa: F811
    """이 규칙보다 먼저 섞인 id다. 둘째 팩은 자기 노드의 이름도 종류도 계속 고칠 수 있다."""
    loads = world()
    dep = loads.dep
    create_pack(dep.sql, dep.user_id, SECOND)
    assert loads([_node("c1", label="처음")], [], prepared=False, pack=SECOND)[0][:5] == (1, 0, 0, 0, 0)
    with loads.raw() as raw:
        raw.docs.upsert_source("c1", "본문 1", {"pack_id": PACK})
    assert loads([_node("c1", label="나중")], [], prepared=False, pack=SECOND)[0][:5] == (0, 1, 0, 0, 0)
    assert dep.graph.get_node("Document", "c1")["label"] == "나중"
    claim = _node("c1", node_type="Claim", space="claim", properties={"statement": "주장"})
    assert loads([claim], [], prepared=False, pack=SECOND)[0][:5] == (0, 1, 0, 0, 0)
    assert dep.graph.get_node("Claim", "c1")["pack_id"] == SECOND and dep.graph.get_node("Document", "c1") is None
    assert dep.docs.get_source("c1")["text"] == "본문 1"


def test_the_first_load_of_both_still_shares_one_id(world):  # noqa: F811
    loads = world()
    assert full(loads, [_node("c1")], [_chunk(1)]) == ((1, 0, 0), (1, 0))
    assert full(loads, [_node("c1")], [_chunk(1)]) == ((1, 0, 0), (1, 0))
