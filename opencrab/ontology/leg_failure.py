"""How a search leg says that it could not search (#1128).

An empty list means that the leg searched and found nothing. A leg that could not search
raises ``LegFailedError``, and the caller decides what the other legs are worth. The keyword
leg with warnings returns its failure as a line instead, and ``bm25_failure`` finds it.
"""

from __future__ import annotations

from collections.abc import Iterable

VECTOR_FAILED = "vector: the search failed; results have no vector matches"
VECTOR_FALLBACK = "vector: the initial search failed; fallback results may be incomplete"
BM25_FAILED = "bm25: the keyword search failed; results have no keyword matches"
FTS_FAILED = "fts: the source text search failed; results have no source text matches"
LINKS_FAILED = "graph: the relations between the results could not be read; graph_context may be missing"
FOLD_FAILED = "fold: the texts of some results could not be compared; results with the same text may take more than one place"
GRAPH_UNAVAILABLE = "graph: the store is not available; related nodes are missing"
FALLBACK_FAILED = "graph: the wider keyword search failed; keyword_fallback may be missing matches"

# The error name of a query in which no leg could search.
SEARCH_FAILED = "search_failed"
SEARCH_FAILED_DETAIL = "every search step of this query failed, so the answer is unknown; try again later"


def graph_failed(failed: int, tried: int) -> str:
    return f"graph: neighbour search failed for {failed} of {tried} anchors; related nodes may be missing"


def relations_failed(failed: int, tried: int) -> str:
    return f"graph: the relations of {failed} of {tried} results could not be read; relations may be missing"


def revisions_unread(count: int) -> str:
    return f"graph: {count} revision nodes could not be read; their results have no provenance"


def rows_unread(count: int) -> str:
    return (f"lookup: the node or the source row of {count} ids could not be read; "
            "dates, origins, relations, source locators and canonical ids may be missing")


def bm25_failure(warnings: Iterable[str]) -> str | None:
    """Return the line that says that the keyword leg could not search."""
    # The import is here because that module imports query.py, which imports this one.
    from opencrab.stores._node_bm25_sqlite import UNAVAILABLE_WARNING

    return next((line for line in warnings if line in (BM25_FAILED, UNAVAILABLE_WARNING)), None)


class LegFailedError(Exception):
    """One leg could not search. ``warning`` is a fixed text for the caller of the query.

    It never has the text of the first error, which can hold the question or a stored value.
    """

    def __init__(self, warning: str) -> None:
        super().__init__(warning)
        self.warning = warning
