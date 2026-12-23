"""#924: 팩 이동이 색인과 문서의 불일치를 계속 거부하고, 노드 수에 비례해 어휘 전체를 읽지 않는다."""
from __future__ import annotations

import json
import re

import pytest

from opencrab.auth import Principal, principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack.move import MoveConflictError
from opencrab.pack.ownership import create_pack
from opencrab.stores import _fts_rowid_guard as guard
from opencrab.stores import _node_bm25_postings as postings
from opencrab.stores import _node_bm25_sqlite as bm25
from tests.test_pack_move import _apply, _plan
from tests.test_pack_move import env as env  # noqa: F401

_VOCAB_READ = re.compile(rf"FROM\s+(?:main\.)?{bm25.VINST}\s+(?!WHERE term=)", re.IGNORECASE)
_KINDS = ["extra", "missing", "order", "overlaid"]


@pytest.fixture(params=["checked", "scanned"])
def path(request, monkeypatch):
    """잠금 안의 대조를 문서마다 하는 쪽과 한 번 훑는 쪽으로 고정한다. 시험 저장소는 작아 그냥 두면 늘 훑는다."""
    monkeypatch.setattr(postings, "SCANNED_PER_CHECKED", 0 if request.param == "checked" else 1 << 40)
    return request.param


def _terms(conn, doc_key):
    return [row[0] for row in conn.execute(
        f"SELECT term FROM {bm25.VINST} WHERE doc=? ORDER BY offset", (doc_key,))]


def _corrupt(conn, node_id, kind):
    """매핑과 문서는 그대로 두고 색인의 토큰 열만 바꾼다.

    ``overlaid``는 docsize와 구문이 모두 맞는데 여분 용어가 겹쳐 있는 상태다. 지금 색인의 인증만 가려낸다.
    """
    doc_key = conn.execute(f"SELECT doc_key FROM {bm25.DOCS} WHERE node_id=?", (node_id,)).fetchone()[0]
    terms = _terms(conn, doc_key)
    writes = {"extra": [[*terms, "stray"]], "missing": [terms[:-1]], "order": [terms[::-1]],
              "overlaid": [["stray"], terms]}[kind]
    conn.execute(f"DELETE FROM {bm25.FTS} WHERE rowid=?", (doc_key,))
    for changed in writes:
        conn.execute(f"INSERT INTO {bm25.FTS}(rowid,tokens) VALUES (?,?)", (doc_key, " ".join(changed)))
    assert _terms(conn, doc_key) != terms


def _corrupt_behind_certificate(conn, node_id):
    """인증을 만든 뒤 숨은 게시물이 드러난 상태를 만든다. 인증은 유효하지만 이 자리를 모른다(#924)."""
    certificate = guard.acquire(conn, bm25.FTS, f"main.{bm25.VINST}")
    doc_key = conn.execute(f"SELECT doc_key FROM {bm25.DOCS} WHERE node_id=?", (node_id,)).fetchone()[0]
    assert doc_key not in certificate.dirty
    _corrupt(conn, node_id, "overlaid")
    guard.save(conn, certificate)
    assert doc_key not in guard.load(conn, bm25.FTS).dirty


def _packs(env):
    return dict(env.conn.execute(f"SELECT node_id,pack_id FROM {bm25.DOCS} WHERE node_id IN ('a','z')").fetchall())


@pytest.mark.parametrize("kind", _KINDS)
def test_plan_refuses_a_different_index(env, kind):
    with env.shared.unit_of_work() as conn:
        _corrupt(conn, "z", kind)
    with pytest.raises(MoveConflictError, match="bm25_mapping_content"):
        _plan(env)


@pytest.mark.parametrize("kind", _KINDS)
def test_first_batch_refuses_a_later_node_before_any_write(env, path, kind):
    """앞 배치를 쓰기 전에 뒤 배치 노드의 불일치를 거부한다."""
    plan = _plan(env)
    assert len(plan["batches"]) == 2
    with env.shared.unit_of_work() as conn:
        _corrupt(conn, "z", kind)
    with pytest.raises(MoveConflictError, match="bm25_mapping_content"):
        _apply(env, plan)
    assert _packs(env) == {"a": "alpha", "z": "alpha"}


