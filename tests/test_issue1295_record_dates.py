"""#1295: 질의 결과는 그 기록의 시각을 잘리지 않는 자리에 싣는다.

노드의 시각은 ``metadata``에, 문서의 시각은 ``canonical.document_dates``에 있다. 저장소와 도구는 실제이고 임베딩만 가짜다.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from opencrab.ontology import result_text
from opencrab.ontology.result_text import dates
from opencrab.services.result_caps import QUERY_FIELD_CHAR_LIMIT as LIMIT
from opencrab.stores.sql_store import shared_write_unit
from tests._version_env import OTHER, PACK, batch, law_item
from tests.test_issue1217_session_text import _save
from tests.test_issue1258_similarity import versions as versions  # noqa: F401 -- fixture
from tests.test_query_text_1068 import LEGS, _ask, _call, _fail, _fork, _node, _only, _result
from tests.test_query_text_1068 import env as env  # noqa: F401 -- fixture

LONG = ("zz-near 신고 기한을 고치기로 정했다. " + "긴 본문 " * LIMIT)[:LIMIT + 50].strip()
TOLD = {"question_time": "2026-05-01 09:30:00", "시행일": "2026-06-01"}


def _evidence(e: Any, node_id: str, props: dict[str, Any], **kw: Any) -> None:
    _node(e, node_id, props, "evidence", "TextUnit", **kw)


def _without_dates(e: Any) -> None:
    """시각을 싣지 않는 제품으로 바꾼다. 대조군이다."""
    e.monkeypatch.setattr(result_text, "dates", lambda _props: {})


# ───────────────────── 시각인 값 ─────────────────────


@pytest.mark.parametrize("value", [
    "2026-01-02", "2026-01-02T03:04", "2026-01-02 03:04:05", "2026-01-02T03:04:05.123456+09:00", "2026-01-02T03:04:05Z", "2024-02-29"])
def test_a_day_or_a_time_is_a_date(value):
    assert dates({"정한 날": value}) == {"정한 날": value}


@pytest.mark.parametrize("value", [
    "2026", "2026-01", "20260102", "1.4.0", "2026-13-40", "2025-02-29", "2026-01-02 회의", "2026-01-02x03:04", "2026-01-02T", " 2026-01-02",
    "2026-01-02\n", "010-1234-5678", "02-123-4567", "2026-01-02 25:00", "２０２６-01-02", "", None, 20260102, True, ["2026-01-02"],
    {"at": "2026-01-02"}], ids=repr)
def test_another_value_is_no_date(value):
    assert dates({"value": value}) == {}


def test_the_names_that_a_result_shows_in_another_place_are_left_out():
    day = "2026-01-02"
    assert dates({"title": day, "name": day, "id": day, "pack_id": day, "owner_id": day, "space": day,
                  "provenance": {"retrieved_at": day}, "작성일": day}) == {"작성일": day}
    assert dates({"provenance": day}) == {}, "출처의 자리에는 객체만 있다"
    assert dates(None) == dates({}) == {}


# ───────────────────── 노드의 시각 ─────────────────────


@pytest.mark.parametrize("legs", LEGS)
def test_a_long_node_tells_its_dates_and_the_text_does_not_repeat_them(env, legs):  # noqa: F811
    _evidence(env, "turn", {"text": LONG, **TOLD, "page": 7})
    got = _result(_ask(env, **LEGS[legs]), "turn")
    assert TOLD.items() <= got["metadata"].items() and "page" not in got["metadata"]
    assert got["text"] == LONG[:LIMIT]


def test_a_short_node_tells_a_date_once(env):  # noqa: F811
    _evidence(env, "turn", {"text": "zz-near 신고 기한", **TOLD, "page": 7})
    got = _result(_ask(env), "turn")
    assert got["text"] == "zz-near 신고 기한\npage: 7" and TOLD.items() <= got["metadata"].items()


@pytest.mark.parametrize("found", ["row", "both"])
@pytest.mark.parametrize("body", ["zz-near 신고 기한의 짧은 원문", LONG], ids=["short", "long"])
@pytest.mark.parametrize("address", [False, True])
def test_the_leg_that_found_the_result_does_not_matter(env, found, body, address):  # noqa: F811
    """원문 행만 맞아도 노드의 시각이 있다. 행이 원본의 주소를 적었어도 같다(#1120). 노드의 다른 속성은 붙지 않는다."""
    _evidence(env, "ev", {"name": "제목", **TOLD, "page": 7})
    _row(env, "src-ev", body, node_id="ev", **({"source_url": "https://example.org/a"} if address else {}))
    if found == "row":
        env.monkeypatch.setattr(env.vec, "query", _drop_nodes(env.vec.query))
    got = _result(_ask(env, use_bm25=False), "ev")
    assert TOLD.items() <= got["metadata"].items() and "page" not in got["metadata"]
    assert got["text"].startswith(body[:LIMIT]) and "2026" not in got["text"]
    assert ("page: 7" in got["text"]) == (found == "both" and body != LONG)
    assert got["metadata"].get("provenance", {}).get("source_ref") == ("https://example.org/a" if address else None)


def _row(e: Any, source_id: str, text: str, pack: str = PACK, node_id: str | None = None, **meta: Any) -> None:
    """원문 행과 그 벡터. ``meta``는 행이 스스로 적은 값이다."""
    meta = {"pack_id": pack, "space": "evidence", "node_id": node_id or source_id, **meta}
    with shared_write_unit(e.sql):
        e.shared.validate_pack_writes({pack: e.shared.pack_incarnation(pack)})
        e.shared._uow.requested_pack = pack
        e.docs.upsert_source(source_id, text, dict(meta))
        e.vec.upsert_texts([text], [dict(meta)], [source_id])


def _drop_nodes(query: Any) -> Any:
    return lambda **kw: [hit for hit in query(**kw) if set(hit["metadata"]) != {"pack_id", "source", "node_id", "space"}]


def test_the_metadata_of_the_row_wins(env):  # noqa: F811
    _evidence(env, "ev", {"name": "제목", "작성일": "2026-01-01", "수정일": "2026-01-03"})
    _row(env, "src-ev", "zz-near 신고 기한", node_id="ev", 작성일="2026-01-02", 수정일="2026-01-03")
    got = _result(_ask(env), "ev")
    assert (got["metadata"]["작성일"], got["metadata"]["수정일"]) == ("2026-01-02", "2026-01-03")
    assert got["text"] == "zz-near 신고 기한\n제목\n작성일: 2026-01-01"  # 행과 다른 노드의 값은 글에 남는다.


def test_the_dates_of_a_node_in_another_space_or_pack_do_not_come(env):  # noqa: F811
    _node(env, "n", {"name": "x", **TOLD})
    _node(env, "m", {"name": "y", **TOLD})
    _row(env, "src", "zz-near 신고 기한", node_id="n")
    _row(env, "other", "zz-near 신고 기한 둘", pack=OTHER, node_id="m")
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "src", "other"))

    def told(node: str, **args: Any) -> bool:
        return "시행일" in _result(env.query("zz-near 신고 기한", use_bm25=False, **args), node)["metadata"]

    assert told("n") and not told("n", spaces=["evidence"]) and not told("other", pack_ids=[PACK, OTHER])


