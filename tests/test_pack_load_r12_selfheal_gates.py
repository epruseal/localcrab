"""r12 — #142 재리뷰(26abfce 기준) 신규 3건: 증분 자가치유 결손 폐쇄 게이트.

`design_fix_round12.md`(적대 검수 PASS, 첫 라운드)의 폐쇄 게이트 ㉮~㉲ 중
이 파일이 담당하는 부분을 코드로 건다. 전부 "유실 상태가 same/미계수 판정에
가려 영구 미회수" 클래스다.

- R1 (P1): `load_chunks_incremental` 의 c_same 경로가 벡터만 유실된 상태를
  방치한다 — 텍스트·메타가 라이브와 같으면 벡터 존재를 안 보고 same 으로
  끝난다.
- R2 (P2): `load_nodes_incremental` 의 n_same 경로가 현재 space 의 doc 행
  유실을 방치한다 — graph 는 same 인데 doc 만 없는 상태(지난 런의 부분
  실패 잔재)가 영구화된다.
- R3 (P2): 구 타입 행 삭제가 실패하면 warning 만 남기고 err 미계수, 그리고
  `live_pack_state` 가 node_id 로 collapse 해 다음 런이 same 으로 보고
  재시도하지 않는다 — 구 행 + cascade 엣지가 영구 잔존한다.

기존 픽스처·더블은 `tests/test_pack_load.py`(진짜 SQLite 3스토어)와
`tests/test_pack_load_r11_pg_gates.py`(PG형 fake)에서 재사용한다(세 번째
사본 방지).
"""
from __future__ import annotations

import json
import logging
import sqlite3

from opencrab.pack import load as pack_load
from tests.test_pack_load import (  # noqa: F401 — 기존 픽스처·더블 재사용
    _node,
    _NoVec,
    _RecordingVec,
    _write_jsonl,
    live,
    pack_sql,
)
from tests.test_pack_load_r11_pg_gates import _pg_fakes

# ───────────────────────── R1 전용 더블 ─────────────────────────

class _EnumerableVec:
    """`_vec_backend()` 가 `kind="sql"` 로 인식하는 형태(`_conn`+`_table`+
    `pack_id` 컬럼)이면서 `upsert_texts` 도 지원한다.

    기존 `_RecordingVec` 은 전자가 없다(`_conn`/`_table`/`_collection`/
    `_engine` 어느 것도 없어 kind=None — R1 검사가 항상 skip 된다, 회귀
    안전판으로는 맞지만 R1 회수 경로 자체는 이 더블로 못 켠다). 기존
    `_SqliteVecLike` 는 후자가 없다(`upsert_texts` 미구현이라
    `load_chunks_incremental` 의 flush 를 못 받는다). 둘을 합쳐야 "벡터
    존재 검사 → 재임베딩 회수" 전체가 실제로 지나간다.
    """

    _table = "vectors_kure"

    def __init__(self, pack_id: str = "pack-1"):
        self.available = True
        self.pack_id = pack_id
        self._conn = sqlite3.connect(":memory:")
        self._conn.execute(
            f"CREATE TABLE {self._table} "
            "(node_id TEXT PRIMARY KEY, pack_id TEXT, metadata TEXT)")
        self._conn.commit()
        self.upsert_calls: list[list[str]] = []

    def rows(self) -> set[str]:
        return {r[0] for r in self._conn.execute(f"SELECT node_id FROM {self._table}")}

    def upsert_texts(self, texts, ids=None, metadatas=None):
        ids = list(ids or [])
        self.upsert_calls.append(ids)
        for i in ids:
            self._conn.execute(
                f"INSERT OR REPLACE INTO {self._table}(node_id, pack_id) VALUES (?, ?)",
                (i, self.pack_id))
        self._conn.commit()

    def delete(self, ids, pack_id=None):
        ids = list(ids)
        if not ids:
            return
        ph = ",".join("?" * len(ids))
        self._conn.execute(f"DELETE FROM {self._table} WHERE node_id IN ({ph})", ids)
        self._conn.commit()


