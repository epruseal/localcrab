"""노드 id를 보존하는 단일 파일 팩 이동을 검증한다."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack.move import MoveConflictError, MoveNodes
from opencrab.pack.ownership import create_pack
from opencrab.stores import _node_bm25_sqlite as bm25
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.stores.sql_store import SQLStore
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from scripts.probe_single_db_crash import _supported_single_fixture


@pytest.fixture
def env(tmp_path, monkeypatch, request):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("LOCAL_DATA_DIR", str(root))
    binary = getattr(request, "param", False)
    dim = 32 if binary else 4
    path = _supported_single_fixture(root, dim=dim)
    if binary:
        import sqlite_vec

        conn = sqlite3.connect(path)
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.execute("DROP TABLE vectors_kure")
        conn.execute("CREATE VIRTUAL TABLE vectors_kure USING vec0(node_id TEXT PRIMARY KEY, pack_id TEXT PARTITION KEY, "
                     "embedding float[32] distance_metric=cosine, embedding_bit bit[32], +document TEXT, +metadata TEXT)")
        conn.commit()
        conn.close()
    shared = SharedSqliteFile(str(path))
    graph = LocalGraphStore(str(path), shared=shared)
    docs = LocalSQLDocStore(str(path), shared=shared)
    vec = SqliteVecStore(str(path), dim=dim, shared=shared, ann="binary" if binary else "",
                         embedding_function=lambda texts: [([1.0, 0.0, 0.5, 0.0] * (dim // 4)) for _ in texts])
    sql = SQLStore(f"sqlite:///{path}", shared=shared)
    user = create_user(sql, "owner", is_local=True)
    for pack in ("alpha", "destination-long", "other"):
        create_pack(sql, user, pack)
    principal = Principal(user_id=user, is_local=True, disabled=False)
    builder = OntologyBuilder(graph, docs, sql, vec=vec)
    with principal_scope(principal):
        for node in ("a", "z"):
            builder.add_node("resource", "Document", node, {"title": f"searchable {node}"}, pack_id="alpha")
    conn = shared.connection()
    with shared.unit_of_work():
        while not bm25.is_ready(conn):
            bm25.backfill_step(conn, docs._row_to_node, 100)
        bm25.drain(conn, docs._row_to_node, 100)
    backups = []

    def backup(*args, **kwargs):
        backups.append(args)
        return SimpleNamespace(counts=lambda: {}, set_dir=tmp_path / "backup")

    monkeypatch.setattr("opencrab.pack.move.backup_single_root", backup)
    mover = MoveNodes(shared, graph, docs, vec, principal)
    value = SimpleNamespace(root=root, conn=conn, shared=shared, graph=graph, docs=docs, vec=vec,
                            sql=sql, principal=principal, mover=mover, backups=backups,
                            manifest=tmp_path / "move.json", backup=tmp_path / "backup")
    try:
        yield value
    finally:
        for store in (vec, docs, graph, sql):
            store.close()


def _plan(env, **kwargs):
    return env.mover.plan("alpha", "destination-long", node_ids=["a", "z"], batch_rows=1, **kwargs)


def _apply(env, plan, **kwargs):
    return env.mover.apply(plan, manifest=env.manifest, backup_to=env.backup, **kwargs)


@pytest.mark.parametrize("env", [False, True], indirect=True)
def test_move_round_trip_preserves_bytes_and_normal_self_reference(env):
    vector_columns = "node_id,embedding,embedding_bit" if env.vec._has_bit_column else "node_id,embedding"
    before = [tuple(row) for row in env.conn.execute(f"SELECT {vector_columns} FROM vectors_kure ORDER BY node_id")]
    plan = _plan(env)
    result = _apply(env, plan)
    assert result["verified"]
    assert env.backups
    for table, column in (("graph_nodes", "properties"), ("doc_nodes", "properties"), ("vectors_kure", "metadata")):
        rows = env.conn.execute(f"SELECT {column} FROM {table} WHERE node_id IN ('a','z')").fetchall()
        assert rows and all(json.loads(row[0])["pack_id"] == "destination-long" for row in rows)
    assert [tuple(row) for row in env.conn.execute(f"SELECT {vector_columns} FROM vectors_kure ORDER BY node_id")] == before
    assert env.mover.resume(env.manifest, manifest_sha256=hashlib.sha256(env.manifest.read_bytes()).hexdigest(), backup_to=env.backup, reverse=True)["verified"]
    for row in env.conn.execute("SELECT properties FROM doc_nodes WHERE node_id IN ('a','z')"):
        assert json.loads(row[0])["pack_id"] == "alpha"


def test_a_move_changes_the_tags_and_keeps_the_references(env):
    """값이 팩 이름이어도 ``source_id``는 행을 가리킬 수 있으므로 그대로 둔다(#1092)."""
    names = {"source": "alpha", "source_doc": "alpha", "source_id": "alpha", "source_key": "alpha"}
    with principal_scope(env.principal):
        OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec).add_node(
            "resource", "Document", "m", {"title": "searchable m", **names}, pack_id="alpha")
    with env.shared.unit_of_work():
        env.conn.execute("INSERT INTO doc_sources(source_id,text,metadata,ingested_at) VALUES (?,?,?,?)",
                         ("m", "본문", json.dumps({"pack_id": "alpha", **names}), "2026-01-01"))
        bm25.drain(env.conn, env.docs._row_to_node, 100)
    assert _apply(env, env.mover.plan("alpha", "destination-long", node_ids=["m"]))["verified"]
    row = env.docs.get_source_scoped_exact("m", ["destination-long"])
    node = env.graph.get_node_by_id_scoped("m", ["destination-long"])
    assert row["text"] == "본문"
    for moved in (row["metadata"], node):
        assert {name: moved[name] for name in names} == {
            "source": "destination-long", "source_doc": "destination-long", "source_id": "alpha", "source_key": "alpha"}


