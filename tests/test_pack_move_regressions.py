"""구현 후 검증에서 재현한 팩 이동 오기록을 검사한다."""
import hashlib
import json

import pytest

from opencrab.auth import Principal, principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack.move import MoveConflictError, MoveNodes
from opencrab.pack.ownership import create_pack
from opencrab.stores import _node_bm25_sqlite as bm25
from tests.test_pack_move import _apply, _plan
from tests.test_pack_move import env as env  # noqa: F401


def _state(env):
    return {table: [tuple(row) for row in env.conn.execute(f'SELECT * FROM "{table}"')]
            for table in ("graph_nodes", "doc_nodes", "doc_sources", "vectors_kure", bm25.DOCS, bm25.VINST)}


def test_fts_next_slot_collision_rolls_back_batch(env):
    slot = env.conn.execute(f"SELECT max(doc_key)+1 FROM {bm25.DOCS}").fetchone()[0]
    with env.shared.unit_of_work() as conn:
        conn.execute(f"INSERT INTO {bm25.FTS}(rowid,tokens) VALUES (?,?)", (slot, "foreignorphanword"))
        conn.execute(f"DELETE FROM {bm25.FTS}_docsize WHERE id=?", (slot,))
    plan = _plan(env)
    before = _state(env)
    with pytest.raises(RuntimeError):
        _apply(env, plan)
    assert _state(env) == before


def test_reindex_uses_new_owner_and_checks_result_before_commit(env, monkeypatch):
    original = bm25.reindex_key

    def corrupt(conn, row_to_node, space, node_id, **kwargs):
        assert conn.in_transaction
        assert kwargs.get("requested_pack") == "destination-long"
        assert conn.execute(f"SELECT pack_id FROM {bm25.DOCS} WHERE space=? AND node_id=?",
                            (space, node_id)).fetchone()[0] == "destination-long"
        original(conn, row_to_node, space, node_id, **kwargs)
        conn.execute(f"UPDATE {bm25.DOCS} SET dl=dl+1 WHERE space=? AND node_id=?", (space, node_id))

    monkeypatch.setattr(bm25, "reindex_key", corrupt)
    plan = _plan(env)
    before = _state(env)
    with pytest.raises(MoveConflictError, match="bm25_mapping_content"):
        _apply(env, plan)
    assert _state(env) == before


def test_collection_case_and_result_rows(env, monkeypatch):
    monkeypatch.setattr(env.vec, "_table", "VECTORS_KURE")
    mover = MoveNodes(env.shared, env.graph, env.docs, env.vec, env.principal)
    plan = mover.plan("alpha", "destination-long", node_ids=["a", "z"], batch_rows=1)
    result = mover.apply(plan, manifest=env.manifest, backup_to=env.backup)
    assert result["verified"] and result["remaining"] == 0
    assert result["moved"] == result["rows"] == len(plan["entries"])
    assert result["done"] == 0 and result["backup"] == str(env.backup)
    assert result["batches"]["count"] == len(plan["batches"])
    assert result["batches"]["max_hold_seconds"] > 0
    print("MOVE_BATCH_LOCK", result["batches"])


@pytest.mark.parametrize("option", ["space", "node_type"])
@pytest.mark.parametrize("value", ["", " "])
def test_explicit_blank_selection_does_not_mean_omitted(env, option, value):
    before = _state(env)
    if value == "":
        with pytest.raises(ValueError, match="selection"):
            env.mover.plan("alpha", "destination-long", where=[("title", "searchable a")], **{option: value})
    else:
        with pytest.raises(MoveConflictError, match="invalid_node_selection"):
            env.mover.plan("alpha", "destination-long", where=[("title", "searchable a")], **{option: value})
    assert not env.backups and not env.manifest.exists() and _state(env) == before
    assert env.mover.plan("alpha", "destination-long", where=[("title", "searchable a")])["ids"] == ["a"]


