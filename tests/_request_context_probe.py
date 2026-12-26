"""실제 서버를 띄우고, 요청마다 앱이 시작할 때 묶여 있던 principal을 적는다(#1281).

첫 인자는 앱이다. ``cli``는 ``opencrab serve``, ``rest``는 ``python -m apps.api.main``이다.
"""
from __future__ import annotations

import os
import runpy
import sys

import fastapi
import uvicorn

from opencrab.auth import current_principal

_build = fastapi.FastAPI.build_middleware_stack


def _probed(self):
    stack = _build(self)

    async def probe(scope, receive, send):
        if scope["type"] == "http":
            try:
                bound = f"bound:{current_principal().user_id}"
            except LookupError:
                bound = "unbound"
            print(f"probe1281 {scope['path']} {bound}", file=sys.stderr, flush=True)
        await stack(scope, receive, send)

    return probe


if __name__ == "__main__":
    fastapi.FastAPI.build_middleware_stack = _probed
    if sys.argv.pop(1) == "rest":
        os.environ["PORT"] = sys.argv[-1]
        _run = uvicorn.run
        uvicorn.run = lambda app, **kw: _run(app, **{**kw, "host": "127.0.0.1"})
        runpy.run_module("apps.api.main", run_name="__main__")
    else:
        runpy.run_module("opencrab.cli", run_name="__main__")