def test_a_row_named_as_the_pack_refuses_the_move(env):
    with env.shared.unit_of_work():
        env.conn.execute("INSERT INTO doc_sources(source_id,text,metadata,ingested_at) VALUES (?,?,?,?)",
                         ("alpha", "본문", json.dumps({"pack_id": "alpha", "source_id": "alpha"}), "2026-01-01"))
    with pytest.raises(MoveConflictError, match="content_name_collision"):
        _plan(env)


def test_dry_plan_does_not_write_or_backup(env):
    before = env.conn.total_changes
    plan = _plan(env)
    assert plan["ids"] == ["a", "z"]
    assert env.conn.total_changes == before
    assert not env.backups and not env.manifest.exists()


def test_final_snapshot_rejects_global_name_collision(env):
    plan = _plan(env)

    def after_batch(index):
        if index == len(plan["batches"]) - 1:
            with env.shared.unit_of_work() as conn:
                conn.execute("INSERT INTO graph_nodes(node_id,node_type,space_id,properties) VALUES (?,?,?,?)",
                             ("destination-long", "Document", "resource", '{"pack_id":"other"}'))

    with pytest.raises(MoveConflictError, match="content_name_collision"):
        _apply(env, plan, after_batch=after_batch)


def test_resume_keeps_original_batch_boundaries(env):
    plan = _plan(env)

    def interrupt(index):
        if index == 0:
            raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        _apply(env, plan, after_batch=interrupt)
    result = env.mover.resume(env.manifest, manifest_sha256=hashlib.sha256(env.manifest.read_bytes()).hexdigest(), backup_to=env.backup)
    assert result["verified"] and result["done"] > 0 and result["remaining"] == 0 and result["moved"] > 0


def test_final_snapshot_detects_new_document_for_done_id(env):
    plan = _plan(env)

    def insert_after_first(index):
        if index == 0:
            with env.shared.unit_of_work() as conn:
                conn.execute("INSERT INTO doc_nodes(space,node_id,node_type,properties,updated_at) VALUES (?,?,?,?,?)",
                             ("new-space", "a", "Document", '{"pack_id":"alpha"}', "same-time"))

    with pytest.raises(MoveConflictError):
        _apply(env, plan, after_batch=insert_after_first)


