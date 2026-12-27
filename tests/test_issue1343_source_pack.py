"""다른 팩의 노드를 가리키는 원문은 자기 id로 검색된다."""

import json
import sqlite3
from unittest.mock import patch

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.pack import load
from opencrab.pack.gates.chunk_bindings import chunk_binding_violations
from opencrab.pack.ownership import set_visibility
from tests._version_env import OTHER, PACK, batch, event_item
from tests.test_issue1092_provenance import _World, _write
from tests.test_issue1258_similarity import versions as versions  # noqa: F401
from tests.test_issue1301_same_text import SECOND, _node
from tests.test_issue1301_same_text import dep as dep  # noqa: F401

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0), reason="FTS5에는 SQLite 3.43 이상이 필요하다.")

FIRST = "sunrise evergreen"
LAST = "sunrise marigold"


def _chunk(key, text, target):
    return {"id": key, "text": text, "metadata": {"space": "evidence", "node_id": target}}


def _load(store, tmp_path, pack, rows, incremental=False):
    path = _write(tmp_path / "chunks.jsonl", rows)
    with principal_scope(store.principal):
        if incremental:
            live = load.live_pack_state(pack, store.graph, store.docs, store.vec)
            result = load.load_chunks_incremental(pack, path, store.vec, store.docs, live["chunks"], sql=store.sql)
            assert result[4] == 0 and sum(result[:4]) == len(rows)
        else:
            assert load.load_chunks(pack, path, store.vec, store.docs, sql=store.sql) == (len(rows), 0)


def _seed(store, tmp_path):
    for key, text, pack in (("d", FIRST, PACK), ("u", LAST, SECOND)):
        _node(store, key, {"text": text}, pack)
        _load(store, tmp_path, pack, [_chunk(key, text, "d")])


def _shown(rows):
    return sorted((r["node_id"], r["text"], r["metadata"]["pack_id"]) for r in rows)


@pytest.mark.parametrize("memory", [False, True])
def test_each_leg_keeps_the_source_pack(dep, tmp_path, monkeypatch, memory):  # noqa: F811
    _seed(dep, tmp_path)
    if memory:
        monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", "0")
    for leg in ("all", "vector", "fts", "bm25"):
        with monkeypatch.context() as change:
            if leg in ("fts", "bm25"):
                change.setattr(dep.vec, "query", lambda **kw: [])
            for rerank in (False, True):
                for packs in ([SECOND], [PACK, SECOND]):
                    outcome = dep.hybrid.query("sunrise", pack_ids=packs, full_scope={PACK, SECOND}, use_rerank=rerank,
                                               use_bm25=leg in ("all", "bm25"), use_fts=leg in ("all", "fts"))
                    want = [("d", FIRST, PACK)] if PACK in packs else []
                    assert _shown(r.to_dict() for r in outcome) == [*want, ("u", LAST, SECOND)], (leg, rerank, packs)


def test_the_result_opens_the_source_node(dep, tmp_path):  # noqa: F811
    """검색 밖의 팩에 같은 id의 원문 없이 노드만 있어도 읽기 범위에 들면 구별한다."""
    _node(dep, "d", {"text": FIRST})
    _node(dep, "u", {"text": LAST}, SECOND)
    _load(dep, tmp_path, SECOND, [_chunk("u", LAST, "d")])
    [narrow] = dep.hybrid.query("sunrise", pack_ids=[SECOND], use_bm25=False)
    assert narrow.node_id == "d" and narrow.text == LAST
    [row] = dep.mcp("ontology_query", question="sunrise", pack_ids=[SECOND])["results"]
    assert row["node_id"] == "u"
    props = dep.mcp("ontology_get_node", node_id=row["node_id"])["properties"]
    assert (props["pack_id"], props["text"]) == (SECOND, LAST)