@pytest.mark.parametrize("kind", ["order", "overlaid"])
@pytest.mark.parametrize("node_id", ["a", "z"])
def test_change_between_batches_stops_the_next_batch(env, path, node_id, kind):
    """끝난 노드와 남은 노드 모두 다음 배치가 쓰기 전에 거부한다."""
    plan = _plan(env)

    def change(index):
        if index == 0:
            with env.shared.unit_of_work() as conn:
                _corrupt(conn, node_id, kind)

    with pytest.raises(MoveConflictError, match="bm25_mapping_content") as stopped:
        _apply(env, plan, after_batch=change)
    assert sorted(_packs(env).values()) == ["alpha", "destination-long"]
    assert "2개 중 1개" in stopped.value.index_notice


@pytest.mark.parametrize("change", ["UPDATE doc_nodes SET updated_at='2099-01-01' WHERE node_id='z'",
                                    "DELETE FROM doc_nodes WHERE node_id='z'"], ids=["changed", "deleted"])
def test_a_document_change_the_index_has_not_followed_is_not_reported_as_damage(env, change):
    """재구성으로 풀리지 않는 거부에 재구성을 안내하지 않는다."""
    def after(index):
        with env.shared.unit_of_work() as conn:
            conn.execute(change)

    with pytest.raises(MoveConflictError, match="bm25_pending") as stopped:
        _apply(env, _plan(env), after_batch=after)
    assert not hasattr(stopped.value, "index_notice")


def test_missing_mapping_between_batches_reports_the_committed_batch(env):
    """매핑 행이 없어진 손상도 앞 배치가 커밋된 것을 알린다."""
    def change(index):
        with env.shared.unit_of_work() as conn:
            conn.execute(f"DELETE FROM {bm25.DOCS} WHERE node_id='z'")

    with pytest.raises(MoveConflictError, match="bm25_mapping_keys") as stopped:
        _apply(env, _plan(env), after_batch=change)
    assert _packs(env) == {"a": "destination-long"}
    assert "2개 중 1개" in stopped.value.index_notice


@pytest.mark.parametrize(("kind", "certified"), [
    *((kind, False) for kind in _KINDS), *((kind, True) for kind in _KINDS if kind != "overlaid")])
def test_wrong_reindex_rolls_back_its_batch(env, path, monkeypatch, kind, certified):
    """길이 열을 그대로 두고 색인만 틀리게 써도 그 배치를 되돌린다. 인증이 유효하게 남아도 같다."""
    original = bm25.reindex_key

    def wrong(conn, row_to_node, space, node_id, **kwargs):
        original(conn, row_to_node, space, node_id, **kwargs)
        certificate = guard.load(conn, bm25.FTS)
        _corrupt(conn, node_id, kind)
        if certified:
            guard.save(conn, certificate)

    monkeypatch.setattr(bm25, "reindex_key", wrong)
    with pytest.raises(MoveConflictError, match="bm25_mapping_content"):
        _apply(env, _plan(env))
    assert _packs(env) == {"a": "alpha", "z": "alpha"}


def test_final_snapshot_refuses_a_different_index(env):
    plan = _plan(env)

    def change(index):
        if index == 1:
            with env.shared.unit_of_work() as conn:
                _corrupt(conn, "a", "order")

    with pytest.raises(MoveConflictError, match="bm25_mapping_content"):
        _apply(env, plan, after_batch=change)


@pytest.mark.parametrize("reverse", [False, True])
def test_resume_refuses_a_different_index_before_any_write(env, reverse):
    plan = _plan(env)
    result = _apply(env, plan)
    before = _packs(env)
    with env.shared.unit_of_work() as conn:
        _corrupt(conn, "z", "order")
    with pytest.raises(MoveConflictError, match="bm25_mapping_content"):
        env.mover.resume(env.manifest, backup_to=env.backup, manifest_sha256=result["manifest_sha256"],
                         reverse=reverse)
    assert _packs(env) == before


