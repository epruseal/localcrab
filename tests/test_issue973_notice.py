"""3.0.0에서 지원이 끝나는 저장소를 시작할 때 한 번 알린다(#973)."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from opencrab.cli import main
from opencrab.config import get_settings
from opencrab.stores import factory
from tests._cli_run_log import BROKEN, NO_SPACE, run_cli
from tests.issue80_migration import FixtureHandle
from tests.test_issue627_tool_argument_validation import _app
from tests.test_issue973_import import five  # noqa: F401
from tests.test_issue973_new_install import new  # noqa: F401
from tests.test_issue973_new_root import settings_for, snapshot

END = "3.0.0"
IMPORT = "opencrab storage import"
GRAPH = "python scripts/migrate_graph_identity.py --backend"
COPY = "python scripts/migrate_sqlite_to_pg.py --only"
REQUEST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


def notice(output, folder):
    lines = [line for line in output.splitlines() if END in line]
    assert len(lines) == 1
    [line] = lines
    assert line.count(END) == 1 and str(folder) not in line
    return line


@pytest.mark.parametrize("command", ["init", "status"])
def test_cli_keeps_the_five_files(five, command):  # noqa: F811
    result = CliRunner().invoke(main, [command])
    assert result.exit_code == 0 and END not in result.stdout
    assert IMPORT in notice(result.stderr, five.folder)
    assert (five.folder / "graph.db").exists() and not (five.folder / "single.db").exists()


@pytest.mark.parametrize("case", ["single", "windows", "links", "pgvector"])
def test_new_install(new, monkeypatch, case):  # noqa: F811
    from opencrab.stores import single_create

    if case == "windows":
        monkeypatch.delattr(os, "O_DIRECTORY")
    elif case == "links":
        monkeypatch.setattr(single_create, "has_links", lambda folder: False)
    elif case == "pgvector":
        monkeypatch.setenv("VECTOR_BACKEND", "pgvector")
    result = CliRunner().invoke(main, ["init"])
    assert result.exit_code == 0
    if case == "single":
        assert (new / "single.db").exists() and END not in result.output
        get_settings.cache_clear()
        status = CliRunner().invoke(main, ["status"])
        assert status.exit_code == 0 and END not in status.output
        return
    assert (new / "opencrab.db").exists()
    line = notice(result.stderr, new)
    if case == "pgvector":
        assert "pgvector" in line and f"{COPY} sql" in line and IMPORT not in line
    elif case == "windows":
        assert "Windows 직접 실행" in line and "PostgreSQL" not in line
        assert line.index("WSL") < line.index("데이터 폴더") < line.index(IMPORT)
    else:
        assert "하드 링크" in line and IMPORT in line


@pytest.mark.parametrize("setup", [BROKEN, NO_SPACE], ids=["broken", "full"])
def test_status_survives_stderr_failure(five, setup):  # noqa: F811
    result = run_cli(five.folder, "status", setup=setup)
    assert "Billing" in result.stdout and END not in result.stdout


@pytest.mark.parametrize("module", ["opencrab.cli", "opencrab.mcp.server"])
def test_closed_stderr_keeps_stdout_clean(five, module):  # noqa: F811
    """파이썬을 시작하기 전에 표준 오류를 닫는다."""
    args = ["status"] if module == "opencrab.cli" else []
    result = subprocess.run(
        ["sh", "-c", 'exec "$@" 2>&-', "sh", sys.executable, "-B", "-m", module, *args],
        cwd=Path(__file__).resolve().parents[1], input=json.dumps(REQUEST) + "\n",
        env={"PATH": os.environ["PATH"], "LOCALCRAB_ENV_FILE": os.devnull, "LOCAL_DATA_DIR": str(five.folder),
             "EMBED_DIM": "4", "OPENBLAS_NUM_THREADS": "1"},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0 and END not in result.stdout
    if args:
        assert "Billing" in result.stdout
    else:
        assert json.loads(result.stdout)["result"]["tools"]


@pytest.mark.parametrize("entry", ["serve", "module"])
def test_stdio_keeps_json_rpc_clean(five, monkeypatch, entry):  # noqa: F811
    from opencrab.mcp import server

    requests = (json.dumps(REQUEST) + "\n") * 2
    if entry == "serve":
        result = CliRunner().invoke(main, ["serve"], input=requests)
        assert result.exit_code == 0
        out, err = result.stdout, result.stderr
    else:
        monkeypatch.setattr(sys, "stdin", io.StringIO(requests))
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            server.main()
        out, err = stdout.getvalue(), stderr.getvalue()
    assert END not in out and len(out.splitlines()) == 2
    assert all(json.loads(line)["result"]["tools"] for line in out.splitlines())
    assert IMPORT in notice(err, five.folder)


@pytest.mark.parametrize("kind", ["serve", "rest"])
def test_http_lifespan(five, kind, caplog):  # noqa: F811
    with _app(kind) as app, TestClient(app) as client:
        for _ in range(2):
            response = client.post("/mcp", headers={"Authorization": f"Bearer {five.token}"}, json=REQUEST)
            assert response.json()["result"]["tools"] and END not in response.text
    assert IMPORT in notice(caplog.text, five.folder)


def test_legacy_graph_before_import(monkeypatch):
    """이미 연 그래프를 다시 열거나 파일을 잠그지 않는다."""
    from opencrab import locking

    def forbidden(*args, **kwargs):
        pytest.fail("예고가 파일을 열거나 잠갔다")

    with FixtureHandle.create() as fixture:
        fixture.create_legacy()
        cfg = settings_for(fixture.root)
        with closing(factory.make_graph_store(cfg)) as graph:
            before = snapshot(fixture.root)
            with monkeypatch.context() as patch:
                patch.setattr(sqlite3, "connect", forbidden)
                patch.setattr(locking, "file_lock", forbidden)
                patch.setattr(os, "link", forbidden)
                line = notice(factory.storage_notice(cfg, graph), fixture.root)
            assert line.index(f"{GRAPH} sqlite") < line.index(IMPORT)
            assert snapshot(fixture.root) == before and graph.count_nodes() == 0


def test_single_legacy_graph_notice_uses_the_open_store(new):  # noqa: F811
    """이미 합친 옛 그래프는 읽을 수 있다. 예고는 SQL을 실행하지 않는다."""
    assert CliRunner().invoke(main, ["init"]).exit_code == 0
    with FixtureHandle.create() as fixture, closing(sqlite3.connect(fixture.create_legacy())) as old:
        with closing(sqlite3.connect(new / "single.db")) as conn:
            conn.executescript("DROP TABLE graph_nodes; DROP TABLE graph_edges;")
            conn.executescript("\n".join(old.iterdump()))
    get_settings.cache_clear()
    cfg = get_settings()
    assert cfg.single_sqlite_file
    with closing(factory.make_graph_store(cfg)) as graph:
        assert graph.graph_schema_state() == "legacy" and graph.count_nodes() == 0
        statements = []
        graph._conn.set_trace_callback(statements.append)
        try:
            line = notice(factory.storage_notice(cfg, graph), new)
        finally:
            graph._conn.set_trace_callback(None)
        assert not statements
        assert "복합 키 그래프" in line and "docs/migrations.md 5절" in line
        assert IMPORT not in line and GRAPH not in line and "다섯 파일 배치" not in line
    result = CliRunner().invoke(main, ["status"])
    assert result.exit_code == 0 and END not in result.stdout
    assert notice(result.stderr, new) == line


def test_pg_legacy_graph(tmp_path):
    from tests.test_issue80_sql_graph import _pg_runtime

    with _pg_runtime(legacy=True) as graph:
        line = notice(factory.storage_notice(settings_for(tmp_path, STORAGE_MODE="pg"), graph), tmp_path)
        assert f"{GRAPH} pg" in line and IMPORT not in line


def test_pg_layouts(tmp_path, monkeypatch):
    graph = Mock()
    graph.graph_schema_state.return_value = "target"
    cfg = settings_for(tmp_path, STORAGE_MODE="pg")
    assert not factory.storage_notice(cfg, graph)
    with monkeypatch.context() as patch:
        patch.delattr(os, "O_DIRECTORY")
        line = notice(factory.storage_notice(cfg, graph), tmp_path)
        assert "Windows 직접 실행" in line and "WSL" in line and IMPORT not in line

    mixed = settings_for(tmp_path, STORAGE_MODE="pg", VECTOR_BACKEND="sqlite-vec", VECTOR_DB_FILE="sample.db")
    line = notice(factory.storage_notice(mixed, graph), tmp_path)
    assert "쓴 적이 없으면 VECTOR_BACKEND=pgvector" in line and "없어졌으면 백업" in line and COPY not in line
    assert not list(tmp_path.iterdir())
    vectors = tmp_path / "sample.db"
    vectors.touch()
    line = notice(factory.storage_notice(mixed, graph), tmp_path)
    assert "sqlite-vec" in line and f"{COPY} vector" in line and IMPORT not in line
    graph.graph_schema_state.return_value = "legacy"
    line = notice(factory.storage_notice(mixed, graph), tmp_path)
    assert f"{GRAPH} pg" in line and f"{COPY} vector" in line
    assert list(tmp_path.iterdir()) == [vectors] and vectors.stat().st_size == 0


def test_partial_schema_and_failed_log(tmp_path):
    cfg = settings_for(tmp_path)
    graph = Mock()
    graph.graph_schema_state.return_value = "partial"
    assert not factory.storage_notice(cfg, graph)
    graph.graph_schema_state.return_value = "target"
    log = Mock()
    log.warning.side_effect = OSError("full")
    factory.warn_storage(cfg, graph, log=log)
    log.warning.assert_called_once()


def test_unknown_graph_does_not_stop_status(five, monkeypatch):  # noqa: F811
    from opencrab.stores.local_graph_store import LocalGraphStore

    monkeypatch.setattr(LocalGraphStore, "graph_schema_state", Mock(side_effect=OSError("private-marker")))
    result = CliRunner().invoke(main, ["status"])
    assert result.exit_code == 0 and "Billing" in result.stdout
    assert END not in result.output and "private-marker" not in result.output
