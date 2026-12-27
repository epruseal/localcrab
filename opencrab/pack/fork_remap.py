"""`pack_fork`(#201)의 결정적 id 재매핑 — 순수 함수만, I/O·스토어 접근 없음.

**이 모듈은 fork용 정체성 변환 계층이다.** 그래프와 벡터의 콘텐츠 id는 전역
유일하므로 fork는 원본과 같은 id로 콘텐츠를 복사할 수 없다. 같은 id를 쓰면
그래프의 global-key upsert와 벡터의 global slot이 원본을 덮거나 충돌한다. 그래서
fork 호출마다 하나의 salt로 모든 콘텐츠 id를 결정적으로 재매핑한다. 앵커도 원본과
다른 노드로 생성되므로 매핑에 포함하되 복사 대상에서는 제외한다.

스토어에 쓰기 전 순수 변환 단계에서만 쓰인다. 여기 있는 어떤 함수도 DB·그래프·
벡터 스토어를 만지지 않는다 — 그래야 `pack_fork` 오케스트레이터(`fork.py`)가
검증(§5-1 preflight)과 부작용(§5-3 쓰기)을 분리해 부를 수 있고, 이 모듈 자체는
스토어 없이 단위 테스트할 수 있다.

## 재매핑 규칙 (설계 §4-A, 정본)

1. 콘텐츠 id(`node_id`/`source_id`)는 `{old}{REMAP_SEP}{salt}` 로 재매핑한다.
   salt 는 fork 호출당 하나(:func:`new_salt`). pack_id 를 접미사로 쓰지 않는다 —
   salt 는 고정 12-hex 라 `packs.pack_id VARCHAR(256)` 길이 예산 문제를 애초에
   만들지 않는다. 예외로, 도구가 원본의 팩 id로 만든 글의 id는 앞의 팩 id도 사본의
   것으로 바꾼다(:func:`rename_own_texts`, #1232).

2. **원본 앵커는 복사하지 않는다.** :func:`build_mapping` 이 넣는
   `mapping[src_anchor] = dst_anchor` 항목은 **엣지 끝점 재지정 전용**이다.
   앵커 노드 자체와 그 벡터는 앵커 생성 경로(`add_node(..., pack_anchor=True)`)가
   새로 만든다. **호출자가 이 매핑 항목을 "앵커를 복사하라"는 뜻으로 읽고
   `mapping[src_anchor]` 를 새 노드 id 로 써서 앵커를 한 번 더 쓰면, 벡터
   임포트에서 같은 id 로 두 번째 ADD 가 걸려 배치 전체가 거부된다**(sqlite-vec 은
   트랜잭션 롤백, pgvector 는 IntegrityError) — 새
   앵커는 제목·설명이 달라 원본 앵커 벡터를 재사용하는 것도 의미상 틀리다.

3. 참조 키 재작성(H3). 순회 도메인은 **최상위 scalar `str` 값**으로 못박는다 —
   재작성 규칙과 사후 검증 술어가 같은 도메인을 봐야 하기 때문이다(그렇지 않으면
   `metadata["refs"] = {"node_id": old}` 같은 중첩 참조를 규칙은 못 고치고
   사후 검증만 잡아, 원본 데이터 형상이 영구 `partial` 을 유발한다).
   `REFERENCE_KEYS` 각각에 대해 그 값이 `str` 일 때만 순서대로:
   - 매핑의 키에 있으면 매핑값으로 치환
   - `src_pack` 과 같으면 `dst_pack` 으로 치환(`source` 는 빌더가 pack_id 를
     넣는 자리다)
   - 둘 다 아니면 그대로 둔다(원본에서 이미 팩 밖을 가리키던 참조를 새로
     만들어 낼 근거가 없다)

   **앞의 두 갈래가 서로소라는 것은 호출자가 세우는 전제다**(설계 §14). 콘텐츠
   id 하나가 `src_pack` 문자열과 같으면 그것이 매핑 키가 되어 두 갈래가 같은
   값에 걸리고, 그때는 어느 순서도 옳지 않다 — 첫 갈래를 앞에 두면 pack 태그
   자리가 재매핑 id 를 받고, 뒤에 두면 그 노드를 가리키던 진짜 참조가 팩 id 를
   받는다. 사후 검증(H4)은 둘 중 어느 쪽도 못 본다(쓰인 값이 매핑의 **값**이라
   "매핑 키가 남았다"에도 "`src_pack` 이 남았다"에도 안 걸린다). 그래서
   `pack_fork` 의 preflight 가 그런 팩을 아예 거부하고(§5-1 step 6c), 목적지
   쪽 짝은 예약 직후에 본다(step 10). 그 두 가드가 이 규칙의 전제조건이다.
   값이 `dict`/`list` 면 재귀하지 않고 그대로 둔다(pgvector 는 중첩 JSON
   metadata 를 그대로 보존하므로 실제로 도달 가능한 형상이다). 합성
   문자열(`"node:" + old_id`)은 값 전체가 매핑 키와 같지 않으므로 세 번째
   갈래로 떨어진다. 부분 문자열 치환은 무관한 값을 훼손할 수 있어(흔한
   접두어면 오탐이 확실하다) 하지 않는다.

   바꾸지 못하고 남은 옛 id 는 이 규칙과 따로 :func:`leftover_ids` 가 센다(#1171).
   노드와 엣지의 모든 속성을 목록과 객체의 안까지 보고, 값 전체가 원본의 노드나
   원문의 옛 id 와 같은 것만 센다. 팩 밖의 참조와 합성 문자열은 세지 않는다.

4. **`pack_id` 는 재작성한다.** `validate_import_records`(#200)는
   "absent/equal → assign, present and different → reject" 이고
   `export_pack_vectors` 는 모든 record 에 `pack_id=src` 를 달아 내보내므로,
   재작성하지 않으면 record 0 에서 전량 거부된다. `remap_vector_metadata` 가
   무조건 `dst_pack` 으로 덮는다(원본 값을 보고 분기하지 않는다 — 잘못 태깅된
   record 를 거를지 말지는 오케스트레이터의 preflight 분류(§5-1-6b,
   `skipped.vector_mistagged`) 몫이고, 이 함수는 그 판정이 끝난 record 만
   받는다는 전제로 순수 변환만 한다).

5. **소유 키 재작성.** `OWNER_KEYS`(`user_id`/`owner_id`)가 metadata 에 있으면
   forker 의 `owner_id` 로 치환한다. `write_source` 가 스탬프한 `user_id` 가
   벡터 metadata 까지 실려 가므로, 재작성하지 않으면 사본 벡터가 원 소유자
   id 를 영구 보유한다. **사후 검증 술어(H4)는 이 결함을 잡지 못한다** —
   owner 값은 매핑의 키가 아니므로 "매핑 키가 안 남아 있다"는 검사로는 안
   보인다. 이 규칙을 빠뜨려도 죽는 유일한 안전장치가 `tests/test_fork_remap.py`
   의 역-변이 테스트다.

6. **구조적 엣지 끝점도 재매핑 대상이다.** `add_edge` 는 `from_id`/`to_id` 를
   properties 가 아니라 별도 구조 필드로 받는다. properties 만 훑는
   :func:`remap_props` 는 이 둘을 보지 못하므로, 호출자(`fork.py`)가
   `build_mapping` 이 돌려준 매핑 dict 를 `from_id`/`to_id` 에 **직접**
   적용해야 한다(별도 헬퍼 없음 — 매핑은 노드 id 공간 전체를 이미 담고 있다).
"""

