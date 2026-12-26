"""#427: a ?token= credential must not reach the server's own logs.

Channels covered (see docs/mcp-client-auth.md): ``uvicorn.access`` (request
line), ``uvicorn.asgi`` (TRACE scope dump) and ``uvicorn.error`` (WebSocket
handshake lines; ``opencrab serve`` also sets ``ws="none"``). The REST process
is covered by tests/test_rest_access_log_redaction.py (#608).

The integration tests start the real ``opencrab serve --transport http
--allow-query-token`` in a subprocess with an isolated HOME and data
directory, send requests carrying a fake secret generated at run time, and
assert on the raw stdout and stderr the server wrote.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch
from urllib.parse import unquote

import pytest
from click.testing import CliRunner

from opencrab.mcp.http_app import AccessLogTokenRedactor, install_access_log_redaction
from tests._data_folder import add_first_user

# ---------------------------------------------------------------------------
# Unit: the filter
# ---------------------------------------------------------------------------


def _record(*args, name="uvicorn.access") -> logging.LogRecord:
    return logging.LogRecord(name, logging.INFO, __file__, 1, "%s", args, None)


def _access_path(path: str) -> str:
    rec = _record("127.0.0.1:1", "POST", path, "1.1", 401)
    assert AccessLogTokenRedactor().filter(rec) is True
    return rec.args[2]


def test_masks_token_value():
    assert _access_path("/mcp?token=SECRETVALUE") == "/mcp?token=***"


def test_masks_percent_encoded_parameter_name():
    # Starlette decodes the name, so ?%74oken= authenticates and must be masked.
    assert _access_path("/mcp?%74oken=SECRETVALUE") == "/mcp?%74oken=***"
    assert _access_path("/mcp?to%6ben=SECRETVALUE") == "/mcp?to%6ben=***"


def test_masks_every_repeated_token_parameter():
    assert _access_path("/mcp?token=AAA&x=1&token=BBB") == "/mcp?token=***&x=1&token=***"


def test_keeps_other_parameters_and_lookalike_names():
    assert _access_path("/mcp?a=1&b=2") == "/mcp?a=1&b=2"
    # These names do not authenticate, so they are not treated as the token.
    assert _access_path("/mcp?Token=keep&access_token=keep&to+ken=keep") == (
        "/mcp?Token=keep&access_token=keep&to+ken=keep"
    )


@pytest.mark.parametrize("path", [
    "/healthz", "/mcp%3Fx=1", "/mcp%3Fx%3D1%26y%3Dtoken", "/mcp%3FToken=keep&access_token=keep", "/a/token=keep",
    "/mcp%3Ftoken", "/mcp%3Ftoken?x=1", "/mcp%3Fx%3Dtoken?y=2",
])
def test_path_without_a_token_parameter_is_untouched(path):
    assert _access_path(path) == path


@pytest.mark.parametrize(("path", "logged"), [
    ("/mcp%3Ftoken=SECRETVALUE", "/mcp%3Ftoken=***"),
    ("/mcp%3Ftoken%3DSECRETVALUE", "/mcp%3Ftoken%3D***"),
    ("/mcp%3ftoken%3dSECRETVALUE", "/mcp%3ftoken%3d***"),
    ("/mcp%3F%74oken=SECRETVALUE", "/mcp%3F%74oken=***"),
    ("/mcp%3Fx%3D1%26token%3DSECRETVALUE%26y%3D2", "/mcp%3Fx%3D1%26token%3D***"),
    ("/mcp%3Fflag%26token%3DSECRETVALUE", "/mcp%3Fflag%26token%3D***"),
    ("/mcp%3Fx=1&token=SECRETVALUE", "/mcp%3Fx=1&token=***"),
    ("/mcp%3Ftoken=SECRETVALUE?token=OTHER&y=2", "/mcp%3Ftoken=***?token=***&y=2"),
])
def test_masks_a_token_behind_an_encoded_question_mark(path, logged):
    """#1290: a client can encode the whole URL once more."""
    assert _access_path(path) == logged