def test_a_source_of_another_pack_gets_only_its_own_relations(dep, tmp_path):  # noqa: F811
    """가리킨 노드의 관계는 그 노드의 결과에만 있다. 원문은 같은 id의 노드가 있을 때만 관계를 낸다(#1151)."""

    def node(key, text, pack):
        out = dep.mcp("ontology_add_node", space="concept", node_type="Concept", node_id=key, pack_id=pack,
                      properties={"text": text})
        assert "error" not in out, out

    def edge(start, end, pack):
        out = dep.mcp("ontology_add_edge", from_space="concept", from_id=start, relation="related_to", to_space="concept",
                      to_id=end, pack_id=pack)
        assert "error" not in out, out

    for key, near, text, pack in (("d", "d2", FIRST, PACK), ("u", "u2", LAST, SECOND)):
        node(key, text, pack)
        node(near, "neighbour", pack)
        edge(key, near, pack)
    _load(dep, tmp_path, SECOND, [_chunk("u", LAST, "d"), _chunk("row", "sunrise daisy", "d")])
    for packs in ([SECOND], [PACK, SECOND]):
        for rerank in (False, True):
            rows = dep.mcp("ontology_query", question="sunrise", pack_ids=packs, limit=10, use_rerank=rerank)["results"]
            found = {r["node_id"]: r for r in rows}
            assert "row" in found and found["row"].get("graph_context") is None and "relations" not in found["row"]
            for key, near in (("u", "u2"), ("d", "d2")) if PACK in packs else (("u", "u2"),):
                assert [(r["from_id"], r["to_id"]) for r in found[key]["relations"]] == [(key, near)]
                assert found[key]["graph_context"]["edge_endpoints"] == {"from_id": key, "to_id": near}


def test_all_entries_use_the_same_ids(versions):  # noqa: F811
    versions.seed_node("d", props={"text": FIRST, "name": ""}, space="evidence", node_type="TextUnit")
    versions.seed_source("d", FIRST, node_id="d")
    versions.seed_source("u", LAST, node_id="d", pack=OTHER)
    assert _shown(versions.query("sunrise", pack_ids=[OTHER])["results"]) == [("u", LAST, OTHER)]
    cli = versions.cli("sunrise", "--pack-id", OTHER)
    assert cli.exit_code == 0, cli.output
    for reply in (versions.query("sunrise", pack_ids=[PACK, OTHER]), versions.rest("sunrise", pack_ids=[PACK, OTHER]),
                  json.loads(cli.stdout)):
        assert _shown(reply["results"]) == [("d", FIRST, PACK), ("u", LAST, OTHER)]


def test_revision_rows_keep_their_merge_key(versions):  # noqa: F811
    event = event_item("season", body=FIRST)
    event["content"]["chunks"] = [LAST]
    revision = versions.record(batch(event))["items"][0]["content_id"]
    versions.seed_source("plain", "sunrise daisy", node_id=revision, pack=OTHER)
    found = versions.query("sunrise", pack_ids=[PACK, OTHER])["results"]
    assert {r["node_id"] for r in found} == {revision, "plain"}
    [row] = [r for r in found if r["node_id"] == revision]
    assert set(row["text"].splitlines()) == {FIRST, LAST} and "version" in row


def test_only_unresolved_names_need_a_batch(dep, tmp_path):  # noqa: F811
    _node(dep, "book", {"text": "title"})
    _load(dep, tmp_path, PACK, [_chunk("a", FIRST, "book"), _chunk("b", LAST, "book"),
                                 _chunk("c", "sunrise daisy", "report"), _chunk("e", "sunrise mint", "report")])
    with (
        patch.object(dep.vec, "query", return_value=[]),
        patch.object(dep.graph, "read_nodes_scoped", wraps=dep.graph.read_nodes_scoped) as batch,
        patch.object(dep.graph, "get_node_by_id_scoped", wraps=dep.graph.get_node_by_id_scoped) as single,
        patch.object(dep.docs, "get_sources_scoped_exact", wraps=dep.docs.get_sources_scoped_exact) as sources,
    ):
        answer = dep.hybrid.query("sunrise", pack_ids=[PACK], use_bm25=False)
        assert len(answer) == 2
        assert {r.node_id: set(r.text.splitlines()) for r in answer} == {
            "book": {FIRST, LAST}, "report": {"sunrise daisy", "sunrise mint"}}
        assert batch.call_count == 1 and set(batch.call_args.args[0]) == {"book", "report"}
        assert sources.call_count == 1 and set(sources.call_args.args[0]) == {"report"}
        single.assert_not_called()


