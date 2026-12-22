"""#569: the latency warning of a BM25 search over its budget.

Design: docs/issue-569-common-term-latency.md and, for the condition and the text,
docs/issue-827-bm25-latency-warning-scope.md. A search over the budget says so in a
warning and returns the same hits as a fast search. The warning depends on the
elapsed time only, and its text names only the fixed budget (#827).
"""

from __future__ import annotations

import logging
import sqlite3
from types import SimpleNamespace

import pytest

from opencrab.stores import _node_bm25_sqlite as nbm
from tests.test_node_bm25_prune import _search, _shape, _skewed, _store

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 43, 0),
    reason="FTS5 contentless_delete needs SQLite 3.43 or newer",
)

LEG_TEXT = "BM25 latency over budget: the search took longer than 500 ms"
PROBE_TEXT = "BM25 latency over budget: the search took longer than 2000 ms"


def test_budgets_follow_the_latency_requirement():
    """docs/issue-542-search-baseline.md 4.3: BM25 leg 500 ms. The auto request gets 2500 ms
    and the probe leaves the leg budget of the query that follows it."""
    assert nbm.LEG_BUDGET_MS == 500.0
    assert nbm.PROBE_BUDGET_MS + nbm.LEG_BUDGET_MS == 2500.0


def test_slow_search_names_the_budget(tmp_path, monkeypatch):
    store = _store(tmp_path)
    _skewed(store)
    common, rare = "alpha beta gamma", "qxrare"
    # A search inside the budget has no latency warning.
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 1e9)
    _hits, warnings = _search(store, common, ["pa"], limit=10)
    assert warnings == []
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", -1.0)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", -1.0)
    hits, warnings = _search(store, common, ["pa"], limit=10)
    assert warnings == ["BM25 latency over budget: the search took longer than -1 ms"]
    # The hits equal the hits of a search that is fast enough.
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 10**9)
    fast, fast_warnings = _search(store, common, ["pa"], limit=10)
    assert fast_warnings == [] and _shape(hits) == _shape(fast)
    # #827: a query without a common term gets the same warning when it is slow.
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", -1.0)
    assert len(_search(store, rare, ["pa"], limit=10)[1]) == 1
    # A query term that is not in the index, or a scope without documents, too.
    assert len(_search(store, "qzxnotindexed", ["pa"], limit=10)[1]) == 1
    assert len(_search(store, common, ["no-such-pack"], limit=10)[1]) == 1
    # The per-pack probe reads its own budget.
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", 10**9)
    assert _search(store, common, ["pa"], limit=10, per_pack=True)[1] == []
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", -1.0)
    assert len(_search(store, common, ["pa"], limit=10, per_pack=True)[1]) == 1


def test_the_warning_does_not_follow_the_common_term_rule(tmp_path, monkeypatch):
    """#827: the pruner's full-scan bound still chooses paths, but it no longer decides
    whether a slow search warns (``qxrare``: 60 of 460 documents, 150 occurrences)."""
    from opencrab.stores import _node_bm25_prune as prune

    store = _store(tmp_path)
    _skewed(store)
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", -1.0)
    monkeypatch.setattr(nbm, "PROBE_BUDGET_MS", -1.0)
    seen = set()
    for bound in (200, 150, 149):
        monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", bound)
        for per_pack in (False, True):
            _hits, warnings = _search(store, "qxrare", ["pa"], limit=10, per_pack=per_pack)
            assert len(warnings) == 1
            seen.add(warnings[0])
    assert seen == {"BM25 latency over budget: the search took longer than -1 ms"}


class _Clock:
    """A clock that reads 0 at the start of the search and ``ms`` milliseconds at its end."""

    def __init__(self, ms):
        self._reads = iter([0.0, ms / 1000.0])

    def perf_counter(self):
        return next(self._reads)


def _timed_search(monkeypatch, ms, *, per_pack=False, earlier=()):
    """``nbm.search`` with a body that takes ``ms``."""

    def body(conn, row_to_node, question, **kwargs):
        return [], list(earlier)

    monkeypatch.setattr(nbm, "_search", body)
    monkeypatch.setattr(nbm, "time", SimpleNamespace(perf_counter=_Clock(ms).perf_counter))
    return nbm.search(None, None, "q", pack_ids=["pa"], spaces=None, limit=1,
                      per_pack=per_pack)[1]


