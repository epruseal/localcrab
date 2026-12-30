"""어긋난 노드 행의 수리(#951, #305) 시험. 자료와 결함은 ``tests/test_pack_audit.py``의 것을 쓴다."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import struct
from collections import Counter
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from opencrab.auth import principal_scope
from opencrab.pack import repair
from opencrab.pack.ownership import anchor_node_id
from opencrab.pack.write_gate import IdentityWriteRejectedError
from opencrab.stores import _node_bm25_sqlite as bm25
from opencrab.stores.embedding_reach import TokenizerError, reads_to_the_end
from opencrab.versions import admin
from tests._version_env import batch, law_item
from tests.test_factory_single_file import (
    _fresh_single_registry as single_registry,  # noqa: F401  (autouse 고정물)
)
from tests.test_factory_single_file import _hash_embed
from tests.test_find_truncated_vectors import FakeTokenizer
from tests.test_pack_audit import (
    DEFECTS,
    RAW,
    SECRET,
    VEC,
    A,
    B,
    World,
    _build,
    _document_space,
    _document_type,
    _drop_vector,
    _edge_owner,
    _graph_missing,
    _hits,
    _name_node,
    _property_space,
    _title_anchor,
    _tree,
    _vector_owner,
    _vector_owner_of_source,
    _vector_text,
)

NODE = f"{A}-e3"


def _embed(texts: list[str]) -> list[list[float]]:
    """앞의 두 값은 글의 해시, 뒤의 두 값은 글의 길이가 정하는 단위원의 점이다.

    ``reads_to_the_end``는 글에 꼬리를 덧붙여 벡터가 그대로면 잘린 것으로 본다. 해시만으로는 다른 두 글이 우연히 가깝다(#1422).
    꼬리는 길이를 두 배로 하거나 1,001자 늘리므로, 기본 설정의 창(10,499자까지)에서는 각이 0.09 넘게 벌어진다. 해시의 두 값이 1 이하라
    코사인은 ``1 - (1 - cos(각)) / 3`` 이하이고, 글이 무엇이든 0.999보다 작다.
    """
    angles = [math.log(1 + len(text)) for text in texts]
    return [[*vector[:2], math.cos(angle), math.sin(angle)] for vector, angle in zip(_hash_embed(texts), angles, strict=True)]


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr("tests.test_factory_single_file._hash_embed", _embed)  # 저장소를 만들 때 이 이름을 읽는다.
    monkeypatch.setattr(repair, "Tokenizer", FakeTokenizer)
    w = _build("single", tmp_path, monkeypatch)
    w.backups = tmp_path / "backups"
    w.backups.mkdir()
    yield w
    w.close()


def _reindex(world: World) -> None:
    """SQL로 바꾸거나 지운 문서에 BM25 색인을 맞춘다."""
    world.open()
    docs, sql = world.ctx["docs"], world.ctx["sql"]
    from opencrab.stores.sql_store import shared_write_unit

    with shared_write_unit(sql) as conn:
        for space, node_id in conn.execute(
                f"SELECT space, node_id FROM doc_nodes UNION SELECT space, node_id FROM {bm25.DOCS}").fetchall():
            bm25.reindex_key(conn, docs._row_to_node, space, node_id)
    world.close()


def _document_owner(world: World) -> None:
    """앞 팩 B의 문서와 벡터가 남고 그래프는 A가 덮은 상태(#951의 2번 부류)."""
    world.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.pack_id', ?) WHERE node_id = ?",
              (B, NODE))
    _reindex(world)
    _vector_owner(world)


def _old_row(world: World, space: str = "concept", node_type: str = "Entity") -> None:
    """그래프만 새로 쓰이고 문서와 벡터는 옛 형이나 공간으로 남은 상태(#495 이전의 부분 실패)."""
    from opencrab.ontology.bm25 import _node_text

    [(raw,)] = world.run("docs", "SELECT properties FROM doc_nodes WHERE node_id = ?", (NODE,))
    world.run("docs", "UPDATE doc_nodes SET space = ?, node_type = ? WHERE node_id = ?", (space, node_type, NODE))
    world.run("graph", f"UPDATE {VEC} SET metadata = json_set(metadata, '$.space', ?), document = ? WHERE node_id = ?",
              (space, _node_text({"node_id": NODE, "node_type": node_type, "properties": json.loads(raw)}), NODE))


def _own_edge(world: World, pack: str, target: str = NODE) -> None:
    """``pack``의 엣지 하나를 그 노드에 닿게 한다."""
    world.run("graph", "UPDATE graph_edges SET to_id = ? WHERE from_id = ?", (target, f"{pack}-e0"))


def _plan(world: World, pack: str | None = None, *accept: str) -> repair.Plan:
    return repair.plan(world.settings, world.principal, pack, accept=frozenset(accept))


def _earlier_sha(world: World) -> str:
    """#1455 앞의 판이 지금의 행으로 내던 계획의 지문. ``other_space_values_lost`` 칸이 없었다."""
    real = repair._Action.public
    with world.monkeypatch.context() as patched:
        patched.setattr(repair._Action, "public", lambda self: {
            name: value for name, value in real(self).items() if name != "other_space_values_lost"})
        return _plan(world).sha256


def _apply(world: World, plan: repair.Plan, **kwargs: Any) -> dict[str, Any]:
    world.open()
    graph, docs, vec, sql = world.stores
    try:
        return repair.apply(world.settings, world.principal, SimpleNamespace(graph=graph, doc=docs, vector=vec, sql=sql),
                            plan, plan_sha256=kwargs.pop("sha", plan.sha256), backup_to=str(world.backups), **kwargs)
    finally:
        world.close()


def _dump(world: World, *, without: str = "") -> dict[str, list[tuple]]:
    """모든 표의 행(시각 포함). ``without``의 id는 뺀다."""
    out = {}
    for table, key in (("graph_nodes", "node_id"), ("graph_edges", "from_id"), ("doc_nodes", "node_id"),
                       ("doc_sources", "source_id"), (VEC, "node_id")):
        out[table] = world.run("graph", f"SELECT * FROM {table} WHERE {key} <> ? ORDER BY {key}", (without,))
    return out


def _values(world: World) -> dict[str, list[tuple]]:
    """그래프, 문서와 벡터의 값. 시각, 행 번호와 엣지는 뺀다."""
    return {table: world.run("graph", f"SELECT {columns} FROM {table} ORDER BY node_id, {columns}")
            for table, columns in (("graph_nodes", "node_id, node_type, space_id, properties"),
                                   ("doc_nodes", "node_id, space, node_type, properties"),
                                   (VEC, "node_id, pack_id, document, metadata"))}


def _parsed(values: dict[str, list[tuple]]) -> dict[str, list[list[Any]]]:
    """JSON 문자열을 풀어 키 순서와 무관하게 비교한다."""
    return {table: [[json.loads(cell) if isinstance(cell, str) and cell.startswith("{") else cell for cell in row]
                    for row in rows] for table, rows in values.items()}


def _skipped(plan: repair.Plan) -> dict[str, str]:
    return {entry["id"]: entry["reason"] for entry in plan.skipped}


# 이름: (결함, 근거, 쓰는 표, 자리를 내주는 팩)
CASES = {
    "graph_missing": (_graph_missing, "document", ["graph"], None),
    "document_missing": (lambda w: (DEFECTS["document_missing"][0](w), _reindex(w)), "graph", ["document"], None),
    "vector_metadata_owner": (lambda w: w.set_vector_metadata_owner(NODE, B), "graph_and_document", ["vector"], None),
    "vector_metadata_owner_of_source": (lambda w: w.set_vector_metadata_owner(RAW, B), "source", ["vector"], None),
    "whole_old_space": (lambda w: (_old_row(w, space="resource"), _reindex(w)), "graph_and_document",
                        ["document", "other_space_documents", "vector"], None),
    "whole_old_type": (lambda w: (_old_row(w, node_type="Topic"), _reindex(w)), "graph_and_document",
                       ["document", "vector"], None),
    "document_type": (lambda w: (_document_type(w), _reindex(w)), "graph_and_document", ["document"], None),
    "document_space": (lambda w: (_document_space(w), _reindex(w)), "graph_and_document",
                       ["other_space_documents"], None),
    "vector_owner": (_vector_owner, "graph_and_document", ["vector"], [B]),
    "vector_owner_of_source": (_vector_owner_of_source, "source", ["vector"], [B]),
    "vector_text": (lambda w: _vector_text(w, NODE), "graph_and_document", ["vector"], None),
    "vector_text_of_source": (lambda w: _vector_text(w, RAW), "source", ["vector"], None),
    "vector_missing_of_source": (lambda w: _drop_vector(w, RAW), "source", ["vector"], None),
    "graph_missing_with_wrong_text": (lambda w: (_vector_text(w, NODE), _graph_missing(w)), "document",
                                      ["graph", "vector"], None),
    "document_owner": (lambda w: (_document_owner(w), _own_edge(w, A)), "graph_owner_edges",
                       ["document", "vector"], [B]),
}


@pytest.mark.parametrize("name", CASES)
def test_each_class_is_repaired_once(world, name):
    """계획은 바꾸지 않는다. 적용은 그 id를 어긋나기 전의 값으로 돌리고, 다시 계획하면 할 일이 없다."""
    inject, basis, writes, replaces = CASES[name]
    healthy = _values(world)
    inject(world)
    node_id = RAW if name.endswith("_of_source") else NODE
    old = "2020-01-02 03:04:05"
    world.run("sql", "UPDATE packs SET ingested_at = ?, updated_at = ?", (old, old))
    before, files = _dump(world, without=node_id), _tree(world.root)
    plan = _plan(world)
    assert _tree(world.root) == files
    [action] = plan.public()["repairs"]
    assert (action["id"], action["basis"], action["writes"], action.get("replaces_owner")) == (
        node_id, basis, writes, replaces)
    assert action["owner"] == A and plan.skipped == []
    out = _apply(world, plan)
    assert out["ok"] is True and out["repaired"] == [node_id], out
    assert os.path.isdir(out["backup"])
    # #504: 고친 행의 팩과 그 행을 잃은 팩의 수정일만 바뀐다.
    assert world.run("sql", "SELECT pack_id FROM packs WHERE updated_at <> ? ORDER BY pack_id", (old,)) == [
        (pack,) for pack in sorted([A, *(replaces or [])])]
    assert world.run("sql", "SELECT count(*) FROM packs WHERE ingested_at <> ?", (old,)) == [(0,)]
    assert _hits(world.audit()) == {}
    assert _dump(world, without=node_id) == before
    assert _parsed(_values(world)) == _parsed(healthy)
    again = _plan(world)
    assert again.actions == [] and again.skipped == []
    assert _apply(world, again)["backup"] is None
    world.open()
    assert world.ctx["docs"].node_bm25_verify()["ok"]
    world.close()


def _canonical(world: World) -> list[dict[str, Any]]:
    """A만 지정한 질의에서 그 노드 결과의 ``canonical``."""
    world.open()
    out = world.call("ontology_query", question=f"{A} e3", pack_ids=[A], limit=50)
    world.close()
    return [entry["canonical"] for entry in out["results"] if entry["node_id"] == NODE]


def test_restored_graph_node_is_resolved_and_keeps_its_document(world):
    """#951: 되살린 노드는 질의에서 ``resolved``가 된다. 그 문서 행은 시각까지 그대로다."""
    _graph_missing(world)
    query = "SELECT * FROM doc_nodes WHERE node_id = ?"
    document = world.run("docs", query, (NODE,))
    [(props,)] = world.run("docs", "SELECT properties FROM doc_nodes WHERE node_id = ?", (NODE,))
    before = _canonical(world)
    assert before and not any(canonical["resolved"] for canonical in before)
    assert _apply(world, _plan(world))["ok"]
    assert world.run("docs", query, (NODE,)) == document
    [(kind, space, raw)] = world.run(
        "graph", "SELECT node_type, space_id, properties FROM graph_nodes WHERE node_id = ?", (NODE,))
    assert (kind, space) == ("Entity", "concept")
    assert json.loads(raw).items() >= json.loads(props).items()
    after = _canonical(world)
    assert after and all(canonical["resolved"] for canonical in after)


def test_a_node_is_restored_from_a_document_with_another_property_space(world):
    """#1169: 저장된 값은 클라이언트의 값과 달리 거부하지 않는다. 문서 행은 그대로 둔다."""
    _property_space(world)
    _reindex(world)
    _graph_missing(world)
    query = "SELECT * FROM doc_nodes WHERE node_id = ?"
    document = world.run("docs", query, (NODE,))
    out = _apply(world, _plan(world))
    assert (out["ok"], out["repaired"]) == (True, [NODE]), out
    assert world.run("graph", "SELECT space_id FROM graph_nodes WHERE node_id = ?", (NODE,)) == [("concept",)]
    assert world.run("docs", query, (NODE,)) == document
    assert _hits(world.audit()) == {"property_space_differs": 1}


@pytest.mark.parametrize("axis", ["partition", "metadata"])
def test_healed_vector_is_found_and_can_be_rewritten_by_its_pack(world, axis):
    """#305: 치유 전에는 A 범위의 벡터 검색에 없고 A의 재적재가 거부된다. 치유 뒤에는 둘 다 된다."""
    if axis == "partition":
        _vector_owner(world)
    else:
        world.set_vector_metadata_owner(NODE, B)

    def state() -> tuple[bool, str]:
        world.open()
        hits = world.ctx["vector"].query(f"{A} e3", n_results=50, where={"pack_id": A})
        [raw] = world.run("graph", "SELECT properties FROM graph_nodes WHERE node_id = ?", (NODE,))
        with principal_scope(world.principal):
            try:
                out = world.ctx["builder"].add_node("concept", "Entity", NODE, json.loads(raw[0]), pack_id=A,
                                                    origin="server")["stores"]["vector"]
            except IdentityWriteRejectedError:
                out = "error: rejected"
        world.close()
        return NODE in {hit["id"] for hit in hits}, out

    found, rewrite = state()
    assert not found and rewrite.startswith("error")
    assert _apply(world, _plan(world, A))["ok"]
    assert state() == (True, "ok")


# ---------------------------------------------------------------------------
# 이름과 본문이 빠진 벡터 (#1268)
# ---------------------------------------------------------------------------

NAMED = [f"{A}-e{i}" for i in range(4)]


def _lose_names(world: World, *node_ids: str) -> None:
    """노드를 쓴 뒤 이름을 채웠고 벡터는 다시 쓰지 않은 상태. 색인은 문서와 맞다."""
    for node_id in node_ids or (NODE,):
        _name_node(world, node_id, name=f"연장근로 가산 {node_id[-1]}", statement="추가 근무 수당")
    _reindex(world)


def _embedding(world: World, node_id: str) -> tuple:
    [row] = world.run("graph", f"SELECT * FROM {VEC} WHERE node_id = ?", (node_id,))
    return row


def _watch(monkeypatch, *, fails=lambda texts, call: False, seen=lambda: None) -> list[list[str]]:
    """임베딩 요청마다 글을 적는다. ``fails``가 참이면 그 요청이 실패한다."""
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    calls: list[list[str]] = []
    real = SqliteVecStore.prepare_upsert_vectors

    def prepare(self, texts):
        calls.append(list(texts))
        seen()
        if fails(texts, len(calls)):
            raise RuntimeError(SECRET)
        return real(self, texts)

    monkeypatch.setattr(SqliteVecStore, "prepare_upsert_vectors", prepare)
    return calls


def test_a_vector_without_the_name_is_written_again_and_nothing_else(world):
    """벡터만 노드의 글로 다시 쓴다. 그래프, 문서, 색인, 엣지, 원문은 바이트까지 그대로다."""
    _lose_names(world)
    tables = ("graph_nodes", "graph_edges", "doc_nodes", "doc_sources", bm25.DOCS, f"{bm25.FTS}_data", f"{bm25.FTS}_docsize")

    def rows() -> dict[str, list[tuple]]:
        return {table: world.run("graph", f"SELECT rowid, * FROM {table} ORDER BY rowid") for table in tables}

    before, others = rows(), _dump(world, without=NODE)
    plan = _plan(world)
    [action] = plan.public()["repairs"]
    assert (action["id"], action["classes"], action["writes"]) == (NODE, ["vector_text_incomplete"], ["vector"])
    assert _apply(world, plan)["ok"]
    assert rows() == before and _dump(world, without=NODE) == others
    [(text, meta)] = world.run("graph", f"SELECT document, metadata FROM {VEC} WHERE node_id = ?", (NODE,))
    assert "연장근로 가산 3" in text and text.startswith(f"{A} e3 Entity")
    assert json.loads(meta) == {"pack_id": A, "source": A, "node_id": NODE, "space": "concept"}
    assert _hits(world.audit()) == {} and _plan(world).actions == []


def test_the_repaired_node_is_found_by_its_meaning(world, monkeypatch):
    """낱말이 다른 질문은 수리 뒤에만 그 노드를 찾는다. 가짜 임베딩은 두 말을 같은 뜻으로 본다."""
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    def meaning(self, texts):
        return [[1.0, 0.0, 0.0, 0.0] if "연장근로" in text or "시간외" in text else [0.0, 1.0, 0.0, 0.0] for text in texts]

    monkeypatch.setattr(SqliteVecStore, "_embed", meaning)
    _lose_names(world)

    def found() -> bool:
        world.open()
        out = world.call("ontology_query", question="시간외 근무", pack_ids=[A], limit=3, use_bm25=False, use_fts=False,
                         use_rerank=False)
        world.close()
        return NODE == out["results"][0]["node_id"]

    # 앞의 도구가 이름 없이 임베딩한 벡터로 바꾼다.
    world.run("graph", f"UPDATE {VEC} SET embedding = ? WHERE node_id = ?", (struct.pack("4f", 0, 1, 0, 0), NODE))
    assert not found()
    assert _apply(world, _plan(world))["ok"]
    assert found()


def test_a_restored_node_gets_a_vector_with_its_name(world):
    """그래프에 없는 노드의 벡터에도 이름이 없으면 되살리면서 함께 쓴다."""
    _lose_names(world)
    _graph_missing(world)
    [action] = _plan(world).public()["repairs"]
    assert (action["classes"], action["writes"]) == (["graph_missing"], ["graph", "vector"])
    assert _apply(world, _plan(world))["ok"]
    assert _hits(world.audit()) == {}


def test_embeddings_are_made_in_batches_before_the_lock(world, monkeypatch, caplog):
    """묶음마다 요청 하나이고 그동안 쓰기 잠금이 없다. 쉬는 것은 요청과 요청 사이뿐이다."""
    monkeypatch.setattr(repair, "_EMBED_BATCH", 2)
    _lose_names(world, *NAMED[:3])
    plan = _plan(world)
    naps: list[float] = []
    calls = _watch(monkeypatch, seen=lambda: world.run("graph", "UPDATE packs SET status = status"))
    monkeypatch.setattr(repair.time, "sleep", naps.append)
    with caplog.at_level(logging.INFO):
        out = _apply(world, plan, pause=1.5)
    assert out["ok"] and out["repaired"] == NAMED[:3]
    assert ([len(texts) for texts in calls], naps) == ([2, 1], [1.5])
    for node_id in NAMED[:3]:  # 벡터가 다른 행의 것과 바뀌지 않는다.
        [(raw, text)] = world.run("graph", f"SELECT embedding, document FROM {VEC} WHERE node_id = ?", (node_id,))
        assert struct.unpack("4f", raw) == pytest.approx(_embed([text])[0])
    assert [(event["phase"], event["repaired"]) for event in _events(caplog)] == [
        ("start", 0), ("batch", 2), ("batch", 3), ("completed", 3)]


def test_rows_without_an_embedding_do_not_ask_the_server(world, monkeypatch):
    """임베딩이 필요 없는 수리는 요청도 쉼도 없다."""
    monkeypatch.setattr(repair, "_EMBED_BATCH", 1)
    _document_space(world)
    _reindex(world)
    _lose_names(world, NAMED[0])
    calls, naps = _watch(monkeypatch), []
    monkeypatch.setattr(repair.time, "sleep", naps.append)
    assert _apply(world, _plan(world), pause=1)["ok"]
    assert (len(calls), naps) == (1, [])


def test_one_text_that_cannot_be_embedded_leaves_only_its_row(world, monkeypatch):
    """묶음이 실패하면 한 건씩 다시 한다. 안 되는 행은 옛 벡터가 남고, 다시 실행하면 그 행만 한다."""
    _lose_names(world, *NAMED)
    bad, plan = NAMED[1], _plan(world)
    before = _embedding(world, bad)
    with monkeypatch.context() as patched:
        _watch(patched, fails=lambda texts, _call: any("가산 1" in text for text in texts))
        out = _apply(world, plan)
    assert (out["ok"], out["failed"]) == (False, [{"id": bad, "reason": "error: RuntimeError"}])
    assert out["repaired"] == [NAMED[0], *NAMED[2:]] and out["remaining"] == [bad]
    assert _embedding(world, bad) == before and SECRET not in json.dumps(out)
    calls = _watch(monkeypatch)
    out = _apply(world, _plan(world))
    assert (out["ok"], out["repaired"], [len(texts) for texts in calls]) == (True, [bad], [1])


def test_a_refused_text_does_not_stop_the_other_rows_of_a_single_server(world, monkeypatch):
    """원격 하나이고 폴백이 없는 배치. 거부된 글 뒤에 서버를 건너뛰는 기간이 다른 행을 막지 않는다."""
    from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction

    asked: list[int] = []

    def server(texts):
        asked.append(len(texts))
        if any("가산 1" in text for text in texts):
            raise RuntimeError(SECRET)
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    def no_fallback(texts):
        raise RuntimeError("no fallback")

    monkeypatch.setattr(repair, "_EMBED_BATCH", 3)
    _lose_names(world, *NAMED)
    plan = _plan(world)
    world.open()
    graph, docs, vec, sql = world.stores
    vec._ef = ResilientEmbeddingFunction(primary=[server], fallback=no_fallback, health_ttl=1000)
    out = repair.apply(world.settings, world.principal, SimpleNamespace(graph=graph, doc=docs, vector=vec, sql=sql),
                       plan, plan_sha256=plan.sha256, backup_to=str(world.backups))
    world.close()
    assert out["failed"] == [{"id": NAMED[1], "reason": "error: RuntimeError"}]
    assert out["repaired"] == [NAMED[0], *NAMED[2:]]
    assert asked == [3, 1, 1, 1, 1, 1, 1], "묶음, 확인, 한 건씩 셋과 거부된 뒤의 확인, 다음 묶음"


def test_a_server_that_stops_between_single_texts_is_not_asked_again(world, monkeypatch):
    """한 건씩 다시 하는 중에 멈추면 남은 글마다 시간 초과를 기다리지 않는다. 앞의 벡터는 쓴다."""
    _lose_names(world, *NAMED)
    plan = _plan(world)
    with monkeypatch.context() as patched:
        calls = _watch(patched, fails=lambda _texts, call: call not in (2, 3))
        out = _apply(world, plan)
    assert out["repaired"] == NAMED[:1]
    assert out["failed"] == [{"id": node_id, "reason": "embedding_unavailable"} for node_id in NAMED[1:]]
    assert [len(texts) for texts in calls] == [4, 1, 1, 1, 1], "묶음, 확인, 한 건씩 둘, 확인"


def test_a_server_that_stops_is_not_asked_for_every_row(world, monkeypatch):
    """서버가 멈추면 앞의 행은 고쳐져 있고 남은 행은 그대로다. 임베딩이 필요 없는 수리는 끝까지 한다."""
    monkeypatch.setattr(repair, "_EMBED_BATCH", 1)
    _lose_names(world, *NAMED[:3])
    _document_space(world)  # NAMED[3]은 문서만 지운다.
    _reindex(world)
    plan = _plan(world)
    left = NAMED[1:3]
    before = {node_id: _embedding(world, node_id) for node_id in left}
    with monkeypatch.context() as patched:
        calls = _watch(patched, fails=lambda _texts, call: call > 1)
        out = _apply(world, plan)
    assert out["repaired"] == [NAMED[0], NAMED[3]] and out["remaining"] == left
    assert out["failed"] == [{"id": node_id, "reason": "embedding_unavailable"} for node_id in left]
    assert len(calls) == 3, "실패한 요청과 서버가 답하는지 본 요청까지다"
    assert {node_id: _embedding(world, node_id) for node_id in left} == before
    out = _apply(world, _plan(world))
    assert (out["ok"], out["repaired"]) == (True, left)
    assert _hits(world.audit()) == {}


# ---------------------------------------------------------------------------
# 목록으로 다시 만드는 벡터 (#967)
# ---------------------------------------------------------------------------

SHARED = f"{A}-src"  # 노드와 원문이 함께 있는 id
STALE = struct.pack("4f", 0, 1, 0, 0)


def _stale(world: World, *node_ids: str) -> dict[str, str]:
    """글은 그대로이고 임베딩만 나쁜 행. 그 행들의 목록을 돌려준다."""
    for node_id in node_ids:
        world.run("graph", f"UPDATE {VEC} SET embedding = ? WHERE node_id = ?", (STALE, node_id))
    return dict.fromkeys(node_ids, hashlib.sha256(STALE).hexdigest())


def _listed(world: World, rebuild: dict[str, str]) -> repair.Plan:
    return repair.plan(world.settings, world.principal, None, rebuild=rebuild)


def _apply_with(world: World, plan: repair.Plan, embed: Any) -> dict[str, Any]:
    """저장소의 임베딩 함수를 ``embed``로 바꾸고 적용한다."""
    world.open()
    graph, docs, vec, sql = world.stores
    vec._ef = embed
    try:
        return repair.apply(world.settings, world.principal, SimpleNamespace(graph=graph, doc=docs, vector=vec, sql=sql),
                            plan, plan_sha256=plan.sha256, backup_to=str(world.backups))
    finally:
        world.close()


def test_listed_rows_get_a_new_vector_and_nothing_else_changes(world):
    """노드, 원문, 둘이 함께 있는 id의 임베딩만 저장된 글로 다시 만든다. 나머지는 바이트까지 그대로다."""
    healthy = {node_id: _embedding(world, node_id) for node_id in (NODE, RAW, SHARED)}
    rebuild = _stale(world, *healthy)
    assert _plan(world).actions == [], "진단은 이 행을 모른다"
    tables = ("graph_nodes", "graph_edges", "doc_nodes", "doc_sources", bm25.DOCS, f"{bm25.FTS}_data", f"{bm25.FTS}_docsize")

    def rows() -> dict[str, list[tuple]]:
        out = {table: world.run("graph", f"SELECT rowid, * FROM {table} ORDER BY rowid") for table in tables}
        out[VEC] = world.run("graph", f"SELECT * FROM {VEC} WHERE node_id NOT IN (?, ?, ?) ORDER BY node_id", tuple(healthy))
        return out

    before = rows()
    plan = _listed(world, rebuild)
    out = plan.public()
    assert out["scope"] == {"all": True, "rebuild_vectors": 3} and out["skipped"] == []
    assert {action["id"]: (action["classes"], action["writes"], action["owner"]) for action in out["repairs"]} == dict.fromkeys(
        rebuild, (["vector_rebuild"], ["vector"], A))
    out = _apply(world, plan)
    assert (out["ok"], out["repaired"], out["remaining"]) == (True, sorted(rebuild), []), out
    assert rows() == before
    for node_id, old in healthy.items():
        [(raw, text)] = world.run("graph", f"SELECT embedding, document FROM {VEC} WHERE node_id = ?", (node_id,))
        assert struct.unpack("4f", raw) == pytest.approx(_embed([text])[0]), node_id
        assert _parsed({VEC: [_embedding(world, node_id)]}) == _parsed({VEC: [old]}), node_id
    # 같은 목록으로 다시 하면 할 일이 없다.
    again = _listed(world, rebuild)
    assert again.actions == [] and _skipped(again) == dict.fromkeys(rebuild, "vector_changed")


def _no_pack(world: World) -> None:
    world.set_vector_owner(NODE, "")
    world.set_vector_metadata_owner(NODE, None)


def _version_row(world: World) -> None:
    assert admin.install_apply(world.settings)["result"] == "installed"
    world.admin.record(batch(law_item(body="body"), pack=A))
    [row] = world.run("vec", f"SELECT metadata, document, embedding FROM {VEC} WHERE node_id = ?", (NODE,))
    world.run("vec", f"INSERT INTO {VEC}(node_id, pack_id, metadata, document, embedding) "
                     "VALUES ('law:L:art3', ?, ?, ?, ?)", (A, *row))


LISTED_SKIPS = {
    "changed": (lambda w: w.run("graph", f"UPDATE {VEC} SET embedding = ? WHERE node_id = ?",
                                (struct.pack("4f", 0, 0, 1, 0), NODE)), NODE, "vector_changed"),
    "no_vector": (lambda w: _drop_vector(w, NODE), NODE, "vector_changed"),
    "unknown_id": (lambda w: None, "nowhere", "vector_changed"),
    "no_text": (DEFECTS["vector_orphan"][0], RAW, "vector_orphan"),
    "no_pack": (_no_pack, NODE, "row_without_pack"),
    "version_owned": (_version_row, "law:L:art3", "version_owned"),
    "bm25_stale": (lambda w: _document_type(w), NODE, "bm25_stale"),
}


@pytest.mark.parametrize("name", LISTED_SKIPS)
def test_listed_rows_that_cannot_be_rebuilt_keep_their_vector_and_tell_why(world, name):
    change, node_id, reason = LISTED_SKIPS[name]
    good = f"{A}-e0"
    rebuild = _stale(world, NODE, RAW, good) | {node_id: hashlib.sha256(STALE).hexdigest()}
    change(world)
    before = _dump(world, without=good)
    plan = _listed(world, {key: sha for key, sha in rebuild.items() if key in (node_id, good)})
    assert _skipped(plan) == {node_id: reason}
    assert plan.skipped[0]["classes"][-1] == "vector_rebuild"
    assert _apply(world, plan)["repaired"] == [good]
    assert _dump(world, without=good) == before


@pytest.mark.parametrize("damage, writes", [(_vector_owner, ["vector"]), (_document_space, ["other_space_documents", "vector"])])
def test_a_listed_row_with_another_damage_is_repaired_at_once(world, damage, writes):
    """지문이 같으면 벡터도 다시 만든다. 다르면 새로 쓴 벡터를 덮어쓰지 않게 그 id를 통째로 건너뛴다."""
    rebuild = _stale(world, NODE)
    damage(world)
    _reindex(world)
    [plain] = _plan(world).public()["repairs"]
    other = _listed(world, {NODE: "0" * 64})
    assert other.actions == [] and _skipped(other) == {NODE: "vector_changed"}
    plan = _listed(world, rebuild)
    [action] = plan.public()["repairs"]
    assert action == plain | {"classes": [*plain["classes"], "vector_rebuild"], "writes": writes}
    out = _apply(world, plan)
    assert out["ok"] and _hits(world.audit()) == {}, out
    [(raw, text)] = world.run("graph", f"SELECT embedding, document FROM {VEC} WHERE node_id = ?", (NODE,))
    assert struct.unpack("4f", raw) == pytest.approx(_embed([text])[0])


def test_the_local_fallback_never_makes_a_listed_vector(world):
    """확인한 뒤에 원격이 멈춰도 폴백을 부르지 않는다. 목록을 주지 않은 수리는 앞처럼 폴백으로 끝낸다."""
    from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction

    made: list[int] = []
    answers = [_embed]

    def remote(texts):
        if not answers:
            raise RuntimeError(SECRET)
        return answers.pop()(texts)

    def fallback(texts):
        made.append(len(texts))
        return _embed(texts)

    rebuild = _stale(world, NODE, RAW)
    before = _dump(world)
    out = _apply_with(world, _listed(world, rebuild), ResilientEmbeddingFunction(primary=[remote], fallback=fallback))
    assert out["failed"] == [{"id": node_id, "reason": "embedding_unavailable"} for node_id in sorted(rebuild)]
    assert (out["ok"], out["repaired"], out["remaining"], made) == (False, [], sorted(rebuild), [])
    assert _dump(world) == before and SECRET not in json.dumps(out, ensure_ascii=False)
    _lose_names(world)
    out = _apply_with(world, _plan(world), ResilientEmbeddingFunction(primary=[remote], fallback=fallback))
    assert (out["ok"], out["repaired"], made) == (True, [NODE], [1])


def test_the_embedding_of_these_tests_always_moves_with_the_tail():
    """소유자 id는 실행마다 새로 생긴다. 어느 id여도 글을 끝까지 읽는 서버를 자르는 서버로 보지 않는다(#1422)."""
    texts = [f"pa e0 Entity 가산 0 owner id user_{i:012x}" for i in range(20_000)]
    texts += [("가" * size) for size in (1, 2, 999, 1000, 1001, 5000, 9000, 10_499)]
    assert [text for text in texts if not reads_to_the_end(_embed, FakeTokenizer(), text)] == []
    assert not all(reads_to_the_end(_hash_embed, FakeTokenizer(), text) for text in texts), "해시만으로는 뒤집히는 id가 있다"


def _down(_texts):
    raise RuntimeError(SECRET)


@pytest.mark.parametrize("bad", [
    lambda texts: _embed([text[:5] for text in texts]), lambda texts: [[0.0] * 4 for _ in texts],
    lambda texts: [[float("nan")] * 4 for _ in texts], _down, lambda texts: [[1.0, 0, 0, 0], [0, 1e-12, 0, 0]]],
    ids=["cuts", "zero", "nan", "down", "tiny"])
def test_every_remote_must_read_a_long_text_to_its_end(world, bad):
    """앞부분만 읽는 원격이 하나라도 있으면 아무것도 바꾸지 않는다. 잘린 벡터를 잘린 벡터로 바꾸게 된다."""
    from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction

    plan = _listed(world, _stale(world, NODE, RAW))
    before = _dump(world)
    with pytest.raises(admin.AdminError, match="remote_not_verified") as refused:
        _apply_with(world, plan, ResilientEmbeddingFunction(primary=[_embed, bad], fallback=_embed))
    told = json.dumps(refused.value.payload(), ensure_ascii=False)
    assert "server 1 " in told and SECRET not in told
    assert _dump(world) == before and list(world.backups.iterdir()) == []


def test_vectors_are_not_made_again_without_a_remote_server(world):
    """원격이 없는 설정이다(#1443). 로컬 모델은 긴 글을 창으로 나눠 합친 근사만 만든다."""
    from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction

    plan = _listed(world, _stale(world, NODE, RAW))
    before = _dump(world)
    with pytest.raises(admin.AdminError, match="remote_not_verified") as refused:
        _apply_with(world, plan, ResilientEmbeddingFunction(primary=[], fallback=_embed))
    assert "OPENAI_API_BASE" in json.dumps(refused.value.payload())
    assert _dump(world) == before and list(world.backups.iterdir()) == []


@pytest.mark.parametrize("most", [300, 511, 520, None])
def test_the_text_with_the_most_tokens_is_the_one_that_is_read_to_its_end(world, most):
    """글자가 가장 많은 글이 아니라 토큰이 가장 많은 글로 본다. 잘린 벡터를 고쳤다고 하지 않고, 옳은 원격은 받는다."""
    texts = {RAW: "앞 " * 200 + "뒤 " * 600, SHARED: "글자만많은낱말" * 1200}
    assert len(texts[SHARED]) > len(texts[RAW])
    for node_id, text in texts.items():
        world.run("docs", "UPDATE doc_sources SET text = ? WHERE source_id = ?", (text, node_id))
        world.run("vec", f"UPDATE {VEC} SET document = ? WHERE node_id = ?", (text, node_id))
    _reindex(world)
    rebuild = _stale(world, *texts)
    before = _dump(world)

    def embed(asked):
        return _word_embed(asked, most)

    if most is None:
        assert _apply_with(world, _listed(world, rebuild), embed)["repaired"] == sorted(texts)
        [(raw,)] = world.run("vec", f"SELECT embedding FROM {VEC} WHERE node_id = ?", (RAW,))
        assert struct.unpack("4f", raw) == pytest.approx(_word_embed([texts[RAW]])[0])
        return
    with pytest.raises(admin.AdminError) as refused:
        _apply_with(world, _listed(world, rebuild), embed)
    assert refused.value.payload()["error"] == "remote_not_verified" and RAW in json.dumps(refused.value.payload())
    assert _dump(world) == before and list(world.backups.iterdir()) == []


def test_a_row_outside_the_list_is_checked_too(world):
    """목록에 없는 어긋난 행의 벡터도 이 실행이 원격으로 만든다."""
    text = "앞 " * 200 + "뒤 " * 600
    world.run("docs", "UPDATE doc_sources SET text = ? WHERE source_id = ?", (text, RAW))  # 벡터의 글과 다르다.
    _reindex(world)
    plan = _listed(world, _stale(world, NODE))
    assert {row["id"]: row["classes"] for row in plan.public()["repairs"]} == {
        NODE: ["vector_rebuild"], RAW: ["vector_text_differs"]}
    before = _dump(world)
    with pytest.raises(admin.AdminError) as refused:
        _apply_with(world, plan, lambda texts: _word_embed(texts, 511))
    assert RAW in json.dumps(refused.value.payload()) and _dump(world) == before


def _no_vocabulary(_path):
    raise TokenizerError("폴백 모델의 어휘를 읽지 못했다")


@pytest.mark.parametrize("text, tokenizer", [("앞 " * 4000, FakeTokenizer), ("세지못함", FakeTokenizer), ("앞", _no_vocabulary)],
                         ids=["over_the_limit", "not_counted", "no_vocabulary"])
def test_a_text_that_cannot_be_checked_stops_the_repair(world, monkeypatch, text, tokenizer):
    monkeypatch.setattr(repair, "Tokenizer", tokenizer)
    monkeypatch.setattr(repair, "REMOTE_LIMIT", 4001)
    world.run("docs", "UPDATE doc_sources SET text = ? WHERE source_id = ?", (text, RAW))
    world.run("vec", f"UPDATE {VEC} SET document = ? WHERE node_id = ?", (text, RAW))
    rebuild = _stale(world, NODE, RAW)
    before = _dump(world)
    with pytest.raises(admin.AdminError, match="remote_not_verified"):
        _apply_with(world, _listed(world, rebuild), lambda _texts: pytest.fail("a server was asked"))
    assert _dump(world) == before and list(world.backups.iterdir()) == []


@pytest.mark.parametrize("value", [0.0, float("nan")])
def test_one_unusable_window_leaves_the_old_vector(world, monkeypatch, value):
    """창 하나의 답이 쓸 수 없으면 나머지 창만 담은 벡터를 만들지 않는다."""
    from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction

    monkeypatch.setattr(repair, "REMOTE_LIMIT", 5000)  # 창마다의 토큰은 한도 안이고 글 전체는 넘는다.
    text = "뒤 " * 600 + "앞 " * 3900 + "뒤 " * 2000
    world.run("docs", "UPDATE doc_sources SET text = ? WHERE source_id = ?", (text, RAW))
    world.run("vec", f"UPDATE {VEC} SET document = ? WHERE node_id = ?", (text, RAW))
    rebuild = _stale(world, NODE, RAW)
    before = _dump(world, without=NODE)

    def embed(texts):
        return [[value] * 4 if part == text[9000:] else _word_embed([part])[0] for part in texts]

    out = _apply_with(world, _listed(world, rebuild), ResilientEmbeddingFunction(primary=[embed], fallback=_down))
    assert (out["repaired"], out["failed"]) == ([NODE], [{"id": RAW, "reason": "unusable_vector"}])
    assert _dump(world, without=NODE) == before


def test_a_plan_without_a_listed_row_does_not_ask_the_remotes(world):
    _document_space(world)
    _reindex(world)
    out = _apply_with(world, _listed(world, {"nowhere": "0" * 64}), _down)
    assert (out["ok"], out["repaired"]) == (True, [NODE])


@pytest.mark.parametrize("value", [0.0, float("nan"), float("inf")])
def test_a_vector_that_cannot_be_searched_is_not_written(world, monkeypatch, value):
    rebuild = _stale(world, NODE, RAW)
    before = _dump(world, without=RAW)

    def embed(texts):
        return [[value] * 4 if text.startswith(f"{A} e3") else _embed([text])[0] for text in texts]

    plan = _listed(world, rebuild)
    monkeypatch.setattr(repair, "_require_whole_readers", lambda *_a: None)
    out = _apply_with(world, plan, embed)
    assert out["failed"] == [{"id": NODE, "reason": "unusable_vector"}]
    assert (out["repaired"], out["remaining"]) == ([RAW], [NODE]) and _dump(world, without=RAW) == before


def test_a_server_that_answers_only_unusable_vectors_is_not_a_stopped_server(world, monkeypatch):
    rebuild = _stale(world, NODE, RAW)
    before = _dump(world)
    plan = _listed(world, rebuild)
    monkeypatch.setattr(repair, "_require_whole_readers", lambda *_a: None)
    out = _apply_with(world, plan, lambda texts: [[0.0] * 4 for _ in texts])
    assert out["failed"] == [{"id": key, "reason": "unusable_vector"} for key in sorted((NODE, RAW))]
    assert _dump(world) == before


def test_an_accepted_row_that_failed_is_still_left(world, monkeypatch):
    """소유를 확인해 준 id도 실패하면 남은 것으로 나온다. 끝난 id의 확인은 다시 묻지 않는다."""
    _document_owner(world)
    world.run("graph", "UPDATE graph_edges SET to_id = ? WHERE from_id = ?", (NODE, f"{B}-e0"))
    rebuild = _stale(world, NODE)
    assert _skipped(_plan(world)) == {NODE: "no_owner_basis"}

    def planned() -> repair.Plan:
        return repair.plan(world.settings, world.principal, None, accept=frozenset({NODE}), rebuild=rebuild)

    with monkeypatch.context() as patched:
        _watch(patched, fails=lambda _texts, _call: True)
        out = _apply(world, planned())
    assert (out["ok"], out["repaired"], out["remaining"]) == (False, [], [NODE])
    out = _apply(world, planned())
    assert (out["ok"], out["repaired"], out["remaining"]) == (True, [NODE], [])


def test_the_list_is_a_part_of_the_approved_plan(world):
    """목록이 다르면 할 일이 같아도 지문이 다르다. 목록이 없으면 지문은 앞의 식 그대로다."""
    _vector_text(world, SHARED)
    rebuild = _stale(world, NODE)
    plain, listed = _plan(world), _listed(world, rebuild)
    more = _listed(world, rebuild | {"nowhere": "0" * 64})
    assert more.fingerprints == listed.fingerprints
    assert len({plain.sha256, listed.sha256, more.sha256}) == 3
    assert plain.sha256 == repair._digest(plain.fingerprints) and plain.public()["scope"] == {"all": True}
    assert _listed(world, {}).public() == plain.public()
    with pytest.raises(admin.AdminError, match="plan_changed"):
        _apply(world, more, sha=listed.sha256)


def test_the_same_list_finishes_a_repair_that_stopped(world, monkeypatch):
    monkeypatch.setattr(repair, "_EMBED_BATCH", 1)
    rebuild = _stale(world, *NAMED[:3])
    with monkeypatch.context() as patched:
        _watch(patched, fails=lambda _texts, call: call > 1)
        out = _apply(world, _listed(world, rebuild))
    assert (out["repaired"], out["remaining"]) == (NAMED[:1], NAMED[1:3])
    with monkeypatch.context() as patched:
        calls = _watch(patched)
        out = _apply(world, _listed(world, rebuild))
    assert (out["ok"], out["repaired"], [len(texts) for texts in calls]) == (True, NAMED[1:3], [1, 1])


def test_a_new_vector_that_equals_the_old_one_is_not_left_over(world):
    """잘리지 않은 행을 목록에 넣어도 끝난 행이 남은 것으로 나오지 않는다. 같은 벡터였다고 알린다."""
    sha = hashlib.sha256(world.run("graph", f"SELECT embedding FROM {VEC} WHERE node_id = ?", (NODE,))[0][0]).hexdigest()
    out = _apply(world, _listed(world, {NODE: sha}))
    assert (out["ok"], out["repaired"], out["remaining"], out["same_vectors"]) == (True, [NODE], [], [NODE])
    out = _apply(world, _listed(world, _stale(world, NODE)))
    assert (out["repaired"], out["same_vectors"]) == ([NODE], [])
    _vector_text(world, NODE)
    assert "same_vectors" not in _apply(world, _plan(world))


def test_a_listed_vector_that_changes_after_the_plan_is_kept(world, monkeypatch):
    """임베딩하는 동안 다른 쓰기가 벡터를 새로 썼다."""
    newer = struct.pack("4f", 0, 0, 1, 0)
    rebuild = _stale(world, NODE)
    plan = _listed(world, rebuild)
    _watch(monkeypatch, seen=lambda: world.run("graph", f"UPDATE {VEC} SET embedding = ? WHERE node_id = ?", (newer, NODE)))
    out = _apply(world, plan)
    assert (out["failed"], out["remaining"]) == ([{"id": NODE, "reason": "changed"}], [])
    assert newer in _embedding(world, NODE)


def _list_file(world: World, text: str | bytes) -> str:
    path = world.backups.parent / "cut.jsonl"
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return str(path)


GOOD_LINE = json.dumps({"id": NODE, "vector_sha": "a" * 64})


def test_the_list_reads_two_fields_of_each_line(world):
    lines = [json.dumps({"id": "가\u2028나", "vector_sha": "b" * 64, "class": "cut", "new_vector": 1}, ensure_ascii=False)]
    path = _list_file(world, "\n".join([GOOD_LINE, "", *lines, GOOD_LINE, "  "]) + "\r\n")
    assert repair.read_rebuild_list(path) == {NODE: "a" * 64, "가\u2028나": "b" * 64}


@pytest.mark.parametrize("bad, line", [
    ("{", 2), ("[1]", 2), ("1", 2), (json.dumps({"id": SECRET}), 2), (json.dumps({"vector_sha": "a" * 64}), 2),
    (json.dumps({"id": "", "vector_sha": "a" * 64}), 2), (json.dumps({"id": 3, "vector_sha": "a" * 64}), 2),
    (json.dumps({"id": SECRET, "vector_sha": "A" * 64}), 2), (json.dumps({"id": SECRET, "vector_sha": "a" * 63}), 2),
    (json.dumps({"id": SECRET, "vector_sha": "a" * 64 + "\n"}), 2), (json.dumps({"id": SECRET, "vector_sha": None}), 2),
    (json.dumps({"id": NODE, "vector_sha": "b" * 64}), 2), (json.dumps({"id": SECRET + "\ud800", "vector_sha": "a" * 64}), 2),
    (GOOD_LINE[:-1] + ', "same": NaN}', 2), (GOOD_LINE[:-1] + ', "same": -Infinity}', 2),
    (GOOD_LINE[:-1] + ', "vector_sha": "' + "a" * 64 + '"}', 2),
])
def test_a_list_with_one_bad_line_is_refused_before_the_store_is_read(world, monkeypatch, bad, line):
    from opencrab import auth, cli

    monkeypatch.setattr(auth, "require_local_principal", lambda *_a, **_k: pytest.fail("the store was read"))
    refused = CliRunner().invoke(cli.main, ["packs", "repair-rows", "--all", "--rebuild-vectors",
                                            _list_file(world, f"{GOOD_LINE}\n{bad}\n{GOOD_LINE}\n")])
    assert refused.exit_code == 1, refused.output
    out = json.loads(refused.stdout)
    assert out["error"] == "invalid_rebuild_list" and f"line {line} " in json.dumps(out)
    assert SECRET not in json.dumps(out, ensure_ascii=False) and NODE not in json.dumps(out)


def test_an_empty_or_unreadable_list_and_a_list_with_one_pack_are_refused(world):
    for text in ("", "\n \n", b"\xff\xfe"):
        refused = _cli(world, "--all", "--rebuild-vectors", _list_file(world, text))
        assert (refused.exit_code, json.loads(refused.stdout)["error"]) == (1, "invalid_rebuild_list"), refused.output
    path = _list_file(world, GOOD_LINE)
    assert _cli(world, A, "--rebuild-vectors", path).exit_code == 2
    assert _cli(world, "--all", "--rebuild-vectors", path + ".none").exit_code == 2


def _word_embed(texts: list[str], most: int | None = None) -> list[list[float]]:
    """낱말마다 고정 벡터를 두고 평균한다. ``most``를 주면 옛 폴백처럼 앞의 낱말만 읽는다."""
    fixed = {"앞": (1.0, 0.0, 0.0, 0.0), "뒤": (0.0, 1.0, 0.0, 0.0)}
    vectors = []
    for text in texts:
        words = Counter(text.split()[:most])
        parts = [(count, fixed.get(word) or _hash_embed([word])[0]) for word, count in words.items()]
        total = [sum(count * vector[axis] for count, vector in parts) for axis in range(4)]
        norm = sum(value * value for value in total) ** 0.5
        vectors.append([value / norm for value in total])
    return vectors


def test_the_diagnosis_finds_no_cut_vector_after_the_repair(world, tmp_path, monkeypatch):
    """진단, 목록, 수리, 진단을 차례로 돌린다(#967). 노드 하나와 원문 하나가 잘려 있다."""
    from opencrab.pack.source_writer import write_source
    from opencrab.stores import factory
    from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction
    from scripts import find_truncated_vectors as tool

    def old(texts):
        return _word_embed(texts, tool.LIMIT - 1)

    monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda _settings: old)
    long, source, node = "앞 " * 900 + "뒤 " * 900, f"{A}-long", f"{A}-long-node"
    world.open()
    ctx = world.ctx
    with principal_scope(world.principal):
        ctx["builder"].add_node("concept", "Entity", node, {"name": "긴 노드", "entity_type": "other", "description": long},
                                pack_id=A, origin="server")
        write_source(ctx["sql"], ctx["hybrid"], ctx["docs"], ctx["vector"], graph=ctx["graph"], text=long,
                     source_id=source, pack_id=A)
    world.close()
    for node_id, text in world.run("graph", f"SELECT node_id, document FROM {VEC}"):
        world.run("graph", f"UPDATE {VEC} SET embedding = ? WHERE node_id = ?", (struct.pack("4f", *old([text])[0]), node_id))
    model = tmp_path / "m.gguf"
    model.write_bytes(b"x")

    def diagnose(name: str) -> list[dict[str, Any]]:
        copy = tmp_path / f"{name}.db"
        with sqlite3.connect(world.path("vec")) as live, sqlite3.connect(copy) as target:
            live.backup(target)
        live.close()
        target.close()
        source_db = tool.Source(copy, VEC, 4)
        run = tool.Run(tmp_path / name, tool.binding(source_db, "m", "http://host/v1", str(model)))
        assert tool.diagnose(source_db, FakeTokenizer(), tool.Remote(_word_embed, 4), run, say=lambda _line: None)
        run.close()
        source_db.close()
        return [json.loads(line) for line in (tmp_path / name / "rows.jsonl").read_text("utf-8").splitlines()]

    found = diagnose("before")
    assert {row["id"]: row["class"] for row in found} == {node: "cut", source: "cut"}
    path = _list_file(world, "\n".join(json.dumps(row, ensure_ascii=False) for row in found))
    monkeypatch.setattr(factory, "_make_kure_embedding_function",
                        lambda _settings: ResilientEmbeddingFunction(primary=[_word_embed], fallback=old))
    planned = _cli(world, "--all", "--rebuild-vectors", path)
    assert planned.exit_code == 0, planned.output
    done = _cli(world, "--all", "--rebuild-vectors", path, "--apply", "--plan-sha256",
                json.loads(planned.stdout)["plan_sha256"], "--backup-to", str(world.backups))
    assert done.exit_code == 0 and json.loads(done.stdout)["repaired"] == sorted([node, source]), done.output
    assert {row["id"]: row["class"] for row in diagnose("after")} == {node: "normal", source: "normal"}


