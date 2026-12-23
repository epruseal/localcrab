"""#89: an operator can see how often the local fallback served the embeddings.

The chain counted fallback calls, but nothing read the count. These tests
cover the process counts, the authenticated ``GET /status`` on both HTTP apps,
and the last line of ``opencrab ingest``. No test calls a real embedding
server or loads a model.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from _vec_helpers import MockEF, build_vector_store
from click.testing import CliRunner
from fastapi.testclient import TestClient

from opencrab.auth import bootstrap_local_user
from opencrab.cli import EXIT_PARTIAL_FAILURE, main
from opencrab.config import get_settings
from opencrab.mcp import http_app
from opencrab.mcp import tools as tools_pkg
from opencrab.stores import resilient_embedding
from opencrab.stores.resilient_embedding import EmbeddingUsage, ResilientEmbeddingFunction
from opencrab.stores.sql_store import SQLStore
from tests.test_issue627_tool_argument_validation import _app

DIM = 32
HOST = "embed-host.invalid"


class _EF:
    """An endpoint that can fail. The error text holds the address."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0
        self._ef = MockEF(DIM)

    def __call__(self, input: list[str]) -> list[list[float]]:
        self.calls += 1
        if self.fail:
            raise RuntimeError(f"http://{HOST}:1234/v1 refused")
        return self._ef(input)


class _Clock:
    """A clock that moves one second at each reading."""

    def __init__(self) -> None:
        self.at = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.at += timedelta(seconds=1)
        return self.at


def _second(n: int) -> str:
    return f"2026-01-01T00:00:{n:02d}+00:00"


@pytest.fixture
def usage(monkeypatch) -> EmbeddingUsage:
    """A fresh process count. Other tests of the same process also embed."""
    fresh = EmbeddingUsage(now=_Clock())  # counting_since reads second 1
    monkeypatch.setattr(resilient_embedding, "PROCESS_USAGE", fresh)
    monkeypatch.setattr(http_app, "PROCESS_USAGE", fresh)
    return fresh


def _counts(usage: EmbeddingUsage) -> tuple[int, int, int, int]:
    snap = usage.snapshot()
    return (
        snap["primary_calls"],
        snap["primary_failures"],
        snap["fallback_calls"],
        snap["fallback_failures"],
    )


# ---------------------------------------------------------------------------
# The counts
# ---------------------------------------------------------------------------


def test_a_fresh_count_is_zero_and_has_no_times(usage):
    assert usage.snapshot() == {
        "counting_since": _second(1),
        "primary_calls": 0,
        "primary_failures": 0,
        "fallback_calls": 0,
        "fallback_failures": 0,
        "last_primary_at": None,
        "last_primary_failure_at": None,
        "last_fallback_at": None,
        "fallback_since": None,
    }


def test_failure_fallback_and_recovery(usage):
    """Remote failure, two fallback calls, then the remote serves again."""
    remote = _EF(fail=True)
    chain = ResilientEmbeddingFunction(primary=[remote], fallback=_EF(), health_ttl=1000)

    chain(["a"])
    snap = usage.snapshot()
    assert _counts(usage) == (0, 1, 1, 0)
    assert snap["last_primary_failure_at"] == _second(2)
    assert snap["last_fallback_at"] == snap["fallback_since"] == _second(3)
    assert snap["last_primary_at"] is None

    chain(["b"])  # the chain skips the remote: no attempt, so no new failure
    snap = usage.snapshot()
    assert remote.calls == 1
    assert _counts(usage) == (0, 1, 2, 0)
    assert snap["last_fallback_at"] == _second(4)
    assert snap["fallback_since"] == _second(3), "the first fallback call sets the time"

    remote.fail = False
    chain._unhealthy_until[0] = 0.0
    chain(["c"])
    snap = usage.snapshot()
    assert _counts(usage) == (1, 1, 2, 0)
    assert snap["last_primary_at"] == _second(5)
    assert snap["fallback_since"] is None
    assert snap["last_fallback_at"] == _second(4), "recovery keeps the last fallback time"


