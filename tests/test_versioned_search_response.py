"""혼합 검색 응답의 판본 선택과 블록(#842, #810 계약 HS1 H-T02, H-T03, H-T05, H-T06, H-T08, H-T16).

``ontology_query``를 실제 ``dispatch_tool``로 부른다. 판본 선택의 기대값은 자료를 만들 때 정한 판본과 판본 읽기
도구(``ontology_versions``)의 응답이다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import sqlite3

import pytest

from opencrab.auth import principal_scope
from opencrab.versions import coords
from tests._version_env import batch, event_item, law_item
from tests._version_search_env import SearchEnv

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                                reason="FTS5 contentless_delete needs SQLite 3.43 or newer")


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = SearchEnv(tmp_path / "s", monkeypatch)
    yield e
    e.close()


def expected(env, version_id: str) -> dict:
    seq = env.scalar("SELECT recorded_from_seq FROM version_states WHERE version_id = ? AND recorded_to_seq IS NULL",
                     (version_id,))
    return {"epoch": env.scalar("SELECT epoch FROM record_clock"), "recorded_from_seq": seq}


def revisions(resp: dict) -> dict[str, dict]:
    """응답의 개정본 결과(접힌 구성원 포함). 개정본 id별 결과 항목."""
    assert "error" not in resp, resp
    out: dict[str, dict] = {}
    for item in resp["results"]:
        members = ((item.get("metadata") or {}).get("folded_duplicates") or {}).get("members") or []
        for it in [item, *members]:
            if str(it.get("node_id")).startswith("vrev:"):
                out[it["node_id"]] = it
    return out


def versions_tool(env, **args) -> dict:
    from opencrab.mcp import tools

    env.monkeypatch.setattr(tools, "_get_context", env.context)
    with principal_scope(env.principal):
        return tools.dispatch_tool("ontology_versions", args)


def replay(resp: dict) -> dict:
    return {"known_seq": resp["as_of"]["known_seq"], "epoch": resp["as_of"]["epoch"]}


# 사건 근거: 본문의 6번째 바이트부터 5바이트("omega " 다음 낱말).
EVIDENCE = [{"ordinal": 0, "purpose": "event", "offset_bytes": 6, "length_bytes": 5}]


def evidence_bytes(env, resp: dict, item: dict) -> str:
    """H-T03 절차: 응답 좌표의 ``history``에서 결과 상태의 근거 행을 찾아 그 범위의 원문을 읽는다."""
    from opencrab.mcp import tools

    b = item["version"]
    hist = versions_tool(env, mode="history", logical_ids=[b["logical_id"]], **replay(resp))
    rows = [r for r in hist["items"] if r["row"] == "evidence" and r["version_id"] == b["version_id"]
            and r["recorded_from_seq"] == b["recorded_from_seq"]]
    assert len(rows) == 1, hist
    with principal_scope(env.principal):
        got = tools.ontology_get_source_range(rows[0]["source_locator"], rows[0]["offset_bytes"],
                                              rows[0]["length_bytes"])
    assert "error" not in got, got
    return got["text"]


# -- H-T02 과거 질의 ----------------------------------------------------------

@pytest.fixture
def history_env(env):
    """rev1(2025-01-01~2025-06-01)을 기록하고, 정정으로 본문을 바꾼 뒤, rev2(2025-06-01~)를 기록한다."""
    first = env.record(batch(law_item("law:L:art3", "rev1", body="zz-near omega first draft", valid_from="2025-01-01",
                                      valid_to="2025-06-01")))
    v1 = first["items"][0]["version_id"]
    seq1 = env.scalar("SELECT last_seq FROM record_clock")
    fixed = env.record(batch(law_item("law:L:art3", "rev1", body="zz-near omega first fixed", valid_from="2025-01-01",
                                      valid_to="2025-06-01", expected=expected(env, v1))))
    assert fixed["items"][0]["result"] == "corrected"
    second = env.record(batch(law_item("law:L:art3", "rev2", body="zz-mid omega second text",
                                       valid_from="2025-06-01")))
    env.seed_node("plain:1", props={"summary": "omega plain words"})
    return {"seq1": seq1, "draft": first["items"][0]["content_id"], "fixed": fixed["items"][0]["content_id"],
            "rev2": second["items"][0]["content_id"]}


def _texts(resp: dict) -> dict[str, str]:
    return {cid: it["text"] for cid, it in revisions(resp).items()}


def test_default_query_returns_the_current_version_only(env, history_env):
    resp = env.query("omega", limit=10)
    assert set(revisions(resp)) == {history_env["rev2"]}
    assert _texts(resp)[history_env["rev2"]] == "zz-mid omega second text"


def test_past_valid_at_returns_the_version_valid_then(env, history_env):
    """H-T02 과거 ``valid_at``: 그때 유효한 판본의 현재 본문(정정 뒤)이다."""
    resp = env.query("omega", limit=10, valid_at="2025-03-01")
    assert set(revisions(resp)) == {history_env["fixed"]}
    assert _texts(resp)[history_env["fixed"]] == "zz-near omega first fixed"
    assert resp["as_of"]["valid_at_source"] == "given"


def test_past_known_seq_returns_the_content_before_the_correction(env, history_env):
    """H-T02 과거 기록 시점: 정정 전 순번에서는 정정 전 본문이다. 그때 없던 rev2는 나오지 않는다."""
    epoch = env.scalar("SELECT epoch FROM record_clock")
    resp = env.query("omega", limit=10, valid_at="2025-03-01", known_seq=history_env["seq1"], epoch=epoch)
    assert set(revisions(resp)) == {history_env["draft"]}
    assert _texts(resp)[history_env["draft"]] == "zz-near omega first draft"
    now = env.query("omega", limit=10, known_seq=history_env["seq1"], epoch=epoch)
    assert set(revisions(now)) == set()


def test_past_known_at_returns_the_content_before_the_correction(env, history_env):
    """H-T02 과거 ``known_at``: 첫 기록 시각의 순번 경계로 해석한다."""
    us = env.scalar("SELECT recorded_us FROM record_tx WHERE seq = ?", (history_env["seq1"],))
    resp = env.query("omega", limit=10, valid_at="2025-03-01", known_at=coords.iso(us))
    assert resp["as_of"]["known_seq"] == history_env["seq1"]
    assert set(revisions(resp)) == {history_env["draft"]}


# -- H-T03 판본 읽기 도구와의 대조 --------------------------------------------

def test_valid_axis_results_agree_with_the_versions_tool(env, history_env):
    for args in ({}, {"valid_at": "2025-03-01"}):
        resp = env.query("omega", limit=10, **args)
        revs = revisions(resp)
        assert revs
        for cid, item in revs.items():
            block = item["version"]
            got = versions_tool(env, mode="as_of", logical_ids=[block["logical_id"]], **replay(resp), **args)
            unit = next(r for r in got["items"] if r["row"] == "unit")
            cand = [r for r in got["items"] if r["row"] == "candidate" and r["version_id"] == block["version_id"]]
            assert len(cand) == 1, (cid, got)
            assert cand[0]["content_id"] == cid
            assert block["unit_status"] == unit["status"]
            assert block["unit_candidate_count"] == unit["candidate_count"]
            assert block["inclusion"] == cand[0]["inclusion"]
            assert block["valid_from"] == cand[0]["state"]["valid_from"]
            assert block["valid_to"] == cand[0]["state"]["valid_to"]


def test_event_results_agree_with_history(env):
    """H-T03 사건: ``history``에 같은 ``version_id``와 ``recorded_from_seq``의 상태 행이 하나 있다."""
    env.record(batch(event_item("ev:1", body="omega event body", evidence=EVIDENCE)))
    resp = env.query("omega", limit=10)
    revs = revisions(resp)
    assert len(revs) == 1
    block = next(iter(revs.values()))["version"]
    assert evidence_bytes(env, resp, next(iter(revs.values()))) == "event"
    assert block["axis"] == "event" and block["inclusion"] == "not_applicable"
    assert block["unit_status"] == "not_applicable" and block["unit_candidate_count"] is None
    hist = versions_tool(env, mode="history", logical_ids=[block["logical_id"]], **replay(resp))
    rows = [r for r in hist["items"] if r.get("version_id") == block["version_id"]
            and (r.get("state") or {}).get("recorded", {}).get("from_seq") == block["recorded_from_seq"]]
    assert len(rows) == 1
    # 대조군: 사건을 as_of로 부르면 not_applicable 행만 낸다.
    as_of = versions_tool(env, mode="as_of", logical_ids=[block["logical_id"]], **replay(resp))
    assert as_of["items"] and all(r.get("inclusion", "not_applicable") == "not_applicable"
                                  or r.get("status") == "not_applicable" for r in as_of["items"])


# -- H-T05 병합과 접기 --------------------------------------------------------

def test_versions_never_merge_into_one_result_and_folds_keep_each_block(env):
    out = env.record(batch(
        law_item("law:F:1", "a", body="zz-near omega same body", valid_from="2025-01-01", source_key="src-a",
                 parallel_key={"target": "a"}),
        law_item("law:F:1", "b", body="zz-near omega same body", valid_from="2025-01-01", source_key="src-b",
                 parallel_key={"target": "b"}),
        law_item("law:C:1", "x", body="zz-close omega conflict x", valid_from="2025-01-01", source_key="src-a"),
        law_item("law:C:1", "y", body="zz-close omega conflict y", valid_from="2025-01-01", source_key="src-b"),
        law_item("law:S:1", "s", body="zz-mid omega selected twin", valid_from="2025-01-01", source_key="src-a"),
        law_item("law:S:2", "s", body="zz-mid omega selected twin", valid_from="2025-01-01", source_key="src-b"),
    ))
    cid = {f"{i['version_id']}": i["content_id"] for i in out["items"]}
    resp = env.query("omega", limit=20)
    revs = revisions(resp)
    assert set(revs) == set(cid.values())
    status = {it["version"]["logical_id"]: it["version"]["unit_status"] for it in revs.values()}
    assert status == {"law:F:1": "conditional", "law:C:1": "conflict", "law:S:1": "selected", "law:S:2": "selected"}
    for content_id, item in revs.items():
        block = item["version"]
        assert block["content_id"] == content_id and cid[block["version_id"]] == content_id
    bodies = {"law:C:1": {"x": "zz-close omega conflict x", "y": "zz-close omega conflict y"}}
    for item in revs.values():
        b = item["version"]
        if b["logical_id"] in bodies:
            assert item["text"] == bodies[b["logical_id"]][b["version_key"]]
    folded = [i for i in resp["results"] if (i.get("metadata") or {}).get("folded_duplicates")]
    assert folded
    for rep in folded:
        members = rep["metadata"]["folded_duplicates"]["members"]
        ids = {rep["version"]["version_id"], *(m["version"]["version_id"] for m in members)}
        assert len(ids) == 1 + len(members)


def test_plain_chunk_with_revision_node_id_metadata_stays_a_separate_result(env):
    """H-T05: 메타데이터 ``node_id``가 수용 개정본 id인 일반 원문은 행 id를 키로 한 별도 결과다."""
    out = env.record(batch(law_item("law:L:1", "a", body="zz-near omega revision body", valid_from="2025-01-01")))
    content = out["items"][0]["content_id"]
    env.seed_source("doc:collide", "zz-near omega plain collide", node_id=content)
    for rerank in (True, False):
        resp = env.query("omega", limit=10, use_rerank=rerank)
        by_id = {i["node_id"]: i for i in resp["results"]}
        assert content in by_id and "doc:collide" in by_id
        assert by_id[content]["text"] == "zz-near omega revision body"
        assert by_id["doc:collide"]["text"] == "zz-near omega plain collide"
        assert "version" in by_id[content] and "version" not in by_id["doc:collide"]


# -- H-T06 응답 필드 -----------------------------------------------------------

AS_OF_KEYS = {"epoch", "known_seq", "known_at", "known_at_source", "valid_at_source", "valid_at", "valid_window",
              "tzdata_version", "query_started_at"}
BLOCK_KEYS = ["logical_id", "version_id", "content_id", "jurisdiction", "source_key", "parallel_key", "version_key",
              "axis", "inclusion", "indeterminate_reason", "valid_from", "valid_to", "recorded_from_seq", "recorded",
              "time_zone", "basis_kind", "unit_status", "unit_candidate_count"]


def test_response_fields_for_mixed_results(env):
    env.record(batch(
        law_item("law:U:1", "u", body="zz-near omega uncertain", valid_from={"kind": "uncertain", "lo": "2029-06-01",
                                                                             "hi": "2030-06-01"}),
        law_item("law:K:1", "k", body="zz-close omega condition text", valid_from="2025-01-01",
                 evidence=[{"purpose": "condition", "ordinal": 0, "offset_bytes": 0, "length_bytes": 7}]),
        event_item("ev:2", body="zz-mid omega event"),
    ))
    env.seed_node("plain:1", props={"summary": "omega plain words"})
    resp = env.query("omega", limit=20)
    assert set(resp["as_of"]) == AS_OF_KEYS
    revs = revisions(resp)
    by_lid = {it["version"]["logical_id"]: it["version"] for it in revs.values()}
    unc = by_lid["law:U:1"]
    assert list(unc) == BLOCK_KEYS
    assert unc["inclusion"] == "indeterminate" and unc["indeterminate_reason"]
    assert by_lid["law:K:1"]["legal_applicability"] == "not_determined"
    assert list(by_lid["law:K:1"])[:-1] == BLOCK_KEYS
    ev = next(b for b in by_lid.values() if b["axis"] == "event")
    assert "event_at" in ev and "valid_from" not in ev and ev["time_zone"] is None
    plain = [i for i in resp["results"] if not str(i["node_id"]).startswith("vrev:")]
    assert plain and all("version" not in i and "arrivals" not in i for i in plain)


# -- H-T08 원문 범위 -----------------------------------------------------------

def test_source_locator_of_a_revision_reads_the_same_bytes_after_correction_and_retraction(env, monkeypatch):
    long_body = "zz-near omega " + " ".join(f"word{i}" for i in range(900))
    out = env.record(batch(law_item("law:R:1", "a", body=long_body, valid_from="2025-01-01")))
    content = out["items"][0]["content_id"]
    item = revisions(env.query("omega", limit=5))[content]
    locator = (item.get("truncation") or {}).get("source_locator")
    assert locator, item.get("truncation")

    def read():
        from opencrab.mcp import tools

        env.monkeypatch.setattr(tools, "_get_context", env.context)
        with principal_scope(env.principal):
            return tools.dispatch_tool("ontology_get_source_range", {"source_locator": locator, "offset_bytes": 0,
                                                                     "length_bytes": 8000})

    before = read()
    assert "error" not in before, before
    assert "word899" in str(before) and "corrected" not in str(before)
    vid = out["items"][0]["version_id"]
    env.record(batch(law_item("law:R:1", "a", body="zz-near omega corrected", valid_from="2025-01-01",
                              expected=expected(env, vid))))
    assert read() == before
    env.record(batch(law_item("law:R:1", "a", op="retract", expected=expected(env, vid))))
    assert read() == before


# -- H-T16 사건 ----------------------------------------------------------------

def test_event_evidence_bytes_follow_the_correction(env):
    """H-T16: 정정 전과 뒤의 결과에서 H-T03 절차로 읽은 근거 바이트가 그 상태의 근거 원문 바이트다."""
    first = env.record(batch(event_item("ev:7", body="omega first event", evidence=EVIDENCE)))
    vid = first["items"][0]["version_id"]
    seq1 = env.scalar("SELECT last_seq FROM record_clock")
    epoch = env.scalar("SELECT epoch FROM record_clock")
    env.record(batch(event_item("ev:7", body="omega fixed event", evidence=EVIDENCE, expected=expected(env, vid))))
    for args, want in (({"known_seq": seq1, "epoch": epoch}, "first"), ({}, "fixed")):
        resp = env.query("omega", limit=10, **args)
        revs = revisions(resp)
        assert len(revs) == 1, resp
        assert evidence_bytes(env, resp, next(iter(revs.values()))) == want


def test_event_correction_retraction_and_late_events(env):
    first = env.record(batch(event_item("ev:9", body="omega event first", event_at="2026-03-01T10:00:00Z")))
    vid = first["items"][0]["version_id"]
    seq1 = env.scalar("SELECT last_seq FROM record_clock")
    epoch = env.scalar("SELECT epoch FROM record_clock")
    env.record(batch(event_item("ev:9", body="omega event fixed", event_at="2026-03-01T10:00:00Z",
                                expected=expected(env, vid))))
    seq2 = env.scalar("SELECT last_seq FROM record_clock")
    env.record(batch(event_item("ev:late", body="omega late event", event_at="2025-01-01T00:00:00Z")))
    now = env.query("omega", limit=10)
    texts = {it["text"] for it in revisions(now).values()}
    assert texts == {"omega event fixed", "omega late event"}
    past = env.query("omega", limit=10, known_seq=seq1, epoch=epoch)
    assert {it["text"] for it in revisions(past).values()} == {"omega event first"}
    for resp in (now, past):
        for item in revisions(resp).values():
            b = item["version"]
            hist = versions_tool(env, mode="history", logical_ids=[b["logical_id"]], **replay(resp))
            rows = [r for r in hist["items"] if r.get("version_id") == b["version_id"]
                    and r["state"]["recorded"]["from_seq"] == b["recorded_from_seq"]]
            assert len(rows) == 1
            assert rows[0]["content_id"] == item["node_id"]
    env.record(batch({"op": "retract", "target": {"event_key": "ev:9", "space": "resource", "node_type": "Document",
                                                  "axis_kind": "event"},
                      "version": {"source_key": "session-1"}, "expected": expected(env, vid)}))
    after = env.query("omega", limit=10)
    assert {it["text"] for it in revisions(after).values()} == {"omega late event"}
    again = env.query("omega", limit=10, known_seq=seq2, epoch=epoch)
    assert {it["text"] for it in revisions(again).values()} == {"omega event fixed"}