# ---------------------------------------------------------------------------
# 소유의 근거
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("edges", [(), (B,), (A, B)])
def test_shared_id_without_a_clear_owner_is_reported(world, edges):
    """엣지가 없거나 다른 팩의 엣지가 닿으면 고치지 않는다. 운영자가 확인하면 그래프 소유로 맞춘다."""
    _document_owner(world)
    for pack in edges:
        _own_edge(world, pack)
    plan = _plan(world)
    assert plan.actions == []
    [entry] = plan.skipped
    assert (entry["id"], entry["reason"]) == (NODE, "no_owner_basis")
    assert entry["evidence"] == {"graph": A, "documents": [B], "source": None, "vector": B,
                                 "edges": {pack: 1 for pack in edges}}
    accepted = _plan(world, None, NODE)
    [action] = accepted.public()["repairs"]
    assert (action["owner"], action["basis"], action["replaces_owner"]) == (A, "accepted", [B])
    assert accepted.sha256 != plan.sha256
    assert _apply(world, accepted)["ok"]
    assert {name for name in _hits(world.audit())} <= {"edge_endpoint_owner_differs"}


def test_vector_of_another_pack_without_a_document_needs_a_basis(world):
    _vector_owner(world)
    DEFECTS["document_missing"][0](world)
    _reindex(world)
    assert _skipped(_plan(world)) == {NODE: "no_owner_basis"}


