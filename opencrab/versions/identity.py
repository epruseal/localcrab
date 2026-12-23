"""판본 식별자와 digest(#807 모델 3절, 3.1절, 7.1절, #808 계약 7.2절, 8.1절).

모든 값은 ``pack_id``를 입력에 넣지 않는다. 그래서 팩 이동이 id와 digest를 바꾸지 않는다.
"""

from __future__ import annotations

import hashlib
from typing import Any

from opencrab.common.graph_identity import canonical_json_bytes
from opencrab.pack.fork_remap import SOURCE_NODE_ID_BUDGET
from opencrab.versions.errors import VersionWriteError
from opencrab.versions.schema import RESERVED_PREFIXES

# 식별자 길이 상한(#809 계약 9.5절과 17절, Q-T23의 전제). 응답은 식별자를 자르지 않는다.
LOGICAL_ID_LIMIT = SOURCE_NODE_ID_BUDGET
JURISDICTION_LIMIT = 64
KEY_LIMIT = 256  # source_key, version_key, event_key
PARALLEL_KEY_LIMIT = 1024

_CONTENT_EXCLUDED = frozenset({"id", "node_id", "pack_id", "space"})
_EDGE_EXCLUDED = frozenset({"from_id", "relation", "to_id", "pack_id"})


def is_reserved(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(RESERVED_PREFIXES)


def _hex(domain: bytes, value: Any) -> str:
    return hashlib.sha256(domain + b"\0" + canonical_json_bytes(value)).hexdigest()


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "strict")).hexdigest()


def check_length(name: str, value: str, limit: int, *, item: int | None = None) -> None:
    if len(value) > limit:
        raise VersionWriteError("version_identifier_too_long", item=item,
                                detail=f"{name} is longer than {limit} characters")


def version_id(logical_id: str, jurisdiction: str, source_key: str, parallel_key: str, version_key: str) -> str:
    key = {"logical_id": logical_id, "jurisdiction": jurisdiction, "source_key": source_key,
           "parallel_key": parallel_key, "version_key": version_key}
    return "ver:" + _hex(b"opencrab.issue807.version.v1", key)[:32]


def content_id(version_id_: str, content_digest_: str) -> str:
    return "vrev:" + _hex(b"opencrab.issue807.content_id.v1",
                          {"version_id": version_id_, "content_digest": content_digest_})[:32]


def event_logical_id(source_key: str, event_key: str) -> str:
    return "evt:" + _hex(b"opencrab.issue808.event.v1", {"source_key": source_key, "event_key": event_key})[:32]


def chunk_source_id(content_id_: str, ordinal: int) -> str:
    return f"{content_id_}#{ordinal}"


def content_id_of_source(source_id: str) -> str:
    """개정본 원문 id의 개정본 id. 본문은 개정본 id를 그대로 쓰고 청크는 ``chunk_source_id``를 쓴다."""
    return source_id.partition("#")[0]


def parallel_key_text(value: Any) -> str:
    """적용 조건 객체를 정규 JSON 문자열로 바꾼다. 없으면 빈 문자열이다."""
    if value is None or value == "" or value == {}:
        return ""
    return canonical_json_bytes(value).decode("utf-8")


def content_props(props: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in props.items() if k not in _CONTENT_EXCLUDED}


def edge_content_props(props: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in props.items() if k not in _EDGE_EXCLUDED}


def body_digest(node_type: str, props: dict[str, Any], body: str) -> str:
    return _hex(b"opencrab.issue807.body.v1",
                {"node_type": node_type, "properties": content_props(props), "body": text_digest(body)})


def content_digest(node_type: str, props: dict[str, Any], body: str, chunks: list[str],
                   edges: list[tuple[str, str, dict[str, Any]]]) -> str:
    edge_list = sorted(
        ([relation, to_id, edge_content_props(eprops)] for relation, to_id, eprops in edges),
        key=canonical_json_bytes,
    )
    return _hex(b"opencrab.issue807.content.v1", {
        "body": body_digest(node_type, props, body),
        "chunks": [text_digest(c) for c in chunks],
        "edges": edge_list,
    })


STATE_COLUMNS = (
    "content_id", "never_effective",
    "valid_from_kind", "valid_from_us", "valid_from_hi_us", "valid_from_precision", "valid_from_original",
    "valid_to_kind", "valid_to_us", "valid_to_hi_us", "valid_to_precision", "valid_to_original",
    "end_kind", "basis_kind", "event_kind", "event_us", "event_end_us", "event_precision", "event_original",
    "predecessor_version_id", "core_from_us", "core_to_us",
)


def state_digest(row: dict[str, Any], attrs: dict[str, Any], evidence: list[dict[str, Any]]) -> str:
    """기록 축 열과 tzdata 판을 뺀 상태와 근거의 digest(#808 계약 8.1절)."""
    payload = {
        "state": {col: row.get(col) for col in STATE_COLUMNS},
        "attrs": {k: v for k, v in attrs.items() if k != "tzdata_version"},
        "evidence": sorted(evidence, key=canonical_json_bytes),
    }
    return _hex(b"opencrab.issue807.state.v1", payload)
