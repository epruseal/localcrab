"""등록부 밖 팩 id의 등록 명령(#1044) 시험. 단일 SQLite, 다섯 파일과 PostgreSQL이 같은 시험을 돈다. 합성 자료만 쓴다."""

from __future__ import annotations

import json
import logging
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from opencrab import locking
from opencrab.auth import Principal, create_user, principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.ontology.query import HybridQuery
from opencrab.pack import delete_plan, load, ownership, read_scope
from opencrab.pack.delete_journal import journal_path
from opencrab.pack.register import register
from opencrab.stores import _pg_data_dir
from opencrab.stores.sql_store import SQLStore
from opencrab.versions.admin import AdminError
from tests._version_pg_env import PG_URL, PgVersionEnv
from tests.test_factory_single_file import (
    _fresh_single_registry as single_registry,  # noqa: F401  (autouse 고정물)
)
from tests.test_pack_audit import SECRET, VEC, A, B, World, _content, _write_source
from tests.test_pack_delete_command import ALL, NONE, _reads

LAYOUTS = ["single", "five", "postgres"]
# conftest가 시험 동안 끄는 함수 둘. 이 import는 그 앞(수집할 때)에 돈다.
PREPARE, COMPARE = _pg_data_dir._prepare, _pg_data_dir._compare


