from __future__ import annotations

import json
import random
import re
import sys
from pathlib import Path

import pytest

from opencrab.ontology import pack_registry
from opencrab.ontology.pack_registry import (
    _STOPWORDS,
    PackInfo,
    build_candidate_registry,
    get_pack,
    load_candidates,
    load_pack_registry,
    score_pack,
    score_packs,
)


def _write_manifest(root: Path, pack_id: str, manifest: dict) -> Path:
    stage = root / "packs" / pack_id / "stage"
    stage.mkdir(parents=True, exist_ok=True)
    path = stage / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def test_t1_load_pack_registry_two_manifests(tmp_path: Path) -> None:
    _write_manifest(tmp_path, "nemo-personas-v2", {
        "pack_id": "nemo-personas-v2",
        "title": "NVIDIA Demo Personas Atlantis",
        "version": "2.1.0",
        "description": "가상 페르소나 3축 온톨로지",
        "source": {"label": "example/Demo-Personas-Atlantis", "url": "https://example"},
        "counts": {"nodes": 120, "edges": 340},
    })
    _write_manifest(tmp_path, "unrelated-corpus", {
        "pack_id": "unrelated-corpus",
        "title": "Old construction reports",
        "version": "0.1.0",
        "description": "건설 보고서 모음",
        "counts": {"nodes": 10},
    })

    registry = load_pack_registry(tmp_path)
    pack_ids = {p.pack_id for p in registry}
    assert pack_ids == {"nemo-personas-v2", "unrelated-corpus"}

    nemo = get_pack(tmp_path, "nemo-personas-v2")
    assert nemo is not None
    assert nemo.title.startswith("NVIDIA")
    assert nemo.counts["nodes"] == 120


def test_t1_load_pack_registry_empty(tmp_path: Path) -> None:
    assert load_pack_registry(tmp_path) == []


def test_t1_load_pack_registry_skips_missing_fields(tmp_path: Path) -> None:
    _write_manifest(tmp_path, "lean-pack", {"pack_id": "lean-pack"})
    registry = load_pack_registry(tmp_path)
    assert len(registry) == 1
    pack = registry[0]
    assert pack.title == ""
    assert pack.counts == {}
    assert pack.keywords == []


def test_t1_manifest_that_is_not_an_object_does_not_hide_the_others(tmp_path: Path) -> None:
    _write_manifest(tmp_path, "a-list", ["not", "an", "object"])
    _write_manifest(tmp_path, "good", {"pack_id": "good", "keywords": ["harbor"]})
    assert [(p.pack_id, p.keywords) for p in load_pack_registry(tmp_path)] == [("good", ["harbor"])]


def test_t2_the_manifest_words_find_a_pack(tmp_path: Path) -> None:
    """영어 제목의 팩을 한국어 낱말로 찾게 하는 것은 manifest의 keywords와 tags다(#997)."""
    _write_manifest(tmp_path, "harbor-pilot-log", {
        "pack_id": "harbor-pilot-log",
        "title": "Harbor pilot log",
        "keywords": ["도선사", "항만"],
        "tags": ["도선사"],
    })
    _write_manifest(tmp_path, "ko-construction-spec", {
        "pack_id": "ko-construction-spec",
        "title": "한국 건설 시방 표준",
        "description": "방수/방염 시공 표준 문서 모음",
    })
    registry = load_pack_registry(tmp_path)
    candidates = score_packs("도선사 항만 직업 다양성", registry)
    pack, score, matched = candidates[0]
    assert pack.pack_id == "harbor-pilot-log"
    assert score == 14.0
    assert matched == ["도선사", "항만"]


# ---------------------------------------------------------------------------
# #400: score_pack의 whole-토큰 게이트. 질의는 whole 토큰(공백/구두점 경계)
# 으로만 판정한다. 팩 쪽 게이트 집합은 기존 _tokens()(fragment 포함)와
# 신규 _whole_tokens()(길이 무관)의 합집합이다.
#
# #406: 겹침 가점(title/description/keywords/tags) 네 곳은 길이 2 이상
# query whole-token alias만 쓴다. query n-gram 조각과 한 글자 token은 약한
# 가점을 열지 않는다. gate와 정확 identity bonus는 별도 정책이라 단일 글자도
# 그대로 쓴다. #400 직후에는 이 네 곳이 fragment 포함 _tokens()를 써서
# 게이트가 막는 종류의 질의 조각 오탐을 순위/선택 단계에서 되살렸다(반례:
# test_t406_query_fragment_must_not_win_overlap_bonus 아래).
# ---------------------------------------------------------------------------


def test_t400_single_char_literal_match_no_regression() -> None:
    """title="혈" + 질의 "혈" -- 라운드5 필수조건2. 팩 쪽 게이트가
    길이 2 미만을 버리는 기존 _tokens()만 썼다면 이 리터럴 매치가 막힌다."""
    pack = PackInfo(pack_id="p3", title="혈")
    assert score_pack("혈", pack) == (50.0, ["title"])


def test_t400_particle_only_gate_overlap_is_rejected() -> None:
    """라운드5 차단 지적(codex FAIL) 그대로: 게이트 교집합이 조사 "는"
    하나뿐이면 무관 팩을 fragment 점수로 선택해선 안 된다. _STOPWORDS에
    "는"류 단음절 조사가 빠지면 이 assertion이 RED로 되돌아간다."""
    pack = PackInfo(
        pack_id="fixture", title="자리 는", description="자리", keywords=["자리"],
    )
    assert score_pack("혈자리 는", pack) == (0.0, [])
    assert score_packs("혈자리 는", [pack]) == []


