"""#1089, #788: the grammar says what its names mean, and evidence can point at a resource or a subject."""

from __future__ import annotations

import json
import re
import sqlite3
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from opencrab.auth import principal_scope
from opencrab.cli import main
from opencrab.grammar.manifest import META_EDGES, SPACES, all_relations
from opencrab.grammar.meanings import (
    NODE_TYPE_MEANINGS,
    PREFIXES,
    RELATION_MEANINGS,
    SPACE_TERMS,
    GrammarNameError,
    describe_meanings,
)
from opencrab.grammar.validator import describe_grammar
from opencrab.ontology.extractor import LLMExtractor
from opencrab.pack.build import Pack
from opencrab.pack.gates.grammar_fit import fits
from opencrab.pack.load import load_edges, load_nodes
from opencrab.pack.normalize import resolve_edge
from tests._version_env import PACK
from tests.test_issue644_rest_request_input import api, data_dir, rest  # noqa: F401 -- fixtures
from tests.test_mcp_protocol_2026 import MODERN_META
from tests.test_query_text_1068 import _ask, _call, _node, _only, env  # noqa: F401 -- env is a fixture
from tests.test_tool_details_531 import LOCAL, _request

with_stores = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                                 reason="FTS5 contentless_delete needs SQLite 3.43 or newer")
TRIPLES = [(e["from_space"], name, e["to_space"]) for e in META_EDGES for name in e["relations"]]


# ---------------------------------------------------------------------------
# The canonical tables
# ---------------------------------------------------------------------------


def test_every_name_has_a_meaning_and_no_meaning_lacks_a_name():
    assert set(NODE_TYPE_MEANINGS) == {t for spec in SPACES.values() for t in spec["node_types"]}
    assert {(a, name, b) for (a, b), names in RELATION_MEANINGS.items() for name in names} == set(TRIPLES)
    assert set(SPACE_TERMS) <= set(SPACES)
    entries = [*NODE_TYPE_MEANINGS.values(), *(e for names in RELATION_MEANINGS.values() for e in names.values())]
    texts = [entry["meaning"] for entry in entries] + [spec["description"] for spec in SPACES.values()]
    assert all(text.strip() and text.endswith(".") for text in texts)


def test_every_note_names_relations_that_exist():
    notes = [e["note"] for names in RELATION_MEANINGS.values() for e in names.values() if "note" in e]
    assert notes
    for note in notes:
        named = re.findall(r"`([^`]*)`", note)
        assert named and {tuple(name.split()) for name in named} <= set(TRIPLES), note


def test_every_standard_term_has_a_known_prefix():
    answers = [describe_meanings(space=space) for space in SPACES]
    terms = re.findall(r'"(?:standard|term)": "([^"]*)"', json.dumps(answers))
    assert terms and all(re.fullmatch(r"[a-z]+:[A-Za-z]+", term) for term in terms)
    assert {term.split(":", 1)[0] for term in terms} == set(PREFIXES)
    cites = describe_meanings("evidence", "cites")["prefixes"]
    assert set(cites) == {"dcterms", "prov"}
    assert not describe_meanings(relation="supports")["prefixes"]


def test_subclass_of_has_a_term_only_for_two_classes_or_two_concepts():
    [found] = describe_meanings(relation="subclass_of")["relations"]
    assert "transitive" not in found
    cases = {
        (a, b): (case["term"], case.get("transitive"))
        for case in found["standard"] for a in case["from_type"] for b in case["to_type"]
    }
    concepts = ("Concept", "Topic")
    assert cases == {
        ("Class", "Class"): ("rdfs:subClassOf", True),
        **{(a, b): ("skos:broader", None) for a in concepts for b in concepts},
    }


def test_a_space_has_a_term_only_if_it_fits_every_type():
    resource = describe_meanings(space="resource")["space"]
    assert "standard" not in resource
    types = {t["name"]: t.get("standard") for t in resource["node_types"]}
    assert (types["CrawlRun"], types["Document"], types["Tool"]) == ("prov:Activity", "prov:Entity", None)
    assert describe_meanings(space="evidence")["space"]["standard"] == "prov:Entity"


def test_a_name_with_a_wider_meaning_than_a_standard_term_has_none():
    # A pack stores an author as an Org that owns a work, and evidence supports a claim without citing it.
    assert "standard" not in NODE_TYPE_MEANINGS["Org"]
    assert "standard" not in RELATION_MEANINGS["subject", "resource"]["owns"]
    for relation in ("supports", "contradicts", "evidenced_by"):
        assert all("standard" not in r for r in describe_meanings(relation=relation)["relations"])


