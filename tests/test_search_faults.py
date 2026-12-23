"""#542 fault injection harness: judge self test and S0 end to end.

Design: docs/issue-542-fault-injection.md, section 7.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import search_faults as faults
from tests._search_memory_guard import skip_if_memory_was_low

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_judge_detects_every_planted_case():
    results = faults.selftest_cases()
    assert results, "selftest produced no cases"
    assert [(name, actual) for name, expected, actual in results if expected != actual] == []


def _hit(node_id: str, score: float) -> dict:
    return {"node_id": node_id, "space": "evidence", "node_type": "Note", "score": score,
            "pack_id": "a", "text": node_id, "properties": {"pack_id": "a"}}


@pytest.mark.parametrize("name,got,expected", [
    ("same hits and order", ([_hit("x", 2.0), _hit("y", 1.0)], []), True),
    ("latency warning leaves the hits",
     ([_hit("x", 2.0), _hit("y", 1.0)], ["BM25 latency over budget: the search took longer than 500 ms"]), True),
    ("no hits", ([], []), False),
    ("no result", None, False),
    ("coverage warning", ([_hit("x", 2.0), _hit("y", 1.0)], ["BM25 coverage pending changes: 1"]), False),
    ("coverage among other warnings",
     ([_hit("x", 2.0), _hit("y", 1.0)], ["BM25 latency over budget: the search took longer than 500 ms", "BM25 coverage x"]), False),
    ("other order", ([_hit("y", 1.0), _hit("x", 2.0)], []), False),
    ("other score", ([_hit("x", 2.5), _hit("y", 1.0)], []), False),
    ("missing hit", ([_hit("x", 2.0)], []), False),
    ("extra hit", ([_hit("x", 2.0), _hit("y", 1.0), _hit("z", 0.5)], []), False),
])
def test_db_matches_oracle_judges_hits_and_coverage(name, got, expected):
    want = [_hit("x", 2.0), _hit("y", 1.0)]
    assert faults._db_matches_oracle(got, want) is expected, name


def _run(args: list[str], tmp_path: Path, script: str) -> subprocess.CompletedProcess:
    tmp = tmp_path / "tmp"
    tmp.mkdir(exist_ok=True)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", TMPDIR=str(tmp))
    return skip_if_memory_was_low(subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / script), *args],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=1500,
    ))


def _failed_checks(report: dict) -> list[tuple[str, str, str, object]]:
    """Return the failed checks of each scenario step, so a CI failure names the step that missed its injection."""
    return [(sc["id"], st["name"], c["name"], c["detail"])
            for sc in report.get("scenarios", []) for st in sc["steps"] for c in st["checks"] if not c["ok"]]


def _prepare_s0(tmp_path: Path) -> tuple[Path, Path]:
    corpus = tmp_path / "corpus"
    generated = _run(["generate", "--preset", "S0", "--seed", "542", "--out", str(corpus)],
                     tmp_path, "search_corpus.py")
    assert generated.returncode == 0, generated.stdout + generated.stderr
    work = tmp_path / "work"
    loaded = _run(["load", "--corpus", str(corpus), "--work", str(work)], tmp_path, "search_baseline.py")
    assert loaded.returncode == 0, loaded.stdout + loaded.stderr
    return corpus, work


@pytest.mark.parametrize("key,value,skipped", [("MemAvailable", 0, True), ("VmRSS", 1 << 62, False)])
def test_only_low_memory_skips_an_aborted_harness(tmp_path, key, value, skipped):
    """#563: the guard of the whole machine is not a defect. Every other abort stays a failure."""
    code = ("import sys; sys.path.insert(0, 'scripts'); import search_baseline as b; "
            f"b._read_kib = lambda path, key: {{{key!r}: {value}}}.get(key); "
            "import search_corpus as c; raise SystemExit(c.main(sys.argv[1:]))")
    (tmp_path / "tmp").mkdir()
    done = subprocess.run([sys.executable, "-c", code, "generate", "--preset", "S0", "--seed", "542",
                           "--out", str(tmp_path / "corpus")], cwd=REPO_ROOT, capture_output=True, text=True, timeout=300,
                          env=dict(os.environ, TMPDIR=str(tmp_path / "tmp")))
    assert done.returncode == 3 and "ABORTED" in done.stderr, (done.returncode, done.stderr)
    if skipped:
        with pytest.raises(pytest.skip.Exception, match="mem_available"):
            skip_if_memory_was_low(done)
    else:
        try:
            assert skip_if_memory_was_low(done) is done
        except pytest.skip.Exception as skip:  # an escaped skip would hide this failure
            pytest.fail(f"skipped another abort: {skip}")


def test_s0_fault_run_injects_every_scenario(tmp_path):
    corpus, work = _prepare_s0(tmp_path)

    report_path = tmp_path / "faults.json"
    ran = _run(["run", "--corpus", str(corpus), "--work", str(work), "--run-root", str(tmp_path / "faults"),
                "--out", str(report_path)], tmp_path, "search_faults.py")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["verdict"] == "COMPLETE", (report.get("reasons"), _failed_checks(report),
                                             ran.stdout[-3000:], ran.stderr[-3000:])
    assert ran.returncode == 0
    values = {s["id"]: s["value"] for s in report["scenarios"]}
    assert set(values) == set(faults.SCENARIOS)
    # Product verdicts are observations (design 7); only the injection is asserted.
    assert all(v != "not_injected" for v in values.values()), values
    assert all(v != "unavailable" or sid == "D1b" for sid, v in values.items()), values
    for scenario in report["scenarios"]:
        assert (tmp_path / "faults" / scenario["id"] / "result.json").exists()