def test_t400_script_boundary_fragment_is_not_a_whole_token() -> None:
    """라운드4 반례a의 실제 검출 케이스(설계 §7 테스트2c). ASCII/숫자와
    한글이 구분자 없이 붙은 질의("x자리"/"혈1자리")는 하나의 whole
    토큰이라 "자리" 단독 팩과 겹치면 안 된다. _WORD_RE/_HANGUL_RE를 따로
    findall하던 구현으로 되돌리면 "x"+"자리"로 잘못 쪼개져 63.0으로 뚫린다."""
    pack = PackInfo(pack_id="p2", title="자리", description="자리", keywords=["자리"])
    assert score_pack("x자리", pack) == (0.0, [])
    assert score_pack("혈1자리", pack) == (0.0, [])


def test_t400_fragment_only_overlap_without_space_is_rejected() -> None:
    """설계 §7 테스트2/4(거부 절반). "혈자리"(공백 없음)는 하나의 whole
    토큰이므로 "자리"만 가진 팩과 fragment로만 겹쳐도 게이트가 안 열린다."""
    pack = PackInfo(pack_id="p2", title="자리", description="자리", keywords=["자리"])
    assert score_pack("혈자리", pack) == (0.0, [])


def test_t400_whole_word_query_matches_exact_field_value() -> None:
    """설계 §7 테스트4(선택 절반, v3의 오분류를 v4에서 정정). 질의 "자리"는
    팩이 실제로 가진 낱말이므로 정상 선택 대상이고 회귀시켜선 안 된다."""
    pack = PackInfo(pack_id="p2", title="자리", description="자리", keywords=["자리"])
    assert score_pack("자리", pack) == (63.0, ["title", "자리"])


def test_t400_space_separated_query_opens_gate_via_pack_side_fragment() -> None:
    """설계 §7 테스트2b(정정). "자리"가 "별자리" 안에만 내장된 무관 팩에
    질의 "혈 자리"(공백 있음)는 게이트가 열린다(의도된 비대칭, 라운드4 반례c)."""
    pack = PackInfo(
        pack_id="stargazing", title="별자리 관측", description="밤하늘 별자리 사진",
        keywords=["별자리"],
    )
    assert score_pack("혈 자리", pack) == (8.0, ["자리"])
    assert score_packs("혈 자리", [pack]) == [(pack, 8.0, ["자리"])]
    # 공백 없는 질의는 하나의 whole 토큰이라 이 fragment 겹침 경로 자체가 안 열린다.
    assert score_pack("혈자리", pack) == (0.0, [])


def test_t400_compound_word_pack_title_matches_spaced_query_unchanged() -> None:
    """설계 §7 테스트3. 붙여쓴 title과 필드에 나뉜 값 둘 다 기존 점수
    그대로 통과해야 한다(무회귀)."""
    concatenated = PackInfo(pack_id="p5", title="직업분포")
    assert score_pack("직업 분포", concatenated) == (10.0, ["분포", "직업"])

    split_fields = PackInfo(
        pack_id="p6", title="직업 안내", description="분포 자료", keywords=["직업"],
    )
    assert score_pack("직업 분포", split_fields) == (13.0, ["직업", "분포"])


def test_t400_hyphenated_pack_id_bonus_via_whole_token_subset() -> None:
    """설계 §7 테스트13. pack_id의 whole 토큰이 질의의 whole 토큰 부분집합이면
    구분자(하이픈 vs 공백)가 달라도 +100 보너스가 붙는다(개선, 기존은 원문
    그대로 일치해야 붙었음). 부분 단어만 쓴 질의는 보너스가 안 붙는다."""
    pack = PackInfo(pack_id="harbor-logistics", title="Harbor Logistics Atlas")
    score, matched = score_pack("harbor logistics", pack)
    assert score == 110.0
    assert "pack_id:harbor-logistics" in matched

    score2, matched2 = score_pack("harbor", pack)
    assert score2 == 5.0
    assert not any(m.startswith("pack_id:") for m in matched2)


def test_t400_title_bonus_is_order_sensitive() -> None:
    """대체 리뷰 차단 지적(PR #405) 반례. 제목 보너스가 문자열 포함 판정에서
    whole-token 부분집합 비교로 바뀌면서, 낱말 구성은 같고 순서만 다른
    제목이 정확히 일치하는 제목과 같은 +50 보너스를 받아 동점이 됐다.
    그러면 정확한 제목의 팩이 첫 자리를 잃을 수 있다.
    `_phrase_at_boundary`로 substring 판정을 복원해 순서를 구분한다."""
    exact = PackInfo(pack_id="p2", title="dog bites man")
    reordered = PackInfo(pack_id="p1", title="man bites dog")

    score_exact, matched_exact = score_pack("dog bites man", exact)
    score_reordered, matched_reordered = score_pack("dog bites man", reordered)

    assert "title" in matched_exact
    assert "title" not in matched_reordered
    assert score_exact == 65.0
    assert score_reordered == 15.0

    chosen = score_packs("dog bites man", [reordered, exact])[:1]
    assert [pack.pack_id for pack, _score, _matched in chosen] == ["p2"]