@pytest.mark.parametrize("body", ["zz-near 신고 기한 원문", LONG], ids=["short", "long"])
def test_the_text_of_one_pack_gets_no_dates_of_a_node_of_another(env, body):  # noqa: F811
    """다른 팩의 노드와 원문이 함께 맞아도 날짜는 그 노드에만 남는다."""
    _node(env, "n", {"name": "zz-near 신고 기한", **TOLD})
    _row(env, "other", body, pack=OTHER, node_id="n")
    answer = env.query("zz-near 신고 기한", pack_ids=[PACK, OTHER])
    got = _result(answer, "other")
    assert got["text"] == body[:LIMIT] and not TOLD.keys() & got["metadata"].keys()
    assert TOLD.items() <= _result(answer, "n")["metadata"].items()


@pytest.mark.parametrize("empty", ["", None])
def test_an_empty_value_of_the_row_hides_no_date(env, empty):  # noqa: F811
    _evidence(env, "ev", {"name": "제목", **TOLD})
    _row(env, "src-ev", LONG, node_id="ev", 시행일=empty)
    assert _result(_ask(env), "ev")["metadata"]["시행일"] == TOLD["시행일"]


def test_a_row_that_nobody_proved_gets_nothing_of_the_node(env):  # noqa: F811
    _node(env, "n", {"name": "x", **TOLD})
    _row(env, "src", "zz-near 신고 기한", node_id="n")
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "src"))
    env.monkeypatch.setattr(env.docs, "get_source_scoped_exact", _fail)
    assert "시행일" not in _result(_ask(env, use_bm25=False), "n")["metadata"]