@pytest.mark.parametrize("node_id", ["a", "z"])
@pytest.mark.parametrize("mode", ["apply", "resume", "reverse"])
def test_damage_unknown_to_the_certificate_is_refused_before_any_write(env, node_id, mode):
    """인증이 모르는 손상도 실행 전에 드러나 있으면 첫 쓰기 전에 거부한다."""
    plan = _plan(env)
    if mode != "apply":
        def interrupt(index):
            raise RuntimeError("interrupted")

        with pytest.raises(RuntimeError, match="interrupted") as stopped:
            _apply(env, plan, after_batch=interrupt)
    before = _packs(env)
    with env.shared.unit_of_work() as conn:
        _corrupt_behind_certificate(conn, node_id)
    with pytest.raises(MoveConflictError, match="bm25_mapping_content"):
        if mode == "apply":
            _apply(env, plan)
        else:
            env.mover.resume(env.manifest, backup_to=env.backup, manifest_sha256=stopped.value.manifest_sha256,
                             reverse=mode == "reverse")
    assert _packs(env) == before


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("ended", ["refused", "interrupted"])
def test_replay_does_not_turn_damage_of_an_earlier_run_into_success(env, path, reverse, ended):
    """배치 사이에 드러난 숨은 손상은 어느 대조로도 성공이 되지 않고, 재개와 역방향도 거부한다.

    checked는 손상을 모르고 z를 옮겨 비운 자리에 게시물을 남긴다. scanned는 z를 옮기기 전에 멈춘다.
    """
    def damage(index):
        if index == 0:
            with env.shared.unit_of_work() as conn:
                _corrupt_behind_certificate(conn, "z")
        elif ended == "interrupted":
            raise RuntimeError("interrupted")

    with pytest.raises((MoveConflictError, RuntimeError), match="bm25_mapping_content|interrupted") as stopped:
        _apply(env, _plan(env), after_batch=damage)
    moved = {"a": "destination-long", "z": "destination-long" if path == "checked" else "alpha"}
    assert isinstance(stopped.value, MoveConflictError) is (path == "scanned" or ended == "refused")
    assert _packs(env) == moved
    for _ in range(2):
        with pytest.raises(MoveConflictError) as again:
            env.mover.resume(env.manifest, backup_to=env.backup, manifest_sha256=stopped.value.manifest_sha256,
                             reverse=reverse)
        # scanned의 손상은 문서가 있는 자리에 있어 첫 쓰기 전에 거부한다.
        assert str(again.value) == "bm25_mapping_content"
        assert f"2개 중 {2 if path == 'checked' else 0}개" in again.value.index_notice
        if path == "scanned":
            assert _packs(env) == moved


@pytest.mark.parametrize("ids", [["a"], ["z"], ["a", "z"]], ids="+".join)
@pytest.mark.parametrize("ended", ["refused", "interrupted"])
def test_a_new_plan_refuses_what_an_earlier_run_left(env, monkeypatch, path, tmp_path, ended, ids):
    """앞 실행이 비운 자리에 남은 게시물은 새 계획의 적용도 성공으로 끝내지 않는다(#980).

    남는 것은 앞 실행이 문서마다 대조할 때뿐이다. ``path``는 새 계획의 대조 방법이다.
    """
    later = postings.SCANNED_PER_CHECKED

    def damage(index):
        if index == 0:
            with env.shared.unit_of_work() as conn:
                _corrupt_behind_certificate(conn, "z")
        elif ended == "interrupted":
            raise RuntimeError("interrupted")

    monkeypatch.setattr(postings, "SCANNED_PER_CHECKED", 0)
    with pytest.raises((MoveConflictError, RuntimeError), match="bm25_mapping_content|interrupted"):
        _apply(env, _plan(env), after_batch=damage)
    monkeypatch.setattr(postings, "SCANNED_PER_CHECKED", later)
    manifest = tmp_path / "next.json"
    plan = env.mover.plan("destination-long", "alpha", node_ids=ids, batch_rows=1)
    with pytest.raises(MoveConflictError, match="bm25_mapping_content") as refused:
        env.mover.apply(plan, manifest=manifest, backup_to=env.backup)
    assert f"{len(ids)}개 중 {len(ids)}개" in refused.value.index_notice
    assert _packs(env) == {node: "alpha" if node in ids else "destination-long" for node in ("a", "z")}
    env.docs.node_bm25_rebuild()
    assert env.mover.resume(manifest, backup_to=env.backup, manifest_sha256=refused.value.manifest_sha256)["verified"]
    assert env.docs.node_bm25_verify()["ok"]


