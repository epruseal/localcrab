"""#1051: a line of valid JSON that is not an object does not end the stdio server.

``handle_request`` expected an object, so each line below raised out of the read loop and
the process ended. HTTP: ``test_http_app_modern_only.py``.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._data_folder import add_first_user

_PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
_REFUSED = {"code": -32600, "message": "Invalid Request: the request must be a JSON object"}
_LINES = ["[]", "[[[]]]", '"x"', "1", "null", "true", json.dumps([_PING])]


@pytest.mark.parametrize("module", ["opencrab.cli", "opencrab.mcp.server"])
@pytest.mark.parametrize("versions", ["", "2026-07-28"], ids=["both-eras", "modern-only"])
def test_each_line_gets_one_error_and_the_next_request_an_answer(tmp_path, module, versions):
    data = tmp_path / "data"
    data.mkdir()
    add_first_user(data)
    sent = []
    for number, line in enumerate([*_LINES, "9" * 5000]):
        sent += [line, json.dumps({**_PING, "id": f"after-{number}"})]

    done = subprocess.run(
        [sys.executable, "-m", module, *(["serve"] if module == "opencrab.cli" else [])],
        input="\n".join(sent) + "\n", cwd=tmp_path, capture_output=True, text=True, timeout=180,
        env={**os.environ, "LOCAL_DATA_DIR": str(data), "STORAGE_MODE": "sqlite",
             "PYTHONPATH": str(Path(__file__).resolve().parent.parent),
             "LOCALCRAB_ENV_FILE": os.devnull, "MCP_PROTOCOL_VERSIONS": versions,
             "PYTHONINTMAXSTRDIGITS": "4300"},
    )

    assert done.returncode == 0, done.stderr[-3000:]
    answers = [json.loads(line) for line in done.stdout.splitlines()]
    assert len(answers) == len(sent), done.stderr[-3000:]
    refused, pings = answers[::2], answers[1::2]
    assert [a["id"] for a in refused] == [None] * len(refused)
    assert [a["error"] for a in refused[:-1]] == [_REFUSED] * len(_LINES)
    assert refused[-1]["error"]["code"] == -32700  # the decoder refuses an integer with too many digits
    assert [a["id"] for a in pings] == [f"after-{n}" for n in range(len(pings))]
    assert all(("result" in a) is (versions == "") for a in pings)
