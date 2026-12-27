"""판본 쓰기 묶음의 입력 검증(#808 계약 7.1절, 7.2절, 7.5절, 7.7절).

이 모듈은 저장소를 읽지 않는다. 저장 상태가 필요한 검사(결과 단위 시간대, 논리 대상 축 종류, 참조의
존재)는 쓰기 함수가 트랜잭션 안에서 한다.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from opencrab.common.json_walk import reject_nul
from opencrab.versions import identity as vid
from opencrab.versions.errors import VersionWriteError
from opencrab.versions.timevalue import parse, zone

_StoredForm = Callable[[dict[str, Any]], dict[str, Any]]

# 기록 축 키(#808 계약 7.5절). 묶음과 항목 어디에도 받지 않는다.
RECORDED_KEYS = frozenset({
    "recorded_from", "recorded_to", "recorded_at", "recorded_us", "seq", "epoch", "known_at",
    "recorded_by", "recorded_from_seq", "recorded_to_seq", "retracted_seq",
})
# ``expected`` 객체 안에서만 받는 비교용 키.
EXPECTED_KEYS = frozenset({"epoch", "recorded_from_seq", "retracted_seq"})

BATCH_FIELDS = frozenset({"pack_id", "sources", "items", "dry_run"})
RECORD_FIELDS = frozenset({"op", "target", "version", "content", "time", "source_dates", "evidence",
                           "predecessor", "expected"})
RETRACT_FIELDS = frozenset({"op", "target", "version", "expected"})
TARGET_FIELDS = frozenset({"logical_id", "event_key", "space", "node_type", "properties", "axis_kind"})
VERSION_FIELDS = frozenset({"jurisdiction", "source_key", "parallel_key", "version_key",
                            "jurisdiction_time_zone", "version_id"})
CONTENT_FIELDS = frozenset({"node_type", "properties", "body", "chunks", "edges", "content_id"})
EDGE_FIELDS = frozenset({"relation", "to_id", "properties"})
# 판본 쓰기가 만드는 노드 속성에 둘 수 없는 정체 키와 팩 이름 태그(W-12).
RESERVED_PROPERTIES = frozenset({"id", "node_id", "pack_id", "space", "source"})
SOURCE_DATE_NAMES = frozenset({"promulgated", "published", "written", "modified", "decided"})
EVIDENCE_PURPOSES = ("valid_from", "valid_to", "end", "basis", "condition", "event")
EVIDENCE_FIELDS = frozenset({"purpose", "source_id", "ordinal", "offset_bytes", "length_bytes"})
ORIGIN_KINDS = frozenset({"source_text", "source_field", "operator"})
VALID_TIME_FIELDS = frozenset({"valid_from", "valid_to", "end_kind", "never_effective", "basis_kind",
                               "time_origin"})
EVENT_TIME_FIELDS = frozenset({"event_at", "time_origin"})
END_KINDS = frozenset({"repealed", "expired", "invalidated"})
BASIS_KINDS = frozenset({"article_explicit", "law_default_checked", "law_default_unchecked"})


def _bad(detail: str, item: int | None = None, error: str = "invalid_request") -> VersionWriteError:
    return VersionWriteError(error, item=item, detail=detail)


def recorded_key_paths(value: Any, path: str = "", *, in_expected: bool = False) -> list[str]:
    """기록 축 키의 위치. ``expected`` 바로 아래의 비교용 키만 뺀다."""
    found: list[str] = []
    if isinstance(value, dict):
        for key, sub in value.items():
            here = f"{path}.{key}" if path else str(key)
            if key in RECORDED_KEYS and not (in_expected and key in EXPECTED_KEYS):
                found.append(here)
            found += recorded_key_paths(sub, here, in_expected=(key == "expected" and isinstance(sub, dict)
                                                               and path.startswith("items[")
                                                               and path.count(".") == 0))
    elif isinstance(value, list):
        for i, sub in enumerate(value):
            found += recorded_key_paths(sub, f"{path}[{i}]")
    return found


def reject_recorded_keys(batch: Any) -> None:
    paths = recorded_key_paths(batch)
    if paths:
        raise VersionWriteError("recorded_time_not_client_settable",
                                detail="recorded-time fields are set by the server: " + ", ".join(sorted(paths)))


def _string(value: Any, name: str, item: int, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and value == ""):
        raise _bad(f"{name} must be a {'string' if allow_empty else 'non-empty string'}", item)
    return value


def _fields(obj: Any, allowed: frozenset[str], name: str, item: int | None) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise _bad(f"{name} must be an object", item)
    extra = set(obj) - allowed
    if extra:
        raise _bad(f"{name} has unsupported fields: {', '.join(sorted(map(str, extra)))}", item)
    return obj


@dataclass
class InlineContent:
    node_type: str
    properties: dict[str, Any]
    body: str
    chunks: list[str]
    edges: list[tuple[str, str, dict[str, Any]]]
    body_digest: str
    content_digest: str
    content_id: str

    def source_ids(self) -> list[str]:
        return [self.content_id] + [vid.chunk_source_id(self.content_id, n) for n in range(1, len(self.chunks) + 1)]

    def texts(self) -> list[str]:
        return [self.body, *self.chunks]


@dataclass
class Item:
    index: int
    op: str
    axis_kind: str | None  # 입력이 적은 값. None이면 저장 값이나 기본값을 쓴다
    event: bool
    logical_id: str
    space: str
    node_type: str
    target_properties: dict[str, Any] | None
    jurisdiction: str
    source_key: str
    parallel_key: str
    version_key: str
    unit_zone: str | None
    version_id: str
    expected: Any
    content: InlineContent | None = None
    content_ref: str | None = None
    time: dict[str, Any] = field(default_factory=dict)
    source_dates: dict[str, str] = field(default_factory=dict)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    predecessor: dict[str, Any] | None = None

    @property
    def content_id(self) -> str | None:
        return self.content.content_id if self.content is not None else self.content_ref

    @property
    def overlap_unit(self) -> tuple[str, str, str, str]:
        return (self.logical_id, self.jurisdiction, self.source_key, self.parallel_key)


@dataclass
class Batch:
    pack_id: str
    sources: dict[str, str | None]
    items: list[Item]
    dry_run: bool


def _parallel(value: Any, name: str, item: int) -> str:
    """적용 조건은 객체다(7.2절). 없거나 빈 값이면 빈 문자열이다."""
    if value is None or value == "":
        return ""
    if not isinstance(value, dict):
        raise _bad(f"{name} must be an object", item)
    try:
        return vid.parallel_key_text(value)
    except (TypeError, ValueError) as exc:
        raise _bad(f"{name} must hold JSON values", item) from exc


def _expected(value: Any, item: int) -> Any:
    if value is None or value == "absent":
        return value
    if not isinstance(value, dict):
        raise _bad("expected must be \"absent\" or an object", item)
    extra = set(value) - EXPECTED_KEYS
    if extra:
        raise VersionWriteError("recorded_time_not_client_settable", item=item,
                                detail="expected accepts only epoch, recorded_from_seq, retracted_seq")
    seq_keys = [k for k in ("recorded_from_seq", "retracted_seq") if k in value]
    if len(seq_keys) != 1 or not isinstance(value.get("epoch"), str):
        raise _bad("expected needs epoch and exactly one of recorded_from_seq, retracted_seq", item)
    n = value[seq_keys[0]]
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise _bad("expected sequence must be a non-negative integer", item)
    return dict(value)


def _content(
    raw: Any, item: int, space: str, version_id: str, stored_form: _StoredForm | None,
) -> tuple[InlineContent | None, str | None]:
    obj = _fields(raw, CONTENT_FIELDS, "content", item)
    if set(obj) == {"content_id"}:
        ref = _string(obj["content_id"], "content.content_id", item)
        if not ref.startswith("vrev:"):
            raise _bad("content.content_id must name a content revision", item, "version_reference_invalid")
        return None, ref
    node_type = _string(obj.get("node_type"), "content.node_type", item)
    props = obj.get("properties", {})
    if not isinstance(props, dict):
        raise _bad("content.properties must be an object", item)
    # ``source``는 팩 이름 태그다. 판본 구성 행에는 넣지 않는다(W-12).
    reserved = RESERVED_PROPERTIES & set(props)
    if reserved:
        raise _bad("content.properties cannot set identity keys: " + ", ".join(sorted(reserved)), item)
    body = _string(obj.get("body"), "content.body", item)
    chunks = obj.get("chunks", [])
    if not isinstance(chunks, list) or any(not isinstance(c, str) or c == "" for c in chunks):
        raise _bad("content.chunks must be a list of non-empty strings", item)
    edges_raw = obj.get("edges", [])
    if not isinstance(edges_raw, list):
        raise _bad("content.edges must be a list", item)
    edges: list[tuple[str, str, dict[str, Any]]] = []
    seen: set[tuple[str, str]] = set()
    for edge in edges_raw:
        e = _fields(edge, EDGE_FIELDS, "content.edges[]", item)
        relation = _string(e.get("relation"), "edge relation", item)
        to_id = _string(e.get("to_id"), "edge to_id", item)
        eprops = e.get("properties", {})
        if not isinstance(eprops, dict) or {"pack_id", "from_id", "relation", "to_id", "source"} & set(eprops):
            raise _bad("edge properties must be an object without identity keys or a source tag", item)
        if (relation, to_id) in seen:
            raise _bad("content.edges has a duplicate (relation, to_id)", item)
        seen.add((relation, to_id))
        edges.append((relation, to_id, dict(eprops)))
    from opencrab.grammar.validator import validate_node

    try:
        validate_node(space, node_type, props).raise_node_grammar_error()
    except ValueError as exc:
        raise _bad(f"content node is not valid for the grammar: {exc}", item) from exc
    try:
        if stored_form is not None:
            props = stored_form(props)
            edges = [(rel, target, stored_form(values)) for rel, target, values in edges]
        bdigest = vid.body_digest(node_type, props, body)
        cdigest = vid.content_digest(node_type, props, body, chunks, edges)
    except (TypeError, ValueError) as exc:
        raise _bad("content properties are not canonical JSON values", item) from exc
    content_id = vid.content_id(version_id, cdigest)
    if "content_id" in obj and obj["content_id"] != content_id:
        raise VersionWriteError("version_identity_conflict", item=item, version_id=version_id,
                                detail="content_id differs from the server-computed id")
    return InlineContent(node_type, dict(props), body, list(chunks), edges, bdigest, cdigest, content_id), None


def _time(raw: Any, item: int, event: bool) -> dict[str, Any]:
    obj = _fields(raw, EVENT_TIME_FIELDS if event else VALID_TIME_FIELDS, "time", item)
    origin = obj.get("time_origin", {})
    if not isinstance(origin, dict):
        raise _bad("time.time_origin must be an object", item)
    names = ("event_at",) if event else ("valid_from", "valid_to")
    for name, value in origin.items():
        if name not in names:
            raise _bad(f"time.time_origin.{name} is not a boundary of this axis", item)
        o = _fields(value, frozenset({"kind", "field"}), f"time.time_origin.{name}", item)
        if not isinstance(o.get("kind"), str) or o["kind"] not in ORIGIN_KINDS:
            raise _bad(f"time.time_origin.{name}.kind must be source_text, source_field or operator", item)
        if o["kind"] == "source_field":
            _string(o.get("field"), f"time.time_origin.{name}.field", item)
        elif "field" in o:
            raise _bad(f"time.time_origin.{name}.field is only for source_field", item)
    if not event:
        if "basis_kind" in obj and (not isinstance(obj["basis_kind"], str) or obj["basis_kind"] not in BASIS_KINDS):
            raise VersionWriteError("invalid_time_value", item=item, detail="unsupported basis_kind")
        if "end_kind" in obj and (not isinstance(obj["end_kind"], str) or obj["end_kind"] not in END_KINDS):
            raise VersionWriteError("invalid_time_value", item=item, detail="unsupported end_kind")
        if "never_effective" in obj and obj["never_effective"] is not True:
            raise VersionWriteError("invalid_time_value", item=item, detail="never_effective must be true")
    return dict(obj)


def _source_dates(raw: Any, item: int) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _bad("source_dates must be an object", item)
    out: dict[str, str] = {}
    for name, value in raw.items():
        if name not in SOURCE_DATE_NAMES:
            raise _bad(f"source_dates.{name} is not a supported source date", item)
        parse(value, item=item)
        out[name] = value
    return out


def _evidence(raw: Any, item: int) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _bad("evidence must be a list", item)
    out = []
    for entry in raw:
        e = _fields(entry, EVIDENCE_FIELDS, "evidence[]", item)
        if e.get("purpose") not in EVIDENCE_PURPOSES:
            raise _bad("evidence purpose is not supported", item)
        if ("source_id" in e) == ("ordinal" in e):
            raise _bad("evidence needs exactly one of source_id, ordinal", item)
        if "source_id" in e:
            _string(e["source_id"], "evidence source_id", item)
        elif not isinstance(e["ordinal"], int) or isinstance(e["ordinal"], bool) or e["ordinal"] < 0:
            raise _bad("evidence ordinal must be a non-negative integer", item)
        if ("offset_bytes" in e) != ("length_bytes" in e):
            raise _bad("evidence needs both offset_bytes and length_bytes, or neither", item)
        for key in ("offset_bytes", "length_bytes"):
            if key in e and (not isinstance(e[key], int) or isinstance(e[key], bool) or e[key] < 0):
                raise _bad(f"evidence {key} must be a non-negative integer", item)
        out.append(dict(e))
    return out


def parse_item(raw: Any, index: int, *, stored_form: _StoredForm | None = None, stores: tuple[Any, ...] = ()) -> Item:
    if not isinstance(raw, dict):
        raise _bad("item must be an object", index)
    op = raw.get("op")
    if op not in ("record", "retract"):
        raise _bad("op must be record or retract", index)
    _fields(raw, RECORD_FIELDS if op == "record" else RETRACT_FIELDS, "item", index)
    target = _fields(raw.get("target"), TARGET_FIELDS, "target", index)
    version = _fields(raw.get("version"), VERSION_FIELDS, "version", index)
    try:
        reject_nul("target.properties", target.get("properties"), *stores)
        content = raw.get("content")
        if isinstance(content, dict):
            for name in ("body", "chunks", "properties"):
                reject_nul(f"content.{name}", content.get(name), *stores)
    except ValueError as exc:
        raise _bad(str(exc), index) from exc
    axis_kind = target.get("axis_kind")
    if axis_kind is not None and axis_kind not in ("valid", "event"):
        raise _bad("target.axis_kind must be valid or event", index)
    space = _string(target.get("space"), "target.space", index)
    node_type = _string(target.get("node_type"), "target.node_type", index)
    properties = target.get("properties")
    if properties is not None and not isinstance(properties, dict):
        raise _bad("target.properties must be an object", index)
    # 판본 쓰기가 만드는 논리 대상 노드에도 팩 이름 태그와 정체 키를 넣지 않는다(W-12).
    reserved = RESERVED_PROPERTIES & set(properties or {})
    if reserved:
        raise _bad("target.properties cannot set identity keys: " + ", ".join(sorted(reserved)), index)
    if properties is not None and stored_form is not None:
        try:
            properties = stored_form(properties)
        except (TypeError, ValueError) as exc:
            raise _bad("target.properties must contain canonical JSON values", index) from exc
    source_key = _string(version.get("source_key"), "version.source_key", index)
    vid.check_length("source_key", source_key, vid.KEY_LIMIT, item=index)
    event = "event_key" in target or axis_kind == "event"
    if event:
        if "logical_id" in target or not isinstance(target.get("event_key"), str) or target["event_key"] == "":
            raise VersionWriteError("event_key_required", item=index,
                                    detail="an event target needs event_key and no logical_id")
        if axis_kind == "valid":
            raise VersionWriteError("axis_kind_conflict", item=index, detail="event_key needs axis_kind event")
        vid.check_length("event_key", target["event_key"], vid.KEY_LIMIT, item=index)
        for key in ("jurisdiction", "parallel_key", "version_key"):
            if version.get(key) not in (None, "", {}):
                raise VersionWriteError("event_version_fields_forbidden", item=index,
                                        detail=f"version.{key} must be empty for an event")
        logical_id = vid.event_logical_id(source_key, target["event_key"])
        jurisdiction = parallel = version_key = ""
        axis_kind = "event"
    else:
        logical_id = _string(target.get("logical_id"), "target.logical_id", index)
        if vid.is_reserved(logical_id):
            raise VersionWriteError("reserved_id", item=index, detail="logical_id uses a reserved prefix")
        vid.check_length("logical_id", logical_id, vid.LOGICAL_ID_LIMIT, item=index)
        jurisdiction = _string(version.get("jurisdiction", ""), "version.jurisdiction", index, allow_empty=True)
        version_key = version.get("version_key")
        if not isinstance(version_key, str) or version_key == "":
            raise VersionWriteError("version_key_required", item=index, detail="version_key is required")
        parallel = _parallel(version.get("parallel_key"), "version.parallel_key", index)
        vid.check_length("jurisdiction", jurisdiction, vid.JURISDICTION_LIMIT, item=index)
        vid.check_length("version_key", version_key, vid.KEY_LIMIT, item=index)
        vid.check_length("parallel_key", parallel, vid.PARALLEL_KEY_LIMIT, item=index)
    unit_zone = version.get("jurisdiction_time_zone")
    if unit_zone is not None:
        unit_zone = zone(unit_zone, item=index).key
    version_id = vid.version_id(logical_id, jurisdiction, source_key, parallel, version_key)
    if "version_id" in version and version["version_id"] != version_id:
        raise VersionWriteError("version_identity_conflict", item=index, version_id=version_id,
                                detail="version_id differs from the server-computed id")
    item = Item(index=index, op=op, axis_kind=axis_kind, event=event, logical_id=logical_id, space=space,
                node_type=node_type, target_properties=dict(properties) if properties is not None else None,
                jurisdiction=jurisdiction, source_key=source_key, parallel_key=parallel,
                version_key=version_key, unit_zone=unit_zone, version_id=version_id,
                expected=_expected(raw.get("expected"), index))
    if op == "retract":
        return item
    if "content" not in raw:
        raise _bad("record needs content", index)
    if "time" not in raw:
        raise VersionWriteError("time_boundary_required", item=index, detail="record needs time")
    item.content, item.content_ref = _content(raw["content"], index, space, version_id, stored_form)
    item.time = _time(raw["time"], index, event)
    item.source_dates = _source_dates(raw.get("source_dates"), index)
    item.evidence = _evidence(raw.get("evidence"), index)
    if "predecessor" in raw and raw["predecessor"] is not None:
        if event:
            raise _bad("an event has no predecessor", index)
        pred = _fields(raw["predecessor"], frozenset({"jurisdiction", "source_key", "parallel_key", "version_key"}),
                       "predecessor", index)
        pkey = _parallel(pred.get("parallel_key"), "predecessor.parallel_key", index)
        pj = _string(pred.get("jurisdiction", ""), "predecessor.jurisdiction", index, allow_empty=True)
        ps = _string(pred.get("source_key"), "predecessor.source_key", index)
        pv = _string(pred.get("version_key"), "predecessor.version_key", index)
        pid = vid.version_id(logical_id, pj, ps, pkey, pv)
        if pid == version_id:
            raise _bad("a version cannot be its own predecessor", index, "version_reference_invalid")
        item.predecessor = {"version_id": pid, "jurisdiction": pj}
    return item


def parse_batch(raw: Any, *, stored_form: _StoredForm | None = None, stores: tuple[Any, ...] = ()) -> Batch:
    """묶음을 검증한다. 기록 축 키는 다른 검사보다 먼저 거부한다(7.5절)."""
    if not isinstance(raw, dict):
        raise _bad("batch must be an object")
    reject_recorded_keys(raw)
    from opencrab.pack.write_gate import ClientIdentityFieldError, reject_boundary_identity

    try:
        reject_boundary_identity(raw)
    except ClientIdentityFieldError as exc:
        raise _bad(str(exc)) from exc
    _fields(raw, BATCH_FIELDS, "batch", None)
    pack_id = raw.get("pack_id")
    if not isinstance(pack_id, str) or not pack_id:
        raise _bad("pack_id is required")
    dry_run = raw.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise _bad("dry_run must be a boolean")
    sources_raw = raw.get("sources", {})
    if not isinstance(sources_raw, dict):
        raise _bad("sources must be an object")
    sources: dict[str, str | None] = {}
    for key, decl in sources_raw.items():
        d = _fields(decl, frozenset({"time_zone"}), f"sources.{key}", None)
        sources[key] = zone(d["time_zone"]).key if "time_zone" in d else None
    items_raw = raw.get("items")
    if not isinstance(items_raw, list) or not items_raw:
        raise _bad("items must be a non-empty list")
    items = [parse_item(entry, i, stored_form=stored_form, stores=stores) for i, entry in enumerate(items_raw)]
    seen: dict[str, int] = {}
    for item in items:
        if item.version_id in seen:
            raise VersionWriteError("version_duplicate_in_batch", item=item.index, version_id=item.version_id,
                                    detail=f"item {seen[item.version_id]} has the same version key")
        seen[item.version_id] = item.index
    return Batch(pack_id=pack_id, sources=sources, items=items, dry_run=bool(dry_run))