@pytest.mark.parametrize("mode", ["apply", "resume", "reverse"])
def test_a_lost_docsize_row_is_refused_before_any_write(env, path, mode):
    """토큰 열이 같아도 docsize 행이 없는 문서는 옮길 수 없다. 배치의 쓰기까지 가지 않고 복구를 안내한다(#980)."""
    plan, stopped = _plan(env), None
    if mode != "apply":
        def interrupt(index):
            raise RuntimeError("interrupted")

        with pytest.raises(RuntimeError, match="interrupted") as stopped:
            _apply(env, plan, after_batch=interrupt)
    before = _packs(env)
    with env.shared.unit_of_work() as conn:
        conn.execute(f"DELETE FROM {bm25.FTS}_docsize WHERE id="
                     f"(SELECT doc_key FROM {bm25.DOCS} WHERE node_id='z')")

    def run():
        if mode == "apply":
            return _apply(env, plan)
        return env.mover.resume(env.manifest, backup_to=env.backup, manifest_sha256=stopped.value.manifest_sha256,
                                reverse=mode == "reverse")

    with pytest.raises(MoveConflictError, match="bm25_mapping_content") as refused:
        run()
    assert "2개 중 0개" in refused.value.index_notice and _packs(env) == before
    env.docs.node_bm25_rebuild()
    env.manifest.unlink() if mode == "apply" else None
    assert run()["verified"] and env.docs.node_bm25_verify()["ok"]


@pytest.mark.parametrize("certified", [True, False])
@pytest.mark.parametrize("mode", ["apply", "resume", "reverse"])
def test_a_move_without_documents_does_not_read_the_vocabulary(env, mode, certified):
    """그래프에만 있는 노드의 이동은 색인을 건드리지 않으므로 색인의 손상과 무관하게 끝난다."""
    with env.shared.unit_of_work() as conn:
        conn.execute("INSERT INTO graph_nodes(node_id,node_type,space_id,properties) VALUES "
                     "('g','Document','resource','{\"id\":\"g\",\"pack_id\":\"alpha\"}')")
        conn.execute(f"INSERT INTO {bm25.FTS}(rowid,tokens) VALUES (999,'stray')")

    def prepare():
        with env.shared.unit_of_work() as conn:
            guard.acquire(conn, bm25.FTS, f"main.{bm25.VINST}")
            if not certified:
                conn.execute(f"DELETE FROM {bm25.FTS}_data WHERE id=?", (guard._MARK_ID,))
            assert (guard.load(conn, bm25.FTS) is not None) is certified

    any_read = re.compile(rf"FROM\s+(?:main\.)?{bm25.VINST}\b(?!\s+WHERE term=)", re.IGNORECASE)
    plan = env.mover.plan("alpha", "destination-long", node_ids=["g"], batch_rows=1)
    applied = _apply(env, plan) if mode != "apply" else None
    prepare()
    seen = []
    env.conn.set_trace_callback(seen.append)
    try:
        result = _apply(env, plan) if applied is None else env.mover.resume(
            env.manifest, backup_to=env.backup, manifest_sha256=applied["manifest_sha256"], reverse=mode == "reverse")
    finally:
        env.conn.set_trace_callback(None)
    assert result["verified"] and not [sql for sql in seen if any_read.search(sql)]