def test_t400_title_bonus_rejects_fragment_without_boundary() -> None:
    """`_phrase_at_boundary`가 지키는 원래 결함(#400)도 함께 고정한다. 짧은
    title이 질의의 더 긴 낱말 안에 경계 없이 박혀 있으면(질의 "혈자리" 안의
    title "자리") +50 제목 보너스는 열리면 안 된다. 게이트는 pack_id
    리터럴 일치로 열리고 +100이 붙는다.

    #406 재정정: 이 시험은 원래 "조각 겹침에서 나오는 +5 fragment 보너스는
    별개 메커니즘이라 그대로 남는다"(score 105.0, matched에 "자리" 포함)를
    고정했었다. 그 판단은 겹침 가점이 이미 게이트로 걸러진 후보의 순위만
    바꾼다는 전제 위에 있었는데, 반례("한의학 경락", 아래
    test_t406_query_fragment_must_not_win_overlap_bonus)가 그 전제를
    깬다 -- 조각 겹침 가점이 무관한 팩을 정답 위로 올린다. 그래서 #406이 질의 쪽 겹침 가점 판정을 whole-token
    기준으로 좁혔고, 이 시험의 +5 조각 가점은 사라진다."""
    pack = PackInfo(pack_id="혈자리", title="자리")
    score, matched = score_pack("혈자리", pack)
    assert "title" not in matched
    assert score == 100.0
    assert matched == ["pack_id:혈자리"]


def test_t406_query_fragment_must_not_win_overlap_bonus() -> None:
    """이슈 #406 반례 그대로. 질의 "한의학 경락"에서 whole 토큰은
    {"한의학", "경락"}뿐이다. 정답 팩(A)은 이 두 토큰과 직접 만나고,
    오답 팩(B)은 whole-token 접점이 "경락" 하나뿐이며 나머지 점수는
    질의를 조각낸 "의학"/"한의"가 B의 keywords/tags와 겹쳐서 나온다.
    조각 겹침이 살아 있으면 B(31.0)가 A(23.0)를 이긴다."""
    correct = PackInfo(
        pack_id="tcm-meridian",
        title="한의학 경락 사전",
        description="경락과 혈자리 안내",
    )
    wrong = PackInfo(
        pack_id="b",
        title="의학 정보 한의 자격",
        description="경락 마사지 업소 목록",
        keywords=["의학", "한의"],
        tags=["의학", "한의"],
    )
    score_correct, matched_correct = score_pack("한의학 경락", correct)
    score_wrong, matched_wrong = score_pack("한의학 경락", wrong)

    assert "의학" not in matched_wrong
    assert "한의" not in matched_wrong
    assert score_correct > score_wrong

    chosen = score_packs("한의학 경락", [wrong, correct])[:1]
    assert [pack.pack_id for pack, _score, _matched in chosen] == ["tcm-meridian"]


def test_t406_single_char_keyword_tag_overlap_cannot_create_selection() -> None:
    """한 글자 whole token은 gate를 열 수 있지만 overlap 가점으로 합산돼
    무관 팩을 선택하면 안 된다. 정답 팩은 "고혈압"의 title/description/
    keyword 가점으로 13점이다. 무관 팩은 "혈"/"맥"의 keyword/tag만
    가진다. q_long이 q_whole이면 무관 팩이 18점으로 top-1을 빼앗지만,
    길이 2 이상 q_whole만 쓰면 무관 팩은 0점이다."""
    correct = PackInfo(
        pack_id="hypertension-guide",
        title="고혈압 개요",
        description="고혈압 관리",
        keywords=["고혈압"],
    )
    wrong = PackInfo(
        pack_id="irrelevant",
        keywords=["혈", "맥"],
        tags=["혈", "맥"],
    )
    assert score_pack("고혈압 혈 맥", wrong) == (0.0, [])
    chosen = score_packs("고혈압 혈 맥", [correct, wrong])[:1]
    assert [pack.pack_id for pack, _score, _matched in chosen] == ["hypertension-guide"]


def test_t406_mixed_script_keyword_tag_overlap_is_preserved() -> None:
    """길이 2 이상 mixed-script whole token은 약한 overlap에 남는다.
    "k2관세"는 하나의 whole token이며 keyword +5와 tag +4를 얻는다."""
    pack = PackInfo(pack_id="x2", keywords=["k2관세"], tags=["k2관세"])
    assert score_pack("k2관세", pack) == (9.0, ["k2관세"])


def test_t406_single_char_identity_bonus_is_preserved() -> None:
    """한 글자 제외는 약한 overlap에만 적용한다. pack_id가 질의와 정확히
    같으면 gate와 identity bonus가 계속 열려야 한다."""
    pack = PackInfo(pack_id="x")
    assert score_pack("x", pack) == (100.0, ["pack_id:x"])


def test_t406_normal_whole_tokens_keep_overlap_bonus() -> None:
    """한글 두 낱말인 질의("가을밤하늘 별자리") 경로를 합성 팩으로
    고정한다. 두 낱말은 _tokens()와 _whole_tokens() 모두에 있으므로
    keyword/tag 가점 18점이 유지된다."""
    pack = PackInfo(
        pack_id="harbor-logistics",
        keywords=["가을밤하늘", "별자리"],
        tags=["가을밤하늘", "별자리"],
    )
    assert score_pack("가을밤하늘 별자리", pack) == (
        18.0,
        ["가을밤하늘", "별자리"],
    )