def test_each_failed_remote_counts_and_the_next_one_can_serve(usage):
    chain = ResilientEmbeddingFunction(primary=[_EF(fail=True), _EF()], fallback=_EF())
    chain(["a"])
    assert _counts(usage) == (1, 1, 0, 0)
    assert usage.snapshot()["fallback_since"] is None


def test_a_failed_fallback_is_not_a_served_call(usage):
    chain = ResilientEmbeddingFunction(primary=[_EF(fail=True)], fallback=_EF(fail=True))
    with pytest.raises(RuntimeError):
        chain(["a"])
    snap = usage.snapshot()
    assert _counts(usage) == (0, 1, 0, 1)
    assert chain.fallback_calls == 0
    assert snap["last_fallback_at"] is None and snap["fallback_since"] is None


def test_a_failure_does_not_move_fallback_since(usage):
    usage.fallback_succeeded()
    since = usage.snapshot()["fallback_since"]
    assert since is not None
    usage.primary_failed()
    usage.fallback_failed()
    assert usage.snapshot()["fallback_since"] == since


def test_a_slow_fallback_that_ends_after_recovery_sets_the_time_again(usage):
    """The order of completion decides. The document states this limit."""
    usage.fallback_succeeded()
    usage.primary_succeeded()
    usage.fallback_succeeded()
    snap = usage.snapshot()
    assert snap["fallback_since"] == snap["last_fallback_at"] == _second(4)


def test_a_long_text_in_many_windows_is_one_call(usage):
    chain = ResilientEmbeddingFunction(primary=[_EF()], fallback=_EF())
    chain(["x" * (resilient_embedding.EMBED_WINDOW_CHARS * 3), "short"])
    assert _counts(usage) == (1, 0, 0, 0)


def test_empty_input_counts_nothing(usage):
    ResilientEmbeddingFunction(primary=[_EF()], fallback=_EF())([])
    assert _counts(usage) == (0, 0, 0, 0)


def test_two_chains_share_the_process_count_and_keep_their_own(usage):
    good = ResilientEmbeddingFunction(primary=[_EF()], fallback=_EF())
    bad = ResilientEmbeddingFunction(primary=[_EF(fail=True)], fallback=_EF())
    good(["a"])
    bad(["a"])
    assert _counts(usage) == (1, 1, 1, 0)
    assert (good.primary_calls, good.fallback_calls) == (1, 0)
    assert (bad.primary_calls, bad.fallback_calls) == (0, 1)


class _LockChecked(EmbeddingUsage):
    """Records each use of a count, a time or the clock without the lock."""

    unlocked: list[str] | None = None

    def _check(self, name: str) -> None:
        found = object.__getattribute__(self, "unlocked")
        if found is not None and name.startswith("_") and not name.startswith("__"):
            lock = object.__getattribute__(self, "_lock")
            if name not in ("_lock", "_check") and not lock.locked():
                found.append(name)

    def __getattribute__(self, name: str):
        object.__getattribute__(self, "_check")(name)
        return object.__getattribute__(self, name)

    def __setattr__(self, name: str, value) -> None:
        object.__getattribute__(self, "_check")(name)
        object.__setattr__(self, name, value)


@pytest.mark.parametrize(
    "method",
    ["primary_succeeded", "primary_failed", "fallback_succeeded", "fallback_failed", "snapshot"],
)
def test_every_count_and_time_is_used_under_the_lock(method):
    """An unlocked step could lose a count, or put an older time over a newer one."""
    usage = _LockChecked()
    object.__setattr__(usage, "unlocked", [])
    getattr(usage, method)()
    assert object.__getattribute__(usage, "unlocked") == []


