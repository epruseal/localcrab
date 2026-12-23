"""``opencrab.pack.gates.dangling`` 계약.

이 게이트는 **정본 키를 고정하는 것**이 존재 이유다. 이전에 dangling 점검을
`source`/`target` 같은 추측 키로 인라인 수행해 전 엣지가 오탐으로 잡힌 적이 있다.
그래서 키 자체를 계약으로 건다.

판정 두 축(dangling · evidence 대사)이 **둘 다 결과에 반영**되는지도 건다 — 하나만
보고 다른 하나를 출력만 하면 게이트가 초록인데 결함이 남는다.
"""
from __future__ import annotations

import json

import pytest

from opencrab.pack.gates.chunk_bindings import chunk_binding_violations
from opencrab.pack.gates.dangling import EDGE_SRC, EDGE_TGT, NODE_ID, check_pack


def _pack(tmp_path, nodes, edges, chunks=()):
    d = tmp_path / "p"
    d.mkdir(parents=True, exist_ok=True)
    for name, rows in (("nodes", nodes), ("edges", edges), ("chunks", chunks)):
        if rows is None:
            continue
        (d / f"{name}.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return d


def _n(i, space="concept"):
    return {"id": i, "label": i, "node_type": "Concept", "space": space}


def _e(src, tgt):
    return {"id": f"{src}->{tgt}", "source_id": src, "target_id": tgt, "label": "cites"}


class TestCanonicalKeys:
    """정본 키가 이 모듈의 존재 이유다 — 값 자체를 고정한다."""

    def test_keys_are_the_exchange_format_names(self):
        assert (EDGE_SRC, EDGE_TGT, NODE_ID) == ("source_id", "target_id", "id")

    def test_guessed_keys_are_not_used(self, tmp_path):
        """`source`/`target` 로 쓴 엣지는 **키가 없어서** 터져야 한다 — 조용히 통과하면
        추측 키를 관용하는 것이고, 그것이 전 엣지 오탐 사고의 형태였다."""
        d = _pack(tmp_path, [_n("a"), _n("b")],
                  [{"id": "e", "source": "a", "target": "b", "label": "cites"}])
        with pytest.raises(KeyError):
            check_pack(d)


class TestBothAxesReachTheVerdict:
    def test_clean_pack_passes(self, tmp_path):
        d = _pack(tmp_path, [_n("a"), _n("b")], [_e("a", "b")])
        r = check_pack(d)
        assert r["ok"] is True and r["reasons"] == []
        assert (r["nodes"], r["edges"], r["dangling"]) == (2, 1, 0)

    def test_dangling_edge_fails(self, tmp_path):
        d = _pack(tmp_path, [_n("a")], [_e("a", "없는놈")])
        r = check_pack(d)
        assert r["ok"] is False and r["dangling"] == 1
        assert "dangling>0" in r["reasons"]

    def test_evidence_chunk_mismatch_fails_even_with_zero_dangling(self, tmp_path):
        """**두 축이 독립**이어야 한다. dangling 만 보면 이 팩이 통과한다."""
        d = _pack(tmp_path, [_n("a", space="evidence"), _n("b", space="evidence")],
                  [_e("a", "b")], chunks=[{"id": "c1"}])
        r = check_pack(d)
        assert r["dangling"] == 0
        assert r["ok"] is False, "evidence 2 vs chunks 1 인데 통과했다"
        assert any("evidence" in x for x in r["reasons"])

    def test_ev_lt_ok_relaxes_only_one_direction(self, tmp_path):
        """완화는 `evidence < chunks` 쪽만이다 — 초과는 그래도 위반이다.

        양방향으로 풀면 선언 하나로 이 축이 통째로 사라진다.
        """
        under = _pack(tmp_path, [_n("a", space="evidence")], [_e("a", "a")],
                      chunks=[{"id": "c1"}, {"id": "c2"}])
        assert check_pack(under, ev_lt_ok=True)["ok"] is True
        assert check_pack(under, ev_lt_ok=False)["ok"] is False

        over = _pack(tmp_path / "o", [_n("a", space="evidence"), _n("b", space="evidence")],
                     [_e("a", "b")], chunks=[{"id": "c1"}])
        assert check_pack(over, ev_lt_ok=True)["ok"] is False, (
            "완화가 초과까지 풀어 버렸다 — 한쪽 방향만이어야 한다")


class TestMissingFiles:
    def test_absent_nodes_or_edges_is_not_a_verdict(self, tmp_path):
        d = tmp_path / "empty"
        d.mkdir()
        assert check_pack(d) is None, "검사 불가와 PASS 를 구분해야 한다"

    def test_absent_chunks_counts_as_zero(self, tmp_path):
        d = _pack(tmp_path, [_n("a")], [_e("a", "a")], chunks=None)
        r = check_pack(d)
        assert r is not None and r["chunks"] == 0


# ══════════════════════════════════════════════════════════════════════════
# 반환 계약 + 판정 경계 — score 의 `counts` 격자와 **같은 클래스**다.
#
# 돌연변이 스윕 실측(2026-08-10): 이 모듈 총 55 중 생존 5. 전부 여기서 닫는 축이다 —
# `ev_lt_ok` 기본값, 파일 존재 판정의 `and`, 반환 키 이름, 사유 문자열의 비교기호.
# score 하나만 닫고 형제 게이트를 안 본 것이 클래스 미폐쇄였다.
# ══════════════════════════════════════════════════════════════════════════


class TestReturnContract:
    KEYS = {"ok", "nodes", "edges", "dangling", "evidence", "chunks", "reasons"}

    def test_top_level_keys_are_exactly_these_seven(self, tmp_path):
        r = check_pack(_pack(tmp_path, [_n("a"), _n("b")], [_e("a", "b")]))
        assert set(r.keys()) == self.KEYS

    def test_counts_are_reported_not_just_the_verdict(self, tmp_path):
        """수치가 판정과 같이 나와야 운영자가 어디를 고칠지 안다."""
        nodes = [_n("a"), _n("b"), _n("e1", space="evidence")]
        chunks = [{"id": "e1", "document_id": "a", "text": "x"}]
        r = check_pack(_pack(tmp_path, nodes, [_e("a", "b")], chunks))
        assert (r["nodes"], r["edges"], r["evidence"], r["chunks"]) == (3, 1, 1, 1)


class TestEvidenceChunkPolarity:
    """`ev_lt_ok` 는 **기본이 엄격(==)** 이다.

    기본값이 느슨(`<=`)해지면 evidence 가 청크보다 적은 팩이 조용히 통과한다 —
    호출자가 완화를 **명시적으로** 선언하게 하려고 둔 인자인데 그 의미가 뒤집힌다.
    """

    def _pack23(self, tmp_path):
        nodes = [_n("a"), _n("b")] + [_n(f"e{i}", space="evidence") for i in range(2)]
        chunks = [{"id": f"e{i}", "document_id": "a", "text": "x"} for i in range(3)]
        return _pack(tmp_path, nodes, [_e("a", "b")], chunks)

    def test_default_is_strict_equality(self, tmp_path):
        r = check_pack(self._pack23(tmp_path))
        assert (r["evidence"], r["chunks"]) == (2, 3), "전제: evidence < chunks"
        assert r["ok"] is False, "기본값이 느슨해졌다 — evidence!=chunks 를 통과시켰다"
        assert "evidence==chunks 위반" in r["reasons"], f"사유 문구가 다르다: {r['reasons']}"

    def test_opt_in_relaxation_accepts_fewer_evidence(self, tmp_path):
        r = check_pack(self._pack23(tmp_path), ev_lt_ok=True)
        assert r["ok"] is True, "명시적 완화가 안 먹었다"
        assert r["reasons"] == []

    def test_relaxed_mode_still_rejects_more_evidence_than_chunks(self, tmp_path):
        """완화는 **한 방향**이다. evidence 가 청크보다 많으면 완화 모드에서도 위반이다."""
        nodes = [_n("a"), _n("b")] + [_n(f"e{i}", space="evidence") for i in range(3)]
        chunks = [{"id": "e0", "document_id": "a", "text": "x"}]
        r = check_pack(_pack(tmp_path, nodes, [_e("a", "b")], chunks), ev_lt_ok=True)
        assert (r["evidence"], r["chunks"]) == (3, 1)
        assert r["ok"] is False
        assert "evidence<=chunks 위반" in r["reasons"], f"사유 문구가 다르다: {r['reasons']}"


class TestMissingFileIsNotAVerdict:
    """노드·엣지 **둘 다** 있어야 검사할 수 있다. 하나라도 없으면 `None`(검사 불가)이다.

    `and` 가 `or` 로 바뀌면 한쪽만 있어도 검사를 진행해 **없는 파일을 0건으로** 읽는다 —
    "엣지 0건이라 dangling 0" 이 되어 초록이 난다. 검사 불가와 통과는 다른 신호다.
    """

    @pytest.mark.parametrize("present", ["nodes", "edges"], ids=["only-nodes", "only-edges"])
    def test_one_sided_pack_is_uncheckable(self, tmp_path, present):
        d = tmp_path / present
        d.mkdir(parents=True)
        rows = [_n("a")] if present == "nodes" else [_e("a", "b")]
        (d / f"{present}.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        assert check_pack(d) is None, f"{present} 만 있는데 판정을 냈다 — 검사 불가여야 한다"


class TestRuleNodeChunks716:
    @staticmethod
    def rows(space="claim"):
        nodes = [_n("r", "resource"), _n("rule", space), _n("proof", "evidence")]
        chunks = [
            {"id": "rule", "document_id": "r", "text": "rule body",
             "metadata": {"space": space, "evidence_index": 1}},
            {"id": "proof", "document_id": "r", "text": "proof body",
             "metadata": {"evidence_index": 2}},
        ]
        return nodes, chunks

    @pytest.mark.parametrize("space", ["claim", "policy"])
    def test_rule_body_is_bound_to_its_node(self, tmp_path, space):
        nodes, chunks = self.rows(space)
        result = check_pack(_pack(tmp_path, nodes, [], chunks))
        assert result["ok"] is True

    @pytest.mark.parametrize("fault", [
        "orphan", "duplicate", "missing-proof", "concept", "space", "missing-space",
        "null-meta", "string-meta", "redirect", "list-redirect", "type-override",
    ])
    def test_bad_binding_is_rejected(self, tmp_path, fault):
        nodes, chunks = self.rows()
        if fault == "orphan":
            chunks[0]["id"] = "ghost"
        elif fault == "duplicate":
            chunks.append(dict(chunks[0], metadata={"space": "claim", "evidence_index": 3}))
        elif fault == "missing-proof":
            chunks.pop()
        elif fault == "concept":
            nodes[1]["space"] = chunks[0]["metadata"]["space"] = "concept"
        elif fault == "space":
            chunks[0]["metadata"]["space"] = "policy"
        elif fault == "missing-space":
            chunks[0]["metadata"].pop("space")
        elif fault == "null-meta":
            chunks[0]["metadata"] = None
        elif fault == "string-meta":
            chunks[0]["metadata"] = "claim"
        elif fault == "redirect":
            chunks[0]["metadata"]["node_id"] = "ghost"
        elif fault == "list-redirect":
            chunks[0]["metadata"]["node_id"] = []
        elif fault == "type-override":
            nodes[1]["node_type"] = "AdminRule"
        result = check_pack(_pack(tmp_path, nodes, [], chunks))
        assert result["ok"] is False

    @pytest.mark.parametrize("node_id", [None, "", False, 0, "rule"])
    def test_matching_or_falsy_display_id_keeps_rule_anchor(self, tmp_path, node_id):
        nodes, chunks = self.rows()
        chunks[0]["metadata"]["node_id"] = node_id
        result = check_pack(_pack(tmp_path, nodes, [], chunks))
        assert result["ok"] is True

    @pytest.mark.parametrize("detail_pair", [(True, 1), (1, 1.0),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1})])
    def test_same_python_value_does_not_hide_conflicting_nodes(self, tmp_path, detail_pair):
        import copy
        nodes, chunks = self.rows()
        nodes[1]["properties"] = {"detail": detail_pair[0]}
        duplicate = copy.deepcopy(nodes[1])
        duplicate["properties"]["detail"] = detail_pair[1]
        assert duplicate == nodes[1]
        nodes.append(duplicate)
        result = check_pack(_pack(tmp_path, nodes, [], chunks))
        assert result["ok"] is False

    def test_identical_node_repeat_is_allowed(self, tmp_path):
        nodes, chunks = self.rows()
        nodes.append(dict(nodes[1]))
        result = check_pack(_pack(tmp_path, nodes, [], chunks))
        assert result["ok"] is True

    @pytest.mark.parametrize("ident", [7, ""])
    def test_rule_id_must_be_a_nonempty_string(self, tmp_path, ident):
        nodes, chunks = self.rows()
        nodes[1]["id"] = chunks[0]["id"] = ident
        result = check_pack(_pack(tmp_path, nodes, [], chunks))
        assert result["ok"] is False

    @pytest.mark.parametrize("reverse", [False, True])
    def test_conflicting_node_spaces_are_not_last_row_wins(self, tmp_path, reverse):
        nodes, chunks = self.rows()
        conflicting = _n("rule", "resource")
        nodes.insert(0, conflicting) if reverse else nodes.append(conflicting)
        result = check_pack(_pack(tmp_path, nodes, [], chunks))
        assert result["ok"] is False