from __future__ import annotations

import re
import secrets
from collections import Counter
from collections.abc import Container, Iterable, Mapping
from typing import Any

from opencrab.common.provenance import ADDRESS_NAMES
from opencrab.grammar.causal import EVIDENCE_IDS, evidence_ids

# 12 hex 문자(6 bytes). 콘텐츠 id 재매핑 접미사로 쓰기에 충분히 짧아 pack_id 를
# salt 로 쓸 때 생기는 VARCHAR(256) 길이 예산 문제를 만들지 않는다(§3, 코멘트 7항).
FORK_SALT_BYTES = 6

# 원본 id 와 salt 를 잇는 구분자. `~` 는 pack_id/node_id 어느 쪽 alphabet 에도
# 관례적으로 쓰이지 않아 재매핑된 id 와 원본 id 를 눈으로도 구분할 수 있다.
REMAP_SEP = "~"

# 노드 id 길이의 상한. 앞 판은 노드 id 를 등록부(`ontology_nodes`)의 VARCHAR(256) 열에도
# 썼다. 지금은 쓰지 않지만(#635), 앞 판으로 되돌려도 그 판이 이 id 를 쓸 수 있어야 하므로
# 값을 그대로 둔다(#1209). PostgreSQL 색인 키의 길이 한계보다도 훨씬 작다. 이 상수는
# fork.py 의 노드 길이 검사와 source_writer.py 의 노드화 예산이 같은 근거를
# 쓰도록 여기 한 곳에 둔다 — 두 곳에 256 을 따로 적으면 언젠가 갈린다.
NODE_ID_COLUMN_LIMIT = 256