def _chunk_row(cid: str, text: str = "본문", **meta) -> dict:
    return {"id": cid, "document_id": "n1", "text": text, "metadata": meta}


def _live_chunks_from_docs(docs) -> dict[str, tuple[str, dict]]:
    return {sid: (txt, json.loads(md)) for sid, txt, md in docs._conn.execute(
        "SELECT source_id, text, metadata FROM doc_sources")}


# ───────────────────────── 게이트 ㉮ — R1 ─────────────────────────

class TestLiveVecIdsHelperContract:
    """`_live_vec_ids` 자체의 계약 — kind 판별 기준(review 권고 #1)."""

    def test_unavailable_backend_returns_none(self):
        assert pack_load._live_vec_ids(_NoVec(), "pack-1") is None

    def test_available_but_unrecognized_backend_returns_none(self):
        """`available=True` 이지만 `_conn`/`_collection`/`_engine` 어느 것도
        없는 백엔드(`_RecordingVec`) — kind 는 None 이다. `vec.available` 만
        보면 이 경우를 "가용"으로 오판해 빈 집합을 돌려주게 된다."""
        assert pack_load._live_vec_ids(_RecordingVec(), "pack-1") is None

    def test_recognized_sql_backend_returns_a_set(self):
        vec = _EnumerableVec("pack-1")
        assert pack_load._live_vec_ids(vec, "pack-1") == set()
        vec.upsert_texts(texts=["t"], ids=["c1"], metadatas=[{}])
        assert pack_load._live_vec_ids(vec, "pack-1") == {"c1"}


