"""벡터 삭제가 다른 팩의 슬롯을 지우지 않는다 (#307).

벡터 슬롯의 키는 ``node_id`` 하나다. 그래서 우리 팩의 청크 원본과 id가 같은 슬롯을 다른 팩이 가질 수 있다.
앞부분은 저장소의 ``delete(ids, pack_id=...)``, 뒷부분은 그것을 부르는 증분 마감이다. PostgreSQL의 마감은
``tests/test_finalize_pg.py``가 본다.
"""

from __future__ import annotations

import pytest

from tests.test_finalize_result import _fail_when
from tests.test_pack_load_r22_finalize_protect import (
    _LAYOUTS,
    _finalize,
    _live,
    _source_ids,
    _vector_ids,
)
from tests.test_single_incremental_load import (
    _FIRST,
    OTHER,
    PACK,
    _connection,
    _Env,
    _seed_write,
)
from tests.test_vector_slot_ownership import store  # noqa: F401 -- 두 저장소의 fixture

# ───────────────────── 저장소 ─────────────────────


def _put_null(target, ident):
    """주인 열이 NULL인 행이다. 바깥에서 쓴 행에만 생긴다."""
    if target.backend_name == "pg":
        from sqlalchemy import text

        target.upsert_texts(["주인 없음"], [{"pack_id": ""}], [ident])
        with target._engine.begin() as conn:
            conn.execute(text(f"UPDATE {target._table} SET pack_id = NULL WHERE node_id = :i"), {"i": ident})
        return
    params = list(target._insert_params(ident, "주인 없음", {"pack_id": ""}, target._embed(["주인 없음"])[0]))
    params[1] = None
    with target._tx() as conn:
        conn.execute(target._insert_sql(), tuple(params))


@pytest.fixture
def slots(store):  # noqa: F811
    store.upsert_texts(["A", "B", "빈 값"], [{"pack_id": "A"}, {"pack_id": "B"}, {"pack_id": ""}], ["a", "b", "free"])
    _put_null(store, "null")
    return store


def _present(target):
    return {ident for ident in ("a", "b", "free", "null") if target.get_by_id(ident) is not None}


def test_a_scoped_delete_skips_the_slots_of_other_packs(slots):
    assert slots.delete(["a", "b", "free", "null", "없는 id"], pack_id="A") == 3
    assert _present(slots) == {"b"}
    assert slots.get_by_id("b")["document"] == "B"
    assert slots.delete(["b"], pack_id="A") == 0
    assert slots.delete([], pack_id="A") == 0
    assert slots.delete(["b"], pack_id="B") == 1


def test_a_delete_without_a_pack_ignores_the_owner(slots):
    assert slots.delete(["a", "b", "free", "null", "없는 id"]) == 4
    assert _present(slots) == set()


def test_the_statement_keeps_a_foreign_row_that_the_first_check_missed(slots, monkeypatch):
    """먼저 읽은 뒤 주인이 바뀐 것과 같다. pgvector는 먼저 읽지 않으므로 문장의 조건만 있다."""
    monkeypatch.setattr(slots, "_slot_owners", lambda _conn, ids: dict.fromkeys(ids, "A"))
    assert slots.delete(["a", "b"], pack_id="A") == 1
    assert _present(slots) == {"b", "free", "null"}


def test_add_texts_cannot_take_a_slot_that_exists(slots):
    """`add_texts`에는 소유 검사가 없다. 이미 있는 id는 기본키가 거부한다."""
    for ident in ("b", "free"):
        with pytest.raises(Exception, match="(?i)unique"):
            slots.add_texts(["빼앗기"], [{"pack_id": "A"}], [ident])
    assert slots.get_by_id("b")["document"] == "B"
    assert slots.get_by_id("free")["document"] == "빈 값"


# ───────────────────── 증분 마감 ─────────────────────