@pytest.mark.parametrize("option", ["--space", "--node-type"])
@pytest.mark.parametrize("mode", ["apply", "resume", "reverse"])
def test_cli_empty_selection_refuses_before_store_and_backup(env, monkeypatch, option, mode):
    from click.testing import CliRunner

    from opencrab.cli import main

    _apply(env, _plan(env))
    receipt = hashlib.sha256(env.manifest.read_bytes()).hexdigest()
    env.backups.clear()
    before = _state(env)
    monkeypatch.setattr("opencrab.cli._make_stores", lambda *args, **kwargs: pytest.fail("store opened"))
    args = ["packs", "move-nodes", option, "", "--manifest", str(env.manifest), "--backup-to", str(env.backup)]
    if mode == "apply":
        args += ["--apply", "--from", "alpha", "--to", "destination-long", "--where", "title=searchable a"]
    else:
        args += ["--" + mode, "--manifest-sha256", receipt]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 2, result.output
    assert not env.backups and _state(env) == before


@pytest.mark.parametrize("old_name,new_name", [("vectors_kure", "VECTORS_KURE"), ("VECTORS_KURE", "vectors_kure")])
def test_collection_alias_replay_keeps_original_manifest_and_receipt(env, monkeypatch, old_name, new_name):
    env.mover.table = old_name
    env.mover.keys = {key: value for key, value in env.mover.keys.items() if key.lower() != "vectors_kure"}
    env.mover.keys[old_name] = ("node_id",)
    plan = _plan(env)
    _apply(env, plan)
    original = env.manifest.read_bytes()
    receipt = hashlib.sha256(original).hexdigest()
    monkeypatch.setattr(env.vec, "_table", new_name)
    mover = MoveNodes(env.shared, env.graph, env.docs, env.vec, env.principal)
    assert mover.resume(env.manifest, manifest_sha256=receipt, backup_to=env.backup)["verified"]
    assert mover.resume(env.manifest, manifest_sha256=receipt, backup_to=env.backup, reverse=True)["verified"]
    assert env.manifest.read_bytes() == original
    assert all(json.loads(row[0])["pack_id"] == "alpha" for row in env.conn.execute("SELECT properties FROM doc_nodes"))


def test_where_missing_key_does_not_equal_none(env):
    with pytest.raises(MoveConflictError, match="invalid_node_selection"):
        env.mover.plan("alpha", "destination-long", where=[("absent", "None")])


def test_explicit_ids_and_conditions_are_exclusive(env):
    with pytest.raises(ValueError, match="selection"):
        env.mover.plan("alpha", "destination-long", node_ids=["a"], node_type="NO_SUCH_TYPE")


@pytest.mark.parametrize("change", ["before_source", "batches"])
def test_manifest_changes_require_original_receipt(env, change):
    with env.shared.unit_of_work() as conn:
        conn.execute("INSERT INTO doc_sources(source_id,text,metadata,ingested_at) VALUES (?,?,?,?)",
                     ("a", "body", '{"pack_id":"alpha","source":"destination-long"}', "same"))
    _apply(env, _plan(env))
    receipt = hashlib.sha256(env.manifest.read_bytes()).hexdigest()
    changed = json.loads(env.manifest.read_text())
    if change == "before_source":
        entry = next(item for item in changed["entries"] if item["table"] == "doc_sources")
        entry["before"]["metadata"] = '{"pack_id":"alpha","source":"alpha"}'
    else:
        changed["batches"] = [[number for batch in changed["batches"] for number in batch]]
    env.manifest.write_text(json.dumps(changed))
    env.backups.clear()
    before = _state(env)
    with pytest.raises(MoveConflictError, match="manifest_digest"):
        env.mover.resume(env.manifest, manifest_sha256=receipt, backup_to=env.backup, reverse=True)
    assert not env.backups and _state(env) == before


def test_missing_receipt_refuses_before_backup(env):
    _apply(env, _plan(env))
    env.backups.clear()
    with pytest.raises((MoveConflictError, ValueError), match="manifest.*sha256|manifest_digest"):
        env.mover.resume(env.manifest, backup_to=env.backup)
    assert not env.backups


def test_cli_rejects_ids_with_conditions_before_open(monkeypatch):
    from click.testing import CliRunner

    from opencrab.cli import main

    monkeypatch.setattr("opencrab.cli._make_stores", lambda *args, **kwargs: pytest.fail("store opened"))
    result = CliRunner().invoke(main, ["packs", "move-nodes", "--from", "alpha", "--to", "target",
                                      "--node-id", "a", "--node-type", "NO_SUCH_TYPE"])
    assert result.exit_code == 2


