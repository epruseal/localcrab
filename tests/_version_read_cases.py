"""판본 읽기 시험 자료(#840, #806 계약 E-01~E-12, #809 계약 P-01~P-06).

자료 함수는 판본 쓰기 함수로 합성 자료를 넣는다. 쓰기 하나가 끝날 때마다 ``sync()``를 부른다. 그래서
PostgreSQL 대역이 같은 순번으로 따라온다(D-13). 각 함수는 (이름, 질의 인자) 목록을 돌려준다. SQLite 시험은
같은 자료로 위치와 상태를 단언하고, 등가 시험은 같은 질의의 두 백엔드 응답을 비교한다.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

from tests._version_env import batch, event_item, law_item

Sync = Callable[[], None]

A = {"version_key": "rev1", "valid_from": "2026-01-01", "valid_to": "2026-07-01"}
B = {"version_key": "rev2", "valid_from": "2026-07-01"}


def rec(env: Any, sync: Sync, *items: dict[str, Any], **kw: Any) -> dict[str, Any]:
    out = env.record(batch(*items, **kw))
    sync()
    return out


def retract(item: dict[str, Any], expected_state: dict[str, Any]) -> dict[str, Any]:
    """기록 항목에서 철회 항목을 만든다. 철회는 대상, 판본 키와 기대 상태만 받는다."""
    return {"op": "retract", "target": item["target"], "version": item["version"], "expected": expected_state}


def expected(env: Any, version_id: str) -> dict[str, Any]:
    state = env.conn.execute(
        "SELECT recorded_from_seq FROM version_states WHERE version_id = ? AND recorded_to_seq IS NULL",
        (version_id,)).fetchone()
    return {"epoch": env.scalar("SELECT epoch FROM record_clock"), "recorded_from_seq": state[0]}


def epoch(env: Any) -> str:
    return env.scalar("SELECT epoch FROM record_clock")


def seq_iso(env: Any, seq: int) -> str:
    from opencrab.versions import coords

    return coords.iso(env.scalar("SELECT recorded_us FROM record_tx WHERE seq = ?", (seq,)))


def ended_item(logical_id: str, version_key: str, *, end_kind: str | None, decided: str = "2025-12-01",
               **kw: Any) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    if end_kind is not None:
        extra = {"time_extra": {"end_kind": end_kind}, "evidence": [{"purpose": "end", "ordinal": 0}],
                 "source_dates": {"decided": decided}}
    return law_item(logical_id, version_key, **{**extra, **kw})


def never_item(logical_id: str, version_key: str, *, decided: str, body: str, **kw: Any) -> dict[str, Any]:
    item = law_item(logical_id, version_key, valid_from=None, body=body, time_extra={"never_effective": True},
                    evidence=[{"purpose": "end", "ordinal": 0}], source_dates={"decided": decided}, **kw)
    del item["time"]["valid_to"]
    item["time"]["time_origin"] = {}
    return item


def seed_edge(env: Any, from_id: str, relation: str, to_id: str, to_type: str) -> None:
    """시험 전용 시드. 개정본에서 나가는 엣지의 보호 트리거를 잠시 빼고 행 하나를 넣은 뒤 되돌린다."""
    import json

    from opencrab.stores.sql_store import shared_write_unit
    from opencrab.versions import schema as vschema

    names = ("ver_trg_edge_ins", "ver_trg_edge_reserved")
    with shared_write_unit(env.sql) as conn:
        from_type = conn.execute("SELECT node_type FROM graph_nodes WHERE node_id = ?", (from_id,)).fetchone()[0]
        pack = conn.execute("SELECT json_extract(properties, '$.pack_id') FROM graph_nodes WHERE node_id = ?",
                            (from_id,)).fetchone()[0]
        for name in names:
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute("INSERT INTO graph_edges (from_type, from_id, relation, to_type, to_id, properties) "
                     "VALUES (?, ?, ?, ?, ?, ?)", (from_type, from_id, relation, to_type, to_id,
                                                   json.dumps({"pack_id": pack})))
        for ddl in vschema.trigger_ddl():
            if vschema._object_name(ddl) in names:
                conn.execute(ddl)


def zone_item(logical_id: str, zone: str, **kw: Any) -> dict[str, Any]:
    item = law_item(logical_id, **kw)
    item["version"]["jurisdiction_time_zone"] = zone
    return item


# ---------------------------------------------------------------------------
# as_of 자료
# ---------------------------------------------------------------------------


def e01(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    rec(env, sync, law_item(**A), law_item(**B))
    values = ["2026-06-30", "2026-06-30T23:59:59.999999+09:00", "2026-07-01", "2026-07-01T00:00:00+09:00",
              "2026-06-30T15:00:00Z", "2026-06-30T14:59:59Z"]
    return [(f"e01:{v}", {"mode": "as_of", "valid_at": v}) for v in values]


def e02(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    rec(env, sync, law_item(valid_from="2026-03-01"))
    at = seq_iso(env, 1)
    base = {"mode": "as_of", "valid_at": "2026-03-05", "logical_ids": ["law:L:art3"]}
    return [
        ("e02:current", base),
        ("e02:before", {**base, "known_at": "2026-03-05T12:00:00+09:00"}),
        ("e02:at-record", {**base, "known_at": at}),
        ("e02:list-before", {"mode": "as_of", "valid_at": "2026-03-05", "known_at": "2026-03-05T12:00:00+09:00"}),
        ("e02:seq0", {**base, "known_seq": 0, "epoch": epoch(env)}),
        ("e02:seq0-list", {"mode": "as_of", "known_seq": 0, "epoch": epoch(env)}),
    ]


def e03(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    out = rec(env, sync, law_item(**A), law_item(**B))
    a, b = (i["version_id"] for i in out["items"])
    rec(env, sync, law_item(**{**A, "valid_to": "2026-08-01"}, expected=expected(env, a)),
        law_item(**{**B, "valid_from": "2026-08-01"}, expected=expected(env, b)))
    ep = epoch(env)
    return [
        ("e03:t1", {"mode": "as_of", "valid_at": "2026-07-15", "known_seq": 1, "epoch": ep}),
        ("e03:t2", {"mode": "as_of", "valid_at": "2026-07-15", "known_seq": 2, "epoch": ep}),
        ("e03:current", {"mode": "as_of", "valid_at": "2026-07-15"}),
        ("e03:history", {"mode": "history"}),
        ("e03:history-t1", {"mode": "history", "known_seq": 1, "epoch": ep}),
    ]


def e03b(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    out = rec(env, sync, law_item(**A), law_item(**B))
    b = out["items"][1]["version_id"]
    rec(env, sync, law_item(**{**B, "valid_from": "2026-08-01"}, expected=expected(env, b)))
    return [("e03b", {"mode": "as_of", "valid_at": "2026-07-15"})]


def e04(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    # 질의 시작 시각은 2030년이다(``FIXED_NOW_US``). 그래서 미래 시행은 2031년이다.
    rec(env, sync, law_item(version_key="a", valid_from="2026-01-01", valid_to="2031-01-01"),
        law_item(version_key="c", valid_from="2031-01-01"), law_item("law:L:art9", "c", valid_from="2031-01-01"))
    return [("e04:current", {"mode": "as_of"}), ("e04:future", {"mode": "as_of", "valid_at": "2031-01-02"})]


def e05(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    rec(env, sync,
        ended_item("law:D:1", "d", end_kind="repealed", valid_from="2025-01-01", valid_to="2026-01-01"),
        ended_item("law:D:2", "d", end_kind="expired", valid_from="2025-01-01", valid_to="2026-01-01"),
        ended_item("law:D:3", "d", end_kind=None, valid_from="2025-01-01", valid_to="2026-01-01"),
        never_item("law:N:1", "n", decided="2025-11-01", body="never one"),
        never_item("law:N:2", "n1", decided="2025-11-01", body="never two a"),
        never_item("law:N:2", "n2", decided="2025-12-01", body="never two b", source_key="src-b"))
    return [(f"e05:{v}", {"mode": "as_of", "valid_at": v}) for v in
            ("2025-12-31", "2026-01-01", "2025-12-31T23:59:59.999999+09:00", "2026-01-01T00:00:00+09:00")]


def e06(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    rec(env, sync, law_item(version_key="a", valid_from="2026-01-01", valid_to="2026-03-01"),
        law_item(version_key="b", valid_from="2026-04-01"))
    return [("e06:gap", {"mode": "as_of", "valid_at": "2026-03-15"}),
            ("e06:b", {"mode": "as_of", "valid_at": "2026-04-01"})]


def e07(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    rec(env, sync, law_item(version_key="u", valid_from={"kind": "unknown"}), law_item(**A))
    env.seed_node("plain")
    sync()
    return [("e07:aug", {"mode": "as_of", "valid_at": "2026-08-01"}),
            ("e07:may", {"mode": "as_of", "valid_at": "2026-05-01"}),
            ("e07:plain", {"mode": "as_of", "logical_ids": ["plain", "law:L:art3", "nowhere"]})]


def e08(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    rec(env, sync, law_item(version_key="x", valid_from="2026-01-01", source_key="src-X", body="text one"),
        law_item(version_key="y", valid_from="2026-01-01", source_key="src-Y", body="text two"),
        law_item("law:S:1", "x", valid_from="2026-01-01", source_key="src-X", body="same"),
        law_item("law:S:1", "y", valid_from="2026-01-01", source_key="src-Y", body="same"))
    return [("e08:conflict", {"mode": "as_of", "valid_at": "2026-02-01"}),
            ("e08:source", {"mode": "as_of", "valid_at": "2026-02-01", "source_keys": ["src-X"]})]


def e08_overlap(env: Any, sync: Sync, monkeypatch: Any) -> list[tuple[str, dict[str, Any]]]:
    """같은 중첩 금지 단위의 확정 중첩. 쓰기가 거부하므로 시험에서만 중첩 검사를 끄고 넣는다."""
    from opencrab.versions import write as vwrite

    rec(env, sync, law_item(version_key="x1", valid_from="2026-01-01"))
    with monkeypatch.context() as m:  # 이 패치만 되돌린다. 고정 시계와 도구 문맥 패치는 남긴다.
        m.setattr(vwrite, "overlapping_versions", lambda conn, unit: [])
        rec(env, sync, law_item(version_key="x2", valid_from="2026-03-01", body="other"))
    return [("e08:overlap", {"mode": "as_of", "valid_at": "2026-04-01"})]


def e09(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    rec(env, sync,
        law_item("law:M:1", "m", valid_from={"kind": "uncertain", "lo": "2026-03-01", "hi": "2026-04-01"}),
        law_item("law:M:2", "m", valid_from="2026-03"),
        law_item("law:P:1", "p", valid_from="2026-01-01", valid_to="2026-07-01T12:00:00+09:00"),
        law_item("law:P:1", "q", valid_from="2026-07-01T12:00:00+09:00"))
    return [(f"e09:{v}", {"mode": "as_of", "valid_at": v}) for v in
            ("2026-03-15", "2026-04-01", "2026-07-01", "2026-07-01T11:00:00+09:00")]


def e10(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    rec(env, sync, law_item(**A),
        law_item(**B, evidence=[{"purpose": "condition", "ordinal": 0, "offset_bytes": 0, "length_bytes": 7}]),
        law_item("law:G:1", "g", valid_from="2026-07-01", parallel_key={"target": "a"}, body="g"),
        law_item("law:G:1", "h", valid_from="2026-07-01", parallel_key={"target": "b"}, body="h"),
        law_item("law:G:2", "g", valid_from="2026-07-01", parallel_key={"target": "a"}, body="g"),
        law_item("law:G:2", "h", valid_from="2026-07-01", parallel_key={"target": "b"}, body="h"),
        law_item("law:G:2", "g2", valid_from="2026-07-01", parallel_key={"target": "a"}, body="g prime",
                 source_key="src-b"))
    return [("e10:aug", {"mode": "as_of", "valid_at": "2026-08-01"}),
            ("e10:jun", {"mode": "as_of", "valid_at": "2026-06-01"})]


def e11(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    explicit = {"time_extra": {"basis_kind": "article_explicit"}, "source_dates": {"promulgated": "2026-05-15"}}
    rec(env, sync,
        law_item("law:L:art3", "a3", valid_from="2025-01-01", valid_to="2026-07-01", **explicit),
        law_item("law:L:art3", "b3", valid_from="2026-07-01", **explicit),
        law_item("law:L:art5", "a5", valid_from="2025-01-01", valid_to="2027-01-01", **explicit),
        law_item("law:L:art5", "b5", valid_from="2027-01-01", **explicit),
        law_item("law:L:art7", "d7", valid_from="2026-07-01", time_extra={"basis_kind": "law_default_unchecked"}))
    return [("e11:jun", {"mode": "as_of", "valid_at": "2026-06-01"}),
            ("e11:aug", {"mode": "as_of", "valid_at": "2026-08-01"})]


def p_cases(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    end = {"valid_from": "2025-01-01"}
    rec(env, sync,
        # P-01: 가장 늦은 종료(3월)에 표식, 다른 출처의 이른 종료(2월)는 표식 없음.
        ended_item("law:P:01", "a", end_kind="repealed", valid_to="2026-03-01", **end),
        ended_item("law:P:01", "b", end_kind=None, valid_to="2026-02-01", source_key="src-b", **end),
        # P-02: 가장 늦은 종료에 표식이 없다.
        ended_item("law:P:02", "a", end_kind="repealed", valid_to="2026-02-01", **end),
        ended_item("law:P:02", "b", end_kind=None, valid_to="2026-03-01", source_key="src-b", **end),
        # P-03: 같은 시각 두 표식.
        ended_item("law:P:03", "a", end_kind="repealed", valid_to="2026-03-01", **end),
        ended_item("law:P:03", "b", end_kind="expired", valid_to="2026-03-01", source_key="src-b", **end),
        # P-04: 같은 시각에 표식 없는 판본이 있다.
        ended_item("law:P:04", "a", end_kind="repealed", valid_to="2026-03-01", **end),
        ended_item("law:P:04", "b", end_kind=None, valid_to="2026-03-01", source_key="src-b", **end),
        # P-05: 병행 키 하나가 끝나고 다른 키는 아직 시작 전이다.
        ended_item("law:P:05", "a", end_kind="repealed", valid_to="2026-03-01", parallel_key={"k": 1}, **end),
        law_item("law:P:05", "b", valid_from="2027-01-01", parallel_key={"k": 2}),
        # P-06: never_effective와 유효 판본.
        never_item("law:P:06", "n", decided="2025-06-01", body="never p06"),
        law_item("law:P:06", "v", valid_from="2025-01-01"))
    return [("p:2026-06-01", {"mode": "as_of", "valid_at": "2026-06-01"})]


def qt20(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    rec(env, sync, law_item(version_key="a", valid_from="2026-01-01", valid_to="2026-07-01T10:20:30+09:00"),
        law_item(version_key="b", valid_from="2026-07-01T10:20:30+09:00"))
    return [(f"qt20:{v}", {"mode": "as_of", "valid_at": v}) for v in
            ("2026-07-01T10:20+09:00", "2026-07-01T10:20:30+09:00", "2026-07-01T10:19+09:00",
             "2026-07-01T10:20:29.999999+09:00", "2026-07-01T10:20:30.000000+09:00")]


def qt21(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    rec(env, sync, law_item("law:U:1", "a", jurisdiction="KR"), event_item("ev1"))
    ep = epoch(env)
    rec(env, sync, law_item("law:U:1", "b", jurisdiction="US-CA"), law_item("law:U:2", "a"))
    q = {"mode": "as_of", "valid_at": "2026-08-01", "known_seq": 1, "epoch": ep}
    return [("qt21:list", q), ("qt21:direct", {**q, "logical_ids": ["law:U:2", "law:U:1", "law:U:2"]})]


def qt22(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    rec(env, sync, zone_item("law:Z:1", "Asia/Seoul", version_key="a", valid_from="2026-03-01"),
        zone_item("law:Z:2", "America/New_York", version_key="a", valid_from="2026-03-01",
                  jurisdiction="US-NY"))
    return [("qt22:list", {"mode": "as_of", "valid_at": "2026-03-01"})]


def expand_case(env: Any, sync: Sync) -> list[tuple[str, dict[str, Any]]]:
    """Q-T14. 후보 둘, 근거, 엣지. 도착은 관할 둘인 논리 대상, 사건 대상, 개정본, 일반 노드다."""
    two = rec(env, sync, zone_item("law:T:2", "Asia/Seoul", version_key="kr", valid_from="2026-01-01"),
              zone_item("law:T:2", "Europe/Paris", version_key="fr", valid_from="2026-01-01", jurisdiction="FR"))
    assert two["items"][0]["result"] == "recorded"
    ev = rec(env, sync, event_item("target-event"))
    ev_id = env.scalar("SELECT logical_id FROM versions WHERE version_id = ?", (ev["items"][0]["version_id"],))
    revs = rec(env, sync,
               law_item("law:R:in", "in", valid_from="2026-01-01", body="in"),
               law_item("law:R:before", "b", valid_from="2025-01-01", valid_to="2025-06-01", body="before"),
               law_item("law:R:after", "a", valid_from="2027-01-01", body="after"),
               never_item("law:R:never", "n", decided="2025-01-01", body="never r"),
               law_item("law:R:fix", "f", valid_from="2026-01-01", body="fix one"),
               law_item("law:R:gone", "g", valid_from="2026-01-01", body="gone"))
    names = ("law:R:in", "law:R:before", "law:R:after", "law:R:never", "law:R:fix", "law:R:gone")
    ids = dict(zip(names, revs["items"], strict=True))
    fix = ids["law:R:fix"]
    rec(env, sync, law_item("law:R:fix", "f", valid_from="2026-01-01", body="fix two",
                            expected=expected(env, fix["version_id"])))
    rec(env, sync, law_item("law:R:gone", "g", op="retract", expected=expected(env, ids["law:R:gone"]["version_id"])))
    ev_rev = ev["items"][0]["content_id"]
    edges = [{"relation": "cites", "to_id": "law:T:2"}, {"relation": "cites", "to_id": ev_id},
             {"relation": "cites", "to_id": ids["law:R:in"]["content_id"]},
             {"relation": "cites", "to_id": ids["law:R:before"]["content_id"]},
             {"relation": "cites", "to_id": ids["law:R:after"]["content_id"]},
             {"relation": "cites", "to_id": ids["law:R:never"]["content_id"]},
             {"relation": "cites", "to_id": fix["content_id"]},
             {"relation": "cites", "to_id": ids["law:R:gone"]["content_id"]},
             {"relation": "cites", "to_id": ev_rev}]
    ev2 = [{"purpose": "basis", "ordinal": 0}, {"purpose": "basis", "ordinal": 1}, {"purpose": "valid_from",
                                                                                   "ordinal": 0}]
    x = rec(env, sync,
            law_item("law:X:1", "x", valid_from="2026-01-01", source_key="src-a", body="x one", chunks=["c1"],
                     evidence=ev2, edges=copy.deepcopy(edges),
                     time_extra={"time_origin": {"valid_from": {"kind": "source_text"}}}),
            law_item("law:X:1", "y", valid_from={"kind": "unknown"}, source_key="src-b", body="x two",
                     edges=[{"relation": "cites", "to_id": "law:T:2"}]))
    # 판본이 아닌 노드로 가는 내용 엣지는 쓰기가 받지 않는다(6.5절의 방어 규칙). 시험 전용 시드로 넣는다.
    env.seed_node("plain-target")
    seed_edge(env, x["items"][0]["content_id"], "mentions", "plain-target", "Document")
    sync()
    return [("expand", {"mode": "as_of", "valid_at": "2026-08-01", "expand": "content_edges",
                        "logical_ids": ["law:X:1"]})]


def e12(env: Any, sync: Sync) -> dict[str, Any]:
    """사건 e1, e2, 늦은 e0을 기록하고 e1을 정정한다. 순번은 e1=1, e2=2, e0=3, e1 정정=4다."""
    e1 = rec(env, sync, event_item("e1", event_at="2026-03-01T10:00:00+09:00", body="e1 typo"))
    rec(env, sync, event_item("e2", event_at="2026-03-01T10:05:00+09:00", body="e2"))
    rec(env, sync, event_item("e0", event_at="2026-03-01T09:50:00+09:00", body="e0"))
    item = e1["items"][0]
    rec(env, sync, event_item("e1", event_at="2026-03-01T10:00:00+09:00", body="e1 fixed",
                              expected=expected(env, item["version_id"])))
    lid = env.scalar("SELECT logical_id FROM versions WHERE version_id = ?", (item["version_id"],))
    return {"e1": lid, "known_at": seq_iso(env, 2)}


AS_OF_CASES = {"e01": e01, "e02": e02, "e03": e03, "e03b": e03b, "e04": e04, "e05": e05, "e06": e06,
               "e07": e07, "e08": e08, "e09": e09, "e10": e10, "e11": e11, "p": p_cases, "qt20": qt20,
               "qt21": qt21, "qt22": qt22, "expand": expand_case}