@pytest.mark.parametrize(("path", "logged"), [
    ("/mcp?token%3DSECRETVALUE", "/mcp?token%3D***"),
    ("/mcp?token%3dSECRETVALUE&y=2", "/mcp?token%3d***&y=2"),
    ("/mcp?%74oken%3DSECRETVALUE", "/mcp?%74oken%3D***"),
    ("/mcp?x=1%26token%3DSECRETVALUE&y=2", "/mcp?x=1%26token%3D***&y=2"),
    ("/mcp?x=1%26token=SECRETVALUE", "/mcp?x=1%26token=***"),
    ("/mcp?next=%2Fmcp%3Ftoken%3DSECRETVALUE&token=OTHER", "/mcp?next=%2Fmcp%3Ftoken%3D***&token=***"),
    ("/mcp?token=SECRET%26x%3DVALUE&y=2", "/mcp?token=***&y=2"),
    ("/mcp?x=1%26token%3DSECRETVALUE%26token%3DSECRETVALUE", "/mcp?x=1%26token%3D***"),
    ("/mcp?token=", "/mcp?token=***"),
])
def test_masks_a_token_behind_an_encoded_separator_of_the_query(path, logged):
    """#1310: the server does not accept these forms, but the value is a usable token."""
    assert _access_path(path) == logged


@pytest.mark.parametrize("query", [
    "", "&&", "a=1&b=2", "token", "x=token&y", "x%3Dtoken", "access_token%3Dkeep", "x=1%26Token%3Dkeep",
    "to+ken%3Dkeep", "+token=keep", "a%3Dtoken=keep", "flag&=token&==",
])
def test_a_query_without_a_token_parameter_is_untouched(query):
    assert _access_path(f"/mcp?{query}") == f"/mcp?{query}"


def test_unexpected_args_shapes_pass_through():
    f = AccessLogTokenRedactor()
    rec = _record()
    assert f.filter(rec) is True
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "%(a)s", ({"a": "?token=keep"},), None)
    assert f.filter(rec) is True  # dict-style args are not rewritten, never raises


def test_asgi_trace_scope_query_string_is_masked_on_a_copy():
    scope = {"type": "http", "path": "/mcp", "query_string": b"token=SECRETVALUE&x=1", "raw_path": b"/mcp"}
    rec = _record("ASGI", 1, scope, name="uvicorn.asgi")
    AccessLogTokenRedactor().filter(rec)
    assert rec.args[2]["query_string"] == b"token=***&x=1"
    assert scope["query_string"] == b"token=SECRETVALUE&x=1"  # the live scope is not mutated


@pytest.mark.parametrize(("raw", "masked"), [
    (b"/mcp%3Ftoken=SECRETVALUE", b"/mcp%3Ftoken=***"),
    (b"/mcp%3Fx%3D1%26token%3DSECRETVALUE", b"/mcp%3Fx%3D1%26token%3D***"),
    (b"/mcp%3Fx=1", b"/mcp%3Fx=1"),
    (None, None),  # ASGI does not require the raw path
])
def test_asgi_trace_scope_paths_are_masked_on_a_copy(raw, masked):
    scope = {"type": "http", "path": unquote((raw or b"/mcp%3Ftoken=SECRETVALUE").decode()), "query_string": b"",
             "raw_path": raw}
    kept = dict(scope)
    rec = _record("ASGI", 1, scope, name="uvicorn.asgi")
    AccessLogTokenRedactor().filter(rec)
    assert rec.args[2]["path"] == unquote((masked or b"/mcp%3Ftoken=***").decode())
    assert rec.args[2]["raw_path"] == masked
    assert scope == kept


def test_install_is_idempotent_and_attaches_both_loggers():
    install_access_log_redaction()
    install_access_log_redaction()
    for name in ("uvicorn.access", "uvicorn.asgi", "uvicorn.error"):
        filters = [f for f in logging.getLogger(name).filters if isinstance(f, AccessLogTokenRedactor)]
        assert len(filters) == 1


# ---------------------------------------------------------------------------
# CLI wiring: ws="none" reaches uvicorn.run from the real `serve` command
# ---------------------------------------------------------------------------


def test_serve_http_disables_websocket_protocol(tmp_path, monkeypatch):
    from opencrab.cli import main
    from opencrab.config import get_settings

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    add_first_user(tmp_path)

    with patch("uvicorn.run") as run, patch("opencrab.mcp.http_app.create_app", return_value=MagicMock()):
        result = CliRunner().invoke(
            main, ["serve", "--transport", "http", "--port", "1", "--allow-query-token"]
        )
    assert result.exit_code == 0, result.output
    assert run.call_args.kwargs["ws"] == "none"