@pytest.mark.parametrize("other", ["source", "vector"])
def test_missing_node_with_rows_of_another_pack_is_not_restored(world, other):
    """그래프에 없는 노드의 원문이나 벡터가 다른 팩의 것이면 문서만 보고 되살리지 않는다."""
    if other == "source":
        world.run("docs", "INSERT INTO doc_sources(source_id, text, metadata, ingested_at) VALUES (?, 'x', ?, '')",
                  (NODE, json.dumps({"pack_id": B})))
    else:
        _vector_owner(world)
    _graph_missing(world)
    assert _skipped(_plan(world)) == {NODE: "no_owner_basis"}


def test_restored_node_without_a_vector_gets_one(world):
    healthy = _values(world)
    world.run("graph", f"DELETE FROM {VEC} WHERE node_id = ?", (NODE,))
    _graph_missing(world)
    [action] = _plan(world).public()["repairs"]
    assert action["writes"] == ["graph", "vector"]
    assert _apply(world, _plan(world))["ok"]
    assert _parsed(_values(world)) == _parsed(healthy)


def test_a_repair_that_only_deletes_does_not_create_a_vector(world):
    """벡터가 없는 노드는 정상이다. 그래프나 문서를 쓰지 않는 수리는 벡터를 만들지 않는다."""
    world.run("graph", f"DELETE FROM {VEC} WHERE node_id = ?", (NODE,))
    _document_space(world)
    _reindex(world)
    [action] = _plan(world).public()["repairs"]
    assert action["writes"] == ["other_space_documents"]