_HEAVY = ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 2000) "
          "SELECT count(*) FROM c")


class _Counting:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> int:
        self.calls += 1
        return 0


def _slot_store(tmp_path):
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    return LocalSQLDocStore(str(tmp_path / "slot.db"))


def test_cancel_slot_follows_a_store_that_replaced_its_connection(tmp_path):
    """#781: an interrupted busy_timeout restore closes the store connection mid-call (CI C1)."""
    store = _slot_store(tmp_path)
    slot = faults._CancelSlot(store)
    old = store._conn
    handler = _Counting()

    def replace() -> str:
        old.execute(_HEAVY).fetchone()
        store._discard_conn(old)
        return "done"

    assert slot.call(handler, replace) == "done"
    assert handler.calls > 0
    assert slot.replaced == 1
    assert slot.state() is None
    new = store._conn
    assert new is not old
    seen = handler.calls
    new.execute(_HEAVY).fetchone()
    assert handler.calls == seen
    store.close()


def test_cancel_slot_clears_the_handler_and_reports_an_open_transaction(tmp_path):
    store = _slot_store(tmp_path)
    slot = faults._CancelSlot(store)
    conn = store._conn
    handler = _Counting()
    slot.call(handler, lambda: conn.execute("BEGIN"))
    assert slot.replaced == 0
    assert slot.state() == {"in_tx": True}
    conn.rollback()
    seen = handler.calls
    conn.execute(_HEAVY).fetchone()
    assert handler.calls == seen
    assert slot.state() is None
    store.close()


def test_cancel_slot_covers_the_read_connection_of_the_search(tmp_path):
    """#851: the node search reads on the read connection, so the handler goes there too."""
    store = _slot_store(tmp_path)
    slot = faults._CancelSlot(store)
    read_conn = store._fts_read_conn()
    handler = _Counting()
    slot.call(handler, lambda: read_conn.execute(_HEAVY).fetchone())
    seen = handler.calls
    assert seen > 0
    read_conn.execute(_HEAVY).fetchone()
    assert handler.calls == seen
    assert slot.state() is None
    read_conn.execute("BEGIN")
    assert slot.state() == {"read_in_tx": True}
    read_conn.rollback()
    store.close()


def test_cancel_slot_reports_a_replaced_connection_that_stays_open(tmp_path):
    store = _slot_store(tmp_path)
    slot = faults._CancelSlot(store)
    old = store._conn

    def swap() -> None:
        store._local.conn = store._new_conn()

    slot.call(_Counting(), swap)
    assert slot.replaced == 1
    assert slot.state() == {"replaced_connection_open": True}
    old.set_progress_handler(None, 0)
    old.close()
    store.close()


def _ignore_signals() -> None:
    """셸의 ``&``나 nohup처럼 신호를 무시하는 처분을 물려준다(#931)."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)


@pytest.mark.parametrize(("ro_delay", "budget_scale", "scenarios", "before"), [
    pytest.param("0.5", "1", "C3,K1", None, id="parent_stall"),
    pytest.param("0", "50", "C3", None, id="fast_runner"),
    pytest.param("5", "1", "K3", None, id="parent_stall_drain"),
    pytest.param("0", "1", "C3", _ignore_signals, id="ignoring_parent"),
])
def test_signal_injection_does_not_depend_on_runner_speed(tmp_path, ro_delay, budget_scale, scenarios, before):
    """#596, #597: the C3, K1 and K3 signals land on a live child when the parent stalls or the runner is fast.

    The child script stalls the parent after every progress read by ``ro_delay``
    seconds and scales the --max-seconds budget by ``budget_scale``. The harness
    has to confirm the injection of every selected scenario anyway. #931: also when
    the harness inherits ignored signals (``before``).
    """
    corpus, work = _prepare_s0(tmp_path)
    report_path = tmp_path / "faults.json"
    tmp = tmp_path / "tmp"
    tmp.mkdir(exist_ok=True)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", TMPDIR=str(tmp))
    ran = skip_if_memory_was_low(subprocess.run(
        [sys.executable, str(REPO_ROOT / "tests" / "search_faults_timing_child_596.py"), ro_delay, budget_scale,
         "run", "--corpus", str(corpus), "--work", str(work), "--run-root", str(tmp_path / "faults"),
         "--out", str(report_path), "--scenarios", scenarios],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=1500, preexec_fn=before))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["verdict"] == "COMPLETE", (report.get("reasons"), _failed_checks(report),
                                             ran.stdout[-3000:], ran.stderr[-3000:])
    values = {s["id"]: s["value"] for s in report["scenarios"]}
    assert set(values) == set(scenarios.split(","))
    assert all(v != "not_injected" for v in values.values()), values