def _chunk(ident, index, space=None, **meta):
    metadata = {"evidence_index": index, **meta}
    if space is not None:
        metadata["space"] = space
    return {"id": ident, "document_id": "r", "text": f"{ident} body", "metadata": metadata}


# (이름, 순서가 바뀌는 두 노드 행, 나머지 노드 행, 청크). 같은 id의 두 행은 행 순서와
# 관계없이 같은 판정을 받아야 한다(구현 후 검증의 반례).
ORDER_CASES = [
    ("shadowed-evidence", [_n("proof", "evidence"), _n("proof", "concept")], [], []),
    ("rule-also-evidence", [_n("rule", "claim"), _n("rule", "evidence")],
     [_n("proof", "evidence")], [_chunk("rule", 1, "claim"), _chunk("proof", 2)]),
    ("bound-evidence-also-concept", [_n("proof", "evidence"), _n("proof", "concept")], [],
     [_chunk("proof", 1)]),
    ("rule-evidence-redirect", [_n("rule", "claim"), _n("rule", "evidence")], [],
     [_chunk("rule", 1, "concept", node_id="ghost")]),
]


def _reference_case(fault):
    """Return a valid claim pack, then break one id or reference by fault name."""
    nodes = [_n("r", "resource"), _n("rule", "claim")]
    edges = [_e("rule", "r")]
    chunks = [_chunk("rule", 1, "claim")]
    if fault == "edge-list-ref":
        nodes.append({**_n("x", "evidence"), "id": []})
        edges[0]["source_id"] = []
    elif fault == "edge-missing-ref":
        edges[0].pop("source_id")
    elif fault == "edge-missing-id-dangling":
        edges.append({"source_id": "rule", "target_id": "ghost", "label": "cites"})
    elif fault == "edge-row-null":
        edges.append(None)
    elif fault == "document-id-list":
        edges.clear()
        nodes[0]["id"] = []
        chunks[0]["document_id"] = []
    elif fault == "document-id-bool-matches-int":
        edges.clear()
        nodes[0]["id"] = 1
        chunks[0]["document_id"] = True
    elif fault == "chunk-row-null":
        chunks.append(None)
    elif fault == "evidence-index-mixed":
        nodes.append(_n("proof", "evidence"))
        chunks.append(_chunk("proof", "2"))
    elif fault == "source-list":
        chunks[0]["source"] = ["x"]
    elif fault == "unbound-node-list-id":
        nodes.append({**_n("x"), "id": []})
    elif fault in ("evidence-null-type", "evidence-int-type"):
        nodes.append({**_n("proof", "evidence"), "node_type": None if "null" in fault else 1})
        chunks.append(_chunk("proof", 2))
    elif fault == "claim-null-type-no-chunk":
        nodes.append({**_n("rule2", "claim"), "node_type": None})
    elif fault == "concept-list-type":
        nodes.append({**_n("c"), "node_type": []})
    elif fault == "unlinked-claim-without-label":
        nodes[1].pop("label")
        nodes.append({**_n("x", "evidence"), "id": 1})
        edges[:] = [_e("rule", 1)]
    elif fault == "document-id-list-only":
        chunks[0]["document_id"] = []
    elif fault == "document-id-bool-only":
        chunks[0]["document_id"] = True
    return nodes, edges, chunks


