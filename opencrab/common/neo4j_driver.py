"""Neo4j driver construction helper.

Consolidates the ``GraphDatabase.driver(uri, auth=(user, password), **opts)``
boilerplate duplicated across scripts/ and stores/.

The ``GraphDatabase`` class is passed in by the caller rather than imported
here so that each call site keeps its own ``GraphDatabase`` symbol — this
preserves the existing import style (module-level vs in-function ``from neo4j
import GraphDatabase``) and the patch points the characterization tests rely on.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit


class Neo4jDriverConfigError(ValueError):
    """The Neo4j driver could not be built. The message never contains the URI (#713).

    The driver quotes the whole URI in its errors and warnings. A URI can hold a
    password in its userinfo or query, so this error names the class only.
    """


def _uri_shape_error(uri: Any) -> str | None:
    """Why uri must not reach the driver, or None. The text never quotes the URI."""
    if not isinstance(uri, str):
        return "the Neo4j URI is not a string"
    try:
        parts = urlsplit(uri)
    except ValueError:
        return "the Neo4j URI could not be parsed"
    if "@" in parts.netloc:
        return "the Neo4j URI holds userinfo; give the user and password as separate settings"
    if parts.path not in ("", "/") or parts.fragment:
        return "the Neo4j URI holds a path or fragment; use scheme://host[:port][?routing_context]"
    return None


def make_driver(
    graph_database: Any,
    uri: str,
    user: str,
    password: str,
    **opts: Any,
) -> Any:
    """Build a Neo4j driver with ``auth=(user, password)`` plus any extra opts.

    ``graph_database`` is the ``neo4j.GraphDatabase`` class (or a stand-in);
    the caller supplies it from its own scope. Extra keyword options (e.g.
    ``fetch_size``, ``max_connection_lifetime``) are forwarded verbatim.

    The URI is checked first: userinfo, a path or a fragment is refused, because the
    driver puts the whole URI into its errors and warnings (#713). A driver error
    is raised again as :class:`Neo4jDriverConfigError` with the class name only.
    """
    reason = _uri_shape_error(uri)
    if reason is not None:
        raise Neo4jDriverConfigError(reason)
    failure = None
    try:
        return graph_database.driver(uri, auth=(user, password), **opts)
    except Exception as exc:  # noqa: BLE001 -- every driver message can quote the URI
        failure = type(exc).__name__
    # Raised outside the except block, so the original error is not kept as __context__.
    raise Neo4jDriverConfigError(f"Neo4j driver could not be built: {failure} (message withheld)")
