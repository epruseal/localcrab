"""단일 파일 폴더를 스크립트에 준다(#973 단계 4). PostgreSQL 이관과, 단일 파일을 받지 않는 스크립트의 안내."""

from __future__ import annotations

import os
import sqlite3
import struct
import sys
import uuid
from contextlib import closing
from pathlib import Path

import pytest

from tests.test_factory_single_file import _close_all, _make_four
from tests.test_factory_single_file import _fresh_single_registry as single_registry  # noqa: F401
from tests.test_issue973_import import command, five, tables  # noqa: F401
from tests.test_issue973_new_install import init, new  # noqa: F401
from tests.test_issue973_new_root import settings_for

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import migrate_sqlite_to_pg as to_pg  # noqa: E402

SQL = tuple(to_pg.mt.SPEC_BY_NAME)
COPIED = (*SQL, "doc_nodes", "doc_sources", "doc_source_integrity", "audit_log")
# 스크립트가 옮기는 표마다 행이 있게 한다. ``fill``이 넣지 않는 것만 적는다.
ROWS = {
    "opencrab.db": (
        "UPDATE packs SET status = 'partial', ingested_at = '2026-01-02T03:04:05+00:00'",
        "INSERT INTO ontology_nodes(space, node_type, node_id) VALUES ('concept', 'Entity', 'n1')",
        "INSERT INTO ontology_edges(from_space, from_id, relation, to_space, to_id) VALUES ('concept', 'n1', 'r', 'concept', 'n1')",
        "INSERT INTO impact_records(node_id, change_type, impact_json) VALUES ('n1', 'update', '{}')",
        "INSERT INTO lever_simulations(lever_id, direction, magnitude, results) VALUES ('n1', 'up', 1.5, '{}')",
        "INSERT INTO rebac_policies(subject_id, permission, resource_id, granted) VALUES ('s', 'read', 'n1', 1)",
    ),
    "doc_store.db": (
        # 지문이 본문과 맞지 않는 보조 행은 알 수 없음으로 바뀐다.
        "INSERT INTO doc_sources(source_id, text, metadata, ingested_at) VALUES ('src2', 'text two', '{}', '2026-01-02T03:04:05+00:00')",
        "INSERT INTO doc_source_integrity(source_id, source_integrity) VALUES ('src2', '{\"state\": \"complete\", \"digest\": \"x\"}')",
    ),
}


@pytest.fixture
def database():
    """빈 스키마의 접속 문자열을 만드는 함수. 만든 스키마는 끝나면 지운다."""
    dsn = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not dsn:
        pytest.skip("OPENCRAB_PG_TEST_URL이 없다")
    from sqlalchemy import create_engine, text

    admin = create_engine(dsn)
    made: list[str] = []

    def run(sql: str) -> list:
        with admin.begin() as conn:
            result = conn.execute(text(sql))
            return [tuple(row) for row in result] if result.returns_rows else []

    def make() -> tuple[str, str]:
        name = f"t{uuid.uuid4().hex[:12]}_i973"
        run(f'CREATE SCHEMA "{name}"')
        made.append(name)
        return name, f"{dsn}{'&' if '?' in dsn else '?'}options=-csearch_path%3D{name}%2Cpublic"

    run("CREATE EXTENSION IF NOT EXISTS vector SCHEMA public")
    make.run = run
    try:
        yield make
    finally:
        for name in made:
            run(f'DROP SCHEMA "{name}" CASCADE')
        admin.dispose()


def migrate(monkeypatch, *args: str) -> int:
    from opencrab.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setattr(sys, "argv", ["migrate_sqlite_to_pg.py", *args])
    try:
        return to_pg.main()
    finally:
        get_settings.cache_clear()


def moved(database, schema: str) -> dict[str, list]:
    """옮긴 표의 모든 행. 벡터 표의 이름은 설정의 기본값이다."""
    vectors = settings_for(Path.cwd()).embed_collection
    return {name: sorted(row[0] for row in database.run(f'SELECT t::text FROM "{schema}"."{name}" t'))
            for name in (*COPIED, vectors)}