@pytest.mark.parametrize("address", [False, True])
def test_only_the_dates_and_the_status_of_a_claim_come_with_its_source(env, address):  # noqa: F811
    """행이 주소를 적었어도 상태는 주장의 것이다(#1463)."""
    _node(env, "c", {"statement": "x", "confidence": 0.5, "status": "validated", **TOLD}, "claim", "Claim")
    _row(env, "src", "zz-near 신고 기한", node_id="c", **({"source_url": "https://example.org/a"} if address else {}))
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, "src"))
    got = _result(_ask(env, use_bm25=False), "c")["metadata"]
    assert TOLD.items() <= got.items() and got["status"] == "validated" and "confidence" not in got


def test_the_status_beside_an_address_is_of_the_same_pack_and_space_and_costs_no_read(env):  # noqa: F811
    for key in ("c", "foreign", "same"):
        _node(env, key, {"statement": "x", "status": "rejected"}, "claim", "Claim")
    with shared_write_unit(env.sql):  # 노드의 벡터를 지워야 다른 팩의 원문이 같은 id를 쓸 수 있다.
        env.shared.validate_pack_writes({PACK: env.shared.pack_incarnation(PACK)})
        env.shared._uow.requested_pack = PACK
        env.vec.delete(["same"], PACK)
    _evidence(env, "note", {"title": "기록", "status": "other"})
    rows = {"src-c": PACK, "src-foreign": OTHER, "src-note": PACK, "src-absent": PACK}
    for source_id, pack in rows.items():
        _row(env, source_id, f"zz-near 신고 기한 {source_id}", pack, source_id[4:], status="row", source_url="https://example.org/a")
    _row(env, "same", "zz-near 신고 기한 same", OTHER, status="row", source_url="https://example.org/a")
    env.monkeypatch.setattr(env.vec, "query", _only(env.vec, *rows, "same"))
    read: list[str] = []
    one, many = env.graph.get_node_by_id_scoped, env.graph.read_nodes_scoped
    env.monkeypatch.setattr(env.graph, "get_node_by_id_scoped", lambda key, *a, **kw: read.append(key) or one(key, *a, **kw))
    env.monkeypatch.setattr(env.graph, "read_nodes_scoped", lambda keys, *a, **kw: read.extend(keys) or many(keys, *a, **kw))

    def status(key: str, **args: Any) -> Any:
        answer = env.query("zz-near 신고 기한", pack_ids=[PACK, OTHER], use_bm25=False, use_fts=False, use_rerank=False,
                           include_canonical_ids=False, **args)
        return _result(answer, key)["metadata"]["status"]

    assert status("c") == "rejected" and read.count("c") == 1
    assert [status(key) for key in ("src-foreign", "same", "note", "absent")] == ["row"] * 4
    assert status("c", spaces=["evidence"]) == "row"