def test_vector_of_a_source_is_kept_when_its_owner_is_right(world):
    """원문이 만든 벡터는 노드의 본문이나 공간으로 바꾸지 않는다."""
    node_id = f"{A}-src"
    healthy = _values(world)
    world.run("docs", "DELETE FROM doc_nodes WHERE node_id = ?", (node_id,))
    _reindex(world)
    [action] = _plan(world).public()["repairs"]
    assert (action["id"], action["writes"]) == (node_id, ["document"])
    assert _apply(world, _plan(world))["ok"]
    assert _parsed(_values(world)) == _parsed(healthy)


def test_the_vector_of_a_shared_id_gets_the_text_of_the_source(world):
    """#1165: 옛 쓰기가 원문의 칸을 노드의 글로 바꿨다. 원문의 글, 값과 메타데이터로 돌린다."""
    node_id = f"{A}-src"
    query = f"SELECT pack_id, document, metadata, embedding FROM {VEC} WHERE node_id = ?"
    before = world.run("graph", query, (node_id,))
    [(other,)] = world.run("graph", f"SELECT embedding FROM {VEC} WHERE node_id = ?", (NODE,))
    assert other != before[0][3]
    world.run("graph", f"UPDATE {VEC} SET document = ?, metadata = ?, embedding = ? WHERE node_id = ?",
              (f"{A} src TextUnit", json.dumps({"pack_id": A, "source": A, "node_id": node_id, "space": "evidence"}),
               other, node_id))
    [action] = _plan(world, A).public()["repairs"]
    assert (action["id"], action["classes"], action["writes"]) == (node_id, ["vector_text_differs"], ["vector"])
    assert _apply(world, _plan(world, A))["ok"]
    [after] = world.run("graph", query, (node_id,))
    assert (after[0], after[1], after[3]) == (before[0][0], before[0][1], before[0][3])
    assert json.loads(after[2]) == json.loads(before[0][2])


