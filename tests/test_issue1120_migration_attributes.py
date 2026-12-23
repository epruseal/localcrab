"""판본 이관이 없앨 속성의 보고와 개정본의 출처(#1120).

계획은 지울 원문 행과 벡터 행에만 있는 속성을 센다. 개정본의 내용 속성으로 옮긴 출처는 어느 갈래로 찾아도
같게 나온다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from opencrab.auth import principal_scope
from opencrab.services.result_caps import _SOURCE_LOCATOR_VERSION
from opencrab.stores._source_integrity import strict_utf8_digest
from opencrab.stores.sql_store import shared_write_unit
from opencrab.versions.errors import VersionWriteError
from tests._version_env import PACK, batch, law_item
from tests._version_search_env import SearchEnv
from tests.test_versioned_search_response import revisions
from tests.test_versions_migration import apply, build, node, plan

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                                reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

A, B = "https://example.org/a.pdf", "https://example.org/b.pdf"
FULL = {"source_ref": A, "location": {"page": 3, "article": "제3조"}, "retrieved_at": "2026-12-01"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = SearchEnv(tmp_path / "store", monkeypatch)
    yield e
    e.close()


def put(env, slot, text, owner="x", *, source=None, vector=None):
    """옛 행 하나. ``source``와 ``vector``는 각 행의 메타데이터에 더할 속성이고 ``None``이면 그 행이 없다."""
    base = {"pack_id": PACK} | ({} if owner is None else {"node_id": owner})
    with shared_write_unit(env.sql):
        env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
        env.shared._uow.requested_pack = PACK
        if source is not None:
            env.docs.upsert_source(slot, text, {**base, **source})
        if vector is not None:
            env.vec.upsert_precomputed([text], [{**base, **vector}], [slot], [[0.1, 0.2, 0.3, 0.4]])


def item(key="x", version="rev1", *, props=None, **kwargs):
    out = law_item(key, version, **kwargs)
    out["content"]["properties"].update(props or {})
    return out


def lost(report, index=0):
    assert report["ok"], report
    return report["targets"][index]["attributes_lost"]


# -- 계획 ----------------------------------------------------------------------

def test_the_plan_counts_the_names_that_only_the_deleted_rows_have(env):
    env.seed_node("x", props={"degree": 0, "title": "x"})
    row = {"source_url": A, "article": "3", "title": "x", "tags": "['a', 'b']"}
    stamps = {"empty": "", "source": PACK, "source_id": "x", "char_start": 0, "char_end": 4, "document_id": "d",
              "user_id": env.user_id, "space": "evidence", "evidence_index": 1}
    put(env, "x", "body", source={**row, **stamps}, vector={**row, "source": "pack_create", "score": 1})
    put(env, "x#1", "chunk one", source={"source_url": A, "provenance": {"source_ref": A, "location": {"page": 1},
                                                                         "retrieved_at": ""}})
    put(env, "x#2", "chunk two", vector={"url": B})
    texts = {"body": "body", "chunks": ["chunk one", "chunk two"]}

    before = env.counts()
    report = plan(env, build(env, item(**texts)))
    assert lost(report) == {"article": 1, "provenance.location": 1, "provenance.source_ref": 1, "score": 1,
                            "source_url": 2, "tags": 1, "url": 1}
    assert report["attributes_lost"] == lost(report)
    assert A not in json.dumps(report) and B not in json.dumps(report)
    assert env.counts() == before

    moved = {"provenance": {"source_ref": A, "location": {"article": "3"}}, "tags": ["a", "b"], "score": 1}
    assert lost(plan(env, build(env, item(props=moved, **texts)))) == {"provenance.location": 1, "url": 1}
    # 값이 다르면 남은 것이 아니다.
    moved = {"provenance": {"source_ref": B, "location": {"article": 3}}, "tags": ["a"], "score": True}
    assert lost(plan(env, build(env, item(props=moved, **texts)))) == {
        "article": 1, "provenance.location": 1, "provenance.source_ref": 1, "score": 1, "source_url": 2, "tags": 1}


def test_a_text_that_no_revision_holds_keeps_nothing(env):
    env.seed_node("x", props={"degree": 0, "title": "x"})
    put(env, "x", "gone", source={"source_url": A})
    report = plan(env, build(env, item(body="body", props={"provenance": {"source_ref": A}})))
    assert report["errors"] == ["legacy_text_not_preserved"]
    assert report["attributes_lost"] == {"source_url": 1}


def test_only_the_names_that_a_writer_adds_are_left_out(env):
    env.seed_node("x", props={"degree": 0, "title": "x"})
    row = {"subject_id": "S-001", "tenant_id": "t", "created_by": "김", "source_doc": "obsidian",
           "source_key": "x", "source_url": A}
    put(env, "x", "body", source={**row, "\ud800a": 1, "user_id": "u", "owner_id": "u", "source": "pack_ingest", "source_id": "x"})
    put(env, A, "chunk", source={"source_url": A, "source_id": A})
    report = plan(env, build(env, item(body="body", chunks=["chunk"])))
    assert lost(report) == {**dict.fromkeys(row, 1), "source_url": 2, "\\ud800a": 1}
    json.dumps(report, ensure_ascii=False).encode()


def test_a_dotted_name_is_not_a_field_of_the_origin(env):
    env.seed_node("x", props={"degree": 0, "title": "x"})
    flat, inside = {"provenance.source_ref": A}, {"provenance": {"source_ref": A}}
    texts = {"body": "body", "chunks": ["chunk one"]}
    put(env, "x", "body", source=flat)
    put(env, "x#1", "chunk one", source=inside)
    name = "provenance.source_ref"
    for moved, want in ((flat, {name: 1}), (inside, {f'"{name}"': 1}), ({**flat, **inside}, {}),
                        ({}, {name: 1, f'"{name}"': 1})):
        assert lost(plan(env, build(env, item(props=moved, **texts)))) == want, moved


def test_a_location_with_an_old_name_added_still_holds_the_first_one(env):
    env.seed_node("x", props={"degree": 0, "title": "x"})
    put(env, "x", "body", source={"provenance": {"location": {"page": 1, "section": "2"}}, "article": "3"})
    for page, want in ((1, {}), (2, {"provenance.location": 1})):
        location = {"page": page, "section": "2", "article": "3"}
        moved = {"provenance": {"location": location}}
        assert lost(plan(env, build(env, item(body="body", props=moved)))) == want


@pytest.mark.parametrize("ref, want", [("doi:10.1/x", {}), ("https://doi.org/10.1/x", {}), ("10.1/x", {"doi": 1}),
                                       ("pmid:10.1/x", {"doi": 1}), (None, {"doi": 1})])
@pytest.mark.parametrize("stored", ["https://doi.org/10.1/x", "?"])
def test_the_number_of_a_paper_moves_to_the_address_with_its_name(env, ref, want, stored):
    want = want if stored != "?" else {"doi": 1}  # 번호가 아닌 값은 주소로 옮겨지지 않는다.
    env.seed_node("x", props={"degree": 0, "title": "x"})
    put(env, "x", "zz-near omega body", source={"doi": stored})
    path = build(env, item(body="zz-near omega body", props={"provenance": {"source_ref": ref} if ref else {}}))
    assert lost(plan(env, path)) == want


def test_a_value_on_the_node_that_stays_is_not_lost(env):
    env.seed_node("x", props={"degree": 0, "title": "x", "url": A})
    put(env, "x", "body", source={"url": A, "author": "김"})
    keep = node("x")
    keep["properties"]["url"] = A
    assert lost(plan(env, build(env, item(body="body"), nodes=[keep]))) == {"author": 1}


def test_each_text_is_compared_with_the_revisions_that_hold_it(env):
    env.seed_node("x", props={"degree": 0, "title": "x"})
    put(env, "x", "one", source={"source_url": A})
    put(env, "x#2", "two", source={"source_url": B})
    first = {"props": {"provenance": {"source_ref": A}}, "valid_to": "2026-07-01"}
    second = {"version": "rev2", "valid_from": "2026-07-01"}
    wrong = plan(env, build(env, item(body="one", **first),
                            item(body="two", props={"provenance": {"source_ref": A}}, **second)))
    assert lost(wrong) == {"source_url": 1}
    right = plan(env, build(env, item(body="one", **first),
                            item(body="two", props={"provenance": {"source_ref": B}}, **second)))
    assert lost(right) == right["attributes_lost"] == {}


def test_one_text_in_two_revisions_needs_the_value_in_both(env):
    env.seed_node("x", props={"degree": 0, "title": "x"})
    put(env, "x", "same", source={"source_url": A})
    moved = {"provenance": {"source_ref": A}}
    first = item(body="same", props=moved, valid_to="2026-07-01")
    assert lost(plan(env, build(env, first, item(version="rev2", body="same", valid_from="2026-07-01")))) == {
        "source_url": 1}
    assert lost(plan(env, build(env, first, item(version="rev2", body="same", props=moved,
                                                 valid_from="2026-07-01")))) == {}


def test_a_plan_with_lost_names_can_be_applied_and_restarted(env, monkeypatch):
    from opencrab.versions import write

    for key in ("x", "y"):
        env.seed_node(key, props={"degree": 0, "title": key})
        put(env, key, "body", key, source={"source_url": A}, vector={"source_url": A})
    path = build(env, item("x", body="body"), item("y", body="body"))
    approved = plan(env, path)
    assert approved["ok"] and approved["attributes_lost"] == {"source_url": 2}
    old = json.loads(json.dumps(approved))
    for part in (old, *old["targets"]):
        del part["attributes_lost"]

    def refused():
        for restart in (False, True):
            with pytest.raises(VersionWriteError, match="migration_plan_changed"):
                apply(env, path, old, restart=restart)

    def fail_second(conn):
        if conn.execute("SELECT last_seq FROM record_clock").fetchone()[0] == 2:
            raise RuntimeError("injected")

    refused()
    with monkeypatch.context() as patch:
        patch.setattr(write, "_before_commit_hook", fail_second)
        with pytest.raises(RuntimeError, match="injected"):
            apply(env, path, approved)
    assert env.counts()["last_seq"] == 1
    refused()
    assert apply(env, path, approved, restart=True)["ok"]
    assert env.counts()["last_seq"] == 2 and env.violations() == {}
    assert plan(env, path)["attributes_lost"] == {}
    refused()


# -- 읽기 ----------------------------------------------------------------------

def read_range(env, source_id, text):
    from opencrab.mcp import tools

    env.monkeypatch.setattr(tools, "_get_context", env.context)
    locator = {"version": _SOURCE_LOCATOR_VERSION, "source_id": source_id, "pack_id": PACK,
               "source_digest": strict_utf8_digest(text)}
    with principal_scope(env.principal):
        got = tools.dispatch_tool("ontology_get_source_range", {"source_locator": locator, "offset_bytes": 0,
                                                                "length_bytes": 8000})
    assert got.get("text") == text, got
    return got.get("provenance")


def origins(env, **args):
    """검색 결과의 id마다 출처. 접힌 구성원도 넣는다."""
    resp = env.query("omega", limit=20, **args)
    return {key: hit["metadata"].get("provenance") for key, hit in revisions(resp).items()}


ROWS_ONLY = {"use_bm25": False}  # 노드 색인을 끄면 개정본은 원문 행으로만 맞는다.


def test_a_moved_origin_is_the_same_on_each_path_after_the_migration(env):
    env.seed_node("x", props={"degree": 0, "title": "x"})
    put(env, "x", "zz-near omega body", source={"source_url": A, "article": "제3조"})
    put(env, "x#1", "zz-near omega chunk", source={"source_url": A}, vector={"source_url": A})
    path = build(env, item(body="zz-near omega body", chunks=["zz-near omega chunk"], props={"provenance": FULL}))
    approved = plan(env, path)
    assert lost(approved) == {}
    apply(env, path, approved)
    revision = approved["targets"][0]["items"][0]["content_id"]
    for args in (ROWS_ONLY, {}, {"use_rerank": False}, {**ROWS_ONLY, "use_rerank": False}):
        assert origins(env, **args) == {revision: FULL}, args
    assert read_range(env, revision, "zz-near omega body") == FULL
    assert read_range(env, f"{revision}#1", "zz-near omega chunk") == FULL


def test_each_folded_revision_gives_its_own_origin(env):
    text = "zz-near omega same body"
    out = env.record(batch(*[item("law:F:1", name, body=text, source_key=f"src-{name}", parallel_key={"target": name},
                                  props={"provenance": {"source_ref": ref}}) for name, ref in (("a", A), ("b", B))]))
    first, second = (i["content_id"] for i in out["items"])
    want = {first: {"source_ref": A}, second: {"source_ref": B}}
    resp = env.query("omega", limit=20, **ROWS_ONLY)
    assert [len(r["metadata"]["folded_duplicates"]["members"]) for r in resp["results"]] == [1]
    assert origins(env, **ROWS_ONLY) == origins(env) == want
    assert read_range(env, first, text) == want[first] and read_range(env, second, text) == want[second]


@pytest.mark.parametrize("space, kind, want", [("evidence", "TextUnit", {"source_ref": A}),
                                               ("resource", "Document", None)])
def test_old_names_on_a_revision_follow_the_rule_of_its_space(env, space, kind, want):
    entry = item(body="zz-near omega body", props={"url": A})
    entry["target"].update(space=space, node_type=kind)
    entry["content"]["node_type"] = kind
    revision = env.record(batch(entry))["items"][0]["content_id"]
    assert origins(env, **ROWS_ONLY) == origins(env) == {revision: want}
    assert read_range(env, revision, "zz-near omega body") == want


def test_a_plain_row_does_not_get_the_origin_of_a_revision_that_it_names(env, monkeypatch):
    out = env.record(batch(item(body="zz-close omega body", props={"provenance": FULL})))
    revision = out["items"][0]["content_id"]
    put(env, "doc:plain", "zz-near omega plain", None, source={"content_id": revision}, vector={"content_id": revision})
    reads = []
    real = env.hybrid._read_node
    monkeypatch.setattr(env.hybrid, "_read_node", lambda key, packs: reads.append(key) or real(key, packs))
    resp = env.query("omega", limit=20, **ROWS_ONLY)
    found = {r["node_id"]: r["metadata"].get("provenance") for r in resp["results"]}
    assert found == {"doc:plain": None, revision: FULL}
    assert sorted(reads) == sorted(["doc:plain", revision])  # 결과마다 그 결과의 id로 한 번 읽는다(#1149).
    assert read_range(env, "doc:plain", "zz-near omega plain") is None


def test_a_failed_node_read_does_not_stop_the_text(env, monkeypatch):
    out = env.record(batch(item(body="zz-near omega body", props={"provenance": FULL})))
    revision = out["items"][0]["content_id"]

    def fail(*_args, **_kwargs):
        raise RuntimeError("injected")

    monkeypatch.setattr(env.graph, "get_node_by_id_scoped", fail)
    monkeypatch.setattr(env.graph, "scoped_node_query", fail)
    assert origins(env, **ROWS_ONLY) == {revision: None}
    assert read_range(env, revision, "zz-near omega body") is None


def check_plain_rows_with_a_reserved_name(env):
    """판본을 설치하지 않은 저장소의 옛 일반 행. id의 모양이 개정본과 같아도 다른 노드의 출처가 붙지 않는다."""
    from opencrab.versions import owned

    with env.monkeypatch.context() as patch:
        patch.setattr(owned, "is_reserved", lambda value: False)
        env.seed_node("vrev:old", props={"provenance": FULL})
        for key in ("vrev:old", "vrev:old#1"):
            env.seed_source(key, f"zz-near omega {key}")
    found = {r["node_id"]: r["metadata"].get("provenance") for r in env.query("omega", limit=20, **ROWS_ONLY)["results"]}
    assert found == {"vrev:old": FULL, "vrev:old#1": None}  # id가 같은 노드의 출처만 온다(#1149).
    for key, want in found.items():
        assert read_range(env, key, f"zz-near omega {key}") == want


def test_plain_rows_with_a_reserved_name_do_not_get_an_origin(tmp_path, monkeypatch):
    env = SearchEnv(tmp_path / "plain", monkeypatch, install=False)
    try:
        check_plain_rows_with_a_reserved_name(env)
    finally:
        env.close()