@pytest.mark.parametrize("failing", [False, True])
def test_a_node_that_gives_no_answer_changes_nothing(env, failing):  # noqa: F811
    env.seed_source("src", "zz-near 신고 기한", node_id="gone")
    before = _ask(env)
    if failing:
        def fail(*_args: Any) -> Any:
            raise RuntimeError("down")

        env.monkeypatch.setattr(env.graph, "get_node_by_id_scoped", fail)
    after = _ask(env)
    assert [(r["node_id"], r["text"], r["metadata"]) for r in after["results"]] == [
        (r["node_id"], r["text"], r["metadata"]) for r in before["results"]]


def test_a_folded_member_and_a_fork_tell_their_dates(env):  # noqa: F811
    for n, day in enumerate(("2026-01-01", "2026-01-02")):
        _evidence(env, f"ev{n}", {"name": f"제목 {n}", "작성일": day})
        env.seed_source(f"ev{n}", "zz-near 신고 기한", node_id=f"ev{n}", space="evidence")
    [top] = [r for r in _ask(env, use_bm25=False)["results"] if r["node_id"] in ("ev0", "ev1")]
    [member] = top["metadata"]["folded_duplicates"]["members"]
    assert {top["node_id"]: top["metadata"]["작성일"], member["node_id"]: member["metadata"]["작성일"]} == {
        "ev0": "2026-01-01", "ev1": "2026-01-02"}
    [copy] = [r for r in env.query("zz-near 신고 기한", pack_ids=[_fork(env, PACK)])["results"] if "신고" in r["text"]]
    assert {copy["metadata"]["작성일"], *(m["metadata"]["작성일"] for m in copy["metadata"]["folded_duplicates"]["members"])} == {
        "2026-01-01", "2026-01-02"}


def test_a_version_tells_the_dates_of_its_own_revision(versions):  # noqa: F811
    def law(key: str, day: str, start: str, end: str | None) -> dict[str, Any]:
        item = law_item("law:L:art3", key, body="zz-near omega", valid_from=start, valid_to=end)
        item["content"]["properties"]["공포일"] = day
        return item

    for args in (("r1", "2024-12-01", "2025-01-01", "2025-06-01"), ("r2", "2025-05-01", "2025-06-01", None)):
        versions.record(batch(law(*args)))
    for at, day in (("2025-03-01", "2024-12-01"), ("2025-07-01", "2025-05-01")):
        got = [r["metadata"].get("공포일") for r in versions.query("zz-near omega", valid_at=at)["results"] if "version" in r]
        assert got == [day]


# ───────────────────── 문서의 시각 ─────────────────────


def test_the_document_tells_its_dates_and_no_read_is_added(env):  # noqa: F811
    _node(env, "talk", {"title": "대화", **TOLD, "version": "1.4.0"}, "resource", "Document")
    _evidence(env, "turn", {"text": "zz-near 신고 기한", "document_id": "talk"})
    reads: list[str] = []
    read = env.graph.get_node_by_id_scoped
    env.monkeypatch.setattr(env.graph, "get_node_by_id_scoped", lambda node, packs: reads.append(node) or read(node, packs))
    got = _result(_ask(env), "turn")
    assert got["canonical"]["document_id"] == "talk" and got["canonical"]["document_dates"] == TOLD
    assert not TOLD.keys() & got["metadata"].keys()
    counted = sorted(reads)
    reads.clear()
    env.monkeypatch.setattr("opencrab.services.canonical_ids.dates", lambda _props: {})
    assert "document_dates" not in _result(_ask(env), "turn")["canonical"] and sorted(reads) == counted
    assert "canonical" not in _result(_ask(env, include_canonical_ids=False), "turn")


def test_a_document_of_another_pack_tells_no_date(env):  # noqa: F811
    _node(env, "talk", {"title": "대화", **TOLD}, "resource", "Document", pack=OTHER)
    _evidence(env, "turn", {"text": "zz-near 신고 기한", "document_id": "talk"})
    got = _result(env.query("zz-near 신고 기한"), "turn")["canonical"]
    assert got["document_id"] == "talk" and "document_dates" not in got


