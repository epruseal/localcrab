"""Query warning when the local fallback model embeds the question (#709).

The local GGUF fallback can return a slightly different vector from the remote
embedding server for the same text, so vector scores, the
order and the top set of a hybrid query can change when the fallback serves the
question. The query outcome says so in ``warnings``. The record is per call and
per thread, so a concurrent query on another thread never sees it.
"""

from __future__ import annotations

import threading
from typing import Any
from unittest.mock import MagicMock

from opencrab.ontology.leg_failure import VECTOR_FAILED
from opencrab.ontology.query import HybridQuery
from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction

_PRIMARY_BASE = "http://primary-host.example:1234/v1"
_PRIMARY_ERROR = "primary-host refused: secret-detail"


class _Primary:
    """Remote primary double. Without a script it fails for any text that
    contains ``fallback``. With a script, each call takes the next entry:
    True fails the call, False serves it."""

    api_base = _PRIMARY_BASE

    def __init__(self, script: list[bool] | None = None) -> None:
        self.script = script

    def __call__(self, input: list[str]) -> list[list[float]]:
        if self.script is not None:
            fail = self.script.pop(0)
        else:
            fail = any("fallback" in text for text in input)
        if fail:
            raise RuntimeError(_PRIMARY_ERROR)
        return [[1.0, 0.0] for _ in input]

    def name(self) -> str:
        return "kure_v1"


class _Fallback:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0

    def __call__(self, input: list[str]) -> list[list[float]]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("fallback model missing")
        return [[0.0, 1.0] for _ in input]

    def name(self) -> str:
        return "kure_v1"


def _ef(
    *, fallback_fails: bool = False, script: list[bool] | None = None
) -> ResilientEmbeddingFunction:
    # health_ttl=0 and max_backoff=0: a failed primary is tried again on the
    # next call, so the question text (or the script) alone decides which
    # backend serves each call.
    return ResilientEmbeddingFunction(
        primary=[_Primary(script)],
        fallback=_Fallback(fail=fallback_fails),
        health_ttl=0.0,
        max_backoff=0.0,
    )


def _store(ef: ResilientEmbeddingFunction, before: Any = None, after: Any = None) -> MagicMock:
    """Vector store double that embeds the question in the caller's thread,
    as the sqlite-vec and pgvector stores do."""
    store = MagicMock()
    store.available = True

    def query(*, query_text: str, n_results: int, where: Any = None) -> list[dict]:
        if before is not None:
            before(query_text)
        ef([query_text])
        if after is not None:
            after(query_text)
        return [
            {
                "id": "v1",
                "document": "doc",
                "metadata": {"pack_id": "pack-a", "node_id": "n1"},
                "distance": 0.1,
            }
        ]

    store.query = MagicMock(side_effect=query)
    return store


def _hybrid(store: MagicMock) -> HybridQuery:
    graph = MagicMock()
    graph.available = False
    return HybridQuery(store, graph)


def _embedding_warnings(warnings: list[str]) -> list[str]:
    return [w for w in warnings if w.startswith("embedding:")]


def _ask(hybrid: HybridQuery, question: str) -> list[str]:
    outcome = hybrid.query(question, pack_ids=["pack-a"], use_bm25=False, use_fts=False)
    assert [r.node_id for r in outcome.results] == ["n1"]
    return outcome.warnings


def test_fallback_embedding_adds_one_warning() -> None:
    hybrid = _hybrid(_store(_ef()))

    warnings = _embedding_warnings(_ask(hybrid, "fallback question"))

    assert len(warnings) == 1


def test_primary_embedding_adds_no_warning() -> None:
    hybrid = _hybrid(_store(_ef()))

    assert _embedding_warnings(_ask(hybrid, "plain question")) == []


def test_warning_does_not_follow_the_previous_call() -> None:
    hybrid = _hybrid(_store(_ef()))

    assert len(_embedding_warnings(_ask(hybrid, "fallback question"))) == 1
    assert _embedding_warnings(_ask(hybrid, "plain question")) == []
    assert len(_embedding_warnings(_ask(hybrid, "fallback question"))) == 1