class TestVectorOnlyLossRecovery:
    """R1 — c_same 경로가 벡터만 유실된 상태를 회수해야 한다."""

    def test_vector_only_loss_is_recovered_as_txt_then_converges_to_same(
            self, live, tmp_path, pack_sql):
        _b, _g, docs = live
        f = _write_jsonl(tmp_path / "c.jsonl", [_chunk_row("c1")])
        vec0 = _EnumerableVec("pack-1")
        pack_load.load_chunks("pack-1", f, vec0, docs, sql=pack_sql)
        live_chunks = _live_chunks_from_docs(docs)

        # 벡터축 전체 유실 재현(부분 복원·백엔드 삭제) — doc 은 그대로.
        vec1 = _EnumerableVec("pack-1")
        c_new, c_txt, c_meta, c_same, err, ids, _vu = pack_load.load_chunks_incremental(
            "pack-1", f, vec1, docs, live_chunks, sql=pack_sql)
        assert (c_new, c_txt, c_meta, c_same, err) == (0, 1, 0, 0, 0), (
            f"벡터 유실이 same 으로 방치됐다: new={c_new} txt={c_txt} meta={c_meta} same={c_same}")
        assert vec1.rows() == {"c1"}, "벡터가 회수되지 않았다"
        assert ids == {"c1"}

        # 2회차: 이제 벡터가 있으니 same 으로 수렴한다.
        live_chunks2 = _live_chunks_from_docs(docs)
        c_new2, c_txt2, c_meta2, c_same2, err2, _ids2, _vu2 = pack_load.load_chunks_incremental(
            "pack-1", f, vec1, docs, live_chunks2, sql=pack_sql)
        assert (c_new2, c_txt2, c_meta2, c_same2, err2) == (0, 0, 0, 1, 0), (
            f"2회차가 same 으로 수렴하지 않았다: {(c_new2, c_txt2, c_meta2, c_same2, err2)}")
        assert vec1.upsert_calls == [["c1"]], "2회차에 재임베딩이 또 일어났다"

    def test_vec_unavailable_skips_the_check_and_keeps_current_behavior(
            self, live, tmp_path, pack_sql):
        """벡터 축 없는 배포(kind None) — 검사 자체가 skip 되고 현행 동작
        (텍스트·메타 동일이면 same, 재임베딩 없음)이 보존돼야 한다."""
        _b, _g, docs = live
        f = _write_jsonl(tmp_path / "c.jsonl", [_chunk_row("c1")])
        pack_load.load_chunks("pack-1", f, _RecordingVec(), docs, sql=pack_sql)
        live_chunks = _live_chunks_from_docs(docs)

        vec2 = _RecordingVec()
        c_new, c_txt, c_meta, c_same, err, _ids, _vu = pack_load.load_chunks_incremental(
            "pack-1", f, vec2, docs, live_chunks, sql=pack_sql)
        assert (c_new, c_txt, c_meta, c_same, err) == (0, 0, 0, 1, 0)
        assert vec2.calls == [], "vec 미가용인데 재임베딩을 호출했다"

    def test_meta_changed_with_vector_absent_still_self_heals_via_txt(
            self, live, tmp_path, pack_sql):
        """기존 c_meta 자가치유(부재→`_vec_meta_update` False→txt 우회) 회귀
        확인 — R1 이 메타 분기보다 뒤에 있으므로 이 경로엔 관여하지 않아야
        한다."""
        _b, _g, docs = live
        f1 = _write_jsonl(tmp_path / "c1.jsonl", [_chunk_row("c1", "본문", 쪽="3")])
        pack_load.load_chunks("pack-1", f1, _RecordingVec(), docs, sql=pack_sql)
        live_chunks = _live_chunks_from_docs(docs)

        f2 = _write_jsonl(tmp_path / "c2.jsonl", [_chunk_row("c1", "본문", 쪽="99")])
        vec = _EnumerableVec("pack-1")  # 인식되는 백엔드이지만 벡터는 부재
        c_new, c_txt, c_meta, c_same, err, _ids, _vu = pack_load.load_chunks_incremental(
            "pack-1", f2, vec, docs, live_chunks, sql=pack_sql)
        assert (c_txt, c_meta, c_same) == (1, 0, 0), (
            f"벡터 부재에서 메타 경로가 txt 로 안 우회했다(기존 자가치유 회귀): "
            f"txt={c_txt} meta={c_meta} same={c_same}")

    def test_removing_the_check_would_leave_the_vector_loss_forever(
            self, live, tmp_path, monkeypatch, pack_sql):
        """변형(검사 제거) red 확인 — `_live_vec_ids` 를 항상 None 으로
        되접는 스텁으로 몽키패치해 "검사 삭제" 상태를 흉내낸다. 그러면 벡터
        유실이 same 으로 영구 방치돼야 한다(위 회수 테스트가 실제로 이
        경로에 의존한다는 증거)."""
        _b, _g, docs = live
        f = _write_jsonl(tmp_path / "c.jsonl", [_chunk_row("c1")])
        vec0 = _EnumerableVec("pack-1")
        pack_load.load_chunks("pack-1", f, vec0, docs, sql=pack_sql)
        live_chunks = _live_chunks_from_docs(docs)

        vec1 = _EnumerableVec("pack-1")  # 벡터 유실 재현(빈 스토어)
        monkeypatch.setattr(pack_load, "_live_vec_ids", lambda vec, pack: None)
        _n, c_txt, _m, c_same, _e, _ids, _vu = pack_load.load_chunks_incremental(
            "pack-1", f, vec1, docs, live_chunks, sql=pack_sql)
        assert (c_txt, c_same) == (0, 1), (
            "검사가 무력화된 변형에서도 same 이 아니면 이 테스트가 회귀를 못 잡는다")
        assert vec1.rows() == set(), "변형에서는 벡터가 회수되면 안 된다(대조군)"


# ───────────────────────── 게이트 ㉯ — R2 ─────────────────────────

