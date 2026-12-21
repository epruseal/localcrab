"""SQLite 혼합 검색 해석의 불완전 설치와 어긋난 결합 판정(#893, #882와 같은 기준).

판본 행이 있는데 설치가 완료 상태가 아니거나 저장소들이 한 공유 파일이 아니면 ``version_read_unavailable``이다.
판본 행이 없으면 판본 저장소가 아니다(#810 H-T11). 합성 자료만 쓴다.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi import HTTPException

from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.versions import read_tx, search
from opencrab.versions.coords import ReadError
from tests._version_env import PACK, batch, law_item
from tests._version_search_env import SearchEnv

pytestmark = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                                reason="FTS5 contentless_delete needs SQLite 3.43 or newer")


def recorded(tmp_path, monkeypatch, name: str) -> SearchEnv:
    """판본 하나를 기록한 단일 파일 판본 저장소."""
    e = SearchEnv(tmp_path / name, monkeypatch)
    e.seed_node("plain:0", props={"summary": "omega plain words"})
    e.record(batch(law_item("law:I:1", "a", body="zz-near omega versioned words", valid_from="2025-01-01")))
    return e


def plain(tmp_path, monkeypatch, name: str, *, install: bool = False) -> SearchEnv:
    """판본 행이 없는 단일 파일. ``install``이면 판본 표를 설치만 한다."""
    e = SearchEnv(tmp_path / name, monkeypatch, install=install)
    e.seed_node("plain:0", props={"summary": "omega plain words"})
    return e


def break_install(e: SearchEnv, how: str) -> None:
    """판본 표를 불완전하게 만든다. 판본 행은 남긴다.

    외래 키 검사를 끈 별도 연결로 지운다. 지운 표를 가리키는 행이 남은 손상 파일을 흉내 낸다.
    """
    conn = sqlite3.connect(str(e.path), isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        if how == "trigger":
            name = conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' "
                                "AND name LIKE 'ver_trg_%' ORDER BY name LIMIT 1").fetchone()[0]
            conn.execute(f'DROP TRIGGER "{name}"')
        elif how in ("versions", "record_clock"):
            conn.execute(f"DROP TABLE {how}")
        else:
            raise AssertionError(how)
    finally:
        conn.close()


def resolve(graph, docs, vec, sql, **args):
    return search.resolve(graph=graph, docs=docs, vec=vec, sql=sql, full_scope={PACK},
                          args=search.normalize_args(args))


def assert_refused(call) -> None:
    with pytest.raises(ReadError) as exc:
        call()
    assert exc.value.error == read_tx.UNAVAILABLE


# -- 단일 파일 결합의 불완전 설치 ----------------------------------------------

@pytest.mark.parametrize("how", ["trigger", "versions", "record_clock"])
def test_incomplete_install_with_version_rows_refuses_without_time_arguments(tmp_path, monkeypatch, how):
    """판본 행이 남은 불완전 설치는 시간 인자가 없어도 조건 없는 검색으로 돌아가지 않는다."""
    e = recorded(tmp_path, monkeypatch, "s")
    try:
        break_install(e, how)
        assert_refused(lambda: resolve(e.graph, e.docs, e.vec, e.sql))
        assert_refused(lambda: resolve(e.graph, e.docs, e.vec, e.sql, valid_at="2026-01-01"))
        resp = e.query("omega", limit=5)
        assert resp["error"] == "version_read_unavailable", resp
        assert e.billing.calls == []
        with pytest.raises(HTTPException) as exc:
            e.rest("omega")
        assert exc.value.detail["error"] == "version_read_unavailable"
        res = e.cli("omega")
        assert res.exit_code == 1 and json.loads(res.stdout)["error"] == "version_read_unavailable", res.stdout
    finally:
        e.close()


def test_installed_store_with_version_rows_still_resolves(tmp_path, monkeypatch):
    """대조군: 같은 자료의 완전한 설치는 지금처럼 시점 판정을 한다."""
    e = recorded(tmp_path, monkeypatch, "s")
    try:
        scope = resolve(e.graph, e.docs, e.vec, e.sql)
        assert scope is not None and scope.present
        assert "error" not in e.query("omega", limit=5)
    finally:
        e.close()


@pytest.mark.parametrize("install", [False, True], ids=["absent", "partial"])
def test_store_without_version_rows_is_not_a_version_store(tmp_path, monkeypatch, install):
    """판본 행이 없는 ``absent``와 ``partial``은 지금처럼 판본 저장소가 아니다. 시간 인자만 거부한다."""
    e = plain(tmp_path, monkeypatch, "s", install=install)
    try:
        if install:
            break_install(e, "trigger")
        assert resolve(e.graph, e.docs, e.vec, e.sql) is None
        assert_refused(lambda: resolve(e.graph, e.docs, e.vec, e.sql, valid_at="2026-01-01"))
        assert "error" not in e.query("omega", limit=5)
    finally:
        e.close()


# -- 결합이 어긋난 SQLite 배치 -------------------------------------------------

def test_partly_shared_layout_with_version_rows_refuses(tmp_path, monkeypatch):
    """일부 저장소만 공유 파일을 쓰는 배치에서 그 공유 파일에 판본 행이 있으면 거부한다."""
    e = recorded(tmp_path, monkeypatch, "s")
    own = LocalGraphStore(str(tmp_path / "own-graph.db"))
    try:
        assert read_tx._single_shared(own, e.docs, e.vec, e.sql) is None
        assert_refused(lambda: resolve(own, e.docs, e.vec, e.sql))
        assert_refused(lambda: resolve(own, e.docs, e.vec, e.sql, valid_at="2026-01-01"))
    finally:
        own.close()
        e.close()


def test_layout_of_two_shared_files_refuses_when_only_the_second_has_version_rows(tmp_path, monkeypatch):
    """서로 다른 공유 파일 둘: 앞 저장소들의 파일에는 판본 행이 없고 마지막 저장소의 파일에만 있어도 거부한다."""
    a = plain(tmp_path, monkeypatch, "a", install=True)
    b = recorded(tmp_path, monkeypatch, "b")
    try:
        assert read_tx._single_shared(a.graph, a.docs, a.vec, b.sql) is None
        assert_refused(lambda: resolve(a.graph, a.docs, a.vec, b.sql))
    finally:
        a.close()
        b.close()


def test_mixed_layout_refuses_when_only_the_graph_file_has_version_rows(tmp_path, monkeypatch):
    """판본 행이 등록부가 아닌 저장소들의 공유 파일에만 있어도 거부한다. 등록부 파일만 보는 구현을 막는다."""
    a = plain(tmp_path, monkeypatch, "a", install=True)
    b = recorded(tmp_path, monkeypatch, "b")
    try:
        assert_refused(lambda: resolve(b.graph, b.docs, b.vec, a.sql))
    finally:
        a.close()
        b.close()


def test_mixed_layout_with_a_closed_shared_file_refuses(tmp_path, monkeypatch):
    """결합이 어긋난 배치에서 닫힌 공유 파일은 판본 행이 없다고 입증할 수 없으므로 거부한다."""
    a = plain(tmp_path, monkeypatch, "a")
    b = plain(tmp_path, monkeypatch, "b")
    try:
        b.close()
        assert_refused(lambda: resolve(b.graph, a.docs, a.vec, a.sql))
    finally:
        a.close()


def test_mixed_layout_without_version_rows_is_not_a_version_store(tmp_path, monkeypatch):
    """대조군: 결합이 어긋나도 공유 파일들에 판본 행이 없으면 지금처럼 판본 저장소가 아니다."""
    a = plain(tmp_path, monkeypatch, "a", install=True)
    b = plain(tmp_path, monkeypatch, "b")
    own = LocalGraphStore(str(tmp_path / "own-graph.db"))
    try:
        assert resolve(a.graph, a.docs, a.vec, b.sql) is None
        assert resolve(own, a.docs, a.vec, a.sql) is None
        assert_refused(lambda: resolve(own, a.docs, a.vec, a.sql, valid_at="2026-01-01"))
    finally:
        own.close()
        a.close()
        b.close()


# -- 판본 표 없는 파일의 해석 비용 ----------------------------------------------

def test_file_without_version_tables_resolves_with_one_catalog_query(tmp_path, monkeypatch):
    """판본 표가 없는 파일은 ``sqlite_master`` 한 건 조회로 끝난다. ``BEGIN``과 새 읽기 연결이 없다."""
    e = plain(tmp_path, monkeypatch, "s")
    try:
        conn = e.shared.connection()
        opened = {"read": 0, "conn": 0}
        cls = type(e.shared)
        real_read, real_new = cls.read_transaction, cls.new_conn

        def spy_read(self):
            opened["read"] += 1
            return real_read(self)

        def spy_new(self, *a, **k):
            opened["conn"] += 1
            return real_new(self, *a, **k)

        monkeypatch.setattr(cls, "read_transaction", spy_read)
        monkeypatch.setattr(cls, "new_conn", spy_new)
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        try:
            assert resolve(e.graph, e.docs, e.vec, e.sql) is None
        finally:
            conn.set_trace_callback(None)
        assert len(statements) == 1 and "sqlite_master" in statements[0], statements
        assert opened == {"read": 0, "conn": 0}
        assert not conn.in_transaction
    finally:
        e.close()
