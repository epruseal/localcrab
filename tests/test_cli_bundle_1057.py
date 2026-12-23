"""CLI의 작은 결함 묶음(#1057 #1076 #911 #996 #985 #1008). 단일 SQLite와 다섯 파일이 같은 시험을 돈다.

저장소는 제품의 도구로 만들고 명령은 click으로 부른다. 합성 자료만 쓴다. 경로 인자(#349)는
tests/test_path_arguments_349.py에 있다.
"""

from __future__ import annotations

import gc
import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from opencrab import auth
from opencrab.cli import main
from opencrab.config import get_settings
from opencrab.pack import export_neo4j_opencrab_ingest
from opencrab.pack.ownership import create_pack
from tests._pack_fixtures import ensure_test_user
from tests._version_pg_env import PG_URL, PgVersionEnv
from tests.test_factory_single_file import (
    _fresh_single_registry as single_registry,  # noqa: F401  (autouse 고정물)
)
from tests.test_factory_single_file import _point_at, _single_env
from tests.test_pack_audit import A, B, World
from tests.test_pack_audit import single as single  # noqa: PLC0414  (고정물)
from tests.test_pack_audit import world as world  # noqa: PLC0414  (고정물)

# 대괄호, 닫는 태그, emoji 코드, 끝의 역슬래시
ODD = "a [draft] [/y] [red]b[/red] :fire: c\\"


def _cli(world: World, *args: str) -> Any:
    if world.layout == "single":
        _single_env(world.monkeypatch, world.root)
    else:
        _point_at(world.monkeypatch, world.root)
        for name, value in (("STORAGE_MODE", "sqlite"), ("EMBED_DIM", str(world.settings.embed_dim))):
            world.monkeypatch.setenv(name, value)
        get_settings.cache_clear()
    world.monkeypatch.setenv("COLUMNS", "400")
    return CliRunner().invoke(main, list(args))


def _ok(result: Any) -> str:
    assert result.exit_code == 0, (result.output, repr(result.exception))
    return result.stdout


def _manifest(world: World, pack: str, **values: Any) -> Path:
    stage = world.root / "packs" / pack / "stage"
    stage.mkdir(parents=True)
    (stage / "manifest.json").write_text(json.dumps({"pack_id": pack, **values}), encoding="utf-8")
    return stage.parent


def _foreign_pack(world: World, pack: str) -> None:
    world.open()
    sql = world.stores[3]
    ensure_test_user(sql, "user_someone_else")
    create_pack(sql, "user_someone_else", pack, title="hidden title")
    world.close()


# ---------------------------------------------------------------------------
# packs list, packs show (#1057)
# ---------------------------------------------------------------------------


def _cells(output: str, pack: str) -> list[str]:
    [line] = [line for line in output.splitlines() if line.startswith("│") and line.split("│")[1].strip() == pack]
    return [cell.strip() for cell in line.split("│")[1:-1]]


def test_packs_list_has_every_readable_pack(world):
    """매니페스트가 없는 팩도 나온다. 소유 여부와 시각은 MCP 목록과 같다. 남의 비공개 팩은 나오지 않는다."""
    path = _manifest(world, A, title="manifest title", version="7", counts={"nodes": 3, "edges": 2})
    _manifest(world, "only-on-disk", title="no registry row")
    _foreign_pack(world, "theirs")
    _manifest(world, "theirs", title="hidden title")
    output = _ok(_cli(world, "packs", "list"))
    assert _cells(output, A) == [A, "manifest title", "7", "3", "2", str(path)]
    assert _cells(output, B) == [B, B, "", "", "", ""]
    assert "theirs" not in output and "hidden title" not in output and "only-on-disk" not in output

    world.open()
    listed = {p["pack_id"]: p for p in world.call("content_pack_list")["packs"]}
    world.close()
    assert set(listed) >= {A, B}
    for pack in (A, B):
        want = " ".join(f"{k}={json.dumps(listed[pack][k]).strip(chr(34))}"
                        for k in ("is_owner", "created_at", "ingested_at", "updated_at"))
        assert f"{pack}: {want}" in output.splitlines()


