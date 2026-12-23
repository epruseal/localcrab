"""팩 삭제가 표를 읽는 횟수와 이미 만든 백업 세트로 지우기(#1133) 시험. 합성 자료만 쓴다."""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import sqlite3
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from opencrab.pack import delete_plan, delete_rows, ownership
from opencrab.stores import single_restore
from opencrab.versions import admin
from tests._document_indexes import drop_document_indexes
from tests.test_factory_single_file import (
    _fresh_single_registry as single_registry,  # noqa: F401  (autouse 고정물)
)
from tests.test_pack_audit import SECRET, VEC, A, B, World, _build
from tests.test_pack_delete_command import (
    NODE,
    _apply,
    _cli,
    _doc_owner,
    _dump,
    _edge_of_other,
    _plan,
    _stores,
)
from tests.test_single_restore import _rewrite_manifest_hashes

_SCAN = re.compile(r"SCAN (?:main\.)?(graph_nodes|graph_edges|doc_nodes|doc_sources|ontology_nodes|ontology_edges)\b")


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = _build("single", tmp_path, monkeypatch)
    w.fill_old_registry()  # 삭제는 #635 앞의 판이 쓴 행도 함께 지운다.
    w.backups = tmp_path / "backups"
    w.backups.mkdir()
    yield w
    w.close()


def _scans(statements: list[str], conn: Any) -> Counter[str]:
    """실행한 문장 가운데 내용의 표와 등록부의 표를 통째로 읽은 횟수."""
    found: Counter[str] = Counter()
    kinds = ("SELECT", "WITH", "DELETE", "UPDATE", "INSERT")
    for sql, times in Counter(s for s in statements if s.startswith(kinds)).items():
        for row in conn.execute("EXPLAIN QUERY PLAN " + sql):
            if match := _SCAN.match(row[3]):
                found[match[1]] += times
    return found


def _old_statistics(world: World) -> None:
    """엣지가 모두 한 노드로 들어가던 때의 묵은 통계. SQLite는 이런 통계가 있으면 표를 통째로 읽으려 한다."""
    for table in ("graph_nodes", "graph_edges", "doc_nodes", "doc_sources", "ontology_nodes", "ontology_edges"):
        world.run("graph", f"ANALYZE main.{table}")
    for index, stat in (("sqlite_autoindex_graph_edges_1", "2000 1 1 1"), ("idx_edges_from", "2000 1"),
                        ("idx_edges_to", "2000 2000"), ("idx_edges_in", "2000 2000 2000 1")):
        world.run("graph", "UPDATE sqlite_stat1 SET stat = ? WHERE idx = ?", (stat, index))
    [(plan,)] = [row[3:] for row in world.run("graph", "EXPLAIN QUERY PLAN SELECT * FROM graph_edges WHERE to_id = 'x'")]
    assert plan.startswith("SCAN graph_edges"), plan


@pytest.mark.parametrize(("unregistered", "statistics"), [(False, False), (True, False), (False, True)])
def test_each_table_is_read_whole_once_in_the_plan_and_twice_in_the_transaction(
        world, monkeypatch, unregistered, statistics):
    """선택 색인이 없고 깨진 행이 있는 저장소에서도 계획은 표마다 한 번, 삭제 트랜잭션은 앞뒤로 한 번씩만 전체를 읽는다.

    등록부의 표는 한 번도 통째로 읽지 않는다.
    """
    drop_document_indexes(world.path("docs"))
    world.run("graph", "DROP INDEX IF EXISTS idx_edges_pack")
    _doc(world, "bad", "{")
    if unregistered:
        world.run("sql", "DELETE FROM packs WHERE pack_id = ?", (A,))
    if statistics:
        _old_statistics(world)
    seen: list[str] = []
    real = admin.connect_read

    def traced(*args: Any, **kwargs: Any) -> Any:
        conn = real(*args, **kwargs)
        conn.set_trace_callback(seen.append)
        return conn

    with monkeypatch.context() as patched:
        patched.setattr(admin, "connect_read", traced)
        plan = _plan(world, unregistered=unregistered)
    tables = ("graph_nodes", "graph_edges", "doc_nodes", "doc_sources")
    with contextlib.closing(real(world.path("graph"), immutable=False)) as conn:
        assert _scans(seen, conn) == dict.fromkeys(tables, 1)

    seen.clear()
    world.open()
    conn = world.stores[3].shared_file.connection()
    backup = delete_plan.repair._backup(world.settings, str(world.backups))
    monkeypatch.setattr(delete_plan.repair, "_backup", lambda *_args: backup)
    conn.set_trace_callback(seen.append)
    try:
        assert delete_plan.apply(world.settings, _stores(world), plan, plan_sha256=plan.sha256,
                                 backup_to=str(world.backups))["ok"]
        conn.set_trace_callback(None)
        found = _scans(seen, conn)
    finally:
        world.close()
    assert found == dict.fromkeys(tables, 2)


