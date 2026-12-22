"""Unit tests for usage counter helpers in apps/api/main.py.

Covers:
  - unavailable store -> CountResult(status="unavailable")
  - timeout exception (by type name) -> status="timeout"
  - Generic exception -> status="error" with the type name as detail (#895)
  - top-level owner_id only -> matched
  - nested properties.owner_id only -> matched (backward compatible)
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from apps.api.main import (  # noqa: E402
    CountResult,
    _count_user_nodes,
    _count_user_queries,
    _count_user_sources,
    _recent_activity,
    _safe_count,
)

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class _FakeListDocs:
    """Doc store double: exposes list_nodes / list_sources / get_audit_log."""

    available = True

    def __init__(
        self,
        *,
        nodes: list[dict[str, Any]] | None = None,
        sources: list[dict[str, Any]] | None = None,
        audit: list[dict[str, Any]] | None = None,
        raises: BaseException | None = None,
    ) -> None:
        self._raises = raises
        self._nodes = nodes or []
        self._sources = sources or []
        self._audit = audit or []

    def list_nodes(self) -> list[dict[str, Any]]:
        self._maybe_raise()
        return self._nodes

    def list_sources(self) -> list[dict[str, Any]]:
        self._maybe_raise()
        return self._sources

    def get_audit_log(self, limit: int = 500) -> list[dict[str, Any]]:
        self._maybe_raise()
        return self._audit[:limit]

    def _maybe_raise(self) -> None:
        if self._raises is not None:
            raise self._raises


class _UnavailableDocs:
    available = False


# ---------------------------------------------------------------------------
# _count_user_nodes
# ---------------------------------------------------------------------------


def test_count_user_nodes_unavailable():
    result = _count_user_nodes(_UnavailableDocs(), "u1")
    assert result == CountResult(value=0, status="unavailable")


def test_count_user_nodes_timeout():
    docs = _FakeListDocs(raises=TimeoutError("too slow"))
    result = _count_user_nodes(docs, "u1")
    assert result.status == "timeout"
    assert result.value == 0
    # #895: detail carries the exception type name only, never its message.
    assert result.detail == "TimeoutError"


def test_count_user_nodes_generic_error():
    docs = _FakeListDocs(raises=RuntimeError("boom"))
    result = _count_user_nodes(docs, "u1")
    assert result.status == "error"
    assert result.detail == "RuntimeError"


def test_count_user_nodes_top_level_only_iter():
    docs = _FakeListDocs(
        nodes=[
            {"owner_id": "u1", "properties": {}},
            {"owner_id": "u2", "properties": {}},
            {"properties": {}},
        ]
    )
    result = _count_user_nodes(docs, "u1")
    assert result == CountResult(value=1, status="ok")


def test_count_user_nodes_nested_only_iter():
    docs = _FakeListDocs(
        nodes=[
            {"properties": {"owner_id": "u1"}},
            {"properties": {"owner_id": "u2"}},
            {"properties": {"owner_id": "u1"}},
        ]
    )
    result = _count_user_nodes(docs, "u1")
    assert result == CountResult(value=2, status="ok")


# ---------------------------------------------------------------------------
# _count_user_sources
# ---------------------------------------------------------------------------


def test_count_user_sources_top_level_or_nested_iter():
    docs = _FakeListDocs(
        sources=[
            {"user_id": "u1"},                       # top-level only
            {"metadata": {"user_id": "u1"}},          # nested only
            {"user_id": "u2"},
            {"metadata": {"user_id": "u3"}},
            {"user_id": "u1", "metadata": {"user_id": "u1"}},  # both
        ]
    )
    result = _count_user_sources(docs, "u1")
    assert result == CountResult(value=3, status="ok")


def test_count_user_sources_timeout():
    docs = _FakeListDocs(raises=TimeoutError("slow"))
    result = _count_user_sources(docs, "u1")
    assert result.status == "timeout"


# ---------------------------------------------------------------------------
# _count_user_queries
# ---------------------------------------------------------------------------


def test_count_user_queries_and_recent_activity_read_real_audit_rows(tmp_path):
    """The rows come from the real document store, so the field names are the stored ones."""
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    docs = LocalSQLDocStore(str(tmp_path / "doc_store.db"))
    try:
        docs.log_event("query", "u1", {"n": 1})
        docs.log_event("ingest", "u1", {"n": 2})
        docs.log_event("query", "u2", {"n": 3})
        docs.log_event("query", "u1", {"n": 4})
        assert _count_user_queries(docs, "u1") == CountResult(value=2, status="ok")
        activity = _recent_activity(docs, "u1")
        assert sorted(row["details"]["n"] for row in activity) == [1, 2, 4]
        assert {row["event_type"] for row in activity} == {"query", "ingest"}
    finally:
        docs.close()


# ---------------------------------------------------------------------------
# _safe_count
# ---------------------------------------------------------------------------


def test_safe_count_ok():
    assert _safe_count(lambda: 7) == CountResult(value=7, status="ok")


def test_safe_count_exception_classified_as_error():
    def boom() -> int:
        raise RuntimeError("nope")

    result = _safe_count(boom)
    assert result.status == "error"
    assert result.detail == "RuntimeError"


def test_safe_count_timeout_classified():
    def slow() -> int:
        raise TimeoutError("deadline")

    result = _safe_count(slow)
    assert result.status == "timeout"


# ---------------------------------------------------------------------------
# CountResult.to_dict
# ---------------------------------------------------------------------------


def test_count_result_to_dict_omits_detail_when_none():
    assert CountResult(value=3, status="ok").to_dict() == {"value": 3, "status": "ok"}


def test_count_result_to_dict_includes_detail():
    out = CountResult(value=0, status="error", detail="bad").to_dict()
    assert out == {"value": 0, "status": "error", "detail": "bad"}