# 소스를 그래프 노드로 만들 수 있는 id 길이의 상한(issue #74). fork 는 콘텐츠
# id 에 `{REMAP_SEP}{salt}` 를 붙이므로, 지금 딱 맞는 id 도 한 번 fork 하면
# 상한을 넘긴다. 그래서 이 예산은 상한 그대로가 아니라 **재매핑 뒤에도 들어가는 크기**다.
#
# 이 예산을 넘는 source_id 에는 노드를 새로 만들지 않는다. source_id 는 doc
# 스토어의 text 열과 벡터의 TEXT id 에 닿을 뿐 길이 제약이 없고(그래서
# tests/test_pack_fork.py 의 T77 이 "장문 source-only id 를 가진 팩의 fork 는
# 거절되면 안 된다"를 계약으로 고정한다), 무조건 노드로 만들면 그 계약이
# 깨진다. 상수 대신 `remap_id` 의 실제 형상에서 파생시켜, 재매핑 모양이 바뀌면
# 이 경계도 함께 움직이게 한다.
SOURCE_NODE_ID_BUDGET = NODE_ID_COLUMN_LIMIT - len(REMAP_SEP) - FORK_SALT_BYTES * 2

# 규칙 3 의 순회 도메인(정본). node/edge properties, doc 소스 행, 벡터 metadata
# 전부에서 같은 다섯 키만 바꾼다. 이 밖의 키(`parent_id` 등)는 설계상 보장 범위
# 밖이라 그대로 두고, `leftover_ids` 가 세어 알린다(§4-A "보장 범위의 명시적 한계").
REFERENCE_KEYS = ("node_id", "source_id", "document_id", "source", "id")

# 규칙 5 의 소유 키. 벡터 metadata 에서만 재작성한다 — 그래프/doc 소유권은
# `write_gate.stamp()` 가 쓰기 시점에 이미 forker 값으로 찍으므로 여기서
# 다시 만질 필요가 없다(source/node properties 는 이 목록의 대상이 아니다).
OWNER_KEYS = ("user_id", "owner_id")

# 저장소가 따로 적는 신원 필드. 옛 행은 속성에도 둔다. 속성으로 다시 쓰면 저장소가 거부한다.
_NODE_FIELDS = frozenset({"node_type", "node_digest"})
_EDGE_FIELDS = frozenset({"from_id", "relation", "to_id", "edge_key", "from_type", "to_type", "edge_digest"})

# 적재기가 이름 없는 노드의 id를 대신 적는 자리(`normalize.py`).
_NAME_KEYS = ("name", "title", "statement")


_FORK_SALT_TAIL = re.compile(re.escape(REMAP_SEP) + "[0-9a-f]{" + str(FORK_SALT_BYTES * 2) + r"}\Z")


def new_salt() -> str:
    """fork 호출 하나당 salt 하나. 12-hex, 암호학적으로 예측 불가능하다.

    salt 를 예측 가능하게 하면(예: 순번) 동시에 도는 다른 fork 와 재매핑 id 가
    충돌할 여지가 생긴다 — §6-1 의 "다른 writer 가 같은 id 를 고를 확률은
    사실상 0" 이라는 위험 평가가 `secrets` 를 전제로 한다.
    """
    return secrets.token_hex(FORK_SALT_BYTES)


def remap_id(old: str, salt: str) -> str:
    """콘텐츠 id 재매핑(규칙 1). 결정적 — 같은 `(old, salt)` 는 항상 같은 값."""
    return f"{old}{REMAP_SEP}{salt}"


