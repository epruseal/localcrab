"""적재의 (ok, skip, err)가 저장소의 영수증을 어떻게 세는가 (#1023).

- ``ok``는 필요한 저장소가 모두 성공을 보고했을 때만이다. 모르는 상태와 빠진 키는 ``err``다.
- 저장소에 없고 이번 입력도 문법을 어긴 노드를 끝점으로 하는 엣지는 다시 돌려도 저장되지 않는다. ``skip``이다.
- 다음 실행에서 나을 수 있는 실패는 ``err``로 남는다.

합성 자료만 쓴다. 저장 모드는 다섯 파일, 단일 SQLite, PostgreSQL이다.
"""

from __future__ import annotations

from collections import Counter

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology import builder as builder_module
from opencrab.ontology.builder import OntologyBuilder, load_write_failures
from opencrab.pack import load as pack_load
from opencrab.pack.write_gate import IdentityUnverifiableError
from tests._version_env import VersionEnv, batch, law_item
from tests._version_pg_env import PG_URL
from tests.test_finalize_pg import _PgPack
from tests.test_single_incremental_load import PACK, _edge, _Env, _node, _write_jsonl

_REASON = "끝점 노드 건너뜀"
_LAYOUTS = ["five", "single",
            pytest.param("pg", marks=pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set"))]


# ───────────────────── 판정 함수 ─────────────────────

_NODE_OK = {"graph": "ok", "docs": "ok (id=n1)", "audit": "ok", "sql": "ok", "vector": "ok"}
_EDGE_OK = {"graph": "ok", "docs": "audited", "sql": "ok"}


def _judge(kind, **changed):
    stores = dict(_NODE_OK if kind == "node" else _EDGE_OK, **changed)
    return [store for store, _status in load_write_failures({"stores": stores}, kind)]


@pytest.mark.parametrize(("kind", "changed"), [
    ("node", {}), ("edge", {}),
    ("node", {"vector": "unavailable"}), ("node", {"vector": "skipped (raw copy)"}),
    ("node", {"vector": "skipped (no text)"}), ("node", {"sql": "unavailable", "audit": "unavailable"}),
    ("edge", {"docs": "unavailable", "sql": "unavailable"}),
])
def test_a_store_that_did_not_have_to_write_is_not_a_failure(kind, changed):
    assert _judge(kind, **changed) == []


@pytest.mark.parametrize("status", ["error: x", "no match", "queued", "okay", "", None, True, {"ok": 1}])
@pytest.mark.parametrize(("kind", "store"), [("node", name) for name in _NODE_OK] + [("edge", name) for name in _EDGE_OK])
def test_every_status_that_is_not_known_is_a_failure(kind, store, status):
    assert _judge(kind, **{store: status}) == [store]


@pytest.mark.parametrize("status", ["unavailable", "unavailable (x)", "skipped (graph unavailable)", "audited"])
@pytest.mark.parametrize(("kind", "store"), [("node", "graph"), ("node", "docs"), ("edge", "graph")])
def test_a_required_store_must_confirm_the_write(kind, store, status):
    assert _judge(kind, **{store: status}) == [store]


@pytest.mark.parametrize(("kind", "stores"), [("node", _NODE_OK), ("edge", _EDGE_OK)])
def test_a_store_missing_from_the_receipt_is_a_failure(kind, stores):
    for store in stores:
        rest = {name: status for name, status in stores.items() if name != store}
        assert load_write_failures({"stores": rest}, kind) == [(store, "missing from the receipt")]


@pytest.mark.parametrize("receipt", [None, "ok", {}, {"stores": None}, {"stores": "ok"}])
def test_a_receipt_without_stores_fails_for_every_store(receipt):
    assert {store for store, _ in load_write_failures(receipt, "node")} == set(_NODE_OK)
    assert {store for store, _ in load_write_failures(receipt, "edge")} == set(_EDGE_OK)


def test_a_store_that_the_table_does_not_know_is_judged_too():
    assert _judge("node", cache="skipped (off)") == []
    assert _judge("node", cache="error: x") == ["cache"]


# ───────────────────── 적재 ─────────────────────


def _bad(node_id):
    """공간은 맞고 필수 속성이 빠진 노드. 문법 위반이다."""
    return _node(node_id, node_type="CrawlRun")


class _Load:
    """저장 모드 하나 위에서 노드와 엣지를 적재한다."""

    def __init__(self, env, folder):
        self.env, self.folder, self.count = env, folder, 0
        self.id_map: dict = {}
        self.applied: set = set()
        self.reasons: Counter = Counter()

    def _file(self, rows):
        self.count += 1
        return _write_jsonl(self.folder / f"in{self.count}.jsonl", rows)

    def live(self):
        with principal_scope(self.env.principal):
            return pack_load.live_pack_state(PACK, self.env.graph, self.env.docs, self.env.vec)

    def nodes(self, rows, mode="full"):
        """(저장, skip, err)"""
        env, path = self.env, self._file(rows)
        if mode == "full":
            with principal_scope(env.principal):
                return pack_load.load_nodes(PACK, path, env.builder, self.id_map)
        live = self.live()
        with principal_scope(env.principal):
            res = pack_load.load_nodes_incremental(
                PACK, path, env.builder, self.id_map, live["nodes"], env.graph, env.docs,
                live["doc_node_spaces"], vec=env.vec, sql=env.sql)
        return res[0] + res[1] + res[2], res[3], res[4]

    def edges(self, rows, id_map=None, **kw):
        self.applied, self.reasons = set(), Counter()
        with principal_scope(self.env.principal):
            return pack_load.load_edges(PACK, self._file(rows), self.env.builder,
                                        self.id_map if id_map is None else id_map,
                                        applied=self.applied, reasons=self.reasons, **kw)

    def finalize(self, live):
        """노드와 청크는 라이브 그대로 두고 엣지 정리만 본다."""
        env = self.env
        with principal_scope(env.principal):
            return pack_load.incremental_finalize(
                PACK, env.graph, env.docs, env.vec, live, set(live["nodes"]), set(live["chunks"]), self.applied,
                True, len(live["nodes"]), len(live["chunks"]), sql=env.sql)


def _open(layout, tmp_path, monkeypatch):
    if layout == "pg":
        monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
        env = _PgPack()
        env.builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
        return env
    return _Env(layout, tmp_path / layout, monkeypatch)


@pytest.fixture(params=_LAYOUTS)
def load(request, tmp_path, monkeypatch):
    env = _open(request.param, tmp_path, monkeypatch)
    try:
        yield _Load(env, tmp_path)
    finally:
        env.close()


@pytest.fixture
def five(tmp_path, monkeypatch):
    env = _open("five", tmp_path, monkeypatch)
    try:
        yield _Load(env, tmp_path)
    finally:
        env.close()


@pytest.fixture(params=["full", "incremental"])
def mode(request):
    return request.param


def _change_receipts(monkeypatch, builder, method, change):
    """빌더가 저장한 뒤 돌려주는 영수증만 바꾼다. 다섯 파일 모드는 자신을 다시 부르지 않는다."""
    real = getattr(builder, method)

    def changed(*args, **kwargs):
        res = real(*args, **kwargs)
        change(res["stores"])
        return res

    monkeypatch.setattr(builder, method, changed)


def _lose(monkeypatch, load, *node_ids):
    """이 노드의 그래프 쓰기만 실패한다."""
    real = load.env.graph.upsert_node

    def upsert_node(*args, **kwargs):
        if kwargs.get("node_id") in node_ids:
            raise OSError("injected")
        return real(*args, **kwargs)

    monkeypatch.setattr(load.env.graph, "upsert_node", upsert_node)


def test_a_sound_input_keeps_its_counts(load, mode):
    assert load.nodes([_node("a1"), _node("a2")], mode) == (2, 0, 0)
    assert load.edges([_edge("e1", "a1", "a2")]) == (1, 0, 0)
    assert load.reasons == Counter()
    assert load.nodes([_node("a1"), _node("a2")], mode) == (2, 0, 0)
    assert load.edges([_edge("e1", "a1", "a2")]) == (1, 0, 0)


@pytest.mark.parametrize("change", [
    lambda stores: stores.update(graph="queued"), lambda stores: stores.update(docs="queued"),
    lambda stores: stores.update(sql=None), lambda stores: stores.pop("graph"), lambda stores: stores.pop("sql"),
], ids=["graph unknown", "docs unknown", "sql not text", "graph missing", "sql missing"])
def test_the_loaders_count_a_strange_receipt_as_err(five, mode, monkeypatch, change):
    with monkeypatch.context() as patch:
        _change_receipts(patch, five.env.builder, "add_node", change)
        assert five.nodes([_node("a1")], mode) == (0, 0, 1)
    assert five.nodes([_node("a1"), _node("a2")], mode) == (2, 0, 0)
    _change_receipts(monkeypatch, five.env.builder, "add_edge", change)
    assert five.edges([_edge("e1", "a1", "a2")]) == (0, 0, 1)


def test_a_node_without_its_document_row_is_err(load, mode, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("injected")

    monkeypatch.setattr(load.env.docs, "upsert_node_doc", fail)
    assert load.nodes([_node("a1")], mode) == (0, 0, 1)


# ───────────────────── 건너뛴 노드의 엣지 ─────────────────────


def test_an_edge_to_a_node_that_breaks_the_grammar_is_skipped(load, mode, monkeypatch, capsys):
    _lose(monkeypatch, load, "lost")
    concept = _node("k1", space="concept", node_type="Concept")
    assert load.nodes([_node("a1"), concept, _bad("bad"), _bad("bad2"), _node("lost")], mode) == (2, 2, 1)
    capsys.readouterr()
    rows = [_edge("e1", "a1", "bad"), _edge("e2", "bad", "a1"), _edge("e3", "bad", "bad2"),
            _edge("e4", "bad", "lost"), {"id": "e5", "source_id": "k1", "target_id": "bad", "label": "SHOWN_IN"}]
    assert load.edges(rows) == (0, 5, 0)
    assert sum(count for key, count in load.reasons.items() if key[0] == _REASON) == 5, load.reasons
    assert _REASON in capsys.readouterr().out
    assert load.applied == {("a1", "cites", "bad"), ("bad", "cites", "a1"), ("bad", "cites", "bad2"),
                            ("bad", "cites", "lost"), ("bad", "mentions", "k1")}


def test_an_edge_to_a_node_that_was_not_stored_stays_err(load, mode, monkeypatch):
    """다시 돌리면 노드가 저장되고 엣지도 저장된다."""
    with monkeypatch.context() as patch:
        _lose(patch, load, "lost")
        assert load.nodes([_node("a1"), _node("lost")], mode) == (1, 0, 1)
        assert load.edges([_edge("e1", "a1", "lost")]) == (0, 0, 1)
    assert load.nodes([_node("a1"), _node("lost")], mode) == (2, 0, 0)
    assert load.edges([_edge("e1", "a1", "lost")]) == (1, 0, 0)


def test_an_edge_to_a_node_whose_owner_was_not_read_stays_err(load, mode, monkeypatch):
    """소유를 읽지 못한 노드는 다음 실행에서 저장된다. 노드도 그 엣지도 err다."""
    real = builder_module.node_identity_conflict

    def unread(*args, node_id, **kwargs):
        if node_id == "unread":
            raise IdentityUnverifiableError("injected")
        return real(*args, node_id=node_id, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builder_module, "node_identity_conflict", unread)
        assert load.nodes([_node("a1"), _node("unread")], mode) == (1, 0, 1)
        assert load.edges([_edge("e1", "a1", "unread")]) == (0, 0, 1)
    assert load.nodes([_node("a1"), _node("unread")], mode) == (2, 0, 0)
    assert load.edges([_edge("e1", "a1", "unread")]) == (1, 0, 0)


def test_a_separate_failure_is_not_hidden_by_a_skipped_node(load, monkeypatch):
    assert load.nodes([_node("a1"), _bad("bad")]) == (1, 1, 0)

    def fail(stores):
        stores["docs"] = "error: OSError"

    _change_receipts(monkeypatch, load.env.builder, "add_edge", fail)
    assert load.edges([_edge("e1", "a1", "bad")]) == (0, 0, 1)


@pytest.mark.parametrize("method", ["get_node", "get_edge"])
def test_an_edge_whose_owner_was_not_read_is_err(load, monkeypatch, method):
    assert load.nodes([_node("a1"), _node("a2")]) == (2, 0, 0)

    def fail(*_args, **_kwargs):
        raise OSError("injected")

    with monkeypatch.context() as patch:
        patch.setattr(load.env.graph, method, fail)
        assert load.edges([_edge("e1", "a1", "a2")]) == (0, 0, 1)
    assert load.edges([_edge("e1", "a1", "a2")]) == (1, 0, 0)


@pytest.mark.parametrize("change", [
    lambda stores: stores.pop("graph"), lambda stores: stores.update(graph="queued"),
    lambda stores: stores.pop("sql"), lambda stores: stores.update(sql="error: rolled back"),
    lambda stores: stores.update(docs="queued"),
], ids=["graph missing", "graph unknown", "sql missing", "sql failed", "docs unknown"])
def test_a_strange_receipt_is_not_hidden_by_a_skipped_node(five, monkeypatch, change):
    assert five.nodes([_node("a1"), _bad("bad")]) == (1, 1, 0)
    _change_receipts(monkeypatch, five.env.builder, "add_edge", change)
    assert five.edges([_edge("e1", "a1", "bad")]) == (0, 0, 1)


def test_the_mark_survives_a_merge_and_its_loss_is_err(load):
    assert load.nodes([_node("a1"), _bad("bad")]) == (1, 1, 0)
    assert load.id_map == {"a1": ("resource", "Document"), "bad": ("resource", "CrawlRun")}
    merged: dict = {}
    merged.update(load.id_map)
    assert load.edges([_edge("e1", "a1", "bad")], merged) == (0, 1, 0)
    plain = {key: tuple(value) for key, value in load.id_map.items()}
    assert load.edges([_edge("e1", "a1", "bad")], plain) == (0, 0, 1)


def test_an_edge_to_a_skipped_node_that_is_live_is_still_stored_and_kept(load, mode):
    """앞선 실행이 저장한 노드의 새 행이 문법을 어겨도 엣지는 고쳐지고 마감이 지우지 않는다."""
    assert load.nodes([_node("a1"), _node("bad"), _node("a2")]) == (3, 0, 0)
    assert load.edges([_edge("e1", "a1", "bad"), _edge("e2", "a1", "a2")]) == (2, 0, 0)
    assert load.nodes([_node("a1"), _bad("bad"), _node("a2")], mode) == (2, 1, 0)
    live = load.live()
    counters: Counter = Counter()
    changed = dict(_edge("e1", "a1", "bad"), properties={"note": "new"})
    assert load.edges([changed], replace_changed=True, counters=counters) == (1, 0, 0)
    assert counters["replaced"] == 1
    load.finalize(live)
    left = load.live()["edges"]
    assert ("a1", "cites", "bad") in left and ("a1", "cites", "a2") not in left


def test_a_refused_row_does_not_change_the_relation_of_a_live_edge(five):
    """거부된 행의 정규화된 공간이 끝점 해석에 들어가면 관계가 바뀌고 앞 엣지가 고아로 지워진다."""
    assert five.nodes([_node("a1"), _node("b1")]) == (2, 0, 0)
    assert five.edges([_edge("e1", "a1", "b1")]) == (1, 0, 0)
    live = five.live()
    five.id_map = {}
    refused = _node("b1", space=None, properties={"space": "evidence"})
    assert five.nodes([_node("a1"), refused], "incremental") == (1, 1, 0)
    five.edges([_edge("e1", "a1", "b1"), _edge("e2", "a1", "a1")])
    five.finalize(live)
    left = five.live()["edges"]
    assert ("a1", "cites", "b1") in left and not [edge for edge in left if edge[1] == "derived_from"]


def test_the_summary_names_the_skipped_endpoint_behind_other_reasons(five, capsys):
    five.nodes([_node("a1"), _bad("bad")])
    rows = [dict(_edge(str(i), "a1", "absent"), label=f"L{i}") for i in range(8)]
    capsys.readouterr()
    assert five.edges([*rows, _edge("e", "a1", "bad")]) == (0, 9, 0)
    assert f"{_REASON}: 문법 위반 노드를 가리키는 엣지 1건" in capsys.readouterr().out


# ───────────────────── 예약 id ─────────────────────


def _record(env, *items, **kw):
    from opencrab.versions.write import record_versions

    return record_versions(batch(*items, **kw), graph=env.graph, docs=env.docs, vec=env.vec, sql=env.sql,
                           principal=env.principal, channel="loader")


@pytest.fixture(params=["single", _LAYOUTS[-1]])
def versions(request, tmp_path, monkeypatch):
    """판본 표가 있는 저장소."""
    if request.param == "pg":
        env = _open("pg", tmp_path, monkeypatch)
        env.install()
    else:
        env = VersionEnv(tmp_path / "store", monkeypatch)
        env.builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
    try:
        yield _Load(env, tmp_path)
    finally:
        env.close()


def test_an_input_edge_to_a_stored_revision_is_kept(versions, mode):
    """입력에 있는 개정본 도착 엣지는 마감이 지우지 않는다. 적재기는 개정본 노드를 쓰지 않는다."""
    revision = _record(versions.env, law_item())["items"][0]["content_id"]
    nodes = [_node("a1"), _node("a2"), _node(revision)]
    kept = _edge("e1", "a1", revision)
    assert versions.nodes(nodes, mode) == (2, 1, 0)
    assert versions.edges([kept, _edge("e2", "a1", "a2"), _edge("e3", "a2", "a1")]) == (3, 0, 0)
    live = versions.live()
    assert ("a1", "cites", revision) in live["edges"]
    versions.id_map = {}
    assert versions.nodes(nodes, mode) == (2, 1, 0)
    assert versions.edges([kept, _edge("e2", "a1", "a2")]) == (2, 0, 0)
    versions.finalize(live)
    left = versions.live()["edges"]
    assert ("a1", "cites", revision) in left and ("a2", "cites", "a1") not in left


def test_an_edge_to_a_revision_that_is_written_later_is_err_until_then(versions, mode):
    """판본은 같은 적재에서 엣지 뒤에 쓴다. 다음 실행에서 저장되는 엣지다."""
    revision = _record(versions.env, law_item(), dry_run=True)["items"][0]["content_id"]
    nodes, edge = [_node("a1"), _node(revision)], _edge("e1", "a1", revision)
    assert versions.nodes(nodes, mode) == (1, 1, 0)
    assert versions.edges([edge]) == (0, 0, 1)
    _record(versions.env, law_item())
    assert versions.nodes(nodes, mode) == (1, 1, 0)
    assert versions.edges([edge]) == (1, 0, 0)


def test_ingest_nul_names_the_argument(load, monkeypatch):
    """PostgreSQL은 다시 보내지 말라고 알린다. SQLite는 같은 입력을 받는다."""
    from unittest.mock import MagicMock

    from opencrab.mcp import tools
    from opencrab.ontology.query import HybridQuery

    env = load.env
    hybrid = HybridQuery(env.vec, env.graph, doc_store=env.docs)
    ctx = dict(graph=env.graph, docs=env.docs, sql=env.sql, vector=env.vec, builder=env.builder,
               hybrid=hybrid, billing=MagicMock())
    monkeypatch.setattr(tools, "_get_context", lambda: ctx)
    try:
        with principal_scope(env.principal):
            for name, as_node in [("text", False), ("title", False), ("metadata", False),
                                  ("text", True), ("title", True), ("properties", True)]:
                key = f"nul-{name}-{int(as_node)}"
                args = {"text": "본문", "source_id": key, "text_as_node": as_node}
                if name == "metadata":
                    result = tools._ingest_into_pack(PACK, **args, metadata={"k": [{"a\x00": 1}]})
                elif name == "properties":
                    node = dict(node_id=key, space="resource", node_type="Document",
                                properties={"title": "제목", "v": [{"k": "a\x00b"}]})
                    with monkeypatch.context() as checked:
                        if not hasattr(env, "paths"):
                            checked.setattr(env.vec, "prepare_upsert_vectors", lambda *_: pytest.fail("거부할 노드를 임베딩했다"))
                        result = tools.pack_ingest(PACK, nodes=[node])
                else:
                    args[name] = "a\x00b"
                    result = tools.pack_ingest(PACK, **args)
                if hasattr(env, "paths"):
                    assert result["status"] == "ok" and "retryable" not in result, result
                    assert env.graph.get_node_by_id(key) is not None
                    continue
                assert result["status"] == "partial" and result.get("retryable") is False, result
                assert result["reject_codes"] == ["invalid_item" if as_node else "invalid_source_input"]
                assert any(name in e and "U+0000" in e for e in result["node_errors"]), result
                assert env.graph.get_node_by_id(key) is None
                assert env.docs.get_source(key) is None and env.vec.get_by_id(key) is None
                assert env.docs.get_node_doc("resource" if name == "properties" else "evidence", key) is None
    finally:
        hybrid.shutdown_bm25()


@pytest.mark.parametrize("store", ["vec", "docs"])
def test_nul_load_filters_before_planning_and_writing(five, mode, store, monkeypatch, caplog):
    """본문이나 메타데이터가 잘못된 행만 뺀다. 메타데이터만 바뀌어도 같다."""
    from tests.test_load_report_1168 import _chunks

    env = five.env
    old = {"id": "old", "text": "그대로"}
    assert _chunks(five, [old], "full") == (1, 0, 0)
    before = env.docs.get_source("old"), env.vec.get_by_id("old")
    monkeypatch.setattr(getattr(env, store), "refuses_nul", True, raising=False)
    embedded, embed = [], env.vec._ef
    monkeypatch.setattr(env.vec, "_ef", lambda texts: embedded.extend(texts) or embed(texts))
    nodes = [_node("bad", properties={"extra": "숨김\x00"})]
    chunks = [{"id": "bad-text", "text": "본문\x00"}, {"id": "bad-title", "text": "제목 오류", "metadata": {"title": "a\x00"}},
              dict(old, metadata={"k": [{"x\x00": 1}]}), {"id": "good", "text": "정상"}]
    item = pack_load.LoadInput(PACK, five._file(nodes), five._file(chunks), incremental=mode == "incremental")
    with principal_scope(env.principal):
        assert list(pack_load._pack_texts(item, env.builder, env.principal, set(), {})) == [["정상"]]
    assert five.nodes(nodes, mode) == (0, 1, 0)
    assert not env.graph.get_nodes_by_id("bad") and not env.docs.get_node_docs_by_id("bad")
    assert _chunks(five, chunks, mode) == (1, 0, 3)
    assert caplog.text.count("reason=invalid_text") == 3
    assert embedded == ["정상"] and before == (env.docs.get_source("old"), env.vec.get_by_id("old"))
    for key in ("bad-text", "bad-title", "bad"):
        assert env.docs.get_source(key) is None and env.vec.get_by_id(key) is None
    assert env.docs.get_source("good") and env.vec.get_by_id("good")


def test_duplicates_use_stored_numbers(five, mode, monkeypatch):
    """같은 파일에 수의 표기만 다른 행이 있어도 충돌하지 않는다."""
    from opencrab.stores.pg_graph_store import PGGraphStore

    monkeypatch.setattr(five.env.graph, "stored_form", PGGraphStore.stored_form)
    values = [1e23, 10**23]
    assert five.nodes([_node("a", properties={"x": x}) for x in values] + [_node("b")], mode) == (2, 0, 0)
    edges = [dict(_edge("e", "a", "b"), properties={"x": x}) for x in values]
    assert five.edges(edges, replace_changed=mode == "incremental") == (2, 0, 0)
