"""다른 팩의 노드를 가리키는 원문은 자기 id로 검색된다."""

import json
import sqlite3
from unittest.mock import patch

import pytest

from opencrab.auth import principal_scope
from opencrab.pack import load
from opencrab.pack.gates.chunk_bindings import chunk_binding_violations
from tests._version_env import OTHER, PACK, batch, event_item
from tests.test_issue1092_provenance import _write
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
                    outcome = dep.hybrid.query("sunrise", pack_ids=packs, use_rerank=rerank,
                                               use_bm25=leg in ("all", "bm25"), use_fts=leg in ("all", "fts"))
                    want = [("d", FIRST, PACK)] if PACK in packs else []
                    assert _shown(r.to_dict() for r in outcome) == [*want, ("u", LAST, SECOND)], (leg, rerank, packs)


def test_the_result_opens_the_source_node(dep, tmp_path):  # noqa: F811
    _seed(dep, tmp_path)
    [row] = dep.mcp("ontology_query", question="sunrise", pack_ids=[SECOND])["results"]
    props = dep.mcp("ontology_get_node", node_id=row["node_id"])["properties"]
    assert (props["pack_id"], props["text"]) == (SECOND, LAST)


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
    with patch.object(dep.vec, "query", return_value=[]), patch.object(
        dep.graph, "read_nodes_scoped", wraps=dep.graph.read_nodes_scoped
    ) as batch, patch.object(dep.graph, "get_node_by_id_scoped", wraps=dep.graph.get_node_by_id_scoped) as single:
        answer = dep.hybrid.query("sunrise", pack_ids=[PACK], use_bm25=False)
        assert {r.node_id: set(r.text.splitlines()) for r in answer} == {
            "book": {FIRST, LAST}, "report": {"sunrise daisy", "sunrise mint"}}
        assert batch.call_count == 1 and set(batch.call_args.args[0]) == {"book", "report"}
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
    rows = [_chunk("u", LAST, "u"), _chunk("part", FIRST, "u"), _chunk("missing", LAST, "report"),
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
    with patch.object(dep.graph, "read_nodes_scoped", wraps=dep.graph.read_nodes_scoped) as read:
        answer = dep.hybrid.query("sunrise", pack_ids=[PACK, SECOND], use_bm25=False)
        assert _shown(r.to_dict() for r in answer) == [("d", FIRST, PACK), ("u", LAST, SECOND)]
        read.assert_not_called()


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
    with (
        patch.object(dep.vec, "query", miss),
        patch.object(dep.docs, "keyword_search", return_value=WordHits(more=[extra])),
        patch.object(dep.hybrid, "_graph_expand", return_value=[]) as expand,
        patch.object(query, "mix_similarity", wraps=query.mix_similarity) as mix,
        patch.object(query, "raise_sure", wraps=query.raise_sure) as raise_sure,
    ):
        [row] = dep.hybrid.query("sunrise", pack_ids=[SECOND], use_bm25=False, limit=1)
        assert row.node_id == "u" and expand.call_args.args[0] == ["u"]
        assert set(mix.call_args.args[1]) == {"u"} and raise_sure.call_args.args[1] == ["u"]