def test_an_unrelated_orphan_stops_the_move_only_at_its_end(env, path):
    """이동과 무관한 고아 게시물은 계획과 배치를 막지 않는다. 끝에서 거부하고 재구성 뒤 재개로 끝난다."""
    with env.shared.unit_of_work() as conn:
        conn.execute(f"INSERT INTO {bm25.FTS}(rowid,tokens) VALUES (999,'stray')")
    plan = _plan(env)
    with pytest.raises(MoveConflictError, match="bm25_mapping_content") as refused:
        _apply(env, plan)
    assert "2개 중 2개" in refused.value.index_notice
    assert _packs(env) == {"a": "destination-long", "z": "destination-long"}
    env.docs.node_bm25_rebuild()
    assert env.mover.resume(env.manifest, backup_to=env.backup,
                            manifest_sha256=refused.value.manifest_sha256)["verified"]


def test_apply_leaves_a_sound_index(env):
    assert _apply(env, _plan(env))["verified"]
    assert env.docs.node_bm25_verify()["ok"]


@pytest.mark.parametrize("reverse", [False, True])
def test_replay_vocabulary_reads_do_not_grow_with_the_nodes(env, tmp_path, monkeypatch, reverse):
    """적용처럼 첫 쓰기 전과 마지막 snapshot이 한 번씩 읽는다. 배치의 대조는 문서마다 한다."""
    monkeypatch.setattr(postings, "SCANNED_PER_CHECKED", 0)
    any_read = re.compile(rf"FROM\s+(?:main\.)?{bm25.VINST}\b(?!\s+WHERE term=)", re.IGNORECASE)
    builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
    with principal_scope(env.principal):
        for index in range(6):
            builder.add_node("resource", "Document", f"n{index}", {"title": f"text {index}"}, pack_id="alpha")
    counts = []

    def interrupt(index):
        raise RuntimeError("interrupted")

    for tag, ids in (("few", ["n0", "n1"]), ("many", ["n2", "n3", "n4", "n5"])):
        manifest = tmp_path / f"{tag}.json"
        plan = env.mover.plan("alpha", "destination-long", node_ids=ids, batch_rows=1)
        with pytest.raises(RuntimeError, match="interrupted") as stopped:
            env.mover.apply(plan, manifest=manifest, backup_to=env.backup, after_batch=interrupt)
        seen = []
        env.conn.set_trace_callback(seen.append)
        try:
            result = env.mover.resume(manifest, backup_to=env.backup, reverse=reverse,
                                      manifest_sha256=stopped.value.manifest_sha256)
        finally:
            env.conn.set_trace_callback(None)
        assert result["verified"] and result["batches"]["count"] == len(ids)
        counts.append(sum(1 for sql in seen if any_read.search(sql)))
    assert counts == [2, 2]