class TestDocRowLossRecovery:
    """R2 — n_same 경로가 현재 space 의 doc 행 유실을 회수해야 한다."""

    def test_doc_row_only_loss_is_recovered_as_chg_then_converges_to_same(
            self, live, tmp_path, pack_sql):
        builder, graph, docs = live
        f = _write_jsonl(tmp_path / "n.jsonl", [_node(id="n1")])
        pack_load.load_nodes("pack-1", f, builder, {})
        assert docs._conn.execute(
            "SELECT COUNT(*) FROM doc_nodes WHERE space=? AND node_id=?",
            ("resource", "n1")).fetchone()[0] == 1, "사전조건: doc 행이 있어야 한다"

        # doc 행만 유실 — graph 는 그대로(지난 런의 add_node 가 graph 는 쓰고
        # doc 만 실패한 잔재를 재현).
        docs._conn.execute(
            "DELETE FROM doc_nodes WHERE space=? AND node_id=?", ("resource", "n1"))
        docs._conn.commit()

        state = pack_load.live_pack_state("pack-1", graph, docs, _NoVec())
        assert "n1" not in state["doc_node_spaces"], "전제: doc 행이 사라져야 한다"

        n_new, n_chg, n_same, skip, err, _ids, _vu = pack_load.load_nodes_incremental(
            "pack-1", f, builder, {}, state["nodes"], graph, docs, state["doc_node_spaces"], sql=pack_sql)
        assert (n_new, n_chg, n_same, skip, err) == (0, 1, 0, 0, 0), (
            f"doc 행 유실이 same 으로 방치됐다: new={n_new} chg={n_chg} same={n_same}")
        assert docs._conn.execute(
            "SELECT COUNT(*) FROM doc_nodes WHERE space=? AND node_id=?",
            ("resource", "n1")).fetchone()[0] == 1, "doc 행이 회수되지 않았다"

        # 2회차: doc 행이 이제 존재하니 same 으로 수렴한다.
        state2 = pack_load.live_pack_state("pack-1", graph, docs, _NoVec())
        n_new2, n_chg2, n_same2, skip2, err2, _ids2, _vu2 = pack_load.load_nodes_incremental(
            "pack-1", f, builder, {}, state2["nodes"], graph, docs, state2["doc_node_spaces"], sql=pack_sql)
        assert (n_new2, n_chg2, n_same2, skip2, err2) == (0, 0, 1, 0, 0), (
            f"2회차가 same 으로 수렴하지 않았다: {(n_new2, n_chg2, n_same2, skip2, err2)}")

    def test_doc_recovery_emits_an_aggregate_warning_once(self, live, tmp_path, caplog, pack_sql):
        """#301: doc 행 유실 회수가 발동하면 집계 경고가 뜨고, 다음 런이
        same 으로 수렴하면 그 경고가 사라진다(1회성 유실, #279 형과 대조).
        경고는 정확히 1번 뜨고, 그 안의 건수 필드는 실제 발동 횟수(1)와
        같아야 한다(집계 건수를 무조건 0으로 박아도 통과하는 빈 검사를
        막는다, codex 이중검증 재정)."""
        builder, graph, docs = live
        f = _write_jsonl(tmp_path / "n.jsonl", [_node(id="n1")])
        pack_load.load_nodes("pack-1", f, builder, {})
        docs._conn.execute(
            "DELETE FROM doc_nodes WHERE space=? AND node_id=?", ("resource", "n1"))
        docs._conn.commit()

        state = pack_load.live_pack_state("pack-1", graph, docs, _NoVec())
        with caplog.at_level(logging.WARNING):
            pack_load.load_nodes_incremental(
                "pack-1", f, builder, {}, state["nodes"], graph, docs, state["doc_node_spaces"], sql=pack_sql)
        aggregate = [r for r in caplog.records if "유실 회수 누적" in r.getMessage()]
        assert len(aggregate) == 1, (
            "1회차는 유실 회수 누적 경고가 정확히 1번 떠야 한다")
        assert "누적 1건" in aggregate[0].getMessage(), (
            f"경고의 건수 필드가 실제 발동 횟수(1)와 달랐다: {aggregate[0].getMessage()}")

        caplog.clear()
        state2 = pack_load.live_pack_state("pack-1", graph, docs, _NoVec())
        with caplog.at_level(logging.WARNING):
            pack_load.load_nodes_incremental(
                "pack-1", f, builder, {}, state2["nodes"], graph, docs, state2["doc_node_spaces"], sql=pack_sql)
        assert not any("유실 회수 누적" in r.getMessage() for r in caplog.records), (
            "2회차는 same 으로 수렴했으니 유실 회수 누적 경고가 없어야 한다"
        )

    def test_persistent_doc_write_failure_keeps_the_warning_recurring(
            self, live, tmp_path, caplog, pack_sql):
        """#301 본 시나리오: doc 쓰기가 매 런 계속 실패하면(행이 매번 없다)
        회수 경로가 매 런 재발동하고, 집계 경고도 매 런 다시 떠야 한다
        (#279 류 1회성 전이라면 2회차에 사라져야 하는데 여기서는 안
        사라진다는 것이 대조점이다). 노드를 둘 써서 매 회차 회수 발동이
        정확히 2건임을, 그리고 경고가 노드마다가 아니라 런당 정확히
        1번(집계 블록이 루프 밖에 있다는 것)임을 함께 고정한다(codex
        이중검증 재정. 집계 블록이 루프 안으로 옮겨져도 통과하는 빈
        검사를 막는다)."""
        builder, graph, docs = live
        f = _write_jsonl(tmp_path / "n.jsonl", [_node(id="n1"), _node(id="n2")])
        pack_load.load_nodes("pack-1", f, builder, {})

        for _round in range(3):
            docs._conn.execute(
                "DELETE FROM doc_nodes WHERE space=? AND node_id IN (?, ?)",
                ("resource", "n1", "n2"))
            docs._conn.commit()
            state = pack_load.live_pack_state("pack-1", graph, docs, _NoVec())
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                n_new, n_chg, n_same, skip, err, _ids, _vu = pack_load.load_nodes_incremental(
                    "pack-1", f, builder, {}, state["nodes"], graph, docs,
                    state["doc_node_spaces"], sql=pack_sql)
            assert (n_new, n_chg, n_same, skip, err) == (0, 2, 0, 0, 0), (
                f"매 회차 doc 행 유실 둘 다 chg 로 회수돼야 한다: {(n_new, n_chg, n_same, skip, err)}")
            aggregate = [r for r in caplog.records if "유실 회수 누적" in r.getMessage()]
            assert len(aggregate) == 1, (
                f"{_round + 1}회차에서 집계 경고가 노드마다가 아니라 런당 정확히 "
                f"1번 떠야 한다: {len(aggregate)}번 떴다")
            assert "누적 2건" in aggregate[0].getMessage(), (
                f"{_round + 1}회차 경고의 건수 필드가 실제 발동 횟수(2)와 달랐다: "
                f"{aggregate[0].getMessage()}")

    def test_anchor_node_is_not_reloaded_when_doc_node_spaces_lacks_it(
            self, live, tmp_path, pack_sql):
        """F4-b 는 앵커를 `doc_node_spaces` 에서 아예 뺀다 — R2 검사가 앵커를
        예외하지 않으면 앵커마다 매 런 "doc 행 없음"으로 오판해 재적재
        루프가 열린다(설계 권고 #2)."""
        builder, graph, docs = live
        f = _write_jsonl(tmp_path / "n.jsonl",
                          [_node(id="dataset:foo", node_type="Dataset", space="resource")])
        pack_load.load_nodes("pack-1", f, builder, {})

        state = pack_load.live_pack_state("pack-1", graph, docs, _NoVec())
        assert "dataset:foo" not in state["doc_node_spaces"], (
            "전제: F4-b 가 앵커를 doc_node_spaces 에서 뺀다")

        n_new, n_chg, n_same, skip, err, _ids, _vu = pack_load.load_nodes_incremental(
            "pack-1", f, builder, {}, state["nodes"], graph, docs, state["doc_node_spaces"], sql=pack_sql)
        assert (n_new, n_chg, n_same, skip, err) == (0, 0, 1, 0, 0), (
            f"앵커 노드가 doc_node_spaces 부재로 오탐 재적재됐다: "
            f"new={n_new} chg={n_chg} same={n_same}")

    def test_removing_the_check_would_leave_the_doc_row_loss_forever(
            self, live, tmp_path, monkeypatch, pack_sql):
        """변형(검사 제거) red 확인 — `doc_node_spaces` 를 항상 실측대로
        보이게 강제하는 대신, 검사 조건 자체를 무력화(F4-c 정리 함수처럼
        "항상 존재"로 보이게)하면 doc 행 유실이 same 으로 영구 방치돼야
        한다."""
        builder, graph, docs = live
        f = _write_jsonl(tmp_path / "n.jsonl", [_node(id="n1")])
        pack_load.load_nodes("pack-1", f, builder, {})
        docs._conn.execute(
            "DELETE FROM doc_nodes WHERE space=? AND node_id=?", ("resource", "n1"))
        docs._conn.commit()
        state = pack_load.live_pack_state("pack-1", graph, docs, _NoVec())

        orig = pack_load._is_anchor_node
        # R2 검사를 무력화하는 가장 직접적인 방법: 모든 노드를 "앵커"로
        # 보이게 만들어 `doc_row_missing` 판정이 항상 False 로 꺾이게 한다
        # (실코드 조건 `not _is_anchor_node(...) and ...` 의 첫 항을 죽인다).
        monkeypatch.setattr(pack_load, "_is_anchor_node", lambda *a, **kw: True)
        n_new, n_chg, n_same, skip, err, _ids, _vu = pack_load.load_nodes_incremental(
            "pack-1", f, builder, {}, state["nodes"], graph, docs, state["doc_node_spaces"], sql=pack_sql)
        monkeypatch.setattr(pack_load, "_is_anchor_node", orig)

        assert (n_chg, n_same) == (0, 1), (
            "검사가 무력화된 변형에서도 same 이 아니면 이 테스트가 회귀를 못 잡는다")
        assert docs._conn.execute(
            "SELECT COUNT(*) FROM doc_nodes WHERE space=? AND node_id=?",
            ("resource", "n1")).fetchone()[0] == 0, "변형에서는 doc 행이 회수되면 안 된다(대조군)"