def test_the_lost_vector_of_a_source_with_a_node_is_made_from_the_source(world):
    """#1129: 같은 id의 노드가 있어도 원문의 글로 만든다. 노드의 빈칸은 채우지 않는다."""
    node_id = f"{A}-src"
    query = f"SELECT pack_id, document, metadata, embedding FROM {VEC} WHERE node_id = ?"
    before = world.run("graph", query, (node_id,))
    _drop_vector(world, node_id)
    _drop_vector(world, NODE)
    others = _dump(world, without=node_id)
    plan = _plan(world, A)
    [action] = plan.public()["repairs"]
    assert (action["id"], action["classes"], action["basis"], action["writes"]) == (
        node_id, ["vector_missing"], "graph_and_document", ["vector"])
    assert _apply(world, plan)["ok"]
    [after] = world.run("graph", query, (node_id,))
    assert (after[0], after[1], json.loads(after[2]), after[3]) == (
        *before[0][:2], json.loads(before[0][2]), before[0][3])
    assert _dump(world, without=node_id) == others
    out = world.audit(A)
    assert (_hits(out), out["nodes_without_vector"]) == ({}, {"Entity": 1})


def test_a_forked_source_without_a_vector_is_not_repaired(world):
    _drop_vector(world, f"{B}-src")
    world.open()
    fork = world.call("pack_fork", pack_id=B, title="fork")["pack_id"]
    world.close()
    plan = _plan(world)
    assert [action["id"] for action in plan.public()["repairs"]] == [f"{B}-src"] and plan.skipped == []
    assert _apply(world, plan)["ok"]
    out = world.audit(fork)
    assert (_hits(out), out["counts"]["forked_sources_without_vector"]) == ({}, 1)