# ---------------------------------------------------------------------------
# 거른 답과 거르지 않은 답
# ---------------------------------------------------------------------------


def _doc(world: World, node_id: str, raw: Any, *, space: str = "concept") -> None:
    world.run("docs", "INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
                      "SELECT ?, ?, 'Entity', ?, updated_at FROM doc_nodes LIMIT 1", (space, node_id, raw))


def _escaped(world: World) -> None:
    """그래프, 엣지, 문서와 원문의 태그를 이스케이프로 적는다. 뜻은 같다."""
    for table, column in (("graph_nodes", "properties"), ("graph_edges", "properties"), ("doc_nodes", "properties"),
                          ("doc_sources", "metadata")):
        world.run("graph", f"UPDATE {table} SET {column} = json_set({column}, '$.pack_id', json(?)) "
                           f"WHERE json_extract({column}, '$.pack_id') = ?", ('"\\u0061lph\\u0061"', A))
        [(count,)] = world.run("graph", f"SELECT count(*) FROM {table} WHERE instr({column}, ?)", ('"\\u0061lph\\u0061"',))
        assert count, table


def _blob(world: World) -> None:
    world.run("docs", "UPDATE doc_nodes SET properties = CAST(properties AS BLOB) WHERE node_id = ?", (NODE,))


def _source_array(world: World) -> str:
    """팩 태그 없이 ``source``가 배열인 원문. 읽기는 그 배열의 글을 팩 이름으로 읽는다."""
    _doc(world, "stray", '{"pack_id": "[1,2]"}')
    world.run("docs", "UPDATE doc_sources SET metadata = ? WHERE source_id = ?", ('{"source": [1, 2]}', f"{B}-src"))
    return "[1,2]"


def _unregistered(pack: str, raw: Any):
    """등록 행이 없는 id의 문서 하나."""
    def inject(world: World) -> str:
        _doc(world, "stray", raw)
        return pack
    return inject


STORES = {
    "plain": lambda w: None,
    "escaped_tags": _escaped,
    "edge_of_other": _edge_of_other,
    "blob_document": _blob,
    "malformed_document": lambda w: _doc(w, "bad", '{"pack_id": "alpha", '),
    "duplicate_key": lambda w: _doc(w, "twice", '{"pack_id": "alpha", "pack_id": "beta"}'),
    "duplicate_key_escaped": lambda w: _doc(w, "twice", '{"pack_id": "beta", "pack_id": "\\u0061lpha"}'),
    "json5_tag": lambda w: _doc(w, "json5", '{"pack_id": "\\x61lpha"}'),
    "json5_of_other": lambda w: _doc(w, "json5", "{pack_id: 'beta'}"),
    "nul_in_the_key": lambda w: _doc(w, "nul", '{"pack_id\\u0000x": "alpha"}'),
    "nul_in_the_key_number": _unregistered("5", '{"pack_id\\u0000x": 5}'),
    "source_array": _source_array,
    "blob_space_of_other": lambda w: w.run("sql", "UPDATE ontology_edges SET from_space = CAST(from_space AS BLOB) "
                                                  "WHERE from_id = ?", (f"{B}-e0",)),
    "document_of_other": _doc_owner(NODE, B),
    "id_in_the_text_of_other": lambda w: _doc(w, "mention", json.dumps({"pack_id": B, "note": "alpha \u00b7 x"})),
    "source_only": lambda w: w.run("docs", "UPDATE doc_sources SET metadata = json_set(json_remove(metadata, "
                                           "'$.pack_id'), '$.source', ?) WHERE source_id = ?", (A, f"{A}-src")),
    "korean_id": _unregistered("법령 모음", json.dumps({"pack_id": "법령 모음"})),
    "korean_id_as_text": _unregistered("법령 모음", '{"pack_id": "법령 모음"}'),
    "number_text": _unregistered("5", '{"pack_id": "5"}'),
    "number": _unregistered("5", '{"pack_id": 5}'),
    "fraction": _unregistered("1.50", '{"pack_id": 1.5}'),
    "true": _unregistered("True", '{"pack_id": true}'),
    "infinity": _unregistered("Inf", '{"pack_id": 1e999}'),
    "array": _unregistered("[1,2]", '{"pack_id": [1, 2]}'),
    "slash": _unregistered("a/b", '{"pack_id": "a\\/b"}'),
    "quote": _unregistered('a"b', '{"pack_id": "a\\"b"}'),
    "newline": _unregistered("a\nb", '{"pack_id": "a\\nb"}'),
}