def edit(folder: Path, *statements: str, name: str = "single.db") -> None:
    with closing(sqlite3.connect(folder / name)) as conn, conn:
        for sql in statements:
            conn.execute(sql)


@pytest.fixture
def no_target(monkeypatch):
    """PostgreSQL의 엔진을 만들면 실패한다."""
    import sqlalchemy

    real = sqlalchemy.create_engine

    def refuse(url, *args, **kwargs):
        if not str(url).startswith("sqlite"):
            pytest.fail("the target was opened")  # 스크립트가 잡는 Exception이 아니다.
        return real(url, *args, **kwargs)

    monkeypatch.setattr(sqlalchemy, "create_engine", refuse)


def alone(folder: Path):
    """가져오기의 되돌리기처럼 혼자 써야 하는 명령이 잡는 수명 잠금."""
    from opencrab.locking import file_lock

    return file_lock("single.db.lifetime.lock", data_dir=str(folder), timeout=0)


def assert_free(folder: Path) -> None:
    assert to_pg._held_single is None
    with alone(folder):
        pass


# ---------------------------------------------------------------------------
# PostgreSQL 이관
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["sqlite", "pg"])
def test_one_file_moves_the_same_rows_as_the_five_files(five, database, monkeypatch, mode, capsys) -> None:  # noqa: F811
    from opencrab.auth import get_local_user, verify_token
    from opencrab.stores import factory
    from opencrab.stores.pg_doc_store import PgDocStore

    stores = _make_four(settings_for(five.folder))
    try:
        stores[1].upsert_node_doc("concept", "Entity", "n1", {"pack_id": five.pack, "name": "node one"})
        stores[1].log_event("made", "n1", {"why": "test"})
    finally:
        _close_all(stores)
    for name, statements in ROWS.items():
        edit(five.folder, *statements, name=name)
    apply = ("--data-dir", str(five.folder), "--only", "doc,sql,vector", "--verify")
    before, dsn = database()
    assert migrate(monkeypatch, *apply, "--pg-url", dsn, "--pg-schema", before) == 0
    want = moved(database, before)
    assert all(want.values()) and len(want) == len(COPIED) + 1, want
    [(text,)] = database.run(f'SELECT embedding::text FROM "{before}"."{settings_for(five.folder).embed_collection}"')
    with closing(to_pg._vec_sqlite_conn(str(five.folder / "vectors.db"))) as conn:
        [[stored]] = conn.execute("SELECT embedding FROM vectors_kure")
    assert struct.pack("4f", *map(float, text.strip("[]").split(","))) == stored  # float32 그대로다.

    assert command("--apply", "--accept-unowned")[0] == 0  # src2에는 소유 팩이 없다(#1082).
    # SQLite는 표 이름의 대소문자를 가리지 않는다.
    edit(five.folder, "ALTER TABLE impact_records RENAME TO moved_aside", "ALTER TABLE moved_aside RENAME TO IMPACT_RECORDS")
    source = tables([five.folder / "single.db"])
    after, dsn = database()
    if mode == "pg":  # 먼저 설정을 바꿔도 원본은 이 폴더의 SQLite다.
        monkeypatch.setenv("STORAGE_MODE", "pg")
        monkeypatch.setenv("VECTOR_BACKEND", "pgvector")
    for _ in range(2):  # 다시 실행해도 같다.
        assert migrate(monkeypatch, *apply, "--pg-url", dsn, "--pg-schema", after) == 0
        assert moved(database, after) == want
    assert "RESULT: PASS" in capsys.readouterr().out
    assert tables([five.folder / "single.db"]) == source
    assert_free(five.folder)

    # 같은 폴더를 PostgreSQL 설정으로 쓴다.
    cfg = settings_for(five.folder, STORAGE_MODE="pg", POSTGRES_URL=dsn)
    # factory의 문서 저장소는 public 스키마를 쓴다. 시험은 옮긴 스키마를 연다.
    made = [factory.make_sql_store(cfg), factory.make_vector_store(cfg), PgDocStore(factory._get_pg_engine(dsn), schema=after)]
    try:
        assert get_local_user(made[0]).user_id == five.owner and verify_token(made[0], five.token).user_id == five.owner
        assert [hit["id"] for hit in made[1].query("vector text one", n_results=3)] == ["v1"]
        assert made[2].get_source("src1")["text"] == "source text one"
    finally:
        _close_all(made)
        factory._get_pg_engine(dsn).dispose()


