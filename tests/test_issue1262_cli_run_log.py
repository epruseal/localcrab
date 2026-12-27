"""CLI를 새 프로세스로 실행해 기본 기록과 표준 출력을 따로 본다."""

import json
import logging
from types import SimpleNamespace

import click
import pytest

from opencrab import cli
from opencrab.versions import admin
from tests._cli_run_log import BROKEN, NO_SPACE, run_cli
from tests._version_env import PACK, law_item
from tests._versions_admin_env import AdminWorld
from tests.test_versions_migration import build


def _command(tmp_path, monkeypatch, command):
    world = AdminWorld(tmp_path, monkeypatch)
    world.create_packs(PACK, "other-pack")
    backup = tmp_path / "backup"
    backup.mkdir()
    if command != "load":
        world.open()
        try:
            world.seed_node("sample", props={"title": "sample", "degree": 0, "text": "private-body"})
            if command == "repair-rows":
                with world.shared.unit_of_work():
                    world.conn.execute("DELETE FROM graph_nodes WHERE node_id = ?", ("sample",))
        finally:
            world.close()
    if command in ("repair-rows", "delete"):
        args = ["packs", command, PACK]
        plan = run_cli(world.root, *args)
        assert not plan.stderr
        return world.root, [*args, "--apply", "--plan-sha256", json.loads(plan.stdout)["plan_sha256"],
                            "--backup-to", backup]
    if command == "move-nodes":
        return world.root, ["packs", command, "--from", PACK, "--to", "other-pack", "--node-id", "sample",
                            "--apply", "--manifest", tmp_path / "move.json", "--backup-to", backup]
    folder = build(SimpleNamespace(d=tmp_path), law_item("sample", body="private-body"))
    args = ["--pack", PACK, "--input", folder]
    if command == "load":
        admin.install_apply(world.settings)
        return world.root, ["versions", "load", "--pack", PACK, "--input", folder / "versions.jsonl"]
    plan = run_cli(world.root, "versions", "plan", *args)
    approval = tmp_path / "approved.json"
    approval.write_text(plan.stdout, encoding="utf-8")
    admin.install_apply(world.settings)
    return world.root, ["versions", "migrate", *args, "--plan", approval, "--apply"]


@pytest.mark.parametrize("command", ["repair-rows", "move-nodes", "delete", "load", "migrate"])
def test_command_writes_run_to_stderr(tmp_path, monkeypatch, command):
    root, args = _command(tmp_path, monkeypatch, command)
    result = run_cli(root, *args)
    report = json.loads(result.stdout)
    lines = result.stderr.splitlines()
    if command in ("load", "migrate"):
        middle = "line" if command == "load" else "target"
        assert [line.split()[2] for line in lines] == ["start", middle, "done"]
        assert all(f"run={report['run_id']} " in line for line in lines)
    else:
        key = "operation_id" if command == "move-nodes" else "run_id"
        if command == "move-nodes":
            assert json.loads(lines.pop(0))["manifest_sha256"] == report["manifest_sha256"]
        events = [json.loads(line) for line in lines]
        phases = ["start", "completed"] if command == "delete" else ["start", "batch", "completed"]
        assert [event["phase"] for event in events] == phases
        assert {event[key] for event in events} == {report[key]}
    for marker in (str(tmp_path), PACK, "other-pack", "private-body"):
        assert marker not in "\n".join(lines)


@pytest.mark.parametrize("level,setup,visible", [
    ("WARNING", "", False),
    ("invalid", "", True),
    ("NOTSET", "", True),
    ("INFO", "logging.basicConfig(level=logging.WARNING)", False),
    ("INFO", "logging.getLogger('opencrab.pack.repair').info = lambda *a: 1 / 0", False),
    ("INFO", "logging.Handler.format = lambda *a: 1 / 0", False),
    ("INFO", BROKEN, False),
    ("INFO", NO_SPACE, False),
])
def test_log_settings_preserve_result(tmp_path, monkeypatch, level, setup, visible):
    root, args = _command(tmp_path, monkeypatch, "repair-rows")
    result = run_cli(root, *args, setup=setup, level=level)
    report = json.loads(result.stdout)
    assert report["ok"] and report["repaired"]
    if visible:
        assert report["run_id"] in result.stderr
    else:
        assert not result.stderr


@pytest.mark.parametrize("command", ["load", "migrate"])
def test_a_broken_stderr_does_not_change_the_versions_commands(tmp_path, monkeypatch, command):
    root, args = _command(tmp_path, monkeypatch, command)
    result = run_cli(root, *args, setup=BROKEN)
    assert json.loads(result.stdout)["run_id"] and not result.stderr


def test_the_handler_needs_only_a_text_stream_and_hides_its_errors(monkeypatch):
    lines = []
    monkeypatch.setattr("sys.stderr", SimpleNamespace(write=lines.append, flush=lambda: None))
    handler = cli._RunHandler()
    handler.handle(logging.makeLogRecord({"msg": "start"}))
    handler.handle(logging.makeLogRecord({"msg": "%d", "args": ("text",)}))
    assert lines == ["start\n"]


def test_the_logger_returns_to_its_state_when_the_command_ends(monkeypatch):
    name = "opencrab.test_issue1262"
    logger = logging.getLogger(name)
    monkeypatch.setattr(logger, "propagate", False)
    logger.setLevel(logging.ERROR)
    with click.Context(click.Command("command")):
        cli._show_run_log(name)
        assert logger.level == logging.INFO and len(logger.handlers) == 1
    assert logger.level == logging.ERROR and not logger.handlers


@pytest.mark.parametrize("error,end", [("KeyboardInterrupt", "cancelled"), ("RuntimeError", "failed")])
def test_a_load_that_stops_in_its_input_writes_one_end(tmp_path, monkeypatch, error, end):
    root, args = _command(tmp_path, monkeypatch, "load")
    setup = f"""
from opencrab.pack import load_versions
def stop(path):
    raise {error}("private-error")
load_versions._read_lines = stop
"""
    lines = [line for line in run_cli(root, *args, setup=setup, code=1).stderr.splitlines()
             if line.startswith("versions load")]
    assert len(lines) == 1 and f"versions load {end} run=" in lines[0] and " line=0 " in lines[0]
    assert "private-" not in lines[0]


def test_an_unexpected_migration_error_is_named_by_its_type(tmp_path, monkeypatch):
    """예외의 ``error``에 입력의 글이 있어도 기록하지 않는다."""
    root, args = _command(tmp_path, monkeypatch, "migrate")
    setup = """
class BackendFailure(RuntimeError):
    error = property(lambda self: self.args[0])
def fail(texts):
    raise BackendFailure(texts[0])
factory._make_kure_embedding_function = lambda settings: fail
"""
    lines = run_cli(root, *args, setup=setup, code=1).stderr.splitlines()
    assert "private-body" not in "\n".join(lines)
    assert [line.split()[2] for line in lines if line.startswith("versions migrate")] == ["start", "failed"]
    assert any(" error=BackendFailure " in line for line in lines)
