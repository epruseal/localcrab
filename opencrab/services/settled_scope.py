"""Compute a query answer whose read scope still holds when the answer is ready (#826).

A query derives the caller's readable packs once and then runs the pack selection and the
search legs one after the other. A pack that becomes private, or that is deleted, in between
stays in the old pack list. Its rows, and the BM25 statistics computed with it, would then
reach the answer. ``settle`` reads the scope again after the computation and computes again
when a pack is gone. Queries, impact analysis and graph reads use it.
The graph reads include individual nodes and lists of nodes or edges.

The check is at the end of the whole query and not inside each leg. A leg that checks its own
snapshot cannot take back the rows of an earlier leg, and only the single SQLite file holds
the pack registry and the search tables in one snapshot.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TypeVar

from opencrab.versions.coords import ReadError

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Each new computation needs one more withdrawal while the last one ran. The limit only
# keeps a stream of withdrawals from holding one request forever.
MAX_COMPUTATIONS = 3

# The error name of a query whose scope shrank during every computation. The text names no
# pack and no reason, because the caller must not learn which pack was withdrawn (#143).
SCOPE_CHANGED = "read_scope_changed"


def settle(read_scope: Callable[[], frozenset[str]], compute: Callable[[frozenset[str]], T]) -> T:
    """Return ``compute(scope)`` for a scope whose packs are all still readable afterwards.

    ``compute`` gets the scope and derives everything from it: the version coordinates, the
    pack selection, the legs and the enrichment. It must have no effect that the caller of
    the query can see (billing, audit log, console output), because it can run again.

    A pack that joins the scope does not start a new computation. The whole scope is
    compared, not only the searched packs: the automatic pack selection and the canonical
    identifiers read the other packs too.

    An exception of ``compute`` is subject to the same check, because an error can depend on
    a withdrawn pack. It propagates when the scope still holds. A failed scope read fails the
    query; it never becomes an empty scope.
    """
    scope = read_scope()
    for left in range(MAX_COMPUTATIONS - 1, -1, -1):
        try:
            answer = compute(scope)
        except Exception:
            current = None
            try:
                current = read_scope()
            except Exception:  # noqa: BLE001 -- the error of the computation is the first cause
                logger.warning("the read scope check after a failed query also failed", exc_info=True)
            if current is None or scope <= current:
                raise
        else:
            current = read_scope()
            if scope <= current:
                return answer
        logger.info("a pack left the read scope while a query ran; computations left: %d", left)
        scope = current
    raise ReadError(SCOPE_CHANGED, "the packs you can read changed while the answer was computed; send the request again")