def test_a_title_comes_from_the_registry_then_the_manifest_then_the_anchor(world):
    titles = {}
    for step in ("registry", "manifest", "anchor", "none"):
        titles[step] = _cells(_ok(_cli(world, "packs", "list")), A)[1]
        if step == "registry":
            _manifest(world, A, title="manifest title")
            world.run("sql", "UPDATE packs SET title = NULL WHERE pack_id = ?", (A,))
            world.run("graph", "UPDATE graph_nodes SET properties = json_set(properties, '$.title', 'anchor title') "
                               "WHERE node_id = ?", (f"dataset:{A}",))
        elif step == "manifest":
            shutil.rmtree(world.root / "packs")
        elif step == "anchor":
            world.run("graph", "UPDATE graph_nodes SET properties = json_remove(properties, '$.title', '$.name', "
                               "'$.label') WHERE node_id = ?", (f"dataset:{A}",))
    assert titles == {"registry": A, "manifest": "manifest title", "anchor": "anchor title", "none": A}


def test_packs_show_answers_for_a_pack_without_a_manifest(world):
    world.run("sql", "UPDATE packs SET description = NULL WHERE pack_id = ?", (A,))
    path = _manifest(world, A, title="manifest title", version="7", description="d", counts={"nodes": 3},
                     source={"label": "l", "url": "u"})
    _foreign_pack(world, "theirs")
    shown = json.loads(_ok(_cli(world, "packs", "show", A)))
    assert shown == {"pack_id": A, "title": "manifest title", "version": "7", "description": "d",
                     "source": {"label": "l", "url": "u"}, "counts": {"nodes": 3}, "path": str(path),
                     "manifest_path": str(path / "stage" / "manifest.json")}
    bare = json.loads(_ok(_cli(world, "packs", "show", B)))
    assert (bare["pack_id"], bare["title"]) == (B, B)
    assert [bare[k] for k in ("version", "counts", "path", "manifest_path")] == [None] * 4
    foreign, absent = (_cli(world, "packs", "show", pack) for pack in ("theirs", "absent"))
    assert foreign.exit_code == absent.exit_code == 1
    assert foreign.output.replace("theirs", "absent") == absent.output


def test_packs_list_says_that_no_pack_is_readable(world):
    world.run("sql", "UPDATE packs SET status = 'partial'")
    _manifest(world, A, title="t")
    output = _ok(_cli(world, "packs", "list"))
    assert output == f"No readable packs in the pack registry of {world.root}\n"


# ---------------------------------------------------------------------------
# token revoke (#1076)
# ---------------------------------------------------------------------------


def _revoked_at(sql: Any, user_id: str) -> Any:
    [row] = auth.list_tokens(sql, user_id)
    return row["revoked_at"]


def test_revoking_an_unknown_token_fails(world):
    world.open()
    token_id, _secret = auth.issue_token(world.stores[3], world.user_id)
    world.close()
    unknown = _cli(world, "token", "revoke", "none")
    assert (unknown.exit_code, unknown.output) == (1, "No such token: none\n")
    for _ in range(2):  # 이미 취소한 토큰도 성공이다
        assert _ok(_cli(world, "token", "revoke", token_id)) == f"Revoked {token_id}\n"


@pytest.mark.parametrize("layout", ["single", "five", "postgres"])
def test_the_second_revocation_keeps_the_first_time(layout, tmp_path, monkeypatch):
    if layout == "postgres" and not PG_URL:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    if layout == "postgres":
        env = PgVersionEnv(prefix="t1076")
        env.install()
        sql, user_id, close = env.sql, auth.create_user(env.sql, "owner", is_local=True), env.close
        run = lambda stmt, value: env.q(stmt, v=value)  # noqa: E731
    else:
        w = World(layout, tmp_path, monkeypatch).open()
        sql, user_id, close = w.stores[3], w.user_id, w.close

        def run(stmt: str, value: Any) -> None:
            w.close()
            w.run("sql", stmt, {"v": value})
            w.open()
    try:
        token_id, _secret = auth.issue_token(sql, user_id)
        assert auth.revoke_token(sql, "none") is False
        assert _revoked_at(sql, user_id) is None
        assert auth.revoke_token(sql, token_id) is True
        run("UPDATE api_tokens SET revoked_at = '2020-01-02 03:04:05' WHERE token_id = :v", token_id)
        sql = sql if layout == "postgres" else w.stores[3]
        first = _revoked_at(sql, user_id)
        assert "2020-01-02" in str(first)
        assert auth.revoke_token(sql, token_id) is True
        assert _revoked_at(sql, user_id) == first
    finally:
        close()


# ---------------------------------------------------------------------------
# 값은 글자 그대로 (#911)
# ---------------------------------------------------------------------------