@pytest.mark.parametrize("kind", ["mixed", "display", "mapping_missing", "pending", "missing_pack",
                                 "duplicate", "alias", "bad_json", "owner", "graph_display", "external_display",
                                 "mapping_time", "index_backfill", "name_collision"])
def test_plan_refuses_anomalies(env, kind):
    with env.shared.unit_of_work() as conn:
        if kind == "mixed":
            conn.execute("UPDATE graph_nodes SET properties=? WHERE node_id='a'", ('{"pack_id":"other"}',))
        elif kind == "display":
            conn.execute("UPDATE vectors_kure SET metadata=? WHERE node_id='a'", ('{"pack_id":"alpha","node_id":"different"}',))
        elif kind == "mapping_missing":
            conn.execute(f"DELETE FROM {bm25.DOCS} WHERE node_id='a'")
        elif kind == "pending":
            conn.execute(f"INSERT OR IGNORE INTO {bm25.PENDING}(space,node_id) VALUES ('resource','a')")
        elif kind == "duplicate":
            conn.execute("UPDATE vectors_kure SET metadata=? WHERE node_id='a'", ('{"pack_id":"alpha","pack_id":"alpha"}',))
        elif kind == "alias":
            conn.execute("UPDATE vectors_kure SET metadata=? WHERE node_id='a'", ('{"pack_id":"alpha","pack":"alpha"}',))
        elif kind == "bad_json":
            conn.execute("UPDATE vectors_kure SET metadata='[]' WHERE node_id='a'")
        elif kind == "owner":
            conn.execute("UPDATE vectors_kure SET metadata=? WHERE node_id='a'", ('{"pack_id":"alpha","owner_id":"foreign"}',))
        elif kind == "graph_display":
            conn.execute("UPDATE graph_nodes SET properties=? WHERE node_id='a'", ('{"pack_id":"alpha","id":"different"}',))
        elif kind == "external_display":
            conn.execute("INSERT INTO graph_nodes(node_id,node_type,space_id,properties) VALUES (?,?,?,?)",
                         ("external", "Document", "resource", '{"pack_id":"other","id":"a"}'))
        elif kind == "mapping_time":
            conn.execute(f"UPDATE {bm25.DOCS} SET updated_at='different' WHERE node_id='a'")
        elif kind == "index_backfill":
            conn.execute(f"UPDATE {bm25.META} SET value='backfill' WHERE key='state'")
        elif kind == "name_collision":
            conn.execute("INSERT INTO graph_nodes(node_id,node_type,space_id,properties) VALUES (?,?,?,?)",
                         ("destination-long", "Document", "resource", '{"pack_id":"other"}'))
        else:
            conn.execute("UPDATE vectors_kure SET metadata='{}' WHERE node_id='a'")
    with pytest.raises(MoveConflictError):
        _plan(env)


def test_crossing_edges_refuse_and_neighbors_expand(env):
    with env.shared.unit_of_work() as conn:
        conn.execute("INSERT INTO graph_edges(from_type,from_id,relation,to_type,to_id,properties) VALUES (?,?,?,?,?,?)",
                     ("Document", "a", "cites", "Document", "z", '{"pack_id":"alpha"}'))
    with pytest.raises(MoveConflictError, match="crossing_edge"):
        env.mover.plan("alpha", "destination-long", node_ids=["a"])
    plan = env.mover.plan("alpha", "destination-long", node_ids=["a"], with_neighbors=True, batch_rows=1)
    assert plan["ids"] == ["a", "z"] and plan["expanded"] == 1
    assert _apply(env, plan)["verified"]