@pytest.fixture(params=_LAYOUTS)
def env(request, tmp_path, monkeypatch):
    env = _Env(request.param, tmp_path / request.param, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        yield env
    finally:
        env.close()


def _give_slot(env, ident, owner=OTHER):
    """`ident`의 벡터 슬롯을 `owner`에게 옮긴다. 우리 청크 원본은 그대로 남는다."""
    _seed_write(env, lambda: env.vec.delete([ident]))

    def write():
        env.vec.upsert_texts([f"{ident}의 새 주인"], [{"pack_id": owner}], [ident])

    if env.shared is None:
        return write()
    from opencrab.stores.sql_store import shared_write_unit

    with shared_write_unit(env.sql):
        env.shared.validate_pack_writes({owner: env.shared.pack_incarnation(owner)})
        env.shared._uow.requested_pack = owner
        return write()


def _without(env, live, chunks):
    return _finalize(env, live, set(live["nodes"]), set(live["chunks"]) - set(chunks))


@pytest.mark.parametrize("when", ["before", "after"])
def test_finalize_keeps_a_foreign_slot_and_still_removes_our_source(env, when):
    """슬롯의 주인이 스냅숏 앞에서 바뀐 경우와 뒤에서 바뀐 경우다."""
    live = _live(env)
    _give_slot(env, "c8")
    if when == "before":
        live = _live(env)
    assert ("c8" in live["vec_ids"]) is (when == "after") and "c8" in live["chunks"], "전제"
    res = _without(env, live, {"c7", "c8"})
    assert "c8" in _vector_ids(env, OTHER)
    assert "c7" not in _vector_ids(env)
    assert not {"c7", "c8"} & _source_ids(env)
    assert (res["chunk_del"], res["delete_failed"], res["delete_deferred"]) == (2, 0, 0), res


def test_finalize_keeps_an_orphan_slot_that_changed_its_owner(env):
    """고아 후보는 스냅숏에서 정한다. 원본도 그래프 행도 없는 슬롯을 그 뒤 다른 팩이 가져갔다."""
    for ident in ("ghost1", "ghost2"):
        _give_slot(env, ident, PACK)
    live = _live(env)
    _give_slot(env, "ghost1")
    res = _without(env, live, ())
    assert "ghost1" in _vector_ids(env, OTHER) and "ghost2" not in _vector_ids(env)
    assert (res["vec_orphan_del"], res["delete_failed"]) == (1, 0), res


def test_a_foreign_slot_does_not_make_the_batch_fail(tmp_path, monkeypatch):
    """단일 모드의 배치가 남의 슬롯 때문에 실패하면 배치의 모든 id를 한 건씩 다시 지운다. 결과는 같고 느리다."""
    env = _Env("single", tmp_path / "single", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _give_slot(env, "c8")
        live = _live(env)
        real, calls = env.vec.delete, []

        def record(ids, **kwargs):
            calls.append((sorted(ids), kwargs))
            return real(ids, **kwargs)

        monkeypatch.setattr(env.vec, "delete", record)
        _without(env, live, {"c7", "c8"})
        # c7은 우리 슬롯이라 고아 정리도 먼저 지운다.
        assert calls == [(["c7"], {"pack_id": PACK}), (["c7", "c8"], {"pack_id": PACK})]
    finally:
        env.close()


def test_a_batch_of_only_foreign_slots_does_not_read_the_whole_table(tmp_path, monkeypatch):
    """빈 목록의 소유 조회는 벡터 표 전체를 훑는다(#643)."""
    env = _Env("single", tmp_path / "single", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _give_slot(env, "c8")
        live, real, seen = _live(env), env.vec._slot_owners, []

        def record(conn, ids):
            seen.append(list(ids))
            return real(conn, ids)

        monkeypatch.setattr(env.vec, "_slot_owners", record)
        assert _without(env, live, {"c8"})["chunk_del"] == 1
        assert ["c8"] in seen and [] not in seen, seen
    finally:
        env.close()


@pytest.mark.parametrize("owner", ["", None])
def test_a_single_write_unit_still_refuses_an_unowned_slot(tmp_path, monkeypatch, owner):
    env = _Env("single", tmp_path / "single", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        with _connection(env.paths["vec"]) as conn:
            row = conn.execute("SELECT embedding, document, metadata FROM vectors_kure WHERE node_id = 'c8'").fetchone()
            conn.execute("DELETE FROM vectors_kure WHERE node_id = 'c8'")
            conn.execute("INSERT INTO vectors_kure (node_id, pack_id, embedding, document, metadata) "
                         "VALUES (?, ?, ?, ?, ?)", ("c8", owner, *row))
            conn.commit()
        with pytest.raises(RuntimeError):
            _seed_write(env, lambda: env.vec.delete(["c7", "c8"], pack_id=PACK))
        assert env.vec.get_by_id("c7") is not None
        res = _without(env, _live(env), {"c7", "c8"})
        assert (res["chunk_del"], res["delete_failed"], res["delete_deferred"]) == (1, 1, 1), res
        assert env.vec.get_by_id("c8") is not None and "c8" in _source_ids(env)
    finally:
        env.close()


def test_a_retry_one_by_one_keeps_a_foreign_slot(tmp_path, monkeypatch):
    """단일 모드는 실패한 배치를 한 건씩 다시 지운다. 그때도 남의 슬롯은 남는다."""
    env = _Env("single", tmp_path / "single", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _give_slot(env, "c8")
        live = _live(env)
        _fail_when(monkeypatch, env.vec, "delete", lambda a: len(a[0]) > 1)
        res = _without(env, live, {"c7", "c8"})
        assert "c8" in _vector_ids(env, OTHER) and "c7" not in _vector_ids(env)
        assert not {"c7", "c8"} & _source_ids(env)
        assert (res["chunk_del"], res["delete_failed"]) == (2, 0), res
    finally:
        env.close()


def test_finalize_removes_an_unowned_slot_of_our_source(tmp_path, monkeypatch):
    """남기면 원본 없는 벡터가 된다. 단일 모드의 쓰기 단위는 주인 없는 벡터를 받지 않는다."""
    env = _Env("five", tmp_path / "five", monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        _give_slot(env, "c8", "")
        res = _without(env, _live(env), {"c8"})
        assert env.vec.get_by_id("c8") is None and "c8" not in _source_ids(env)
        assert (res["chunk_del"], res["delete_failed"]) == (1, 0), res
    finally:
        env.close()
