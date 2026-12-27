"""
Pack registry — scans ``<local_data_dir>/packs/*/stage/manifest.json`` and
scores packs against a question for ``content_pack_list``.

Public API:
    load_pack_registry(local_data_dir)
    get_pack(local_data_dir, pack_id)
    score_pack(question, pack)
    score_packs(question, packs)
    build_candidate_registry(sql_rows, fs_packs)
    load_candidates(sql_rows, local_data_dir, graph)
    candidate_titles(sql_rows, local_data_dir, graph)
    shown_texts(sql_row, local_data_dir, graph)

The score is deterministic and keyword-based (no LLM). ``auto_pack`` does not use
it: the search results choose that pack (#1205, ``query._vote``).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import unicodedata
from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from opencrab.ontology.text_cues import (
    can_follow,
    question_words,
    without_particles,
    words_and_names,
)
from opencrab.pack.ownership import registry_title

logger = logging.getLogger(__name__)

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
    # The lists show the pack id as the title, or the first title that the registry and the manifest hold is
    # the pack id (#1119, #1134). ``title`` is then the one of a later source, or "". ``score_pack`` counts
    # the words of the id as title words.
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


def _pack_words(pack: PackInfo, description: bool = True) -> set[str]:
    """The words of a pack that a word of the question can match (the gate of ``score_pack``)."""
    # #400: pack_id/title/description/source_label 네 필드는 기존 _tokens()
    # (fragment 포함)와 신규 _whole_tokens()(길이 무관)의 합집합을 쓴다 —
    # _tokens()만으로는 1글자 리터럴 매치가 막히고, _whole_tokens()만으로는
    # "직업분포" 같은 붙여쓴 복합어가 "직업 분포" 공백 질의와 게이트에서 못
    # 만난다. keywords/tags 는 원래부터 자유 텍스트가 아니라 태그이므로
    # 토큰화하지 않고 원문을 소문자로만 바꿔 그대로 쓴다.
    texts = (pack.pack_id, pack.title, pack.description if description else "", pack.source_label or "")
    return set().union(*(_tokens(text) | _whole_tokens(text) for text in texts),
                       (word.lower() for word in (*pack.keywords, *pack.tags)))


# A word between characters that are not a letter, a digit or a mark on a letter. ``_WHOLE_TOKEN_RE`` also ends a word
# before a full-width letter or a Chinese character.
_FULL_WORD_RE = re.compile(r"(?:[^\W_][\u0300-\u036f]*)+")


def _joined_words(words: Iterable[str], text: str) -> set[str]:
    """The ``words`` that whole words of ``text`` make without the spaces between them (#1298).

    The last word can have particles: "별자리 이야기" and "별자리이야기를" hold "별자리이야기". "하늘 길" does not
    hold "늘길", and "서울시 청소년" does not hold "서울시청". A word of one or two letters is not looked for:
    ``_tokens`` has the fragments of two and three letters.
    """
    pieces = text.lower().split()
    joined = "".join(pieces)
    held = {word for word in words if len(word) >= 3 and word in joined}
    if not held:
        return held
    starts, ends, offset = [], [], 0  # The places in ``joined`` where a word of ``text`` starts and ends.
    for piece in pieces:
        for match in _FULL_WORD_RE.finditer(piece):
            starts.append(offset + match.start())
            ends.append(offset + match.end())
        offset += len(piece)

    def whole(word: str) -> bool:
        at = joined.find(word)
        while at >= 0:
            start = bisect_left(starts, at)
            if start < len(starts) and starts[start] == at:
                after = at + len(word)
                if can_follow(word, joined[after:ends[bisect_left(ends, after)]]):
                    return True
                start += 1
            at = joined.find(word, starts[start]) if start < len(starts) else -1
        return False

    return set(filter(whole, held))


def _written(words: set[str], text: str) -> set[str]:
    """The ``words`` that ``text`` holds as they are, with no space inside and no particle."""
    return words.intersection(_FULL_WORD_RE.findall(text.lower())) if words else words


def _named_texts(question: str, pack: PackInfo) -> list[tuple[float, str, str]]:
    """``(points, mark, text)`` of the id, the title and the source label that the question holds whole."""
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
    label = pack.source_label or ""
    return [entry for held, entry in (
        (_phrase_tokens_in_order(_ordered_whole_tokens(pack.pack_id), q_whole_seq), (100.0, f"pack_id:{pack.pack_id}", pack.pack_id)),
        (_phrase_at_boundary(pack.title.strip().lower(), question.lower()), (50.0, "title", pack.title)),
        (_phrase_tokens_in_order(_ordered_whole_tokens(label), q_whole_seq), (30.0, f"source:{label}", label)),
    ) if held]


def score_pack(question: str, pack: PackInfo) -> tuple[float, list[str]]:
    """Deterministic keyword score of one pack against ``question``.

    ``content_pack_list(query=...)`` ranks packs with it, through ``score_packs``.
    """
    # content_pack_list cleans lone surrogates before this call. Another caller may not (#91).
    question = (question or "").encode("utf-8", "replace").decode("utf-8")
    q_lower = question.lower()
    if not q_lower:
        return 0.0, []

    q_whole = _whole_tokens(question)
    # #406: 약한 겹침 가점(title/description/keywords/tags) 네 곳의 질의
    # 집합은 whole-token 중 길이 2 이상만 쓴다. query n-gram 조각은
    # 애초에 q_whole에 없으므로 "한의학 경락"의 "의학"/"한의"가 무관 팩을
    # top-1로 밀어 올리지 못한다. 한 글자 token을 이 약한 가점에 넣으면
    # "고혈압 혈 맥"의 무관 keyword/tag 팩이 작은 token을 합산해 정답을
    # 밀어낸다. gate와 pack_id/title/source_label의 정확 identity bonus는
    # q_whole을 그대로 쓰므로 단일 글자 매치를 보존한다. mixed-script whole
    # token은 길이만 충족하면 이 집합에 남는다.
    q_long = {token for token in q_whole if len(token) >= 2}

    # #1298: the words that the title and the description hold without their spaces.
    full = q_long.intersection(_FULL_WORD_RE.findall(q_lower))
    in_title, in_description = _joined_words(full, pack.title), _joined_words(full, pack.description)

    # #400: 게이트 — 질의의 whole 토큰이 팩 어딘가에 리터럴로 존재하는가. #1298: 빈칸을 뺀 글에 있어도 된다.
    if not in_title and not in_description and q_whole.isdisjoint(_pack_words(pack)):
        return 0.0, []

    named = _named_texts(question, pack)
    score = sum((points for points, _mark, _text in named), 0.0)
    matched = [mark for _points, mark, _text in named]

    # ``_tokens`` cuts a word of letters and digits ("제3조"), so such a word that is written alike comes from the second set.
    places = (
        (5.0, _tokens(pack.title) | _written(in_title, pack.title) | (_tokens(pack.pack_id) if pack.id_is_title else set())),
        (3.0, _tokens(pack.description) | _written(in_description, pack.description)),
        (5.0, {word.lower() for word in pack.keywords}),
        (4.0, {word.lower() for word in pack.tags}),
    )
    for points, words in places:
        overlap = sorted(q_long & words)
        score += points * len(overlap)
        matched.extend(overlap)
    for word in sorted(in_title | in_description):  # Below the word as it is written, and only what it did not get above.
        score += max((4.5 if word in in_title else 2.5) - sum(points for points, words in places if word in words), 0.0)
        matched.append(word)

    counted = in_title.union(in_description, *(words for _points, words in places), *(_tokens(text) for _points, _mark, text in named))
    # #1153: a word that only the id holds finds the pack, below a word of any other text.
    overlap_id = (q_long & _tokens(pack.pack_id)) - counted
    if overlap_id:
        score += 1.0 * len(overlap_id)
        matched.extend(sorted(overlap_id))

    # De-duplicate matched keys while preserving order
    seen: set[str] = set()
    unique_matched: list[str] = []
    for item in matched:
        if item not in seen:
            seen.add(item)
            unique_matched.append(item)
    return score, unique_matched


def _letters(text: str) -> set[str]:
    """The names of one letter. The end of "what's" is a part of the word, and "I" is a pronoun."""
    words = _FULL_WORD_RE.findall(re.sub(r"(?<=[a-z])['’][a-z]+", "", text.lower()))
    return {word for word in words if len(word) == 1 and word.isalpha() and word != "i"} & _whole_tokens(text)


def _score_letters(question: str, pack: PackInfo) -> tuple[float, list[str]]:
    """The score of the one-letter words that are names in ``pack``, always below a score of ``score_pack`` (#1298).

    ``score_pack`` does not count such words, because their sum put a wrong pack first (#406).
    """
    names = _letters(f"{pack.title} {pack.pack_id if pack.id_is_title else ''}")
    names.update(word.lower() for word in (*pack.keywords, *pack.tags))
    letters = sorted(_letters(question) & names)
    return min(len(letters), 9) / 10, letters


def _known_words(question: str, packs: list[PackInfo]) -> tuple[str, str]:
    """``question`` with the particle off each Hangul word that no pack has as a name (#1153).

    "농장을" becomes "농장" when a pack holds "농장". The longest reading that a pack holds wins. A word in the
    id, the title, the source label, a keyword or a tag of a pack stays, so "고양이" does not become "고양" next
    to a pack with that title. A description is prose with particles, so a word that only it holds does not stay.
    The second reading also takes a stem that a title or a description holds only without its spaces (#1298).
    """
    # A name has one stem. ``score_packs`` takes the particle off it by another rule (#1062).
    # The words of a pack end at "_", so the words of the question do too.
    readings = [word.stems if len(word.stems) > 1 else () for word in question_words(question.replace("_", " "))]
    if not any(readings):
        return question, question
    known = set().union(*map(_pack_words, packs))
    names = set().union(*(_pack_words(pack, description=False) for pack in packs))
    stems = {stem.lower() for reading in readings for stem in reading[1:]}
    spaced = set().union(*(_joined_words(stems, text) for pack in packs for text in (pack.title, pack.description)))

    def read(*groups: set[str]) -> str:
        each = iter(readings)

        def stem_of(match: re.Match[str]) -> str:
            word, reading = match.group(), next(each)
            if word.lower() in names:
                return word
            return next((stem for group in groups for stem in reading[1:] if stem.lower() in group), word)

        return re.sub(r"[^\W_]+", stem_of, question)

    return read(known), read(known, spaced)


def score_packs(question: str, packs: list[PackInfo]) -> list[tuple[PackInfo, float, list[str]]]:
    """Score ``packs`` with ``score_pack`` and return the ones above 0, best first.

    Packs with equal scores are in ``pack_id`` order.

    #1062: a question with particles after its names ("ZX90R에서") is also
    scored without them, and each pack keeps its better score. This does not
    happen when the question names a pack that has such a word in its own name:
    in "AI와 건강" the particle is a part of the title, and a pack "AI" must not win.
    The question without the particles of its Hangul words (``_known_words``, #1153) is one more reading.
    A pack that no reading finds can still match by a name of one letter (``_score_letters``, #1298).
    """
    question = unicodedata.normalize("NFC", question or "")
    known, spaced = _known_words(question, packs)
    asked = [question, known]
    joined = {part for token, name in words_and_names(question) if name for part in _ordered_whole_tokens(token)[-1:]}
    # #1298: ``spaced`` only adds a reading. It does not decide here, so no pack loses a reading that it had.
    particle_off = joined and not any(
        joined & _whole_tokens(text) for one in asked for pack in packs for _points, _mark, text in _named_texts(one, pack)
    )
    asked.append(spaced)
    if particle_off:
        asked += list(map(without_particles, asked))
    readings = list(dict.fromkeys(asked))
    scored = [(pack, *max((score_pack(one, pack) for one in readings), key=lambda found: found[0])) for pack in packs]
    scored = [entry if entry[1] else (entry[0], *_score_letters(question, entry[0])) for entry in scored]
    return sorted((entry for entry in scored if entry[1] > 0.0), key=lambda e: (-e[1], e[0].pack_id))


def build_candidate_registry(
    sql_rows: list[dict[str, Any]], fs_packs: list[PackInfo]
) -> list[PackInfo]:
    """Merge SQL ``packs`` rows with filesystem manifest data into ``PackInfo``.

    #397: the SQL rows define the candidate scope. A pack_id that exists
    only in a filesystem manifest, with no matching SQL row, does not enter
    the returned list -- the SQL ``packs`` table is the read-scope authority
    (#143), so admitting a manifest-only pack here would open a path around
    that scope. ``title``/``description`` come from the SQL row when it has
    a value (a title equal to the pack_id is none, also in the manifest, #1119 and #1134); the manifest fills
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
        in_row = registry_title(row)
        in_manifest = registry_title({"pack_id": pack_id, "title": fs.title}) if fs else ""
        held = (row.get("title"), fs.title if fs else "")
        description = row.get("description") or (fs.description if fs else "") or ""
        registry.append(
            PackInfo(
                pack_id=pack_id,
                title=in_row or in_manifest,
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
                id_is_title=not in_row and pack_id in [(title or "").strip() for title in held],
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
    """The packs that ``content_pack_list(query=...)`` scores (#91).

    ``sql_rows`` is the candidate scope. An empty title or description comes
    from the manifest, then from the anchor node in ``graph``. A failed
    manifest scan or anchor read removes only that source.
    """
    try:
        fs_packs = load_pack_registry(local_data_dir)
    except Exception as exc:  # noqa: BLE001 -- the manifest only enriches the rows (#397)
        logger.error("pack manifest scan failed: %s", exc, exc_info=True)
        fs_packs = []
    packs = _fill_from_anchors(build_candidate_registry(sql_rows, fs_packs), graph)
    # The anchor can hold the id as the title too. A pack that has no title now shows its id (#1134).
    titles = [registry_title({"pack_id": pack.pack_id, "title": pack.title}) for pack in packs]
    return [replace(pack, title=title, id_is_title=pack.id_is_title or not title)
            for pack, title in zip(packs, titles, strict=True)]


def shown_texts(sql_row: dict[str, Any], local_data_dir: str | Path, graph: Any = None) -> tuple[str, str]:
    """The title and the description that the lists take for one registry row, each "" when no source has it.

    The title is never the pack id (#1134): the caller gives the texts to a pack with another id.
    """
    title, description = registry_title(sql_row), sql_row.get("description") or ""
    if not (title and description):
        [pack] = load_candidates([sql_row], local_data_dir, graph)
        title, description = pack.title, pack.description
    return title, description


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