def test_counts_from_many_threads_are_complete(usage):
    good = ResilientEmbeddingFunction(primary=[_EF()], fallback=_EF())
    bad = ResilientEmbeddingFunction(primary=[_EF(fail=True)], fallback=_EF(), health_ttl=1000)
    threads, rounds = 8, 50
    start = threading.Barrier(threads)

    def work() -> None:
        start.wait(timeout=30)
        for _ in range(rounds):
            good(["a"])
            bad(["a"])

    pool = [threading.Thread(target=work) for _ in range(threads)]
    for t in pool:
        t.start()
    for t in pool:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in pool)
    snap = usage.snapshot()
    assert snap["primary_calls"] == good.primary_calls == threads * rounds
    assert snap["fallback_calls"] == bad.fallback_calls == threads * rounds


# ---------------------------------------------------------------------------
# GET /status on both HTTP apps
# ---------------------------------------------------------------------------


@pytest.fixture
def secret(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    get_settings.cache_clear()
    sql = SQLStore(f"sqlite:///{tmp_path}/opencrab.db")
    _user_id, token = bootstrap_local_user(sql)
    sql.close()

    def refuse():
        raise AssertionError("/status must not build the tool context")

    monkeypatch.setattr(tools_pkg, "_get_context", refuse)
    yield token
    get_settings.cache_clear()


@pytest.fixture(params=["serve", "rest"])
def client(request, secret):
    with _app(request.param) as app:
        # No ``with`` for the client: the startup work of the apps is not under test.
        yield TestClient(app, raise_server_exceptions=False)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("path", ["/status", "/status/"])
def test_status_shows_the_counts_of_the_process(client, secret, usage, path):
    ResilientEmbeddingFunction(primary=[_EF(fail=True)], fallback=_EF())(["a"])
    resp = client.get(path, headers=_auth(secret), follow_redirects=False)
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json() == {"embedding": usage.snapshot()}
    assert resp.json()["embedding"]["fallback_calls"] == 1


def test_status_holds_no_address_and_no_token(client, secret, usage):
    ResilientEmbeddingFunction(primary=[_EF(fail=True)], fallback=_EF())(["a"])
    body = client.get("/status", headers=_auth(secret)).text
    assert HOST not in body and "refused" not in body and secret not in body
    for value in json.loads(body)["embedding"].values():
        # Only numbers, times and null leave the process.
        assert value is None or isinstance(value, int) or datetime.fromisoformat(value)


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
def test_status_needs_a_valid_token(client, usage, headers):
    resp = client.get("/status", headers=headers)
    assert resp.status_code == 401
    assert resp.headers["cache-control"] == "no-store"
    assert "embedding" not in resp.text


def test_status_refuses_a_foreign_origin(client, secret, usage):
    resp = client.get("/status", headers={**_auth(secret), "Origin": "https://evil.example"})
    assert resp.status_code == 403
    assert resp.headers["cache-control"] == "no-store"
    assert "embedding" not in resp.text


def test_status_refuses_other_methods_without_a_cacheable_answer(client, secret, usage):
    resp = client.post("/status", headers=_auth(secret))
    assert resp.status_code == 405
    assert resp.headers["cache-control"] == "no-store"


def test_an_unexpected_status_error_is_not_cacheable(client, secret, usage, monkeypatch):
    def broken():
        raise RuntimeError(HOST)

    monkeypatch.setattr(usage, "snapshot", broken)
    resp = client.get("/status", headers=_auth(secret))
    assert resp.status_code == 500
    assert resp.headers["cache-control"] == "no-store"
    assert HOST not in resp.text


def test_status_opens_no_other_store(client, secret, usage, tmp_path):
    before = {p.name for p in tmp_path.iterdir()}
    assert client.get("/status", headers=_auth(secret)).status_code == 200
    new = {p.name for p in tmp_path.iterdir()} - before
    assert {name for name in new if not name.startswith("opencrab.db")} == set()


# ---------------------------------------------------------------------------
# The last line of ``opencrab ingest``
# ---------------------------------------------------------------------------


@pytest.fixture
def ingest(secret, usage, tmp_path, src_dir):
    """Run ``ingest`` on ``files`` with a chain of the given endpoints."""

    def run(remote: _EF, fallback: _EF, files: dict[str, str]):
        for name, text in files.items():
            (src_dir / name).write_text(text, encoding="utf-8")
        chain = ResilientEmbeddingFunction(primary=[remote], fallback=fallback)
        store = build_vector_store("sqlite-vec", tmp_path, dim=DIM, ef=chain)
        with patch("opencrab.stores.factory.make_vector_store", return_value=store):
            return CliRunner().invoke(main, ["ingest", str(src_dir), "-e", ".txt"])

    return run


def _summary(result) -> list[str]:
    text = " ".join(result.output.split())
    start = text.find("Embedding calls:")
    return [] if start < 0 else [text[start:]]


def test_ingest_reports_a_clean_run(ingest, usage):
    usage.fallback_succeeded()  # earlier work of the process is not part of this run
    result = ingest(_EF(), _EF(), {"a.txt": "one", "b.txt": "two"})
    assert result.exit_code == 0, result.output
    calls = usage.snapshot()["primary_calls"]
    assert calls > 0
    assert _summary(result) == [
        f"Embedding calls: remote {calls} (failed 0), local fallback 0 (failed 0)"
    ]


def test_ingest_reports_the_fallback(ingest, usage):
    result = ingest(_EF(fail=True), _EF(), {"a.txt": "one"})
    assert result.exit_code == 0, result.output
    _, failed, served, _ = _counts(usage)
    assert failed > 0 and served > 0
    assert _summary(result) == [
        f"Embedding calls: remote 0 (failed {failed}), local fallback {served} (failed 0)"
    ]


def test_ingest_reports_failures_when_nothing_served(ingest, usage):
    result = ingest(_EF(fail=True), _EF(fail=True), {"a.txt": "one"})
    _, failed, served, fallback_failed = _counts(usage)
    assert served == 0 and fallback_failed > 0
    assert _summary(result) == [
        f"Embedding calls: remote 0 (failed {failed}), "
        f"local fallback 0 (failed {fallback_failed})"
    ]


def test_ingest_reports_before_the_partial_failure_exit(ingest, usage):
    from opencrab.pack import source_writer

    real = source_writer.write_source

    def fail_on_b(*args, **kwargs):
        if "two" in args or "two" in kwargs.values():
            raise RuntimeError("write failed")
        return real(*args, **kwargs)

    with patch("opencrab.pack.source_writer.write_source", side_effect=fail_on_b):
        result = ingest(_EF(), _EF(), {"a.txt": "one", "b.txt": "two"})
    assert result.exit_code == EXIT_PARTIAL_FAILURE, result.output
    assert "Ingested 1/2 files." in result.output
    calls = usage.snapshot()["primary_calls"]
    assert calls > 0
    assert _summary(result) == [
        f"Embedding calls: remote {calls} (failed 0), local fallback 0 (failed 0)"
    ]


def test_ingest_is_silent_when_it_embeds_nothing(ingest):
    result = ingest(_EF(), _EF(), {"empty.txt": "  \n"})
    assert result.exit_code == 0, result.output
    assert "Ingested 0/1 files." in result.output
    assert _summary(result) == []


@pytest.mark.parametrize(
    ("counts", "style"),
    [((1, 0, 0, 0), "cyan"), ((1, 1, 0, 0), "yellow"), ((0, 0, 1, 0), "yellow"), ((0, 0, 0, 1), "yellow")],
)
def test_the_summary_is_yellow_when_the_remote_did_not_serve_everything(counts, style):
    from opencrab import cli

    keys = ("primary_calls", "primary_failures", "fallback_calls", "fallback_failures")
    with patch.object(cli, "console") as console:
        cli._report_embedding_usage(dict.fromkeys(keys, 0), dict(zip(keys, counts, strict=True)))
    line = console.print.call_args.args[0]
    assert line.startswith(f"[{style}]") and line.endswith(f"[/{style}]")