def ids_before_forks(node_id: str) -> list[str]:
    """이 id와, 끝에 붙은 fork의 salt를 하나씩 뗀 id. 벡터의 글에는 이 가운데 하나가 있다(#1165).

    fork는 벡터를 다시 만들지 않고 글까지 복사한다. 복사한 노드를 다른 팩으로 옮겨도 id와 글은 그대로다.
    """
    ids = [node_id]
    while (cut := _FORK_SALT_TAIL.search(ids[-1])) and cut.start():
        ids.append(ids[-1][:cut.start()])
    return ids


# #470, #488: suffix of the TextUnit id that stores text rejected because the
# client's own id already names a LogEntry or another text (a TextUnit).
TEXT_ID_SUFFIX = "#text"
# The evidence node types at a source id that can have such a TextUnit. A LogEntry is the
# Codex session record. A TextUnit is an earlier text of the same source, for example the
# first text of a Claude session.
DERIVABLE_SOURCE_TYPES = ("LogEntry", "TextUnit")
# #483: length of the text digest in the id of slot 2.
TEXT_DIGEST_CHARS = 16

# Trailing run of fork salts. A fork appends one salt per generation.
_FORK_SALTS_TAIL = re.compile(
    "(?:" + re.escape(REMAP_SEP) + "[0-9a-f]{" + str(FORK_SALT_BYTES * 2) + r"})*\Z"
)


def derive_text_id(source_id: str, digest: str | None = None) -> str | None:
    """Return the deterministic id of the TextUnit that holds text for ``source_id``.

    Without ``digest`` the suffix is ``#text`` (slot 1, #470). With ``digest``
    the suffix is ``#text-<digest>`` (slot 2, #483). The caller passes a digest
    of the text, so each distinct text of one source gets its own id.

    The text suffix goes before any trailing fork salts. Then
    ``remap_id(derive_text_id(x), s) == derive_text_id(remap_id(x, s))``. A fork
    copy of the derived node and a retry against the fork target name the same node.

    Return ``None`` in two cases. The id before the salts, plus the suffix, is
    longer than ``SOURCE_NODE_ID_BUDGET``. Or the whole derived id is longer than
    ``NODE_ID_COLUMN_LIMIT``. A derived id near the limit can still exceed it after
    a further fork. The fork then reports its own node length error, as it does
    for any node of that length.
    """
    tail = _FORK_SALTS_TAIL.search(source_id)
    cut = tail.start() if tail else len(source_id)
    base = source_id[:cut] + TEXT_ID_SUFFIX + (f"-{digest}" if digest is not None else "")
    derived = base + source_id[cut:]
    if len(base) > SOURCE_NODE_ID_BUDGET or len(derived) > NODE_ID_COLUMN_LIMIT:
        return None
    return derived


_TEXT_ID = re.compile(
    "(.+)" + re.escape(TEXT_ID_SUFFIX) + "(?:-[0-9a-f]{" + str(TEXT_DIGEST_CHARS) + "})?"
    + _FORK_SALTS_TAIL.pattern, re.DOTALL,
)


def text_id_source(node_id: str) -> str | None:
    """Return the ``source_id`` for which ``derive_text_id`` makes ``node_id``, or None for another id (#1152).

    A caller can choose an id of this form for an unrelated node. A derived TextUnit
    also has the ``source_id`` property, so compare that property too.
    """
    found = _TEXT_ID.match(node_id)
    if found is None:
        return None
    return found[1] + _FORK_SALTS_TAIL.search(node_id)[0]


# 이름을 정하지 않은 글의 id. 적재 도구가 팩 id로 만든다. 뒤에 파생 본문의 꼬리(되풀이될 수 있다)와
# 포크의 salt가 붙을 수 있다.
_OWN_TEXT_MARK = ":doc:"
OWN_TEXT_DIGEST_CHARS = 12
_OWN_TEXT_TAIL = re.compile(
    "(" + re.escape(_OWN_TEXT_MARK) + "[0-9a-f]{" + str(OWN_TEXT_DIGEST_CHARS) + "})"
    + "(?:" + re.escape(TEXT_ID_SUFFIX) + "(?:-[0-9a-f]{" + str(TEXT_DIGEST_CHARS) + "})?)*"
    + "(" + _FORK_SALTS_TAIL.pattern + ")"
)


def own_text_id(pack_id: str, digest: str) -> str:
    """``source_id`` 없이 온 글의 id."""
    return f"{pack_id}{_OWN_TEXT_MARK}{digest[:OWN_TEXT_DIGEST_CHARS]}"