def test_the_same_column_in_the_five_files_is_not_dropped(five, database, monkeypatch, capsys) -> None:  # noqa: F811
    """``packs.incarnation``은 단일 파일에서만 뜻이 정해진 열이다."""
    edit(five.folder, "ALTER TABLE packs ADD COLUMN incarnation TEXT", "CREATE TABLE single_file_metadata (x)", name="opencrab.db")
    name, dsn = database()
    assert migrate(monkeypatch, "--data-dir", str(five.folder), "--only", "sql", "--pg-url", dsn) == 1
    assert "exist only in the source" in capsys.readouterr().out
    assert database.run(f'SELECT count(*) FROM "{name}".users') == [(0,)]


def test_a_new_folder_without_a_vector_table_moves(new, database, monkeypatch, capsys) -> None:  # noqa: F811
    assert init()[0] == 0
    schema, dsn = database()
    args = ("--only", "doc,sql,vector", "--verify", "--pg-url", dsn, "--pg-schema", schema)
    assert migrate(monkeypatch, *args) == 0  # 폴더는 설정에서 찾는다.
    assert "no vector table yet" in capsys.readouterr().out
    assert database.run(f'SELECT count(*) FROM "{schema}".users') == [(1,)]
    _close_all(_make_four(settings_for(new)))  # 벡터 표를 만든다.
    assert migrate(monkeypatch, *args) == 0
    assert "no vector table yet" not in capsys.readouterr().out


def test_a_marker_that_an_old_version_left_does_not_hide_the_vectors(five, monkeypatch, no_target, capsys) -> None:  # noqa: F811
    """2.0.0은 벡터 표를 만들 때 "아직 없다"는 표식을 지우지 않는다."""
    assert command("--apply")[0] == 0
    edit(five.folder, "CREATE TABLE vector_table_pending (pending INTEGER)")
    assert migrate(monkeypatch, "--only", "vector", "--dry-run") == 0
    assert "rows: 1 (dim=4)" in capsys.readouterr().out


@pytest.mark.parametrize("single", [False, True], ids=["five", "single"])
@pytest.mark.parametrize("setting", ["none", "this", "another"])
def test_a_dry_run_reads_the_given_folder(five, monkeypatch, no_target, setting, single, tmp_path, capsys) -> None:  # noqa: F811
    """설정이 다른 폴더를 가리켜도 ``--data-dir``의 폴더를 읽는다."""
    folder = five.folder
    if single:
        assert command("--apply")[0] == 0
    if setting == "another":
        other = tmp_path / "other"
        other.mkdir()
        monkeypatch.setenv("LOCAL_DATA_DIR", str(other))
        assert init()[0] == 0  # 사용자만 있는 단일 파일이다.
        monkeypatch.setenv("SINGLE_SQLITE_FILE", str(other / "single.db"))
    elif setting == "this":
        monkeypatch.setenv("SINGLE_SQLITE_FILE", str(folder / "single.db"))
    assert migrate(monkeypatch, "--data-dir", str(folder), "--dry-run") == 0
    said = capsys.readouterr().out
    assert "'nodes': 1" in said and "'api_tokens': 1, 'packs': 1" in said and "'doc_sources': 1" in said and "rows: 1 (dim=4)" in said