class PgWorld(World):
    """고유 스키마의 PostgreSQL. 저장소는 시험이 끝날 때 한 번만 닫는다."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        from opencrab.config import Settings

        self.layout, self.monkeypatch, self.root = "postgres", monkeypatch, tmp_path
        self.stores = ()
        monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
        self.env = PgVersionEnv(prefix="t1044")
        self.env.install()
        self.settings = Settings(STORAGE_MODE="pg", LOCAL_DATA_DIR=str(tmp_path), POSTGRES_URL=self.env.url)
        self.user_id = create_user(self.env.sql, "owner", is_local=True)

    def open(self) -> PgWorld:
        env = self.env
        billing = MagicMock()
        billing.on_ingest.return_value = {"ok": True}
        self.stores = (env.graph, env.docs, env.vec, env.sql)
        self.ctx = {"graph": env.graph, "docs": env.docs, "vector": env.vec, "sql": env.sql, "billing": billing,
                    "builder": OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec),
                    "hybrid": HybridQuery(env.vec, env.graph, doc_store=env.docs)}
        return self

    def close(self) -> None:
        if self.stores:
            assert self.ctx["hybrid"].stop_bm25_worker(timeout=10)
        self.stores = ()

    def run(self, role: str, sql: str, params: Any = None) -> list[tuple]:
        return self.env.q(sql, **(params or {}))


@pytest.fixture(params=LAYOUTS)
def world(request, tmp_path, monkeypatch):
    if request.param == "postgres" and not PG_URL:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    w = PgWorld(tmp_path, monkeypatch) if request.param == "postgres" else World(request.param, tmp_path, monkeypatch)
    try:
        w.open()
        for pack in (A, B):
            w.call("pack_create", title=pack, pack_id=pack, **_content(pack))
            _write_source(w, pack, f"{pack}-src")
        w.close()
        yield w
    finally:
        w.close()
        if request.param == "postgres":
            w.env.close()


# ---------------------------------------------------------------------------
# 도우미
# ---------------------------------------------------------------------------


def _pg(world: World) -> bool:
    return world.layout == "postgres"


def _table(world: World) -> str:
    return world.env.vec._table if _pg(world) else VEC


def _tag(world: World, column: str) -> str:
    return f"{column}->>'pack_id'" if _pg(world) else f"json_extract({column}, '$.pack_id')"


def _registry(world: World) -> list[tuple]:
    return sorted(world.run("sql", "SELECT pack_id, owner_id, visibility, status FROM packs"))


def _rows(world: World) -> dict[str, list[str]]:
    """내용을 담는 모든 표의 행."""
    tables = {"graph_nodes": "graph", "graph_edges": "graph", "doc_nodes": "docs", "doc_sources": "docs",
              "ontology_nodes": "sql", "ontology_edges": "sql"}
    out = {table: sorted(map(repr, world.run(role, f"SELECT * FROM {table}"))) for table, role in tables.items()}
    vectors = world.run("vec", f"SELECT node_id, pack_id, document, metadata, embedding FROM {_table(world)}")
    return out | {"vectors": sorted(map(repr, vectors))}


def _unregister(world: World, *packs: str) -> None:
    """등록 행이 빠진 상태. 등록부가 생기기 전의 자료와 손으로 지운 등록부가 이렇다."""
    for pack in packs:
        world.run("sql", "DELETE FROM packs WHERE pack_id = :p", {"p": pack})


def _retag(world: World, role: str, table: str, where: str, value: Any) -> None:
    """행 하나의 팩 태그를 바꾼다."""
    changed = (f"UPDATE {table} SET properties = jsonb_set(properties, '{{pack_id}}', CAST(:v AS jsonb)) WHERE {where}"
               if _pg(world) else
               f"UPDATE {table} SET properties = json_set(properties, '$.pack_id', json(:v)) WHERE {where}")
    world.run(role, changed, {"v": json.dumps(value)})


def _leave_only(world: World, kind: str) -> str:
    """등록부 밖 id 하나의 내용을 한 저장소에만 남긴다. 그 id를 돌려준다."""
    if kind == "edge":
        _retag(world, "graph", "graph_edges", f"from_id = '{B}-e0'", "ghost")
        return "ghost"
    if kind == "number":
        _retag(world, "graph", "graph_nodes", f"node_id = '{B}-e3'", 1044)
        return "1044"
    if kind == "odd id":
        _retag(world, "graph", "graph_nodes", f"node_id = '{B}-e3'", "옛 팩/하나")
        return "옛 팩/하나"
    _unregister(world, A)
    world.run("graph", f"DELETE FROM graph_edges WHERE {_tag(world, 'properties')} = :p", {"p": A})
    world.run("graph", f"DELETE FROM graph_nodes WHERE {_tag(world, 'properties')} = :p", {"p": A})
    if kind != "document":
        world.run("docs", f"DELETE FROM doc_nodes WHERE {_tag(world, 'properties')} = :p", {"p": A})
    if kind != "source":
        mine = f"SELECT source_id FROM doc_sources WHERE {_tag(world, 'metadata')} = :p"
        world.run("docs", f"DELETE FROM doc_source_integrity WHERE source_id IN ({mine})", {"p": A})
        world.run("docs", f"DELETE FROM doc_sources WHERE {_tag(world, 'metadata')} = :p", {"p": A})
    if kind != "vector":
        world.run("vec", f"DELETE FROM {_table(world)} WHERE pack_id = :p", {"p": A})
    if kind == "loader record":
        world.run("sql", "INSERT INTO version_loader_builds (pack_id, build_id, built_at_us, built_at) "
                         "VALUES (:p, 'b', 1, '2026-01-01T00:00:00.000000Z')", {"p": A})
    return A


def _cli(world: World, *args: str):
    from opencrab import auth, cli, config

    world.monkeypatch.setattr(config, "get_settings", lambda: world.settings)
    world.monkeypatch.setattr(auth, "require_local_principal", lambda *a, **k: world.principal)
    if _pg(world):
        # 팩토리는 public 스키마를 쓴다. 이 시험의 스키마에서 연 저장소를 준다.
        env = world.env
        kept = [SimpleNamespace(has_pack_rows=store.has_pack_rows) for store in (env.graph, env.docs, env.vec)]
        world.monkeypatch.setattr(cli, "_make_stores", lambda *a, **k: SimpleNamespace(
            graph=kept[0], doc=kept[1], vector=kept[2], sql=env.sql, close=lambda: None))
    return CliRunner().invoke(cli.main, ["packs", "register", *args])


def _out(result: Any) -> dict[str, Any]:
    return json.loads(result.stdout)


def _start(world: World) -> None:
    """서비스가 시작할 때 하는 확인."""
    world.open()
    try:
        read_scope.assert_registry_covers_graph(world.ctx["sql"], world.ctx["graph"])
    finally:
        world.close()


def _stores(world: World) -> SimpleNamespace:
    graph, docs, vec, sql = world.stores
    return SimpleNamespace(graph=graph, doc=docs, vector=vec, sql=sql)


# ---------------------------------------------------------------------------
# 등록
# ---------------------------------------------------------------------------


def test_registers_one_of_two_ids_and_the_service_starts_after_both(world):
    """계획은 쓰지 않는다. 적용은 그 id의 등록 행만 더한다. 다른 id와 내용 행은 그대로다."""
    _unregister(world, A, B)
    registry, rows = _registry(world), _rows(world)
    with pytest.raises(read_scope.RegistryGraphMismatchError, match=f"{A}, {B}"):
        _start(world)

    planned = _cli(world, A)
    assert planned.exit_code == 0, planned.output
    assert _out(planned) == {"schema": "localcrab.pack-register/v1", "mode": "plan", "pack_id": A,
                             "content": {"graph": True, "document": True, "vector": True},
                             "visibility": "private", "registered": False}
    assert _registry(world) == registry and _rows(world) == rows

    applied = _cli(world, A, "--apply")
    assert applied.exit_code == 0, applied.output
    assert _out(applied) == _out(planned) | {"mode": "apply", "registered": True}
    assert _registry(world) == sorted([*registry, (A, world.user_id, "private", "ready")])
    assert _rows(world) == rows
    with pytest.raises(read_scope.RegistryGraphMismatchError) as raised:
        _start(world)
    assert f"registry: {B}." in str(raised.value)

    assert _cli(world, B, "--apply").exit_code == 0
    _start(world)
    assert _rows(world) == rows


def test_the_owner_searches_and_deletes_a_registered_pack(world):
    """등록하면 소유자의 읽기에 나온다. 다른 사용자에게는 나오지 않는다. 소유자가 지울 수 있다."""
    _unregister(world, A)
    world.open()
    # source는 저장소를 직접 읽은 값이다. 등록과 관계없이 있다.
    assert _reads(world, A) == NONE | {"source": True}
    # 이미 읽은 저장소에도 바로 나온다. 서비스를 다시 시작하지 않는다.
    register(_stores(world), world.principal, A, data_dir=str(world.root), apply=True)
    assert _reads(world, A) == ALL == _reads(world, B)
    other = Principal(user_id=create_user(world.ctx["sql"], "other"), is_local=False, disabled=False)
    # 새 사용자는 자기 기본 팩 하나를 받는다.
    assert ownership.readable_pack_ids(world.ctx["sql"], other).isdisjoint({A, B})
    graph, docs, vec, sql = world.stores
    with principal_scope(world.principal):
        load.delete_pack(A, graph, docs, vec, sql=sql)
    # 다섯 파일의 삭제는 등록 행을 남긴다.
    assert _reads(world, A) == NONE | {"listed": world.layout == "five"} and _reads(world, B) == ALL
    assert not any(store.has_pack_rows(A) for store in (graph, docs, vec))
    world.close()


@pytest.mark.parametrize(("kind", "place"), [
    ("edge", "graph"), ("number", "graph"), ("odd id", "graph"),
    ("document", "document"), ("source", "document"), ("vector", "vector"),
])
def test_registers_an_id_that_only_one_store_holds(world, kind, place):
    """새 팩 생성이 남은 내용 때문에 거부하는 id는 모두 등록할 수 있다."""
    pack = _leave_only(world, kind)
    result = _cli(world, pack, "--apply")
    assert result.exit_code == 0, result.output
    assert [name for name, found in _out(result)["content"].items() if found] == [place]
    assert (pack, world.user_id, "private", "ready") in _registry(world)
    _start(world)


# ---------------------------------------------------------------------------
# 거부
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("case", ["ready", "partial", "creating", "deletion record", "deletion journal", "nothing", "loader record"])
def test_a_refusal_writes_nothing(world, case, apply):
    pack, status = A, None
    if case in ("ready", "partial", "creating"):
        status = case
        world.run("sql", "UPDATE packs SET status = :s WHERE pack_id = :p", {"s": case, "p": A})
    elif case == "deletion record":
        if world.layout != "single":
            pytest.skip("삭제 기록의 표는 단일 파일만 쓴다")
        _unregister(world, A)
        world.run("sql", "INSERT INTO pack_delete_operations (operation_id, pack_id, incarnation, state) "
                         "VALUES ('op', :p, 'old', 'pending')", {"p": A})
    elif case == "deletion journal":
        _unregister(world, A)
        path = journal_path(world.root, A)
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    elif case == "nothing":
        pack = "no-such-pack"
    else:
        if not _pg(world):
            pytest.skip("판본 적재 기록은 판본을 설치한 저장소에만 있다")
        _leave_only(world, case)
    before, rows = _registry(world), _rows(world)
    result = _cli(world, pack, *(["--apply"] if apply else []))
    assert result.exit_code == 1, result.output
    want = {"deletion record": "deletion_pending", "deletion journal": "deletion_pending",
            "nothing": "no_content", "loader record": "no_content"}
    out = _out(result)
    assert (out["error"], out.get("status")) == (want.get(case, "registered"), status)
    assert ("version loader record" in out["detail"]) is (case == "loader record")
    assert _registry(world) == before and _rows(world) == rows


def test_an_id_longer_than_the_registry_column_is_refused(world):
    """PostgreSQL은 넘친 부분이 공백뿐이면 잘라서 저장한다. 그러면 다른 id가 등록되고 성공으로 끝난다."""
    longest = "a" * ownership.PACK_ID_COLUMN_LIMIT
    for name, pack in (("e2", longest + " "), ("e3", longest)):
        _retag(world, "graph", "graph_nodes", f"node_id = '{B}-{name}'", pack)
    before = _registry(world)
    for apply in ([], ["--apply"]):
        result = _cli(world, longest + " ", *apply)
        assert result.exit_code == 1 and _out(result)["error"] == "id_too_long"
    assert _registry(world) == before
    assert _cli(world, longest, "--apply").exit_code == 0
    assert (longest, world.user_id, "private", "ready") in _registry(world)


def test_an_unavailable_registry_is_refused(world, monkeypatch):
    """표를 만들지 못한 등록부 저장소에도 엔진이 남아 있어 INSERT가 될 수 있다."""
    _unregister(world, A)
    before = _registry(world)
    world.open()
    with monkeypatch.context() as patched:
        patched.setattr(world.ctx["sql"], "_available", False)
        for apply in (False, True):
            with pytest.raises(AdminError, match="store_unavailable"):
                register(_stores(world), world.principal, A, data_dir=str(world.root), apply=apply)
    world.close()
    assert _registry(world) == before


def test_the_registered_pack_has_an_incarnation_without_the_trigger(tmp_path, monkeypatch):
    """세대가 없는 팩은 쓰기와 삭제를 받지 않는다. 세대를 넣는 트리거가 없어도 등록한 팩은 세대를 가진다."""
    w = World("single", tmp_path, monkeypatch).open()
    w.call("pack_create", title=A, pack_id=A, **_content(A))
    w.close()
    _unregister(w, A)
    w.run("sql", "DROP TRIGGER pack_incarnation_new")
    result = _cli(w, A, "--apply")
    assert result.exit_code == 0, result.output
    [(incarnation,)] = w.run("sql", "SELECT incarnation FROM packs WHERE pack_id = ?", (A,))
    assert re.fullmatch("[0-9a-f]{32}", incarnation)


@pytest.mark.parametrize("layout", ["single", "five"])
def test_the_local_user_of_the_command(layout, tmp_path, monkeypatch):
    """실제 인증을 거친다. 사용자가 없는 것과 비활성인 것은 할 일이 다르다."""
    from opencrab import cli, config

    w = World(layout, tmp_path, monkeypatch).open()
    w.call("pack_create", title=A, pack_id=A, **_content(A))
    w.close()
    _unregister(w, A)
    monkeypatch.setattr(config, "get_settings", lambda: w.settings)
    for is_local, disabled, error in ((0, 0, "local_principal_required"), (1, 1, "local_principal_disabled"),
                                      (1, 0, None)):
        w.run("sql", "UPDATE users SET is_local = ?, disabled = ? WHERE user_id = ?", (is_local, disabled, w.user_id))
        result = CliRunner().invoke(cli.main, ["packs", "register", A, "--apply"])
        assert _out(result).get("error") == error, result.output
        assert w.user_id not in result.output
        assert ((A, w.user_id, "private", "ready") in _registry(w)) is (error is None)


def test_apply_keeps_the_lock_from_the_check_to_the_row(world, monkeypatch):
    """확인과 INSERT 사이에 다른 쓰기가 끼지 못한다. 계획은 잠그지 않는다."""
    _unregister(world, A)
    seen: list[tuple[str, bool]] = []

    def spy(name: str) -> None:
        real = getattr(ownership, name)

        def call(*args, **kwargs):
            held = getattr(locking._held, "locks", {})
            seen.append((name, str(world.root.resolve() / "write.lock") in held))
            return real(*args, **kwargs)

        monkeypatch.setattr(ownership, name, call)

    for name in ("get_pack", "_deletion_pending", "_insert_pack"):
        spy(name)
    world.open()
    try:
        register(_stores(world), world.principal, A, data_dir=str(world.root), apply=False)
        assert seen == [("get_pack", False), ("_deletion_pending", False)]
        seen.clear()
        register(_stores(world), world.principal, A, data_dir=str(world.root), apply=True)
        assert seen == [("get_pack", True), ("_deletion_pending", True), ("_insert_pack", True)]
    finally:
        world.close()


def test_a_row_that_another_host_adds_first_is_not_replaced(world, monkeypatch):
    """파일 잠금은 다른 호스트를 막지 못한다. 등록부의 기본 키가 마지막 확인이다."""
    _unregister(world, A)
    real = ownership._insert_pack

    def late(sql, pack_id, owner_id, *args, **kwargs):
        assert real(sql, pack_id, other, *args)
        return real(sql, pack_id, owner_id, *args, **kwargs)

    world.open()
    other = create_user(world.ctx["sql"], "other")
    monkeypatch.setattr(ownership, "_insert_pack", late)
    with pytest.raises(AdminError, match="registered"):
        register(_stores(world), world.principal, A, data_dir=str(world.root), apply=True)
    assert ownership.get_pack(world.ctx["sql"], A)["owner_id"] == other
    world.close()


def test_failures_of_the_command(world, monkeypatch):
    """경로와 설정 값이 든 예외의 문장은 내지 않는다. 운영자가 할 일을 적은 문장은 그대로 낸다."""
    from opencrab import auth, cli
    from opencrab.stores._pg_data_dir import DataDirMismatchError

    _unregister(world, A)
    before = _registry(world)

    def fail(exc: Exception):
        def raising(*_args, **_kwargs):
            raise exc
        return raising

    for exc, error in ((RuntimeError(SECRET), "store_unavailable"), (TimeoutError(SECRET), "store_in_use")):
        with monkeypatch.context() as patched:
            patched.setattr("opencrab.pack.register.register", fail(exc))
            result = _cli(world, A, "--apply")
        assert result.exit_code == 1 and _out(result)["error"] == error and SECRET not in result.output
    with monkeypatch.context() as patched:
        patched.setattr("opencrab.pack.register.register", fail(DataDirMismatchError()))
        result = _cli(world, A, "--apply")
    assert result.exit_code == 1 and str(DataDirMismatchError()) in result.output
    _cli(world, A)
    monkeypatch.setattr(auth, "require_local_principal", fail(auth.LocalPrincipalRequiredError("no user")))
    result = CliRunner().invoke(cli.main, ["packs", "register", A, "--apply"])
    assert result.exit_code == 1 and _out(result) == {"error": "local_principal_required"}
    assert _registry(world) == before


def test_the_plan_leaves_the_schema_of_a_single_file(tmp_path, monkeypatch):
    """계획은 문서 저장소의 빠진 색인을 만들지 않는다. 표와 색인의 정의, 행이 앞뒤로 같다."""
    w = World("single", tmp_path, monkeypatch).open()
    w.call("pack_create", title=A, pack_id=A, **_content(A))
    w.close()
    _unregister(w, A)
    # 문서 저장소가 만드는 색인이다. 그래프와 등록부의 저장소는 자기 색인을 언제나 다시 만든다.
    index = "idx_doc_nodes_updated"
    w.run("docs", f"DROP INDEX {index}")
    schema = "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
    before, rows = w.run("sql", schema), _rows(w)
    result = _cli(w, A)
    assert result.exit_code == 0, result.output
    assert w.run("sql", schema) == before and _rows(w) == rows
    # 대조군. 보통의 열기는 이 색인을 다시 만든다.
    w.open().close()
    assert index in [name for _, name, _, _ in w.run("sql", schema)]


@pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
def test_the_schema_of_the_content_belongs_to_this_data_directory(tmp_path, monkeypatch):
    """등록부의 INSERT는 접속의 첫 스키마만 대조한다. 내용의 스키마가 다른 디렉터리의 것이면 등록하지 않는다."""
    mine, theirs = tmp_path / "mine", tmp_path / "theirs"
    mine.mkdir()
    theirs.mkdir()
    env, other = PgVersionEnv(prefix="t1044"), None
    try:
        w = SimpleNamespace(sql=env.sql, graph=env.graph, doc=env.docs, vector=env.vec)
        env.graph.upsert_node("Entity", "e-1", {"pack_id": A}, "concept")
        monkeypatch.setattr(_pg_data_dir, "_prepare", PREPARE)
        monkeypatch.setattr(_pg_data_dir, "_compare", COMPARE)
        monkeypatch.setenv("LOCAL_DATA_DIR", str(theirs))
        _pg_data_dir.check_data_dir(env.graph)

        monkeypatch.setenv("LOCAL_DATA_DIR", str(mine))
        other = PgVersionEnv(prefix="t1044b")
        w.sql = other.sql
        owner = Principal(user_id=create_user(other.sql, "owner", is_local=True), is_local=True, disabled=False)
        with pytest.raises(_pg_data_dir.DataDirMismatchError):
            register(w, owner, A, data_dir=str(mine), apply=True)
        assert ownership.get_pack(other.sql, A) is None
    finally:
        if other is not None:
            other.close()
        env.close()


# ---------------------------------------------------------------------------
# 안내
# ---------------------------------------------------------------------------


def test_the_refusal_shows_an_odd_id_as_it_is(tmp_path, monkeypatch):
    """운영자는 거부 문장의 글자를 그대로 등록에 준다. 화면이 표시 문법이나 그림 문자로 바꾸거나 접지 않는다."""
    from opencrab import cli

    odd = "old[red]:key:" + "x" * 120
    w = World("single", tmp_path, monkeypatch).open()
    w.call("pack_create", title=B, pack_id=B, **_content(B))
    w.close()
    _retag(w, "graph", "graph_nodes", f"node_id = '{B}-e3'", odd)
    _cli(w, B)  # 이 배치의 설정과 사용자를 명령에 연결한다
    for command in (["packs", "list"], ["packs", "show", B], ["query", "anything"]):
        result = CliRunner().invoke(cli.main, command)
        assert result.exit_code == 1 and odd in result.output, (command, result.output)


@pytest.mark.parametrize("layout", ["single", "five"])
def test_the_shared_world_stops_the_rebuild_thread(tmp_path, monkeypatch, layout):
    """DB 노드 색인을 끄면 쓰기가 재구축 스레드를 띄운다. ``World.close``가 멈춘다(#534)."""
    monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", "0")
    w = World(layout, tmp_path, monkeypatch).open()
    w.call("pack_create", title=A, pack_id=A, **_content(A))
    worker = w.ctx["hybrid"]._bm25_worker
    w.close()
    assert worker is not None and not worker.is_alive()


def test_every_message_names_a_command_that_exists(tmp_path, monkeypatch, caplog):
    """제품이 가리키는 명령과 선택지가 실제로 있다."""
    from opencrab import cli

    w = World("single", tmp_path, monkeypatch).open()
    for pack in (A, B):
        w.call("pack_create", title=pack, pack_id=pack, **_content(pack))
    w.close()
    _unregister(w, A)
    with pytest.raises(read_scope.RegistryGraphMismatchError) as raised:
        _start(w)
    w.open()
    with caplog.at_level(logging.WARNING):
        w.call("pack_create", title=A, pack_id=A, nodes=[], edges=[])
        empty = SQLStore(f"sqlite:///{tmp_path / 'empty.db'}")
        read_scope.assert_registry_covers_graph(empty, MagicMock(available=True, **{"list_pack_ids.return_value": set()}))
        empty.close()
    w.close()
    warned = [record.getMessage() for record in caplog.records]
    messages = {"start": str(raised.value), "plan": delete_plan.REGISTER_INSTEAD,
                "taken id": next(text for text in warned if "no registry row but" in text),
                "empty registry": next(text for text in warned if "registry is empty" in text)}
    for where, text in messages.items():
        named = re.findall(r"opencrab packs ([a-z0-9-]+)((?: (?:--[a-z-]+|[A-Z_]+))*)", text)
        assert named, where
        for name, rest in named:
            command = cli.packs.commands[name]
            options = {opt for param in command.params for opt in param.opts}
            assert set(re.findall(r"--[a-z-]+", rest)) <= options, (where, name, rest)
    assert all("packs register" in messages[where] for where in ("start", "plan", "taken id"))
