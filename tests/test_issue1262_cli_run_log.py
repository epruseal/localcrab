"""CLI를 새 프로세스로 실행해 기본 기록과 표준 출력을 따로 본다."""

import json
from types import SimpleNamespace

import pytest

from opencrab.versions import admin
from tests._cli_run_log import run_cli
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
    ("INFO", "logging.basicConfig(level=logging.WARNING)", False),
    ("INFO", "logging.getLogger('opencrab.pack.repair').info = lambda *a: 1 / 0", False),
    ("INFO", "logging.StreamHandler.format = lambda *a: 1 / 0", False),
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
