"""완료한 `delete_pack`의 저널 정리와 같은 팩의 재삭제를 검증한다(#682).

다섯 파일과 PG 경로는 정상 종료하면서 네 축을 모두 `done`으로 둔 호출만 저널을
지운다. 진입에서 읽은 저널은 축 상태와 관계없이 명시 확인 계약(#327)을 따른다.
단일 SQLite 공개 원자 경로는 외부 저널을 만들지 않는다.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.pack import delete_journal
from opencrab.pack.load import delete_pack
from opencrab.pack.ownership import create_pack, get_pack
from tests.test_delete_pack_journal import (  # noqa: F401 -- 픽스처 재사용
    _delete,
    _live_node_ids,
    _registry,
    _seed_pack,
    _ShapedButUnavailable,
    live,
    pack_sql,
)
from tests.test_pack_load import _NoVec
from tests.test_single_file_store import supported_stores as _single_env  # noqa: F401


@pytest.fixture
def stores(live):  # noqa: F811 -- 가져온 픽스처를 이 파일 이름으로 쓴다
    return live


def _all_done_journal(created_at: str) -> dict:
    return {
        "schema": delete_journal.JOURNAL_SCHEMA,
        "pack_identity": {"created_at": created_at},
        "axes": {name: {"done": True, "count": 0} for name in delete_journal.JOURNAL_AXES},
    }


class TestCompletedDeleteClearsJournal:
    def test_delete_reload_delete_proceeds_without_resume(self, stores, tmp_path):
        """다섯 파일: 삭제, 재적재, `resume` 없는 재삭제가 진행하고 매번 저널이 없다."""
        graph, docs = stores
        _seed_pack(graph, docs, tmp_path, "p", ["a1", "a2"])
        first = _delete("p", graph, docs, _NoVec(), sql=_registry(tmp_path))
        assert first[0] == 2
        assert delete_journal.load_journal(tmp_path, "p") is None
        _seed_pack(graph, docs, tmp_path, "p", ["a1", "a2"])
        assert _live_node_ids(graph, ["a1", "a2"]) == {"a1", "a2"}
        second = _delete("p", graph, docs, _NoVec(), sql=_registry(tmp_path))
        assert second[0] == 2
        assert _live_node_ids(graph, ["a1", "a2"]) == set()
        assert delete_journal.load_journal(tmp_path, "p") is None

    def test_call_that_leaves_an_axis_not_done_keeps_the_journal(self, stores, tmp_path):
        """가용하지 않은 벡터 백엔드는 벡터 축을 끝내지 못한다. 저널은 남는다."""
        graph, docs = stores
        _seed_pack(graph, docs, tmp_path, "p", ["a1"])
        _delete("p", graph, docs, _ShapedButUnavailable(), sql=_registry(tmp_path))
        journal = delete_journal.load_journal(tmp_path, "p")
        assert journal is not None
        assert journal["axes"]["vectors"]["done"] is False
        assert not delete_journal.is_complete(journal)
        with pytest.raises(delete_journal.DeletePackJournalPending):
            _delete("p", graph, docs, _NoVec(), sql=_registry(tmp_path))

    def test_interrupted_journal_raises_then_resume_completes_and_clears(self, stores, tmp_path):
        """중단 저널: 기본 호출은 무쓰기 Pending, `resume=True` 완주 뒤 저널이 없다."""
        graph, docs = stores
        _seed_pack(graph, docs, tmp_path, "p", ["a1"])
        row = get_pack(_registry(tmp_path), "p")
        journal = _all_done_journal(row["created_at"])
        journal["axes"]["graph_nodes"] = {"done": False, "count": 0}
        delete_journal.save_journal(tmp_path, "p", journal)
        path = delete_journal.journal_path(tmp_path, "p")
        before = path.read_bytes()
        with pytest.raises(delete_journal.DeletePackJournalPending):
            _delete("p", graph, docs, _NoVec(), sql=_registry(tmp_path))
        assert path.read_bytes() == before
        assert _live_node_ids(graph, ["a1"]) == {"a1"}
        _delete("p", graph, docs, _NoVec(), sql=_registry(tmp_path), resume=True)
        assert _live_node_ids(graph, ["a1"]) == set()
        assert delete_journal.load_journal(tmp_path, "p") is None

    def test_complete_journal_left_by_a_crash_before_clear_needs_explicit_resume(
        self, stores, tmp_path
    ):
        """정리 직전 충돌로 남은 완료 저널도 기본 호출은 Pending이다. 재개가 정리한다."""
        graph, docs = stores
        _seed_pack(graph, docs, tmp_path, "p", ["a1"])
        row = get_pack(_registry(tmp_path), "p")
        delete_journal.save_journal(tmp_path, "p", _all_done_journal(row["created_at"]))
        with pytest.raises(delete_journal.DeletePackJournalPending):
            _delete("p", graph, docs, _NoVec(), sql=_registry(tmp_path))
        assert _live_node_ids(graph, ["a1"]) == {"a1"}
        _delete("p", graph, docs, _NoVec(), sql=_registry(tmp_path), resume=True)
        assert _live_node_ids(graph, ["a1"]) == set()
        assert delete_journal.load_journal(tmp_path, "p") is None
        _seed_pack(graph, docs, tmp_path, "p", ["a1"])
        _delete("p", graph, docs, _NoVec(), sql=_registry(tmp_path))
        assert _live_node_ids(graph, ["a1"]) == set()

    def test_all_done_entry_journal_resume_that_ends_not_done_keeps_the_journal(
        self, stores, tmp_path
    ):
        """정리 판정은 진입 저널이 아니라 이번 호출이 끝낸 축으로 한다.

        모든 축이 `done` 인 저널로 진입해도 `resume=True` 가 벡터 축을 끝내지 못하면 저널이 남는다.
        """
        graph, docs = stores
        _seed_pack(graph, docs, tmp_path, "p", ["a1"])
        row = get_pack(_registry(tmp_path), "p")
        delete_journal.save_journal(tmp_path, "p", _all_done_journal(row["created_at"]))
        _delete("p", graph, docs, _ShapedButUnavailable(), sql=_registry(tmp_path), resume=True)
        journal = delete_journal.load_journal(tmp_path, "p")
        assert journal is not None
        assert journal["axes"]["vectors"]["done"] is False
        assert not delete_journal.is_complete(journal)
        assert _live_node_ids(graph, ["a1"]) == {"a1"}

    def test_clear_failure_returns_the_result_and_keeps_the_journal(
        self, stores, tmp_path, monkeypatch, caplog
    ):
        """정리 실패는 커밋된 삭제 결과를 바꾸지 않는다. 저널이 남고 경고를 남긴다."""
        graph, docs = stores
        _seed_pack(graph, docs, tmp_path, "p", ["a1"])
        original = delete_journal.clear_journal

        def _fail(*_args, **_kwargs):
            raise OSError("injected unlink failure")

        monkeypatch.setattr(delete_journal, "clear_journal", _fail)
        with caplog.at_level(logging.WARNING):
            result = _delete("p", graph, docs, _NoVec(), sql=_registry(tmp_path))
        assert result[0] == 1
        assert _live_node_ids(graph, ["a1"]) == set()
        journal = delete_journal.load_journal(tmp_path, "p")
        assert journal is not None and delete_journal.is_complete(journal)
        assert "삭제 저널 정리 실패(p): OSError" in caplog.text
        assert "injected unlink failure" not in caplog.text
        monkeypatch.setattr(delete_journal, "clear_journal", original)
        with pytest.raises(delete_journal.DeletePackJournalPending):
            _delete("p", graph, docs, _NoVec(), sql=_registry(tmp_path))
        _delete("p", graph, docs, _NoVec(), sql=_registry(tmp_path), resume=True)
        assert delete_journal.load_journal(tmp_path, "p") is None

    def test_clear_uses_the_requested_lock_timeout(self, stores, tmp_path, monkeypatch):
        """`delete_pack` 의 `lock_timeout` 이 저널 정리의 잠금 대기 상한으로 간다."""
        graph, docs = stores
        _seed_pack(graph, docs, tmp_path, "p", ["a1"])
        seen = []
        original = delete_journal.clear_journal

        def _record(data_dir, pack_name, **kwargs):
            seen.append(kwargs.get("timeout"))
            return original(data_dir, pack_name, **kwargs)

        monkeypatch.setattr(delete_journal, "clear_journal", _record)
        _delete("p", graph, docs, _NoVec(), sql=_registry(tmp_path), lock_timeout=3.5)
        assert seen == [3.5]
        assert delete_journal.load_journal(tmp_path, "p") is None


class TestIsComplete:
    def test_all_axes_done_is_complete(self):
        assert delete_journal.is_complete(_all_done_journal("t")) is True

    @pytest.mark.parametrize("value", [False, 1, "true", None])
    def test_done_must_be_exactly_true(self, value):
        journal = _all_done_journal("t")
        journal["axes"]["vectors"]["done"] = value
        assert delete_journal.is_complete(journal) is False

    def test_missing_axis_is_not_complete(self):
        journal = _all_done_journal("t")
        del journal["axes"]["graph_nodes"]
        assert delete_journal.is_complete(journal) is False

    @pytest.mark.parametrize("journal", [
        None, [], {}, {"axes": []}, {"axes": {name: True for name in delete_journal.JOURNAL_AXES}},
    ])
    def test_malformed_shape_is_not_complete(self, journal):
        assert delete_journal.is_complete(journal) is False

    def test_schema2_journal_is_not_judged(self):
        journal = {"schema": 2, "pack_id": "p", "operation_id": "a" * 32,
                   "incarnation": "b" * 32, "state": "committed", "result": [0, 0, 0]}
        assert delete_journal.is_complete(journal) is False

    @pytest.mark.parametrize("schema", [True, 1.0, 2, "1", None])
    def test_schema_must_be_exactly_the_integer_one(self, schema):
        """모든 축이 `done` 이어도 `schema` 가 정수 1이 아니면 미완료다."""
        journal = _all_done_journal("t")
        journal["schema"] = schema
        assert delete_journal.is_complete(journal) is False


def test_clear_journal_honours_timeout_when_journal_lock_is_held(tmp_path):
    delete_journal.save_journal(tmp_path, "p", _all_done_journal("t"))
    held = threading.Event()
    release = threading.Event()

    def _holder():
        with delete_journal.journal_lock(tmp_path):
            held.set()
            release.wait(10)

    worker = threading.Thread(target=_holder)
    worker.start()
    try:
        assert held.wait(10)
        with pytest.raises(TimeoutError):
            delete_journal.clear_journal(tmp_path, "p", timeout=0.2)
        assert delete_journal.journal_path(tmp_path, "p").exists()
    finally:
        release.set()
        worker.join(10)


def test_multifile_backup_copies_journal_directory_under_journal_lock(tmp_path, monkeypatch):
    """다섯 파일 백업의 저널 디렉터리 복사 중에는 저널 정리가 잠금을 얻지 못한다."""
    from opencrab.stores import backup as bk
    from tests.test_backup_consistency import _make_db, _Settings

    data = tmp_path / "data"
    data.mkdir()
    for name in ("opencrab.db", "graph.db", "doc_store.db", "billing.db", "vectors.db"):
        _make_db(data / name, rows=1)
    delete_journal.save_journal(data, "p", _all_done_journal("t"))
    outcomes = []
    original = bk._copy_directory

    def _probe(source, destination):
        if Path(source).name == "delete-pack-journals":
            result = {}

            def _try_clear():
                try:
                    delete_journal.clear_journal(data, "p", timeout=0.2)
                    result["cleared"] = True
                except TimeoutError:
                    result["cleared"] = False

            worker = threading.Thread(target=_try_clear)
            worker.start()
            worker.join(10)
            outcomes.append(result.get("cleared"))
        return original(source, destination)

    monkeypatch.setattr(bk, "_copy_directory", _probe)
    bk.backup_data_dir(data, settings=_Settings())
    assert outcomes == [False]
    assert delete_journal.journal_path(data, "p").exists()


def test_single_sqlite_delete_reload_delete_succeeds(_single_env):  # noqa: F811
    """단일 SQLite 원자 경로: 재등록과 재적재 뒤 재삭제가 진행하고 외부 저널이 없다."""
    from opencrab.stores.sql_store import SQLStore

    path, shared, graph, docs, vec = _single_env
    sql = SQLStore(f"sqlite:///{path}", shared=shared)
    owner = create_user(sql, "owner", is_local=True)
    principal = Principal(user_id=owner, is_local=True, disabled=False)
    root = str(Path(path).resolve().parent)
    try:
        for _round in range(2):
            create_pack(sql, owner, "p")
            with shared.unit_of_work():
                shared.validate_pack_writes({"p": shared.pack_incarnation("p")})
                graph.upsert_node("Thing", "n", {"pack_id": "p"}, "evidence")
                docs.upsert_node_doc("evidence", "Thing", "n", {"pack_id": "p"})
                docs.upsert_source("s", "text", {"pack_id": "p"})
                vec.upsert_texts(["text"], [{"pack_id": "p"}], ["s"])
            with principal_scope(principal):
                assert delete_pack("p", graph, docs, vec, sql=sql) == (1, 1, 1)
            assert not delete_journal.journal_path(root, "p").exists()
    finally:
        sql.close()
