"""저장할 수 없는 노드 id 하나가 적재를 멈추지 않는다(#1418).

지어낸 자료만 쓴다. 저장 모드는 다섯 파일, 단일 SQLite, PostgreSQL이다.
"""

import json

import pytest

from opencrab.auth import principal_scope
from opencrab.pack import load
from tests._version_env import PACK
from tests.test_prepared_load import world  # noqa: F401
from tests.test_single_incremental_load import _chunk, _edge, _node

_LONE = "나쁜\ud800"
_PLANT, _WHALE = "first\U0001f331", "last\U0001f433"


def _file(loads, rows):
    """첫 id의 비 BMP 문자는 UTF-8로, 나머지는 JSON의 ``\\u`` 표기로 쓴다."""
    path = loads.file([])
    text = "".join(json.dumps(row) + "\n" for row in rows)
    path.write_text(text.replace(r"\ud83c\udf31", "\U0001f331"), encoding="utf-8")
    return path


@pytest.mark.parametrize("prepared", [False, True])
def test_only_the_row_that_cannot_be_stored_fails(world, prepared):  # noqa: F811
    """전량과 증분의 수와 저장된 행이 같다. PostgreSQL이 받지 않는 NUL도 그 행만 거부한다."""
    rows = [_node(_PLANT), _node(_LONE), _node("nul\x00"), _node(_WHALE)]
    chunks = [_chunk(1), dict(_chunk(2), id=_LONE), _chunk(3)]
    full, inc = world(), world()
    counts, texts = full(_file(full, rows), _file(full, chunks), prepared=prepared, incremental=False)
    n, c = inc(_file(inc, rows), _file(inc, chunks), prepared=prepared)
    nul = {"nul\x00"} if inc.dep.mode != "pg" else set()
    assert (n[0], n[3], n[4]) == counts == (2 + len(nul), 1 - len(nul), 1)
    assert (c[0], c[4]) == texts == (2, 1)
    stored = inc.rows()
    assert stored == full.rows()
    assert set(stored["nodes"]) == {_PLANT, _WHALE} | nul and set(stored["chunks"]) == {"c1", "c3"}


def test_the_finalize_after_a_rejected_row_keeps_the_stored_rows(world):  # noqa: F811
    """id를 저장할 수 있으면 거부한 행도 그 id의 기존 노드, 문서와 벡터를 지킨다. 빠진 노드만 지운다."""
    loads = world()
    dep = loads.dep
    loads([_node("kept"), _node("gone")], [_chunk(1)], prepared=False)
    before, live = loads.rows(), load.live_pack_state(PACK, dep.graph, dep.docs, dep.vec)
    n, c = loads(_file(loads, [_node(_LONE), _node("kept", title=_LONE)]),
                 _file(loads, [dict(_chunk(2), id=_LONE), _chunk(1, _LONE)]), prepared=True)
    with principal_scope(dep.principal):
        done = load.incremental_finalize(PACK, dep.graph, dep.docs, dep.vec, live, n[5], c[5], set(), True, 2, 2, sql=dep.sql)
    assert (done["node_del"], done["chunk_del"], done["delete_failed"]) == (1, 0, 0)
    for axis, gone in (("nodes", "gone"), ("docs", ("resource", "gone")), ("vectors", "gone")):
        del before[axis][gone]
    assert loads.rows() == before


@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize("incremental", [False, True])
def test_a_text_that_cannot_be_encoded_does_not_reach_the_embedder(world, prepared, incremental):  # noqa: F811
    """로컬 임베딩은 글을 UTF-8로 바꾼다. 한 묶음에 든 다른 글까지 실패하지 않는다."""
    loads = world()
    loads.dep.embedder.before = lambda texts: [text.encode("utf-8") for text in texts]
    chunks = _file(loads, [_chunk(1), _chunk(2, _LONE), _chunk(3)])
    _n, c = loads(_file(loads, []), chunks, prepared=prepared, incremental=incremental)
    assert (c[0], c[4 if incremental else 1]) == (2, 1)
    assert set(loads.rows()["chunks"]) == set(loads.rows()["vectors"]) == {"c1", "c3"}


@pytest.mark.parametrize("space", [_LONE, None, 5], ids=["surrogate", "null", "number"])
def test_an_edge_that_cannot_be_printed_does_not_stop_the_load(world, capsys, space):  # noqa: F811
    """건너뛴 까닭에 라벨과 끝점의 공간이 나온다. 거부한 노드의 공간은 문자열이 아닐 수 있다."""
    loads = world()
    dep, ids = loads.dep, {}
    edges = [_edge("e1", "a", "b"), dict(_edge("e2", "a", "b"), label=_LONE), _edge("e3", "a", "bad"),
             _edge("e4", "bad", "a"), _edge("e5", "b", "a")]
    with principal_scope(dep.principal):
        assert load.load_nodes(PACK, _file(loads, [_node("a"), _node("b"), _node("bad", space=space)]), dep.builder, ids) == (2, 1, 0)
        assert load.load_edges(PACK, _file(loads, edges), dep.builder, ids) == (2, 3, 0)
    assert "skip/err 사유" in capsys.readouterr().out
