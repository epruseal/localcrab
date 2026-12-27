"""질의 결과의 글에는 쓰기 도구 이름과 팩 id를 출처로 덧붙이지 않는다(#1336)."""

from __future__ import annotations

import pytest

from opencrab.auth import principal_scope
from opencrab.common import provenance
from opencrab.ontology.bm25 import _node_text
from opencrab.ontology.result_text import ResultParts, fold_key, show
from opencrab.services.result_caps import QUERY_FIELD_CHAR_LIMIT, cap_query_item
from opencrab.stores._source_integrity import strict_utf8_digest
from tests._version_env import PACK
from tests.test_issue1092_provenance import world as world
from tests.test_issue1128_leg_failures import ask
from tests.test_issue1301_same_text import VECTOR, _group

BODY = "펌프의 압력이 기준보다 낮으면 먼저 흡입 거름망을 씻는다."
QUESTION = "펌프 압력이 낮을 때"
TITLE = "펌프 점검"
WAYS = ({}, {"use_rerank": False}, VECTOR, {**VECTOR, "use_rerank": False})


@pytest.mark.parametrize("source, last", [
    *((writer, "") for writer in provenance.WRITER_NAMES),
    (PACK, ""), ("2025년 정비 일지", "\n2025년 정비 일지"),
    (["pack_create"], '\nsource: ["pack_create"]'), ({"책": "일지"}, '\nsource: {"책": "일지"}'),
])
def test_only_internal_source_strings_are_hidden(source, last):
    props = {"text": BODY, "source": source}
    proof = {"pack_id": PACK, "source_id": "node", "source_digest": strict_utf8_digest(BODY)}
    parts = ResultParts(props=props, bodies=[(BODY, proof)])
    shown = show("node", parts, {"pack_id": PACK}, dict, QUERY_FIELD_CHAR_LIMIT)
    assert shown.text == BODY + last
    assert shown.proof == (None if last else proof)
    assert shown.props == {"text": BODY, "source": source}


def test_a_pack_id_that_looks_like_a_digest_does_not_return_as_the_only_line():
    pack = "a" * 32
    parts = ResultParts(props={"pack_id": pack, "source": pack})
    assert show("node", parts, {}, dict, QUERY_FIELD_CHAR_LIMIT).text == ""


def test_source_stays_in_the_fold_key_without_text():
    """원문과 text가 없는 노드는 숨긴 출처가 다르면 따로 둔다."""
    keys = []
    for writer in ("pack_create", "pack_ingest"):
        props = {"description": BODY, "source": writer}
        keys.append(fold_key("node", props))
        assert show("node", ResultParts(props=props), {}, dict, QUERY_FIELD_CHAR_LIMIT).text == BODY
    assert None not in keys and keys[0] != keys[1]


@pytest.mark.parametrize("as_node", [True, False])
def test_ingest_keeps_the_writer_only_in_storage_and_index(world, as_node):
    dep = world.dep
    done = dep.mcp("pack_ingest", pack_id=PACK, source_id="node", text=BODY, text_as_node=as_node)
    assert done["status"] == "ok", done
    for options in WAYS:
        results = ask(world, QUESTION, **options)["results"]
        [item] = [r for r in results if r["node_id"] == "node"]
        assert item["text"] == BODY, (options, item["text"])
    node = dep.mcp("ontology_get_node", node_id="node")
    assert node["properties"]["source"] == "pack_ingest"
    assert "pack_ingest" in _node_text(node)


def test_same_body_and_title_fold_across_writers(world):
    dep = world.dep
    made = dep.mcp("pack_create", pack_id="manual", title=TITLE, text=BODY)
    assert made["status"] == "ok", made
    done = dep.mcp("pack_ingest", pack_id="manual", title=TITLE, source_id="copy", text=BODY)
    assert done["status"] == "ok", done
    for options in WAYS:
        results = ask(world, QUESTION, pack_ids=["manual"], **options)["results"]
        home = _group(results, made["evidence_node"], "copy")
        [member] = home["metadata"]["folded_duplicates"]["members"]
        assert home["text"] == f"{BODY}\n{TITLE}"
        assert "text" not in member


@pytest.mark.parametrize("long", [False, True])
def test_locator_reads_the_exact_body_after_hiding_the_writer(world, long):
    dep = world.dep
    body = BODY + "끝" * QUERY_FIELD_CHAR_LIMIT if long else BODY
    done = dep.mcp("pack_ingest", pack_id=PACK, source_id="row", text=body, text_as_node=False)
    assert done["status"] == "ok", done
    with principal_scope(dep.principal):
        [item] = [r for r in dep.hybrid.query(QUESTION, pack_ids=[PACK]).results if r.node_id == "row"]
    assert item.text == body
    assert item.provenance == {"pack_id": PACK, "source_id": "row", "source_digest": strict_utf8_digest(body)}
    # 짧은 원문은 응답을 자를 때만 한도를 낮춰서 새 증명으로 위치자를 만든다.
    limit = QUERY_FIELD_CHAR_LIMIT if long else 10
    result = cap_query_item(item.to_cap_item(), limit=limit)
    assert result["text"] == body[:limit]
    locator = result["truncation"]["source_locator"]
    part = dep.mcp("ontology_get_source_range", source_locator=locator, offset_bytes=0, length_bytes=len(body.encode()))
    assert part["text"] == body
