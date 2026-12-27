"""설치한 스키마 팩의 유형을 추출 프롬프트가 알리고, 도구 설명이 어디서 볼지 알린다 (#1135)."""

from __future__ import annotations

import json
import sys
from unittest.mock import MagicMock

import pytest

from opencrab.grammar.manifest import SPACES
from opencrab.grammar.meanings import NODE_TYPE_MEANINGS, describe_meanings
from opencrab.grammar.validator import validate_node
from opencrab.mcp.tools import pack as pack_tools
from opencrab.ontology.extractor import LLMExtractor, _grammar_text
from opencrab.schemas import loader, pack_registry
from tests.test_cli_bundle_1057 import _cli, single_registry  # noqa: F401 -- fixture
from tests.test_pack_audit import A, single, world  # noqa: F401 -- fixtures

CONTRACT = "  Contract: type of the schema pack legal, required properties: name"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    folder = tmp_path / "schema-home" / "types"
    monkeypatch.setattr(loader, "installed_dir", lambda: folder)
    return folder


def _space_of(text, wanted):
    space = None
    for line in text.splitlines():
        if line.split(":")[0] in SPACES:
            space = line.split(":")[0]
        if line == wanted:
            return space


def test_the_prompt_lists_a_type_only_while_it_is_installed():
    before = _grammar_text()
    assert "schema pack" not in before
    # 문법의 표마다 한 줄이다. 머리글 둘과 빈 줄 하나가 더 있다.
    assert len(before.splitlines()) == len(SPACES) + len(NODE_TYPE_MEANINGS) + len(describe_meanings()["relations"]) + 3
    pack_registry.install_pack("legal")
    after = _grammar_text()
    assert _space_of(after, CONTRACT) == "resource"
    added = [line for line in after.splitlines() if line not in before.splitlines()]
    assert sorted(line.split(":")[0].strip() for line in added) == sorted(pack_registry.get_pack("legal")["types"])
    assert [line for line in after.splitlines() if line not in added] == before.splitlines()
    pack_registry.uninstall_pack("legal")
    assert _grammar_text() == before


@pytest.mark.parametrize("head, said", [("", "(no name)"), ("pack: mine\n", "mine")])
def test_a_type_without_required_properties(home, head, said):
    home.mkdir(parents=True)
    (home / "Widget.yaml").write_text(f"type: Widget\n{head}space: concept\nproperties: {{}}\n", encoding="utf-8")
    assert _space_of(_grammar_text(), f"  Widget: type of the schema pack {said}") == "concept"


def test_a_property_with_a_default_is_not_required(home):
    home.mkdir(parents=True)
    (home / "Widget.yaml").write_text(
        "type: Widget\npack: mine\nspace: concept\nproperties:\n  name: {type: string, required: true}\n"
        "  size: {type: integer, required: true, default: 1}\n", encoding="utf-8")
    assert _space_of(_grammar_text(), "  Widget: type of the schema pack mine, required properties: name") == "concept"
    assert validate_node("concept", "Widget", {"name": "w"}).valid


@pytest.mark.parametrize("line", ["version: 2024-13-01\nproperties: {}", "properties: {1: {required: true}}"])
def test_a_file_that_cannot_be_used_does_not_stop_the_prompt(home, line):
    before = _grammar_text()
    home.mkdir(parents=True)
    (home / "Widget.yaml").write_text(f"type: Widget\nspace: concept\n{line}\n", encoding="utf-8")
    assert _grammar_text() == before and not validate_node("concept", "Widget").valid


def test_the_tool_descriptions_tell_where_the_installed_types_are():
    pack_registry.install_pack("legal")
    hint = pack_tools._nine_space_hint()
    assert "installed schema packs" in hint and "ontology_manifest" in hint and "Contract" not in hint


def test_extract_stores_a_node_of_an_installed_type(world, tmp_path):  # noqa: F811
    prompts = []

    def answer(self, prompt):
        prompts.append(prompt)
        return json.dumps({"nodes": [{"space": "resource", "node_type": "Contract", "node_id": "lease-1",
                                      "properties": {"name": "임대차 계약"}}], "edges": []})

    pack_registry.install_pack("legal")
    world.monkeypatch.setitem(sys.modules, "anthropic", MagicMock())
    world.monkeypatch.setattr(LLMExtractor, "_call_llm", answer)
    (tmp_path / "lease.md").write_text("임대차 계약의 본문", encoding="utf-8")
    result = _cli(world, "extract", str(tmp_path / "lease.md"), "--api-key", "k", "--pack-id", A)
    assert result.exit_code == 0, result.output
    assert CONTRACT.strip() in prompts[0]
    stored = world.run("graph", "SELECT node_type, space_id FROM graph_nodes WHERE node_id = 'lease-1'")
    assert [tuple(row) for row in stored] == [("Contract", "resource")]


def test_required_fields_in_the_prompt_suffice_for_every_grammar_type():
    lines = _grammar_text().splitlines()
    for space, info in SPACES.items():
        for name in info["node_types"]:
            prefix = f"  {name}: {NODE_TYPE_MEANINGS[name]['meaning']}"
            [line] = [line for line in lines if line.startswith(prefix)]
            fields = (loader.load_type_schema(name) or {}).get("properties", {})
            props = {}
            for key, spec in fields.items():
                if spec.get("required") and "default" not in spec:
                    assert key in line.partition(", required properties: ")[2], name
                    if spec.get("enum"):
                        assert f"{key} ({', '.join(spec['enum'])})" in line
                        props[key] = spec["enum"][0]
                    elif spec.get("type") == "float":
                        assert f"{key} (float)" in line
                        props[key] = 0.5
                    else:
                        props[key] = "example"
            if not props:
                assert line == prefix
            assert validate_node(space, name, props).valid, name


def test_prompt_tracks_required_fields_in_both_schema_directories(home, tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "SCHEMAS_DIR", tmp_path)
    home.mkdir(parents=True)
    for name, folder, space in (("Document", tmp_path, "resource"), ("Widget", home, "concept")):
        path = folder / f"{name}.yaml"
        schema = f"type: {name}\nspace: {space}\nproperties:\n  size: {{type: integer, required: true, default: 1}}\n"
        path.write_text(schema, encoding="utf-8")
        assert "required properties:" not in _grammar_text()
        path.write_text(schema + "  shade: {type: string, required: true, enum: [red, blue]}\n", encoding="utf-8")
        [line] = [s for s in _grammar_text().splitlines() if s.startswith(f"  {name}:")]
        assert line.endswith(", required properties: shade (red, blue)")
        assert validate_node(space, name, {"shade": "blue"}).valid
        path.unlink()
