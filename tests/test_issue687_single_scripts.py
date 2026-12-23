"""단일 SQLite에서 쓰는 두 스크립트의 시험: 원문 벡터 복구(#687)와 예시 자료(#1018).

복구 도구는 ``tests/test_pack_audit.py``의 다섯 파일과 단일 root에서 명령으로 돌린다. 예시 자료는 다섯 파일,
단일 파일, PostgreSQL의 실제 저장소에 쓴다. 임베딩만 가짜이고 자료는 합성이다.
"""

from __future__ import annotations

import json
import runpy
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from opencrab.ontology.query import HybridQuery
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from opencrab.versions import admin
from scripts import recover_source_vectors as recovery
from scripts import seed_ontology
from tests._version_env import PACK, batch, law_item
from tests._version_pg_env import PG_URL
from tests._write_entry_env import Deployment, Embedder
from tests.test_factory_single_file import _DIM, _hash_embed, _names, _point_at, _single_env
from tests.test_factory_single_file import (
    _fresh_single_registry as single_registry,  # noqa: F401  (autouse 고정물)
)
from tests.test_pack_audit import VEC, A, B, World
from tests.test_pack_audit import single as single  # noqa: PLC0414  (고정물)
from tests.test_pack_audit import world as world  # noqa: PLC0414  (고정물)

SOURCE, OTHER = f"{A}-src", f"{B}-src"
LEGACY_FILES = {"graph.db", "doc_store.db", "opencrab.db", "vectors.db"}


# ---------------------------------------------------------------------------
# recover_source_vectors.py
# ---------------------------------------------------------------------------


def _vector(world: World, source_id: str = SOURCE) -> tuple:
    [row] = world.run("vec", f"SELECT pack_id, document, embedding, metadata FROM {VEC} WHERE node_id = ?", (source_id,))
    return row


def _damage(world: World, source_id: str = SOURCE, other: str = OTHER, text: str | None = "stale text") -> tuple:
    """벡터의 값을 다른 원문의 것으로, 글을 ``text``로 바꾼다. 바꾸기 전의 행을 준다."""
    good, wrong = _vector(world, source_id), _vector(world, other)
    text = good[1] if text is None else text
    world.run("vec", f"UPDATE {VEC} SET document = ?, embedding = ? WHERE node_id = ?", (text, wrong[2], source_id))
    assert _vector(world, source_id)[1:3] == (text, wrong[2]) and wrong[2] != good[2]
    return good


def _files(root: Path) -> set[str]:
    """root의 파일 이름. 여닫을 때마다 생기고 사라지는 WAL 곁파일은 뺀다."""
    return {name for name in _names(root) if not name.endswith(("-wal", "-shm"))}


class Tool:
    """복구 도구의 명령을 이 배치의 설정으로 실행한다."""

    def __init__(self, world: World, tmp_path: Path, capsys, *ids: str) -> None:
        self.world, self.capsys = world, capsys
        self.approved, self.run_dir, self.sets = (tmp_path / name for name in ("approved.jsonl", "run", "sets"))
        self.approved.write_text("".join(json.dumps({"id": i}) + "\n" for i in ids or (SOURCE,)), encoding="utf-8")
        self.sets.mkdir()
        if world.layout == "single":
            _single_env(world.monkeypatch, world.root)
        else:
            _point_at(world.monkeypatch, world.root)
            world.monkeypatch.setenv("STORAGE_MODE", "sqlite")
            world.monkeypatch.setenv("EMBED_DIM", str(_DIM))
        world.monkeypatch.setenv("EMBEDDING_BACKEND", "openai")

    def __call__(self, *extra: str) -> tuple[int, str, str]:
        code = recovery._main(["--approved", str(self.approved), "--run-dir", str(self.run_dir), *extra])
        out = self.capsys.readouterr()
        return code, out.out, out.err

    def apply(self, backup_to: Path | None = None) -> tuple[int, str, str]:
        return self("--apply", "--backup-to", str(backup_to or self.sets))


def test_recovery_rewrites_the_vector_from_the_source(world, tmp_path, capsys):
    good, other = _damage(world), _vector(world, OTHER)
    names = _files(world.root)
    tool = Tool(world, tmp_path, capsys)
    assert tool()[:2] == (0, '{"planned": 1}\n')
    assert _vector(world)[1] == "stale text" and _files(world.root) == names
    code, out, err = tool.apply()
    assert (code, out) == (0, '{"verified": 1}\n'), err
    assert _vector(world)[:3] == good[:3] and _vector(world, OTHER) == other
    [copied] = tool.sets.iterdir()
    saved = json.loads((tool.run_dir / "manifest.json").read_text("utf-8"))["backup"]
    assert Path(saved["set"]) == copied
    # 백업은 고치기 전의 행을 담는다.
    path = copied / ("single.db" if world.layout == "single" else "vectors.db")
    with closing(admin._connect_write(path)) as conn:
        assert conn.execute(f"SELECT document FROM {VEC} WHERE node_id = ?", (SOURCE,)).fetchall() == [("stale text",)]
    if world.layout == "single":
        assert not LEGACY_FILES & _files(world.root)