def test_two_packs_cannot_share_a_missing_name(dep, tmp_path):  # noqa: F811
    _load(dep, tmp_path, PACK, [_chunk("a", FIRST, "report"), _chunk("c", "sunrise daisy", "report")])
    _load(dep, tmp_path, SECOND, [_chunk("b", LAST, "report")])
    for prefer in (False, True):
        answer = dep.hybrid.query("sunrise", pack_ids=[PACK, SECOND], prefer_pack=prefer)
        assert len(answer) == 2
        assert {r.metadata["pack_id"]: set(r.text.splitlines()) for r in answer} == {
            PACK: {FIRST, "sunrise daisy"}, SECOND: {LAST}}


@pytest.mark.parametrize("incremental", [False, True])
@pytest.mark.parametrize("graph_only", [False, True])
def test_load_warns_but_keeps_the_row(dep, tmp_path, caplog, incremental, graph_only):  # noqa: F811
    """같은 외부 노드를 가리킨 두 행을 센다. 노드가 없는 문서 이름은 빼고 센다."""
    from tests.test_prepared_load import _Loads

    _node(dep, "d", {"text": FIRST})
    if graph_only:
        with _Loads(dep).raw():
            dep.docs.delete_node_doc("evidence", "d")
        assert dep.docs.get_node_doc("evidence", "d") is None
    _node(dep, "u", {"text": LAST}, SECOND)
    _load(dep, tmp_path, PACK, [_chunk("solo", FIRST, "solo")])  # 다른 팩에 노드 없이 원문만 있다(#1358).
    rows = [_chunk("u", LAST, "u"), _chunk("part", FIRST, "u"), _chunk("missing", LAST, "report"),
            _chunk("points", LAST, "solo"),
            _chunk("other", LAST, "d"), _chunk("another", FIRST, "d")]
    for _ in range(2 if incremental else 1):
        caplog.clear()
        _load(dep, tmp_path, SECOND, rows, incremental)
        assert dep.docs.get_source("other")["metadata"]["node_id"] == "d"
        assert sum("reason=chunk_names_foreign_node count=2" in line for line in caplog.messages) == 1


def test_evidence_can_name_only_a_node_in_the_file(tmp_path):
    from opencrab.pack.gates.dangling import check_pack
    from opencrab.pack.gates.score import grade_pack

    nodes = [{"id": "r", "space": "resource"}]
    nodes.extend({"id": key, "space": "evidence"} for key in ("a", "b", "c"))
    rows = [_chunk("a", FIRST, "a"), _chunk("b", LAST, "a"), _chunk("c", LAST, "outside")]
    for index, row in enumerate(rows, 1):
        row["document_id"] = "r"
        row["metadata"]["evidence_index"] = index
    _write(tmp_path / "nodes.jsonl", nodes)
    _write(tmp_path / "edges.jsonl", [])
    _write(tmp_path / "chunks.jsonl", rows)
    reason = "chunk metadata node_id 팩에 없음 c"
    assert chunk_binding_violations(nodes, rows) == [reason]
    assert check_pack(tmp_path)["reasons"] == [reason]
    assert any(reason in line for line in grade_pack(tmp_path)["gaps"])


def test_known_packs_need_no_extra_read(dep, tmp_path):  # noqa: F811
    """자기 id의 원문과 벡터가 함께 맞으면 팩을 이미 안다."""
    _seed(dep, tmp_path)
    with patch.object(dep.graph, "read_nodes_scoped", wraps=dep.graph.read_nodes_scoped) as read, patch.object(
        dep.docs, "get_sources_scoped_exact", wraps=dep.docs.get_sources_scoped_exact
    ) as sources:
        answer = dep.hybrid.query("sunrise", pack_ids=[PACK, SECOND], use_bm25=False)
        assert _shown(r.to_dict() for r in answer) == [("d", FIRST, PACK), ("u", LAST, SECOND)]
        read.assert_not_called()
        sources.assert_not_called()


