"""설치한 스키마 팩의 유형을 문법이 받아들인다 (#1088, #280, #339, #345).

합성 자료만 쓴다. 설치 자리는 시험마다 새 폴더다.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
import yaml
from click.testing import CliRunner

from opencrab.auth import principal_scope
from opencrab.cli import main
from opencrab.grammar.manifest import SPACES, space_for_node_type
from opencrab.grammar.meanings import describe_meanings
from opencrab.grammar.validator import describe_grammar, validate_node, validate_node_properties
from opencrab.pack import load as pack_load
from opencrab.pack.build import Pack
from opencrab.pack.normalize import resolve_node_space_type
from opencrab.pack.schema import NODE_TYPE_OVERRIDE, SPACE_DEFAULT_TYPE
from opencrab.schemas import loader, pack_registry
from opencrab.versions import fork as vfork
from opencrab.versions.errors import VersionWriteError
from tests import test_load_receipts as receipts
from tests._version_env import batch, law_item
from tests.test_grammar_meanings_1089 import with_stores
from tests.test_issue644_rest_request_input import api, data_dir, rest  # noqa: F401 -- fixtures
from tests.test_load_edge_endpoints import _round, _Rows
from tests.test_load_receipts import load  # noqa: F401 -- fixture
from tests.test_query_text_1068 import _call, env  # noqa: F401 -- fixtures
from tests.test_single_incremental_load import PACK, _edge, _node, _write_jsonl
from tests.test_versions_fork import env as versions  # noqa: F401 -- fixture
from tests.test_versions_fork import fork

PACKS = ("biomedical", "legal", "saas")
DECLARED = {
    "Biomarker": "concept", "ClinicalTrial": "evidence", "Disease": "concept", "Drug": "concept", "Gene": "concept",
    "Pathway": "concept",
    "Clause": "evidence", "Contract": "resource", "Jurisdiction": "concept", "Obligation": "policy", "Party": "subject",
    "Regulation": "policy",
    "ChurnSignal": "outcome", "Feature": "resource", "PricingTier": "lever", "ProductEvent": "evidence",
    "Subscription": "resource",
}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    folder = tmp_path / "schema-home" / "schemas" / "types"
    monkeypatch.setattr(loader, "installed_dir", lambda: folder)
    return folder


@pytest.fixture
def packs(tmp_path, monkeypatch):
    """시험이 매니페스트를 쓰는 폴더."""
    folder = tmp_path / "manifests"
    folder.mkdir()
    monkeypatch.setattr(pack_registry, "_PACKS_DIR", folder)

    def write(file="demo", **changes):
        manifest = {"name": file, "version": "1.0.0", "types": ["Widget"],
                    "type_specs": {"Widget": {"space": "concept", "required": ["name"], "optional": ["note"]}}}
        text = yaml.safe_dump({**manifest, **changes}, allow_unicode=True)
        (folder / f"{file}.yaml").write_text(text, encoding="utf-8")

    write()
    return write


# ───────────────────── 하나의 판정 ─────────────────────


def _accepted():
    return {(t, space) for t in DECLARED for space in SPACES if validate_node(space, t)}


def test_every_type_is_valid_only_after_the_install_and_only_in_its_space():
    assert sorted(DECLARED) == sorted(t for name in PACKS for t in pack_registry.get_pack(name)["types"])
    assert _accepted() == set()
    for name in PACKS:
        pack_registry.install_pack(name)
    assert _accepted() == set(DECLARED.items())
    for node_type, own in DECLARED.items():
        assert space_for_node_type(node_type) == own
        for space in SPACES:
            expected = (space, node_type) if space == own else SPACE_DEFAULT_TYPE[space]
            assert resolve_node_space_type(space, node_type) == expected
    for name in PACKS:
        pack_registry.uninstall_pack(name)
    assert _accepted() == set()


def test_the_refusal_names_the_installed_types_of_the_space():
    assert "Contract" not in validate_node("resource", "Nope").error
    pack_registry.install_pack("legal")
    assert "Contract" in validate_node("resource", "Nope").error
    assert "Contract" not in validate_node("claim", "Contract").error.split("Allowed types:")[1]


def test_the_type_and_the_properties_are_checked_with_one_read(monkeypatch):
    pack_registry.install_pack("legal")
    real, asked = loader.installed_schema, []
    monkeypatch.setattr(loader, "installed_schema", lambda t: asked.append(t) or real(t))
    assert validate_node("resource", "Contract", {"name": "계약"}).valid
    assert asked == ["Contract"]
    assert "'name' is missing" in validate_node("resource", "Contract", {}).error
    assert "'title' is missing" in validate_node("resource", "Document", {}).error


@pytest.mark.parametrize("text", [
    "node_type: Contract\nrequired: [name]\n",  # 옛 모양
    "type: Other\nspace: resource\nproperties: {}\n",
    "type: Contract\nspace: nowhere\nproperties: {}\n",
    "type: Contract\nspace: [resource]\nproperties: {}\n",
    "type: Contract\nspace: resource\nproperties: [name]\n",
    "type: Contract\nspace: resource\nproperties: {name: string}\n",
    "- a list\n", "", "broken: [\n",
])
def test_a_file_that_is_not_a_schema_adds_no_type(home, text):
    home.mkdir(parents=True)
    (home / "Contract.yaml").write_text(text, encoding="utf-8")
    assert not validate_node("resource", "Contract").valid
    assert "installed_types" not in describe_grammar()


def test_an_installed_file_does_not_replace_a_type_of_the_grammar(home):
    home.mkdir(parents=True)
    (home / "Document.yaml").write_text("type: Document\nspace: claim\nproperties: {}\n", encoding="utf-8")
    assert not validate_node("claim", "Document").valid
    assert not validate_node_properties("Document", {}).valid


def test_an_old_install_in_the_package_folder_adds_no_type(tmp_path, monkeypatch):
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / "Contract.yaml").write_text(
        "type: Contract\nspace: resource\nproperties: {}\n", encoding="utf-8")
    monkeypatch.setattr(loader, "SCHEMAS_DIR", tmp_path / "old")
    assert not validate_node("resource", "Contract").valid
    assert resolve_node_space_type("resource", "Contract") == ("resource", "Document")


def test_another_process_sees_the_install_and_the_removal(tmp_path, monkeypatch, home):
    code = ("import sys\nfrom opencrab.grammar.validator import validate_node\n"
            "for line in sys.stdin: print(validate_node('resource', 'Contract').valid, flush=True)\n")
    child = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "LOCAL_DATA_DIR": str(home.parent.parent)})
    try:
        def ask():
            child.stdin.write("?\n")
            child.stdin.flush()
            return child.stdout.readline().strip()

        assert ask() == "False"
        pack_registry.install_pack("legal")
        assert ask() == "True"
        pack_registry.uninstall_pack("legal")
        assert ask() == "False"
    finally:
        child.communicate(timeout=30)


# ───────────────────── 입구 ─────────────────────

CONTRACT = {"space": "resource", "node_type": "Contract", "node_id": "c-1", "properties": {"name": "임대차 계약"}}


@with_stores
def test_mcp_writes_reads_and_searches_the_type(env):  # noqa: F811
    def package(space="resource"):
        node = {**CONTRACT, "node_id": "c-3", "space": space}
        return {"package_id": "p", "mission_id": "m", "run_id": "r", "nodes": [node], "edges": []}

    def answers(space="resource"):
        node = {**CONTRACT, "space": space}
        added = _call(env, "ontology_add_node", who=env.principal, **node, pack_id=PACK)
        ingested = _call(env, "pack_ingest", who=env.principal, pack_id=PACK, nodes=[{**node, "node_id": "c-2"}])
        dry = _call(env, "harness_promotion_apply", who=env.principal, package=package(space), dry_run=True)
        return "error" not in added, ingested.get("added_nodes") == 1, not dry["errors"]

    assert answers() == (False, False, False)
    assert _call(env, "schema_pack_install", who=env.principal, name="legal")["created"]
    assert answers("claim") == (False, False, False)
    assert answers() == (True, True, True)
    applied = _call(env, "harness_promotion_apply", who=env.principal, package=package(), pack_id=PACK)
    assert not applied["errors"], applied
    listed = _call(env, "ontology_list_nodes", who=env.principal, pack_id=PACK)["nodes"]
    assert {"c-1", "c-2", "c-3"} <= {n.get("id") or n.get("node_id") for n in listed if n["node_type"] == "Contract"}
    assert "Contract" in json.dumps(_call(env, "ontology_get_node", who=env.principal, node_id="c-1"))
    found = _call(env, "ontology_query", who=env.principal, question="임대차 계약")
    assert "c-1" in json.dumps(found, ensure_ascii=False)


def test_rest_writes_the_type(api):  # noqa: F811
    assert api.post("/api/nodes", CONTRACT).status_code == 422
    pack_registry.install_pack("legal")
    assert api.post("/api/nodes", {**CONTRACT, "space": "claim"}).status_code == 422
    assert api.post("/api/nodes", {**CONTRACT, "properties": {}}).status_code == 422
    assert api.post("/api/nodes", CONTRACT).status_code == 200


def _versioned(node_type="Contract"):
    item = law_item("law:A", "rev1", body="본문")
    item["content"].update(node_type=node_type, properties={"name": "계약", "title": "계약"})
    return batch(item)


@with_stores
def test_a_version_write_and_a_fork_ask_the_same_question(versions, home):  # noqa: F811
    with pytest.raises(VersionWriteError):
        versions.direct(_versioned())
    pack_registry.install_pack("legal")
    wrong = _versioned()
    wrong["items"][0]["target"].update(space="claim", node_type="Claim", properties={"statement": "주장"})
    with pytest.raises(VersionWriteError, match="not valid in space 'claim'"):
        versions.direct(wrong)
    versions.direct(_versioned())
    versions.seed_node("c-1", node_type="Contract")
    copied = fork(versions, PACK)
    assert "error" not in copied, copied
    types = "SELECT node_type, count(*) FROM graph_nodes WHERE json_extract(properties, '$.pack_id') = ? GROUP BY 1"
    assert dict(versions.conn.execute(types, (copied["pack_id"],)))["Contract"] == 2

    before, path = versions.counts(), home / "Contract.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("required: false", "required: true"), encoding="utf-8")
    assert fork(versions, PACK)["error"] == vfork.INVALID_NODE  # 개정본에 새 필수 속성이 없다.
    pack_registry.uninstall_pack("legal", force=True)
    refused = fork(versions, PACK)
    assert refused["error"] == vfork.INVALID_NODE, refused
    assert "'law:A'" in refused["detail"] and "Node type 'Contract' is not valid" in refused["detail"], refused  # #1171
    assert versions.counts() == before


@with_stores
def test_a_fork_checks_the_type_of_the_target_before_it_writes(versions, home):  # noqa: F811
    """개정본의 유형은 문법에 있고 논리 대상의 유형만 없다(#1171)."""
    pack_registry.install_pack("legal")
    item = _versioned("Document")
    item["items"][0]["target"].update(node_type="Contract", properties={"name": "계약", "title": "계약"})
    versions.direct(item)
    before = versions.counts()
    pack_registry.uninstall_pack("legal", force=True)
    refused = fork(versions, PACK)
    assert refused["error"] == vfork.INVALID_NODE and versions.counts() == before, refused
    assert "rejects 'law:A': Node type 'Contract' is not valid" in refused["detail"], refused
    pack_registry.install_pack("legal")
    assert fork(versions, PACK)["status"] == "ok"


@with_stores
def test_a_fork_checks_the_properties_that_the_write_stamps(versions, home):  # noqa: F811
    """논리 대상은 팩과 소유자를 적은 뒤 검사한다. 그 둘이 필수인 유형도 포크한다(#1171)."""
    pack_registry.install_pack("legal")
    path = home / "Contract.yaml"
    schema = yaml.safe_load(path.read_text(encoding="utf-8"))
    schema["properties"].update({name: {"type": "string", "required": True} for name in ("pack_id", "owner_id")})
    path.write_text(yaml.safe_dump(schema, allow_unicode=True), encoding="utf-8")
    item = _versioned("Document")
    item["items"][0]["target"].update(node_type="Contract", properties={"name": "계약", "title": "계약"})
    versions.direct(item)
    copied = fork(versions, PACK)
    assert copied.get("status") == "ok", copied


# ───────────────────── 적재 ─────────────────────

ROWS = [_node("a1"), _node("c1", node_type="Contract"), _node("k1", space="evidence", node_type="Clause")]
EDGES = [_edge("e1", "c1", "a1"), dict(_edge("e2", "c1", "k1"), label="CONTAINS")]


def _types(load):  # noqa: F811
    return {node_id: row[0] for node_id, row in load.live()["nodes"].items() if node_id in {"a1", "c1", "k1", "t1"}}


def test_the_load_reports_changed_types_and_the_install_restores_them(load, capsys):  # noqa: F811
    counts, edges = _round(load, ROWS, EDGES)
    assert counts == (2, 0, 0) and len(edges) == 2
    assert _types(load) == {"a1": "Document", "c1": "Document", "k1": "Evidence"}
    out = capsys.readouterr().out
    assert "node types changed (2)" in out and "Contract -> Document x1" in out and "Clause -> Evidence x1" in out

    pack_registry.install_pack("legal")
    for _ in range(2):  # 두 번째는 바뀐 것이 없는 적재다.
        counts, left = _round(load, ROWS, EDGES)
        assert counts == (2, 0, 0) and set(left) == set(edges)
        assert _types(load) == {"a1": "Document", "c1": "Contract", "k1": "Clause"}
        assert "node types changed" not in capsys.readouterr().out


def _ascii_jsonl(path, rows):
    """짝 없는 서러게이트는 UTF-8로 쓸 수 없고 JSON의 이스케이프로만 들어온다."""
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


@pytest.mark.parametrize("name", ["\ud800X", "\ud800:X", "가" * 90, "W" * 300, "W" * 5000, "a/b", 7, None])
@pytest.mark.parametrize("mode", ["full", "incremental"])
def test_a_malformed_type_name_does_not_stop_the_load(load, capsys, home, monkeypatch, name, mode):  # noqa: F811
    home.mkdir(parents=True)  # 설치한 적이 있는 폴더에서는 긴 이름의 조회가 OSError다.
    monkeypatch.setattr(receipts, "_write_jsonl", _ascii_jsonl)
    stored, _skipped, _failed = load.nodes([_node("c1", node_type=name), _node("a1")], mode=mode)
    assert stored >= 1 and _types(load)["a1"] == "Document"
    out = capsys.readouterr().out
    assert "node types changed (1)" in out and out.encode()
    assert not validate_node("resource", name).valid


def test_the_summary_names_every_changed_type(load, capsys):  # noqa: F811
    load.nodes([_node(f"n-{t}", space=space, node_type=t) for t, space in DECLARED.items()])
    [line] = [line for line in capsys.readouterr().out.splitlines() if "node types changed (17)" in line]
    assert all(f"{t} -> {SPACE_DEFAULT_TYPE[space][1]} x1" in line for t, space in DECLARED.items()), line
    assert "other-kinds" not in line


def test_an_installed_type_comes_before_the_override_table(packs, capsys, tmp_path):
    assert resolve_node_space_type("resource", "Law") == NODE_TYPE_OVERRIDE["Law"] != ("resource", "Law")
    built = Pack("law", "법령", out_root=tmp_path)
    built.node("n1", "법", "Law", "concept")
    built.validate()
    assert "remap 함정" in capsys.readouterr().out
    packs(types=["Law"], type_specs={"Law": {"space": "concept"}})
    pack_registry.install_pack("demo")
    assert resolve_node_space_type("concept", "Law") == ("concept", "Law")
    built.validate()  # 빌드 검사도 적재기와 같은 판정이다.
    assert "remap 함정" not in capsys.readouterr().out
    pack_registry.uninstall_pack("demo")
    assert resolve_node_space_type("resource", "Law") == NODE_TYPE_OVERRIDE["Law"]


def test_a_full_load_keeps_and_counts_the_types(load, capsys):  # noqa: F811
    pack_registry.install_pack("legal")
    assert load.nodes([*ROWS, _node("s1", node_type="Subscription")]) == (4, 0, 0)
    assert _types(load) == {"a1": "Document", "c1": "Contract", "k1": "Clause"}
    assert "node types changed (1): Subscription -> Document x1" in capsys.readouterr().out


def test_a_row_without_a_required_property_keeps_the_stored_node(load):  # noqa: F811
    row = _node("t1", space="evidence", node_type="ClinicalTrial")
    assert load.nodes([row], mode="incremental") == (1, 0, 0)
    pack_registry.install_pack("biomedical")
    assert load.nodes([row, _node("a1")], mode="incremental") == (1, 1, 0)
    assert _types(load) == {"a1": "Document", "t1": "Evidence"}
    assert load.nodes([{**row, "properties": {"phase": "3"}}], mode="incremental") == (1, 0, 0)
    assert _types(load) == {"a1": "Document", "t1": "ClinicalTrial"}


@with_stores
def test_a_node_whose_type_cannot_change_does_not_stop_the_others(versions, tmp_path, caplog):  # noqa: F811
    """개정본의 엣지가 가리키는 논리 대상은 유형을 바꾸지 못한다. 적재는 이유를 알리고 이어 간다."""
    from opencrab.ontology.builder import OntologyBuilder

    versions.direct(batch(law_item("law:A", "rev1", body="A")))
    versions.direct(batch(law_item("law:B", "rev1", body="B", edges=[{"relation": "cites", "to_id": "law:A"}])))
    pack_registry.install_pack("legal")
    rows = [_node("law:A", node_type="Contract"), _node("c1", node_type="Contract")]
    stores = versions.graph, versions.docs, versions.vec
    with principal_scope(versions.principal):
        live = pack_load.live_pack_state(PACK, *stores)
        result = pack_load.load_nodes_incremental(
            PACK, _write_jsonl(tmp_path / "in.jsonl", rows), OntologyBuilder(*stores[:2], versions.sql, versions.vec),
            {}, live["nodes"], *stores[:2], live["doc_node_spaces"], vec=versions.vec, sql=versions.sql)
        after = pack_load.live_pack_state(PACK, *stores)["nodes"]
    assert (after["law:A"][0], after["c1"][0]) == ("Document", "Contract")
    assert result.ingest_err == 1 and any("law:A" in r.getMessage() for r in caplog.records)


def test_a_stored_endpoint_without_a_space_has_the_space_of_the_installed_type():
    rows = _Rows(n=[{"node_type": "Contract"}])
    with pytest.raises(pack_load.EdgeEndpointUnresolvedError):
        pack_load._endpoint_reader(rows, {})("n")
    pack_registry.install_pack("legal")
    assert pack_load._endpoint_reader(rows, {})("n") == ("resource", "Contract")


# ───────────────────── 문법 조회 ─────────────────────


def test_the_grammar_lists_installed_types_only_when_there_are_any():
    plain, spaces = describe_grammar(), {space: describe_meanings(space) for space in SPACES}
    assert "installed_types" not in json.dumps([plain, spaces])
    pack_registry.install_pack("legal")
    contract = {"space": "resource", "pack": "legal", "required": ["name"]}
    grammar = describe_grammar()
    installed = grammar.pop("installed_types")
    assert grammar == plain
    assert installed["Contract"] == contract and set(installed) == set(pack_registry.get_pack("legal")["types"])
    answer = describe_meanings("resource")
    assert answer["space"].pop("installed_types") == {"Contract": contract}
    assert answer == spaces["resource"]
    assert describe_meanings("claim") == spaces["claim"]
    for arguments, listed in (([], True), (["--space", "resource"], True), (["--space", "claim"], False)):
        shown = CliRunner().invoke(main, ["manifest", *arguments])
        assert shown.exit_code == 0 and ("Contract" in shown.output) is listed


# ───────────────────── 매니페스트 ─────────────────────

SPEC = {"space": "concept"}


@pytest.mark.parametrize("changes", [
    {"name": "other"},
    {"types": []}, {"types": "Widget"}, {"types": [["Widget"]]}, {"types": ["Widget", ["Widget"]]},
    {"types": ["한글"], "type_specs": {"한글": SPEC}},
    {"types": ["CON"], "type_specs": {"CON": SPEC}},
    {"types": ["W" * 65], "type_specs": {"W" * 65: SPEC}},
    {"types": ["Document"], "type_specs": {"Document": {"space": "resource"}}},
    {"type_specs": None}, {"type_specs": {}}, {"type_specs": {"Widget": {}}},
    {"type_specs": {"Widget": {"space": "nowhere"}}}, {"type_specs": {"Widget": {"space": ["concept"]}}},
    {"type_specs": {"Widget": {**SPEC, "required": "name"}}}, {"type_specs": {"Widget": {**SPEC, "required": [17]}}},
    {"type_specs": {"Widget": {**SPEC, "optional": [{"a": 1}]}}}, {"type_specs": {"Widget": {**SPEC, "optional": None}}},
    None,
])
def test_a_bad_manifest_is_refused_everywhere(packs, home, tmp_path, changes):
    if changes is None:
        (tmp_path / "manifests" / "demo.yaml").write_text("name: [\n", encoding="utf-8")
    else:
        packs(**changes)
    with pytest.raises(ValueError, match="Pack 'demo'") as refused:
        pack_registry.get_pack("demo")
    assert pack_registry.install_pack("demo") == {"error": str(refused.value)}
    assert pack_registry.uninstall_pack("demo", force=True) == {"error": str(refused.value)}
    assert pack_registry.list_packs() == []
    assert not home.exists()


def test_the_longest_type_name_is_accepted(packs):
    name = "W" * 64
    packs(types=[name], type_specs={name: SPEC})
    assert pack_registry.install_pack("demo")["created"] == [name]


def test_a_repeated_type_is_listed_once_everywhere(packs, caplog):
    packs(types=["Widget", "Gadget", "Widget"], type_specs={"Widget": SPEC, "Gadget": {"space": "lever"}})
    want = ["Widget", "Gadget"]
    assert pack_registry.get_pack("demo")["types"] == want
    assert "more than once" in caplog.text
    [listed] = pack_registry.list_packs()
    assert (listed["types"], listed["spaces"], listed["installed"]) == (want, ["concept", "lever"], False)
    assert "type_specs" not in listed
    assert pack_registry.install_pack("demo")["created"] == want
    assert pack_registry.list_packs()[0]["installed"] is True
    assert pack_registry.uninstall_pack("demo")["removed"] == want


def test_a_property_in_both_lists_is_required(packs, caplog):
    packs(type_specs={"Widget": {**SPEC, "required": ["name"], "optional": ["name", "note"]}})
    pack_registry.install_pack("demo")
    assert "required wins" in caplog.text
    properties = loader.installed_schema("Widget")["properties"]
    assert properties == {"name": {"type": "string", "required": True}, "note": {"type": "string", "required": False}}


# ───────────────────── 재설치와 제거 ─────────────────────


def _result(**lists):
    return {"created": [], "updated": [], "unchanged": [], "kept": {}, **lists}


def _install(name="demo"):
    result = pack_registry.install_pack(name)
    return {key: result[key] for key in _result()}


def test_a_reinstall_updates_only_an_untouched_file(packs, home):
    assert _install() == _result(created=["Widget"])
    assert _install() == _result(unchanged=["Widget"])
    packs(version="2.0.0")
    assert _install() == _result(updated=["Widget"])
    path = home / "Widget.yaml"
    assert loader.installed_schema("Widget")["version"] == "2.0.0"

    edited = path.read_text(encoding="utf-8").replace("required: false", "required: true")
    path.write_text(edited, encoding="utf-8")
    for version in ("2.0.0", "3.0.0"):
        packs(version=version)
        kept = _install()["kept"]["Widget"]
        assert kept["path"] == str(path)
        assert "-    required: true" in kept["diff"] and "+    required: false" in kept["diff"]
        assert path.read_text(encoding="utf-8") == edited
    path.unlink()
    assert _install() == _result(created=["Widget"])
    assert [p.name for p in home.iterdir()] == ["Widget.yaml"]


@pytest.mark.parametrize("how", ["edited", "other pack", "no hash"])
def test_a_file_that_the_pack_does_not_own_stays(packs, home, how):
    packs("other")
    pack_registry.install_pack("other" if how == "other pack" else "demo")
    if how == "other pack":
        assert {p["name"]: p["installed"] for p in pack_registry.list_packs()} == {"demo": False, "other": True}
    path = home / "Widget.yaml"
    if how == "edited":
        path.write_text(path.read_text(encoding="utf-8") + "# mine\n", encoding="utf-8")
    elif how == "no hash":
        path.write_text(path.read_text(encoding="utf-8").split("\n", 2)[2], encoding="utf-8")
    before = path.read_bytes()
    assert list(_install()["kept"]) == ["Widget"]
    assert pack_registry.uninstall_pack("demo") == {
        "pack": "demo", "removed": [],
        "kept": {"Widget": {"path": str(path), "reason": "another pack" if how == "other pack" else "edited"}}}
    assert path.read_bytes() == before
    forced = pack_registry.uninstall_pack("demo", force=True, count_nodes=lambda _t: 1)
    assert forced["removed"] == ([] if how == "other pack" else ["Widget"])
    assert path.exists() is (how == "other pack")
    if how == "other pack":
        assert "error" not in pack_registry.uninstall_pack("demo", count_nodes=lambda _t: 1)


@pytest.mark.parametrize("change", [lambda b: b[:-1], lambda b: b.replace(b"\n", b"\r\n"), lambda b: b"\xff" + b])
def test_the_diff_shows_every_kind_of_edit(packs, home, change):
    pack_registry.install_pack("demo")
    path = home / "Widget.yaml"
    path.write_bytes(change(path.read_bytes()))
    assert _install()["kept"]["Widget"]["diff"]


def test_a_file_that_cannot_be_used_does_not_stop_the_other_types(packs, home, monkeypatch):
    packs(types=["Widget", "Gadget"], type_specs={"Widget": SPEC, "Gadget": SPEC})
    (home / "Widget.yaml").mkdir(parents=True)  # 읽기가 OSError다.
    kept = {"Widget": {"path": str(home / "Widget.yaml"), "reason": "IsADirectoryError"}}
    assert _install() == _result(created=["Gadget"], kept=kept)
    assert not validate_node("concept", "Widget").valid and validate_node("concept", "Gadget").valid
    assert pack_registry.uninstall_pack("demo", force=True) == {"pack": "demo", "removed": ["Gadget"], "kept": kept}
    (home / "Widget.yaml").rmdir()

    real = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: real(a, b) if b.stem == "Gadget" else real(home / "absent", b))
    result = _install()
    assert result["created"] == ["Gadget"] and result["kept"]["Widget"]["reason"] == "FileNotFoundError"
    assert [p.name for p in home.iterdir()] == ["Gadget.yaml"]


def test_the_install_writes_only_to_a_new_temporary_file(packs, home, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("mine", encoding="utf-8")
    home.mkdir(parents=True)
    (home / ".Widget.tmp").symlink_to(outside)
    assert _install() == _result(created=["Widget"])
    assert outside.read_text(encoding="utf-8") == "mine" and (home / ".Widget.tmp").is_symlink()


@with_stores
def test_an_uninstall_stops_while_nodes_use_the_types(env):  # noqa: F811
    def call(tool, **args):
        return _call(env, tool, who=env.principal, **args)

    call("schema_pack_install", name="legal")
    call("ontology_add_node", **CONTRACT, pack_id=PACK)
    refused = call("schema_pack_uninstall", name="legal")
    assert refused["nodes"] == {"Contract": 1} and "error" in refused and refused["kept"] == {}
    assert validate_node("resource", "Contract").valid
    assert len(call("schema_pack_uninstall", name="legal", force=True)["removed"]) == 6
    assert "Contract" in json.dumps(call("ontology_get_node", node_id="c-1"))
    assert "error" in call("ontology_add_node", **{**CONTRACT, "properties": {"name": "새 이름"}}, pack_id=PACK)
    assert "error" not in call("schema_pack_uninstall", name="legal")
