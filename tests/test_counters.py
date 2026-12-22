"""Unit tests for usage counter helpers in apps/api/main.py.

Covers:
  - unavailable store -> CountResult(status="unavailable")
  - timeout exception (by type name) -> status="timeout"
  - Generic exception -> status="error" with the type name as detail (#895)

The counted rows are in tests/test_issue960_usage_counts.py.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest  # noqa: E402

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


class _RaisingDocs:
    """Document store double: every count fails with the given exception."""

    available = True

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def _raise(self, *_args: str) -> int:
        raise self._exc

    count_nodes_by_owner = count_sources_by_user = count_audit_events = _raise


class _UnavailableDocs:
    available = False


# ---------------------------------------------------------------------------
# _count_user_nodes, _count_user_sources, _count_user_queries
# ---------------------------------------------------------------------------

_COUNTS = pytest.mark.parametrize("count", [_count_user_nodes, _count_user_sources, _count_user_queries])


@_COUNTS
def test_a_count_without_a_store_is_unavailable(count):
    assert count(_UnavailableDocs(), "u1") == CountResult(value=0, status="unavailable")


@_COUNTS
@pytest.mark.parametrize(("exc", "status"), [
    (TimeoutError("too slow"), "timeout"), (RuntimeError("boom"), "error"), (TypeError("boom"), "error"),
])
def test_a_failed_count_has_the_type_name_only(count, exc, status):
    # #895: detail carries the exception type name only, never its message.
    assert count(_RaisingDocs(exc), "u1") == CountResult(value=0, status=status, detail=type(exc).__name__)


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
