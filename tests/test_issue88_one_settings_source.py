"""#88: the CLI and the REST app read the same settings files.

``apps/api/main.py`` loaded the ``.env`` files of its repository into the environment at
import, and read ``LOG_LEVEL`` from the environment. So the two entry points could start
with different values. The tests run both entry points as processes and stop them where
uvicorn starts. ``test_config_env_file.py`` pins the order of the files.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests._data_folder import add_first_user

_REPO = Path(__file__).resolve().parent.parent
_REPORT = '''
import json, logging, runpy, sys, uvicorn

def report(app, **kwargs):
    from opencrab.config import get_settings
    out = {"level": logging.getLogger().level, "data": get_settings().local_data_dir}
    main = sys._getframe(1).f_globals
    if "cors_origins" in main:
        out.update(file=main["__file__"], tier=main["_tier"](), cors=main["cors_origins"], port=kwargs["port"])
    print("REPORT" + json.dumps(out))

uvicorn.run = report
'''
_REST = _REPORT + 'runpy.run_module("apps.api.main", run_name="__main__")\n'
_CLI = _REPORT + (
    'sys.argv = ["opencrab", "serve", "--transport", "http"]\n'
    'runpy.run_module("opencrab.cli", run_name="__main__")\n'
)


@pytest.fixture
def checkout(tmp_path):
    """A repository folder that holds the real REST module and two ``.env`` files with other values."""
    root = tmp_path / "checkout"
    (root / "apps" / "api").mkdir(parents=True)
    shutil.copy(_REPO / "apps" / "api" / "main.py", root / "apps" / "api")
    other = (
        f"LOG_LEVEL=DEBUG\nLOCAL_DATA_DIR={tmp_path / 'other'}\nOPENCRAB_TIER=api\n"
        "OPENCRAB_CORS_ORIGINS=https://other.example\nPORT=9002\n"
    )
    (root / ".env").write_text(other, encoding="utf-8")
    (root / "apps" / ".env").write_text(other, encoding="utf-8")
    return root


@pytest.fixture
def settings_file(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    add_first_user(data)
    path = tmp_path / "settings.env"
    path.write_text(
        f"LOG_LEVEL=WARNING\nLOCAL_DATA_DIR={data}\nOPENCRAB_TIER=pro\n"
        "OPENCRAB_CORS_ORIGINS=https://a.example, https://b.example\nPORT=9001\n",
        encoding="utf-8",
    )
    return path


def _run(code, checkout, settings_file, cwd, **env):
    return subprocess.run(
        [sys.executable, "-c", code], cwd=cwd, capture_output=True, text=True, timeout=180,
        env={
            "PATH": os.environ.get("PATH", ""), "HOME": str(cwd), "LOCALCRAB_ENV_FILE": str(settings_file),
            "PYTHONPATH": os.pathsep.join([str(checkout), str(_REPO)]), **env,
        },
    )


def _start(*args, **env):
    done = _run(*args, **env)
    lines = [line for line in done.stdout.splitlines() if line.startswith("REPORT")]
    assert done.returncode == 0 and len(lines) == 1, done.stderr[-3000:]
    return json.loads(lines[0].removeprefix("REPORT"))


def test_both_entry_points_reach_the_values_of_one_file(checkout, settings_file, tmp_path):
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()

    cli = _start(_CLI, checkout, settings_file, cwd)
    rest = _start(_REST, checkout, settings_file, cwd)

    assert cli == {"level": 30, "data": str(tmp_path / "data")}
    assert rest == {
        **cli, "file": str(checkout / "apps" / "api" / "main.py"),
        "tier": "pro", "cors": ["https://a.example", "https://b.example"], "port": 9001,
    }


def test_the_environment_and_the_env_file_of_the_current_folder_win(checkout, settings_file):
    """The server runs in its repository folder: that ``.env`` still counts, as the CLI reads it."""
    seen = _start(_REST, checkout, settings_file, checkout, PORT="9003", LOG_LEVEL="ERROR")

    assert (seen["level"], seen["port"]) == (40, 9003)
    assert (seen["tier"], seen["cors"]) == ("api", ["https://other.example"])


def test_a_port_of_another_program_does_not_stop_a_command(monkeypatch):
    """``PORT`` is a common name. Only the REST app needs it to be a number."""
    from opencrab.config import Settings

    monkeypatch.setenv("PORT", "tcp://192.0.2.1:80")
    assert Settings().port == "tcp://192.0.2.1:80"


def test_the_rest_app_names_the_setting_when_the_port_is_not_a_number(checkout, settings_file, tmp_path):
    done = _run(_REST, checkout, settings_file, tmp_path, PORT="tcp://192.0.2.1:80")

    assert done.returncode == 1 and "REPORT" not in done.stdout
    assert "PORT must be a number" in done.stderr and "Traceback" not in done.stderr, done.stderr[-3000:]
