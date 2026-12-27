"""노드 BM25의 지연은 서버 기록에만 남긴다(#1318)."""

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


def test_the_budget_follows_the_latency_requirement():
    """docs/issue-542-search-baseline.md 4.3: BM25 leg 500 ms."""
    assert nbm.LEG_BUDGET_MS == 500.0


def test_slow_search_keeps_hits_and_warnings(tmp_path, monkeypatch):
    store = _store(tmp_path)
    _skewed(store)
    common, rare = "alpha beta gamma", "qxrare"
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", -1.0)
    hits, warnings = _search(store, common, ["pa"], limit=10)
    assert warnings == []
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", 10**9)
    fast, fast_warnings = _search(store, common, ["pa"], limit=10)
    assert fast_warnings == [] and _shape(hits) == _shape(fast)
    # 드문 낱말과 결과가 없는 질의에도 경고를 붙이지 않는다.
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", -1.0)
    assert _search(store, rare, ["pa"], limit=10)[1] == []
    assert _search(store, "qzxnotindexed", ["pa"], limit=10)[1] == []
    assert _search(store, common, ["no-such-pack"], limit=10)[1] == []


def test_no_latency_warning_on_either_search_path(tmp_path, monkeypatch):
    from opencrab.stores import _node_bm25_prune as prune

    store = _store(tmp_path)
    _skewed(store)
    monkeypatch.setattr(nbm, "LEG_BUDGET_MS", -1.0)
    for bound in (200, 150, 149):
        monkeypatch.setattr(prune, "FULL_SCAN_CF_MAX", bound)
        _hits, warnings = _search(store, "qxrare", ["pa"], limit=10)
        assert warnings == []


class _Clock:
    """A clock that reads 0 at the start of the search and ``ms`` milliseconds at its end."""

    def __init__(self, ms):
        self._reads = iter([0.0, ms / 1000.0])

    def perf_counter(self):
        return next(self._reads)


def _timed_search(monkeypatch, ms, *, earlier=()):
    """``nbm.search`` with a body that takes ``ms``."""

    def body(conn, row_to_node, question, **kwargs):
        return [], list(earlier)

    monkeypatch.setattr(nbm, "_search", body)
    monkeypatch.setattr(nbm, "time", SimpleNamespace(perf_counter=_Clock(ms).perf_counter))
    return nbm.search(None, None, "q", pack_ids=["pa"], spaces=None, limit=1)[1]


def test_the_server_log_keeps_the_elapsed_time(monkeypatch, caplog):
    with caplog.at_level(logging.INFO, logger=nbm.__name__):
        assert _timed_search(monkeypatch, 500) == []
        assert _timed_search(monkeypatch, 750) == []
    assert [r.getMessage() for r in caplog.records] == [
        "node BM25 search over budget: 750 ms against 500 ms"]


def test_slow_search_keeps_earlier_warnings(monkeypatch):
    from opencrab.ontology.leg_failure import BM25_FAILED
    from opencrab.ontology.query import _EMBED_FALLBACK_WARNING, _REFERENCE_MISSING

    earlier = [nbm.PENDING_WARNING.format(n=2), BM25_FAILED, _REFERENCE_MISSING.format("제3조"), _EMBED_FALLBACK_WARNING]
    assert _timed_search(monkeypatch, 750, earlier=earlier) == earlier


@pytest.mark.parametrize("entry", ["query", "rest", "cli"])
def test_budget_does_not_change_response(tmp_path, monkeypatch, caplog, entry):
    """예산을 넘겨도 MCP, REST와 CLI 응답은 글자까지 같다."""
    import json

    from tests._version_search_env import SearchEnv

    monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", "1")
    env = SearchEnv(tmp_path, monkeypatch, install=False)
    try:
        env.seed_node("n", props={"title": "pinebell"})

        def answer(budget):
            monkeypatch.setattr(nbm, "LEG_BUDGET_MS", budget)
            if entry == "cli":
                result = env.cli("pinebell")
                assert result.exit_code == 0
                return result.stdout, result.stderr
            return json.dumps(getattr(env, entry)("pinebell"), ensure_ascii=False), ""

        fast = answer(1e9)
        assert json.loads(fast[0])["results"][0]["node_id"] == "n"
        with caplog.at_level(logging.INFO, logger=nbm.__name__):
            slow = answer(-1)
        assert any("ms against -1 ms" in r.getMessage() for r in caplog.records)
        assert slow == fast
    finally:
        env.close()