def test_the_metadata_of_a_loaded_source_is_kept(world):
    """적재기는 파일의 ``source_id``를 두고, 벡터 저장소는 목록을 글로 저장한다. 수리도 같은 값을 만든다."""
    world.open()
    ctx = world.ctx
    meta = {"pack_id": A, "source": A, "source_id": "original-doc", "tags": ["a", "b"], "none": None}
    from opencrab.stores.sql_store import shared_write_unit

    vectors = ctx["vector"].prepare_upsert_vectors(["본문"])
    with shared_write_unit(ctx["sql"]):
        shared = ctx["sql"].shared_file
        shared.validate_pack_writes({A: shared.pack_incarnation(A)})
        ctx["docs"].upsert_source("loaded", "본문", meta)
        ctx["vector"].upsert_precomputed(["본문"], [meta], ["loaded"], vectors)
    world.close()
    query = f"SELECT document, metadata FROM {VEC} WHERE node_id = 'loaded'"
    [(text, raw)] = world.run("graph", query)
    assert json.loads(raw)["tags"] == "['a', 'b']"
    _vector_text(world, "loaded")
    assert _apply(world, _plan(world))["repaired"] == ["loaded"]
    [(again, stored)] = world.run("graph", query)
    assert (again, json.loads(stored)) == (text, json.loads(raw))


def test_the_text_of_a_source_without_a_pack_id_is_reported(world):
    world.run("docs", "UPDATE doc_sources SET metadata = json_set(json_remove(metadata, '$.pack_id'), '$.source', ?) "
                      "WHERE source_id = ?", (A, RAW))
    _vector_text(world, RAW)
    assert _skipped(_plan(world)) == {RAW: "source_without_pack_id"}


def test_the_vectors_of_a_fork_are_not_repaired(world):
    """포크한 노드의 벡터에는 원본의 id가 있다. 어긋난 글로 보지 않는다."""
    world.open()
    fork = world.call("pack_fork", pack_id=B, title="fork")["pack_id"]
    world.close()
    [(node_id,), *_] = world.run(
        "graph", "SELECT node_id FROM graph_nodes WHERE json_extract(properties, '$.pack_id') = ? AND node_type = 'Entity'",
        (fork,))
    [(text,)] = world.run("graph", f"SELECT document FROM {VEC} WHERE node_id = ?", (node_id,))
    assert not text.startswith(node_id)
    out = _plan(world, fork).public()
    assert out["repairs"] == [] == out["skipped"]


def test_blank_source_keeps_its_vector(world):
    """글이 공백뿐인 원문의 벡터도 지우지 않고 소유 팩만 바로잡는다."""
    from opencrab.pack.source_writer import write_source

    blank = f"{A}-blank-" + "x" * 600
    world.open()
    ctx = world.ctx
    with principal_scope(world.principal):
        write_source(ctx["sql"], ctx["hybrid"], ctx["docs"], ctx["vector"], graph=ctx["graph"], text="   ",
                     source_id=blank, pack_id=A)
    world.close()
    healthy = _values(world)
    assert any(row[0] == blank for row in healthy[VEC])
    world.set_vector_owner(blank, B)
    assert _apply(world, _plan(world))["repaired"] == [blank]
    assert _parsed(_values(world)) == _parsed(healthy)


def test_replaced_document_values_are_counted_in_the_plan(world):
    """문서에만 있던 값은 그래프에 맞추면서 없어진다. 계획이 그 수를 알린다. 값과 키는 싣지 않는다.

    다른 공간의 문서가 없으면 #1455 앞의 판에서 본 계획도 그대로 적용한다.
    """
    world.run("docs", "UPDATE doc_nodes SET node_type = 'Topic', properties = json_set(properties, '$.only_here', ?, "
                      "'$.name', 'other') WHERE node_id = ?", (SECRET, NODE))
    _reindex(world)
    plan = _plan(world)
    [action] = plan.public()["repairs"]
    assert action["document_values_replaced"] == 2
    assert SECRET not in json.dumps(action) and "only_here" not in json.dumps(action)
    assert set(action) == {"id", "classes", "writes", "owner", "basis", "document_values_replaced"}
    assert _apply(world, plan, sha=_earlier_sha(world))["ok"]


@pytest.mark.parametrize("target, lost, replaced", [("absent", 3, None), ("kept", 2, None), ("rewritten", 6, 1)])
def test_values_lost_with_documents_of_other_spaces_are_counted_in_the_plan(world, target, lost, replaced):
    """다른 공간에서 지울 문서마다, 수리 뒤 남는 문서에 없거나 값이 다른 속성을 센다(#1455)."""
    if target == "absent":
        _old_row(world, space="resource")
    else:
        _document_space(world)
        world.run("docs", "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
                          "SELECT 'claim', node_id, node_type, properties, updated_at FROM doc_nodes "
                          "WHERE space = 'resource' AND node_id = ?", (NODE,))
        _reindex(world)
        [action] = _plan(world).public()["repairs"]
        assert "other_space_documents" in action["writes"] and "other_space_values_lost" not in action, "사본은 잃을 값이 없다"
        # 남는 문서에도 있는 값은, 그 문서를 그래프로 다시 쓸 때만 없어진다.
        world.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.only_here', ?, '$.empty', NULL) "
                          "WHERE space = 'concept' AND node_id = ?", (SECRET, NODE))
    if target == "rewritten":
        _document_type(world)
    world.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.only_here', ?, '$.name', 'other', "
                      "'$.empty', NULL) WHERE space <> 'concept' AND node_id = ?", (SECRET, NODE))
    _reindex(world)
    approved = _plan(world)
    [action] = approved.public()["repairs"]
    assert (action["other_space_values_lost"], action.get("document_values_replaced")) == (lost, replaced)
    assert SECRET not in json.dumps(approved.public()) and "only_here" not in json.dumps(approved.public())
    world.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.name', 'another') "
                      "WHERE space = 'resource' AND node_id = ?", (NODE,))
    _reindex(world)
    now = _plan(world)
    assert now.public()["repairs"] == [action], "수가 같아도 값이 바뀌면 승인을 다시 받는다"
    before = _dump(world)
    for sha in (approved.sha256, _earlier_sha(world)):  # 뒤의 것은 사라질 값을 말하지 않은 앞 판의 계획이다.
        with pytest.raises(admin.AdminError, match="plan_changed"):
            _apply(world, now, sha=sha)
    assert _dump(world) == before
    assert _apply(world, now)["ok"]
    [(space, raw)] = world.run("docs", "SELECT space, properties FROM doc_nodes WHERE node_id = ?", (NODE,))
    assert space == "concept" and ("only_here" in json.loads(raw)) == (target == "kept")


@pytest.mark.parametrize("raw", ["[1]", '"text"', "3", '{"pack_id": "alpha", "pack_id": "alpha"}'])
def test_document_that_is_not_an_object_does_not_stop_other_repairs(world, raw):
    other = f"{A}-e0"
    _vector_text(world, NODE)
    _vector_text(world, other)
    world.run("docs", "UPDATE doc_nodes SET properties = ? WHERE node_id = ?", (raw, NODE))
    world.run("docs", f"DELETE FROM {bm25.PENDING}")
    plan = _plan(world)
    assert _skipped(plan) == {NODE: "invalid_json"}
    assert [action["id"] for action in plan.public()["repairs"]] == [other]