def test_cli_bad_receipt_refuses_before_store_open(env, monkeypatch):
    from click.testing import CliRunner

    from opencrab.cli import main

    _apply(env, _plan(env))
    monkeypatch.setattr("opencrab.cli._make_stores", lambda *args, **kwargs: pytest.fail("store opened"))
    result = CliRunner().invoke(main, ["packs", "move-nodes", "--resume", "--manifest", str(env.manifest),
                                      "--manifest-sha256", "0" * 64, "--backup-to", str(env.backup)])
    assert result.exit_code == 1 and "manifest_digest_mismatch" in result.output


def test_receipt_is_published_before_first_write(env):
    seen = []

    def receipt(value):
        assert not env.backups
        assert value["manifest_sha256"] == hashlib.sha256(env.manifest.read_bytes()).hexdigest()
        assert json.loads(env.conn.execute("SELECT properties FROM graph_nodes WHERE node_id='a'").fetchone()[0])["pack_id"] == "alpha"
        seen.append(value)

    result = env.mover.apply(_plan(env), manifest=env.manifest, backup_to=env.backup, on_manifest=receipt)
    assert seen and result["manifest_sha256"] == seen[0]["manifest_sha256"]


def test_real_cli_fts_overlap_rolls_back(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from opencrab.cli import main
    from opencrab.stores import backup
    from tests.test_factory_single_file import _authorized_and_pointed, _make_four, _single_settings

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    settings = _single_settings(built.root)
    monkeypatch.setattr("opencrab.config.get_settings", lambda: settings)
    graph, docs, vec, sql = _make_four(settings)
    try:
        source, owner = sql.shared_file.connection().execute("SELECT pack_id,owner_id FROM packs WHERE status=?", ("ready",)).fetchone()
        create_pack(sql, owner, "move-target")
        principal = Principal(user_id=owner, is_local=True, disabled=False)
        monkeypatch.setattr("opencrab.auth.require_local_principal", lambda: principal)
        with principal_scope(principal):
            builder = OntologyBuilder(graph, docs, sql, vec=vec)
            for node in ("a-move", "z-move"):
                builder.add_node("resource", "Document", node, {"title": "title"}, pack_id=source)
        shared = sql.shared_file
        with shared.unit_of_work() as conn:
            shared.validate_pack_writes({source: shared.pack_incarnation(source)})
            while not bm25.is_ready(conn):
                bm25.backfill_step(conn, docs._row_to_node, 100)
            bm25.drain(conn, docs._row_to_node, 100)
            orphan = conn.execute(f"SELECT max(doc_key)+1 FROM {bm25.DOCS}").fetchone()[0]
            conn.execute(f"INSERT INTO {bm25.FTS}(rowid,tokens) VALUES (?,?)", (orphan, "foreignorphanword"))
            conn.execute(f"DELETE FROM {bm25.FTS}_docsize WHERE id=?", (orphan,))
        before = [tuple(row) for row in conn.execute("SELECT * FROM graph_nodes ORDER BY node_id")]
        for store in (sql, vec, docs, graph):
            store.close()
        dest = tmp_path / "backups"
        dest.mkdir()
        manifest = tmp_path / "manifest.json"
        runner = CliRunner()
        result = runner.invoke(main, ["packs", "move-nodes", "--from", source, "--to", "move-target", "--node-id", "a-move", "--node-id", "z-move", "--batch-rows", "1", "--apply", "--manifest", str(manifest), "--backup-to", str(dest)])
        sets = list(dest.glob("backup.*"))
        assert sets, result.output
        reports = [backup.verify_backup_set(path) for path in sets]
        graph, docs, vec, sql = _make_four(settings)
        conn = sql.shared_file.connection()
        matches = [tuple(row) for row in conn.execute(f"SELECT d.node_id,d.pack_id,v.doc,v.term FROM {bm25.DOCS} d JOIN {bm25.VINST} v ON v.doc=d.doc_key WHERE v.term=?", ("foreignorphanword",))]
        changed = before != [tuple(row) for row in conn.execute("SELECT * FROM graph_nodes ORDER BY node_id")]
        print("REAL_CLI_OVERLAP", "exit", result.exit_code, "output", result.output.strip(), "backups", [(str(path), report["files_verified"]) for path, report in zip(sets, reports)], "state_changed", changed, "foreign_term_attached", matches)
        assert not changed
        assert result.exit_code == 1
        assert not matches, "실제 백업을 거친 CLI가 외부 어휘를 새 문서에 결합한 채 커밋했다"
    finally:
        for store in (sql, vec, docs, graph):
            store.close()
