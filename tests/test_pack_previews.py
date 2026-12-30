"""수리와 삭제 명령의 미리보기는 저장소에 쓰지 않고, 적용과 같은 일을 말한다(#1455)."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy.exc import OperationalError

from opencrab import cli
from opencrab.auth import bootstrap_local_user, get_local_user
from opencrab.config import get_settings
from opencrab.pack import ownership
from opencrab.stores import factory, single_create
from opencrab.stores.sql_store import SQLStore
from tests.test_factory_single_file import _DIM, _point_at
from tests.test_single_source_tables import _authorized_and_pointed, _drop, _forget_in_manifest

MOVE = ("move-nodes", "--from", "garden", "--to", "pond", "--node-id", "leaf")
REGISTRY = ("repair-registry", "--older-than", "0")
ANCHOR = ("repair-anchors", "--pack-id", "garden")
FIVE = ("graph.db", "doc_store.db", "opencrab.db", "vectors.db")


def _files(root: Path) -> dict[str, bytes]:
    """모든 DB와 내용이 있는 WAL의 바이트. 읽기만 해도 빈 WAL이 생길 수 있다."""
    return {path.name: path.read_bytes() for path in root.iterdir()
            if path.name.endswith(".db") or (path.name.endswith("-wal") and path.stat().st_size)}


def _run(*args: str):
    result = CliRunner().invoke(cli.main, ["packs", *args], terminal_width=150)
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    return result


def _output(*args: str) -> dict:
    """출력 앞의 JSON. 끝에는 미리보기라는 안내 줄이 붙는다."""
    result = _run(*args)
    assert result.exit_code == 0, result.output
    return json.JSONDecoder().raw_decode(result.stdout)[0]


def _sql(path: Path, *statements: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        for statement in statements:
            conn.execute(statement)
        conn.commit()


@pytest.fixture(params=["single", "five"])
def folder(request, tmp_path, monkeypatch):
    """팩 셋을 등록한 폴더. ``lake``는 만들다 만 팩이다. 벡터 표는 아직 없다. (폴더, 단일 파일인지)를 준다."""
    root = tmp_path / "data"
    root.mkdir()
    _point_at(monkeypatch, root)
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    for key, value in {"STORAGE_MODE": "sqlite", "EMBED_DIM": str(_DIM), "VECTOR_BACKEND": "sqlite-vec",
                       "VECTOR_COLLECTION": "vectors_kure", "VECTOR_DB_FILE": "vectors.db"}.items():
        monkeypatch.setenv(key, value)
    single = request.param == "single"
    if single:
        assert single_create.create_root(get_settings(), issue_token=False)
    else:
        with single_create.separate_stores(get_settings()) as sql:
            bootstrap_local_user(sql, issue_token=False)
    get_settings.cache_clear()
    with closing(factory.make_sql_store(get_settings())) as sql:
        for pack in ("garden", "pond", "lake"):
            ownership.create_pack(sql, get_local_user(sql).user_id, pack)
    _sql(root / ("single.db" if single else "opencrab.db"), "UPDATE packs SET status = 'creating' WHERE pack_id = 'lake'")
    _sql(root / ("single.db" if single else "graph.db"),
         "INSERT INTO graph_nodes(node_type, node_id, space_id, properties) "
         "VALUES ('Document', 'leaf', 'resource', '{\"pack_id\": \"garden\"}')")
    yield root, single
    get_settings.cache_clear()


def _prepare(root: Path, single: bool, state: str) -> list[sqlite3.Connection]:
    """저장소를 ``state``로 만든다. ``shared``이면 쓰고 닫지 않은 연결을 준다."""
    docs = root / ("single.db" if single else "doc_store.db")
    if state != "fresh":
        factory.make_vector_store(get_settings()).close()
    _sql(docs, "INSERT INTO doc_sources(source_id, text, metadata, ingested_at) "
               "VALUES ('note', 'violet', '{\"pack_id\": \"pond\"}', '')")
    if state == "old":
        _sql(docs, "DROP TABLE doc_sources_fts")
        _sql(root / ("single.db" if single else "opencrab.db"), "DROP INDEX idx_packs_status")
    if state == "copy":
        for name in FIVE:
            _sql(root / name, "PRAGMA journal_mode=DELETE")
    if state not in ("shared", "stopped"):
        return []
    others = [sqlite3.connect(root / name) for name in (["single.db"] if single else FIVE)]
    for other in others:
        other.execute("PRAGMA journal_mode=WAL")  # 등록부 파일만 처음부터 WAL이 아니다.
        other.execute("PRAGMA user_version = 7")
    left = _files(root)
    if state == "shared":
        return others
    for other in others:
        other.close()
    for name, data in left.items():
        (root / name).write_bytes(data)
    return []


@pytest.mark.parametrize("state", ["fresh", "old", "shared", "stopped", "copy"])
def test_previews_do_not_change_the_databases(folder, state) -> None:
    """새 설치, 색인이 빠진 옛 설치, 다른 프로세스가 쓰거나 쓰다 멈춘 설치, WAL이 아닌 복사본에서 그대로다."""
    root, single = folder
    if single and state == "copy":
        pytest.skip("단일 파일은 늘 WAL이다")
    others = _prepare(root, single, state)
    before = _files(root)
    wals = {name for name in before if name.endswith("-wal")}
    assert wals == ({f"{name}-wal" for name in (["single.db"] if single else FIVE)} if state in ("shared", "stopped") else set())
    registry = _output(*REGISTRY)
    assert _files(root) == before
    assert [(row["pack_id"], row["action"]) for row in registry["rows"]] == [("lake", "demote")]
    anchors = _output(*ANCHOR)
    assert _files(root) == before
    assert anchors["counts"]["would_create"] == 1
    assert anchors["rows"][0]["probes"] == {"graph": "absent", "docs": "absent", "vector": "absent"}
    move = _run(*MOVE)
    assert _files(root) == before
    assert json.loads(move.stdout).get("rows") == (1 if single else None), move.output
    for command in ("repair-rows", "delete"):
        done = _run(command, "garden")
        assert _files(root) == before
        # 벡터 표가 없는 파일에서 이 두 명령의 계획이 나오지 않는 것은 다른 결함이다(#1515).
        assert done.exit_code == (0 if single and state != "fresh" else 2), done.output
    for other in others:
        other.close()


def test_the_apply_does_what_the_plan_said_without_a_vector_table(folder, tmp_path) -> None:
    _, single = folder
    if single:
        plan = _output(*MOVE)
        (tmp_path / "backups").mkdir()
        done = _output(*MOVE, "--apply", "--manifest", str(tmp_path / "move.json"),
                       "--backup-to", str(tmp_path / "backups"))
        assert done["verified"] and done["rows"] == plan["rows"] == 1
    assert _output(*ANCHOR)["counts"]["would_create"] == 1
    assert _output(*ANCHOR, "--apply")["counts"]["created"] == 1


@pytest.mark.parametrize("folder", ["five"], indirect=True)
@pytest.mark.parametrize("name, how", [("graph.db", "missing"), ("graph.db", "empty"), ("graph.db", "no tables"),
                                       ("graph.db", "broken link"), ("vectors.db", "broken link"),
                                       ("doc_store.db", "missing"), ("doc_store.db", "empty"),
                                       ("doc_store.db", "one table")])
def test_a_missing_file_or_table_reads_as_empty(folder, monkeypatch, name, how) -> None:
    """파일이나 표가 없으면 만들지 않고 빈 것으로 읽는다. 적용은 그것을 만들고 계획대로 한다."""
    root, _ = folder
    _sql(root / "opencrab.db", "UPDATE packs SET is_default = 1, owner_id = pack_id")  # 내용의 흔적이 없는 등록부
    if name == "doc_store.db":
        _sql(root / "graph.db", "DELETE FROM graph_nodes")
    if how == "one table":
        _sql(root / name, "DROP TABLE doc_sources")
    else:
        for path in root.glob(f"{name}*"):
            path.unlink()
        if how == "broken link":
            (root / name).symlink_to("elsewhere.db")
        elif how != "missing":
            (root / name).touch()
        if how == "no tables":
            _sql(root / name, "PRAGMA journal_mode=WAL")
            assert (root / name).stat().st_size
    monkeypatch.chdir(root.parent)
    if how == "broken link":
        before = {path.name for path in root.iterdir()} | {"write.lock"}
        assert _output(*ANCHOR)["counts"]["would_create"] == 1
        assert {path.name for path in root.iterdir()} <= before | {f"{db}-{end}" for db in FIVE for end in ("wal", "shm")}
        return
    before = _files(root)
    assert _output(*ANCHOR)["counts"]["would_create"] == 1
    assert _files(root) == before and [path.name for path in root.parent.iterdir()] == [root.name]
    assert _output(*ANCHOR, "--apply")["counts"]["created"] == 1


@pytest.mark.parametrize("folder", ["five"], indirect=True)
def test_the_tables_that_remain_are_still_checked(folder) -> None:
    """원문 표가 없어도 앵커의 자리를 다른 팩의 문서가 쓰고 있으면 계획과 적용이 모두 막는다."""
    root, _ = folder
    _sql(root / "doc_store.db", "DROP TABLE doc_sources",
         "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
         "VALUES ('resource', 'dataset:garden', 'Dataset', '{\"pack_id\": \"pond\"}', '')")
    assert _output(*ANCHOR)["counts"]["blocked"] == 1
    assert _output(*ANCHOR, "--apply")["counts"]["blocked"] == 1


@pytest.mark.parametrize("folder", ["five"], indirect=True)
@pytest.mark.parametrize("how, says", [("old", "opencrab status"), ("empty", "opencrab status"),
                                       ("missing", "opencrab init"), ("damaged", "SQL store unavailable"),
                                       ("locked", "SQL store unavailable")])
def test_a_preview_does_not_change_an_unusable_registry(folder, monkeypatch, how, says) -> None:
    """등록부를 읽을 수 없으면 할 일을 알리고 1로 끝난다. 옛 판은 갱신한 뒤에 계획이 나온다."""
    root, _ = folder
    path = root / "opencrab.db"
    if how == "old":
        _sql(path, "ALTER TABLE packs DROP COLUMN ingested_at")
    elif how == "missing":
        path.unlink()
    elif how == "locked":
        def refuse(_store):
            raise OperationalError("PRAGMA", {}, sqlite3.OperationalError("database is locked"))

        monkeypatch.setattr(SQLStore, "lacks_packs_columns", refuse)
    else:
        path.write_bytes(b"" if how == "empty" else b"not a database" * 100)
    before = _files(root)
    for command in (REGISTRY, ANCHOR):
        result = _run(*command)
        assert result.exit_code == 1 and says in result.output, result.output
        assert _files(root) == before
    if says == "opencrab status":
        assert CliRunner().invoke(cli.main, ["status"]).exit_code == 0
        assert _output(*REGISTRY)["counts"]["creating"] == (1 if how == "old" else 0)


def test_a_preview_makes_no_registry_in_a_new_folder(tmp_path, monkeypatch) -> None:
    """단일 파일로 시작하지 않는 설정의 새 폴더에도 빈 등록부를 만들지 않는다."""
    _point_at(monkeypatch, tmp_path)
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    monkeypatch.setenv("VECTOR_BACKEND", "pgvector")
    get_settings.cache_clear()
    result = _run(*REGISTRY)
    assert result.exit_code == 1 and "opencrab init" in result.output
    assert _files(tmp_path) == {}


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="권한으로 막을 수 없는 사용자다")
@pytest.mark.parametrize("folder", ["five"], indirect=True)
def test_a_file_that_cannot_be_read_costs_only_its_answer(folder) -> None:
    """남은 WAL이 있는 벡터 파일을 읽을 수 없어도 두 계획은 나온다."""
    root, single = folder
    _prepare(root, single, "stopped")
    (root / "vectors.db").chmod(0)
    try:
        assert [row["action"] for row in _output(*REGISTRY)["rows"]] == ["demote"]
        assert _output(*ANCHOR)["rows"][0]["probes"]["vector"] == "unknown"
    finally:
        (root / "vectors.db").chmod(0o600)


def test_an_index_command_still_writes_a_file_without_a_later_table(tmp_path, monkeypatch) -> None:
    """미리보기의 임시 표가 같은 방식으로 여는 색인 명령에 생기면 단일 파일의 쓰기 보호가 거부한다."""
    built = _authorized_and_pointed(tmp_path, monkeypatch)
    _forget_in_manifest(built.root, "doc_source_integrity")
    _drop(built.root, "doc_source_integrity")
    get_settings.cache_clear()
    done = _run("bm25-index", "rebuild", "--yes")
    assert done.exit_code == 0, done.output