def test_an_old_file_in_the_single_root_is_not_read(single, tmp_path, capsys):
    good = _damage(single)
    decoy = single.root / "doc_store.db"
    shutil.copy2(tmp_path / "live" / "doc_store.db", decoy)
    with closing(sqlite3.connect(decoy)) as conn, conn:
        conn.execute("DELETE FROM doc_sources")
        conn.execute("INSERT INTO doc_sources(source_id, text, metadata, ingested_at) VALUES (?, 'old text', ?, '')",
                     (SOURCE, json.dumps({"pack_id": A})))
    raw = decoy.read_bytes()
    tool = Tool(single, tmp_path, capsys)
    assert tool()[0] == 0
    code, _out, err = tool.apply()
    assert code == 0, err
    assert _vector(single)[:3] == good[:3] and decoy.read_bytes() == raw


def _pending_delete(world: World) -> None:
    world.run("sql", "INSERT INTO pack_delete_operations(operation_id, pack_id, incarnation, state) "
                     "SELECT 'op', pack_id, incarnation, 'pending' FROM packs WHERE pack_id = ?", (A,))


def _made_again(world: World) -> None:
    from opencrab.pack.ownership import create_pack

    world.run("sql", "DELETE FROM packs WHERE pack_id = ?", (A,))
    world.open()
    create_pack(world.stores[3], world.user_id, A)
    world.close()


def _bad_representation(world: World) -> None:
    world.monkeypatch.setattr(SqliteVecStore, "verify_recovery_row", lambda self, node_id: False)


def _skip_backup(world: World) -> None:
    """삭제 예약이 있으면 단일 백업도 거부한다. 쓰기의 검사를 보려고 백업을 건너뛴다."""
    done = SimpleNamespace(returncode=0, stdout=json.dumps({"set_dir": "x"}), stderr="")
    world.monkeypatch.setattr(recovery.subprocess, "run", lambda *a, **k: done)
    world.monkeypatch.setattr("opencrab.stores.backup.verify_backup_set", lambda path: {})


REFUSED = {
    "deletion_pending": (_pending_delete, "online backup command failed: ERROR"),
    "deletion_pending_after_the_backup": (lambda w: (_pending_delete(w), _skip_backup(w)), "pack deletion is pending"),
    "pack_made_again": (_made_again, "pack incarnation changed"),
    "source_changed": (
        lambda w: w.run("docs", "UPDATE doc_sources SET text = 'newer' WHERE source_id = ?", (SOURCE,)),
        "changed after dry-run"),
    "bad_representation": (_bad_representation, "embedding representation is invalid"),
}


@pytest.mark.parametrize("name", REFUSED)
def test_a_refused_recovery_leaves_the_vector_alone(single, tmp_path, capsys, name):
    """쓴 뒤의 확인이 실패해도 그 행은 되돌아간다."""
    break_it, message = REFUSED[name]
    _damage(single)
    tool = Tool(single, tmp_path, capsys)
    assert tool()[0] == 0
    break_it(single)
    before = _vector(single)
    code, out, err = tool.apply()
    assert (code, out) == (1, "") and message in err, err
    assert _vector(single) == before


def test_a_failed_source_is_tried_again_and_an_earlier_one_stays(single, tmp_path, capsys):
    """원문마다 따로 커밋한다. 둘째 벡터는 값만 틀렸으므로, 되돌아간 행을 쓴 것으로 적으면 글의 비교가 그냥 통과한다."""
    other_good = _damage(single, OTHER, SOURCE, text=None)
    good = _damage(single, SOURCE, f"{B}-e0")
    stale = _vector(single, OTHER)
    tool = Tool(single, tmp_path, capsys, SOURCE, OTHER)
    assert tool()[0] == 0
    real = SqliteVecStore.verify_recovery_row
    single.monkeypatch.setattr(SqliteVecStore, "verify_recovery_row",
                               lambda self, node_id: node_id == SOURCE and real(self, node_id))
    assert tool.apply()[0] == 1
    assert _vector(single)[:3] == good[:3] and _vector(single, OTHER) == stale
    targets = json.loads((tool.run_dir / "manifest.json").read_text("utf-8"))["targets"]
    assert [target["state"] for target in targets] == ["verified", "planned"]
    single.monkeypatch.setattr(SqliteVecStore, "verify_recovery_row", real)
    assert tool.apply()[0] == 0
    assert _vector(single)[:3] == good[:3] and _vector(single, OTHER)[:3] == other_good[:3]


