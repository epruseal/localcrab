"""#542 fault injection harness: judge self test and the parts of the harness. The S0 end-to-end groups and
the signal timing tests are in the ``test_search_faults_*.py`` files (#1259).

Design: docs/issue-542-fault-injection.md, section 7.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import search_faults as faults
from tests import _search_faults_s0 as s0
from tests._search_memory_guard import skip_if_memory_was_low

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_judge_detects_every_planted_case():
    results = faults.selftest_cases()
    assert results, "selftest produced no cases"
    assert [(name, actual) for name, expected, actual in results if expected != actual] == []


def test_the_groups_cover_every_scenario_once_and_each_has_a_test_file():
    """#1259: 시나리오를 더했는데 어느 묶음도 돌리지 않으면 실패한다."""
    assert sorted(sid for group in s0.GROUPS for sid in s0.scenarios(group)) == sorted(faults.SCENARIOS)
    for group in s0.GROUPS:
        assert f'check_group(tmp_path, "{group}")' in (REPO_ROOT / f"tests/test_search_faults_{group}.py").read_text("utf-8")


@pytest.mark.parametrize("ended_by, rc", [("alarm", -signal.SIGALRM), ("parent", None)])
def test_a_child_that_stops_making_progress_names_its_place(tmp_path, ended_by, rc):
    """#1185: 시간 제한에 걸린 자식은 몇 번째이고 어떤 인자로 떴으며 어느 함수에서 멈췄는지를 실패 문장에 남긴다."""
    empty = tmp_path / "empty.env"
    empty.write_text("", encoding="utf-8")
    ctx = SimpleNamespace(root=tmp_path, corpus=tmp_path, empty_env=empty, child_timeout=120.0)
    sc = faults.Scenario(ctx, "C3")
    sc.dir.mkdir()
    child = sc.spawn("backfill", "--batch", "7", "--wait-go", stdin=True)
    assert child.wait_tag("waiting", 120), child.stderr_text()
    if ended_by == "alarm":
        child.signal(signal.SIGALRM)
    else:
        ctx.child_timeout = 0.1
    with pytest.raises(faults.NotInjectedError, match=rf"C3: child 1 backfill --batch 7 --wait-go timed out \(rc={rc}\)") as failed:
        sc.finish(child)
    assert "in _wait_go" in str(failed.value)


def test_a_child_that_waits_for_a_signal_wakes_up_often(monkeypatch, capsys):
    """#1185: 잠들기 바로 앞에 온 SIGINT는 그 잠이 끝나야 처리된다. 한 번의 잠이 길면 자식이 끝나지 않는다."""
    now, naps = [5.0], []
    monkeypatch.setattr(faults.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(faults.time, "sleep", lambda seconds: (naps.append(seconds), now.__setitem__(0, now[0] + seconds)))
    faults._stop_here("held", {"docs": 3}, 7)
    assert capsys.readouterr().out == '@@ held {"docs": 3}\n'
    assert max(naps) <= 0.1 and sum(naps) == pytest.approx(7, abs=0.1)


def test_the_failure_text_keeps_the_place_where_a_child_stopped():
    """#1185: 멈춘 자식의 스택이 줄마다 그대로 있어야 CI 기록만 보고 까닭을 안다."""
    stack = "\n".join(f'  File "f{n}.py", line {n} in g{n}' for n in range(60))
    report = {"reasons": ["not injected: ['C3']"], "scenarios": [{"id": "C3", "steps": [{"name": "injection", "checks": [
        {"name": "confirmed", "ok": False, "detail": f"timed out; stderr {stack}"}, {"name": "other", "ok": True, "detail": "정상"}]}]}]}
    text = s0.failure(report, SimpleNamespace(stdout="출력", stderr="오류"))
    assert isinstance(text, str) and stack in text and "C3 / injection / confirmed: timed out" in text and "정상" not in text
    assert text.startswith("[\"not injected: ['C3']\"]") and text.endswith("출력\n오류")


@pytest.mark.parametrize("then", ["sys.exit(0)", "time.sleep(600)"])
def test_a_child_over_the_limit_has_no_exit_status(tmp_path, monkeypatch, then):
    """#1185: 하네스의 상한이 지난 자식은 신호를 무시하고 정상으로 끝나거나 끝나지 않아도 시간 초과다."""
    code = (f"import signal, sys, time\nsignal.signal(signal.SIGALRM, lambda *_: {then})\n"
            "print('@@ up 1', flush=True)\nwhile True:\n    time.sleep(0.05)")  # 긴 잠 하나면 그 앞에 온 신호를 놓친다.
    popen = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    child = faults.Child(popen, tmp_path / "child.log", "stub")
    assert child.wait_tag("up", 60), child.stderr_text()
    if "sleep" in then:
        monkeypatch.setattr(faults, "ALARM_GRACE", 0.5)
    assert child.finish(0.1) is None
    assert popen.returncode == (0 if "exit" in then else -signal.SIGKILL)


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