def own_text_root(node_id: str, pack_id: str) -> str | None:
    """이 팩에서 :func:`own_text_id`로 만든 id면, 팩 id와 파생 본문의 꼬리를 뺀 나머지. 다른 id는 ``None``이다.

    글과 그 파생 본문은 나머지가 같다. 포크는 이 둘의 이름을 함께 바꾼다.
    """
    found = _OWN_TEXT_TAIL.fullmatch(node_id, len(pack_id)) if node_id.startswith(pack_id) else None
    return found and found[1] + found[2]


def rename_own_texts(mapping: dict[str, str], ids: Iterable[str], *, salt: str, src_pack: str, dst_pack: str) -> str | None:
    """도구가 만든 id의 앞에 있는 원본의 팩 id를 사본의 것으로 바꾼다(#1232). ``ids``는 모두 그런 id다.

    원본에 ``dst_pack``으로 시작하는 같은 글의 id가 이미 있으면 두 글이 한 이름을 쓰게 된다. 그 id를 돌려준다.
    """
    there = {
        root: node_id for node_id in mapping for known in (node_id, text_id_source(node_id))
        if known is not None and (root := own_text_root(known, dst_pack)) is not None
    }
    for old in ids:
        if (taken := there.get(own_text_root(old, src_pack) or "")) is not None:
            return taken
        mapping[old] = remap_id(dst_pack + old[len(src_pack):], salt)
    return None


def own_tails_before_forks(node_id: str) -> list[str]:
    """포크한 도구의 id에서 팩 id를 뺀 나머지의, 앞선 포크마다의 모양. 원본의 팩 id는 알 수 없다."""
    found = _OWN_TEXT_TAIL.search(node_id)
    return ids_before_forks(found[0])[1:] if found else []


def build_mapping(
    node_ids: Iterable[str],
    source_ids: Iterable[str],
    *,
    salt: str,
    src_anchor: str,
    dst_anchor: str,
) -> dict[str, str]:
    """노드 id·소스 id·앵커를 아우르는 재매핑 정본 dict 를 만든다.

    `node_ids`/`source_ids` 의 모든 id 는 `remap_id(id, salt)` 로 매핑된다.
    그 다음 `mapping[src_anchor] = dst_anchor` 를 **덮어쓴다** — `node_ids` 에
    앵커 id 가 섞여 들어와도(export 는 앵커를 보통 노드로 함께 돌려준다) 앵커
    항목은 항상 salt 붙은 값이 아니라 `dst_anchor` 를 직통으로 가리키게 한다.

    반환된 매핑은 **엣지 구조 끝점(`from_id`/`to_id`)에도 그대로 쓴다**(규칙 6).
    노드 id 공간을 전부 담고 있으므로 별도 헬퍼가 필요 없다 — 호출자는
    `mapping[old_from_id]`/`mapping[old_to_id]` 로 직접 조회한다.

    **주의(규칙 2): 이 매핑의 `src_anchor` 항목은 엣지 끝점 재지정 전용이다.**
    이 값으로 앵커 노드 자체를 "복사"하면 앵커 쓰기 경로가 이미 같은 id 를
    점유한 뒤라 벡터 임포트가 ADD 충돌로 배치 전체 실패한다. 원본 앵커는
    복사 대상에서 아예 빼고(오케스트레이터의 §5-1 몫), 새 앵커는 앵커 생성
    경로가 만든다.
    """
    mapping = {node_id: remap_id(node_id, salt) for node_id in node_ids}
    mapping.update({source_id: remap_id(source_id, salt) for source_id in source_ids})
    mapping[src_anchor] = dst_anchor
    return mapping