def test_the_reserved_place_and_distance_follow_the_source(dep, tmp_path):  # noqa: F811
    """벡터 갈래가 놓친 원문도 새 id로 이웃과 점수를 찾는다."""
    from opencrab.ontology import query
    from opencrab.ontology.text_cues import SURE_NAMES, WordHits

    _seed(dep, tmp_path)
    search = dep.vec.query

    def miss(**kw):
        search(**kw)
        return []

    extra = {"source_id": "u", "node_id": "d", "text": LAST, "metadata": {"pack_id": SECOND, "node_id": "d"},
             SURE_NAMES: ["qx7"], "score": 1.0}
    first = [{"source_id": key, "node_id": key, "text": key, "metadata": {"pack_id": SECOND}, "score": 1.0}
             for key in ("rose", "lily")]

    def last(items, names):
        # 예약 전에는 드문 이름을 결과 창 바로 뒤에 둔다.
        return sorted(items, key=lambda item: item["node_id"] == "u")

    with (
        patch.object(dep.vec, "query", miss),
        patch.object(dep.docs, "keyword_search", return_value=WordHits(first, more=[extra])),
        patch.object(dep.hybrid, "_graph_expand", return_value=[]) as expand,
        patch.object(query, "mix_similarity", wraps=query.mix_similarity) as mix,
        patch.object(query, "raise_sure", side_effect=last) as raise_sure,
        patch.object(query, "_reserve_leg_tops", wraps=query._reserve_leg_tops) as reserve,
    ):
        rows = dep.hybrid.query("sunrise", pack_ids=[SECOND], full_scope={PACK, SECOND}, use_bm25=False, limit=2)
        items, names, window = reserve.call_args.args
        assert items[window]["node_id"] == names[0] == "u"
        assert len(rows) == 2 and "u" in [r.node_id for r in rows]
        assert expand.call_args.args[0] == ["rose", "lily", "u"]
        assert set(mix.call_args.args[1]) == {"u"} and raise_sure.call_args.args[1] == ["u"]


def test_private_node_does_not_change_the_reply(versions):  # noqa: F811
    """비공개 팩에 노드나 원문이 생겨도 다른 사용자가 받는 답은 글자까지 같다."""
    set_visibility(versions.sql, versions.principal, PACK, "public-read")
    reader = Principal(user_id=create_user(versions.sql, "reader"), is_local=False, disabled=False)
    versions.seed_source("x", FIRST, node_id="report")

    def replies():
        answers = [ask("sunrise", principal=reader, pack_ids=[PACK]) for ask in (versions.query, versions.rest)]
        assert all(_shown(a["results"]) == [("report", FIRST, PACK)] for a in answers)
        return json.dumps(answers, ensure_ascii=False)

    before = replies()
    versions.seed_source("report", "bluebell", pack=OTHER, vector=False)
    assert replies() == before
    versions.seed_node("report", pack=OTHER)
    assert replies() == before
    assert _shown(versions.query("sunrise")["results"]) == [("x", FIRST, PACK)]


@pytest.mark.parametrize("case", ["shared", "unmatched", "redirected", "own"])
def test_missing_name_stays_in_one_pack(versions, case):  # noqa: F811
    """보이는 원문 id와 맞은 행의 참조를 함께 본다. 팩마다 먼저 맞은 행으로 묶는다."""
    packs = [PACK, OTHER]
    if case == "shared":
        rows = [(PACK, "x", "report"), (OTHER, "u", "report")]
        want = [("x", PACK), ("u", OTHER)]
    elif case == "unmatched":
        packs = [OTHER]
        versions.seed_source("report", "bluebell", vector=False)
        rows = [(OTHER, "u", "report")]
        want = [("u", OTHER)]
    elif case == "redirected":
        versions.seed_node("d")
        rows = [(PACK, "x", "u"), (OTHER, "u", "d")]
        want = [("x", PACK), ("u", OTHER)]
    else:
        rows = [(PACK, "a", "a"), (PACK, "b", "a"), (OTHER, "c", "a"), (OTHER, "e", "a")]
        want = [("a", PACK), ("c", OTHER)]
    for pack, key, name in rows:
        versions.seed_source(key, f"sunrise {key}", pack=pack, node_id=name, vector=False)
    search = versions.docs.keyword_search

    def ordered(*args, **kw):
        return sorted(search(*args, **kw), key=lambda hit: hit["source_id"])

    with patch.object(versions.docs, "keyword_search", ordered):
        for rerank in (False, True):
            found = versions.hybrid.query("sunrise", pack_ids=packs, full_scope={PACK, OTHER},
                                          use_bm25=False, use_rerank=rerank)
            assert sorted((r.node_id, r.metadata["pack_id"]) for r in found) == sorted(want)
        if case == "own":
            # 이름과 같은 노드가 생기면 다른 팩의 두 행은 각각 자기 id를 쓴다.
            versions.seed_node("a")
            found = versions.hybrid.query("sunrise", pack_ids=packs, use_bm25=False)
            assert sorted(r.node_id for r in found) == ["a", "c", "e"]


