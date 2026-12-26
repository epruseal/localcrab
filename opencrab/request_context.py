"""The two HTTP apps run each request in an empty ``contextvars`` context (#1281).

A server can start a request in a context that an earlier request of the same
connection filled. uvicorn 0.45 and later do this, and so do the versions before
0.39. ``current_principal()`` must fail in code that no ``principal_scope()``
surrounds (#143), so a value of an earlier request must not reach the next one.

The apps also turn off the spans and the logs that FastAPI writes by itself (#1280).
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI


class RequestContextApp(FastAPI):
    """A FastAPI app that does not depend on the context that its server gives a request.

    The task is outside every middleware, so code of the framework that sets a
    context variable, for example a trace parent, sets it in the new context. A
    cancellation of the outer task goes to the inner one, and the outer task ends
    only after the inner one ended.

    FastAPI 0.142 and later write a span and a log record for a request when the process
    has an OpenTelemetry provider. The span holds the query string, so a ``?token=``
    leaves the server (#427). The record of an unhandled error holds the error text,
    which #892 removes from the other logs. Earlier versions ignore the argument.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(telemetry={"tracing": False, "logs": False}, **kwargs)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await super().__call__(scope, receive, send)
            return
        exit_error = await asyncio.create_task(
            _run(super().__call__, scope, receive, send), context=contextvars.Context()
        )
        if exit_error is not None:
            raise exit_error


async def _run(app: Callable[..., Awaitable[None]], *args: Any) -> BaseException | None:
    """Return an error that asyncio would raise in the event loop, past the caller of the task."""
    try:
        await app(*args)
    except (SystemExit, KeyboardInterrupt) as exc:
        return exc
    return None