def _answer(world: World, pack: str) -> tuple[Any, Any]:
    """계획의 답과 적용 뒤의 저장소. 시각과 실행마다 다른 값은 뺀다."""
    unregistered = pack != A
    plan = _plan(world, pack, unregistered=unregistered, accept_untagged=True)
    if plan.survey.blocked:
        return plan.public(), None
    before = _dump(world)
    try:
        assert _apply(world, plan)["ok"]
    except admin.AdminError as exc:
        assert _dump(world) == before
        return plan.public(), exc.error
    after = {name: rows for name, rows in _dump(world).items() if name not in ("packs", "pack_delete_operations")}
    return plan.public(), after


@pytest.mark.parametrize("name", STORES)
def test_the_filter_does_not_change_the_answer(world, monkeypatch, name):
    """행을 고르지 않고 표 전체를 본 답과 계획, 지문, 막는 상태와 지운 뒤의 행이 모두 같다."""
    drop_document_indexes(world.path("docs"))  # 색인이 있으면 JSON이 아닌 행을 넣지 못한다.
    pack = STORES[name](world) or A
    saved = world.root.with_name("saved")
    shutil.copytree(world.root, saved)
    with monkeypatch.context() as patched:
        patched.setattr(delete_rows, "find", lambda *_args: delete_rows.ALL_ROWS)
        expected = _answer(world, pack)
    shutil.rmtree(world.root)
    shutil.copytree(saved, world.root)
    assert _answer(world, pack) == expected
    if name in ("korean_id", "korean_id_as_text", "number_text", "slash", "quote", "newline", "escaped_tags"):
        assert expected[1] is not None, expected[0]
        assert not [row for row in expected[1]["doc_nodes"] if row[1] == "stray"]
    if name == "source_array":
        assert expected[1] == "rows_remain"
    if name == "blob_space_of_other":
        assert isinstance(expected[1], dict), expected
    if name in ("number", "fraction", "true", "infinity", "array", "nul_in_the_key", "nul_in_the_key_number"):
        assert expected[1] is None, "글자가 아닌 태그는 막는다"
    if name in ("duplicate_key", "duplicate_key_escaped", "json5_tag"):
        assert [entry["reason"] for entry in expected[0]["blocked"]] == ["refused"]


def test_the_chosen_rows_hold_the_pack_and_leave_the_others_out(world):
    """그 팩의 행을 모두 담고, 다른 팩의 행은 빼고, 판단하지 못하는 행은 담는다."""
    drop_document_indexes(world.path("docs"))
    for node_id, raw in (("number", '{"pack_id": 5}'), ("json5", "{pack_id: 'beta'}"), ("bad", "{")):
        _doc(world, node_id, raw)
    with contextlib.closing(admin.connect_read(world.path("graph"), immutable=False)) as conn:
        found = {name: set(json.loads(ids)) for name, ids in delete_rows.find(conn, A).params.items()}
        for table, column in (("graph_nodes", "properties"), ("graph_edges", "properties"), ("doc_nodes", "properties"),
                              ("doc_sources", "metadata")):
            own = {row[0] for row in conn.execute(
                f"SELECT rowid FROM {table} WHERE json_valid({column}) AND json_extract({column}, '$.pack_id') = ?", (A,))}
            unknown = {row[0] for row in conn.execute(
                "SELECT rowid FROM doc_nodes WHERE node_id IN ('number', 'json5', 'bad')")} if table == "doc_nodes" else set()
            assert own and found[f"rows_{table}"] == own | unknown, table


@pytest.mark.parametrize(("raw", "error"), [('{"pack_id": 5}', "rows_remain"), ('{"pack_id": "5"}', "delete_failed"),
                                            ('{"pack_id": "x", "pack_id": "5"}', "delete_failed")])
