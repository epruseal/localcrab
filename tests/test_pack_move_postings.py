"""#924: 팩 이동이 색인과 문서의 불일치를 계속 거부하고, 노드 수에 비례해 어휘 전체를 읽지 않는다."""
from __future__ import annotations

import re

import pytest

from opencrab.auth import principal_scope
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack.move import MoveConflictError
from opencrab.stores import _fts_rowid_guard as guard
from opencrab.stores import _node_bm25_sqlite as bm25
from tests.test_pack_move import _apply, _plan
from tests.test_pack_move import env as env  # noqa: F401

_VOCAB_READ = re.compile(rf"FROM\s+(?:main\.)?{bm25.VINST}\s+(?!WHERE term=)", re.IGNORECASE)
_KINDS = ["extra", "missing", "order"]


def _terms(conn, doc_key):
    return [row[0] for row in conn.execute(
        f"SELECT term FROM {bm25.VINST} WHERE doc=? ORDER BY offset", (doc_key,))]


def _corrupt(conn, node_id, kind):
    """매핑과 문서는 그대로 두고 색인의 토큰 열만 바꾼다."""
    doc_key = conn.execute(f"SELECT doc_key FROM {bm25.DOCS} WHERE node_id=?", (node_id,)).fetchone()[0]
    terms = _terms(conn, doc_key)
    changed = {"extra": [*terms, "stray"], "missing": terms[:-1], "order": terms[::-1]}[kind]
    assert changed != terms
    conn.execute(f"DELETE FROM {bm25.FTS} WHERE rowid=?", (doc_key,))
    conn.execute(f"INSERT INTO {bm25.FTS}(rowid,tokens) VALUES (?,?)", (doc_key, " ".join(changed)))


def _packs(env):
    return dict(env.conn.execute(f"SELECT node_id,pack_id FROM {bm25.DOCS} WHERE node_id IN ('a','z')").fetchall())


@pytest.mark.parametrize("kind", _KINDS)
def test_plan_refuses_a_different_index(env, kind):
    with env.shared.unit_of_work() as conn:
        _corrupt(conn, "z", kind)
    with pytest.raises(MoveConflictError, match="bm25_mapping_content"):
        _plan(env)


@pytest.mark.parametrize("kind", _KINDS)
def test_first_batch_refuses_a_later_node_before_any_write(env, kind):
    """앞 배치를 쓰기 전에 뒤 배치 노드의 불일치를 거부한다."""
    plan = _plan(env)
    assert len(plan["batches"]) == 2
    with env.shared.unit_of_work() as conn:
        _corrupt(conn, "z", kind)
    with pytest.raises(MoveConflictError, match="bm25_mapping_content"):
        _apply(env, plan)
    assert _packs(env) == {"a": "alpha", "z": "alpha"}


@pytest.mark.parametrize("node_id", ["a", "z"])
def test_change_between_batches_stops_the_next_batch(env, node_id):
    """끝난 노드와 남은 노드 모두 다음 배치가 쓰기 전에 거부한다."""
    plan = _plan(env)

    def change(index):
        if index == 0:
            with env.shared.unit_of_work() as conn:
                _corrupt(conn, node_id, "order")

    with pytest.raises(MoveConflictError, match="bm25_mapping_content"):
        _apply(env, plan, after_batch=change)
    assert sorted(_packs(env).values()) == ["alpha", "destination-long"]


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("certified", [True, False])
def test_wrong_reindex_rolls_back_its_batch(env, monkeypatch, kind, certified):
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


def _vocab_reads(env, tmp_path, tag, ids, *, certified):
    """노드마다 한 배치로 옮기고 (계획, 적용)의 어휘 전체 읽기 수를 센다."""
    with env.shared.unit_of_work() as conn:
        guard.acquire(conn, bm25.FTS, f"main.{bm25.VINST}")
        if not certified:
            conn.execute(f"DELETE FROM {bm25.FTS}_data WHERE id=?", (guard._MARK_ID,))
    seen, counts = [], []
    env.conn.set_trace_callback(seen.append)
    try:
        plan = env.mover.plan("alpha", "destination-long", node_ids=ids, batch_rows=1)
        counts.append(sum(1 for sql in seen if _VOCAB_READ.search(sql)))
        seen.clear()
        result = env.mover.apply(plan, manifest=tmp_path / f"{tag}.json", backup_to=env.backup)
        counts.append(sum(1 for sql in seen if _VOCAB_READ.search(sql)))
    finally:
        env.conn.set_trace_callback(None)
    assert result["verified"] and result["batches"]["count"] == len(ids)
    return counts


@pytest.mark.parametrize("words", [5, 9000])
@pytest.mark.parametrize("certified", [True, False])
def test_vocabulary_reads_do_not_grow_with_the_nodes(env, tmp_path, words, certified):
    """계획과 마지막 snapshot이 한 번씩 읽는다. 인증이 없으면 첫 배치가 한 번 더 읽어 만든다."""
    builder = OntologyBuilder(env.graph, env.docs, env.sql, vec=env.vec)
    few, many = ["n0"], ["n1", "n2", "n3", "n4"]
    with principal_scope(env.principal):
        for node in few + many:
            text = " ".join(f"{node}w{index}" if index % 2 else "common" for index in range(words))
            builder.add_node("resource", "Document", node, {"title": text}, pack_id="alpha")
    lengths = [row[0] for row in env.conn.execute(f"SELECT dl FROM {bm25.DOCS} WHERE node_id LIKE 'n_'")]
    assert len(lengths) == 5 and all((length > 8192) is (words > 8192) for length in lengths)
    want = [1, 1 if certified else 2]
    assert _vocab_reads(env, tmp_path, "few", few, certified=certified) == want
    assert _vocab_reads(env, tmp_path, "many", many, certified=certified) == want