def test_the_warning_needs_only_a_time_over_the_budget(monkeypatch):
    assert _timed_search(monkeypatch, 500) == []  # the budget itself is within it
    assert _timed_search(monkeypatch, 501) == [LEG_TEXT]
    assert _timed_search(monkeypatch, 2000, per_pack=True) == []
    assert _timed_search(monkeypatch, 2001, per_pack=True) == [PROBE_TEXT]


def test_the_warning_text_has_no_elapsed_time(monkeypatch):
    """#827: the response budget measures the response, so the text must not grow or
    shrink with the clock. Two slow searches give the same text."""
    assert _timed_search(monkeypatch, 501) == _timed_search(monkeypatch, 99_999) == [LEG_TEXT]
    assert _timed_search(monkeypatch, 2001, per_pack=True) == \
        _timed_search(monkeypatch, 123_456, per_pack=True) == [PROBE_TEXT]


def test_the_server_log_keeps_the_elapsed_time(monkeypatch, caplog):
    with caplog.at_level(logging.INFO, logger=nbm.__name__):
        _timed_search(monkeypatch, 750)
    assert [r.getMessage() for r in caplog.records] == [
        "node BM25 search over budget: 750 ms against 500 ms (per_pack=False)"]


def test_the_warning_follows_the_earlier_warnings(monkeypatch):
    warnings = _timed_search(monkeypatch, 750, earlier=("earlier one",))
    assert warnings == ["earlier one", LEG_TEXT]


def test_probe_latency_warning_has_its_own_selection_code(monkeypatch):
    """A slow probe over a complete index must not read as incomplete coverage: the fault
    harness excuses a wrong pack only for the coverage code."""
    from unittest.mock import MagicMock

    from opencrab.services import pack_selection as ps

    assert nbm.SLOW_WARNING.startswith(ps.PROBE_LATENCY_PREFIX)
    assert not nbm.PENDING_WARNING.startswith(ps.PROBE_LATENCY_PREFIX)
    assert ps.mcp_warning_text(ps.PackWarning(ps.AUTO_PACK_PROBE_SLOW))
    assert ps.cli_warning_text(ps.PackWarning(ps.AUTO_PACK_PROBE_SLOW))
    slow = nbm.SLOW_WARNING.format(budget=2000)
    coverage = nbm.PENDING_WARNING.format(n=1)
    monkeypatch.setattr(
        "opencrab.pack.ownership.list_packs_for",
        lambda sql, principal: [{"pack_id": "pack-a", "title": "x", "description": "y"}],
    )

    def codes(probe_warnings):
        class Hybrid:
            def _bm25_search_per_pack_with_warnings(self, question, spaces, limit, *, pack_ids):
                return ({"pack-a": [{"pack_id": "pack-a", "text": "zzword", "score": 3.5}]},
                        probe_warnings)

            def _fts_search(self, question, spaces, limit, *, pack_ids):
                return []

        sel = ps.resolve_packs(
            "zzword", None, True, False, "/tmp", scope=frozenset({"pack-a"}),
            raise_on_error=False, sql=MagicMock(), principal=MagicMock(), hybrid=Hybrid(),
            spaces=None)
        assert sel.effective_pack_ids == ["pack-a"]
        return [w.code for w in sel.warnings]

    assert codes([]) == []
    assert codes([slow]) == [ps.AUTO_PACK_PROBE_SLOW]
    assert codes([coverage]) == [ps.AUTO_PACK_PROBE_COVERAGE]
    assert codes([coverage, slow]) == [ps.AUTO_PACK_PROBE_COVERAGE, ps.AUTO_PACK_PROBE_SLOW]


def test_selection_wording_names_no_cause():
    """#827: the probe warning does not claim common terms, a judgment of the whole index."""
    from opencrab.services import pack_selection as ps

    for text in (ps.mcp_warning_text(ps.PackWarning(ps.AUTO_PACK_PROBE_SLOW)),
                 ps.cli_warning_text(ps.PackWarning(ps.AUTO_PACK_PROBE_SLOW))):
        assert "latency budget" in text
        assert "common" not in text