def test_edge_with_two_owners_is_no_owner_basis(world):
    """SQLite와 Python은 같은 키가 둘인 JSON에서 다른 값을 읽는다. 그런 엣지는 소유의 근거가 아니다."""
    _document_owner(world)
    _own_edge(world, A)
    world.run("graph", "UPDATE graph_edges SET properties = ? WHERE to_id = ?",
              (f'{{"pack_id": "{B}", "pack_id": "{A}"}}', NODE))
    plan = _plan(world)
    assert plan.actions == [] and _skipped(plan) == {NODE: "invalid_json"}


def test_accept_with_a_stale_index_reports_the_index(world):
    _document_owner(world)
    INDEX_FAULTS["length"](world)
    assert _skipped(_plan(world, None, NODE)) == {NODE: "bm25_stale"}


def test_title_anchor_gets_only_its_vector(world):
    """제목 백필 앵커에는 문서와 등록부 행을 만들지 않는다."""
    anchor = anchor_node_id(A)
    _title_anchor(world, A)
    _reindex(world)
    world.set_vector_owner(anchor, B)
    [action] = _plan(world, None, anchor).public()["repairs"]
    assert (action["id"], action["writes"]) == (anchor, ["vector"])
    assert _apply(world, _plan(world, None, anchor))["ok"]
    assert _hits(world.audit()) == {}
    assert world.run("graph", "SELECT count(*) FROM doc_nodes WHERE node_id = ?", (anchor,)) == [(0,)]


def test_accept_needs_an_owner_conflict(world):
    with pytest.raises(admin.AdminError, match="accept_not_applicable"):
        _plan(world, None, NODE)


def test_leftover_document_of_another_pack_needs_a_basis(world):
    """다른 공간에 남은 문서도 다른 팩의 것이면 그냥 지우지 않는다."""
    _document_space(world)
    world.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.pack_id', ?) "
                      "WHERE node_id = ? AND space = 'resource'", (B, NODE))
    _reindex(world)
    assert _skipped(_plan(world)) == {NODE: "no_owner_basis"}
    assert _apply(world, _plan(world, None, NODE))["ok"]
    assert _hits(world.audit()) == {}


# ---------------------------------------------------------------------------
# 고치지 않는 행
# ---------------------------------------------------------------------------


def _with_source(world: World) -> None:
    world.run("docs", "INSERT INTO doc_sources(source_id, text, metadata, ingested_at) VALUES (?, 'x', ?, '')",
              (NODE, json.dumps({"pack_id": B})))
    _document_type(world)
    _reindex(world)


def _two_documents(world: World) -> None:
    _document_space(world)
    _reindex(world)
    _graph_missing(world)


def _bad_type(world: World) -> None:
    _graph_missing(world)
    world.run("docs", "UPDATE doc_nodes SET node_type = 'NoSuchType' WHERE node_id = ?", (NODE,))
    _reindex(world)


def _tag_only_source(world: World) -> None:
    _vector_owner_of_source(world)
    world.run("docs", "UPDATE doc_sources SET metadata = json_object('source', ?) WHERE source_id = ?", (A, RAW))


def _other_user(world: World) -> None:
    from opencrab.auth import create_user

    world.open()
    other = create_user(world.stores[3], "someone")
    world.close()
    world.run("sql", "UPDATE packs SET owner_id = ? WHERE pack_id = ?", (other, B))


SKIPS = {
    "source_owner_differs": (_with_source, NODE),
    "ambiguous_document": (_two_documents, NODE),
    "rejected": (_bad_type, NODE),
    "source_without_pack_id": (_tag_only_source, RAW),
    "bm25_stale": (_document_type, NODE),
    "pack_not_writable": (lambda w: (_vector_owner(w), w.run(
        "sql", "UPDATE packs SET status = 'partial' WHERE pack_id = ?", (B,))), NODE),
    "pack_of_another_user": (lambda w: (_vector_owner(w), _other_user(w)), NODE),
    "pack_being_deleted": (lambda w: (_vector_owner(w), w.run(
        "sql", "INSERT INTO pack_delete_operations(operation_id, pack_id, incarnation, state) "
               "SELECT 'op', pack_id, incarnation, 'pending' FROM packs WHERE pack_id = ?", (B,))), NODE),
    "row_without_pack": (lambda w: (w.run(
        "docs", "UPDATE doc_nodes SET properties = json_remove(properties, '$.pack_id') WHERE node_id = ?", (NODE,)),
        _reindex(w)), NODE),
    "graph_without_space": (lambda w: w.run(
        "graph", "UPDATE graph_nodes SET space_id = NULL WHERE node_id = ?", (NODE,)), NODE),
}


@pytest.mark.parametrize("reason", SKIPS)
def test_rows_without_a_safe_repair_are_reported_and_kept(world, reason):
    inject, node_id = SKIPS[reason]
    inject(world)
    before = _dump(world)
    plan = _plan(world)
    reason = "pack_not_writable" if reason.startswith("pack_") else reason
    assert plan.actions == [] and _skipped(plan) == {node_id: reason}
    out = _apply(world, plan)
    assert out["ok"] is True and out["repaired"] == [] and _dump(world) == before


INDEX_FAULTS = {
    "pending": lambda w: w.run("docs", f"INSERT INTO {bm25.PENDING}(space, node_id) VALUES ('concept', ?)", (NODE,)),
    "leftover_mapping": lambda w: w.run(
        "docs", f"INSERT INTO {bm25.DOCS}(space, node_id, pack_id, dl, updated_at) VALUES ('resource', ?, '', 0, '')",
        (NODE,)),
    "extra_term": lambda w: w.run(
        "docs", f"INSERT INTO {bm25.FTS}(rowid, tokens) SELECT doc_key, 'extraterm' FROM {bm25.DOCS} WHERE node_id = ?",
        (NODE,)),
    "no_mapping": lambda w: w.run("docs", f"DELETE FROM {bm25.DOCS} WHERE node_id = ?", (NODE,)),
    "owner": lambda w: w.run("docs", f"UPDATE {bm25.DOCS} SET pack_id = ? WHERE node_id = ?", (B, NODE)),
    "length": lambda w: w.run("docs", f"UPDATE {bm25.DOCS} SET dl = dl + 1 WHERE node_id = ?", (NODE,)),
    "terms": lambda w: (w.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.note', 'another-body-text') "
                                      "WHERE node_id = ?", (NODE,)),
                        w.run("docs", f"DELETE FROM {bm25.PENDING}")),
}


@pytest.mark.parametrize("name", INDEX_FAULTS)
def test_stale_index_of_the_document_stops_the_repair(world, name):
    """어긋난 색인 위에 쓰면 확정 전 확인이 옛 어긋남과 새 실패를 가르지 못한다."""
    _vector_text(world, NODE)
    assert _skipped(_plan(world)) == {}
    INDEX_FAULTS[name](world)
    assert _skipped(_plan(world)) == {NODE: "bm25_stale"}


def test_version_owned_rows_are_reported(world):
    assert admin.install_apply(world.settings)["result"] == "installed"
    world.admin.record(batch(law_item(body="body"), pack=A))
    [row] = world.run("vec", f"SELECT metadata, document, embedding FROM {VEC} WHERE node_id = ?", (NODE,))
    world.run("vec", f"INSERT INTO {VEC}(node_id, pack_id, metadata, document, embedding) "
                     "VALUES ('law:L:art3', ?, ?, ?, ?)", (B, *row))
    assert _skipped(_plan(world)) == {"law:L:art3": "version_owned"}


def test_a_version_source_without_a_vector_is_reported(world):
    assert admin.install_apply(world.settings)["result"] == "installed"
    world.admin.record(batch(law_item(body="body"), pack=A))
    [(source_id,)] = world.run("sql", "SELECT source_id FROM content_sources")
    _drop_vector(world, source_id)
    assert _skipped(_plan(world)) == {source_id: "version_owned"}


def test_other_findings_are_counted_only(world):
    _edge_owner(world)
    out = _plan(world).public()
    assert out["repairs"] == out["skipped"] == []
    assert out["not_repaired"] == {"edge_endpoint_owner_differs": 1}


# ---------------------------------------------------------------------------
# 실패와 경쟁
# ---------------------------------------------------------------------------


def _fail_vector(world, monkeypatch):
    """옛 벡터를 지운 뒤 새 벡터 쓰기가 실패한다."""
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    def boom(self, *args, **kwargs):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(SqliteVecStore, "upsert_precomputed", boom)


def _lose_vector(world, monkeypatch):
    """벡터 쓰기가 오류 없이 아무것도 쓰지 않는다."""
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    monkeypatch.setattr(SqliteVecStore, "upsert_precomputed", lambda self, texts, metas, ids, vectors: ids)


def _lose_document(world, monkeypatch):
    """문서 쓰기가 오류 없이 아무것도 쓰지 않는다."""
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    monkeypatch.setattr(LocalSQLDocStore, "upsert_node_doc", lambda self, *_args: "x")


def _after(owner: str, statement: str, *args: str):
    """문서나 그래프의 쓰기가 끝난 뒤 같은 트랜잭션에서 다른 행까지 바뀌는 부작용."""
    def fault(world, monkeypatch):
        from opencrab.stores.local_graph_store import LocalGraphStore
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        store, method = {"document": (LocalSQLDocStore, "upsert_node_doc"), "graph": (LocalGraphStore, "upsert_node")}[owner]
        real = getattr(store, method)

        def write(self, *values):
            out = real(self, *values)
            self._shared.connection().execute(statement, args)
            return out

        monkeypatch.setattr(store, method, write)

    return fault


def _document_lost(world: World) -> None:
    DEFECTS["document_missing"][0](world)
    _reindex(world)


def _deny(target: str):
    """쓰기 전 검사가 거부한다."""
    def fault(world, monkeypatch):
        def refuse(*args, **kwargs):
            raise PermissionError(SECRET)

        monkeypatch.setattr(target, refuse)

    return fault


def _source_without_vector(world: World) -> None:
    """노드의 id로 원문을 더하고 벡터를 지운다."""
    world.run("docs", "INSERT INTO doc_sources(source_id, text, metadata, ingested_at) VALUES (?, 'x', ?, '')",
              (NODE, json.dumps({"pack_id": A})))
    _drop_vector(world, NODE)