def test_t400_pack_id_bonus_is_order_sensitive() -> None:
    """대체 리뷰 차단 지적(PR #405, review-cli-d611860). pack_id 보너스가
    whole-token 부분집합 비교라 낱말 구성은 같고 순서만 다른 pack_id가
    정확한 pack_id와 동점(+100)이 됐다. 그러면 정확한 pack_id의 팩이
    첫 자리를 잃을 수 있다. title과 달리 pack_id는 구분자
    관용(하이픈 vs 공백, `test_t400_hyphenated_pack_id_bonus_via_whole_
    token_subset`)을 지켜야 하므로 `_phrase_at_boundary`가 아니라
    `_phrase_tokens_in_order`(순서 보존 연속 부분열 비교)로 고친다."""
    exact = PackInfo(pack_id="dog-bites-man")
    reordered = PackInfo(pack_id="man-bites-dog")

    score_exact, matched_exact = score_pack("dog-bites-man", exact)
    score_reordered, matched_reordered = score_pack("dog-bites-man", reordered)

    assert any(m.startswith("pack_id:") for m in matched_exact)
    assert not any(m.startswith("pack_id:") for m in matched_reordered)
    assert score_exact == 100.0
    assert score_reordered == 3.0  # id의 낱말 셋(#1153)

    chosen = score_packs("dog-bites-man", [reordered, exact])[:1]
    assert [pack.pack_id for pack, _score, _matched in chosen] == ["dog-bites-man"]


def test_t400_source_label_bonus_is_order_sensitive() -> None:
    """같은 반례를 source_label(+30 보너스)에도 적용한다. 대체 리뷰가 같은
    지적 항목 안에서 함께 지목했다(pack_registry.py의 source_label 보너스도
    pack_id와 동일한 `X_whole <= q_whole` 부분집합 패턴이었다)."""
    reordered = PackInfo(pack_id="p1", source_label="man bites dog")
    exact = PackInfo(pack_id="p2", source_label="dog bites man")

    score_reordered, matched_reordered = score_pack("dog bites man", reordered)
    score_exact, matched_exact = score_pack("dog bites man", exact)

    assert not any(m.startswith("source:") for m in matched_reordered)
    assert any(m.startswith("source:") for m in matched_exact)
    assert score_reordered == 0.0
    assert score_exact == 30.0


_OLD_WORD_RE = re.compile(r"[a-z0-9]+")
_OLD_HANGUL_RE = re.compile(r"[가-힣]+")


def _old_whole_tokens(text: str) -> set[str]:
    """설계 §7 항목14 대조군. 수정A(공백/구두점 경계 whole-token) 이전에
    쓰던, 스크립트별로 분리된 findall 토크나이저를 흉내 낸다."""
    text = (text or "").lower()
    tokens: set[str] = set()
    for rx in (_OLD_WORD_RE, _OLD_HANGUL_RE):
        tokens.update(rx.findall(text))
    return {t for t in tokens if t not in _STOPWORDS}


def test_t400_mixed_script_titles_unaffected_by_whole_token_merge(monkeypatch) -> None:
    """설계 §7 항목14 (특성화만, 결함 검출용이 아님). 실제 제목과 같은 모양으로
    혼합 문자(한글/숫자/영문, 괄호)를 섞은 합성 제목/설명 3건에 대해, 수정A가
    도입한 whole-token 경계 방식과 그 이전 방식(스크립트별 분리 findall)의
    score_pack 결과가 같은지 확인한다. 다르면 수정A가 이런 제목의 점수를
    바꿨다는 뜻이므로 회귀다."""
    packs = [
        PackInfo(
            pack_id="ocean-science",
            title="해양학 7도메인 자료모음 팩",
            description=(
                "해양과학 7대 도메인 Alpha/Beta 원문 + ABC 표준 관측보고서"
                "(AAA·BBB) + Demo Vision OCR — score≥80"
            ),
        ),
        PackInfo(
            pack_id="harbor-logistics",
            title="항만 물류 팩 (하역·보관·운송 2렌즈)",
            description=(
                "ABC 표준 120 신항만+4환적항로+보조부두 150선. "
                "항로-부두-창고·선박/화물/검수/하역/특수화물/금지"
            ),
        ),
        PackInfo(
            pack_id="속담집2003",
            title="속담집 2003선",
            description="가상·시험 속담집 전건(이형 포함 2003)",
        ),
    ]
    queries = ("해양학", "도메인", "속담집", "항만", "렌즈")
    from opencrab.ontology import pack_registry as pr

    baseline = {(p.pack_id, q): score_pack(q, p) for p in packs for q in queries}
    monkeypatch.setattr(pr, "_whole_tokens", _old_whole_tokens)
    reverted = {(p.pack_id, q): score_pack(q, p) for p in packs for q in queries}
    assert baseline == reverted


# ---------------------------------------------------------------------------
# #397: build_candidate_registry -- SQL rows are the candidate scope,
# manifests only enrich fields.
# ---------------------------------------------------------------------------


def test_build_candidate_registry_excludes_manifest_only_packs(tmp_path: Path) -> None:
    """A pack_id with a manifest but no SQL row must not enter the registry.

    The SQL packs table is the read-scope authority (#143); admitting a
    manifest-only pack here would open a path around that scope.
    """
    _write_manifest(tmp_path, "manifest-only", {
        "pack_id": "manifest-only",
        "title": "manifest only pack",
    })
    fs_packs = load_pack_registry(tmp_path)
    registry = build_candidate_registry([], fs_packs)
    assert registry == []