def _remap_reference_keys(
    props: Mapping[str, Any],
    mapping: Mapping[str, str],
    *,
    src_pack: str,
    dst_pack: str,
) -> dict[str, Any]:
    """규칙 3 을 `REFERENCE_KEYS` 최상위 scalar `str` 자리에만 적용한다.

    `remap_props`/`remap_vector_metadata` 공용 로직. 두 함수의 차이(pack_id
    무조건 재작성, 소유 키 재작성)는 여기 넣지 않는다 — 그건 벡터 metadata
    에만 있는 규칙 4·5 고, 이 함수는 두 함수 모두에 공통인 규칙 3 만 담당한다.

    입력을 제자리 수정하지 않는다 — 항상 얕은 사본을 새로 만들어 반환한다.
    """
    new_props = dict(props)
    for key in REFERENCE_KEYS:
        value = new_props.get(key)
        if not isinstance(value, str):
            # 규칙 3 은 "값이 str 일 때만"이다. 중첩 구조(dict/list)는 참조 판정
            # 스키마가 없어 재귀하면 무관한 값을 훼손할 위험이 있다. 그 밖의
            # 값(int/bool/None 등)은 이 이름을 우연히 가진 비참조 필드다.
            continue
        if value in mapping:
            new_props[key] = mapping[value]
        elif value == src_pack:
            # 이 두 갈래의 순서는 `src_pack` 이 매핑 키가 아닐 때만 무의미하다
            # (모듈 docstring 규칙 3). 그 전제는 `pack_fork` 의 preflight 가
            # 세운다 — 여기서 재판정하지 않는다.
            new_props[key] = dst_pack
    # 원본의 주소를 적는 이름의 값이 옛 팩 이름이면 사본에서는 주소로 읽힌다(#1092). 적재기가 `source`를 옮긴
    # `source_doc`이 그렇다. 다른 값은 원본의 주소이므로 둔다.
    for key in ADDRESS_NAMES:
        if new_props.get(key) == src_pack:
            new_props[key] = dst_pack
    return new_props


def remap_text_source(
    old_id: str, new_id: str, old_source: Any, props: dict[str, Any], mapping: Mapping[str, str],
) -> None:
    """파생 id의 TextUnit이 가리키는 출처를 사본의 id로 바꾼다(#1184).

    출처의 노드는 팩에 없을 수 있다. 문법이 거부한 노드의 본문이 그렇다. 그때는 매핑에 그 id가 없다. 있으면 ``remap_props``가 이미 바꿨다.
    ``old_source``는 원본의 ``source_id``다. 이름이 우연히 같은 노드는 이 값이 다르므로 그대로 둔다.
    """
    source = text_id_source(old_id)
    if source is not None and old_source == source and source not in mapping:
        props["source_id"] = text_id_source(new_id)


def remap_props(
    props: Mapping[str, Any],
    mapping: Mapping[str, str],
    *,
    src_pack: str,
    dst_pack: str,
) -> dict[str, Any]:
    """노드/엣지/소스 properties 에 규칙 3 을 적용한 사본을 돌려준다."""
    return _remap_reference_keys(props, mapping, src_pack=src_pack, dst_pack=dst_pack)


def node_content(props: Mapping[str, Any], node_id: str) -> dict[str, Any]:
    """저장소의 신원 필드를 뺀 노드의 속성."""
    return {
        key: value for key, value in props.items()
        if key not in _NODE_FIELDS and not (key == "node_id" and value == node_id)
    }


def edge_content(props: Mapping[str, Any]) -> dict[str, Any]:
    """저장소의 신원 필드를 뺀 엣지의 속성."""
    return {key: value for key, value in props.items() if key not in _EDGE_FIELDS}


def leftover_ids(props: Mapping[str, Any], old_ids: Container[str], own_id: str | None = None) -> Counter[str]:
    """바꾼 뒤에도 남은 옛 id를 맨 위 속성 이름마다 센다(#1171).

    목록과 객체의 안까지 보고, 값 전체가 ``old_ids``에 있는 글만 센다. 이름이 없는 노드에는 적재기가 자기 id를
    대신 적으므로, 그 자리(``_NAME_KEYS``)에 있는 자기 옛 id(``own_id``)는 참조가 아니다. ``space``는 저장소가
    적는 공간의 이름이고, ``pack_id``는 쓰기가 사본의 것으로 바꾼다.
    """
    found: Counter[str] = Counter()
    for name, value in props.items():
        if name in ("space", "pack_id") or (name in _NAME_KEYS and value == own_id):
            continue
        rest = [value]
        while rest:
            item = rest.pop()
            if isinstance(item, str):
                if item in old_ids:
                    found[name] += 1
            elif isinstance(item, dict):
                rest.extend(item.values())
            elif isinstance(item, list):
                rest.extend(item)
    return found


