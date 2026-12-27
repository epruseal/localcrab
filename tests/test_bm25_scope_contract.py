"""Issue #256 contract: ``BM25Index.search``'s ``pack_ids`` is keyword-only and required -- an unscoped call must raise ``TypeError`` instead of silently returning an empty result."""

from __future__ import annotations

import pytest

from opencrab.ontology.bm25 import BM25Index


def _node(node_id: str, *, pack_id: str | None = None, text: str = "alpha") -> dict:
    props: dict = {"name": text}
    if pack_id is not None:
        props["pack_id"] = pack_id
    return {
        "node_id": node_id,
        "space": "claim",
        "node_type": "Claim",
        "properties": props,
    }


def _build_index() -> BM25Index:
    return BM25Index.build([
        _node("a", pack_id="A", text="alpha"),
        _node("b", pack_id="B", text="alpha"),
    ])


def test_missing_pack_ids_raises_type_error() -> None:
    index = _build_index()
    with pytest.raises(TypeError):
        index.search("alpha", limit=5)


def test_empty_pack_ids_returns_empty_scope() -> None:
    index = _build_index()
    hits = index.search("alpha", pack_ids=[], limit=5)
    assert hits == []


def test_pack_ids_scopes_to_matching_pack_only() -> None:
    index = _build_index()
    hits = index.search("alpha", pack_ids=["A"], limit=5)
    ids = [h["node_id"] for h in hits]
    assert ids == ["a"]
    assert "b" not in ids


def test_positional_pack_ids_rejected() -> None:
    index = _build_index()
    with pytest.raises(TypeError):
        index.search("alpha", None, 5, ["A"])


def test_positional_spaces_and_limit_still_work_with_keyword_pack_ids() -> None:
    index = _build_index()
    hits = index.search("alpha", None, 5, pack_ids=["A"])
    ids = [h["node_id"] for h in hits]
    assert ids == ["a"]


@pytest.fixture
def memory(tmp_path, monkeypatch):
    from opencrab.ontology.query import HybridQuery
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", "0")
    path = str(tmp_path / "docs.db")
    docs, writer = LocalSQLDocStore(path), LocalSQLDocStore(path)
    hybrid = HybridQuery(None, None, doc_store=docs)
    monkeypatch.setattr(hybrid._bm25, "mark_stale", lambda: None)
    try:
        yield hybrid, writer
    finally:
        hybrid.shutdown_bm25()
        docs.close()
        writer.close()


def test_first_search_after_pack_reuse(memory, tmp_path):
    """새 소유자는 색인을 갱신하기 전에도 지운 노드를 보지 않는다."""
    from opencrab.auth import Principal, create_user
    from opencrab.pack.ownership import create_pack, delete_pack_row, readable_pack_ids
    from opencrab.stores.sql_store import SQLStore

    hybrid, writer = memory
    sql = SQLStore(f"sqlite:///{tmp_path / 'registry.db'}")
    try:
        old = create_user(sql, "first")
        new = Principal(user_id=create_user(sql, "second"), is_local=False, disabled=False)
        pack = create_pack(sql, old, "orchard")
        writer.upsert_node_doc("claim", "Claim", "n", {"pack_id": pack, "name": "pearmoon"})
        assert hybrid._bm25_search("pearmoon", None, 5, pack_ids=[pack])
        assert writer.delete_node_doc("claim", "n")
        assert delete_pack_row(sql, pack, old)
        assert create_pack(sql, new.user_id, pack) == pack
        scope = readable_pack_ids(sql, new)
        assert pack in scope
        assert hybrid._bm25_search("pearmoon", None, 5, pack_ids=sorted(scope)) == []
        writer.upsert_node_doc("claim", "Claim", "n", {"pack_id": pack, "name": "newpear"})
        hit, = hybrid._bm25_search("pearmoon", None, 5, pack_ids=sorted(scope))
        assert hit["properties"]["name"] == "newpear" and "pearmoon" not in hit["text"]
    finally:
        sql._engine.dispose()


def test_memory_refreshes_hits_and_tail_in_one_read(memory):
    """순위 밖의 이름 적중도 한 문장으로 확인한다. 같은 id의 다른 공간은 섞지 않는다."""
    from opencrab.ontology.text_cues import RARE_NAME, SURE_NAMES

    hybrid, writer = memory
    for key in ("one", "two", "three"):
        writer.upsert_node_doc("claim", "Claim", key, {"pack_id": "A", "title": "QX1400R"})

    def search():
        return hybrid._bm25_search("QX1400R", None, 1, pack_ids=["A", "B"])

    before = search()
    changed, hidden, stable = [*before, *before.more]
    assert SURE_NAMES in changed and RARE_NAME in changed
    props = {"pack_id": "B", "title": "new"}
    writer.upsert_node_doc("claim", "Note", changed["node_id"], props)
    writer.upsert_node_doc("claim", "Claim", hidden["node_id"], {"pack_id": "private"})
    writer.upsert_node_doc("resource", "Note", hidden["node_id"], props)
    statements = []
    hybrid._doc_store._conn.set_trace_callback(statements.append)
    after = search()
    assert list(after.more) == [stable]
    assert after.counts == before.counts
    hit, = after
    assert hit["pack_id"] == "B" and hit["node_type"] == "Note" and hit["properties"] == props
    assert hit["score"] == changed["score"] and "new" in hit["text"] and "QX1400R" not in hit["text"]
    assert SURE_NAMES not in hit and RARE_NAME not in hit
    assert len([s for s in statements if "doc_nodes" in s and "properties" in s]) == 1


def test_memory_read_failure_discards_cached_text(memory, monkeypatch):
    """지금 행을 읽지 못하면 메모리 본문을 내지 않고 검색 실패를 알린다."""
    from opencrab.ontology.leg_failure import BM25_FAILED

    hybrid, writer = memory
    writer.upsert_node_doc("claim", "Claim", "n", {"pack_id": "A", "name": "alpha"})
    assert hybrid._bm25_search("alpha", None, 1, pack_ids=["A"])

    def fail(keys):
        raise RuntimeError("read failed")

    monkeypatch.setattr(hybrid._doc_store, "get_node_docs", fail, raising=False)
    assert hybrid._bm25_search_with_warnings("alpha", None, 1, pack_ids=["A"]) == ([], [BM25_FAILED])