def test_source_reference_and_metadata_raw_bytes_restore(env):
    raw = '{ "pack_id" : "alpha", "source":"destination-long", "node_id":"a", "extra":null }'
    with env.shared.unit_of_work() as conn:
        conn.execute("INSERT INTO doc_sources(source_id,text,metadata,ingested_at) VALUES (?,?,?,?)",
                     ("a", "body", raw, "unchanged"))
    plan = _plan(env)
    assert _apply(env, plan)["verified"]
    moved = env.conn.execute("SELECT metadata FROM doc_sources WHERE source_id='a'").fetchone()[0]
    assert moved == raw.replace('"alpha"', '"destination-long"')
    env.mover.resume(env.manifest, manifest_sha256=hashlib.sha256(env.manifest.read_bytes()).hexdigest(), backup_to=env.backup, reverse=True)
    assert env.conn.execute("SELECT metadata FROM doc_sources WHERE source_id='a'").fetchone()[0] == raw


def test_unrelated_mapping_insert_does_not_break_resume(env):
    plan = _plan(env)

    def insert_mapping(index):
        if index == 0:
            with env.shared.unit_of_work() as conn:
                conn.execute("INSERT INTO doc_nodes(space,node_id,node_type,properties,updated_at) VALUES (?,?,?,?,?)",
                             ("resource", "other-node", "Document", '{"pack_id":"other"}', "other-time"))
                bm25.reindex_key(conn, env.docs._row_to_node, "resource", "other-node")

    assert _apply(env, plan, after_batch=insert_mapping)["verified"]
    assert env.mover.resume(env.manifest, manifest_sha256=hashlib.sha256(env.manifest.read_bytes()).hexdigest(), backup_to=env.backup, reverse=True)["verified"]