def test_ingest_and_query_print_values_as_they_are(world, tmp_path):
    folder = tmp_path / "in"
    folder.mkdir()
    name = "notes [draft] [red]x[red] :fire: \\.txt"
    (folder / name).write_text(f"zebrafish {ODD}", encoding="utf-8")
    output = _ok(_cli(world, "ingest", str(folder), "--pack-id", A))
    assert f"  OK {name} (" in output
    empty = _ok(_cli(world, "ingest", str(folder), "--pack-id", A, "-e", ".[none]"))
    assert "No files with extensions ['.[none]'] found in" in empty

    found = _ok(_cli(world, "query", f"zebrafish {ODD}", "--pack-id", A))
    assert f"Query: zebrafish {ODD}" in found.splitlines()
    assert f"   zebrafish {ODD}..." in found.splitlines()
    assert name in found  # 노드 id에 파일 이름이 든다


def test_a_failed_file_keeps_its_name(world, tmp_path):
    folder = tmp_path / "in"
    folder.mkdir()
    (folder / "[red]x[red] :fire:.txt").write_text("text", encoding="utf-8")
    failed = _cli(world, "ingest", str(folder), "--pack-id", "no-[such]-pack")
    assert failed.exit_code == 3, failed.output
    assert "  FAIL [red]x[red] :fire:.txt: " in failed.output


