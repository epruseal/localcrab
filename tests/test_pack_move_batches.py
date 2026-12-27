"""연결성분의 배치 경계와 제한된 작업 기록을 검사한다."""
import base64
import hashlib
import json
import logging

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.stores import _node_bm25_sqlite as bm25
from tests.test_pack_move import _apply
from tests.test_pack_move import env as env  # noqa: F401


def _connected(env, cycle=False):
    with principal_scope(env.principal):
        builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
        for node in ("m", "independent"):
            builder.add_node("resource", "Document", node, {"title": node}, pack_id="alpha")
    with env.shared.unit_of_work() as conn:
        bm25.drain(conn, env.docs._row_to_node, 100)
        for left, right in [("a", "m"), ("m", "z")] + ([("z", "a")] if cycle else []):
            conn.execute("INSERT INTO graph_edges(from_type,from_id,relation,to_type,to_id,properties) VALUES (?,?,?,?,?,?)",
                         ("Document", left, "cites", "Document", right, '{"pack_id":"alpha"}'))
    return env.mover.plan("alpha", "destination-long", node_ids=["a", "m", "z", "independent"], batch_rows=1)


def _receipt(env):
    return hashlib.sha256(env.manifest.read_bytes()).hexdigest()


@pytest.mark.parametrize("cycle", [False, True])
def test_components_stay_visible_at_every_boundary(env, cycle):
    plan = _connected(env, cycle)
    assert len(plan["batches"]) == 2
    count = 3 if cycle else 2

    def boundary(index):
        assert len(env.graph.export_edges_scoped(["alpha"], 20)) + len(env.graph.export_edges_scoped(["destination-long"], 20)) == count
        if index == 0:
            raise RuntimeError("interrupt")

    with pytest.raises(RuntimeError, match="interrupt"):
        _apply(env, plan, after_batch=boundary)
    original = env.manifest.read_bytes()
    assert env.mover.resume(env.manifest, manifest_sha256=_receipt(env), backup_to=env.backup)["verified"]
    assert env.mover.resume(env.manifest, manifest_sha256=_receipt(env), backup_to=env.backup, reverse=True)["verified"]
    assert len(env.graph.export_edges_scoped(["alpha"], 20)) == count
    assert env.manifest.read_bytes() == original


@pytest.mark.parametrize("reverse", [False, True])
def test_legacy_split_manifest_repairs_partial_component_atomically(env, reverse):
    plan = _connected(env)
    by_node = {}
    for number, entry in enumerate(plan["entries"]):
        by_node.setdefault(env.mover._entry_node(entry), []).append(number)
    plan["batches"] = [by_node[node] for node in sorted(by_node)]
    partial = set(plan["batches"][0])
    with env.shared.unit_of_work() as conn:
        for number in sorted(partial):
            env.mover._write(conn, plan["entries"][number], False)
    payload = json.dumps(plan, default=lambda value: {"bytes": base64.b64encode(value).decode()}).encode()
    env.manifest.write_bytes(payload)
    receipt = _receipt(env)
    boundaries = []

    def boundary(index):
        count = len(env.graph.export_edges_scoped(["alpha"], 20)) + len(env.graph.export_edges_scoped(["destination-long"], 20))
        assert count == 2
        boundaries.append(index)

    result = env.mover.resume(env.manifest, manifest_sha256=receipt, backup_to=env.backup, reverse=reverse, after_batch=boundary)
    assert result["verified"] and boundaries
    assert env.manifest.read_bytes() == payload and _receipt(env) == receipt


def test_component_write_failure_rolls_back_every_endpoint(env, monkeypatch):
    plan = _connected(env)
    original = env.mover._write
    before = [tuple(row) for row in env.conn.execute("SELECT * FROM graph_nodes ORDER BY node_id")]

    def fail(conn, item, reverse):
        original(conn, item, reverse)
        if item["table"] == "graph_nodes" and item["before"]["node_id"] == "m":
            raise RuntimeError("write failure")

    monkeypatch.setattr(env.mover, "_write", fail)
    with pytest.raises(RuntimeError, match="write failure"):
        _apply(env, plan)
    assert [tuple(row) for row in env.conn.execute("SELECT * FROM graph_nodes ORDER BY node_id")] == before


@pytest.mark.parametrize("failure", [None, RuntimeError, KeyboardInterrupt])
def test_lifecycle_is_correlated_bounded_and_sanitized(env, caplog, failure):
    plan = _connected(env)
    caplog.set_level(logging.INFO, logger="opencrab.pack.move")

    def stop(index):
        if failure:
            raise failure("sensitive exception alpha")

    if failure:
        with pytest.raises(failure):
            _apply(env, plan, after_batch=stop)
    else:
        result = _apply(env, plan)
        assert result["operation_id"]
    records = [record for record in caplog.records if record.name == "opencrab.pack.move"]
    assert records
    events = [json.loads(record.getMessage()) for record in records]
    assert events[0]["phase"] == "start"
    assert events[-1]["phase"] == ("completed" if failure is None else "cancelled" if failure is KeyboardInterrupt else "failed")
    assert len({event["operation_id"] for event in events}) == 1
    assert [event["elapsed"] for event in events] == sorted(event["elapsed"] for event in events)
    assert len(events) <= len(plan["batches"]) + 2
    assert not any(value in json.dumps(events) for value in ("alpha", "destination-long", str(env.root), "sensitive"))


def test_log_failure_preserves_exception_and_resume_attempt_id(env, monkeypatch):
    import opencrab.pack.move as move

    plan = _connected(env)
    monkeypatch.setattr(move.logger, "info", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("logger failure")))
    error = KeyboardInterrupt("original cancellation")

    def stop(index):
        raise error

    with pytest.raises(KeyboardInterrupt) as caught:
        _apply(env, plan, after_batch=stop)
    assert caught.value is error
    result = env.mover.resume(env.manifest, manifest_sha256=_receipt(env), backup_to=env.backup)
    assert result["verified"] and result["operation_id"] != error.operation_id


def test_an_interrupt_during_an_event_stops_the_move(env, monkeypatch):
    """기록을 쓰는 동안의 Ctrl-C를 삼키면 이동이 끝까지 간다."""
    import opencrab.pack.move as move

    plan = _connected(env)

    def info(message):
        if json.loads(message)["phase"] == "start":
            raise KeyboardInterrupt

    monkeypatch.setattr(move.logger, "info", info)
    before = [tuple(row) for row in env.conn.execute("SELECT * FROM graph_nodes ORDER BY node_id")]
    with pytest.raises(KeyboardInterrupt):
        _apply(env, plan)
    assert [tuple(row) for row in env.conn.execute("SELECT * FROM graph_nodes ORDER BY node_id")] == before


def test_backup_failure_has_correlated_failure_event(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="opencrab.pack.move")
    error = RuntimeError("private backup failure")

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr("opencrab.pack.move.backup_single_root", fail)
    plan = _connected(env)
    with pytest.raises(RuntimeError) as caught:
        _apply(env, plan)
    events = [json.loads(record.getMessage()) for record in caplog.records if record.name == "opencrab.pack.move"]
    assert caught.value is error
    assert [event["phase"] for event in events] == ["start", "failed"]
    assert all(event["operation_id"] == error.operation_id for event in events)
    assert "private backup failure" not in json.dumps(events)
