"""포크로 만든 팩의 앵커가 적던 원본의 이름을 읽기에서 뺀다(#1171).

원본은 비공개일 수 있고 사본은 공개할 수 있다. 그래서 앵커에는 포크라는 표시만 적고 원본은 등록부에만 적는다.
앞 판이 만든 앵커에는 이름이 남아 있으므로, 그 앵커의 이름만 뺀다. 다른 노드의 같은 이름은 사용자의 속성이다.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

CREATOR = "created_by"
FORK_CREATOR = "localcrab-mcp:pack_fork"
FORK_SOURCE = "forked_from"


def without_fork_source(props: Mapping[str, Any]) -> Mapping[str, Any]:
    if FORK_SOURCE not in props or props.get(CREATOR) != FORK_CREATOR:
        return props
    return {key: value for key, value in props.items() if key != FORK_SOURCE}
