"""Stable, content-addressed identifiers shared across the codebase.

The single canonical form for derived ids: SHA-256 of a deterministic JSON
encoding (sorted keys, unicode preserved), truncated to 16 hex chars, prefixed
as ``{prefix}:{digest}``. This consolidates the helpers that had diverged —
``pack.neo4j_export._sha_id`` already used this form, while the obsidian
importer used SHA-1 + dash + raw-string encoding.

``crabharness.dedupe._compute_id`` is intentionally NOT migrated here: it is a
separate, local-only id namespace (``.seen.json`` dedup keys) that is never
cross-referenced with graph entity ids, and crabharness must stay importable
without opencrab. Unifying it would change every key and re-surface every seen
item as unseen, for no benefit.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
import uuid
from typing import Any


def canonical_json(value: Any) -> str:
    """Deterministic JSON encoding used for hashing and stable serialisation.

    Sorted keys, unicode kept (``ensure_ascii=False``), non-serialisable values
    coerced via ``str``. Byte-identical to the former
    ``pack.neo4j_export._stable_json``.
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def stable_id(prefix: str, value: Any) -> str:
    """Return ``{prefix}:{16-hex}`` SHA-256 of the canonical-JSON encoding."""
    digest = hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:{digest}"


def time_ordered_id() -> str:
    """시각 순서의 고유 id. UUIDv7(RFC 9562)이다. 앞 48비트가 밀리초이고 나머지는 무작위다(#1197).

    무작위 id를 큰 표의 키로 쓰면 한 줄마다 색인의 아무 쪽이나 고친다. 이 id는 새 줄끼리 색인의 한곳에 모인다.
    같은 밀리초의 id끼리는 순서가 없다. Python 3.14의 ``uuid.uuid7``을 쓸 수 있게 되면 바꾼다.
    """
    value = (time.time_ns() // 1_000_000) << 80 | secrets.randbits(80)
    value = value & ~(0xF << 76) | 0x7 << 76  # 판(version)
    value = value & ~(0b11 << 62) | 0b10 << 62  # 모양(variant)
    return str(uuid.UUID(int=value))