# ---------------------------------------------------------------------------
# The lookup, by MCP, REST, and CLI
# ---------------------------------------------------------------------------


def _mcp(args, **params):
    result = _request(LOCAL, "tools/call", name="ontology_manifest", arguments=args, **params)
    return json.loads(result["content"][0]["text"]), result.get("isError")


def _get(api, args):  # noqa: F811
    return api.client.get("/api/manifest", params=args, headers=api.headers)


def _cli(args, *extra):
    options = [part for name, value in args.items() for part in (f"--{name}", value)]
    return CliRunner().invoke(main, ["manifest", *options, *extra])


@pytest.mark.parametrize("args", [
    {}, {"space": "policy"}, {"relation": "supports"}, {"space": "evidence", "relation": "cites"},
    {"space": "lever", "relation": "owns"}, {"space": "claim", "relation": "describes"},
    {"space": "community", "relation": "summarizes"}, {"space": "lever", "relation": "affects"},
])
def test_the_three_ways_give_the_same_answer(api, args):  # noqa: F811
    answer, is_error = _mcp(args)
    assert not is_error
    response = _get(api, args)
    assert response.status_code == 200
    assert response.json() == answer == json.loads(_cli(args, "--json-output").output)


@pytest.mark.parametrize("args", [
    {"space": "nowhere"}, {"relation": "likes"}, {"space": "evidence", "relation": "likes"},
    {"space": ""}, {"space": "nowhere", "relation": ""},
])
def test_an_unknown_name_is_refused_with_the_known_names(api, args):  # noqa: F811
    known = {"space": list(SPACES), "relation": all_relations()}
    wrong = {arg: known[arg] for arg, name in args.items() if name not in known[arg]}
    refused, is_error = _mcp(args)
    assert is_error is True
    assert _mcp(args, _meta=MODERN_META) == (refused, True)
    assert refused == {"error": "unknown_grammar_name", "detail": refused["detail"], "allowed": wrong}
    assert all(name in refused["detail"] for names in wrong.values() for name in names)
    assert refused["detail"].count("older grammar") == 1  # #1299: 저장된 옛 이름은 다른 도구에 나온다.
    response = _get(api, args)
    assert (response.status_code, response.json()) == (422, {"detail": refused})
    result = _cli(args)
    assert result.exit_code == 2 and refused["detail"] in result.output


def test_null_is_an_argument_that_is_not_given():
    # The schema declares it, as in ``tool_search``.
    assert _mcp({"space": None, "relation": None}) == _mcp({})
    assert _mcp({"space": None, "relation": "owns"}) == _mcp({"relation": "owns"})


@pytest.mark.parametrize("value", [3, True, ["evidence"], {"space": "evidence"}])
def test_a_value_that_is_not_text_is_refused(value):
    refused, is_error = _mcp({"space": value})
    assert is_error is True and "'space' must be string or null" in refused["error"]  # #1148
    with pytest.raises(GrammarNameError) as caught:
        describe_grammar(space=value)
    assert caught.value.payload()["allowed"] == {"space": list(SPACES)}


def test_a_relation_is_told_apart_by_its_space_pair():
    found = {(r["from_space"], r["to_space"]): r for r in describe_grammar(relation="supports")["relations"]}
    assert set(found) == {("evidence", "claim"), ("claim", "outcome"), ("policy", "evidence")}
    assert len({r["meaning"] for r in found.values()}) == 3
    assert "supported by the evidence" in found["policy", "evidence"]["meaning"]


def test_a_space_brings_its_types_and_the_relations_on_both_sides():
    found = describe_grammar(space="claim")
    assert [t["name"] for t in found["space"]["node_types"]] == SPACES["claim"]["node_types"]
    assert {(r["from_space"], r["relation"], r["to_space"]) for r in found["relations"]} == {
        triple for triple in TRIPLES if "claim" in (triple[0], triple[2])
    }
    both = describe_grammar(space="lever", relation="owns")
    assert both["space"]["name"] == "lever" and both["relations"] == []
    assert "space" not in describe_grammar(relation="owns")


def test_the_answer_without_arguments_has_no_meanings():
    grammar, _ = _mcp({})
    assert list(grammar) == ["version", "spaces", "meta_edges", "impact_categories", "active_metadata_layers"]
    assert {key for spec in grammar["spaces"].values() for key in spec} == {"description", "node_types"}
    assert {key for edge in grammar["meta_edges"] for key in edge} == {
        "from_space", "to_space", "relations", "description",
    }


