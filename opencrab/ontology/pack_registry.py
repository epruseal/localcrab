"""
Pack registry — scans ``<local_data_dir>/packs/*/stage/manifest.json`` and
exposes deterministic auto-pack selection.

Public API:
    load_pack_registry(local_data_dir)
    get_pack(local_data_dir, pack_id)
    choose_packs(question, packs, min_score=...)
    score_pack(question, pack)
    build_candidate_registry(sql_rows, fs_packs)
    load_candidates(sql_rows, local_data_dir, graph)
    candidate_titles(sql_rows, local_data_dir, graph)

Auto-pack scoring is deterministic and keyword-based (no LLM). It returns at
most one pack. The pack names decide first (``min_score``). The pack contents
decide next. No pack is chosen when the contents do not point to one pack.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NamedTuple

from opencrab.observability.search_trace import decision, observed, span
from opencrab.ontology.leg_failure import BM25_FAILED, PROBE_FAILED_PREFIX, LegFailedError
from opencrab.ontology.text_cues import (
    question_words,
    without_particles,
    word_forms,
    words_and_names,
)
from opencrab.pack.ownership import registry_title

logger = logging.getLogger(__name__)

DEFAULT_AUTO_PACK_MIN_SCORE = 10.0


def _env_min_score(default: float = DEFAULT_AUTO_PACK_MIN_SCORE) -> float:
    raw = os.environ.get("OPENCRAB_AUTO_PACK_MIN_SCORE")
    if not raw:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        logger.warning("Invalid OPENCRAB_AUTO_PACK_MIN_SCORE=%r; using %.1f", raw, default)
        return default


@dataclass
class PackInfo:
    pack_id: str
    title: str = ""
    description: str = ""
    version: str = ""
    source_label: str | None = None
    source_url: str | None = None
    path: Path = field(default_factory=Path)
    manifest_path: Path = field(default_factory=Path)
    counts: dict[str, Any] = field(default_factory=dict)
    keywords: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)
    # The registry row holds the pack id as the title (#1119). ``title`` is then the one of the manifest
    # or the anchor, or "". ``score_pack`` still counts the words of the id as title words.
    id_is_title: bool = False

    @property
    def has_manifest(self) -> bool:
        """False for a pack that only the SQL registry has. Then the manifest fields have no value."""
        return self.manifest_path != Path()

    def to_summary(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "title": self.title,
            "version": self.version,
            "counts": self.counts,
            "path": str(self.path),
            "source": {
                "label": self.source_label,
                "url": self.source_url,
            },
        }


def _read_manifest(manifest_path: Path) -> dict[str, Any] | None:
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, OSError) as exc:  # not JSON, or not UTF-8
        logger.warning("Failed to read manifest %s: %s", manifest_path, exc)
        return None
    if not isinstance(manifest, dict):
        # One such file must not stop the scan of the other packs.
        logger.warning("Manifest %s is not a JSON object", manifest_path)
        return None
    return manifest


def _pack_info_from_manifest(
    manifest_path: Path,
    stage_dir: Path,
    manifest: dict[str, Any],
) -> PackInfo | None:
    pack_id = manifest.get("pack_id") or manifest_path.parent.parent.name
    if not pack_id:
        return None
    source = manifest.get("source") or {}
    if not isinstance(source, dict):
        source = {}
    counts = manifest.get("counts") or {}
    if not isinstance(counts, dict):
        counts = {}
    keywords = manifest.get("keywords") or []
    if not isinstance(keywords, list):
        keywords = []
    tags = manifest.get("tags") or []
    if not isinstance(tags, list):
        tags = []
    # The scorer has no category field. A category counts as one more tag (#91).
    category = manifest.get("category")
    if isinstance(category, str) and category and category not in tags:
        tags = [*tags, category]
    return PackInfo(
        pack_id=str(pack_id),
        title=str(manifest.get("title") or ""),
        description=str(manifest.get("description") or ""),
        version=str(manifest.get("version") or ""),
        source_label=str(source["label"]) if source.get("label") else None,
        source_url=str(source["url"]) if source.get("url") else None,
        path=stage_dir.parent,
        manifest_path=manifest_path,
        counts=counts,
        keywords=[str(k) for k in keywords if isinstance(k, (str, int, float))],
        tags=[str(t) for t in tags if isinstance(t, (str, int, float))],
        raw=manifest,
    )


def load_pack_registry(local_data_dir: str | Path) -> list[PackInfo]:
    """Scan ``<local_data_dir>/packs/*/stage/manifest.json`` and return PackInfos.

    Missing/invalid manifests are skipped with a warning. Returns an empty
    list when no ``packs/`` directory exists.
    """
    root = Path(local_data_dir) / "packs"
    if not root.is_dir():
        return []

    packs: list[PackInfo] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        stage_dir = entry / "stage"
        manifest_path = stage_dir / "manifest.json"
        if not manifest_path.is_file():
            # Fall back to entry/manifest.json for non-staged layouts.
            alt = entry / "manifest.json"
            if alt.is_file():
                manifest_path = alt
                stage_dir = entry
            else:
                continue
        manifest = _read_manifest(manifest_path)
        if manifest is None:
            continue
        info = _pack_info_from_manifest(manifest_path, stage_dir, manifest)
        if info is not None:
            packs.append(info)
    return packs


def get_pack(local_data_dir: str | Path, pack_id: str) -> PackInfo | None:
    for pack in load_pack_registry(local_data_dir):
        if pack.pack_id == pack_id:
            return pack
    return None


# ---------------------------------------------------------------------------
# Deterministic keyword scoring
# ---------------------------------------------------------------------------

_HANGUL_RE = re.compile(r"[가-힣]+")
_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_STOPWORDS = {
    "and", "or", "the", "a", "an", "to", "of", "in", "for", "with",
    "from", "by", "on", "at", "is", "are", "was", "were", "be", "as",
    "이", "그", "저", "것", "수", "을", "를", "에", "의", "도",
    "는", "은", "가", "과", "와", "로", "만",
}


def _tokens(text: str) -> set[str]:
    text = (text or "").lower()
    tokens: set[str] = set()
    for match in _WORD_RE.findall(text):
        if len(match) >= 2 and match not in _STOPWORDS:
            tokens.add(match)
    for match in _HANGUL_RE.findall(text):
        if len(match) >= 2 and match not in _STOPWORDS:
            tokens.add(match)
            # add 2- and 3-gram fragments to broaden Korean recall
            for n in (2, 3):
                for i in range(len(match) - n + 1):
                    fragment = match[i : i + n]
                    if fragment not in _STOPWORDS:
                        tokens.add(fragment)
    return tokens


# #400: 게이트 전용 whole-token 토크나이저. 공백/구두점 경계로만 나뉜 낱말이며
# _tokens() 와 달리 n-gram fragment 를 만들지 않고 길이 하한도 두지 않는다.
# 스크립트 종류(ASCII/한글) 전환은 경계로 보지 않는다 — "k2관세" 같은 혼용
# 토큰을 하나로 유지해 fragment 매치를 게이트에서 배제한다.
_WHOLE_TOKEN_RE = re.compile(r"[A-Za-z0-9가-힣]+")


def _whole_tokens(text: str) -> set[str]:
    text = (text or "").lower()
    return {m for m in _WHOLE_TOKEN_RE.findall(text) if m not in _STOPWORDS}


def _ordered_whole_tokens(text: str) -> list[str]:
    """`_whole_tokens()`의 순서 보존 버전. `_phrase_tokens_in_order()`의
    연속 부분열 비교에 쓴다 -- 집합은 순서를 버리므로 이 비교에는 못 쓴다."""
    text = (text or "").lower()
    return [m for m in _WHOLE_TOKEN_RE.findall(text) if m not in _STOPWORDS]


def _question_words(question: str) -> dict[str, str]:
    """Map each whole token of ``question`` that a text can hold to the word it counts as.

    A word with a particle and the word alone are one word (#1062, #1063).
    Otherwise a pack with both forms gets two matches for one word. Nothing here
    shows which reading of a Hangul word is right, so the forms of all count.
    Words with a common form ("고속도로", "고속도로에서") are one word.
    """
    words = {token: token for token in _whole_tokens(without_particles(question or ""))}
    for joined, name in words_and_names((question or "").lower()):
        parts, name_parts = _ordered_whole_tokens(joined), _ordered_whole_tokens(name or "")
        if parts and name_parts and name_parts[-1] in words:
            words[parts[-1]] = name_parts[-1]
    for word in question_words((question or "").lower()):
        if word.token in words and word.stems[:1] == (word.token,) and not word.token.isascii():
            forms = {form for stem in word.stems for form in word_forms(stem)}
            same = {words[form] for form in forms & words.keys()} | {word.stems[-1]}
            forms |= {form for form, counts_as in words.items() if counts_as in same}
            words.update(dict.fromkeys(forms, min(same, key=lambda w: (len(w), w))))
    return words


def _phrase_at_boundary(phrase: str, text: str) -> bool:
    """#400 제목 보너스 전용: 경계 조건을 더한 원문 substring 판정.

    #400 이전 코드는 ``title in question`` 그대로 substring 으로 판정했다.
    순서에는 민감하지만, 짧은 title 이 더 긴 낱말 안에 경계 없이 박혀 있어도
    (질의 "혈자리" 안의 title "자리") 보너스가 열리는 결함이 있었다. #400은
    이를 막으려 whole-token *부분집합* 비교로 바꿨는데, 부분집합 비교는
    순서를 보지 않는다 -- 같은 낱말을 다른 순서로 쓴 두 title
    ("man bites dog"와 "dog bites man")이 같은 토큰 집합이 되어 같은
    보너스로 동점 처리되고, 안정 정렬 + 상위 1건 반환 조합에서 정확한
    title 이 순서만 다른 title 에 밀려 탈락한다(회귀).

    substring 판정으로 되돌려 순서 민감성을 복원하되, 매치 앞뒤 문자(있는
    경우)가 whole-token 문자 클래스(``_WHOLE_TOKEN_RE``, #400 게이트가 이미
    쓰는 것과 동일)를 벗어나야 한다는 경계 조건을 더해 기존 fragment 차단을
    유지한다.
    """
    if not phrase:
        return False
    start = 0
    while True:
        idx = text.find(phrase, start)
        if idx == -1:
            return False
        before_ok = idx == 0 or not _WHOLE_TOKEN_RE.match(text[idx - 1])
        end = idx + len(phrase)
        after_ok = end == len(text) or not _WHOLE_TOKEN_RE.match(text[end])
        if before_ok and after_ok:
            return True
        start = idx + 1


def _phrase_tokens_in_order(phrase_tokens: list[str], question_tokens: list[str]) -> bool:
    """pack_id/source_label 보너스 전용: 순서를 지키는 연속 부분열 비교.

    title 보너스는 `_phrase_at_boundary()`로 원문 substring을 그대로 쓴다 --
    title은 질의와 같은 자연어 문자열이라 구분자가 같다는 전제가 성립한다.
    pack_id는 다르다. #400은 pack_id 보너스를 whole-token *부분집합* 비교로
    바꿔 "harbor-logistics" 같은 하이픈 식별자가 "harbor logistics" 같은
    공백 질의와도 만나게 했다(의도적 개선, `test_t400_hyphenated_pack_id
    _bonus_via_whole_token_subset`가 고정). 그런데 부분집합 비교는 순서를
    보지 않아 "dog-bites-man"과 "man-bites-dog"가 같은 토큰 집합이 되고,
    안정 정렬 + 기본 limit=1 때문에 순서만 다른 pack_id가 정확한 pack_id를
    밀어낸다(대체 리뷰 PR #405 반례).

    구분자 관용은 그대로 지키면서 순서만 구분하려면 원문 substring이 아니라
    whole-token *순서열*을 비교해야 한다 -- `_WHOLE_TOKEN_RE`가 토큰 경계를
    이미 정하므로 하이픈이든 공백이든 같은 토큰열이 나온다. 부분집합이 아니라
    질의 토큰열 안에 pack 토큰열이 "연속"으로 나타나는지를 본다.
    """
    n = len(phrase_tokens)
    m = len(question_tokens)
    if n == 0 or n > m:
        return False
    return any(question_tokens[start : start + n] == phrase_tokens for start in range(m - n + 1))


def score_pack(question: str, pack: PackInfo) -> tuple[float, list[str]]:
    """Deterministic keyword score of one pack against ``question``.

    Public because ``content_pack_list(query=...)`` ranks packs with the *same*
    function auto-pack uses — two scorers would let the browse ranking and the
    auto-selection disagree about which pack a question means. Both callers
    also take their ``PackInfo`` from ``load_candidates``, because one scorer
    on two different inputs disagrees just the same (#91).
    Callers that only want the ranking (not auto_pack's 10.0 threshold) apply
    their own cutoff to the returned score.
    """
    # content_pack_list cleans lone surrogates before this call and auto-pack
    # does not. Clean them here, so both paths score the same text (#91).
    question = (question or "").encode("utf-8", "replace").decode("utf-8")
    q_lower = question.lower()
    if not q_lower:
        return 0.0, []

    # #400: 게이트 — 질의의 whole 토큰이 팩 어딘가에 리터럴로 존재하는가.
    # pack_id/title/description/source_label 네 필드는 기존 _tokens()
    # (fragment 포함)와 신규 _whole_tokens()(길이 무관)의 합집합을 쓴다 —
    # _tokens()만으로는 1글자 리터럴 매치가 막히고, _whole_tokens()만으로는
    # "직업분포" 같은 붙여쓴 복합어가 "직업 분포" 공백 질의와 게이트에서 못
    # 만난다. keywords/tags 는 원래부터 자유 텍스트가 아니라 태그이므로
    # 토큰화하지 않고 원문을 소문자로만 바꿔 그대로 쓴다(변경 없음).
    q_whole = _whole_tokens(question)

    pack_tokens_all = (
        _tokens(pack.pack_id) | _whole_tokens(pack.pack_id)
        | _tokens(pack.title) | _whole_tokens(pack.title)
        | _tokens(pack.description) | _whole_tokens(pack.description)
        | {k.lower() for k in pack.keywords}
        | {t.lower() for t in pack.tags}
        | (
            (_tokens(pack.source_label) | _whole_tokens(pack.source_label))
            if pack.source_label
            else set()
        )
    )
    gate_open = bool(q_whole & pack_tokens_all)
    if not gate_open:
        return 0.0, []

    # #406: 약한 겹침 가점(title/description/keywords/tags) 네 곳의 질의
    # 집합은 whole-token 중 길이 2 이상만 쓴다. query n-gram 조각은
    # 애초에 q_whole에 없으므로 "한의학 경락"의 "의학"/"한의"가 무관 팩을
    # top-1로 밀어 올리지 못한다. 한 글자 token을 이 약한 가점에 넣으면
    # "고혈압 혈 맥"의 무관 keyword/tag 팩이 작은 token을 합산해 정답을
    # 밀어낸다. gate와 pack_id/title/source_label의 정확 identity bonus는
    # q_whole을 그대로 쓰므로 단일 글자 매치를 보존한다. mixed-script whole
    # token은 길이만 충족하면 이 집합에 남는다.
    q_long = {token for token in q_whole if len(token) >= 2}

    matched: list[str] = []
    score = 0.0

    # pack_id/source_label 보너스는 순서 보존 연속 부분열 비교를 쓴다(대체
    # 리뷰 PR #405 반례: whole-token 부분집합 비교는 순서를 무시해 순서만
    # 다른 pack_id/source_label 이 정답과 동점이 된다). 질의 쪽 순서열은
    # 한 번만 뽑아 두 보너스에서 재사용한다.
    #
    # title은 이 방식을 쓰지 않고 아래처럼 _phrase_at_boundary(원문
    # substring + 경계 조건)를 그대로 쓴다. pack_id/source_label은 식별자
    # 성격의 문자열이라 하이픈/공백/밑줄 같은 구분자가 값 자체의 의미를
    # 바꾸지 않는다(같은 대상을 어떻게 표기하느냐의 차이일 뿐이다). title은
    # manifest 저자가 쓴 자연어 문장이라 구분자(공백, 구두점)가 문장의
    # 읽는 방식과 뜻을 이룬다. 그래서 pack_id/source_label은 구분자를
    # 정규화하는 토큰 비교가 맞고, title은 원문 그대로의 substring 비교가
    # 맞다. 순서 보존 여부와 구분자 관용 여부는 서로 다른 축이라(#400
    # 원본 결함은 순서 축, 하이픈-공백 관용은 별개로 이미 받아들여진
    # 기능) 세 보너스가 서로 다른 두 방식을 쓰는 것은 통일해야 할 불일치가
    # 아니다.
    q_whole_seq = _ordered_whole_tokens(question)

    pack_id_seq = _ordered_whole_tokens(pack.pack_id)
    if pack_id_seq and _phrase_tokens_in_order(pack_id_seq, q_whole_seq):
        score += 100.0
        matched.append(f"pack_id:{pack.pack_id}")

    title_lower = pack.title.strip().lower()
    if title_lower and _phrase_at_boundary(title_lower, q_lower):
        score += 50.0
        matched.append("title")

    if pack.source_label:
        source_seq = _ordered_whole_tokens(pack.source_label)
        if source_seq and _phrase_tokens_in_order(source_seq, q_whole_seq):
            score += 30.0
            matched.append(f"source:{pack.source_label}")

    title_tokens = _tokens(pack.title)
    if pack.id_is_title:
        title_tokens |= _tokens(pack.pack_id)
    overlap_title = q_long & title_tokens
    if overlap_title:
        score += 5.0 * len(overlap_title)
        matched.extend(sorted(overlap_title))

    desc_tokens = _tokens(pack.description)
    overlap_desc = q_long & desc_tokens
    if overlap_desc:
        score += 3.0 * len(overlap_desc)
        matched.extend(sorted(overlap_desc))

    kw_tokens = {k.lower() for k in pack.keywords}
    overlap_kw = q_long & kw_tokens
    if overlap_kw:
        score += 5.0 * len(overlap_kw)
        matched.extend(sorted(overlap_kw))

    tag_tokens = {t.lower() for t in pack.tags}
    overlap_tags = q_long & tag_tokens
    if overlap_tags:
        score += 4.0 * len(overlap_tags)
        matched.extend(sorted(overlap_tags))

    # De-duplicate matched keys while preserving order
    seen: set[str] = set()
    unique_matched: list[str] = []
    for item in matched:
        if item not in seen:
            seen.add(item)
            unique_matched.append(item)
    return score, unique_matched


def score_packs(question: str, packs: list[PackInfo]) -> list[tuple[PackInfo, float, list[str]]]:
    """Score ``packs`` with ``score_pack`` and return the ones above 0, best first.

    ``choose_packs`` and ``content_pack_list(query=...)`` both use this function,
    so they give one pack the same score and order. Packs with equal scores are
    in ``pack_id`` order.

    #1062: a question with particles after its names ("ZX90R에서") is also
    scored without them, and each pack keeps its better score. This does not
    happen when the question names a pack that has such a word in its own name:
    in "AI와 건강" the particle is a part of the title, and a pack "AI" must not win.
    """
    scored = [(pack, *score_pack(question, pack)) for pack in packs]
    joined = {part for token, name in words_and_names(question or "") if name for part in _ordered_whole_tokens(token)[-1:]}
    if joined and not any(
        key in matched and joined & _whole_tokens(text or "")
        for pack, _score, matched in scored
        for key, text in ((f"pack_id:{pack.pack_id}", pack.pack_id), ("title", pack.title),
                          (f"source:{pack.source_label}", pack.source_label))
    ):
        bare = without_particles(question)
        scored = [max(entry, (entry[0], *score_pack(bare, entry[0])), key=lambda e: e[1]) for entry in scored]
    return sorted((entry for entry in scored if entry[1] > 0.0), key=lambda e: (-e[1], e[0].pack_id))


def choose_packs(
    question: str,
    packs: list[PackInfo],
    limit: int = 1,
    min_score: float | None = None,
) -> list[tuple[PackInfo, float, list[str]]]:
    """Score every pack against ``question`` and return the top candidates.

    Packs with equal scores are in ``pack_id`` order, as in
    ``content_pack_list(query=...)``. The input order does not matter (#91).
    ``min_score`` defaults to ``OPENCRAB_AUTO_PACK_MIN_SCORE`` env (10.0).
    Returns an empty list when no pack clears the threshold.
    """
    if not packs:
        return []
    threshold = _env_min_score() if min_score is None else float(min_score)

    return [entry for entry in score_packs(question, packs) if entry[1] >= threshold][: max(1, limit)]


# ---------------------------------------------------------------------------
# #400 §4: BM25/FTS 콘텐츠 폴백 — score_pack()의 게이트가 전부 닫혔을 때(질의의
# whole 토큰이 pack_id/title/description/keywords/tags/source_label 어디에도
# 없을 때)만 쓰는 마지막 안전망. 팩이 title/description에 없는 고유명사·코드도
# 실제로 가진 노드 본문(text)에는 있을 수 있으므로, 팩별로 BM25/FTS를 probe해
# 원문과 질의의 whole 토큰 집합이 겹치는 팩을 고른다.
# ---------------------------------------------------------------------------

PER_PACK_PROBE_LIMIT = 50
# 드문 낱말: 후보 팩의 이 비율까지에만 나온 낱말. 팩이 적으면 이 개수까지 드문 것으로 본다(#1064).
RARE_WORD_SHARE = 0.05
RARE_WORD_PACKS = 2
# 물음의 꼴을 만드는 말. 본문에는 드물어서 이름만큼 무거워지지만 무엇을 묻는지는 말하지 않는다. 본문으로 고를 때만 뺀다.
_ASKING_WORDS = frozenset("""
    what which who whom whose when where why how
    무엇 무엇을 무엇이 무엇인가 뭐 뭘 뭐가 어떤 어느 언제 어디 어디서 어디에 어디에서 왜 어떻게 누가 누구 누구의 얼마 얼마나 몇
""".split())
# 이만큼의 낱말로 된 질의가 본문에 그대로 있으면 그 문서는 세지 않는다. 짧은 질의는 우연히도 그대로 나온다.
QUOTED_QUESTION_WORDS = 4


class _Asked(NamedTuple):
    """What ``_accumulate`` looks for in the texts. It is read from the question once, not for each pack (#1064)."""

    words: dict[str, str]                # ``_question_words`` without the words that only ask
    written: frozenset[str]              # the keys of ``words`` that the question has, with or without the particle of a name
    ascii_words: set[str]
    with_hangul: re.Pattern[str] | None  # one of ``ascii_words`` with Hangul after it
    record: re.Pattern[str] | None       # the whole question; None when it is short


def _read_question(question: str) -> _Asked:
    """Read the question for the content probe.

    A text that holds the whole question can be a record of an earlier
    conversation, or the title or FAQ entry of the answer. It has every word of
    the question, so it would always be the best hit. It does not count, and no
    other pack is chosen (``_best_pack``).
    A record can have other text directly before and after the question.
    """
    words = {token: word for token, word in _question_words(question).items() if word not in _ASKING_WORDS}
    written = {token for text in (question, without_particles(question)) for token in _whole_tokens(text)}
    ascii_words = {word for word in words.values() if word.isascii()}
    joined = "|".join(map(re.escape, sorted(ascii_words)))
    pieces = question.lower().rstrip(" \t\r\n?!.").split()
    long_enough = sum(any(map(str.isalnum, piece)) for piece in pieces) >= QUOTED_QUESTION_WORDS
    return _Asked(words, frozenset(words.keys() & written), ascii_words, re.compile(f"(?:{joined})[가-힣]") if ascii_words else None,
                  re.compile(r"\s+".join(map(re.escape, pieces))) if long_enough else None)


def _accumulate(
    asked: _Asked,
    pid: str,
    bm25_hits: list[dict[str, Any]],
    fts_hits: list[dict[str, Any]],
    found: dict[str, dict[frozenset[str], tuple[int, float]]],
    recorded: set[str],
) -> None:
    """``bm25_hits``/``fts_hits`` (원시 결과) 가운데 실제로 ``pid`` 팩에
    속하고 원문(text)이 질의의 낱말과 겹치는 것만 ``found[pid]``에 모은다.
    적중 하나가 덮은 낱말의 집합마다, 질의에 적힌 꼴 그대로인 낱말의 수와 점수가 가장 높은 것 하나를 남긴다.
    여러 적중의 낱말을 합치지 않는다(#1064). 본문의 이름에 조사가 붙었으면 이름으로 센다.
    질의를 그대로 적어 둔 본문과 물음의 꼴을 만드는 말은 세지 않는다. 그런 본문이 있는 팩은 ``recorded``에 적는다.

    substring 스캔이 아니라 토큰 집합 대 토큰 집합 비교다 -- "art"가
    "cartography" 안에서 우연히 잡히는 것과 같은 모양의 오탐을 막는다
    (§4.3). BM25 히트는 top-level ``pack_id``, FTS 히트는
    ``metadata.pack_id``에 소속 팩이 실려 온다.
    """
    # 적중이 만 건을 넘을 수 있으므로 본문은 한 번만 나누고, 더 볼 까닭이 있을 때만 다시 본다.
    words, written, ascii_words, with_hangul, record = asked
    for hit in (*bm25_hits, *fts_hits):
        hit_pid = hit.get("pack_id") or (hit.get("metadata") or {}).get("pack_id")
        text = hit.get("text") or ""
        if hit_pid != pid or not text:
            continue
        lower = text.lower()
        if record is not None and record.search(lower):
            recorded.add(pid)
            continue
        tokens = words.keys() & _WHOLE_TOKEN_RE.findall(lower)
        matched = frozenset(words[token] for token in tokens)
        if with_hangul is not None and not text.isascii() and not ascii_words <= matched and with_hangul.search(lower):
            matched |= {words[token] for token in words.keys() & _WHOLE_TOKEN_RE.findall(without_particles(lower))}
        if matched:
            best = found.setdefault(pid, {})
            as_written = len({words[token] for token in tokens & written} | (matched & ascii_words))
            best[matched] = max(best.get(matched, (0, 0.0)), (as_written, float(hit.get("score") or 0.0)))


def _best_pack(
    found: dict[str, dict[frozenset[str], tuple[int, float]]], n_packs: int, recorded: set[str]
) -> tuple[str, list[str]] | None:
    """Return the pack with the best single hit and the words of that hit, or None when unsure (#1064).

    A word weighs more when fewer candidate packs have it. The hit of a pack
    counts by the weight of its words, then by the number of words that it has
    as the question writes them, then by its search score. "마이크를" can be
    another word than the "마이크로" of the question (#1063). The number of
    hits does not count, so a large pack gets no advantage from its size.

    None means that the evidence does not name one pack. Then the caller
    searches every pack, which still finds the answer, but a wrong pack hides it.
    This is the case when no word is rare, when every candidate has the rarest
    word, or when a hit of another pack has more of the rarest words than the best hit.
    It is also the case when a hit of another pack weighs the same with other words, and
    when another pack is in ``recorded``, because that pack can have the answer.
    The trace gets the first reason that applies, in the order of the code.
    The counts come from the probe hits (``PER_PACK_PROBE_LIMIT``), so they are
    estimates for a pack with more hits.
    """
    if not found:
        decision("selection.best_pack", "question_quoted" if recorded else "no_match")
        return None
    packs_with = Counter(word for hits in found.values() for word in frozenset().union(*hits))
    weight = {word: math.log(1 + n_packs / n) for word, n in packs_with.items()}
    value, _score, best, words = max(
        (math.fsum(weight[word] for word in hit), score, pid, sorted(hit))
        for pid, hits in found.items() for hit, score in hits.items()
    )
    least = min(packs_with.values())
    rarest = {word for word, n in packs_with.items() if n == least}
    others = [hit for pid, hits in found.items() if pid != best for hit in hits]
    if least > max(RARE_WORD_PACKS, n_packs * RARE_WORD_SHARE) or least == n_packs > 1:
        reason = "no_rare_word"
    elif any(len(rarest & hit) > len(rarest.intersection(words)) for hit in others):
        reason = "rarer_words_elsewhere"
    elif any(hit != set(words) and math.isclose(math.fsum(weight[word] for word in hit), value) for hit in others):
        reason = "same_weight_elsewhere"
    elif recorded - {best}:
        reason = "question_quoted"
    else:
        reason = "chosen"
    decision("selection.best_pack", reason)
    return (best, words) if reason == "chosen" else None


def _choose_by_content(
    question: str,
    registry: list[PackInfo],
    hybrid: Any,
    spaces: list[str] | None,
    min_score: float | None = None,
    version: Any = None,
) -> tuple[list[tuple[PackInfo, float, list[str]]], list[str]]:
    """``_choose_by_content_with_warnings`` without the probe warnings."""
    candidates, truncated, _warnings = _choose_by_content_with_warnings(
        question, registry, hybrid, spaces, min_score, version=version
    )
    return candidates, truncated


@observed("selection.content")
def _choose_by_content_with_warnings(
    question: str,
    registry: list[PackInfo],
    hybrid: Any,
    spaces: list[str] | None,
    min_score: float | None = None,
    version: Any = None,
) -> tuple[list[tuple[PackInfo, float, list[str]]], list[str], list[str]]:
    """``choose_packs``가 빈 리스트를 낸 뒤에만 호출되는 콘텐츠 폴백.

    팩별로 개별 조회한다(§4.2) -- 전역 한 번 조회는 작은 팩의 히트가 큰
    팩에 밀려 사라지는 문제(§7 항목6)가 있다. FTS 는 문서 저장소가
    ``keyword_search_per_pack`` 을 지원하면(#437) 한 번의 호출로 팩별 상위 N 을
    받는다. 그 점수는 후보 팩 전체의 통계 하나로 계산한다(#814, 범위 밖 원문과
    무관). 지원하지 않거나 호출이 실패하면 팩별 호출 루프로 돌아가고, 그 경로는
    팩 하나의 통계를 써 점수 척도가 다르다. 반환값은
    ``(candidates, truncated_packs)``: ``truncated_packs``는 히트 수가
    ``PER_PACK_PROBE_LIMIT``에 닿아 그 팩의 실제 매치가 더 있을 수 있음을
    관측용으로 알리는 목록이다(§7 항목9, 선택 결과 자체에는 영향 없음).
    셋째 값은 BM25 탐침이 낸 경고다. ``BM25 coverage`` 접두 경고는 색인이 불완전하다는
    뜻이고(#541), ``BM25 latency over budget`` 접두 경고는 탐침이 예산을 넘었다는
    뜻이다(#569). ``PROBE_FAILED_PREFIX`` 경고는 탐침이 실행하다 실패했다는 뜻이고 어느 단계인지와
    수만 적는다(#1128). 호출자는 세 종류를 가려 응답에 남긴다.

    ``version``(#810 HS1, 6.6절)은 호출에서 한 번 해석한 좌표다. 모든 탐침과 팩별 대체 루프가
    같은 좌표를 받는다. 그래서 만료 판본만 맞는 팩이 탐침 점수로 선택되지 않는다. ``None``이면 탐침
    호출에 인자를 더하지 않는다.

    선택은 ``_best_pack``이 한다(#1064). 팩마다 가장 잘 맞은 적중 하나로 견주고,
    확신이 없으면 빈 목록을 낸다. ``matched``는 그 적중이 덮은 낱말이다. 반환 점수는 실제 BM25 점수가 아니라 문턱값
    그 자체다(§4.4) -- score_pack()의 가산 점수와 척도가 달라 비교 불가능
    하므로, "문턱을 넘었다"는 사실만 표현한다(§7 항목12: 문턱을 바꾸면 이
    보고 점수도 그 값을 따른다).
    """
    if not registry or hybrid is None:
        return [], [], []
    vkw: dict[str, Any] = {"version": version} if version is not None else {}
    threshold = _env_min_score() if min_score is None else float(min_score)

    asked = _read_question(question)
    found: dict[str, dict[frozenset[str], tuple[int, float]]] = {}
    recorded: set[str] = set()
    truncated_packs: list[str] = []
    # #437: FTS 는 가능하면 한 번의 MATCH 로 팩별 상위 N 을 받는다. 지원하지
    # 않는 백엔드나 호출 실패(None)는 종전 팩별 루프로 돌아간다.
    fts_by_pack: dict[str, list[dict[str, Any]]] | None = None
    per_pack_fts = getattr(hybrid, "_fts_search_per_pack", None)
    # #1128: 한꺼번에 찾는 길이 실행하다 실패하면 팩별 루프의 점수가 달라 고른 팩도 달라질 수 있다.
    whole_failed: set[str] = set()
    if per_pack_fts is not None:
        try:
            result = per_pack_fts(  # noqa: SLF001 (내부 프로브 전용 호출)
                question,
                spaces,
                PER_PACK_PROBE_LIMIT,
                pack_ids=[p.pack_id for p in registry],
                **vkw,
            )
        except LegFailedError:
            result = None
            whole_failed.add("FTS")
        if isinstance(result, dict):
            fts_by_pack = result
    # #411: BM25 도 같은 방식이다. 팩마다 _bm25_search 를 부르면 호출마다
    # 지문 확인(전 테이블 COUNT)이 돈다. 지원하는 hybrid 는 한 번 확인하고
    # 고정한 상태로 팩별 결과를 낸다. None 이면 팩별 루프로 돌아간다.
    bm25_by_pack: dict[str, list[dict[str, Any]]] | None = None
    probe_warnings: list[str] = []
    per_pack_bm25_w = getattr(hybrid, "_bm25_search_per_pack_with_warnings", None)
    per_pack_bm25 = getattr(hybrid, "_bm25_search_per_pack", None)
    if callable(per_pack_bm25_w):
        result_w = per_pack_bm25_w(  # noqa: SLF001 (내부 프로브 전용 호출)
            question,
            spaces,
            PER_PACK_PROBE_LIMIT,
            pack_ids=[p.pack_id for p in registry],
            **vkw,
        )
        if isinstance(result_w, tuple) and len(result_w) == 2:
            if isinstance(result_w[0], dict):
                bm25_by_pack = result_w[0]
            if isinstance(result_w[1], list):
                probe_warnings = [w for w in result_w[1] if isinstance(w, str) and w != BM25_FAILED]
                if BM25_FAILED in result_w[1]:
                    whole_failed.add("BM25")
    elif per_pack_bm25 is not None:
        result = per_pack_bm25(  # noqa: SLF001 (내부 프로브 전용 호출)
            question,
            spaces,
            PER_PACK_PROBE_LIMIT,
            pack_ids=[p.pack_id for p in registry],
            **vkw,
        )
        if isinstance(result, dict):
            bm25_by_pack = result
    decision("selection.dispatch", "batch_bm25" if bm25_by_pack is not None else "fallback_bm25")
    decision("selection.dispatch", "batch_fts" if fts_by_pack is not None else "fallback_fts")
    failed = {"BM25": 0, "FTS": 0}  # The packs that the loop could not search.
    for pid in (p.pack_id for p in registry):
        if bm25_by_pack is not None:
            bm25_hits = bm25_by_pack.get(pid, [])
        else:
            with span("selection.fallback_bm25"):
                try:
                    bm25_hits = hybrid._bm25_search(  # noqa: SLF001 — 내부 프로브 전용 호출
                        question, spaces, PER_PACK_PROBE_LIMIT, pack_ids=[pid], **vkw
                    )
                except LegFailedError:
                    bm25_hits = []
                    failed["BM25"] += 1
        if fts_by_pack is not None:
            fts_hits = fts_by_pack.get(pid, [])
        else:
            with span("selection.fallback_fts"):
                try:
                    fts_hits = hybrid._fts_search(  # noqa: SLF001 (내부 프로브 전용 호출)
                        question, spaces, PER_PACK_PROBE_LIMIT, pack_ids=[pid], **vkw
                    )
                except LegFailedError:
                    fts_hits = []
                    failed["FTS"] += 1
        if len(bm25_hits) >= PER_PACK_PROBE_LIMIT or len(fts_hits) >= PER_PACK_PROBE_LIMIT:
            truncated_packs.append(pid)
        _accumulate(asked, pid, bm25_hits, fts_hits, found, recorded)

    for leg, count in failed.items():
        if count:
            probe_warnings.append(f"{PROBE_FAILED_PREFIX}{leg} for {count} of {len(registry)} packs")
        elif leg in whole_failed:
            probe_warnings.append(f"{PROBE_FAILED_PREFIX}{leg} over all packs at once")
    best = _best_pack(found, len(registry), recorded)
    if best is None:
        return [], truncated_packs, probe_warnings

    best_pid, words = best
    pack = next(p for p in registry if p.pack_id == best_pid)
    return [(pack, threshold, words)], truncated_packs, probe_warnings


def build_candidate_registry(
    sql_rows: list[dict[str, Any]], fs_packs: list[PackInfo]
) -> list[PackInfo]:
    """Merge SQL ``packs`` rows with filesystem manifest data into ``PackInfo``.

    #397: the SQL rows define the candidate scope. A pack_id that exists
    only in a filesystem manifest, with no matching SQL row, does not enter
    the returned list -- the SQL ``packs`` table is the read-scope authority
    (#143), so admitting a manifest-only pack here would open a path around
    that scope. ``title``/``description`` come from the SQL row when it has
    a value (a title equal to the pack_id is none, #1119); the manifest fills
    them only when the SQL row does not, since ``pack_publish`` keeps the SQL row current while the
    manifest is a load-time snapshot. Every other field
    (``source_label``, ``source_url``, ``keywords``, ``tags``, ``counts``,
    ``path``, ``manifest_path``) is manifest-only data with no SQL
    equivalent, so it is copied over whenever a manifest for the same
    pack_id exists and left at the ``PackInfo`` default otherwise.
    """
    fs_by_id = {p.pack_id: p for p in fs_packs}
    registry: list[PackInfo] = []
    for row in sql_rows:
        pack_id = row["pack_id"]
        fs = fs_by_id.get(pack_id)
        title = registry_title(row) or (fs.title.strip() if fs else "")
        description = row.get("description") or (fs.description if fs else "") or ""
        registry.append(
            PackInfo(
                pack_id=pack_id,
                title=title,
                description=description,
                version=fs.version if fs else "",
                source_label=fs.source_label if fs else None,
                source_url=fs.source_url if fs else None,
                path=fs.path if fs else Path(),
                manifest_path=fs.manifest_path if fs else Path(),
                counts=dict(fs.counts) if fs else {},
                keywords=list(fs.keywords) if fs else [],
                tags=list(fs.tags) if fs else [],
                raw=dict(fs.raw) if fs else {},
                id_is_title=bool((row.get("title") or "").strip()) and not registry_title(row),
            )
        )
    return registry


def _fill_from_anchors(registry: list[PackInfo], graph: Any) -> list[PackInfo]:
    """Fill an empty title or description from the pack's anchor node.

    Only packs that still miss a text are read, in one store call. If the call
    fails, no anchor text is used and the packs keep the texts they have.
    """
    missing = [p.pack_id for p in registry if not (p.title and p.description)]
    if not missing or graph is None or not getattr(graph, "available", False):
        return registry
    try:
        texts = graph.pack_anchor_texts(missing)
        filled = []
        for pack in registry:
            if pack.pack_id in texts:
                title, description = texts[pack.pack_id]
                pack = replace(
                    pack, title=pack.title or title, description=pack.description or description
                )
            filled.append(pack)
    except Exception as exc:  # noqa: BLE001 -- the anchor is an optional text source
        logger.warning("pack anchor read failed; scoring without anchor texts: %s", exc)
        return registry
    return filled


def load_candidates(
    sql_rows: list[dict[str, Any]], local_data_dir: str | Path, graph: Any = None
) -> list[PackInfo]:
    """The packs that ``content_pack_list(query=...)`` and auto-pack score (#91).

    ``sql_rows`` is the candidate scope. An empty title or description comes
    from the manifest, then from the anchor node in ``graph``. A failed
    manifest scan or anchor read removes only that source.
    """
    try:
        fs_packs = load_pack_registry(local_data_dir)
    except Exception as exc:  # noqa: BLE001 -- the manifest only enriches the rows (#397)
        logger.error("pack manifest scan failed: %s", exc, exc_info=True)
        fs_packs = []
    return _fill_from_anchors(build_candidate_registry(sql_rows, fs_packs), graph)


def candidate_titles(
    sql_rows: list[dict[str, Any]], local_data_dir: str | Path, graph: Any = None,
    candidates: list[PackInfo] | None = None,
) -> dict[str, str]:
    """``{pack_id: title}`` that every pack list shows (#1119).

    The title is the one that the search scores: the registry, the manifest, then the anchor node.
    A pack without a title shows its id. ``candidates`` is the result of ``load_candidates`` for
    these rows when the caller has it. Else only the packs without a title in the registry read the
    manifests and the graph.
    """
    titles = {row["pack_id"]: registry_title(row) for row in sql_rows}
    untitled = [row for row in sql_rows if not titles[row["pack_id"]]]
    if untitled and candidates is None:
        candidates = load_candidates(untitled, local_data_dir, graph)
    titles |= {pack.pack_id: pack.title.strip() for pack in candidates or []}
    return {pack_id: title or pack_id for pack_id, title in titles.items()}


# ---------------------------------------------------------------------------
# Optional in-memory cache for long-running processes (MCP)
# ---------------------------------------------------------------------------


class PackRegistryCache:
    """Mtime-aware lazy cache of pack registry.

    Designed for long-running processes (MCP server). CLI callers should
    use ``load_pack_registry`` directly so they always observe the latest
    manifest.
    """

    def __init__(self, local_data_dir: str | Path) -> None:
        self._local_data_dir = Path(local_data_dir)
        self._packs: list[PackInfo] = []
        self._mtime: float = -1.0
        self._lock = threading.Lock()

    def _packs_dir_mtime(self) -> float:
        root = self._local_data_dir / "packs"
        if not root.is_dir():
            return -1.0
        latest = root.stat().st_mtime
        for entry in root.iterdir():
            if entry.is_dir():
                try:
                    latest = max(latest, entry.stat().st_mtime)
                    manifest = entry / "stage" / "manifest.json"
                    if manifest.is_file():
                        latest = max(latest, manifest.stat().st_mtime)
                except OSError:
                    pass
        return latest

    def packs(self) -> list[PackInfo]:
        with self._lock:
            mtime = self._packs_dir_mtime()
            if mtime != self._mtime:
                self._packs = load_pack_registry(self._local_data_dir)
                self._mtime = mtime
            return list(self._packs)