RESUMED = {
    "pack_made_again": (_made_again, "pack incarnation changed"),
    "deletion_pending": (REFUSED["deletion_pending_after_the_backup"][0], "pack deletion is pending"),
    "values_changed": (lambda w: _damage(w, SOURCE, f"{B}-e0", text=None), "recovered vector changed"),
}


@pytest.mark.parametrize("name", RESUMED)
def test_a_resumed_run_checks_the_recovered_source_again(single, tmp_path, capsys, name):
    """앞 실행이 끝낸 원문도 다시 확인한다. 하나라도 어긋나면 나머지를 쓰지 않는다."""
    break_it, message = RESUMED[name]
    _damage(single)
    _damage(single, OTHER, f"{A}-e0")
    tool = Tool(single, tmp_path, capsys, SOURCE, OTHER)
    assert tool()[0] == 0
    real = SqliteVecStore.verify_recovery_row
    with single.monkeypatch.context() as patch:
        patch.setattr(SqliteVecStore, "verify_recovery_row",
                      lambda self, node_id: node_id == SOURCE and real(self, node_id))
        assert tool.apply()[0] == 1
    break_it(single)
    before = _vector(single), _vector(single, OTHER)
    code, out, err = tool.apply()
    assert (code, out) == (1, "") and message in err, err
    assert (_vector(single), _vector(single, OTHER)) == before


@pytest.mark.parametrize("text", ["stale text", None])
def test_a_stop_between_the_commit_and_the_record_needs_a_new_plan(single, tmp_path, capsys, text):
    """``None``은 임베딩 값만 틀린 행이다. 복구가 적는 metadata로 맞춘 뒤에 값만 바꾼다."""
    good = _damage(single)
    tool = Tool(single, tmp_path, capsys)
    if text is None:
        assert tool()[0] == 0 and tool.apply()[0] == 0
        tool.run_dir = tmp_path / "first-run"
        recovered = _damage(single, text=None)
        assert _vector(single)[3] == recovered[3]
    assert tool()[0] == 0
    real = recovery.write_manifest

    def stop(path: Path, value: dict[str, Any]) -> None:
        if value["targets"][0]["state"] != "planned":
            raise recovery.RecoveryError("stopped")
        real(path, value)

    with single.monkeypatch.context() as patch:
        patch.setattr(recovery, "write_manifest", stop)
        assert tool.apply()[0] == 1
    assert _vector(single)[:3] == good[:3]
    assert text is not None or _vector(single) == recovered
    code, _out, err = tool.apply()
    assert code == 1 and "changed after dry-run" in err, err
    tool.run_dir = tmp_path / "second-run"
    assert tool()[0] == 0 and tool.apply()[0] == 0
    assert _vector(single)[:3] == good[:3]


@pytest.mark.parametrize("generations", [None, {}, {A: None}, {A: ""}])
def test_a_plan_without_the_pack_generation_is_refused(single, tmp_path, capsys, generations):
    """앞 판이 만든 실행 기록에는 세대가 없다."""
    _damage(single)
    tool = Tool(single, tmp_path, capsys)
    assert tool()[0] == 0
    path = tool.run_dir / "manifest.json"
    value = json.loads(path.read_text("utf-8"))
    assert value["pack_incarnations"][A]
    if generations is None:
        del value["pack_incarnations"]
    else:
        value["pack_incarnations"] = generations
    path.write_text(json.dumps(value), encoding="utf-8")
    code, _out, err = tool.apply()
    assert code == 1 and "no pack generations" in err and list(tool.sets.iterdir()) == [], err


def test_a_version_source_is_not_planned(single, tmp_path, capsys):
    assert admin.install_apply(single.settings)["result"] == "installed"
    single.admin.record(batch(law_item(body="body", chunks=["one chunk"]), pack=A))
    [(source_id,)] = single.run("sql", "SELECT source_id FROM content_sources LIMIT 1")
    before = _vector(single, source_id)
    code, _out, err = Tool(single, tmp_path, capsys, source_id)()
    assert code == 1 and "belongs to a version record" in err, err
    assert _vector(single, source_id) == before