# ───────────────────────── 게이트 ㉰ — R3 ─────────────────────────

class TestDupTypeNodeRowsHelper:
    """`_dup_type_node_rows` 단위 계약 — PG형 fake 에서 방언 위반 없이
    동작해야 한다(게이트 ㉱)."""

    def test_groups_by_node_id_within_the_named_pack_only(self):
        graph, _docs = _pg_fakes()
        graph.seed_node("Document", "n1", "pack-1")
        # The issue80 graph key is node_id alone, so a second type for the
        # same id is rejected by the target primary key instead of becoming a
        # repair candidate.
        try:
            graph.seed_node("Concept", "n1", "pack-1")
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("global node_id uniqueness was not enforced")
        graph.seed_node("Document", "n2", "pack-1")    # 중복 없음
        graph.seed_node("Agent", "n3", "pack-2")

        got = pack_load._dup_type_node_rows(graph, "pack-1")
        assert got == {"n1": {"Document"}, "n2": {"Document"}}

    def test_sqlite_backend_agrees(self, live, tmp_path):
        builder, graph, docs = live
        f = _write_jsonl(tmp_path / "n.jsonl", [_node(id="n1", node_type="Document")])
        pack_load.load_nodes("pack-1", f, builder, {})
        got = pack_load._dup_type_node_rows(graph, "pack-1")
        assert got == {"n1": {"Document"}}


class TestTypeReclassification:
    """A node type change uses the global-id CAS update path."""

    def test_reclassification_replaces_the_single_global_row(self, live, tmp_path, pack_sql):
        builder, graph, docs = live
        old_file = _write_jsonl(
            tmp_path / "old.jsonl",
            [_node(id="n1", node_type="Document", space="resource")],
        )
        pack_load.load_nodes("pack-1", old_file, builder, {})
        state = pack_load.live_pack_state("pack-1", graph, docs, _NoVec())

        new_file = _write_jsonl(
            tmp_path / "new.jsonl",
            [_node(id="n1", node_type="File", space="resource")],
        )
        result = pack_load.load_nodes_incremental(
            "pack-1", new_file, builder, {}, state["nodes"], graph, docs,
            state["doc_node_spaces"], sql=pack_sql)

        assert result[:5] == (0, 1, 0, 0, 0)
        assert graph.get_node("Document", "n1") is None
        assert graph.get_node("File", "n1") is not None