def test_the_cli_prints_a_meaning_with_its_direction_and_note():
    output = _cli({"space": "evidence", "relation": "supports"}).output
    [first] = [r for r in describe_meanings("evidence", "supports")["relations"] if r["from_space"] == "policy"]
    assert "policy supports evidence\n" in output
    assert first["meaning"] in output and first["note"] in output
    output = _cli({"relation": "subclass_of"}).output
    assert "rdfs:subClassOf from Class to Class; skos:broader" in output
    assert "skos:broader from Concept or Topic to Concept or Topic" in output


def test_the_cli_prints_the_types_of_a_space():
    output = _cli({"space": "resource"}).output
    assert SPACES["resource"]["description"] in output
    assert f"CrawlRun (prov:Activity)\n    {NODE_TYPE_MEANINGS['CrawlRun']['meaning']}" in output


# ---------------------------------------------------------------------------
# The extractor
# ---------------------------------------------------------------------------


def test_the_model_reads_every_type_and_relation_of_the_grammar():
    prompts = []

    def answer(self, prompt):
        prompts.append(prompt)
        return '{"nodes": [], "edges": []}'

    with patch.object(LLMExtractor, "_call_llm", answer):
        LLMExtractor(backend="cli").extract_from_text("본문", source_id="s")
    [prompt] = prompts
    lines = [line.strip() for line in prompt.splitlines()]
    types = {line.partition(", required properties: ")[0] for line in lines}
    for name, entry in NODE_TYPE_MEANINGS.items():
        assert f"{name}: {entry['meaning']}" in types
    for source, name, target in TRIPLES:
        [line] = [line for line in lines if line.startswith(f"{source} {name} {target}: ")]
        assert RELATION_MEANINGS[source, target][name]["meaning"] in line


# ---------------------------------------------------------------------------
# Evidence that points at a resource or a subject (#788)
# ---------------------------------------------------------------------------


def _observed(env):  # noqa: F811
    _node(env, "ev-1", {"text": "zz-near 신고 기한 안내 글"}, "evidence", "TextUnit")
    _node(env, "doc-1", {"title": "첨부한 서식"}, "resource", "Document")
    _node(env, "org-1", {"name": "접수 기관"}, "subject", "Org")


@with_stores
def test_evidence_points_at_a_resource_and_a_subject(env):  # noqa: F811
    _observed(env)
    for relation, space, target, props in [
        ("cites", "resource", "doc-1", {"kind": ["link", "attachment"]}), ("mentions", "subject", "org-1", {}),
    ]:
        written = _call(env, "ontology_add_edge", who=env.principal, from_space="evidence", from_id="ev-1",
                        relation=relation, to_space=space, to_id=target, properties=props, pack_id=PACK)
        assert "error" not in written, written
    listed = _call(env, "ontology_list_edges", who=env.principal, pack_id=PACK)["edges"]
    assert '"kind": ["link", "attachment"]' in json.dumps(listed)

    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "ev-1"))
    found = {r["node_id"]: r for r in _ask(env, use_bm25=False, use_fts=False)["results"] if r["source"] == "graph"}
    assert {node: r["graph_context"]["relation_type"] for node, r in found.items()} == {
        "doc-1": "cites", "org-1": "mentions",
    }
    impact = _call(env, "ontology_impact", who=env.principal, node_id="ev-1")
    assert {"resource", "subject"} <= set(impact["affected_spaces"])


@with_stores
@pytest.mark.parametrize("from_space,from_id,relation,to_space,to_id", [
    ("subject", "org-1", "mentions", "evidence", "ev-1"),
    ("resource", "doc-1", "cites", "evidence", "ev-1"),
    ("evidence", "ev-1", "mentions", "resource", "doc-1"),
    ("evidence", "ev-1", "cites", "subject", "org-1"),
])
def test_the_new_relations_hold_in_one_direction_and_one_pair(env, from_space, from_id, relation, to_space, to_id):  # noqa: F811
    _observed(env)
    refused = _call(env, "ontology_add_edge", who=env.principal, from_space=from_space, from_id=from_id,
                    relation=relation, to_space=to_space, to_id=to_id, pack_id=PACK)
    assert refused["valid"] is False and relation in refused["error"]
    ingested = _call(env, "pack_ingest", who=env.principal, pack_id=PACK, edges=[{
        "from_space": from_space, "from_id": from_id, "relation": relation, "to_space": to_space, "to_id": to_id,
    }])
    assert f"{from_id}->{to_id}: " in json.dumps(ingested), ingested
    assert not _call(env, "ontology_list_edges", who=env.principal, pack_id=PACK)["edges"]