def test_build_candidate_registry_sql_row_with_no_manifest_still_becomes_a_candidate(
    tmp_path: Path,
) -> None:
    """The common case: a SQL-registered pack with no manifest at all
    must still be scoreable -- this is the #397 root-cause fix itself."""
    sql_rows = [{"pack_id": "sql-only", "title": "quantum widget research", "description": ""}]
    registry = build_candidate_registry(sql_rows, [])
    assert len(registry) == 1
    assert registry[0].pack_id == "sql-only"
    assert registry[0].title == "quantum widget research"
    candidates = score_packs("quantum widget research", registry)
    assert candidates and candidates[0][0].pack_id == "sql-only"


def test_build_candidate_registry_sql_title_wins_over_manifest(tmp_path: Path) -> None:
    """pack_publish keeps the SQL row current; the manifest is a load-time
    snapshot. A non-empty SQL title/description must win."""
    _write_manifest(tmp_path, "dual", {
        "pack_id": "dual",
        "title": "stale manifest title",
        "description": "stale manifest description",
    })
    fs_packs = load_pack_registry(tmp_path)
    sql_rows = [{"pack_id": "dual", "title": "fresh sql title", "description": "fresh sql description"}]
    registry = build_candidate_registry(sql_rows, fs_packs)
    assert len(registry) == 1
    assert registry[0].title == "fresh sql title"
    assert registry[0].description == "fresh sql description"


def test_build_candidate_registry_manifest_fills_empty_sql_title(tmp_path: Path) -> None:
    """When the SQL row's title/description is empty, the manifest value
    fills it instead of leaving the candidate untitled."""
    _write_manifest(tmp_path, "dual", {
        "pack_id": "dual",
        "title": "manifest title",
        "description": "manifest description",
    })
    fs_packs = load_pack_registry(tmp_path)
    sql_rows = [{"pack_id": "dual", "title": "", "description": None}]
    registry = build_candidate_registry(sql_rows, fs_packs)
    assert len(registry) == 1
    assert registry[0].title == "manifest title"
    assert registry[0].description == "manifest description"


def test_build_candidate_registry_enriches_manifest_only_fields(tmp_path: Path) -> None:
    """source_label/keywords/tags have no SQL equivalent -- they must be
    carried over from the manifest whenever one exists for the pack_id."""
    _write_manifest(tmp_path, "dual", {
        "pack_id": "dual",
        "title": "manifest title",
        "source": {"label": "arxiv"},
        "keywords": ["kw1", "kw2"],
        "tags": ["tag1"],
    })
    fs_packs = load_pack_registry(tmp_path)
    sql_rows = [{"pack_id": "dual", "title": "sql title", "description": ""}]
    registry = build_candidate_registry(sql_rows, fs_packs)
    assert len(registry) == 1
    assert registry[0].source_label == "arxiv"
    assert registry[0].keywords == ["kw1", "kw2"]
    assert registry[0].tags == ["tag1"]


# ---------------------------------------------------------------------------
# #1153: id의 낱말과 조사가 붙은 낱말. #1134: 제목이 어디에도 없는 팩.
# ---------------------------------------------------------------------------


def _found(question: str, packs: list[PackInfo]) -> list[tuple[str, float]]:
    return [(pack.pack_id, score) for pack, score, _matched in score_packs(question, packs)]


def test_a_word_of_the_id_finds_every_titled_pack_below_a_title_and_a_description() -> None:
    packs = [
        PackInfo(pack_id="harbor-log", title="도선 기록"),
        PackInfo(pack_id="harbor-tide", title="물때표"),
        PackInfo(pack_id="by-text", title="crane", description="the harbor"),
        PackInfo(pack_id="by-title", title="harbor crane"),
        PackInfo(pack_id="other", title="other"),
    ]
    assert _found("harbor", packs) == [("by-title", 5.0), ("by-text", 3.0), ("harbor-log", 1.0), ("harbor-tide", 1.0)]
    assert score_pack("harbor", packs[0])[1] == ["harbor"]


@pytest.mark.parametrize("texts", [{"title": "harbor"}, {"description": "harbor x"}, {"keywords": ["harbor"]}, {"tags": ["harbor"]}])
def test_a_word_in_the_id_and_in_another_text_counts_once(texts) -> None:
    assert score_pack("harbor", PackInfo(pack_id="harbor-log", **texts)) == score_pack("harbor", PackInfo(pack_id="log", **texts))


def test_a_word_of_a_named_source_label_does_not_count_again_in_the_id() -> None:
    packs = [PackInfo(pack_id=f"{name}-log", title="기록", source_label="harbor") for name in ("alpha", "harbor")]
    assert _found("harbor", packs) == [("alpha-log", 30.0), ("harbor-log", 30.0)]
    # 대조군. 출처의 이름이 다 맞지 않으면 출처는 점수가 없고 id의 낱말만 센다.
    assert _found("harbor", [PackInfo(pack_id="harbor-log", source_label="harbor office")]) == [("harbor-log", 1.0)]


def test_the_word_title_in_an_id_is_not_a_title_that_the_question_names() -> None:
    """``matched``의 표시 "title"과 같은 낱말이다. 이름 뒤의 조사를 떼는 규칙(#1062)이 이것에 막히지 않는다."""
    packs = [PackInfo(pack_id="zx90r"), PackInfo(pack_id="title-index", title="ZX90R에서 발생한 오류")]
    assert _found("ZX90R에서 title", packs)[0] == ("zx90r", 100.0)


