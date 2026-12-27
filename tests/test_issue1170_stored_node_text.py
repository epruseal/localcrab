"""저장된 노드를 다른 내용으로 쓴 요청의 답이 무엇이 다른지 말한다(#1170). 저장된 것은 바뀌지 않는다."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from opencrab.auth import create_user, principal_scope
from opencrab.common.graph_identity import (
    NodeIdentityConflict,
    StoredNodeDiffersError,
    different_properties,
)
from opencrab.ontology.builder import node_write_conflict
from opencrab.pack.ownership import create_pack
from opencrab.versions import write as version_write
from opencrab.versions.errors import VersionWriteError
from opencrab.versions.request import parse_batch
from tests._pack_dates_env import raw_write
from tests._version_env import PACK, batch, law_item
from tests.test_issue1090_claim_status import _rest, dep, every_store, one_store  # noqa: F401
from tests.test_issue1092_provenance import MODES

SECRET = "비밀값"
END = "; this item was not written. Use ontology_update_node to change editable properties."
STORED = {"name": f"옛 {SECRET}", "note": SECRET, "size": 1}


def _node(properties, node_type="Topic", node_id="c1", space="concept"):
    return {"space": space, "node_type": node_type, "node_id": node_id, "properties": properties}


def _rows(dep):  # noqa: F811
    return dep.graph.get_nodes_by_id("c1"), dep.docs.get_node_docs_by_id("c1"), dep.vec.get_by_id("c1")


def _ingest(dep, node):  # noqa: F811
    out = dep.mcp("pack_ingest", pack_id=PACK, nodes=[node])
    return out, (out["node_errors"] or [None])[0]


def _answers(dep, node):  # noqa: F811
    """입구 넷의 거부 문장. 저장됐으면 ``None``이다."""
    added = dep.mcp("ontology_add_node", pack_id=PACK, **node)
    rest = _rest(dep, lambda api, auth, ctx: api.add_node(api.NodeRequest(**node, pack_id=PACK), auth, ctx))
    dep.patch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "crabharness"))
    promoted = dep.mcp("harness_promotion_apply", pack_id=PACK, package={
        "package_id": "p", "mission_id": "m", "run_id": "r", "nodes": [node], "edges": []})
    assert "error" not in rest or rest["code"] == 422
    return [added.get("error"), rest.get("error"), _ingest(dep, node)[1],
            promoted["errors"][0]["error"] if promoted.get("errors") else None]


@every_store
def test_every_entry_names_what_differs_and_writes_nothing(dep):  # noqa: F811
    assert _answers(dep, _node(STORED)) == [None] * 4  # 같은 내용은 다시 보내도 성공이다.
    before = _rows(dep)
    for node, what in (
        (_node({**STORED, "name": "새 이름"}), "these properties differ: 'name'"),
        (_node({**STORED, "more": SECRET}), "these properties differ: 'more'"),
        (_node({"name": "새 이름"}), "these properties differ: 'name', 'note', 'size'"),
        (_node({**STORED, "size": 1.0}), "these properties differ: 'size'"),
        (_node(STORED, "Concept"), "it is stored as concept/Topic"),
        (_node({**STORED, "note": "다른 말"}, "File", space="resource"),
         "it is stored as concept/Topic; these properties differ: 'note'"),
    ):
        want = f"c1: this pack already has this node; {what}{END}"
        assert _answers(dep, node) == [want] * 4
        # 벡터가 없는 구성은 그래프 저장소가 거부한다. 문장은 같다.
        with pytest.raises(StoredNodeDiffersError) as caught:
            raw_write(dep.sql, lambda node=node: dep.graph.upsert_node(
                node["node_type"], "c1", {**node["properties"], "pack_id": PACK,
                                          "owner_id": dep.principal.user_id}, node["space"]), PACK)
        assert str(caught.value) == want
        out, _ = _ingest(dep, node)
        assert (out["retryable"], out["reject_codes"]) == (False, ["node_identity_conflict"])
    assert _rows(dep) == before


@every_store
def test_a_node_of_another_pack_gives_the_old_answer(dep):  # noqa: F811
    create_pack(dep.sql, create_user(dep.sql, "someone"), "hidden")
    raw_write(dep.sql, lambda: dep.graph.upsert_node("Topic", "c1", {"pack_id": "hidden", "note": SECRET}, "concept"), "hidden")
    assert set(_answers(dep, _node({"note": "x"}))) == {"c1: identity is already attributed to a different pack"}
    if dep.mode == "single":
        return  # 단일 파일은 다른 팩의 노드에 닿는 쓰기를 먼저 막는다.
    # 소유 검사 뒤에 생긴 노드도 저장소가 이름을 적지 않는다.
    with pytest.raises(NodeIdentityConflict) as caught:
        raw_write(dep.sql, lambda: dep.graph.upsert_node("Topic", "c1", {"pack_id": PACK, "note": "x"}, "concept"), PACK)
    assert str(caught.value) == "node identity conflict: c1" and type(caught.value) is NodeIdentityConflict


@pytest.mark.parametrize("dep", [MODES[0], MODES[2]], indirect=True)
def test_a_node_without_a_pack_gives_the_old_answer(dep):  # noqa: F811
    raw_write(dep.sql, lambda: dep.graph.upsert_node("Topic", "c1", {"note": SECRET}, "concept"), PACK)
    node = _node({"note": "x"})
    assert dep.mcp("ontology_add_node", pack_id=PACK, **node)["error"] == "node identity conflict: c1"
    assert _ingest(dep, node)[1] == "c1: node id already names a different node; this item was not written"


@one_store
def test_a_text_names_the_node_that_has_its_id(dep):  # noqa: F811
    dep.mcp("ontology_add_node", pack_id=PACK, **_node(STORED))
    for as_node in (True, False):
        out = dep.mcp("pack_ingest", pack_id=PACK, text="본문", source_id="c1", text_as_node=as_node)
        [error] = out["node_errors"]
        assert "c1: this pack already has this node; it is stored as concept/Topic; " in error and SECRET not in error
        assert (out["retryable"], out["reject_codes"]) == (False, ["node_identity_conflict"])


def test_a_long_list_of_names_is_cut():
    names = [f"k{i}" for i in range(8)]
    assert different_properties(dict.fromkeys(names, 1), {}, names) == "'k0', 'k1', 'k2', 'k3', 'k4' and 3 more"
    assert different_properties({"n" * 100: 1}, {}, ["n" * 100]) == repr("n" * 60 + "...")
    assert different_properties({"a": float("nan"), "b": True}, {"a": 1, "b": 1}, ["a", "b"]) == "'a', 'b'"
    assert different_properties({"": 1, "x, y": 1}, {}, ["", "x, y"]) == "'', 'x, y'"
    assert different_properties({"a": {"x": 1, "y": 2}}, {"a": {"y": 2, "x": 1}}, ["a", "c"]) == ""


@pytest.mark.parametrize("dep", MODES[1:], indirect=True)  # 판본은 단일 파일과 PostgreSQL에 있다.
def test_a_version_write_names_the_properties_it_did_not_change(dep):  # noqa: F811
    def record(channel="mcp", dry_run=False, version_key="rev1", jurisdiction="KR", **properties):
        item = law_item(body="본문", version_key=version_key, jurisdiction=jurisdiction)
        item["target"]["properties"] = properties
        given = batch(item, dry_run=True) if dry_run else batch(item)
        with principal_scope(dep.principal):
            return version_write.record_versions(given, graph=dep.graph, docs=dep.docs, vec=dep.vec, sql=dep.sql,
                                                 principal=dep.principal, channel=channel)

    target = law_item()["target"]["logical_id"]
    first = record(title="법", note=SECRET)
    assert first["items"][0]["result"] == "recorded" and "warnings" not in first
    kept = dep.graph.get_nodes_by_id(target)
    assert "warnings" not in record(title="법", note=SECRET) and "warnings" not in record(title="법")
    for dry_run in (False, True):
        out = record(title="다른 법", note=SECRET, more=SECRET, dry_run=dry_run)
        assert out["items"][0]["result"] == "unchanged" and out["warnings"] == [
            f"{target}: a version write does not change the properties of a stored target; "
            "these differ from target.properties: 'more', 'title'"]
    assert "warnings" not in record("loader", title="다른 법")
    assert "warnings" not in record(title="법", pack=PACK)  # 서버가 옮겨 적는 이름이다.
    # 새 판본을 기록하는 답에도 경고가 있다.
    out = record(version_key="rev2", jurisdiction="US", title="다른 법")
    assert out["items"][0]["result"] == "recorded" and "'title'" in out["warnings"][0]
    assert dep.graph.get_nodes_by_id(target) == kept


@one_store
def test_a_target_of_another_pack_gives_no_warning(dep):  # noqa: F811
    """노드와 등록부의 팩이 어긋난 저장소다. 소유를 거부한 답은 이름을 적지 않는다."""
    create_pack(dep.sql, create_user(dep.sql, "someone"), "hidden")
    planner = object.__new__(version_write._Planner)
    planner.pack, planner.channel, planner.warnings = PACK, "mcp", {}
    planner.conn = _Rows(("hidden", "valid"), ("Document", "resource", json.dumps({"pack_id": PACK, "note": SECRET})))
    item = parse_batch(batch(law_item())).items[0]
    with pytest.raises(VersionWriteError, match="version_owner_mismatch"):
        planner.target(item)
    assert planner.warnings == {}
    planner.conn = _Rows((PACK, "valid"), planner.conn.rows[1])
    planner.target(item)
    assert "'title'" in next(iter(planner.warnings))


class _Rows:
    """논리 대상의 행과 노드의 행을 차례로 준다."""

    def __init__(self, *rows):
        self.rows = rows
        self._left = list(rows)

    def execute(self, _sql, _params):
        row = self._left.pop(0)
        return SimpleNamespace(fetchone=lambda: row)


@pytest.mark.parametrize("dep", [MODES[0]], indirect=True)
@pytest.mark.parametrize("column, inside, place", [
    (None, {"note": SECRET}, "(unreadable)/Topic"),
    ("resource", "concept", "resource/Topic"),
    ("concept", "resource", None),
    ("x" * 70, "concept", "(unreadable)/Topic"),
])
def test_both_checks_say_the_same_of_a_damaged_row(dep, column, inside, place):  # noqa: F811
    """열과 속성의 공간이 어긋난 행이다. 임베딩하기 전의 검사와 저장소의 검사가 같은 행을 같은 규칙으로 본다."""
    stored = {"id": "c1", "pack_id": PACK, "owner_id": dep.principal.user_id, "space": inside, "note": "x"}
    dep.graph._conn.execute("INSERT INTO graph_nodes (node_type, node_id, space_id, properties) VALUES (?, ?, ?, ?)",
                            ("Topic", "c1", column, json.dumps(stored)))
    dep.graph._conn.commit()
    sent = {"pack_id": PACK, "owner_id": dep.principal.user_id, "note": "y"}
    with pytest.raises(StoredNodeDiffersError) as caught:
        dep.graph.upsert_node("Topic", "c1", sent, "concept")
    assert str(caught.value) == str(node_write_conflict(dep.graph, "Topic", "c1", sent, "concept"))
    assert SECRET not in str(caught.value) and "'note'" in str(caught.value)
    assert (f"it is stored as {place};" in str(caught.value)) if place else ("it is stored as" not in str(caught.value))
