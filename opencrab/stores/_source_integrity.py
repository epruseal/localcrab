"""Private source-integrity values shared by document stores."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from opencrab.common.error_name import ErrorName

_SOURCE_INTEGRITY_VERSION = 1
_HEX_DIGEST_LENGTH = 64
_UNSET = object()


class _JsonObject(dict[str, Any]):
    """A JSON object that retains duplicate keys during source parsing."""

    __slots__ = ("duplicate_keys", "child_has_duplicates")

    def __init__(self, pairs: list[tuple[str, Any]]) -> None:
        super().__init__()
        self.duplicate_keys: set[str] = set()
        self.child_has_duplicates = False
        for key, value in pairs:
            if key in self:
                self.duplicate_keys.add(key)
            if isinstance(value, _JsonObject) and (
                value.duplicate_keys or value.child_has_duplicates
            ):
                self.child_has_duplicates = True
            elif isinstance(value, list) and any(_has_json_duplicates(item) for item in value):
                self.child_has_duplicates = True
            self[key] = value


def _has_json_duplicates(value: Any) -> bool:
    if isinstance(value, _JsonObject):
        return bool(value.duplicate_keys or value.child_has_duplicates)
    if isinstance(value, list):
        return any(_has_json_duplicates(item) for item in value)
    return False


def source_json_object_pairs_hook(pairs: list[tuple[str, Any]]) -> _JsonObject:
    """Keep JSON duplicate-key evidence until the decoder normalizes the value."""
    return _JsonObject(pairs)


def decode_integrity_value(value: Any, *, encoded_json: bool) -> Any:
    """Decode one backend helper value without changing metadata decoding."""
    if encoded_json and isinstance(value, str):
        try:
            value = json.loads(value, object_pairs_hook=source_json_object_pairs_hook)
        except (TypeError, ValueError):
            return value
    if _has_json_duplicates(value) or not _is_strict_json_value(value):
        return unknown_integrity()
    return _normalize_json_value(value)


def _normalize_json_value(value: Any) -> Any:
    if isinstance(value, list):
        for index, child in enumerate(value):
            value[index] = _normalize_json_value(child)
        return value
    if isinstance(value, _JsonObject):
        for key in list(value):
            value[key] = _normalize_json_value(value[key])
        plain_value = dict(value)
        del value
        return plain_value
    if isinstance(value, dict):
        for key in list(value):
            value[key] = _normalize_json_value(value[key])
    return value


@dataclass(frozen=True)
class SourceCopyState:
    """A backend-created snapshot for a source copy operation."""

    backend_kind: str
    source_id: str
    text: str
    text_digest: str | None
    complete: bool
    raw_state_token: Any | None = None


_copy_state: ContextVar[SourceCopyState | None] = ContextVar("source_copy_state", default=None)


@contextmanager
def source_copy_context(state: SourceCopyState):
    """Expose backend-owned copy state to one existing public write call."""
    token = _copy_state.set(state)
    try:
        yield
    finally:
        _copy_state.reset(token)


def current_source_copy_state() -> SourceCopyState | None:
    """Return copy state bound by the writer, not by caller metadata."""
    return _copy_state.get()


def _strict_utf8(value: Any) -> bytes | None:
    """The bytes of a strict UTF-8 string, or None for any other value."""
    if not isinstance(value, str):
        return None
    try:
        return value.encode("utf-8", "strict")
    except UnicodeEncodeError:
        return None


class PackScope(frozenset[str]):
    """The pack ids that bound a read of source rows, checked once when it is made (#1235).

    One id that is not a strict UTF-8 string makes the whole scope empty, and an empty scope
    permits nothing. A text or a mapping is not a list of ids. A ``PackScope`` passes through as it
    is, so a query makes one and each of its rows uses it without another check.
    """

    def __new__(cls, packs: Any = ()) -> PackScope:
        if type(packs) is cls:
            return packs
        if isinstance(packs, (str, bytes, Mapping)):
            return super().__new__(cls)
        try:
            ids = tuple(packs)
        except TypeError:
            return super().__new__(cls)
        # Before the set: a value that only equals an id must not disappear into it.
        return super().__new__(cls, () if any(_strict_utf8(pack_id) is None for pack_id in ids) else ids)

    def bind_value(self, transform: Callable[[list[str]], Any]) -> Any:
        """``transform`` of the sorted ids, made once. Each row of a query binds the same value."""
        made = self.__dict__.setdefault("_bind_values", {})
        if transform not in made:
            made[transform] = transform(sorted(self))
        return made[transform]


def strict_utf8_digest(value: Any) -> str | None:
    """Return a SHA-256 digest only for a strict UTF-8 string."""
    encoded = _strict_utf8(value)
    return None if encoded is None else hashlib.sha256(encoded).hexdigest()


def require_original_source(source_id: Any, text: Any) -> tuple[str, str, str]:
    """Validate an ordinary original-content write."""
    source_digest = strict_utf8_digest(source_id)
    text_digest = strict_utf8_digest(text)
    if source_digest is None or text_digest is None:
        raise ValueError("source_id and text must be strict UTF-8 strings")
    return source_id, text, text_digest


def complete_integrity(text_digest: str) -> dict[str, str | int]:
    """Build the persisted complete state from a stored text digest."""
    return {
        "version": _SOURCE_INTEGRITY_VERSION,
        "state": "complete",
        "text_digest": text_digest,
    }


def unknown_integrity() -> dict[str, str | int]:
    """Build the persisted state for content whose integrity is unknown."""
    return {"version": _SOURCE_INTEGRITY_VERSION, "state": "unknown"}


def _is_strict_json_value(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_is_strict_json_value(item) for item in value.values())
    if isinstance(value, list):
        return all(_is_strict_json_value(item) for item in value)
    return True


def source_state_kind(structural_state: Any, *, helper_present: bool, legacy_complete: bool) -> str:
    """Classify stored integrity shape without promoting an invalid state."""
    if not helper_present:
        return "legacy_absent" if legacy_complete else "absent"
    if structural_state is None:
        return "present_null"
    if not isinstance(structural_state, dict) or not _is_strict_json_value(structural_state):
        return "malformed"
    version = structural_state.get("version")
    state = structural_state.get("state")
    if type(version) is not int or not isinstance(state, str):
        return "malformed"
    if version != _SOURCE_INTEGRITY_VERSION:
        return "unsupported_version"
    if state == "unknown" and set(structural_state) == {"version", "state"}:
        return "unknown"
    if state == "complete" and set(structural_state) == {"version", "state", "text_digest"}:
        return "complete"
    return "malformed"


def classify_integrity(
    text: Any,
    structural_state: Any,
    *,
    helper_present: bool,
    legacy_complete: bool,
) -> tuple[bool, str | None]:
    """Classify a stored row without promoting malformed or unknown state."""
    actual_digest = strict_utf8_digest(text)
    if actual_digest is None:
        return False, None
    kind = source_state_kind(
        structural_state, helper_present=helper_present, legacy_complete=legacy_complete
    )
    if kind == "legacy_absent":
        return True, actual_digest
    if kind != "complete":
        return False, actual_digest
    recorded_digest = structural_state.get("text_digest")
    if (
        not isinstance(recorded_digest, str)
        or len(recorded_digest) != _HEX_DIGEST_LENGTH
        or any(char not in "0123456789abcdef" for char in recorded_digest)
    ):
        return False, actual_digest
    return recorded_digest == actual_digest, actual_digest


def source_classification(
    source_id: Any,
    text: Any,
    pack_id: Any,
    structural_state: Any,
    *,
    helper_present: bool,
    legacy_complete: bool,
    known_state: SourceCopyState | None = None,
) -> dict[str, Any]:
    """Build private backend classification for one scoped source snapshot."""
    state_kind = source_state_kind(
        structural_state, helper_present=helper_present, legacy_complete=legacy_complete
    )
    complete, digest = classify_integrity(
        text,
        structural_state,
        helper_present=helper_present,
        legacy_complete=legacy_complete,
    )
    if known_state is not None and (
        known_state.complete != complete or known_state.text_digest != digest
    ):
        complete = False
    return {
        "source_id": source_id,
        "text": text,
        "pack_id": pack_id,
        "text_digest": digest,
        "complete": complete,
        "state_kind": state_kind,
    }


def validate_source_row_payload(
    record: Any,
    *,
    permitted_packs: Any,
    expected_source_id: Any,
    expected_text: Any = _UNSET,
) -> tuple[str, str, str, str] | None:
    """Return one exact scoped source payload without a backend lookup."""
    if not isinstance(record, Mapping) or _strict_utf8(expected_source_id) is None:
        return None
    scope = PackScope(permitted_packs)
    source_id = record.get("source_id")
    text = record.get("text")
    metadata = record.get("metadata")
    classification = record.get("_source_classification")
    if (
        not isinstance(source_id, str)
        or source_id != expected_source_id
        or not isinstance(text, str)
        or not isinstance(metadata, Mapping)
        or not isinstance(classification, Mapping)
    ):
        return None
    if expected_text is not _UNSET and (not isinstance(expected_text, str) or text != expected_text):
        return None
    pack_id = metadata.get("pack_id")
    digest = strict_utf8_digest(text)
    if (
        digest is None
        or not isinstance(pack_id, str)
        or pack_id not in scope
        or classification.get("source_id") != source_id
        or classification.get("text") != text
        or classification.get("pack_id") != pack_id
        or classification.get("text_digest") != digest
        or classification.get("complete") is not True
    ):
        return None
    state_kind = classification.get("state_kind")
    if not isinstance(state_kind, str) or state_kind not in {"complete", "legacy_absent"}:
        return None
    return source_id, pack_id, text, digest


def _character_start(raw: bytes, at: int) -> int:
    """The start of the UTF-8 character that holds byte ``at``. The end of ``raw`` is a start."""
    while 0 < at < len(raw) and raw[at] & 0xC0 == 0x80:
        at -= 1
    return at


def _invalid_range(raw: bytes, start: int, end: int, offset_bytes: int) -> dict[str, Any]:
    """The error of a range that does not start and end on characters of ``raw`` (#1148).

    ``offset_bytes`` and ``length_bytes`` give the nearest range on character boundaries. The end
    moves back to a character start, but the range keeps at least one character.
    """
    error: dict[str, Any] = {"error": ErrorName("invalid_source_range"), "total_bytes": len(raw)}
    if not raw:
        return {**error, "message": "the source text is empty"}
    if offset_bytes >= len(raw):
        error["message"] = f"offset_bytes must be less than total_bytes ({len(raw)})"
    else:
        error["message"] = "offset_bytes and the end of the range must be at the start of a UTF-8 character"
    end = _character_start(raw, end)
    if end <= start:
        end = start + 1
        while end < len(raw) and raw[end] & 0xC0 == 0x80:
            end += 1
    return {**error, "offset_bytes": start, "length_bytes": end - start}


def source_range_from_record(
    record: Any,
    locator: Mapping[str, str],
    scope: Any,
    offset_bytes: int,
    length_bytes: int,
) -> dict[str, Any]:
    """Judge one exact scoped source row and cut one UTF-8 byte range.

    ``ontology_get_source_range`` and ``opencrab versions verify`` share this
    judgment (#811 8.4). The tool first moves both ends to the start of their characters
    (#1274), and this function does not move them. ``locator`` is already shape-checked, and the two
    integers are already range-checked. The result is the range object
    without the response size cap, or an error object whose ``error`` is
    ``source_not_found``, ``full_text_unavailable``, ``stale_source_locator``
    or ``invalid_source_range``. The last one also tells the reason and the nearest
    range on character boundaries (#1148).
    """
    if not isinstance(record, Mapping):
        return {"error": ErrorName("source_not_found")}
    metadata = record.get("metadata")
    if not isinstance(metadata, Mapping) or metadata.get("pack_id") != locator["pack_id"]:
        return {"error": ErrorName("source_not_found")}
    validated = validate_source_row_payload(
        record,
        permitted_packs=set(scope) & {locator["pack_id"]},
        expected_source_id=locator["source_id"],
    )
    if validated is None:
        return {"error": ErrorName("full_text_unavailable")}
    source_id, _pack_id, text, digest = validated
    if digest != locator["source_digest"]:
        return {"error": ErrorName("stale_source_locator")}
    raw = text.encode("utf-8")
    end = min(len(raw), offset_bytes + length_bytes)
    start = _character_start(raw, min(offset_bytes, len(raw) - 1))
    if offset_bytes != start or end != _character_start(raw, end) or end <= start:
        return _invalid_range(raw, start, end, offset_bytes)
    chunk = raw[start:end].decode("utf-8", "strict")
    response: dict[str, Any] = {
        "source_id": source_id,
        "offset_bytes": offset_bytes,
        "length_bytes": len(raw[offset_bytes:end]),
        "total_bytes": len(raw),
        "source_digest": digest,
        "text": chunk,
    }
    if end < len(raw):
        response["next_offset_bytes"] = end
    return response