# 이름과 위반 여부. source는 참조 값이 아니라 출처 표기이므로 목록이면 없는 값으로 본다.
# node_type은 적재기처럼 null과 정수를 공간 기본 타입으로 받고, 해시할 수 없는 값만 위반이다.
REFERENCE_FAULTS = [
    ("none", False), ("edge-list-ref", True),
    ("edge-missing-id-dangling", True), ("edge-row-null", True), ("document-id-list", True),
    ("document-id-bool-matches-int", True), ("chunk-row-null", True),
    ("evidence-index-mixed", True), ("source-list", False), ("unbound-node-list-id", True),
    ("evidence-null-type", False), ("evidence-int-type", False),
    ("claim-null-type-no-chunk", False), ("concept-list-type", True),
    ("unlinked-claim-without-label", True), ("document-id-list-only", True),
    ("document-id-bool-only", True),
]


class TestBindingCounterexamples716:
    """기본 경로는 종전 개수 판정이 잡던 경우를 모두 잡고 행 순서와 무관하다."""

    def test_evidence_without_chunk_still_fails(self, tmp_path):
        nodes = [_n("r", "resource"), _n("axis", "evidence"), _n("proof", "evidence")]
        result = check_pack(_pack(tmp_path, nodes, [], [_chunk("proof", 1)]))
        assert result["ok"] is False
        assert any(reason.startswith("evidence chunk 미존재") for reason in result["reasons"])

    def test_duplicate_chunk_and_missing_evidence_are_both_reported(self, tmp_path):
        nodes = [_n("r", "resource"), _n("a", "evidence"), _n("b", "evidence")]
        result = check_pack(_pack(tmp_path, nodes, [], [_chunk("a", 1), _chunk("a", 2)]))
        assert result["ok"] is False
        assert any(reason.startswith("chunk id 중복") for reason in result["reasons"])
        assert any(reason.startswith("evidence chunk 미존재") for reason in result["reasons"])

    @pytest.mark.parametrize("variant", ["identical", "different-properties"])
    def test_repeated_evidence_rows_fail_like_the_count_check(self, tmp_path, variant):
        second = _n("proof", "evidence")
        if variant == "different-properties":
            second["properties"] = {"note": "other"}
        nodes = [_n("r", "resource"), _n("proof", "evidence"), second]
        d = _pack(tmp_path, nodes, [], [_chunk("proof", 1)])
        assert check_pack(d)["ok"] is False
        assert check_pack(d, ev_lt_ok=True)["ok"] is False

    @pytest.mark.parametrize("name", [case[0] for case in ORDER_CASES])
    def test_row_order_does_not_change_verdict(self, tmp_path, name):
        _, pair, rest, chunks = next(case for case in ORDER_CASES if case[0] == name)
        results = []
        for index, rows in enumerate([pair, pair[::-1]]):
            nodes = [_n("r", "resource"), *rows, *rest]
            results.append(check_pack(_pack(tmp_path / str(index), nodes, [], chunks)))
        assert [r["ok"] for r in results] == [False, False]
        assert sorted(results[0]["reasons"]) == sorted(results[1]["reasons"])

    def test_chunk_side_list_matches_score_contract(self):
        nodes = [_n("r", "resource"), _n("axis", "evidence"), _n("proof", "evidence")]
        assert chunk_binding_violations(nodes, [_chunk("proof", 1)]) == []

    @pytest.mark.parametrize("fault", ["bool-matches-int", "list-id", "missing-id", "list-node-type"])
    def test_bad_identity_is_a_violation_not_an_exception(self, tmp_path, fault):
        nodes = [_n("r", "resource"), _n("rule", "claim"), _n("proof", "evidence")]
        chunks = [_chunk("rule", 1, "claim"), _chunk("proof", 2)]
        if fault == "bool-matches-int":
            nodes[2]["id"] = 1
            chunks[1]["id"] = True
        elif fault == "list-id":
            chunks[1]["id"] = []
        elif fault == "missing-id":
            chunks[1].pop("id")
        elif fault == "list-node-type":
            nodes[1]["node_type"] = []
        result = check_pack(_pack(tmp_path, nodes, [], chunks))
        assert result["ok"] is False

    @pytest.mark.parametrize("fault", ["list-node-id", "missing-node-id"])
    def test_unusable_node_id_is_a_violation_not_an_exception(self, tmp_path, fault):
        nodes = [_n("r", "resource"), _n("rule", "claim"), _n("proof", "evidence")]
        chunks = [_chunk("rule", 1, "claim"), _chunk("proof", 2)]
        if fault == "list-node-id":
            nodes[2]["id"] = []
        else:
            nodes[2].pop("id")
        d = _pack(tmp_path, nodes, [], chunks)
        assert check_pack(d)["ok"] is False
        assert check_pack(d, ev_lt_ok=True)["ok"] is False

    @pytest.mark.parametrize("with_chunk", [True, False])
    def test_bad_evidence_node_type_is_a_violation(self, tmp_path, with_chunk):
        nodes = [_n("r", "resource"), _n("proof", "evidence")]
        nodes[1]["node_type"] = []
        chunks = [_chunk("proof", 1)] if with_chunk else []
        result = check_pack(_pack(tmp_path, nodes, [], chunks))
        assert result["ok"] is False
        assert any("타입 오류" in reason for reason in result["reasons"])

    @pytest.mark.parametrize(("fault", "violates"), REFERENCE_FAULTS)
    def test_bad_reference_is_a_violation_not_an_exception(self, tmp_path, fault, violates):
        d = _pack(tmp_path, *_reference_case(fault))
        # document_id는 score만 검사하므로 그것만 틀린 팩은 dangling 두 모드에서 통과한다.
        score_only = fault in ("document-id-list-only", "document-id-bool-only")
        checked = not fault.startswith("document-id-") or fault == "document-id-bool-matches-int"
        checked = checked and fault not in ("evidence-index-mixed", "source-list")
        for ev_lt_ok in (False, True):
            result = check_pack(d, ev_lt_ok=ev_lt_ok)
            both_modes = fault.startswith("edge") or fault in (
                "none", "unbound-node-list-id", "unlinked-claim-without-label")
            if score_only:
                assert result["ok"] is True, (fault, ev_lt_ok, result["reasons"])
            if checked and (ev_lt_ok is False or both_modes):
                assert result["ok"] is not violates, (fault, ev_lt_ok, result["reasons"])

    def test_missing_edge_key_keeps_the_guessed_key_error(self, tmp_path):
        """엣지 참조 키가 없으면 종전처럼 KeyError다. 추측 키를 조용히 받지 않는 기존 계약이다."""
        d = _pack(tmp_path, *_reference_case("edge-missing-ref"))
        with pytest.raises(KeyError):
            check_pack(d)

    def test_unrelated_violation_does_not_add_the_count_reason(self, tmp_path):
        """결속 위반이 없으면 다른 위반이 있어도 evidence==chunks 사유를 붙이지 않는다."""
        result = check_pack(_pack(tmp_path, *_reference_case("concept-list-type")))
        assert result["ok"] is False
        assert "evidence==chunks 위반" not in result["reasons"]

    @pytest.mark.parametrize("with_chunk", [False, True])
    def test_counts_use_input_rows(self, tmp_path, with_chunk):
        """잘못된 id의 행도 evidence 수와 nodes 수에 든다. 개수 판정은 입력 행 수로 한다."""
        nodes = [{"id": 1, "label": "x", "node_type": "Concept", "space": "evidence"}]
        chunks = [{"id": "ghost"}] if with_chunk else []
        pack = _pack(tmp_path, nodes, [], chunks)
        relaxed, default = check_pack(pack, ev_lt_ok=True), check_pack(pack)
        for result in (relaxed, default):
            assert result["ok"] is False
            assert (result["nodes"], result["evidence"], result["chunks"]) == (1, 1, len(chunks))
        assert ("evidence<=chunks 위반" in relaxed["reasons"]) is (not with_chunk)
        if with_chunk:
            assert "evidence==chunks 위반" not in default["reasons"]


    @pytest.mark.parametrize("conflict", [True, False])
    def test_claim_rows_without_chunk_conflict_only_when_different(self, tmp_path, conflict):
        """청크 없는 claim의 같은 id 행은 내용이 다를 때만 node id 충돌이다."""
        second = {**_n("q", "claim"), "label": "other"} if conflict else _n("q", "claim")
        result = check_pack(_pack(tmp_path, [_n("q", "claim"), second], []))
        assert result["reasons"] == (["node id 충돌 q"] if conflict else [])

    def test_duplicate_node_rows_count_once(self, tmp_path):
        result = check_pack(_pack(tmp_path, [_n("a"), _n("a"), _n("b")], []))
        assert (result["ok"], result["nodes"]) == (True, 2)

    def test_duplicate_hashable_non_string_ids_count_once(self, tmp_path):
        """해시할 수 있는 비문자열 id도 base처럼 중복 없이 센다. 두 행 모두 위반이다."""
        result = check_pack(_pack(tmp_path, [{**_n("a"), "id": 7}, {**_n("b"), "id": 7}], []))
        assert (result["ok"], result["nodes"]) == (False, 1)

    def test_evidence_row_conflict_without_chunk_reports_both_reasons(self, tmp_path):
        """청크 없는 evidence가 다른 공간 행과 충돌하면 결손과 충돌을 모두 보고한다."""
        result = check_pack(_pack(tmp_path, [_n("proof", "evidence"), _n("proof", "concept")], []))
        assert result["reasons"] == [
            "evidence==chunks 위반", "evidence chunk 미존재 proof", "node id 충돌 proof"]