def test_a_row_that_appears_during_the_deletion_rolls_it_back(world, monkeypatch, raw, error):
    """지운 뒤에 다시 고른 행에 이 팩의 것이 있으면 전부 되돌린다. 숫자 태그와 겹친 키도 본다."""
    drop_document_indexes(world.path("docs"))
    _doc(world, "stray", '{"pack_id": "5"}')
    before, plan = _dump(world), _plan(world, "5", unregistered=True)
    real = delete_plan._Review.before

    def insert(self: Any, conn: Any, scope: Any, rows: Any) -> None:
        real(self, conn, scope, rows)
        conn.execute("INSERT INTO doc_nodes(space, node_id, node_type, properties, updated_at) "
                     "SELECT space, 'late', node_type, ?, updated_at FROM doc_nodes LIMIT 1", (raw,))

    monkeypatch.setattr(delete_plan._Review, "before", insert)
    with pytest.raises(admin.AdminError, match=error):
        _apply(world, plan)
    assert _dump(world) == before


# ---------------------------------------------------------------------------
# 이미 만든 세트
# ---------------------------------------------------------------------------


def _reuse(world: World, plan: delete_plan.Plan, set_dir: Any) -> dict[str, Any]:
    world.open()
    try:
        return delete_plan.apply(world.settings, _stores(world), plan, plan_sha256=plan.sha256, use_backup=str(set_dir))
    finally:
        world.close()


def _make_set(world: World) -> str:
    return delete_plan.repair._backup(world.settings, str(world.backups))


def test_one_set_serves_two_deletions_and_restores_both(world):
    """한 세트로 두 팩을 이어서 지운다. 먼저 지운 팩의 삭제가 남의 엣지를 지웠어도 받는다. 되돌리면 둘 다 돌아온다."""
    _edge_of_other(world)
    world.run("sql", "UPDATE packs SET updated_at = '2026-01-01 00:00:00'")
    before, set_dir = _dump(world), _make_set(world)
    for pack in (A, B):
        changed = world.run("sql", "SELECT updated_at <> '2026-01-01 00:00:00' FROM packs WHERE pack_id = ?", (pack,))
        assert changed == [(pack == B,)], "앞 팩의 삭제가 뒤 팩의 변경 시각을 바꾼다"
        out = _reuse(world, _plan(world, pack), set_dir)
        assert out["ok"] is True and out["backup"] == set_dir
        with open(f"{set_dir}/MANIFEST.json", encoding="utf-8") as manifest:
            assert out["backup_created_at"] == json.load(manifest)["created_at"]
    assert len(list(world.backups.iterdir())) == 1
    assert not any(row[0] in (A, B) for row in _dump(world)["packs"])
    lines: list[str] = []
    assert single_restore.restore_single(set_dir, world.settings, on_event=lines.append, apply=True) == 0, lines
    assert _dump(world) == before


def _other_store(world: World, set_dir: str, *_args: Any) -> str:
    """내용은 같고 저장소의 고유 id만 다른 온전한 세트."""
    with contextlib.closing(sqlite3.connect(f"{set_dir}/single.db")) as conn:
        conn.execute("UPDATE single_file_metadata SET db_uuid = ?", (str(uuid.uuid4()),))
        conn.commit()
    _rewrite_manifest_hashes(Path(set_dir))
    return set_dir


def _damaged(world: World, set_dir: str, *_args: Any) -> str:
    with open(f"{set_dir}/single.db", "ab") as fh:
        fh.write(b"x")
    return set_dir


def _changed_row(sql: str, *params: Any):
    def change(world: World, set_dir: str, *_args: Any) -> str:
        world.run("graph", sql, params)
        return set_dir
    return change


def _without_clock(world: World, _set_dir: str, *_args: Any) -> str:
    """판본의 시계 행이 없는 세트. 되돌리기가 판본의 epoch를 바꾸지 못해 끝나지 않는다."""
    assert admin.install_apply(world.settings)["result"] == "installed"
    set_dir = _make_set(world)
    with contextlib.closing(sqlite3.connect(f"{set_dir}/single.db")) as conn:
        [(name, ddl)] = conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
                                     "AND tbl_name = 'record_clock' AND sql LIKE '%BEFORE DELETE%'").fetchall()
        conn.execute(f"DROP TRIGGER {name}")
        assert conn.execute("DELETE FROM record_clock").rowcount == 1
        conn.execute(ddl)
        conn.commit()
    _rewrite_manifest_hashes(Path(set_dir))
    return set_dir


def _symlink(world: World, set_dir: str, *_args: Any) -> str:
    link = world.backups / "link"
    link.symlink_to(set_dir, target_is_directory=True)
    return str(link)


def _set_vanishes(world: World, set_dir: str, _tmp_path: Any, monkeypatch: Any) -> str:
    """검증을 마친 뒤, 지우기 앞에서 세트가 없어진다."""
    real = delete_plan._reused_set

    def check(*args: Any) -> Any:
        out = real(*args)
        shutil.rmtree(set_dir)
        return out

    monkeypatch.setattr(delete_plan, "_reused_set", check)
    return set_dir


