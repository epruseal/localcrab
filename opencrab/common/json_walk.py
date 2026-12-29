"""Checks of a decoded JSON value that do not recurse, so a deep value cannot stop them."""

from __future__ import annotations

from typing import Any

from opencrab.common.graph_identity import GraphPropertyValidationError

# The deepest nesting that a request may have (#1010). The outer object of the request is
# level 1. A response that repeats the value must stay under the limit of pydantic (255),
# and the stores and the digests walk the value recursively.
MAX_REQUEST_DEPTH = 100


def _children(value: Any) -> Any:
    if isinstance(value, dict):
        return value.values()
    return value if isinstance(value, (list, tuple)) else ()


def same_json(left: Any, right: Any) -> bool:
    """``==`` that tells a boolean from a number at every depth. 1 and 1.0 stay equal."""
    if left != right:
        return False
    stack: list[Any] = [([left], [right])]
    while stack:
        a, b = stack.pop()
        for x, y in ((a[key], b[key]) for key in a) if isinstance(a, dict) else zip(a, b):
            if type(x) is not type(y):
                if bool in (type(x), type(y)):
                    return False
            elif isinstance(x, (dict, list)):
                stack.append((x, y))
    return True


def nested_deeper_than(value: Any, limit: int) -> bool:
    """True when ``value`` has more than ``limit`` levels of objects and lists."""
    level = [value] if isinstance(value, (dict, list, tuple)) else []
    for _ in range(limit):
        if not level:
            return False
        level = [child for item in level for child in _children(item)
                 if isinstance(child, (dict, list, tuple))]
    return bool(level)


def has_nul(value: Any) -> bool:
    """True when a string or a key in ``value`` has U+0000. PostgreSQL cannot store one."""
    stack = [value]
    seen: set[int] = set()
    while stack:
        item = stack.pop()
        if isinstance(item, (dict, list, tuple)):
            if id(item) in seen:
                continue
            seen.add(id(item))
        if isinstance(item, str) and "\x00" in item:
            return True
        if isinstance(item, dict):
            stack.extend(item)
        stack.extend(_children(item))
    return False


def reject_nul(name: str, value: Any, *stores: Any) -> None:
    """Reject U+0000 if any destination cannot store it."""
    if any(getattr(store, "refuses_nul", None) is True for store in stores) and has_nul(value):
        raise GraphPropertyValidationError(f"{name} must not contain U+0000: PostgreSQL cannot store it")