@pytest.mark.parametrize(("asked", "bare"), [
    ("사과_농장을", "사과_농장"), ("농장을_기록", "농장_기록"),
    ("농장을", "농장"), ("농장은 어디", "농장 어디"), ("사과 농장에서 수확", "사과 농장 수확"), ("k2관세를", "k2관세"),
    ("물류센터로는", "물류센터"), ("고속도로는", "고속도로"), ("기록까지도 농장의", "기록까지도 농장"),
])
def test_a_particle_after_a_hangul_word_does_not_change_the_packs(asked, bare) -> None:
    packs = [PackInfo(pack_id="farm", title="사과 농장"), PackInfo(pack_id="farm-2", description="큰농장 자료"),
             PackInfo(pack_id="tax", keywords=["k2관세"]), PackInfo(pack_id="goods", title="물류센터"),
             PackInfo(pack_id="road", title="고속도로"), PackInfo(pack_id="speed", title="고속도 필름")]
    assert score_packs(asked, packs) == score_packs(bare, packs) != []


def test_a_word_with_its_particle_in_a_description_does_not_hide_the_title() -> None:
    """설명은 문장이라 조사가 붙은 꼴이 흔하다. 제목이나 id에 그 꼴이 있을 때만 그대로 읽는다."""
    farm, guide = PackInfo(pack_id="farm", title="농장"), PackInfo(pack_id="guide", description="사과 농장을 소개한다")
    assert _found("농장을", [farm, guide]) == _found("농장", [farm, guide]) == [("farm", 55.0), ("guide", 3.0)]
    named = PackInfo(pack_id="named", title="농장을 돌보는 법")
    assert _found("농장을", [farm, guide, named]) == [("named", 5.0), ("guide", 3.0)]


def test_each_pack_keeps_the_better_of_the_two_readings() -> None:
    """네 글자가 넘는 줄기는 설명의 조각이 아니다. 조사까지 같은 꼴이 줄기로 찾은 것보다 앞이다(#1298)."""
    packs = [PackInfo(pack_id="a", title="물류센터"), PackInfo(pack_id="b", description="물류센터는 넓다")]
    assert _found("물류센터는", packs) == [("a", 55.0), ("b", 3.0)]
    assert _found("물류센터", packs) == [("a", 55.0), ("b", 2.5)]


def test_a_word_that_ends_like_a_particle_stays_when_a_pack_has_it_as_a_name() -> None:
    cat, city, meeting = (PackInfo(pack_id=f"p{i}", title=title) for i, title in enumerate(("고양이 사전", "고양 안내", "회의 기록")))
    assert _found("고양이", [cat, city, meeting]) == [("p0", 5.0)]
    assert _found("회의", [cat, city, meeting]) == [("p2", 5.0)]
    assert _found("사과", [cat, PackInfo(pack_id="p3", title="사")]) == []  # 한 글자는 줄기가 아니다.


def test_every_pack_that_shows_its_id_scores_alike(tmp_path: Path) -> None:
    ids = [f"alpha{i}-official-prompts" for i in range(6)]
    _write_manifest(tmp_path, ids[3], {"pack_id": ids[3], "title": f" {ids[3]} "})
    titled = [(ids[4], "Anchor words"), (ids[5], "Manifest words")]
    _write_manifest(tmp_path, ids[5], {"pack_id": ids[5], "title": "Manifest words"})
    rows = [{"pack_id": pack_id, "title": title} for pack_id, title in zip(ids, (None, "", ids[2], None, None, None), strict=True)]

    class Graph:
        available = True

        def pack_anchor_texts(self, wanted: list[str]) -> dict[str, tuple[str, str]]:
            texts = {ids[1]: (ids[1], ""), ids[4]: ("Anchor words", "")}
            return {pack_id: texts[pack_id] for pack_id in wanted if pack_id in texts}

    packs = load_candidates(rows, tmp_path, Graph())
    assert [(pack.pack_id, pack.title, pack.id_is_title) for pack in packs] == [
        *((pack_id, "", True) for pack_id in ids[:4]), *((pack_id, title, False) for pack_id, title in titled)]
    assert _found("official prompts", packs) == [*((pack_id, 10.0) for pack_id in ids[:4]), *((pack_id, 2.0) for pack_id in ids[4:])]
    # 등록부의 제목이 앞이면 매니페스트의 제목이 id여도 id의 낱말은 제목의 점수를 받지 않는다.
    assert _found("official prompts", load_candidates([{"pack_id": ids[3], "title": "Human words"}], tmp_path)) == [(ids[3], 2.0)]
    # 그래프를 읽지 못해도 제목이 없는 팩은 id로 보이고 id로 찾는다.
    assert [pack.id_is_title for pack in load_candidates(rows, tmp_path)] == [True] * 5 + [False]


# ---------------------------------------------------------------------------
# #1298: 붙여 쓴 제목, 설명에서 조사와 붙은 긴 이름, 한 글자 이름.
# ---------------------------------------------------------------------------

_NAMES = [PackInfo(pack_id="stars", title="별자리 이야기"), PackInfo(pack_id="soil", title="정원, 흙"),
          PackInfo(pack_id="air", description="하늘길법과 관제 절차의 전문을 담은 팩")]


@pytest.mark.parametrize(("question", "pack_id", "score"), [
    ("별자리 이야기", "stars", 60.0), ("별자리이야기", "stars", 4.5), ("별자리이야기를 읽고 싶다", "stars", 4.5),
    ("관제", "air", 3.0), ("하늘길법", "air", 2.5), ("하늘길법 제3조", "air", 2.5), ("하늘길법에서", "air", 2.5),
    ("정원", "soil", 5.0), ("흙", "soil", 0.1), ("흙 고르는 법", "soil", 0.1),
])
def test_a_name_finds_its_pack_in_each_way_to_write_it(question, pack_id, score) -> None:
    assert _found(question, _NAMES) == [(pack_id, score)]