def test_recovery_embeds_outside_the_write_lock(single, tmp_path, capsys):
    from opencrab.stores import factory

    _damage(single)
    tool = Tool(single, tmp_path, capsys)
    assert tool()[0] == 0
    probe = Embedder(single.root)
    held: list[bool] = []

    def embed(texts: list[str]) -> Any:
        held.append(probe.locked())
        return _hash_embed(texts)

    single.monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda settings: embed)
    assert tool.apply()[0] == 0
    assert held == [False]


@pytest.mark.parametrize("name", ["inside", "missing"])
def test_a_bad_backup_directory_is_refused_with_the_reason(single, tmp_path, capsys, name):
    _damage(single)
    tool = Tool(single, tmp_path, capsys)
    assert tool()[0] == 0
    before, names = _vector(single), _files(single.root)
    code, _out, err = tool.apply(single.root if name == "inside" else tmp_path / "absent")
    assert code == 1 and "existing directory outside the data directory" in err, err
    assert _vector(single) == before and _files(single.root) == names


# ---------------------------------------------------------------------------
# seed_ontology.py
# ---------------------------------------------------------------------------


PG_MODE = pytest.param("pg", marks=pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set"))


@pytest.fixture(params=["five", "single", PG_MODE])
def dep(request, tmp_path, monkeypatch):
    built = Deployment(tmp_path / "store", monkeypatch, request.param)
    yield built
    built.close()


def _assert_seeded(dep: Deployment, code: int, out: str) -> None:
    assert code == 0 and "FAIL" not in out and "Seed complete!" in out, out
    for _space, _node_type, node_id, _props in seed_ontology.NODES:
        assert dep.graph.get_nodes_by_id(node_id)[0]["pack_id"] == PACK, node_id
    for text, source_id, _meta in seed_ontology.INGEST_TEXTS:
        source, vector = dep.docs.get_source(source_id), dep.vec.get_by_id(source_id)
        assert (source["text"], source["metadata"]["pack_id"]) == (text, PACK)
        assert (vector["document"], vector["metadata"]["pack_id"]) == (text, PACK)
        [node] = dep.graph.get_nodes_by_id(source_id)
        assert (node["node_type"], node["pack_id"]) == ("TextUnit", PACK)
    for _from_space, from_id, relation, _to_space, to_id in seed_ontology.EDGES:
        types = [dep.graph.get_nodes_by_id(node_id)[0]["node_type"] for node_id in (from_id, to_id)]
        assert dep.graph.get_edge(types[0], from_id, relation, types[1], to_id), (from_id, relation, to_id)


def test_the_seed_data_is_stored_completely_and_again(dep, monkeypatch):
    _assert_seeded(dep, *dep.seed(monkeypatch))
    count = dep.graph.count_nodes()
    assert count >= len(seed_ontology.NODES) + len(seed_ontology.INGEST_TEXTS)
    _assert_seeded(dep, *dep.seed(monkeypatch))
    assert dep.graph.count_nodes() == count


@pytest.mark.parametrize("dep", ["five", PG_MODE], indirect=True)
def test_the_seed_script_takes_over_the_sources_of_an_older_version(dep, monkeypatch):
    """앞 판은 원문을 팩 없이 저장했다."""
    for text, source_id, meta in seed_ontology.INGEST_TEXTS:
        dep.hybrid.ingest(text=text, source_id=source_id, metadata=dict(meta))
        dep.docs.upsert_source(source_id, text, meta)
    assert "pack_id" not in dep.docs.get_source(source_id)["metadata"]
    _assert_seeded(dep, *dep.seed(monkeypatch))


@pytest.mark.parametrize("dep", ["single"], indirect=True)
def test_a_source_without_a_pack_stays_in_the_single_file(dep, monkeypatch):
    """단일 파일은 소유 팩이 없는 행을 넘겨받지 않는다. 실패로 알리고 그 행은 그대로 둔다."""
    _text, source_id, _meta = seed_ontology.INGEST_TEXTS[0]
    row = (source_id, "older text", '{"space": "evidence"}')
    dep.rows("INSERT INTO doc_sources(source_id, text, metadata, ingested_at) "
             f"VALUES ('{row[0]}', '{row[1]}', '{row[2]}', '')")
    code, out = dep.seed(monkeypatch)
    assert code == 3 and f"FAIL {source_id}" in out, out
    assert dep.rows(f"SELECT source_id, text, metadata FROM doc_sources WHERE source_id = '{source_id}'") == [row]
    assert dep.graph.get_nodes_by_id(source_id) == [] and dep.vec.get_by_id(source_id) is None


@pytest.mark.parametrize(("name", "line"), [
    ("documents", "Ingested: 0/"), ("nodes", "Nodes: 0 ok"), ("vectors", "Ingested: 0/"),
    ("edges", "FAIL user-alice-[owns]->doc-spec"),
])
def test_a_failed_store_changes_the_exit_code(dep, monkeypatch, name, line):
    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("injected")

    target, method = {"documents": (dep.docs, "upsert_source"), "nodes": (dep.docs, "upsert_node_doc"),
                      "vectors": (dep.embedder, "before"),
                      "edges": (dep.graph, "upsert_edge")}[name]
    monkeypatch.setattr(target, method, fail)
    code, out = dep.seed(monkeypatch)
    assert code == 3 and line in out and "Seed incomplete" in out and "Seed complete!" not in out, out


@pytest.mark.parametrize("dep", ["single"], indirect=True)
def test_a_pack_that_takes_no_writes_is_named_as_the_reason(dep, monkeypatch):
    dep.rows("INSERT INTO pack_delete_operations(operation_id, pack_id, incarnation, state) "
             f"SELECT 'op', pack_id, incarnation, 'pending' FROM packs WHERE pack_id = '{PACK}'")
    code, out = dep.seed(monkeypatch)
    assert code == 3 and "Nodes: 0 ok" in out and "Ingested: 0/" in out, out
    assert out.count("refused: pack_changed") >= len(seed_ontology.NODES) + len(seed_ontology.INGEST_TEXTS), out


@pytest.mark.parametrize("dep", ["five", PG_MODE], indirect=True)
def test_the_rebuild_worker_stops_before_the_stores_close(dep, monkeypatch):
    """DB 노드 색인이 없으면 쓰기가 재구축 스레드를 띄운다. 닫은 저장소를 읽지 않게 먼저 멈춘다."""
    monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", "0")
    monkeypatch.setenv("OPENCRAB_BM25_DEBOUNCE", "0")
    seen: list[tuple[bool, list[str]]] = []
    real = HybridQuery.stop_bm25_worker

    def stop(self: HybridQuery, timeout: float | None = None) -> bool:
        seen.append((real(self, timeout), list(dep.closed)))
        return seen[-1][0]

    monkeypatch.setattr(HybridQuery, "stop_bm25_worker", stop)
    assert dep.seed(monkeypatch)[0] == 0
    assert seen == [(True, [])] and sorted(dep.closed) == ["doc", "graph", "sql", "vector"]


@pytest.mark.parametrize("dep", ["five"], indirect=True)
def test_the_stores_stay_open_under_a_worker_that_does_not_stop(dep, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(HybridQuery, "stop_bm25_worker", lambda self, timeout=None: False)
        assert dep.seed(monkeypatch)[0] == 0
    assert dep.closed == []


@pytest.mark.parametrize("dep", ["five"], indirect=True)
def test_an_unavailable_store_changes_the_exit_code(dep, monkeypatch):
    monkeypatch.setattr(dep.vec, "_available", False)
    code, out = dep.seed(monkeypatch)
    assert code == 3 and "Ingested: 0/" in out and "vector: unavailable" in out, out


@pytest.mark.parametrize("dep", ["five"], indirect=True)
def test_a_registry_that_did_not_open_changes_the_exit_code(dep, monkeypatch):
    """SQL 저장소만 열리지 않아도 팩의 소유를 확인하지 못하므로 어느 쓰기도 성공으로 세지 않는다."""
    monkeypatch.setattr(dep.sql, "_available", False)
    code, out = dep.seed(monkeypatch)
    assert code == 3 and "Seed incomplete" in out and "Seed complete!" not in out, out
    assert "Nodes: 0 ok" in out and "Edges: 0 ok" in out and "Ingested: 0/" in out, out
    assert dep.graph.count_nodes() == 0


def test_no_store_at_all_ends_the_script_with_one(tmp_path, monkeypatch):
    from opencrab.config import get_settings
    from opencrab.stores import factory

    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    for name in ("graph", "vector", "doc", "sql"):
        monkeypatch.setattr(factory, f"make_{name}_store", lambda cfg: SimpleNamespace(available=False, close=int))
    monkeypatch.setattr("opencrab.auth.require_local_principal", lambda: None)
    monkeypatch.setattr("sys.argv", ["seed_ontology.py"])
    with pytest.raises(SystemExit) as ended:
        runpy.run_path(str(seed_ontology.__file__), run_name="__main__")
    assert ended.value.code == 1