_SIDE = "UPDATE {} SET {} WHERE node_id = ?"
FAILURES = {
    "graph_side_effect": (_document_lost, _after("document", _SIDE.format(
        "graph_nodes", "properties = json_set(properties, '$.note', 'x')"), NODE), "graph_changed"),
    "edge_side_effect": (_document_lost, _after("document", "UPDATE graph_edges SET to_id = ? WHERE from_id = ?",
                                                NODE, f"{A}-e0"), "other_rows_changed"),
    "vector_side_effect": (_document_lost, _after("document", f"DELETE FROM {VEC} WHERE node_id = ?", NODE),
                           "vector_changed"),
    "document_side_effect": (_graph_missing, _after("graph", _SIDE.format(
        "doc_nodes", "updated_at = 'x'"), NODE), "document_changed"),
    "not_authorized": (_document_lost, _deny("opencrab.pack.write_gate.authorize"), "error: PermissionError"),
    "layout_refused": (_document_lost, _deny("opencrab.stores._single_file.SharedSqliteFile.require_write_layout"),
                       "error: PermissionError"),
    "document_lost": (_document_lost, _lose_document, "still_inconsistent"),
    "vector_error": (lambda w: (_document_owner(w), _own_edge(w, A)), _fail_vector, "error: RuntimeError"),
    "vector_lost": (lambda w: (_document_owner(w), _own_edge(w, A)), _lose_vector, "vector_not_written"),
    "source_vector_lost": (_source_without_vector, _lose_vector, "still_inconsistent"),
}


@pytest.mark.parametrize("name", FAILURES)
def test_a_failed_write_leaves_the_row_as_it_was(world, monkeypatch, caplog, name):
    """중간에 실패한 id는 문서와 벡터까지 전부 되돌아간다. 출력과 로그에 예외 문장이 없다."""
    inject, fault, reason = FAILURES[name]
    inject(world)
    before = _dump(world)
    plan = _plan(world)
    with monkeypatch.context() as patched, caplog.at_level(logging.INFO):
        fault(world, patched)
        out = _apply(world, plan)
    assert (out["ok"], out["failed"], out["repaired"]) == (False, [{"id": NODE, "reason": reason}], [])
    assert _dump(world) == before
    assert SECRET not in json.dumps(out) and SECRET not in caplog.text
    assert _apply(world, _plan(world))["ok"], "같은 계획을 다시 실행하면 끝난다"


@pytest.mark.parametrize("inject", [DEFECTS["document_missing"][0], _document_space], ids=["write", "delete"])
def test_a_failed_index_write_is_not_committed(world, monkeypatch, inject):
    """문서는 쓰거나 지웠지만 색인이 되돌아간 상태를 확정하지 않는다."""
    inject(world)
    _reindex(world)
    before = _dump(world)
    plan = _plan(world)
    real = bm25.reindex_key
    with monkeypatch.context() as patched:
        patched.setattr(bm25, "reindex_key", lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
        out = _apply(world, plan)
    assert bm25.reindex_key is real
    assert out["failed"] == [{"id": NODE, "reason": "bm25_not_consistent"}]
    assert _dump(world) == before


def _recreate_pack(world: World) -> None:
    """같은 이름의 팩을 지웠다가 다시 만든 상태. 세대가 다르다."""
    [row] = world.run("sql", "SELECT * FROM packs WHERE pack_id = ?", (B,))
    names = [column[1] for column in world.run("sql", "PRAGMA table_info(packs)")]
    values = dict(zip(names, row, strict=True)) | {"incarnation": "0" * 32}
    world.run("sql", "DELETE FROM packs WHERE pack_id = ?", (B,))
    world.run("sql", f"INSERT INTO packs({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
              tuple(values.values()))


CHANGES = {
    "edge": lambda w: w.run("graph", "DELETE FROM graph_edges WHERE to_id = ?", (NODE,)),
    "graph": lambda w: w.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.name', 'new') "
                                      "WHERE node_id = ?", (NODE,)),
    "document": lambda w: w.run("docs", "UPDATE doc_nodes SET properties = json_set(properties, '$.name', 'new') "
                                        "WHERE node_id = ?", (NODE,)),
    "pack": lambda w: w.run("sql", "UPDATE packs SET status = 'partial' WHERE pack_id = ?", (B,)),
    "incarnation": _recreate_pack,
    "embedding": lambda w: w.run("graph", f"UPDATE {VEC} SET embedding = zeroblob(length(embedding)) "
                                          "WHERE node_id = ?", (NODE,)),
}


@pytest.mark.parametrize("name", CHANGES)
def test_a_change_after_the_plan_stops_the_repair(world, monkeypatch, name):
    """계획의 근거가 바뀌면 쓰지 않는다. 새 계획은 지문이 다르고, 백업 뒤의 변화는 잠금 안에서 잡는다."""
    _document_owner(world)
    _own_edge(world, A)
    approved = _plan(world)
    assert len(approved.actions) == 1
    import opencrab.stores.backup as backup

    real = backup.backup_single_root

    def change_after_backup(*args, **kwargs):
        outcome = real(*args, **kwargs)
        CHANGES[name](world)
        return outcome

    with monkeypatch.context() as patched:
        patched.setattr(backup, "backup_single_root", change_after_backup)
        out = _apply(world, approved)
    assert out["failed"] == [{"id": NODE, "reason": "changed"}] and out["repaired"] == []
    new = _plan(world)
    assert new.sha256 != approved.sha256
    with pytest.raises(admin.AdminError, match="plan_changed"):
        _apply(world, new, sha=approved.sha256)


def _events(caplog) -> list[dict[str, Any]]:
    return [event for event in (json.loads(record.message) for record in caplog.records
                                if record.name == "opencrab.pack.repair") if event["event"] == "pack_repair"]


def test_backup_failure_writes_nothing(world, caplog):
    """없는 백업 폴더에서는 아무 행도 바꾸지 않는다. 경로는 결과와 로그에 없다."""
    _graph_missing(world)
    before = _dump(world)
    plan = _plan(world)
    missing = world.backups / "no-such-folder"
    with caplog.at_level(logging.INFO):
        result = _cli(world, "--all", "--apply", "--plan-sha256", plan.sha256, "--backup-to", str(missing))
    out = json.loads(result.stdout)
    assert result.exit_code == 1 and out["error"] == "backup_failed"
    assert "no-such-folder" not in result.output + caplog.text
    assert _dump(world) == before
    assert [event["phase"] for event in _events(caplog)] == ["start", "failed"]


def test_rows_left_after_the_apply_are_not_a_success(world, monkeypatch):
    """적용한 뒤 다시 계획해 고칠 행이 남았거나 계획하지 못하면 성공으로 끝나지 않는다."""
    _vector_text(world, NODE)
    from opencrab.stores.sql_store import shared_write_unit

    late, plan = f"{A}-e0", _plan(world)
    real = repair._apply_all

    def then_break(settings, principal, stores, *args):
        real(settings, principal, stores, *args)
        with shared_write_unit(stores.sql) as conn:
            conn.execute(f"UPDATE {VEC} SET document = 'x' WHERE node_id = ?", (late,))

    with monkeypatch.context() as patched:
        patched.setattr(repair, "_apply_all", then_break)
        out = _apply(world, plan)
    assert (out["ok"], out["repaired"], out["failed"], out["remaining"]) == (False, [NODE], [], [late])

    def refuse(*args, **kwargs):
        raise admin.AdminError("store_unreadable", "x")

    plan = _plan(world)
    with monkeypatch.context() as patched:
        patched.setattr(repair, "plan", refuse)
        out = _apply(world, plan)
    assert (out["ok"], out["repaired"], out["remaining"]) == (False, [late], None) and out["backup"]
    assert _plan(world).actions == []


def test_events_share_one_run_id(world, monkeypatch, caplog):
    """시작과 끝은 응답과 같은 식별자를 쓴다. 중단은 취소로 남고 끝난 id는 온전하다."""
    _vector_text(world, NODE)
    _vector_text(world, f"{A}-e0")
    plan = _plan(world)
    real = repair._apply_one

    def interrupt(action, *args):
        if action.rows.node_id == NODE:
            raise KeyboardInterrupt
        real(action, *args)

    with monkeypatch.context() as patched, caplog.at_level(logging.INFO):
        patched.setattr(repair, "_apply_one", interrupt)
        with pytest.raises(KeyboardInterrupt):
            _apply(world, plan)
    assert [(event["phase"], event["repaired"]) for event in _events(caplog)] == [("start", 0), ("cancelled", 1)]
    caplog.clear()
    with caplog.at_level(logging.INFO):
        out = _apply(world, _plan(world))
    assert out["repaired"] == [NODE]
    assert {event["run_id"] for event in _events(caplog)} == {out["run_id"]}
    assert [event["phase"] for event in _events(caplog)] == ["start", "batch", "completed"]
    assert NODE not in caplog.text
    caplog.clear()
    sets = sorted(world.backups.iterdir())
    with caplog.at_level(logging.INFO):
        out = _apply(world, _plan(world))
    assert (out["ok"], out["repairs"], out["backup"]) == (True, [], None), "고칠 것이 없는 적용"
    assert sorted(world.backups.iterdir()) == sets
    assert [(event["phase"], event["run_id"]) for event in _events(caplog)] == [
        ("start", out["run_id"]), ("completed", out["run_id"])]


# ---------------------------------------------------------------------------
# 표면
# ---------------------------------------------------------------------------


def _cli(world: World, *args: str):
    from opencrab import auth, cli, config

    world.monkeypatch.setattr(config, "get_settings", lambda: world.settings)
    world.monkeypatch.setattr(cli, "get_settings", lambda: world.settings, raising=False)
    world.monkeypatch.setattr(auth, "require_local_principal", lambda *a, **k: world.principal)
    return CliRunner().invoke(cli.main, ["packs", "repair-rows", *args])


def test_cli_plans_then_applies_the_approved_plan(world):
    _graph_missing(world)
    planned = _cli(world, "--all")
    assert planned.exit_code == 0, planned.output
    plan = json.loads(planned.stdout)
    assert plan["mode"] == "plan" and SECRET not in planned.output
    refused = _cli(world, "--all", "--apply", "--plan-sha256", "0" * 64, "--backup-to", str(world.backups))
    assert refused.exit_code == 1 and json.loads(refused.stdout)["error"] == "plan_changed"
    done = _cli(world, "--all", "--apply", "--plan-sha256", plan["plan_sha256"], "--backup-to", str(world.backups))
    assert done.exit_code == 0, done.output
    assert json.loads(done.stdout)["repaired"] == [NODE] and SECRET not in done.output
    assert json.loads(done.stdout)["remaining"] == []
    assert _hits(world.audit()) == {}


def test_cli_passes_the_pause(world, monkeypatch):
    monkeypatch.setattr(repair, "_EMBED_BATCH", 1)
    _lose_names(world, *NAMED[:2])
    naps: list[float] = []
    monkeypatch.setattr(repair.time, "sleep", naps.append)
    for value in ("nan", "-1", "0.5"):
        assert _cli(world, "--all", "--pause", value).exit_code == 2
    done = _cli(world, "--all", "--apply", "--plan-sha256", _plan(world).sha256, "--backup-to", str(world.backups),
                "--pause", "7")
    assert (done.exit_code, naps) == (0, [7]), done.output


def test_cli_refuses_incomplete_options_and_other_layouts(world):
    for args in ((), (A, "--all"), ("--all", "--apply"), ("--all", "--plan-sha256", "x"),
                 ("--all", "--apply", "--plan-sha256", "x")):
        assert _cli(world, *args).exit_code == 2, args
    five = world.settings.model_copy(update={"single_sqlite_file": ""})
    with pytest.raises(admin.AdminError, match="unsupported_backend"):
        repair.plan(five, world.principal, None)