@pytest.mark.parametrize(("question", "text", "found"), [
    ("자리이야기", "별자리 이야기", False),  # 낱말의 가운데에서 시작한다.
    ("이야기정원", "이야기, 정원", False),  # 문장부호는 빈칸이 아니다.
    ("별자리이야기", "별 자리\n이야기와 책", True), ("별자리이야기", "별자리 이야기책", False),
    ("서울시청", "서울시 청소년 시설", False), ("서울시청", "서울시청소년", False), ("서울시청", "서울시청에서는", True),
    ("서울시청", "서울시청까지만", True), ("서울시청", "서울시청이다", False), ("하늘길", "하늘 길", True),
    ("zx90", "ZX 90\uff32", False), ("하늘길법", "하늘 길법\u1100", False), ("하늘길법", "하늘 길법\u6f22", False),
    ("하늘길법\u6f22", "하늘 길법", False), ("하늘길법", "\u0130하늘 길법", False), ("하늘\u0130길을", "하늘\u0130 길", False),
    ("하늘길법", "하늘 길법, 하늘 길법책, 하늘길 법", True), ("하늘길법", "하늘 길법책, 하늘 길법", True),
    ("zx90", "ZX90R", False), ("90r", "ZX90R", False), ("zx90r", "ZX 90 R", True), ("zx90", "zx90의 규격", True),
    ("k2관세", "K2 관세의 세율", True), ("관세2024", "관세 20245", False),
])
def test_a_word_is_held_only_from_the_first_letter_of_a_word(question, text, found) -> None:
    for pack in (PackInfo(pack_id="p", title=text), PackInfo(pack_id="p", description=text)):
        assert (score_pack(question, pack)[0] > 0) is found


def test_a_word_as_it_is_written_is_before_the_same_word_with_spaces() -> None:
    packs = [PackInfo(pack_id="a", title="별자리 이야기"), PackInfo(pack_id="b", title="별자리이야기 모음"),
             PackInfo(pack_id="c", description="별자리 이야기"), PackInfo(pack_id="d", description="별자리이야기 모음"),
             PackInfo(pack_id="e", title="별자리 이야기", keywords=["별자리이야기"])]
    assert _found("별자리이야기", packs) == [("b", 5.0), ("e", 5.0), ("a", 4.5), ("d", 3.0), ("c", 2.5)]


def test_a_stem_that_a_title_holds_without_its_spaces_does_not_lower_another_pack() -> None:
    """앞의 해석을 버리면 설명에 조사까지 같은 꼴로 적은 팩의 점수가 내려간다."""
    packs = [PackInfo(pack_id="a", title="증명서 발급 안내", description="서울시청에서 신청"),
             PackInfo(pack_id="b", title="우편 발급 안내", description="발급 절차"), PackInfo(pack_id="c", title="서울 시청")]
    assert _found("서울시청에서 발급을", packs) == [("a", 8.0), ("b", 8.0), ("c", 4.5)]


@pytest.mark.parametrize(("pack", "score"), [
    ({"title": "별자리 이야기", "description": "별자리 이야기"}, 4.5), ({"title": "별자리 이야기", "description": "별자리이야기"}, 4.5),
    ({"title": "별자리 이야기", "tags": ["별자리이야기"]}, 4.5), ({"description": "별자리 이야기", "tags": ["별자리이야기"]}, 4.0),
    ({"title": "별자리이야기 모음", "description": "별자리이야기 모음"}, 8.0),
])
def test_a_word_without_its_spaces_counts_once_and_never_below_its_best_place(pack, score) -> None:
    assert score_pack("별자리이야기", PackInfo(pack_id="p", **pack)) == (score, ["별자리이야기"])


@pytest.mark.parametrize("word", ["제3조", "K2관세", "실험7호"])
def test_a_word_of_letters_and_digits_as_it_is_written_is_before_the_same_word_with_spaces(word) -> None:
    spaced = re.sub(r"(?<=\D)(?=\d)|(?<=\d)(?=\D)", " ", word)
    packs = [PackInfo(pack_id="a", title=f"{spaced} 안내"), PackInfo(pack_id="b", title=f"{word} 안내", tags=[word]),
             PackInfo(pack_id="c", description=f"{spaced} 안내"), PackInfo(pack_id="d", description=f"{word} 안내")]
    assert _found(word, packs) == [("b", 9.0), ("a", 4.5), ("d", 3.0), ("c", 2.5)]
    # 다른 글자에 붙은 것은 똑같이 적은 것이 아니다.
    longer = [PackInfo(pack_id="a", title=f"{spaced} ({word}\u6848)"), PackInfo(pack_id="b", title=f"{word} 모음")]
    assert _found(word, longer) == [("b", 5.0), ("a", 4.5)]


def test_the_reading_without_spaces_does_not_take_another_reading_away() -> None:
    """새 해석이 팩의 제목을 다 담아도, 앞서 하던 대로 영문 이름의 조사를 뗀 해석이 남는다."""
    packs = [PackInfo(pack_id="a", title="UX3는 \uff21고래사과"), PackInfo(pack_id="b", title="UX3", description="주제")]
    assert _found("UX3는 \uff21고래사과에서 주제", packs) == [("a", 60.0), ("b", 58.0)]