@pytest.mark.parametrize("fail", ["raise", "receipt"])
def test_extract_prints_odd_ids(world, tmp_path, fail):
    from opencrab.ontology import extractor
    from opencrab.ontology.builder import OntologyBuilder

    (tmp_path / "[red]x[red] n.md").write_text("text", encoding="utf-8")
    world.monkeypatch.setitem(sys.modules, "anthropic", MagicMock())
    node = SimpleNamespace(space="concept", node_type="Entity", node_id=ODD, properties={})
    edge = SimpleNamespace(from_space="concept", from_id=ODD, relation="related_to", to_space="concept",
                           to_id="b[/y]", properties={})
    world.monkeypatch.setattr(extractor.LLMExtractor, "extract_from_file",
                              lambda *_: SimpleNamespace(nodes=[node], edges=[edge], errors=[]))

    def write(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        if fail == "raise":
            raise RuntimeError(f"why {ODD}")
        return {"stores": {"graph": f"error: why {ODD}"}}

    world.monkeypatch.setattr(OntologyBuilder, "add_node", write)
    world.monkeypatch.setattr(OntologyBuilder, "add_edge", write)
    result = _cli(world, "extract", str(tmp_path / "[red]x[red] n.md"), "--api-key", "k", "--pack-id", A)
    lines = result.output.splitlines()
    assert "[red]x[red] n.md" in lines, result.output
    assert result.exit_code == 3 and "FAIL" not in result.output
    [node_line] = [line for line in lines if line.startswith(f"    node {ODD}")]
    [edge_line] = [line for line in lines if line.startswith(f"    edge {ODD}→b[/y]")]
    assert node_line.endswith(f"why {ODD}") and edge_line.endswith(f"why {ODD}")


def test_tables_and_messages_print_values_as_they_are(world):
    world.run("sql", "UPDATE packs SET title = ? WHERE pack_id = ?", (ODD, A))
    assert _cells(_ok(_cli(world, "packs", "list")), A)[1] == ODD
    world.open()
    create_pack(world.stores[3], world.user_id, "old:fire:x", title="t")
    world.close()
    listed = _ok(_cli(world, "packs", "list"))
    assert [line for line in listed.splitlines() if line.startswith("old:fire:x: is_owner=true ")], listed
    _ok(_cli(world, "user", "add", ODD))
    assert ODD in _ok(_cli(world, "user", "list"))
    _ok(_cli(world, "token", "issue", world.user_id, "--name", ODD))
    assert ODD in _ok(_cli(world, "token", "list", world.user_id))
    for args in (("token", "revoke"), ("user", "disable"), ("user", "enable"), ("packs", "show"), ("token", "issue")):
        result = _cli(world, *args, ODD)
        assert result.exit_code == 1 and ODD in result.output, (args, result.output, result.exception)


def test_serve_prints_the_folder_of_a_refusal_as_it_is(tmp_path, monkeypatch):
    """사용자를 찾지 못한 이유에는 데이터 폴더의 경로가 든다."""
    folder = tmp_path / "data [red]x[red] :fire:"
    monkeypatch.setenv("LOCAL_DATA_DIR", str(folder))
    monkeypatch.setattr("opencrab.auth.maybe_bootstrap_on_empty", _raise_text(f"no user in {folder} [/y]"))
    refused = CliRunner().invoke(main, ["serve"])
    assert refused.exit_code == 1 and f"no user in {folder} [/y]\n" in refused.output, refused.output


def test_the_http_server_and_status_print_paths_as_they_are(tmp_path, monkeypatch):
    from opencrab.stores import factory

    folder = tmp_path / "d [red]x[red] :fire:\\"
    name = ":fire:[draft].db"
    for key, value in (("LOCAL_DATA_DIR", folder), ("VECTOR_DB_FILE", name), ("STORAGE_MODE", "sqlite"),
                       ("COLUMNS", "400")):
        monkeypatch.setenv(key, str(value))
    get_settings.cache_clear()
    _ok(CliRunner().invoke(main, ["init"]))
    settings = get_settings()
    for make in (factory.make_graph_store, factory.make_doc_store, factory.make_sql_store):
        make(settings).close()
    for file in (name, "billing.db"):
        with closing(sqlite3.connect(folder / file)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS t(x)")
            conn.commit()
    output = _ok(CliRunner().invoke(main, ["status"]))
    assert f"STORAGE_MODE=sqlite - storage at: {folder}" in output.splitlines()
    for file in ("graph.db", name, "billing.db"):
        assert f"{folder}/{file}" in output, output

    monkeypatch.setattr(factory, "refuse_unready_folder", _raise_text(f"not ready: {folder}"))
    refused = CliRunner().invoke(main, ["serve", "--transport", "http"])
    assert refused.exit_code == 1 and f"not ready: {folder}\n" in refused.output, refused.output


def _raise_text(text: str) -> Any:
    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError(text)
    return fail


# ---------------------------------------------------------------------------
# versions verify의 종료 코드 (#996)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", ["text", "cut"])
def test_verify_tells_an_unreadable_file_from_a_mismatch(single, tmp_path, shape):
    folder = tmp_path / "secret-folder"
    folder.mkdir()
    file = folder / "single.db"
    if shape == "text":
        file.write_text("not a database, but long enough to have a header " * 40)
    else:
        file.write_bytes((single.root / "single.db").read_bytes()[: 3 * 4096])
    result = _cli(single, "versions", "verify", "--file", str(file))
    assert result.exit_code == 2, (result.output, repr(result.exception))
    assert json.loads(result.stdout) == {"error": "store_unreadable", "detail": "DatabaseError"}


def test_the_configured_store_file_that_cannot_be_read_is_not_a_binding_refusal(single, tmp_path):
    """결속 검사가 DB를 읽다가 실패해도 거부의 문장과 종료 코드 1이 아니다."""
    from opencrab.versions import admin

    file = single.root / "single.db"
    with file.open("r+b") as handle:  # 같은 파일을 자른다. 바꿔치기한 파일은 결속이 어긋난 것이다.
        handle.truncate(3 * 4096)
    for args in (("verify",), ("install",)):
        result = _cli(single, "versions", *args)
        assert result.exit_code == admin.RC_UNSUPPORTED, (args, result.output, repr(result.exception))
        assert json.loads(result.stdout) == {"error": "store_unreadable", "detail": "DatabaseError"}
    (tmp_path / "in").mkdir()
    (tmp_path / "plan.json").write_text('{"ok": true}', encoding="utf-8")
    target = ("--pack", A, "--input", str(tmp_path / "in"))
    for args in (("plan", *target), ("migrate", *target, "--plan", str(tmp_path / "plan.json"), "--apply")):
        result = _cli(single, "versions", *args)
        assert result.exit_code == admin.RC_UNSUPPORTED, (args, result.output, repr(result.exception))
        assert json.loads(result.stdout) == {"ok": False, "error": "store_unreadable"}


def test_plan_answers_for_a_layout_that_it_does_not_support(world, tmp_path):
    if world.layout == "single":
        pytest.skip("the single file is supported")
    (tmp_path / "in").mkdir()
    result = _cli(world, "versions", "plan", "--pack", A, "--input", str(tmp_path / "in"))
    assert result.exit_code == 2, (result.output, repr(result.exception))
    assert json.loads(result.stdout) == {"ok": False, "error": "unsupported_backend"}


def test_verify_keeps_the_other_exit_codes(single, tmp_path):
    from opencrab.versions import admin

    assert admin.install_apply(single.settings)["result"] == "installed"
    copy = tmp_path / "set"
    copy.mkdir()
    for step, want in (("healthy", 0), ("broken", 1)):
        if step == "broken":
            [(name, *_)] = single.run("sql", "SELECT name FROM sqlite_master WHERE type = 'trigger' "
                                             "AND name LIKE 'ver_trg_%' LIMIT 1")
            single.run("sql", f'DROP TRIGGER "{name}"')
        single.run("sql", "PRAGMA wal_checkpoint(TRUNCATE)")
        shutil.copy(single.root / "single.db", copy / "single.db")
        result = _cli(single, "versions", "verify", "--file", str(copy / "single.db"))
        assert result.exit_code == want, (step, result.output, repr(result.exception))
        assert json.loads(result.stdout)["ok"] is (want == 0)


# ---------------------------------------------------------------------------
# 연 저장소를 닫는다 (#985)
# ---------------------------------------------------------------------------


def _open_files(root: Path) -> list[str]:
    names = []
    for number in os.listdir("/proc/self/fd"):
        try:
            names.append(os.readlink(f"/proc/self/fd/{number}"))
        except FileNotFoundError:  # 폴더를 읽던 번호다
            continue
    return sorted(name for name in names if name.startswith(str(root)))


def _boom(*_args: Any, **_kwargs: Any) -> None:
    raise RuntimeError("boom")


# 명령, 기대하는 종료 코드, 실패를 넣을 자리
COMMANDS: dict[str, tuple[tuple[str, ...], int, str | None]] = {
    "status": (("status",), 0, None),
    "ingest": (("ingest", "{in}", "--pack-id", A), 0, None),
    "ingest refused": (("ingest", "{in}", "--pack-id", A), 1, "opencrab.stores._pg_data_dir.check_data_dir"),
    "extract": (("extract", "{in}", "-e", ".none", "--api-key", "k", "--pack-id", A), 0, None),
    "extract refused": (("extract", "{in}", "--api-key", "k", "--pack-id", A), 1,
                        "opencrab.stores._pg_data_dir.check_data_dir"),
    "query": (("query", "alpha", "--pack-id", A), 0, None),
    "query refused": (("query", "alpha"), 1, "opencrab.pack.read_scope.assert_registry_covers_graph"),
    "export": (("export-neo4j-pack", "-o", "{out}"), 0, None),
    "export refused": (("export-neo4j-pack", "-o", "{out}"), 1, "opencrab.pack.export_neo4j_opencrab_ingest"),
    "packs list": (("packs", "list"), 0, None),
    "packs show": (("packs", "show", A), 0, None),
    "packs show absent": (("packs", "show", "absent"), 1, None),
    "repair-registry": (("packs", "repair-registry"), 0, None),
    "repair-anchors": (("packs", "repair-anchors"), 0, None),
    "repair-anchors failed": (("packs", "repair-anchors"), 1, "opencrab.pack.lifecycle.repair_missing_anchors"),
    "reindex-bm25": (("packs", "reindex-bm25"), 0, None),
    "bm25-index status": (("packs", "bm25-index", "status"), 0, None),
    "register refused": (("packs", "register", A), 1, None),
    "user list": (("user", "list"), 0, None),
    "user disable absent": (("user", "disable", "absent"), 1, None),
    "token list": (("token", "list", "absent"), 0, None),
    "token revoke absent": (("token", "revoke", "absent"), 1, None),
}


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
@pytest.mark.parametrize("name", COMMANDS)
def test_a_command_leaves_no_store_open(world, tmp_path, name):
    """한 프로세스에서 되풀이해 불러도, 쓰레기 수집이 돌지 않아도 저장소의 파일이 열려 있지 않다."""
    args, want, fail_at = COMMANDS[name]
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "a.txt").write_text("text")
    args = tuple(a.format(**{"in": tmp_path / "in", "out": tmp_path / "out" / "x.jsonl"}) for a in args)
    if fail_at:
        world.monkeypatch.setattr(fail_at, _boom)
    world.monkeypatch.setitem(sys.modules, "anthropic", MagicMock())  # extract의 선택 의존성이다
    gc.collect()
    assert _open_files(world.root) == []
    gc.disable()
    try:
        for _ in range(2):
            result = _cli(world, *args)
            assert result.exit_code == want, (result.output, repr(result.exception))
            assert _open_files(world.root) == []
    finally:
        gc.enable()


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
@pytest.mark.parametrize("name", ["repair-rows", "delete", "register"])
def test_a_writing_command_closes_the_stores_before_it_prints(world, tmp_path, name):
    """막힌 출력 파이프가 단일 파일의 수명 잠금을 쥔 채 기다리게 하지 않는다."""
    from opencrab import cli
    from opencrab.pack import delete_plan, register, repair

    seen: list[tuple[str, bool]] = []

    def work(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        seen.append(("work", bool(_open_files(world.root))))
        return {"ok": True}

    plan = SimpleNamespace(public=lambda: {})
    for module in (repair, delete_plan):
        world.monkeypatch.setattr(module, "plan", lambda *_a, **_k: plan)
        world.monkeypatch.setattr(module, "apply", work)
    world.monkeypatch.setattr(register, "register", work)
    echo = cli.click.echo
    world.monkeypatch.setattr(cli.click, "echo", lambda *a, **k: (
        seen.append(("print", bool(_open_files(world.root)))), echo(*a, **k)))
    approval = () if name == "register" else ("--plan-sha256", "x", "--backup-to", str(tmp_path))
    _ok(_cli(world, "packs", name, A, "--apply", *approval))
    assert seen == [("work", True), ("print", False)]


def _with_rebuild_worker(world: World, tmp_path: Path, name: str) -> tuple[str, ...]:
    """명령이 메모리 BM25의 재구축 스레드를 띄우게 하고 그 명령의 인자를 준다."""
    from opencrab.ontology.query import HybridQuery

    world.monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", "0")
    world.monkeypatch.setenv("OPENCRAB_BM25_DEBOUNCE", "0")
    if name == "ingest":  # 쓰기가 스레드를 띄운다
        (tmp_path / "in").mkdir()
        (tmp_path / "in" / "a.txt").write_text("text")
        return ("ingest", str(tmp_path / "in"), "--pack-id", A)
    real = HybridQuery.query

    def query(self: HybridQuery, *args: Any, **kwargs: Any) -> Any:
        found = real(self, *args, **kwargs)
        self._bm25.mark_stale()  # 질의가 도는 사이에 다른 프로세스가 쓴 것과 같은 상태다
        return found

    world.monkeypatch.setattr(HybridQuery, "query", query)
    return ("query", "alpha", "--pack-id", A)


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
@pytest.mark.parametrize("name", ["ingest", "query"])
def test_the_rebuild_worker_stops_before_the_stores_close(world, tmp_path, name):
    from opencrab.ontology.query import HybridQuery

    args = _with_rebuild_worker(world, tmp_path, name)
    real, seen = HybridQuery.stop_bm25_worker, []

    def stop(self: HybridQuery, timeout: float | None = None) -> bool:
        worker = self._bm25_worker
        started = worker is not None and worker.is_alive()
        stopped = real(self, timeout)
        seen.append((started, stopped, worker.is_alive(), bool(_open_files(world.root))))
        return stopped

    world.monkeypatch.setattr(HybridQuery, "stop_bm25_worker", stop)
    _ok(_cli(world, *args))
    assert seen == [(True, True, False, True)]
    assert _open_files(world.root) == []


@pytest.mark.parametrize("name", ["ingest", "query"])
def test_the_stores_stay_open_under_a_worker_that_does_not_stop(world, tmp_path, name):
    from opencrab import cli
    from opencrab.ontology.query import HybridQuery

    args = _with_rebuild_worker(world, tmp_path, name)
    make, made, closed = cli._make_stores, [], []

    def spy(*a: Any, **kw: Any) -> SimpleNamespace:
        opened = make(*a, **kw)
        made.append(opened)
        for part in ("graph", "vector", "doc", "sql"):
            store = getattr(opened, part)
            real_close = store.close
            store.close = lambda part=part, real_close=real_close: (closed.append(part), real_close())
        return opened

    world.monkeypatch.setattr(cli, "_make_stores", spy)
    with world.monkeypatch.context() as patch:
        patch.setattr(HybridQuery, "stop_bm25_worker", lambda self, timeout=None: False)
        _ok(_cli(world, *args))
    [opened] = made
    try:
        assert closed == []
    finally:
        assert opened.hybrid.stop_bm25_worker(timeout=10)
        for part in ("sql", "doc", "vector", "graph"):
            getattr(opened, part).close()


def test_a_failed_close_does_not_change_the_result(world):
    from opencrab.stores.sql_store import SQLStore

    before = _ok(_cli(world, "packs", "list"))
    real = SQLStore.close

    def close(self: SQLStore) -> None:
        real(self)
        raise OSError("close failed")

    world.monkeypatch.setattr(SQLStore, "close", close)
    assert _ok(_cli(world, "packs", "list")) == before


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_the_document_store_frees_the_shared_file_after_a_failed_close(world):
    """앞의 연결 닫기가 실패해도 공유 파일의 소유를 푼다."""
    world.open()
    docs = world.stores[1]
    token, docs._bm25_token = docs._bm25_token, SimpleNamespace(close=_boom)
    with pytest.raises(RuntimeError, match="boom"):
        docs.close()
    if token is not None:
        token.close()
    world.stores = tuple(store for store in world.stores if store is not docs)
    world.close()
    gc.collect()
    assert _open_files(world.root) == []


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
@pytest.mark.parametrize("fail", [None, "diagnose", "make_doc_store"])
def test_the_reconcile_script_closes_its_stores(world, monkeypatch, capsys, fail):
    from opencrab.stores import factory
    from scripts import reconcile_doc_graph_nodes as script

    if world.layout == "single":
        pytest.skip("the script opens the five files")
    if fail:
        monkeypatch.setattr(script if fail == "diagnose" else factory, fail, _boom)
    gc.disable()
    try:
        if fail:
            with pytest.raises(RuntimeError, match="boom"):
                script.main(["--local-data-dir", str(world.root)])
        else:
            assert script.main(["--local-data-dir", str(world.root)]) == 0, capsys.readouterr()
        assert _open_files(world.root) == []
    finally:
        gc.enable()


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
@pytest.mark.parametrize("pack", [A, "absent"])
def test_the_vault_import_closes_its_stores(world, tmp_path, pack):
    from scripts import import_obsidian_vault as script

    if world.layout == "single":
        pytest.skip("the script refuses the single file")
    (tmp_path / "vault").mkdir()
    (tmp_path / "vault" / "n.md").write_text("text", encoding="utf-8")
    gc.disable()
    try:
        if pack == A:
            assert script.import_vault(tmp_path / "vault", world.root, pack)["nodes_written"] > 0
        else:
            with pytest.raises(Exception, match="absent"):
                script.import_vault(tmp_path / "vault", world.root, pack)
        assert _open_files(world.root) == []
    finally:
        gc.enable()


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_the_vector_table_migration_closes_its_connection(tmp_path, monkeypatch, capsys):
    from scripts import migrate_add_binary_quantization as script
    from tests._vec_helpers import build_vector_store

    store = build_vector_store("sqlite-vec", tmp_path, dim=8)
    store.upsert_texts(texts=["alpha"], ids=["n1"], metadatas=[{"pack_id": A}])
    base = ["x", "--db-path", store._db_path, "--table", store._table]
    store.close()
    gc.disable()
    try:
        # 미리 보기, 어긋난 차원, 백업 없는 실행, 이관, 이미 이관한 표
        for args, want in ((["--dry-run"], 0), (["--dim", "3"], 3), ([], 2), (["--skip-backup"], 0), ([], 0)):
            monkeypatch.setattr("sys.argv", [*base, "--dim", "8", *args])
            assert script.main() == want, (args, capsys.readouterr())
            assert _open_files(tmp_path) == [], args
        assert "already migrated" in capsys.readouterr().out
    finally:
        gc.enable()


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_scripts_close_a_vector_file_that_they_cannot_use(tmp_path, monkeypatch):
    """표가 없는 사본과 백업의 실패로 끝나도 연결을 닫는다. 예외가 산 채로 열린 파일을 본다."""
    from argparse import Namespace

    from scripts import find_truncated_vectors, migrate_add_binary_quantization

    file = tmp_path / "vectors.db"
    with closing(sqlite3.connect(file)) as conn:
        conn.execute("CREATE TABLE t(a)")
        conn.commit()
    gc.disable()
    try:
        with pytest.raises(find_truncated_vectors.StopRunError) as absent:
            find_truncated_vectors.Source(file, "none", 8)
        assert _open_files(tmp_path) == [], absent

        source = SimpleNamespace(backup=_boom)
        monkeypatch.setattr(migrate_add_binary_quantization, "_has_column", lambda *_: False)
        source.execute = lambda *_: SimpleNamespace(fetchone=lambda: (8,))
        args = Namespace(table="t", dim=8, dry_run=False, skip_backup=False, batch=1,
                         backup_to=str(tmp_path / "copy.db"))
        with pytest.raises(RuntimeError, match="boom") as failed:
            migrate_add_binary_quantization._migrate(source, args)
        assert _open_files(tmp_path) == [], failed
    finally:
        gc.enable()


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_the_space_backfill_closes_its_files(world, tmp_path, capsys):
    from scripts import backfill_space as script

    if world.layout == "single":
        pytest.skip("the script refuses the single file")
    _ok(_cli(world, "packs", "list"))  # 명령과 같은 설정을 쓴다
    (tmp_path / "scratch").mkdir()
    gc.disable()
    try:
        for scratch, want in ((tmp_path / "scratch", 0), (tmp_path / "absent", 1)):
            got = script.main(["--data-dir", str(world.root), "--dry-run-scratch", str(scratch)])
            assert got == want, capsys.readouterr()
            assert _open_files(tmp_path) == [], want
    finally:
        gc.enable()


@pytest.mark.parametrize("fail", ["guard", "read"])
def test_the_postgres_scripts_dispose_their_engine(tmp_path, monkeypatch, fail):
    import sqlalchemy

    from opencrab.stores import pg_graph_store
    from opencrab.versions import pg_schema
    from scripts import migrate_graph_identity

    monkeypatch.syspath_prepend(str(Path(migrate_graph_identity.__file__).parent))
    from scripts import migrate_sqlite_to_pg

    engines = []
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda *_a, **_k: engines.append(MagicMock()) or engines[-1])
    if fail == "guard":
        monkeypatch.setattr(pg_schema, "reject_version_tables", _boom)
    else:
        monkeypatch.setattr(pg_schema, "reject_version_tables", lambda *_: None)
        monkeypatch.setattr(pg_graph_store, "PGGraphStore", lambda engine, **_: SimpleNamespace(
            _engine=engine, close=lambda: None, inspect_graph_identity=_boom))
    with pytest.raises(RuntimeError, match="boom"):
        migrate_graph_identity.main(["--backend", "pg", "--pg-url", "postgresql://unused.invalid/x"])
    if fail == "guard":
        (tmp_path / "doc.db").touch()
        monkeypatch.setattr("sys.argv", ["x", "--only", "doc", "--doc-db", str(tmp_path / "doc.db"),
                                         "--pg-url", "postgresql://unused.invalid/x"])
        assert migrate_sqlite_to_pg.main() == 1
    assert [engine.dispose.call_count for engine in engines] == [1] * (2 if fail == "guard" else 1)


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_the_vector_recovery_closes_the_registry_when_the_vector_store_fails(world, tmp_path):
    from opencrab.stores import factory
    from scripts import recover_source_vectors as script

    _ok(_cli(world, "packs", "list"))  # 명령과 같은 설정을 쓴다
    world.monkeypatch.setattr(factory, "make_vector_store", _boom)
    gc.disable()
    try:
        with pytest.raises(RuntimeError, match="boom"):
            script._main(["--approved", str(tmp_path / "a"), "--run-dir", str(tmp_path / "run")])
        assert _open_files(world.root) == []
    finally:
        gc.enable()


# ---------------------------------------------------------------------------
# export-neo4j-pack의 상한 (#1008)
# ---------------------------------------------------------------------------


def _export(world: World, tmp_path: Path, *args: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    out = tmp_path / "out" / "x.jsonl"
    status = json.loads(_ok(_cli(world, "export-neo4j-pack", "-o", str(out), "--pack-id", A, *args)))
    assert json.loads((out.parent / "export_status.json").read_text()) == status
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert (status["status"], status["nodes"] + status["edges"]) == ("ok", len(rows))
    return status, rows


def test_export_says_what_a_limit_left_out(world, tmp_path):
    whole, rows = _export(world, tmp_path)
    nodes, edges = whole["nodes"], whole["edges"]
    assert nodes > 2 and edges == 2
    assert set(whole) == {"status", "pack_id", "output", "nodes", "edges", "exported_at"}

    # 상한과 수가 같으면 잘리지 않았다. 파일과 상태의 키가 상한 없는 실행과 같다.
    same, same_rows = _export(world, tmp_path, "--node-limit", str(nodes), "--edge-limit", str(edges))
    assert same_rows == rows and same | {"exported_at": 0} == whole | {"exported_at": 0}

    totals = {"truncated": True, "total_nodes": nodes, "total_edges": edges}
    for args, left, kept in ((("--edge-limit", "1"), 0, (nodes, 1)),
                             (("--node-limit", "1"), 2, (1, 0)),
                             (("--node-limit", "1", "--edge-limit", "1"), 1, (1, 0))):
        cut, cut_rows = _export(world, tmp_path, *args)
        assert {k: cut[k] for k in (*totals, "edges_without_nodes")} == totals | {"edges_without_nodes": left}, args
        assert (cut["nodes"], cut["edges"]) == kept
        ids = {row["payload"]["id"] for row in cut_rows if row["kind"] == "node"}
        assert all({row["payload"]["from_id"], row["payload"]["to_id"]} <= ids
                   for row in cut_rows if row["kind"] == "edge")


def test_the_export_function_has_no_limit_by_default(world, tmp_path):
    world.open()
    graph = world.stores[0]
    seen = []
    for name in ("export_nodes_scoped", "export_edges_scoped"):
        real = getattr(graph, name)
        world.monkeypatch.setattr(graph, name, lambda packs, limit, real=real: seen.append(limit) or real(packs, limit))
    export_neo4j_opencrab_ingest(graph, tmp_path / "x.jsonl", scope=frozenset({A}))
    assert min(seen) > 10**12