def outside_vectors(new, monkeypatch, tmp_path) -> Path:  # noqa: F811
    """벡터 파일이 폴더 밖에 있던 다섯 파일을 가져온 폴더. 옛 벡터 파일은 그대로 남는다."""
    from tests.test_issue973_import import fill

    vectors = tmp_path / "elsewhere" / "v.db"
    vectors.parent.mkdir()
    monkeypatch.setenv("VECTOR_DB_FILE", str(vectors))
    fill(new, VECTOR_DB_FILE=str(vectors))
    assert command("--apply")[0] == 0 and vectors.exists()
    return vectors


def test_an_old_vector_file_outside_the_folder_is_not_the_source(new, monkeypatch, no_target, tmp_path, capsys) -> None:  # noqa: F811
    from scripts import migrate_add_binary_quantization as script

    vectors = outside_vectors(new, monkeypatch, tmp_path)
    vectors.write_bytes(b"not a database")  # 이 파일을 읽으면 실패한다.
    before = vectors.read_bytes()
    assert migrate(monkeypatch, "--only", "vector", "--dry-run") == 0
    assert "rows: 1 (dim=4)" in capsys.readouterr().out
    quantize = ["migrate_add_binary_quantization.py", "--skip-backup"]
    monkeypatch.setattr(sys, "argv", quantize)
    assert script.main() == 3
    # 대장이 손상된 폴더에서도 남은 파일로 넘어가지 않는다.
    (new / "ledger.json").write_text("{}", encoding="utf-8")
    capsys.readouterr()
    assert migrate(monkeypatch, "--only", "vector", "--dry-run") == 2
    assert "single SQLite root" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", quantize)
    assert script.main() == 3
    assert vectors.read_bytes() == before


_OPERATION = ("INSERT INTO pack_delete_operations(operation_id, pack_id, incarnation, state) "
              "SELECT 'op', pack_id, incarnation, 'pending' FROM packs")
_ACTIVE = ("INSERT INTO pack_delete_active(pack_id, incarnation, operation_id, state) "
           "SELECT pack_id, incarnation, 'op', 'stable' FROM packs")
REFUSED = {
    "versions": (("CREATE TABLE version_sources (x)",), "version_migration_unsupported"),
    "versions-in-capitals": (("CREATE TABLE RECORD_TX (x)",), "version_migration_unsupported"),
    "pending-delete": ((_OPERATION,), "삭제 흔적"),
    "active-delete": ((_OPERATION, _ACTIVE), "active deletion"),
    "lost-table": (("DROP TABLE doc_sources",), "doc_sources"),
}


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("name", REFUSED)
def test_a_source_that_would_lose_data_is_refused_before_the_target(five, monkeypatch, no_target, capsys, name, dry_run) -> None:  # noqa: F811
    from opencrab.versions.schema import TABLES

    assert command("--apply")[0] == 0
    changes, reason = REFUSED[name]
    edit(five.folder, *(sql.replace("version_sources", TABLES[0]) for sql in changes))
    args = ["--data-dir", str(five.folder), "--only", "sql", *(["--dry-run"] if dry_run else [])]
    assert migrate(monkeypatch, *args) == 2
    assert reason in capsys.readouterr().out
    assert_free(five.folder)


def test_a_stopped_delete_journal_is_refused_and_a_finished_delete_is_not(five, monkeypatch, no_target, capsys) -> None:  # noqa: F811
    from opencrab.auth import Principal, principal_scope
    from opencrab.pack.load import delete_pack
    from opencrab.pack.ownership import create_pack

    assert command("--apply")[0] == 0
    graph, docs, vec, sql = stores = _make_four(settings_for(five.folder))
    try:
        create_pack(sql, five.owner, "gone")
        with principal_scope(Principal(user_id=five.owner, is_local=True, disabled=False)):
            delete_pack("gone", graph, docs, vec, sql=sql)
    finally:
        _close_all(stores)
    assert len(tables([five.folder / "single.db"])["packs"]) == 1
    assert migrate(monkeypatch, "--dry-run") == 0
    journals = five.folder / "delete-pack-journals"
    journals.mkdir(exist_ok=True)
    (journals / "p.json").write_text("{}", encoding="utf-8")
    assert migrate(monkeypatch, "--dry-run") == 2
    assert "delete-pack-journals" in capsys.readouterr().out