def test_a_long_question_costs_no_compile_for_each_word_and_pack() -> None:
    """낱말마다 정규식을 만들면 긴 물음에서 팩 수와 낱말 수의 곱만큼 만들어 수십 초가 걸린다. 시간 대신 함수 호출을 센다."""
    packs = [PackInfo(pack_id=f"p{i}", title="달빛", description="dream7x 이야기") for i in range(6)]
    words, calls = [f"dream{i}" for i in range(600)], []
    sys.setprofile(lambda _frame, event, _arg: event == "call" and calls.append(1))
    try:
        found = score_packs(" ".join(words), packs)
    finally:
        sys.setprofile(None)
    assert found == [] and len(calls) < 10 * len(words) * len(packs)


def test_an_ending_that_is_no_particle_is_refused_at_once(monkeypatch) -> None:
    """앞이 같은 낱말이 되풀이되는 글에서는 후보의 자리가 많다. 조사가 아닌 끝에 받침까지 보면 느리다."""
    monkeypatch.setattr("opencrab.ontology.text_cues._fits", lambda *_args: pytest.fail("받침을 보았다"))
    question = " ".join("k" * n for n in range(3, 10))
    assert _found(question, [PackInfo(pack_id="p", title="달빛", description="kkkkkkkkkk " * 50)]) == []


def test_a_one_letter_name_counts_only_where_no_longer_word_matches() -> None:
    packs = [PackInfo(pack_id="letters", title="맥, 혈", keywords=["침"], tags=["뜸"]), PackInfo(pack_id="long", description="고혈압 안내"),
             PackInfo(pack_id="prose", description="혈 맥"), PackInfo(pack_id="number", title="3 권")]
    assert _found("고혈압 혈 맥 침 뜸", packs) == [("long", 3.0), ("letters", 0.4)]
    assert _found("3", packs) == []
    both = PackInfo(pack_id="both", title="고혈압 맥")  # 긴 낱말로 찾은 팩에는 한 글자 이름을 더하지 않는다.
    assert _found("고혈압 맥", [both]) == [("both", score_pack("고혈압 맥", both)[0])]
    many = "가나다라마바사아자차카타파하"
    words = " ".join(set(many) - {"가"})  # "가"는 조사라 세지 않는다.
    assert _found(words, [PackInfo(pack_id="p", title="x " + words)]) == [("p", 0.9)]
    assert _found("흙", [PackInfo(pack_id="흙_기록", id_is_title=True)]) == [("흙_기록", 0.1)]
    assert _found("C 배우기", [PackInfo(pack_id="lang", title="C 입문")]) == [("lang", 0.1)]
    stories = [PackInfo(pack_id="fables", title="Aesop's fables"), PackInfo(pack_id="war", title="World War I"),
               PackInfo(pack_id="wide", title="\uff21s")]
    assert _found("\u2018흙\u2019", _NAMES) == _found("'흙'", _NAMES) == [("soil", 0.1)]
    assert _found("what's new, I ask, s", stories) == []  # 아포스트로피 옆, 대명사와 다른 글자에 붙은 글자는 이름이 아니다.


def test_a_title_that_led_for_its_own_words_still_leads() -> None:
    """지어낸 이름의 팩에서 제목의 낱말로 묻는다. 띄어 쓴 팩이 똑같이 적은 팩을 밀어내지 않는다."""
    parts = "하늘 길 별자리 이야기 관제 절차 정원 흙 농장 사과 물류 센터 기록 안내 법 규칙 고속 도로 지도 바다".split()
    rng = random.Random(1298)
    for _round in range(20):
        titles = sorted({"".join(rng.choice(["", " ", ", "]) + rng.choice(parts) for _ in range(rng.randrange(1, 5))).strip(" ,")
                         for _ in range(25)})
        packs = [PackInfo(pack_id=f"p{i:02}", title=title) for i, title in enumerate(titles)]
        for pack in packs:
            for word in re.findall(r"\w{4,}", pack.title):
                assert word in re.findall(r"\w+", score_packs(word, packs)[0][0].title)


def test_no_pack_scores_lower_than_without_the_joined_words(monkeypatch) -> None:
    """이 기능을 끈 판과 견준다. 점수가 내려가는 팩이 없고, 물음의 낱말을 똑같이 적은 제목이 1위이면 그 팩이 1위로 남는다."""
    parts = "하늘 길 별자리 이야기 관제 절차 정원 농장 사과 3 조 K2 UX3 7 호 \uff21 \u6f22 AI".split()
    ends, rng = ["", "는", "에서", "에서만", "와", "을", " 안내"], random.Random(1298)

    def text(most: int) -> str:
        return "".join(rng.choice(["", " ", ", "]) + rng.choice(parts) + rng.choice(ends[:2] + [""] * 3)
                       for _ in range(rng.randrange(0, most))).strip(" ,")

    kept = 0
    for _round in range(60):
        packs = [PackInfo(pack_id=f"p{i}", title=text(5), description=text(8), tags=[rng.choice(parts).lower()]) for i in range(8)]
        for question in {(rng.choice(packs).title or "농장") + rng.choice(ends) for _ in range(12)}:
            question = question.replace(" ", rng.choice(["", " "]))
            now = {pack.pack_id: score for pack, score, _words in score_packs(question, packs)}
            with monkeypatch.context() as off:
                off.setattr(pack_registry, "_joined_words", lambda _words, _text: set())
                before = score_packs(question, packs)
            assert all(now[pack.pack_id] >= score for pack, score, _words in before)
            if len(question.split()) == 1 and before and question.lower() in re.findall(r"\w+", before[0][0].title.lower()):
                assert score_packs(question, packs)[0][0] is before[0][0]
                kept += 1
    assert kept > 20