@pytest.mark.parametrize("mode", ["--resume", "--reverse"])
@pytest.mark.parametrize("moved", ["first", "second"])
def test_cli_damage_between_batches_is_reported_and_recovered(tmp_path, monkeypatch, path, moved, mode):
    """배치 사이에 드러난 손상은 실패로 보고되고, 커밋된 배치는 그대로 남으며 그 수를 알린다.

    checked는 두 배치를 커밋한 뒤 끝에서, scanned는 첫 배치만 커밋하고 다음 배치에서 거부한다.

    색인을 고치기 전의 재개와 역방향은 거부된다. 안내한 명령으로 색인을 재구성하면 같은 원장으로 끝난다(#942).

    first는 이미 옮긴 노드의 새 자리, second는 다음 배치가 비우는 옛 자리의 손상이다.
    """
    from click.testing import CliRunner

    from opencrab.cli import main
    from opencrab.pack.move import MoveNodes
    from tests.test_factory_single_file import _authorized_and_pointed, _make_four, _single_settings

    built = _authorized_and_pointed(tmp_path, monkeypatch)
    settings = _single_settings(built.root)
    monkeypatch.setattr("opencrab.config.get_settings", lambda: settings)
    stores = _make_four(settings)
    graph, docs, vec, sql = stores
    try:
        shared = sql.shared_file
        source, owner = shared.connection().execute(
            "SELECT pack_id,owner_id FROM packs WHERE status='ready'").fetchone()
        create_pack(sql, owner, "move-target")
        principal = Principal(user_id=owner, is_local=True, disabled=False)
        monkeypatch.setattr("opencrab.auth.require_local_principal", lambda: principal)
        with principal_scope(principal):
            builder = OntologyBuilder(graph, docs, sql, vec=vec)
            for node in ("a-move", "z-move"):
                builder.add_node("resource", "Document", node, {"title": f"title {node}"}, pack_id=source)
        with shared.unit_of_work() as conn:
            shared.validate_pack_writes({source: shared.pack_incarnation(source)})
            while not bm25.is_ready(conn):
                bm25.backfill_step(conn, docs._row_to_node, 100)
            bm25.drain(conn, docs._row_to_node, 100)
    finally:
        for store in (sql, vec, docs, graph):
            store.close()

    original = MoveNodes.apply
    order = []

    def apply(self, plan, **kwargs):
        order.extend(self._entry_node(plan["entries"][batch[0]]) for batch in plan["batches"])

        def damage(index):
            if index == 0:
                with self.shared.unit_of_work() as conn:
                    _corrupt_behind_certificate(conn, order[0 if moved == "first" else 1])

        return original(self, plan, after_batch=damage, **kwargs)

    monkeypatch.setattr(MoveNodes, "apply", apply)
    backups, manifest = tmp_path / "backups", tmp_path / "manifest.json"
    backups.mkdir()
    runner = CliRunner()
    failed = runner.invoke(main, ["packs", "move-nodes", "--from", source, "--to", "move-target", "--node-id", "a-move",
                                  "--node-id", "z-move", "--batch-rows", "1", "--apply", "--manifest", str(manifest),
                                  "--backup-to", str(backups)])
    assert len(order) == 2 and failed.exit_code == 1, failed.output
    report = json.loads(failed.stdout[failed.stdout.index("{\n"):])
    assert report["verified"] is False and report["conflicts"] == ["bm25_mapping_content"]
    committed = 2 if path == "checked" else 1
    assert f"2개 중 {committed}개" in report["index_notice"]
    assert "packs bm25-index rebuild --yes" in report["index_notice"]

    def state():
        graph, docs, vec, sql = stores = _make_four(settings)
        try:
            conn = sql.shared_file.connection()
            return [[tuple(row) for row in conn.execute(query)] for query in (
                "SELECT * FROM graph_nodes ORDER BY node_id", "SELECT * FROM doc_nodes ORDER BY space,node_id",
                f'SELECT node_id,pack_id,embedding FROM "{vec._table}" ORDER BY node_id',
                f"SELECT * FROM {bm25.DOCS} ORDER BY doc_key",
                f"SELECT doc,offset,term FROM {bm25.VINST} ORDER BY doc,offset,term",
                f"SELECT pack_id FROM {bm25.DOCS} WHERE node_id IN ('a-move','z-move')",
                "SELECT json_extract(properties,'$.pack_id') FROM graph_nodes WHERE node_id IN ('a-move','z-move')",
                f"SELECT pack_id FROM \"{vec._table}\" WHERE node_id IN ('a-move','z-move')")]
        finally:
            for store in reversed(stores):
                store.close()

    before = state()
    packs = sorted([("move-target",), ("move-target" if path == "checked" else source,)])
    assert [sorted(rows) for rows in before[-3:]] == [packs] * 3

    def index(*args):
        return runner.invoke(main, ["packs", "bm25-index", *args])

    checked = index("verify")
    assert checked.exit_code == 1 and json.loads(checked.stdout)["ok"] is False
    replay = ["packs", "move-nodes", mode, "--manifest", str(manifest), "--manifest-sha256", report["manifest_sha256"],
              "--backup-to", str(backups)]
    again = runner.invoke(main, replay)
    refused = json.loads(again.stdout)
    assert again.exit_code == 1 and refused["verified"] is False
    # 비운 자리의 손상만 재개의 첫 쓰기 전에 보이지 않는다.
    late = path == "checked" and moved == "second"
    assert refused["conflicts"] == ["bm25_mapping_content"]
    assert f"2개 중 {2 if late else 0}개" in refused["index_notice"]
    if mode == "--resume" or not late:
        assert state() == before
    contents = manifest.read_bytes()
    rebuilt = index("rebuild", "--yes")
    assert rebuilt.exit_code == 0, rebuilt.output
    finished = runner.invoke(main, replay)
    assert finished.exit_code == 0, finished.output
    assert json.loads(finished.stdout[finished.stdout.index("{\n"):])["verified"] is True
    holder = "move-target" if mode == "--resume" else source
    assert [sorted(rows) for rows in state()[-3:]] == [[(holder,), (holder,)]] * 3
    checked = index("verify")
    assert checked.exit_code == 0 and json.loads(checked.stdout)["ok"] is True
    assert manifest.read_bytes() == contents