# ---------------------------------------------------------------------------
# Integration: real server process, captured stdout and stderr
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url: str, headers: dict[str, str] | None = None, method: str = "GET", data: bytes | None = None):
    req = urllib.request.Request(url, headers=headers or {}, method=method, data=data)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def _ws_upgrade(port: int, target: str) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall(
            (
                f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                "Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        s.settimeout(5)
        try:
            return s.recv(4096)
        except OSError:
            return b""


@pytest.fixture(params=["info", "trace"])
def served(request, tmp_path):
    """Run the real serve command; yield (port, secret, read_logs())."""
    home = tmp_path / "home"
    data = tmp_path / "data"
    home.mkdir()
    data.mkdir()
    add_first_user(data)
    port = _free_port()
    out = tmp_path / "stdout.log"
    err = tmp_path / "stderr.log"
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(("OPENCRAB_", "LOCAL_", "MCP_"))},
        "HOME": str(home),
        "LOCAL_DATA_DIR": str(data),
        "LOCALCRAB_ENV_FILE": os.devnull,
        "LOG_LEVEL": request.param,
        "PYTHONUNBUFFERED": "1",
    }
    with out.open("wb") as fo, err.open("wb") as fe:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "opencrab.cli",
                "serve",
                "--transport",
                "http",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--allow-query-token",
            ],
            stdout=fo,
            stderr=fe,
            env=env,
            cwd=str(tmp_path),
        )
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    pytest.fail(f"server exited early: {err.read_text()[-2000:]}")
                try:
                    if _get(f"http://127.0.0.1:{port}/healthz") == 200:
                        break
                except OSError:
                    time.sleep(0.2)
            else:
                pytest.fail("server did not become healthy")
            secret = "T" + secrets.token_hex(12)

            def read_logs() -> tuple[str, str]:
                # Give the server a moment to flush the last lines.
                time.sleep(0.5)
                return out.read_text(errors="replace"), err.read_text(errors="replace")

            yield port, secret, request.param, read_logs
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def test_query_token_never_reaches_server_logs(served):
    port, secret, level, read_logs = served
    base = f"http://127.0.0.1:{port}"
    # Leak channel: secret in the URL (POST and GET, plain and trailing slash).
    _get(f"{base}/mcp?token={secret}", method="POST", data=b"{}")
    _get(f"{base}/mcp/?token={secret}", method="GET")
    # The same with the question mark encoded (#1290). The server answers 404.
    assert _get(f"{base}/mcp%3Ftoken={secret}") == 404
    assert _get(f"{base}/mcp%3ftoken%3d{secret}") == 404
    # The same with the equals sign, or also the ampersand, encoded (#1310).
    assert _get(f"{base}/mcp?token%3D{secret}", method="POST", data=b"{}") == 401
    assert _get(f"{base}/mcp?x=1%26token%3D{secret}", method="POST", data=b"{}") == 401
    # Control: header auth. Control: no token at all.
    _get(f"{base}/mcp?marker=header", headers={"Authorization": f"Bearer {secret}"}, method="POST", data=b"{}")
    _get(f"{base}/mcp?marker=anon", method="POST", data=b"{}")
    # WebSocket Upgrade carrying the secret, rejected by the server.
    _ws_upgrade(port, f"/mcp?token={secret}")

    stdout, stderr = read_logs()

    # Logging is alive (controls), so absence of the secret is meaningful.
    assert "marker=header" in stdout
    assert "marker=anon" in stdout
    assert "/mcp?token=***" in stdout
    # Old uvicorn versions write the path with their own percent-encoding.
    assert len(re.findall(r"/mcp%3Ftoken(?:=|%3D)\*\*\*", stdout, re.IGNORECASE)) == 2
    if level == "trace":
        # Positive control for the uvicorn.asgi channel.
        assert "Started scope" in stderr
        assert "token=***" in stderr
        assert "'query_string': b'token%3D***'" in stderr
        assert "'path': '/mcp?token=***'" in stderr
        assert "'raw_path': b'/mcp%3Ftoken=***'" in stderr
    for text in (stdout, stderr):
        assert secret not in text