def remap_evidence_ids(props: Mapping[str, Any], mapping: Mapping[str, str], node_ids: set[str]) -> dict[str, Any]:
    """인과 엣지의 ``evidence_ids``에서 사본에도 노드로 있는 id만 새 id로 바꾼다(#1091).

    ``mapping``에는 노드 없이 원문만 있는 id도 들어 있어, 그것으로 바꾸면 없는 노드를 가리킨다. 그래서 복사한
    그래프 노드(``node_ids``)만 바꾸고 나머지는 그대로 둔다. id의 목록이 아닌 값은 통째로 그대로 둔다.
    사후 확인도 같은 ``evidence_ids``로 읽는다. 다른 엣지와 노드의 같은 이름은 호출자가 넘기지 않는다.
    """
    ids = evidence_ids(props)
    if not ids:
        return dict(props)
    return {**props, EVIDENCE_IDS: [mapping[item] if item in node_ids else item for item in ids]}


def remap_vector_metadata(
    meta: Mapping[str, Any],
    mapping: Mapping[str, str],
    *,
    src_pack: str,
    dst_pack: str,
    owner_id: str,
) -> dict[str, Any]:
    """벡터 metadata 에 규칙 3·4·5 를 전부 적용한다.

    규칙 3(참조 키)은 `remap_props` 와 동일 로직. 그 위에:

    - 규칙 4: `metadata["pack_id"]` 를 **무조건** `dst_pack` 으로 덮는다.
      빠뜨리면 #200 의 import 계약(`declared != pack_id → reject`)이
      record 0 에서 전량 거부하므로 벡터 축이 통째로 죽는다 — 이 재작성이
      단순 정합성 문제가 아니라 임포트 성공의 전제조건이다.
    - 규칙 5: `OWNER_KEYS`(`user_id`/`owner_id`) 중 metadata 에 **있는** 키만
      `owner_id` 로 덮는다(없는 키를 새로 추가하지 않는다). **사후 검증(H4)은
      이 재작성이 빠져도 잡지 못한다** — owner 값은 매핑의 키가 아니라서
      "매핑 키가 안 남아 있다"는 H4 술어가 볼 수 있는 도메인 밖이다. 이 결함을
      막는 유일한 장치가 `tests/test_fork_remap.py` 의 T7c 다.
    """
    new_meta = _remap_reference_keys(meta, mapping, src_pack=src_pack, dst_pack=dst_pack)
    new_meta["pack_id"] = dst_pack
    for key in OWNER_KEYS:
        if key in new_meta:
            new_meta[key] = owner_id
    return new_meta


def surviving_source_ids(
    payload: Iterable[Mapping[str, Any]],
    mapping: Mapping[str, str],
) -> set[str]:
    """`payload` 의 각 레코드에서 매핑을 살아남은(=원본 id 가 매핑 키에 있는)
    소스의 **새(dst) id** 집합을 뽑는다.

    §5-4-18b 의 잔차 보고(`skipped.sources_without_vectors`)가 쓰는 헬퍼다:
    오케스트레이터가 이 함수를 (a) 복사한 소스 레코드 payload 와 (b) 임포트한
    벡터 레코드 payload 양쪽에 불러 두 집합의 차(`(a) - (b)`)를 구하면,
    "doc 축에는 복사됐는데 벡터 축에는 조용히 빠진 소스"가 드러난다
    (`_doc_owner_pred` 의 레거시 `source` 폴백과 `export_pack_vectors` 의
    `pack_id` 단독 술어가 비대칭이라 생기는 누락 — 설계 §5-4-18b).

    각 레코드의 식별자는 `"source_id"` 를 먼저 보고, 없으면 `"id"` 로
    폴백한다(REFERENCE_KEYS 안에서 소스 레코드에 실제로 쓰이는 두 키 — 이
    순서는 다른 규칙과 마찬가지로 원본 id 공간을 신뢰할 수 있는 자리만 본다는
    원칙을 따른다). 식별자가 없거나 매핑 키에 없는(=preflight 에서 이미 걸러진
    orphan) 레코드는 조용히 건너뛴다 — 이 함수는 매핑을 살아남은 것만 센다.
    """
    survivors: set[str] = set()
    for record in payload:
        old_id = record.get("source_id")
        if old_id is None:
            old_id = record.get("id")
        if old_id is None:
            continue
        new_id = mapping.get(old_id)
        if new_id is not None:
            survivors.add(new_id)
    return survivors