def _vocab_reads(env, tmp_path, tag, ids, *, certified, batches):
    """``batches``개의 배치로 옮기고 (계획, 적용)의 어휘 전체 읽기 수를 센다."""
    with env.shared.unit_of_work() as conn:
        guard.acquire(conn, bm25.FTS, f"main.{bm25.VINST}")
        if not certified:
            conn.execute(f"DELETE FROM {bm25.FTS}_data WHERE id=?", (guard._MARK_ID,))
    seen, counts = [], []
    env.conn.set_trace_callback(seen.append)
    try:
        plan = env.mover.plan("alpha", "destination-long", node_ids=ids, batch_rows=1 if batches > 1 else 1000)
        counts.append(sum(1 for sql in seen if _VOCAB_READ.search(sql)))
        seen.clear()
        result = env.mover.apply(plan, manifest=tmp_path / f"{tag}.json", backup_to=env.backup)
        counts.append(sum(1 for sql in seen if _VOCAB_READ.search(sql)))
    finally:
        env.conn.set_trace_callback(None)
    assert result["verified"] and result["batches"]["count"] == batches
    return counts


@pytest.mark.parametrize(("words", "distinct"), [(5, 5), (9000, 9000), (9000, 3000)],
                         ids=["short", "long", "long_without_a_unique_term"])
@pytest.mark.parametrize("certified", [True, False])
def test_vocabulary_reads_do_not_grow_with_the_nodes(env, path, tmp_path, words, distinct, certified):
    """계획, 첫 쓰기 전, 마지막 snapshot이 한 번씩 읽는다. 인증이 없으면 첫 배치가 한 번 더 읽어 만든다.

    한 번 훑는 쪽이 싼 색인에서는 배치마다 쓰기 앞뒤로 두 번 더 읽는다. 노드 수에는 따르지 않는다.
    """
    builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
    few, many = ["n0"], ["n1", "n2", "n3", "n4"]
    with principal_scope(env.principal):
        for node in few + many:
            text = " ".join(f"{node}w{index % distinct}" for index in range(words))
            builder.add_node("resource", "Document", node, {"title": text}, pack_id="alpha")
    lengths = [row[0] for row in env.conn.execute(f"SELECT dl FROM {bm25.DOCS} WHERE node_id LIKE 'n_'")]
    assert len(lengths) == 5 and all((length > 4096) is (words > 4096) for length in lengths)
    fixed = 2 if certified else 3
    if path == "checked":
        # 배치도 노드만큼 늘린다. 배치의 대조는 색인을 훑지 않는다.
        want, few_batches, many_batches = [1, fixed], len(few), len(many)
    else:
        want, few_batches, many_batches = [1, fixed + 2], 1, 1
    assert _vocab_reads(env, tmp_path, "few", few, certified=certified, batches=few_batches) == want
    assert _vocab_reads(env, tmp_path, "many", many, certified=certified, batches=many_batches) == want