def test_backup_failure_prevents_writes(env, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("backup failed")
    monkeypatch.setattr("opencrab.pack.move.backup_single_root", fail)
    with pytest.raises(RuntimeError, match="backup failed"):
        _apply(env, _plan(env))
    assert json.loads(env.conn.execute("SELECT properties FROM graph_nodes WHERE node_id='a'").fetchone()[0])["pack_id"] == "alpha"


def test_cli_refuses_other_mode_before_store_open(monkeypatch):
    from click.testing import CliRunner

    from opencrab.cli import main
    monkeypatch.setattr("opencrab.config.get_settings", lambda: SimpleNamespace(single_sqlite_file=""))
    result = CliRunner().invoke(main, ["packs", "move-nodes", "--from", "a", "--to", "b", "--node-id", "x"])
    assert result.exit_code == 1 and "single_sqlite_required" in result.output


def test_cli_apply_requires_manifest_and_backup():
    from click.testing import CliRunner

    from opencrab.cli import main
    result = CliRunner().invoke(main, ["packs", "move-nodes", "--from", "a", "--to", "b", "--node-id", "x", "--apply"])
    assert result.exit_code == 2


def test_real_scoped_queries_and_embedding_zero_calls(env, monkeypatch):
    with env.shared.unit_of_work():
        env.shared.validate_pack_writes({"alpha": env.shared.pack_incarnation("alpha")})
        env.docs.upsert_source("a", "searchable source", {"pack_id": "alpha", "node_id": "a"})
    embed = env.vec._ef

    def no_embed(texts):
        pytest.fail("move must not compute embeddings")

    monkeypatch.setattr(env.vec, "_ef", no_embed)
    assert _apply(env, _plan(env))["verified"]
    monkeypatch.setattr(env.vec, "_ef", embed)
    assert not env.graph.export_nodes_scoped(["alpha"], 10)
    assert env.graph.export_nodes_scoped(["destination-long"], 10)
    assert not env.docs.keyword_search("searchable", pack_ids=["alpha"])
    assert env.docs.keyword_search("searchable", pack_ids=["destination-long"])
    assert env.docs.node_bm25_search("searchable", pack_ids=["alpha"])[0] == []
    assert env.docs.node_bm25_search("searchable", pack_ids=["destination-long"])[0]
    assert not env.vec.query("searchable", where={"pack_id": "alpha"})
    assert env.vec.query("searchable", where={"pack_id": "destination-long"})


def test_manifest_edit_is_rejected_before_write(env):
    plan = _plan(env)
    plan["entries"][0]["after"]["properties"] = '{"pack_id":"other"}'
    with pytest.raises(MoveConflictError, match="manifest_transform"):
        _apply(env, plan)
    assert not env.backups


@pytest.mark.parametrize("when", ["plan", "last_batch"])
def test_pack_owner_change_is_rejected(env, when):
    foreign = create_user(env.sql, "other-owner")
    plan = _plan(env)

    def change_owner(index):
        if index == len(plan["batches"]) - 1:
            with env.shared.unit_of_work() as conn:
                conn.execute("UPDATE packs SET owner_id=? WHERE pack_id='destination-long'", (foreign,))

    if when == "plan":
        change_owner(len(plan["batches"]) - 1)
        with pytest.raises(MoveConflictError, match="pack_not_writable"):
            _plan(env)
    else:
        with pytest.raises(MoveConflictError, match="pack_not_writable"):
            _apply(env, plan, after_batch=change_owner)


def test_batch_rollback_leaves_previous_batch_committed(env, monkeypatch):
    plan = _plan(env)
    original = env.mover._write

    def fail_on_z(conn, item, reverse):
        original(conn, item, reverse)
        if item["table"] == "graph_nodes" and item["before"]["node_id"] == "z":
            raise RuntimeError("injected")

    monkeypatch.setattr(env.mover, "_write", fail_on_z)
    with pytest.raises(RuntimeError, match="injected"):
        _apply(env, plan)
    rows = {row[0]: json.loads(row[1])["pack_id"] for row in env.conn.execute("SELECT node_id,properties FROM graph_nodes")}
    assert rows["a"] == "destination-long" and rows["z"] == "alpha"
    monkeypatch.setattr(env.mover, "_write", original)
    assert env.mover.resume(env.manifest, manifest_sha256=hashlib.sha256(env.manifest.read_bytes()).hexdigest(), backup_to=env.backup)["verified"]


def test_other_connection_can_write_between_batches(env):
    import sqlite3

    plan = _plan(env)
    writes = []

    def write_elsewhere(index):
        conn = sqlite3.connect(env.shared.db_path, timeout=0.1)
        try:
            conn.execute("UPDATE packs SET title=? WHERE pack_id='other'", (f"batch-{index}",))
            conn.commit()
            writes.append(index)
        finally:
            conn.close()

    assert _apply(env, plan, after_batch=write_elsewhere)["verified"]
    assert len(writes) == len(plan["batches"])


def test_manifest_is_private_and_exclusive(env):
    import stat

    assert _apply(env, _plan(env))["verified"]
    assert stat.S_IMODE(env.manifest.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        _apply(env, _plan_after_reverse(env))


def _plan_after_reverse(env):
    env.mover.resume(env.manifest, manifest_sha256=hashlib.sha256(env.manifest.read_bytes()).hexdigest(), backup_to=env.backup, reverse=True)
    return _plan(env)


def test_cli_real_root_backup_apply_and_reverse(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from opencrab.cli import main
    from opencrab.stores import backup
    from tests.test_factory_single_file import _authorized_and_pointed, _make_four, _single_settings

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    settings = _single_settings(built.root)
    monkeypatch.setattr("opencrab.config.get_settings", lambda: settings)
    graph, docs, vec, sql = _make_four(settings)
    try:
        packs = sql.shared_file.connection().execute("SELECT pack_id,owner_id FROM packs WHERE status='ready'").fetchall()
        source, owner = packs[0]
        create_pack(sql, owner, "move-target")
        principal = Principal(user_id=owner, is_local=True, disabled=False)
        monkeypatch.setattr("opencrab.auth.require_local_principal", lambda: principal)
        with principal_scope(principal):
            builder = OntologyBuilder(graph, docs, sql, vec=vec)
            builder.add_node("resource", "Document", "move-node", {"title": "move title"}, pack_id=source)
        shared = sql.shared_file
        with shared.unit_of_work() as conn:
            shared.validate_pack_writes({source: shared.pack_incarnation(source)})
            while not bm25.is_ready(conn):
                bm25.backfill_step(conn, docs._row_to_node, 100)
            bm25.drain(conn, docs._row_to_node, 100)
        runner = CliRunner()
        args = ["packs", "move-nodes", "--from", source, "--to", "move-target", "--node-id", "move-node"]
        rejected_backup = tmp_path / "rejected-backups"
        rejected_backup.mkdir()
        for option, value in (("--space", ""), ("--node-type", ""), ("--space", " "), ("--node-type", " ")):
            rejected = runner.invoke(main, ["packs", "move-nodes", "--from", source, "--to", "move-target",
                option, value, "--where", "title=move title", "--apply", "--manifest", str(tmp_path / "rejected.json"),
                "--backup-to", str(rejected_backup)])
            assert rejected.exit_code in (1, 2), rejected.output
            assert not list(rejected_backup.iterdir()) and not (tmp_path / "rejected.json").exists()
            assert json.loads(shared.connection().execute("SELECT properties FROM graph_nodes WHERE node_id='move-node'").fetchone()[0])["pack_id"] == source
        absent = runner.invoke(main, ["packs", "move-nodes", "--from", source, "--to", "move-target",
                                      "--where", "absent=None"])
        assert absent.exit_code == 1 and "invalid_node_selection" in absent.output
        dry = runner.invoke(main, args)
        assert dry.exit_code == 0, dry.output
        dry_result = json.loads(dry.output)
        assert dry_result["logical_targets"] == 0 and isinstance(dry_result["locators_invalidated"], bool)
        manifest = tmp_path / "manifest.json"
        (tmp_path / "backups").mkdir()
        (tmp_path / "reverse-backups").mkdir()
        applied = runner.invoke(main, [*args, "--apply", "--manifest", str(manifest), "--backup-to", str(tmp_path / "backups")])
        if applied.exception:
            raise applied.exception
        assert applied.exit_code == 0, applied.output
        backups = list((tmp_path / "backups").glob("backup.*"))
        assert backups and backup.verify_backup_set(backups[0])["files_verified"] == 2
        original_manifest = manifest.read_bytes()
        receipt = hashlib.sha256(original_manifest).hexdigest()
        settings.vector_collection = settings.vector_collection.upper()
        replay_args = ["packs", "move-nodes", "--manifest", str(manifest), "--manifest-sha256", receipt,
                       "--backup-to", str(tmp_path / "reverse-backups")]
        for mode in ("--resume", "--reverse"):
            for option in ("--space", "--node-type"):
                rejected = runner.invoke(main, [*replay_args, mode, option, ""])
                assert rejected.exit_code == 2, rejected.output
                assert not list((tmp_path / "reverse-backups").iterdir())
        resumed = runner.invoke(main, [*replay_args, "--resume"])
        assert resumed.exit_code == 0, resumed.output
        reversed_result = runner.invoke(main, [*replay_args, "--reverse"])
        assert reversed_result.exit_code == 0, reversed_result.output
        assert manifest.read_bytes() == original_manifest
    finally:
        for store in (sql, vec, docs, graph):
            store.close()


def test_node_file_preserves_spaces(env, tmp_path, monkeypatch):
    """빈 줄만 건너뛴다. 공백을 포함한 id가 없으면 이동 전에 멈춘다."""
    from click.testing import CliRunner

    from opencrab import cli
    from tests.test_factory_single_file import _single_settings

    settings = _single_settings(env.root, EMBED_DIM=env.vec._dim)
    stores = SimpleNamespace(graph=env.graph, doc=env.docs, vector=env.vec, sql=env.sql)
    monkeypatch.setattr(cli, "_make_stores", lambda *args, **kw: stores)
    monkeypatch.setattr("opencrab.config.get_settings", lambda: settings)
    monkeypatch.setattr("opencrab.auth.require_local_principal", lambda: env.principal)
    path = tmp_path / "ids"
    args = ["--from", "alpha", "--to", "destination-long", "--node-ids-file", str(path),
            "--apply", "--manifest", str(env.manifest), "--backup-to", str(env.backup)]
    runner = CliRunner()
    for absent in (" a ", "   "):
        path.write_text(f"a\n{absent}\n")
        result = runner.invoke(cli.packs_move_nodes, args)
        assert result.exit_code == 1 and "invalid_node_selection" in result.output
        assert not env.backups and not env.manifest.exists()
    with principal_scope(env.principal):
        OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec).add_node(
            "resource", "Document", " a ", {"title": "fern"}, pack_id="alpha")
    with env.shared.unit_of_work():
        bm25.drain(env.conn, env.docs._row_to_node, 100)
    path.write_bytes(b"\r\n a \r\n")
    result = runner.invoke(cli.packs_move_nodes, args)
    assert result.exit_code == 0, result.output
    assert env.graph.get_node_by_id_scoped(" a ", ["destination-long"])
    assert env.graph.get_node_by_id_scoped("a", ["alpha"])


@pytest.mark.parametrize("state,reason", [
    ("matching", None), ("absent", None), ("other", "mixed_pack_or_alias"), ("missing", "node_doc_without_pack"),
    ("pending", "node_doc_without_pack"),
])
def test_move_checks_node_document_owner(env, state, reason):
    """문서가 없는 경우와 문서에서 팩만 빠진 경우를 가른다. 거부한 계획은 쓰지 않는다."""
    with env.shared.unit_of_work():
        if state == "absent":
            env.conn.execute("DELETE FROM doc_nodes WHERE node_id='a'")
        elif state in ("missing", "pending"):
            env.conn.execute("UPDATE doc_nodes SET properties=json_remove(properties, '$.pack_id') WHERE node_id='a'")
        elif state == "other":
            env.conn.execute("UPDATE doc_nodes SET properties=json_set(properties, '$.pack_id', 'other') WHERE node_id='a'")
        if state in ("absent", "other", "missing"):
            bm25.reindex_key(env.conn, env.docs._row_to_node, "resource", "a")

    before = env.conn.total_changes
    if reason is None:
        assert _plan(env)["ids"] == ["a", "z"]
    else:
        with pytest.raises(MoveConflictError, match=f"^{reason}$"):
            _plan(env)
    assert env.conn.total_changes == before
    assert not env.backups and not env.manifest.exists()


@pytest.mark.parametrize("ids", [["a", "z"], ["z", "a"]])
def test_missing_owner_takes_priority_over_other_pending_documents(env, ids):
    """고른 대기 문서에 소유 누락이 있으면 선택 순서와 관계없이 먼저 알린다."""
    with env.shared.unit_of_work() as conn:
        conn.execute("UPDATE doc_nodes SET properties=json_set(properties, '$.title', 'edited') WHERE node_id='a'")
        conn.execute("UPDATE doc_nodes SET properties=json_remove(properties, '$.pack_id') WHERE node_id='z'")
    assert {row[0] for row in env.conn.execute(f"SELECT node_id FROM {bm25.PENDING}")} == {"a", "z"}
    before = env.conn.total_changes
    with pytest.raises(MoveConflictError, match="^bm25_pending$"):
        env.mover.plan("alpha", "destination-long", node_ids=["a"])
    with pytest.raises(MoveConflictError, match="^node_doc_without_pack$"):
        env.mover.plan("alpha", "destination-long", node_ids=ids)
    assert env.conn.total_changes == before


def test_an_interrupted_begin_leaves_no_snapshot(env, monkeypatch):
    """``BEGIN``이 트랜잭션을 연 뒤에 끊겨도 스레드의 연결에 옛 스냅숏을 남기지 않는다(#1452)."""
    class Interrupted:
        def __getattr__(self, name):
            return getattr(env.conn, name)

        def execute(self, sql, *args):
            env.conn.execute(sql, *args)
            raise sqlite3.OperationalError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(env.shared, "connection", Interrupted)
        with pytest.raises(sqlite3.OperationalError), env.mover._snapshot():
            pass
    assert not env.conn.in_transaction