def test_warning_names_no_endpoint_and_no_error_text() -> None:
    hybrid = _hybrid(_store(_ef()))

    (warning,) = _embedding_warnings(_ask(hybrid, "fallback question"))

    assert _PRIMARY_BASE not in warning
    assert "primary-host" not in warning
    assert _PRIMARY_ERROR not in warning
    assert "http" not in warning
    # The warning says what happened, not only that something did.
    assert "fallback" in warning
    assert "score" in warning


def _retrying_store(ef: ResilientEmbeddingFunction) -> MagicMock:
    """Vector store double whose first call embeds the question and then
    rejects the filter. The vector leg then asks again, and the second call
    embeds the question again and returns a hit."""
    store = MagicMock()
    store.available = True
    calls = {"n": 0}

    def query(*, query_text: str, n_results: int, where: Any = None) -> list[dict]:
        calls["n"] += 1
        ef([query_text])
        if calls["n"] == 1:
            raise RuntimeError("where rejected")
        return [
            {
                "id": "v1",
                "document": "doc",
                "metadata": {"pack_id": "pack-a", "node_id": "n1"},
                "distance": 0.1,
            }
        ]

    store.query = MagicMock(side_effect=query)
    return store


def test_retry_served_by_primary_after_fallback_attempt_adds_no_warning() -> None:
    """The returned hits come from the retry. Its vector came from the primary."""
    store = _retrying_store(_ef(script=[True, False]))

    warnings = _embedding_warnings(_ask(_hybrid(store), "question"))

    assert store.query.call_count == 2
    assert warnings == []


def test_retry_served_by_fallback_after_primary_attempt_adds_warning() -> None:
    store = _retrying_store(_ef(script=[False, True]))

    warnings = _embedding_warnings(_ask(_hybrid(store), "question"))

    assert store.query.call_count == 2
    assert len(warnings) == 1


def test_failed_fallback_adds_no_warning() -> None:
    """A fallback that raises made no query vector. The vector leg fails (#1128)
    and the warning would describe a vector that does not exist."""
    store = MagicMock()
    store.available = True
    ef = _ef(fallback_fails=True)

    def query(*, query_text: str, n_results: int, where: Any = None) -> list[dict]:
        ef([query_text])
        return []

    store.query = MagicMock(side_effect=query)
    outcome = _with_a_working_keyword_leg(store).query("fallback question", pack_ids=["pack-a"], use_fts=False)

    assert outcome.warnings == [VECTOR_FAILED]


def _with_a_working_keyword_leg(store: MagicMock) -> HybridQuery:
    """One leg must work, or the query has no answer to look at."""
    hybrid = _hybrid(store)
    hybrid._doc_store = MagicMock(supports_keyword=False)
    hybrid._bm25_search = lambda *args, **kwargs: []  # type: ignore[method-assign]
    return hybrid


def test_failed_retry_after_fallback_attempt_adds_no_warning() -> None:
    """The fallback embedded the first attempt, then the store call failed.
    The retry also failed, so the vector leg failed. No vector score
    exists, so the trace from the first attempt must not become a warning."""
    store = MagicMock()
    store.available = True
    ef = _ef()
    calls = {"n": 0}

    def query(*, query_text: str, n_results: int, where: Any = None) -> list[dict]:
        calls["n"] += 1
        if calls["n"] == 1:
            ef([query_text])
        raise RuntimeError("store unavailable")

    store.query = MagicMock(side_effect=query)
    outcome = _with_a_working_keyword_leg(store).query("fallback question", pack_ids=["pack-a"], use_fts=False)

    assert store.query.call_count == 2
    assert outcome.results == []
    assert outcome.warnings == [VECTOR_FAILED]


