"""청크와 근거가 어느 원본의 어디에서 왔는지 적는 공통 자리(#1092).

청크는 ``metadata``, 노드는 ``properties``의 ``provenance`` 키 하나에 객체로 적는다. 다섯 필드는 모두 선택이다.
모양은 ``docs/pack-contract-layer.md``의 "출처 필드" 절에 있다. 필드의 뜻과 표준 용어는
``opencrab/grammar/meanings.py``에 있다.

팩의 고리(``opencrab.ontology.pack_provenance``)나 질의의 원문 증명(``_query_provenance``)과는 다른 것이다.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from opencrab.common.pack_anchor import without_fork_source

KEY = "provenance"
FIELDS = ("source_ref", "location", "retrieved_at", "extracted_by", "source_version")

# 객체인 필드의 정한 이름과 형. ``location``은 분야마다 위치가 달라 다른 이름도 받는다.
_PARTS: dict[str, dict[str, tuple[type, ...]]] = {
    "location": {"page": (int, str), "section": (str,), "char_start": (int,), "char_end": (int,)},
    "extracted_by": {"name": (str,), "version": (str,)},
    "source_version": {"id": (str,), "modified_at": (str,), "sha256": (str,)},
}

# 이 자리가 생기기 전에 팩이 쓰던 이름. 이름만 보고 값은 해석하지 않는다. 앞의 것이 이긴다. 논문 번호만 예외다.
# 적재기는 원본의 ``source``를 ``source_doc``으로 옮기고 ``source``에 팩 이름을 적는다.
ADDRESS_NAMES = ("source_url", "url", "source_ref", "source_doc", "source", "source_id", "source_key", "sourceKey")
# 주소가 없을 때 주소로 쓰는 논문 번호(#1156). 번호만으로는 무엇의 번호인지 모르므로 이름을 앞에 붙인다.
_NUMBERS = {
    "doi": re.compile(r"(?:(?:https?://)?(?:dx\.)?doi\.org/|doi:\s*)?(10\.[\d.]+/\S+)", re.IGNORECASE),
    "pmid": re.compile(r"(?:pmid:\s*)?(\d+)", re.IGNORECASE),
    "pmcid": re.compile(r"(?:pmcid:\s*)?(PMC\d+)", re.IGNORECASE),
}
_URL = re.compile(r"https?://\S+", re.IGNORECASE)
# LocalCrab의 쓰기 도구가 ``source``에 적는 자기 이름. 원본의 주소가 아니다.
WRITER_NAMES = ("pack_create", "pack_ingest", "obsidian")
# 분야마다 다른 위치는 합치지 않고 이름 그대로 옮긴다. ``char_start``와 ``char_end``는 원본의 자리가 아니라
# 청크 자신의 길이로 적혀 왔으므로 넣지 않는다.
_OLD_LOCATION_NAMES = ("locator", "article", "hang", "section", "section_title", "page", "pages", "sec_index", "part",
                       "turn_index", "segment_id")


def is_empty(value: Any) -> bool:
    return value is None or value in ("", [], {})


def filled(provenance: Mapping[str, Any]) -> set[str]:
    """값이 있는 필드의 이름."""
    return {name for name in FIELDS if not is_empty(provenance.get(name))}


def problems(provenance: Any) -> list[str]:
    """정한 모양과 다른 점. 맞으면 빈 목록이다."""
    if not isinstance(provenance, dict):
        return [f"{KEY} must be an object, not {type(provenance).__name__}"]
    found = [f"unknown field {name!r}" for name in provenance if name not in FIELDS]
    for name in ("source_ref", "retrieved_at"):
        if name in provenance and not isinstance(provenance[name], str):
            found.append(f"{name} must be a string")
    for name, parts in _PARTS.items():
        if name not in provenance:
            continue
        value = provenance[name]
        if not isinstance(value, dict):
            found.append(f"{name} must be an object")
            continue
        for part, item in value.items():
            if part not in parts:
                if name != "location":
                    found.append(f"unknown field {name}.{part}")
            elif isinstance(item, bool) or not isinstance(item, parts[part]):
                found.append(f"{name}.{part} must be {' or '.join(t.__name__ for t in parts[part])}")
    times = {"retrieved_at": provenance.get("retrieved_at")}
    if isinstance(provenance.get("source_version"), dict):
        times["source_version.modified_at"] = provenance["source_version"].get("modified_at")
    for name, value in times.items():
        if isinstance(value, str) and not _is_iso(value):
            found.append(f"{name} must be an ISO 8601 date or time")
    location = provenance.get("location")
    if isinstance(location, dict):
        places = [location[name] for name in ("char_start", "char_end") if type(location.get(name)) is int]
        if places != sorted(places) or any(place < 0 for place in places):
            found.append("location.char_start and char_end must be a range in the source text")
    return found


def _is_iso(value: str) -> bool:
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def text_properties(props: Mapping[str, Any]) -> Mapping[str, Any]:
    """질의가 견주거나 보이는 글에 쓰는 속성. 색인용 글과 같고, 옛 포크의 원본도 뺀다(#1171)."""
    return without_object(without_fork_source(props))


def without_object(props: Mapping[str, Any]) -> Mapping[str, Any]:
    """색인용 글에 쓰는 속성. 주소와 해시는 찾는 낱말이 아니다."""
    return {k: v for k, v in props.items() if k != KEY} if isinstance(props.get(KEY), dict) else props


def as_moved(name: str, value: Any) -> Any:
    """옛 이름 ``name``의 값을 새 자리에 옮겨 적을 때의 값. 논문 번호는 ``doi:10.1000/ab.1``의 꼴이 된다.

    번호도 웹 주소도 아닌 논문 번호의 값은 ``None``이다. 목록을 글로 바꿔 적은 값이 그렇다.
    """
    if name not in _NUMBERS:
        return value
    if type(value) not in (str, int):
        return None
    text = str(value).strip()
    if found := _NUMBERS[name].fullmatch(text):
        return f"{name}:{found[1]}"
    return text if is_url(text) else None


def is_url(value: Any) -> bool:
    return isinstance(value, str) and _URL.fullmatch(value) is not None


def _from_old_names(metadata: Mapping[str, Any], own: tuple[Any, ...]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    own = (*own, metadata.get("node_id"), *WRITER_NAMES)
    for name in ADDRESS_NAMES:
        value = metadata.get(name)
        if isinstance(value, str) and value.strip() and value not in own:
            out["source_ref"] = value
            break
    else:
        for name in _NUMBERS:
            value = as_moved(name, metadata.get(name))
            if value is not None and metadata[name] not in own:
                out["source_ref"] = value
                break
    location = {name: metadata[name] for name in _OLD_LOCATION_NAMES
                if not is_empty(metadata.get(name))
                and (name != "page" or type(metadata[name]) in _PARTS["location"]["page"])}
    if location:
        out["location"] = location
    return out


def stored(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """저장된 ``provenance`` 객체. 객체가 아닌 값은 이 자리가 생기기 전에 다른 뜻으로 쓴 속성이므로 출처로 읽지 않는다."""
    value = metadata.get(KEY)
    return value if isinstance(value, dict) else {}


def new_place(name: str, origin: Mapping[str, Any]) -> Any:
    """옛 이름 ``name``의 값을 옮겨 적는 자리에 ``origin``이 적은 값. 없으면 ``None``이다. :func:`as_moved`와 견준다."""
    if name in ADDRESS_NAMES or name in _NUMBERS:
        return origin.get("source_ref")
    location = origin.get("location")
    return location.get(name) if name in _OLD_LOCATION_NAMES and isinstance(location, dict) else None


def read(metadata: Mapping[str, Any], *own: Any) -> dict[str, Any] | None:
    """저장된 ``provenance``. 빠진 주소와 위치는 옛 이름에서 채운다. 아무것도 없으면 ``None``이다.

    ``own``은 원본의 주소일 수 없는 값, 곧 팩 id와 그 행의 id다. 행이 적은 ``node_id``도 같다.
    """
    origin = stored(metadata)
    have = filled(origin)
    old = _from_old_names(metadata, own)
    return {**origin, **{name: value for name, value in old.items() if name not in have}} or None


def equal(one: Any, other: Any) -> bool:
    """형과 값이 같은가. 참은 1이 아니다."""
    return type(one) is type(other) and one == other


def same(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """모든 행이 같은 형과 값으로 적은 이름만 남긴다."""
    first, *rest = parts
    return {name: value for name, value in first.items()
            if all(name in other and equal(other[name], value) for other in rest)}


def common(origins: list[dict[str, Any]]) -> dict[str, Any] | None:
    """여러 행의 글을 함께 보일 때의 출처. 모든 행에서 값이 같은 필드만 남긴다. 위치는 이름마다 본다."""
    out, places = same(origins), [origin.get("location") for origin in origins]
    if "location" not in out and all(isinstance(place, dict) for place in places):
        place = same(places)
        if not {"char_start", "char_end"} <= place.keys():  # 한쪽 끝만으로는 구간이 아니다.
            place = {name: value for name, value in place.items() if name not in ("char_start", "char_end")}
        if place:
            out["location"] = place
    return out or None


def tells_address(origins: Iterable[Mapping[str, Any] | None]) -> bool:
    """행 가운데 하나라도 주소를 적었는가. 그러면 같은 id의 노드의 출처를 쓰지 않는다(#1149)."""
    return any("source_ref" in filled(origin or {}) for origin in origins)


def with_node(origins: list[dict[str, Any] | None], node: dict[str, Any] | None) -> dict[str, Any] | None:
    """원문 행들의 출처. 어느 행에도 주소가 없으면 행이 적지 않은 필드를 ``node``의 출처에서 채운다(#1149).

    쪽 번호만 있고 주소가 없는 출처는 아무것도 가리키지 못한다. 주소를 적은 행의 출처에는 다른 원본의 값을 섞지 않는다.
    """
    own = common([origin or {} for origin in origins]) if origins else None
    if tells_address(origins):
        return own
    told = {name for origin in origins for name in filled(origin or {})}
    return {**(own or {}), **{name: value for name, value in (node or {}).items() if name not in told}} or None


class Coverage:
    """행의 갈래마다 필드가 채워진 수. ``stored``는 정한 자리, ``old_names``는 옛 이름에서 채운 것이다."""

    def __init__(self) -> None:
        self.rows: Counter[str] = Counter()
        self.counts: Counter[tuple[str, str, str]] = Counter()
        self.invalid: Counter[str] = Counter()

    def add(self, kind: str, metadata: Mapping[str, Any], *own: Any) -> None:
        origin = stored(metadata)
        have = filled(origin)
        self.rows[kind] += 1
        if problems(origin):
            self.invalid[kind] += 1
        self.counts.update((kind, name, "stored") for name in have)
        self.counts.update((kind, name, "old_names") for name in filled(read(metadata, *own) or {}) - have)

    def report(self, kinds: Iterable[str]) -> dict[str, Any]:
        return {kind: {"rows": self.rows[kind], "invalid": self.invalid[kind],
                       "fields": {name: {how: self.counts[kind, name, how] for how in ("stored", "old_names")}
                                  for name in FIELDS}}
                for kind in kinds}