def test_the_rest_write_takes_the_new_pair_and_refuses_the_reverse(api):  # noqa: F811
    for node_id, space, node_type in (("ev-1", "evidence", "Evidence"), ("doc-1", "resource", "Document")):
        body = {"space": space, "node_type": node_type, "node_id": node_id, "properties": {"title": node_id}}
        response = api.post("/api/nodes", body)
        assert response.status_code == 200, response.text
    ends = {"from_space": "evidence", "from_id": "ev-1", "to_space": "resource", "to_id": "doc-1"}
    back = {"from_space": "resource", "from_id": "doc-1", "to_space": "evidence", "to_id": "ev-1"}
    assert api.post("/api/edges", {**back, "relation": "cites"}).status_code == 422
    assert api.post("/api/edges", {**ends, "relation": "cites"}).status_code == 200


def test_a_pack_file_keeps_its_old_label_translation():
    # The reverse is refused only for a direct write. A pack file keeps the translation of its own labels.
    assert resolve_edge("CITES", "resource", "evidence") == ("resource", "derived_from", "evidence", False)
    assert resolve_edge("SHOWN_IN", "subject", "evidence") == ("evidence", "mentions", "subject", True)
    assert resolve_edge("HAS_TOKEN_CATEGORY", "evidence", "subject") == ("evidence", "mentions", "subject", False)
    assert fits("SHOWN_IN", "subject", "evidence") and fits("HAS_TOKEN_CATEGORY", "evidence", "subject")


@with_stores
@pytest.mark.parametrize("evidence_type", ["Evidence", "LogEntry"])
def test_a_pack_keeps_both_relations(env, tmp_path, evidence_type):  # noqa: F811
    pack = Pack("synthetic", "합성 관찰", out_root=str(tmp_path))
    pack.node("ev-1", "ev-1", evidence_type, "evidence")
    pack.node("doc-1", "doc-1", "Document", "resource")
    pack.node("org-1", "org-1", "Org", "subject")
    pack.edge("ev-1", "doc-1", "CITES", {"kind": "link"})
    pack.edge("ev-1", "org-1", "MENTIONS")
    assert [(e["label"], e["target_id"]) for e in pack.edges] == [("cites", "doc-1"), ("mentions", "org-1")]

    files = {}
    for name, rows in (("nodes", pack.nodes), ("edges", pack.edges)):
        files[name] = tmp_path / f"{name}.jsonl"
        files[name].write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    id_map = {}
    with principal_scope(env.principal):
        assert load_nodes(PACK, files["nodes"], env.builder, id_map) == (3, 0, 0)
        assert load_edges(PACK, files["edges"], env.builder, id_map) == (2, 0, 0)
    assert env.graph.lookup_node_type("ev-1") == evidence_type
    assert _stored(env) == {("ev-1", "cites", "doc-1"), ("ev-1", "mentions", "org-1")}


def _stored(env):  # noqa: F811
    return {(r["source_props"]["id"], r["relation"], r["target_props"]["id"])
            for r in env.graph.export_edges(pack_id=PACK)}


@with_stores
@pytest.mark.parametrize("source,label,target,stored", [
    ("doc-1", "EVIDENCED_BY", "ev-1", ("doc-1", "contains", "ev-1")),
    ("doc-1", "HAS_CHUNK", "ev-1", ("doc-1", "contains", "ev-1")),
    ("doc-1", "CITES", "ev-1", ("doc-1", "derived_from", "ev-1")),
    ("org-1", "PRODUCED", "ev-1", ("org-1", "evidenced_by", "ev-1")),
    ("ev-1", "CONTAINS", "doc-1", None),
    ("ev-1", "EVIDENCED_BY", "org-1", None),
])
def test_a_pack_file_loads_its_other_labels_as_before(env, tmp_path, source, label, target, stored):  # noqa: F811
    _observed(env)
    path = tmp_path / "edges.jsonl"
    path.write_text(json.dumps({"source_id": source, "label": label, "target_id": target}) + "\n", encoding="utf-8")
    id_map = {"ev-1": ("evidence", "TextUnit"), "doc-1": ("resource", "Document"), "org-1": ("subject", "Org")}
    with principal_scope(env.principal):
        assert load_edges(PACK, path, env.builder, id_map)[0] == (1 if stored else 0)
    assert _stored(env) == ({stored} if stored else set())