def _new_node(world: World, set_dir: str, *_args: Any) -> str:
    world.open()
    world.call("ontology_add_node", space="concept", node_type="Entity", node_id=f"{A}-late",
               properties={"name": "late", "entity_type": "other"}, pack_id=A)
    world.close()
    return set_dir


REFUSED = {
    "missing": lambda w, s, *_: f"{s}-none",
    "other_store": _other_store,
    "damaged": _damaged,
    "without_clock": _without_clock,
    "symlink": _symlink,
    "not_a_set": lambda w, s, *_: str(w.backups),
    "node_changed": _changed_row("UPDATE graph_nodes SET properties = json_set(properties, '$.note', 'new') "
                                 "WHERE node_id = ?", NODE),
    "document_changed": _changed_row("UPDATE doc_nodes SET properties = json_set(properties, '$.note', 'new') "
                                     "WHERE node_id = ?", NODE),
    "vector_changed": _changed_row(f"UPDATE {VEC} SET document = 'new' WHERE node_id = ?", NODE),
    "node_added": _new_node,
    "title_changed": _changed_row("UPDATE packs SET title = 'new' WHERE pack_id = ?", A),
    "registry_changed": _changed_row("UPDATE ontology_nodes SET created_at = 'new' WHERE node_id = ?", NODE),
    "integrity_changed": _changed_row("DELETE FROM doc_source_integrity WHERE source_id = ?", f"{A}-src"),
    "set_vanishes": _set_vanishes,
}


@pytest.mark.parametrize("name", REFUSED)
def test_a_set_that_cannot_restore_the_rows_is_refused(world, tmp_path, monkeypatch, name):
    """없는 세트, 바뀐 세트, 다른 저장소의 세트와 지울 행이 지금과 다른 세트로는 지우지 않는다."""
    set_dir = REFUSED[name](world, _make_set(world), tmp_path, monkeypatch)
    before, plan = _dump(world), _plan(world)
    with pytest.raises(admin.AdminError) as raised:
        _reuse(world, plan, set_dir)
    out = raised.value.payload()
    assert out.pop("error") == "backup_refused" and out.pop("backup", set_dir) == set_dir
    payload = json.dumps(out)
    assert str(world.root.parent) not in payload and SECRET not in payload
    assert _dump(world) == before


def test_a_creation_time_that_is_not_a_time_is_not_shown(world):
    set_dir = _make_set(world)
    path = Path(set_dir) / "MANIFEST.json"
    path.write_text(json.dumps(json.loads(path.read_text(encoding="utf-8")) | {"created_at": SECRET}), encoding="utf-8")
    out = _reuse(world, _plan(world), set_dir)
    assert out["ok"] is True and out["backup_created_at"] is None


def test_an_empty_pack_made_after_the_set_is_refused(world):
    """내용이 없는 팩도 등록 행은 되돌릴 수 있어야 한다."""
    set_dir = _make_set(world)
    world.open()
    ownership.create_pack(world.ctx["sql"], world.user_id, "late")
    world.close()
    plan = _plan(world, "late")
    with pytest.raises(admin.AdminError, match="backup_refused"):
        _reuse(world, plan, set_dir)
    world.open()
    try:
        assert ownership.get_pack(world.ctx["sql"], "late") is not None
    finally:
        world.close()


def test_the_command_takes_one_kind_of_backup(world):
    set_dir = _make_set(world)
    plan = _plan(world)
    sha = plan.sha256
    for given in ({}, {"backup_to": "a", "use_backup": "b"}):
        with pytest.raises(ValueError, match="give one of"):
            delete_plan.apply(world.settings, None, plan, plan_sha256=sha, **given)
    apply = (A, "--apply", "--plan-sha256", sha)
    for args in ((A, "--use-backup", set_dir), (*apply, "--use-backup", set_dir, "--backup-to", str(world.backups)),
                 (A, "--apply", "--use-backup", set_dir), apply):
        assert _cli(world, *args).exit_code == 2, args
    refused = _cli(world, *apply, "--use-backup", str(world.backups / "none"))
    assert refused.exit_code == 1 and json.loads(refused.stdout)["error"] == "backup_refused"
    done = _cli(world, *apply, "--use-backup", set_dir)
    out = json.loads(done.stdout)
    assert done.exit_code == 0 and out["ok"] is True and out["backup"] == set_dir and out["backup_created_at"]
    assert len(list(world.backups.iterdir())) == 1