@pytest.mark.parametrize("args", [
    ("--data-dir", "{root}", "--only", "sql,vector", "--vector-db", "{root}-none/vectors.db"),
    ("--data-dir", "{root}/single.db", "--only", "doc,sql,vector"),
    ("--data-dir", "{root}/none", "--only", "doc,sql,vector"),
    ("--data-dir", "{root}", "--only", "docs,vectors"),
    ("--data-dir", "{root}", "--only", ""),
])
def test_a_run_that_would_copy_nothing_is_not_a_success(five, monkeypatch, no_target, args, capsys) -> None:  # noqa: F811
    assert command("--apply")[0] == 0
    try:
        code = migrate(monkeypatch, *(arg.format(root=five.folder) for arg in args), "--verify")
    except SystemExit as exc:
        code = exc.code
    assert code == 2 and "RESULT" not in capsys.readouterr().out


def test_the_lifetime_lock_is_held_while_the_source_is_read(five, monkeypatch, no_target) -> None:  # noqa: F811
    assert command("--apply")[0] == 0
    real, tried = to_pg.inspect_graph_source, []

    def read(path):
        with pytest.raises(TimeoutError), alone(five.folder):
            pass
        tried.append(path)
        return real(path)

    monkeypatch.setattr(to_pg, "inspect_graph_source", read)
    assert migrate(monkeypatch, "--dry-run") == 0 and len(tried) == 1
    assert_free(five.folder)


def test_a_folder_that_changes_after_it_was_found_is_not_read(five, monkeypatch, no_target, capsys) -> None:  # noqa: F811
    from opencrab.stores import _single_layout

    assert command("--apply")[0] == 0
    real = to_pg._single_source

    def found(folder):
        path = real(folder)
        monkeypatch.setattr(_single_layout, "detected_single_file", lambda _folder: "")  # 되돌리기가 시작되었다.
        return path

    monkeypatch.setattr(to_pg, "_single_source", found)
    assert migrate(monkeypatch, "--dry-run") == 2
    assert "changed its layout" in capsys.readouterr().out


def test_the_folder_does_not_matter_when_every_file_is_given(five, monkeypatch, no_target, tmp_path) -> None:  # noqa: F811
    damaged = tmp_path / "damaged"
    damaged.mkdir()
    (damaged / "ledger.json").write_text("{}", encoding="utf-8")
    where = ("--data-dir", str(damaged), "--doc-db", str(five.folder / "doc_store.db"), "--dry-run")
    assert migrate(monkeypatch, *where, "--only", "doc") == 0
    assert migrate(monkeypatch, *where, "--only", "doc,sql") == 2


def test_a_file_of_another_root_is_refused(five, monkeypatch, no_target, tmp_path) -> None:  # noqa: F811
    assert command("--apply")[0] == 0
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(RuntimeError, match="single SQLite root"):
        migrate(monkeypatch, "--data-dir", str(empty), "--doc-db", str(five.folder / "single.db"), "--only", "doc,sql")


# ---------------------------------------------------------------------------
# 단일 파일을 받지 않는 스크립트
# ---------------------------------------------------------------------------


def schema(folder: Path) -> list:
    with closing(sqlite3.connect(folder / "single.db")) as conn:
        return conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY 1, 2").fetchall()


