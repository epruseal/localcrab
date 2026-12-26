"""The two HTTP apps run each request in an empty ``contextvars`` context (#1281).

A server can start a request in a context that an earlier request of the same
connection filled. uvicorn 0.45 and later do this, and so do the versions before
0.39. ``current_principal()`` must fail in code that no ``principal_scope()``
surrounds (#143), so a value of an earlier request must not reach the next one.
"""

from __future__ import annotations

import asyncio
import contextvars
from typing import Any

from fastapi import FastAPI


class RequestContextApp(FastAPI):
    """A FastAPI app that does not depend on the context that its server gives a request.

    The task is outside every middleware, so code of the framework that sets a
    context variable, for example a trace parent, sets it in the new context. A
    cancellation of the outer task goes to the inner one, and the outer task ends
    only after the inner one ended.
    """

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await super().__call__(scope, receive, send)
            return
        request = super().__call__(scope, receive, send)
        await asyncio.create_task(request, context=contextvars.Context())