@pytest.mark.parametrize("store", ["graph", "docs"])
def test_failed_lookup_uses_row_ids_once(versions, store):  # noqa: F811
    """두 번 검색해도 실패한 이름은 한 번만 읽고 세부 정보 없이 한 줄만 알린다."""
    if store == "graph":
        versions.seed_node("foreign", pack=OTHER)
        target, method = versions.graph, "read_nodes_scoped"
    else:
        versions.seed_source("foreign", "bluebell", pack=OTHER, vector=False)
        target, method = versions.docs, "get_sources_scoped_exact"
    versions.seed_source("x", FIRST, node_id="foreign", vector=False)
    versions.seed_source("y", LAST, node_id="foreign", vector=False)
    with patch.object(target, method, side_effect=RuntimeError("private detail")) as read, patch.object(
        versions.docs, "keyword_search", wraps=versions.docs.keyword_search
    ) as search:
        found = versions.hybrid.query("sunrise", pack_ids=[PACK, OTHER], use_bm25=False, prefer_pack=True)
    assert search.call_count == 2 and read.call_count == 1
    assert sorted(r.node_id for r in found) == ["x", "y"]
    [warning] = found.warnings
    assert "source" in warning and "foreign" not in warning and "private detail" not in warning


def test_range_uses_the_same_origin_as_the_result(dep, tmp_path):  # noqa: F811
    origin = {"source_ref": "garden"}
    _node(dep, "d", {"text": FIRST})
    _node(dep, "u", {"text": LAST, "provenance": origin}, SECOND)
    _load(dep, tmp_path, SECOND, [_chunk("u", LAST, "d")])
    [row] = dep.mcp("ontology_query", question="sunrise", pack_ids=[SECOND])["results"]
    assert row["node_id"] == "u" and row["metadata"]["provenance"] == origin
    assert _World(dep, tmp_path).range("u", SECOND)["provenance"] == origin


@pytest.mark.parametrize("leg", ["vector", "fts"])
def test_non_text_target_uses_source_id(versions, leg):  # noqa: F811
    """옛 행에 목록이 들어 있어도 그 행을 검색할 수 있다."""
    meta = {"pack_id": PACK, "node_id": ["report"]}
    versions.seed_source("x", FIRST, node_id=meta["node_id"], vector=False)
    vector = {"id": "x", "metadata": meta, "document": FIRST, "distance": 0.0}
    with patch.object(versions.vec, "query", return_value=[vector] if leg == "vector" else []):
        for rerank in (False, True):
            [row] = versions.query("sunrise", use_bm25=False, use_fts=leg == "fts", use_rerank=rerank)["results"]
            assert row["node_id"] == "x" and row["text"] == FIRST


def test_second_search_keeps_the_first_result_id(versions):  # noqa: F811
    """둘째 검색에서만 다른 팩이 같은 이름을 쓰면 첫 검색에서 정한 id를 유지한다."""
    versions.seed_source("x", FIRST, node_id="report", vector=False)
    versions.seed_source("y", LAST, node_id="report", pack=OTHER, vector=False)
    versions.seed_source("z", "sunrise daisy", pack=OTHER, vector=False)
    search = versions.docs.keyword_search

    def limited(*args, **kw):
        hits = search(*args, **kw)
        if len(kw["pack_ids"]) == 1:
            return hits
        return sorted((h for h in hits if h["source_id"] != "y"), key=lambda h: h["source_id"], reverse=True)

    with patch.object(versions.docs, "keyword_search", limited):
        found = versions.hybrid.query("sunrise", pack_ids=[PACK, OTHER], prefer_pack=True,
                                      use_bm25=False, use_rerank=False)
    assert sorted((r.node_id, r.metadata["pack_id"]) for r in found) == [("report", PACK), ("y", OTHER), ("z", OTHER)]