def _run_ordered(first: str, second: str) -> dict[str, list[str]]:
    """Two threads share one embedding function and one HybridQuery. Both
    queries are inside their vector leg before either embeds. Then ``first``
    embeds, and ``second`` embeds only after that."""
    ef = _ef()
    first_entered = threading.Event()
    second_entered = threading.Event()
    first_embedded = threading.Event()

    def before(question: str) -> None:
        if question == first:
            first_entered.set()
            assert second_entered.wait(10)
        else:
            second_entered.set()
            assert first_embedded.wait(10)

    def after(question: str) -> None:
        if question == first:
            first_embedded.set()

    hybrid = _hybrid(_store(ef, before, after))
    out: dict[str, list[str]] = {}
    errors: list[BaseException] = []

    def run(question: str, wait_for: threading.Event | None) -> None:
        try:
            if wait_for is not None:
                assert wait_for.wait(10)
            out[question] = _embedding_warnings(_ask(hybrid, question))
        except BaseException as exc:  # noqa: BLE001 -- reported below
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=(first, None)),
        threading.Thread(target=run, args=(second, first_entered)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert not errors, errors
    assert set(out) == {first, second}
    return out


def test_concurrent_primary_call_does_not_clear_fallback_warning() -> None:
    out = _run_ordered("fallback question", "plain question")

    assert len(out["fallback question"]) == 1
    assert out["plain question"] == []


def test_concurrent_fallback_call_does_not_leak_into_primary_query() -> None:
    out = _run_ordered("plain question", "fallback question")

    assert out["plain question"] == []
    assert len(out["fallback question"]) == 1


def test_trace_records_only_inside_its_block() -> None:
    from opencrab.stores.resilient_embedding import fallback_trace

    ef = _ef()
    ef(["fallback outside"])
    with fallback_trace() as trace:
        ef(["plain inside"])
    assert trace.last_from_fallback is False

    with fallback_trace() as trace:
        ef(["fallback inside"])
    assert trace.last_from_fallback is True


def test_closed_trace_does_not_take_later_calls() -> None:
    from opencrab.stores.resilient_embedding import fallback_trace

    ef = _ef()
    with fallback_trace() as trace:
        ef(["plain inside"])
    ef(["fallback after the block"])

    assert trace.last_from_fallback is False


def test_outer_trace_takes_calls_again_after_inner_block_closes() -> None:
    from opencrab.stores.resilient_embedding import fallback_trace

    ef = _ef()
    with fallback_trace() as outer:
        with fallback_trace() as inner:
            ef(["plain inside inner"])
        ef(["fallback after inner"])

    assert inner.last_from_fallback is False
    assert outer.last_from_fallback is True


def test_trace_keeps_the_backend_of_the_last_successful_call() -> None:
    from opencrab.stores.resilient_embedding import fallback_trace

    ef = _ef()
    with fallback_trace() as trace:
        ef(["fallback first"])
        ef(["plain second"])
    assert trace.last_from_fallback is False

    with fallback_trace() as trace:
        ef(["plain first"])
        ef(["fallback second"])
    assert trace.last_from_fallback is True

    failing = _ef(fallback_fails=True)
    with fallback_trace() as trace:
        failing(["plain first"])
        try:
            failing(["fallback second"])
        except RuntimeError:
            pass
    assert trace.last_from_fallback is False


class _OneVector:
    """Backend that returns one vector for any batch. A long text splits into
    several windows, so pooling then fails with IndexError."""

    api_base = _PRIMARY_BASE

    def __call__(self, input: list[str]) -> list[list[float]]:
        return [[1.0, 0.0]]

    def name(self) -> str:
        return "kure_v1"


_LONG_TEXT = "x" * 20000


def test_pooling_failure_keeps_the_previous_record() -> None:
    """A call that raises in pooling returned no vector to its caller, so the
    trace keeps the backend of the earlier successful call."""
    from opencrab.stores.resilient_embedding import fallback_trace

    ef = _ef()
    short_primary = ResilientEmbeddingFunction(
        primary=[_OneVector()], fallback=_Fallback(), health_ttl=0.0, max_backoff=0.0
    )
    with fallback_trace() as trace:
        ef(["fallback first"])
        try:
            short_primary([_LONG_TEXT])
        except IndexError:
            pass
        else:
            raise AssertionError("pooling did not fail")
    assert trace.last_from_fallback is True

    short_fallback = ResilientEmbeddingFunction(
        primary=[_Primary(script=[True])],
        fallback=_OneVector(),
        health_ttl=0.0,
        max_backoff=0.0,
    )
    with fallback_trace() as trace:
        ef(["plain first"])
        try:
            short_fallback([_LONG_TEXT])
        except IndexError:
            pass
        else:
            raise AssertionError("pooling did not fail")
    assert trace.last_from_fallback is False
