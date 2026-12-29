"""호출자가 보낸 노드와 엣지 항목의 모양을 쓰기 전에 본다(#1166).

저장소를 읽지 않는다. 항목의 틀린 곳을 문장으로 돌려주고, 값을 고치거나 버리지 않는다. 문장에는 키의
이름과 어긴 규칙만 있고 값은 없다.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from opencrab.common.graph_identity import (
    GraphPropertyValidationError,
    freeze_json,
    normalize_edge_properties,
    normalize_node_properties,
    normalize_space,
)

_REQUIRED = {
    "node": ("space", "node_type", "node_id"),
    "edge": ("from_space", "from_id", "relation", "to_space", "to_id"),
}
# 엣지의 ``id``는 저장하지 않는다. 경고 기록에만 쓰므로 예전처럼 받는다.
_OPTIONAL = {"node": ("properties",), "edge": ("properties", "id")}


def text_problem(value: Any) -> str | None:
    """저장할 글로 쓸 수 없는 까닭이다. 쓸 수 있으면 None이다."""
    if not isinstance(value, str):
        return "must be a string"
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return "must not contain a lone surrogate code point"
    return None


def _check_properties(kind: str, item: Mapping[str, Any], properties: dict[str, Any], named: bool) -> None:
    """그래프가 쓸 때 부르는 정규화를 그대로 부른다. 그래프가 스스로 쓰는 속성 이름도 여기서 거부된다."""
    if not named or "pack_id" in properties:  # pack_id는 요청의 팩으로 덮어쓴다.
        freeze_json(properties)
        properties = {key: value for key, value in properties.items() if key != "pack_id"}
    if not named:
        return
    if kind == "node":
        normalize_space(item["space"], normalize_node_properties(item["node_id"], properties))
    else:
        normalize_edge_properties(
            item["from_id"], item["relation"], item["to_id"], properties, reject_reserved_marker=True)


def _property_problems(kind: str, item: Mapping[str, Any], named: bool) -> list[str]:
    """``named``는 항목의 필수 키가 모두 맞는지다. 아니면 값만 본다."""
    properties = item.get("properties")
    if properties is None:
        return []
    if not isinstance(properties, dict):
        return ["'properties' must be an object"]
    try:
        _check_properties(kind, item, properties, named)
        return []
    except GraphPropertyValidationError:
        problems = []  # 어느 키인지 알리려고 하나씩 다시 본다.
    for key, value in properties.items():
        try:
            _check_properties(kind, item, {key: value}, named)
        except GraphPropertyValidationError as exc:
            problems.append(str(exc) if exc.names else f"property {key!r}: {exc}")
    return problems


def item_problem(kind: str, item: Any) -> str | None:
    """``kind``(``node``나 ``edge``) 항목의 틀린 곳을 모두 적은 문장이다. 맞으면 None이다."""
    if not isinstance(item, dict):
        return "must be an object"
    required = _REQUIRED[kind]
    problems = []
    for key in required:
        if item.get(key) in (None, ""):
            problems.append(f"{key!r} is required")
        elif rule := text_problem(item[key]):
            problems.append(f"{key!r} {rule}")
    problems += _property_problems(kind, item, named=not problems)
    unknown = [key for key in item if key not in required and key not in _OPTIONAL[kind]]
    if unknown:
        problems.append(f"unknown key(s) {unknown}; put attributes inside 'properties'")
    return "; ".join(problems) or None


def request_problems(nodes: Any, edges: Any, **texts: Any) -> dict[str, list[str]]:
    """모두 쓰거나 아무것도 쓰지 않는 요청의 틀린 곳이다. 모두 맞으면 빈 사전이다.

    ``node_errors``와 ``edge_errors``는 부분 저장의 답과 같은 이름이다. ``texts``의 None은 생략이다.
    """
    found = {
        "node_errors": _list_problems("node", nodes) + [
            f"{name}: {rule}" for name, value in texts.items() if value is not None and (rule := text_problem(value))
        ],
        "edge_errors": _list_problems("edge", edges),
    }
    return {key: lines for key, lines in found.items() if lines}


def _list_problems(kind: str, items: Any) -> list[str]:
    if not items:
        return []
    if not isinstance(items, list):
        return [f"{kind}s: must be an array of objects"]
    return list(item_problems(kind, items).values())


def item_problems(kind: str, items: Iterable[Any]) -> dict[int, str]:
    """틀린 항목의 자리와 문장이다. 문장도 자리로 시작한다."""
    return {index: f"{kind}s[{index}]: {text}" for index, item in enumerate(items) if (text := item_problem(kind, item))}


def read_promotion(model: Any, package: Mapping[str, Any]) -> tuple[Any, dict[int, str], dict[int, str]]:
    """승격 묶음의 모델과, 거부할 노드와 엣지의 자리와 문장이다(#1464).

    모델은 틀린 항목이 하나만 있어도 묶음 전체를 거부한다. 그래서 항목을 먼저 보고, 거부할 항목은 빈 항목으로 자리만 지킨다.
    """
    sent, refused = dict(package), {}
    for kind, required in _REQUIRED.items():
        items = package.get(f"{kind}s")
        listed = isinstance(items, list)  # 목록이 아니면 모델이 거부한다.
        refused[kind] = bad = item_problems(kind, items) if listed else {}
        if listed:
            sent[f"{kind}s"] = [
                dict.fromkeys(required, "") if index in bad else {key: value for key, value in item.items() if value is not None}
                for index, item in enumerate(items)
            ]
    return model.model_validate(sent), refused["node"], refused["edge"]


class NothingToStoreError(ValueError):
    """승격 묶음의 모든 항목이 요청만으로 거부된다. ``nodes``와 ``edges``는 문법으로 거부한 항목의 자리와 까닭이다."""

    def __init__(self, nodes: dict[int, str], edges: dict[int, str]) -> None:
        super().__init__("every item of the package is refused")
        self.nodes, self.edges = nodes, edges


def admit_package(
    package: Any, nodes: dict[int, str], edges: dict[int, str], *, principal: Any, reason: Callable[[Exception], str],
    graph: Any, docs: Any, vector: Any,
) -> Callable[[str], None]:
    """승격 묶음의 ``resolve_write_pack(admit=...)``다. 저장할 항목이 없으면 기본 팩을 만들지 않게 한다(#1169).

    ``nodes``와 ``edges``는 이미 거부한 항목이다. 나머지를 문법으로 보고, 모두 거부되면 ``NothingToStoreError``를 낸다.
    """
    from opencrab.ontology.builder import refuse_new_edge, refuse_new_node
    from opencrab.pack.write_gate import reject_boundary_identity

    def check_node(item: Any, pack_id: str) -> None:
        refuse_new_node(item.space, item.node_type, item.node_id, item.properties, principal=principal, pack_id=pack_id,
                        graph=graph, docs=docs, vector=vector)

    def check_edge(item: Any, pack_id: str) -> None:
        reject_boundary_identity({"properties": item.properties})
        refuse_new_edge(item.from_space, item.from_id, item.relation, item.to_space, item.properties,
                        principal=principal, pack_id=pack_id, graph=graph)

    def admit(pack_id: str) -> None:
        found: list[dict[int, str]] = []
        for items, refused, check in ((package.nodes, nodes, check_node), (package.edges, edges, check_edge)):
            found.append({})
            for index, item in enumerate(items):
                if index not in refused:
                    try:
                        check(item, pack_id)
                    except ValueError as exc:
                        found[-1][index] = reason(exc)
                    else:
                        return
        if any(found):
            raise NothingToStoreError(*found)

    return admit


def package_problem(package: Mapping[str, Any]) -> str | None:
    """승격 묶음의 노드나 엣지가 틀린 이름 아래에 있어 버려질 때의 문장이다. 없으면 None이다.

    묶음의 다른 여분 키는 받는다. 옛 묶음에 있을 수 있다. 여분 키 안의 객체에 노드나 엣지의 필수 키가
    모두 있으면 얼마나 깊이 있든 항목으로 본다.
    """
    def holds_items(value: Any) -> bool:
        if isinstance(value, dict):
            return any(set(required) <= set(value) for required in _REQUIRED.values()) or any(
                map(holds_items, value.values()))
        return isinstance(value, list) and any(map(holds_items, value))

    misplaced = [
        key for key, value in package.items() if key not in ("nodes", "edges")
        and (key.strip().lower() in ("node", "nodes", "edge", "edges") or holds_items(value))
    ]
    if not misplaced:
        return None
    return f"nothing was written: unknown package key(s) {misplaced}; put nodes in 'nodes' and edges in 'edges'"