def test_the_reconcile_script_only_diagnoses_one_file(five, tmp_path, capsys, monkeypatch) -> None:  # noqa: F811
    from scripts import reconcile_doc_graph_nodes as script

    assert command("--apply")[0] == 0
    # 진단은 빠진 색인도 만들지 않는다.
    edit(five.folder, "DROP INDEX idx_doc_nodes_updated")
    before = schema(five.folder)
    where = ["--local-data-dir", str(five.folder)]
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))  # 인자의 폴더와 환경의 폴더가 다르다.
    monkeypatch.setenv("SINGLE_SQLITE_FILE", str(tmp_path / "single.db"))
    assert script.main(where) == script.EXIT_OK
    capsys.readouterr()
    assert script.main([*where, "--apply", "--backup-to", str(tmp_path / "set")]) == script.EXIT_REJECTED
    assert "packs repair-rows --all" in capsys.readouterr().err
    assert not (tmp_path / "set").exists() and schema(five.folder) == before


def test_the_graph_identity_script_uses_the_folder_of_the_settings(five, capsys, monkeypatch, tmp_path) -> None:  # noqa: F811
    from opencrab.config import get_settings
    from scripts import migrate_graph_identity as script

    # 설정 파일에만 적은 폴더도 찾는다.
    monkeypatch.delenv("LOCAL_DATA_DIR")
    (tmp_path / "none.env").write_text(f"LOCAL_DATA_DIR={five.folder}\n", encoding="utf-8")
    get_settings.cache_clear()
    assert script.main([]) == 0
    assert "source_fingerprint" in capsys.readouterr().out
    assert command("--apply")[0] == 0
    get_settings.cache_clear()
    for args in ([], ["--db-path", str(five.folder / "graph.db")]):
        with pytest.raises(ValueError, match="does not migrate"):
            script.main(args)


def test_the_quantization_script_says_why_it_refuses(five, capsys, monkeypatch) -> None:  # noqa: F811
    from scripts import migrate_add_binary_quantization as script

    assert command("--apply")[0] == 0
    monkeypatch.setattr(sys, "argv", ["migrate_add_binary_quantization.py", "--dry-run"])
    assert script.main() == 3
    assert "five-file layout only" in capsys.readouterr().out


@pytest.fixture
def vector_only(new, monkeypatch):  # noqa: F811
    """본문은 PostgreSQL에 두고 로컬에는 벡터 파일만 둔다."""
    from opencrab.config import get_settings
    from opencrab.stores import factory

    monkeypatch.setenv("STORAGE_MODE", "pg")
    monkeypatch.setenv("VECTOR_BACKEND", "sqlite-vec")
    monkeypatch.setenv("EMBED_COLLECTION", f"vectors_{uuid.uuid4().hex}")
    get_settings.cache_clear()
    cfg = get_settings()
    with closing(factory.make_vector_store(cfg)) as store:
        store.upsert_texts(["vector text"], metadatas=[{"pack_id": "sample"}], ids=["v1"])
    path = new / cfg.vector_db_file
    assert list(new.glob("*.db")) == [path]
    return path


def test_vector_only_plan(vector_only, monkeypatch, no_target, capsys):
    assert migrate(monkeypatch, "--only", "vector", "--dry-run") == 0
    assert "rows: 1 (dim=4)" in capsys.readouterr().out
    assert list(vector_only.parent.glob("*.db")) == [vector_only]


def test_vector_only_copy(vector_only, database, monkeypatch):
    from opencrab.config import get_settings

    schema, dsn = database()
    monkeypatch.setenv("POSTGRES_URL", dsn)
    cfg = get_settings()
    with closing(to_pg._vec_sqlite_conn(str(vector_only))) as conn:
        [(stored,)] = conn.execute(f"SELECT embedding FROM {cfg.vector_collection}")
    assert migrate(monkeypatch, "--only", "vector", "--verify", "--pg-schema", schema) == 0
    [(node, pack, doc, meta, embedding)] = database.run(
        f'SELECT node_id, pack_id, document, metadata, embedding::text FROM "{schema}"."{cfg.embed_collection}"'
    )
    assert (node, pack, doc, meta["pack_id"]) == ("v1", "sample", "vector text", "sample")
    assert struct.pack("4f", *map(float, embedding.strip("[]").split(","))) == stored
    assert list(vector_only.parent.glob("*.db")) == [vector_only]