def test_a_document_without_a_date_or_that_is_the_result_adds_no_key(env):  # noqa: F811
    _node(env, "plain", {"title": "대화", "version": "1.4.0"}, "resource", "Document")
    _evidence(env, "turn", {"text": "zz-near 신고 기한", "document_id": "plain"})
    _evidence(env, "self", {"text": "zz-close 신고 기한", "document_id": "self", **TOLD})
    out = _ask(env)
    assert "document_dates" not in _result(out, "turn")["canonical"]
    alone = _result(out, "self")
    assert alone["canonical"]["document_id"] == "self" and "document_dates" not in alone["canonical"]
    assert TOLD.items() <= alone["metadata"].items()


def test_the_text_of_a_session_names_the_day_of_its_record(env):  # noqa: F811
    """본문 없는 기록의 자리에 나온 본문 노드에는 시각이 없다. 기록이 그 문서다(#1217)."""
    [text] = _save(env, "s1", "zz-near 대화의 본문")
    [got] = [r for r in env.query("zz-near project")["results"] if r["node_id"] == text]
    assert got["canonical"]["document_id"] == "s1" and got["canonical"]["document_dates"] == {"ended_at": "2026-12-24"}


# ───────────────────── 바뀌지 않는 것 ─────────────────────


def _bare(result: dict[str, Any]) -> tuple[Any, ...]:
    return result["node_id"], result["score"], result["raw_score"], result["source"]


@pytest.mark.parametrize("args", [{}, {"use_rerank": False}, {"spaces": ["evidence"]}], ids=str)
def test_the_ranking_is_as_before_and_a_result_without_a_date_is_the_same(env, args):  # noqa: F811
    _evidence(env, "dated", {"text": "zz-near 신고 기한", **TOLD})
    _evidence(env, "plain", {"text": "zz-close 신고 기한", "page": 7, "year": "2026", "tel": "02-123-4567"})
    env.seed_source("row", "zz-mid 신고 기한 원문", node_id="plain2", space="evidence")
    after = _ask(env, **args)["results"]
    _without_dates(env)
    before = _ask(env, **args)["results"]
    assert [_bare(r) for r in after] == [_bare(r) for r in before] and len(after) >= 3
    assert [r for r in after if r["node_id"] != "dated"] == [r for r in before if r["node_id"] != "dated"]
    assert [r for r in after if r["node_id"] == "dated"] != [r for r in before if r["node_id"] == "dated"]


def test_the_rerank_server_reads_the_same_text_as_before(env):  # noqa: F811
    _evidence(env, "dated", {"text": "zz-near 신고 기한", **TOLD})
    env.hybrid._rerank_server = model = MagicMock()
    model.scores.side_effect = lambda _question, texts: [0.5] * len(texts)
    got = _result(_ask(env), "dated")
    assert got["text"] == "zz-near 신고 기한" and TOLD.items() <= got["metadata"].items()
    [asked] = [text for text in model.scores.call_args.args[1] if text.startswith("zz-near 신고 기한")]
    assert all(f"\n{name}: {value}" in asked for name, value in TOLD.items())


def test_the_caps_still_apply(env):  # noqa: F811
    _evidence(env, "turn", {"text": LONG, **TOLD})
    got = _result(_ask(env), "turn")
    assert [cut["path"] for cut in got["truncation"]["fields"]] == [["text"]]
    assert _call(env, "ontology_get_node", node_id="turn")["properties"]["시행일"] == TOLD["시행일"]
    assert len(json.dumps(got, ensure_ascii=False)) < LIMIT + 2000


def test_the_command_line_shows_the_dates(env):  # noqa: F811
    _evidence(env, "turn", {"text": LONG, **TOLD})
    _evidence(env, "plain", {"text": "zz-close 신고 기한"})
    result = env.cli("zz-near 신고 기한", envelope=False)
    assert result.exit_code == 0, result.output
    shown = " ".join(result.output.split())
    assert "question_time=2026-05-01 09:30:00 시행일=2026-06-01" in shown and shown.count("시행일=") == 1