_MISSING = object()
_BAD_SPACES = [_MISSING, None, [], ["claim"], {"a": 1}, 7, True, ""]


class TestBadSpaceIsAViolation736:
    @pytest.mark.parametrize("ev_lt_ok", [False, True])
    @pytest.mark.parametrize("space", _BAD_SPACES, ids=["missing", *map(repr, _BAD_SPACES[1:])])
    def test_a_bad_space_is_a_violation(self, tmp_path, space, ev_lt_ok):
        nodes, edges, chunks = _reference_case("none")
        good = check_pack(_pack(tmp_path / "good", nodes, edges, chunks), ev_lt_ok=ev_lt_ok)
        bad_row = {**_n("odd"), "space": space}
        if space is _MISSING:
            bad_row.pop("space")
        bad = check_pack(_pack(tmp_path / "bad", [*nodes, bad_row], edges, chunks), ev_lt_ok=ev_lt_ok)
        assert good["ok"] is True, good["reasons"]
        assert bad == good | {"ok": False, "nodes": good["nodes"] + 1,
                              "reasons": ["node space 문자열 아님 또는 누락 odd"]}


def test_a_bad_type_counts_with_a_bad_id_too(tmp_path):
    """#735: id까지 망가진 행의 타입 오류가 사라지지 않는다."""
    nodes, edges, chunks = _reference_case("none")
    odd = {**_n("odd"), "id": None, "node_type": []}
    result = check_pack(_pack(tmp_path, [*nodes, odd], edges, chunks))
    assert result["reasons"] == ["node id 문자열 아님 또는 누락 None", "node 타입 오류 None"]
