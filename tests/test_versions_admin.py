"""판본 운영 명령 시험(#845, #811 V1): install, verify, rotate-epoch와 복원 S2b.

시험 사례 번호는 ``docs/issue-811-time-migration.md`` 14.1절이다. 인가 root는 합성 자료만 쓴다.
PostgreSQL 항목(I-T17 전부, I-T16과 I-T19와 I-T25의 PostgreSQL 부분)은 #847이 맡는다.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from datetime import timedelta, tzinfo
from pathlib import Path
from types import SimpleNamespace

import pytest

from opencrab.versions import admin
from tests import _version_read_cases as cases
from tests._document_indexes import NAMES, present
from tests._version_env import OTHER, PACK, batch, law_item
from tests._versions_admin_env import AdminWorld
from tests.test_factory_single_file import _DIM, _write_ledger_state
from tests.test_factory_single_file import (
    _fresh_single_registry as single_registry,  # noqa: F401  (autouse 고정물)
)
from tests.test_single_backup import _backup, _leave_wal_frames
from tests.test_single_restore import _HOLD_CODE, _restore, _snapshot, _temps

_REPO = Path(__file__).resolve().parents[1]


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _nosync() -> None:
    return None


@pytest.fixture
def world(tmp_path, monkeypatch) -> AdminWorld:
    w = AdminWorld(tmp_path, monkeypatch)
    yield w
    w.close()


def _installed(world: AdminWorld) -> AdminWorld:
    out = admin.install_apply(world.settings)
    assert out["result"] == "installed", out
    world.create_packs(PACK, OTHER)
    return world


def _unit_data(world: AdminWorld) -> str:
    """결과 단위 하나와 그 정정. 정정 전 상태는 닫힌 상태이고 근거가 있다. 판본 id를 돌려준다."""
    first = world.record(batch(law_item("law:U:1", "u", valid_from="2026-03-01", body="unit body 가나다",
                                        evidence=[{"purpose": "basis", "ordinal": 0}])))
    assert first["items"][0]["result"] == "recorded", first
    vid = first["items"][0]["version_id"]
    world.open()
    try:
        expected = cases.expected(world, vid)
    finally:
        world.close()
    fixed = world.record(batch(law_item("law:U:1", "u", valid_from="2026-03-01", body="unit body 가나다 고침",
                                        chunks=["둘째 조각"], expected=expected,
                                        evidence=[{"purpose": "basis", "ordinal": 0},
                                                  {"purpose": "basis", "ordinal": 1}])))
    assert "error" not in fixed["items"][0], fixed
    assert world.scalar("SELECT count(*) FROM version_states WHERE version_id = ?", (vid,)) == 2
    return vid


def _rich_data(world: AdminWorld) -> None:
    """#809 계약 6.3절의 행 종류 전부(결과 단위, 단위 근거, 후보, 후보 근거, 엣지)와 관할 둘."""
    world.open()
    try:
        cases.expand_case(world, _nosync)
    finally:
        world.close()
    _unit_data(world)


def _verify(world: AdminWorld, **kw) -> dict:
    out = admin.verify_store(world.settings, **kw)
    assert out["ok"], json.dumps(out, ensure_ascii=False)[:3000]
    return out


# ---------------------------------------------------------------------------
# 설치(I-T16의 SQLite 부분)
# ---------------------------------------------------------------------------


def test_install_plan_writes_nothing_then_apply_installs(world):
    before = _sha(world.db)
    plan = admin.install_plan(world.settings)
    assert plan["schema_state"] == "absent"
    assert plan["blocked"] == []
    assert plan["objects_to_create"] == plan["objects_expected"] > 0
    assert plan["objects_present"] == 0
    assert plan["columns_to_add"] == ["packs.member_gen"]
    assert plan["tables_to_add"] == ["version_loader_builds"]
    assert _sha(world.db) == before
    out = admin.install_apply(world.settings)
    assert out["result"] == "installed"
    assert out["columns_added"] == ["packs.member_gen"]
    assert out["tables_added"] == ["version_loader_builds"]
    assert world.scalar("SELECT count(*) FROM pragma_table_info('packs') WHERE name = 'member_gen'") == 1
    assert out["last_seq"] == 0
    assert world.scalar("SELECT count(*) FROM record_tx WHERE seq = 0") == 1
    assert len(world.epoch()) == 32
    world.create_packs(PACK, OTHER)
    rec = world.record(batch(law_item()))
    assert rec["items"][0]["result"] == "recorded", rec
    report = _verify(world)
    assert report["schema_state"] == "installed"
    assert report["record_line"]["last_seq"] == 1
    assert report["digest"]["tables"]["versions"]["rows"] == 1


def test_it16_reserved_row_id_refuses_and_creates_nothing(world):
    world.create_packs(PACK)
    world.open()
    try:
        world.seed_node("ver:stray")
    finally:
        world.close()
    plan = admin.install_plan(world.settings)
    assert plan["blocked"] == ["reserved_ids_present"]
    reserved = plan["reserved"]
    assert reserved["row_ids"]["graph_nodes.node_id"] == 1 and reserved["row_ids"]["doc_nodes.node_id"] == 1
    assert reserved["row_ids_by_pack"][PACK] == 2  # graph_nodes와 doc_nodes의 pack_id 속성
    assert reserved["row_ids_total"] == sum(reserved["row_ids"].values()) >= 2
    before = _sha(world.db)
    with pytest.raises(admin.AdminError) as caught:
        admin.install_apply(world.settings)
    assert caught.value.error == "reserved_ids_present"
    assert caught.value.payload()["reserved"] == reserved
    assert _sha(world.db) == before
    assert world.scalar("SELECT count(*) FROM sqlite_master WHERE name IN ('record_clock', 'versions')") == 0


def test_it16_reserved_metadata_value_is_reported_and_install_proceeds(world):
    # 지금 쓰기 경로는 이런 속성을 받지 않는다. 6.1절이 겨냥하는 것은 그 검사 전에 들어온 옛 자료다.
    conn = sqlite3.connect(str(world.db))
    try:
        for table in ("graph_nodes", "doc_nodes"):
            cur = conn.execute(f"UPDATE {table} SET properties = json_set(properties, '$.node_id', 'vrev:looks') "  # noqa: S608
                               "WHERE node_id = 'n1'")
            assert cur.rowcount == 1
        conn.commit()
    finally:
        conn.close()
    plan = admin.install_plan(world.settings)
    assert plan["blocked"] == []
    assert plan["reserved"]["row_ids_total"] == 0
    assert plan["reserved"]["metadata_by_pack"] == {world.built.pack_id: 2}  # graph_nodes와 doc_nodes의 속성
    out = admin.install_apply(world.settings)
    assert out["result"] == "installed"
    assert out["reserved"]["metadata_total"] == 2


def test_it16_second_apply_changes_nothing_and_ignores_owned_rows(world):
    _installed(world)
    _unit_data(world)
    assert not os.path.exists(f"{world.db}-wal") or os.path.getsize(f"{world.db}-wal") == 0
    before = _sha(world.db)
    plan = admin.install_plan(world.settings)
    assert plan["schema_state"] == "installed" and plan["blocked"] == [] and plan["objects_to_create"] == 0
    assert plan["columns_to_add"] == []
    out = admin.install_apply(world.settings)
    assert out["result"] == "already_installed"
    assert out["columns_added"] == []
    assert out["reserved"]["row_ids_total"] == 0  # 판본 소유 행(vrev:, 논리 대상)은 세지 않는다
    assert _sha(world.db) == before


def test_installed_file_without_member_gen_is_planned_and_completed(world):
    """판본 표가 #843 전에 생긴 파일. 계획은 더할 열을 보이고, apply는 그 열을 더하고 completed를 낸다."""
    _installed(world)
    conn = sqlite3.connect(str(world.db))
    try:
        conn.execute("ALTER TABLE packs DROP COLUMN member_gen")
        conn.commit()
    finally:
        conn.close()
    has_gen = "SELECT count(*) FROM pragma_table_info('packs') WHERE name = 'member_gen'"
    assert world.scalar(has_gen) == 0
    before = _sha(world.db)
    plan = admin.install_plan(world.settings)
    assert (plan["schema_state"], plan["blocked"], plan["objects_to_create"]) == ("installed", [], 0)
    assert plan["columns_to_add"] == ["packs.member_gen"]
    assert _sha(world.db) == before
    out = admin.install_apply(world.settings)
    assert (out["result"], out["columns_added"]) == ("completed", ["packs.member_gen"])
    assert world.scalar(has_gen) == 1
    assert world.scalar("SELECT count(*) FROM packs WHERE member_gen <> 0") == 0
    # 열이 채워진 뒤의 재실행은 쓰지 않는다.
    after = _sha(world.db)
    assert admin.install_plan(world.settings)["columns_to_add"] == []
    again = admin.install_apply(world.settings)
    assert (again["result"], again["columns_added"]) == ("already_installed", [])
    assert _sha(world.db) == after


def test_cli_record_opens_authorized_stores_and_uses_local_principal(world, monkeypatch):
    """시험 저장소를 직접 넘기지 않고 CLI가 인가 root에서 저장소와 사용자를 찾게 한다."""
    from click.testing import CliRunner

    from opencrab import cli, config

    _installed(world)
    monkeypatch.setattr(config, "get_settings", lambda: world.settings)
    result = CliRunner().invoke(cli.main, ["versions", "record", "--input", "-"],
                                input=json.dumps(batch(law_item())))
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["items"][0]["result"] == "recorded"
    assert world.scalar("SELECT recorded_by FROM record_tx WHERE seq = 1 AND channel = 'cli'") == world.user_id


def test_installed_file_without_loader_table_stays_installed_and_install_adds_it(world):
    """적재 기록 표(#848)가 생기기 전의 설치 파일. 판정은 설치됨이고 계획은 더할 표를 보인다. apply가 표를
    만들고 completed를 낸다. 재실행은 쓰지 않는다."""
    from opencrab.versions import schema as vschema

    _installed(world)
    _unit_data(world)
    baseline = _verify(world)
    conn = sqlite3.connect(str(world.db))
    try:
        conn.execute(f"DROP TABLE {vschema.LOADER_TABLE}")
        conn.commit()
    finally:
        conn.close()
    before = _sha(world.db)
    plan = admin.install_plan(world.settings)
    assert (plan["schema_state"], plan["blocked"], plan["objects_to_create"]) == ("installed", [], 0)
    assert plan["tables_to_add"] == [vschema.LOADER_TABLE] and plan["columns_to_add"] == []
    assert _sha(world.db) == before
    out = admin.install_apply(world.settings)
    assert (out["result"], out["tables_added"], out["columns_added"]) == ("completed", [vschema.LOADER_TABLE], [])
    assert world.scalar(f"SELECT count(*) FROM sqlite_master WHERE name = '{vschema.LOADER_TABLE}'") == 1
    checked = _verify(world)
    assert checked["record_line"] == baseline["record_line"]
    assert checked["digest"] == baseline["digest"]
    after = _sha(world.db)
    assert admin.install_plan(world.settings)["tables_to_add"] == []
    again = admin.install_apply(world.settings)
    assert (again["result"], again["tables_added"]) == ("already_installed", [])
    assert _sha(world.db) == after


def test_loader_table_with_another_definition_is_refused(world):
    from opencrab.versions import schema as vschema

    _installed(world)
    conn = sqlite3.connect(str(world.db))
    try:
        conn.execute(f"DROP TABLE {vschema.LOADER_TABLE}")
        conn.execute(f"CREATE TABLE {vschema.LOADER_TABLE} (pack_id TEXT PRIMARY KEY, build_id TEXT)")
        conn.commit()
    finally:
        conn.close()
    plan = admin.install_plan(world.settings)
    assert plan["blocked"] == ["unexpected_object"] and plan["tables_to_add"] == []
    before = _sha(world.db)
    with pytest.raises(admin.AdminError) as caught:
        admin.install_apply(world.settings)
    assert caught.value.error == "unexpected_object"
    assert _sha(world.db) == before


def _replace_member_gen(world: AdminWorld, column: str) -> None:
    """``packs.member_gen``을 지우고 ``column`` 정의로 다시 더한다. 저장소는 닫혀 있어야 한다."""
    conn = sqlite3.connect(str(world.db))
    try:
        conn.execute("ALTER TABLE packs DROP COLUMN member_gen")
        conn.execute(f"ALTER TABLE packs ADD COLUMN {column}")
        conn.commit()
    finally:
        conn.close()


def _write_layout(world: AdminWorld) -> None:
    """쓰기 배치 대조. 받지 않는 배치이면 ``PackWriteRejectedError``를 낸다."""
    world.open()
    try:
        with world.shared.unit_of_work():
            world.shared.require_write_layout(node_indexes=True, docs=world.docs, graph=world.graph, vec=world.vec)
    finally:
        world.close()


@pytest.mark.parametrize(("column", "found"), [
    ("member_gen INTEGER NOT NULL DEFAULT 0", True),
    ("MEMBER_GEN INTEGER NOT NULL DEFAULT 0", True),
    ("Member_Gen INTEGER", True),
    ("MEMBER_GEN INTEGER AS (0) VIRTUAL", True),  # 생성 열은 table_info에 나오지 않는다
    ("member_gen_x INTEGER", False),
])
def test_has_member_gen_follows_the_sqlite_identifier_rule(column, found):
    """SQLite 열 이름은 ASCII 대소문자를 무시하고, 생성 열도 같은 이름을 차지한다(#866)."""
    from opencrab.versions import schema as vschema

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(f"CREATE TABLE packs (pack_id TEXT PRIMARY KEY, {column})")
        assert vschema.has_member_gen(conn) is found
        if found:
            with pytest.raises(sqlite3.OperationalError, match="duplicate column name"):
                conn.execute(vschema.MEMBER_GEN_DDL)
    finally:
        conn.close()


def test_upper_case_member_gen_is_the_same_column(world):
    """SQLite 열 이름은 ASCII 대소문자를 무시한다(#866). ``MEMBER_GEN``은 ``member_gen``과 같은 열이다."""
    _installed(world)
    _replace_member_gen(world, "MEMBER_GEN INTEGER NOT NULL DEFAULT 0")
    assert world.scalar("SELECT name FROM pragma_table_info('packs') WHERE name = 'member_gen' COLLATE NOCASE") \
        == "MEMBER_GEN"
    before = _sha(world.db)
    plan = admin.install_plan(world.settings)
    assert (plan["schema_state"], plan["blocked"], plan["columns_to_add"]) == ("installed", [], [])
    out = admin.install_apply(world.settings)
    assert (out["result"], out["columns_added"]) == ("already_installed", [])
    assert _sha(world.db) == before
    _write_layout(world)
    rec = world.record(batch(law_item()))
    assert rec["items"][0]["result"] == "recorded", rec
    # 판본 판독도 그 열을 구성 세대로 읽는다.
    from opencrab.versions import read_tx

    world.open()
    try:
        reader = read_tx.SqliteReader(world.graph, world.conn)
        reader.available()
        assert (reader.incarnation, reader.member_gen) == (True, True)
    finally:
        world.close()


def test_reader_sees_a_generated_member_gen_column(world):
    """판본 판독기도 ``has_member_gen``과 같은 열 판정을 쓴다. 생성 열은 ``table_info``에 나오지 않는다(#866)."""
    from opencrab.versions import read_tx

    _installed(world)
    _replace_member_gen(world, "MEMBER_GEN INTEGER AS (0) VIRTUAL")
    world.open()
    try:
        reader = read_tx.SqliteReader(world.graph, world.conn)
        reader.available()
        assert reader.member_gen is True
    finally:
        world.close()


def test_upper_case_member_gen_keeps_the_packs_digest(world):
    """표 digest는 열 이름의 표기와 무관하다(#866). 대문자 열을 빼고 만들지 않는다."""
    _installed(world)

    def packs_digest() -> dict:
        conn = sqlite3.connect(str(world.db))
        try:
            return admin.digest(conn, None)["tables"]["packs"]
        finally:
            conn.close()

    lower = packs_digest()
    _replace_member_gen(world, "MEMBER_GEN INTEGER NOT NULL DEFAULT 0")
    assert packs_digest() == lower
    # 그 열의 값도 digest에 든다. 양쪽에서 열을 빼는 변이를 잡는다.
    conn = sqlite3.connect(str(world.db))
    try:
        conn.execute("UPDATE packs SET member_gen = member_gen + 1 WHERE pack_id = ?", (PACK,))
        conn.commit()
    finally:
        conn.close()
    assert packs_digest() != lower


_UNSUPPORTED_PACKS = {
    # (더할 열, 설치된 파일에서 원래 member_gen을 지우는가)
    "type": ("member_gen TEXT NOT NULL DEFAULT 0", True),
    "nullable": ("MEMBER_GEN INTEGER", True),
    "generated": ("MEMBER_GEN INTEGER AS (0) VIRTUAL", True),
    "extra": ("extra TEXT", False),
}


@pytest.mark.parametrize("installed", [False, True], ids=["absent", "installed"])
@pytest.mark.parametrize("case", sorted(_UNSUPPORTED_PACKS))
def test_unsupported_packs_layout_is_refused(world, installed, case):
    """쓰기 배치 대조가 받지 않는 ``packs``는 설치도 같은 판정으로 거부한다(#866). 파일을 바꾸지 않는다."""
    column, drop_gen = _UNSUPPORTED_PACKS[case]
    if installed and drop_gen:
        _installed(world)
        _replace_member_gen(world, column)
    else:
        if installed:
            _installed(world)
        conn = sqlite3.connect(str(world.db))
        try:
            conn.execute(f"ALTER TABLE packs ADD COLUMN {column}")
            conn.commit()
        finally:
            conn.close()
    with pytest.raises(Exception, match="unsupported single SQLite object: packs"):
        _write_layout(world)
    before = _sha(world.db)
    plan = admin.install_plan(world.settings)
    assert plan["blocked"] == ["unsupported_layout"]
    assert plan["columns_to_add"] == []
    with pytest.raises(admin.AdminError) as caught:
        admin.install_apply(world.settings)
    assert (caught.value.error, caught.value.rc) == ("unsupported_layout", admin.RC_UNSUPPORTED)
    assert _sha(world.db) == before


def test_it16_partial_schema_is_refused(world):
    _installed(world)
    conn = sqlite3.connect(str(world.db))
    try:
        conn.execute("DROP INDEX idx_versions_pack")
        # 열도 지워 둔다. partial이면 거부하므로 더할 열이 없어도 계획은 그 열을 보이지 않는다.
        conn.execute("ALTER TABLE packs DROP COLUMN member_gen")
        conn.commit()
    finally:
        conn.close()
    plan = admin.install_plan(world.settings)
    assert plan["schema_state"] == "partial" and plan["blocked"] == ["unexpected_object"]
    assert plan["columns_to_add"] == []
    before = _sha(world.db)
    with pytest.raises(admin.AdminError) as caught:
        admin.install_apply(world.settings)
    assert caught.value.error == "unexpected_object"
    with pytest.raises(admin.AdminError) as rotated:
        admin.rotate_apply(world.settings)
    assert rotated.value.error == "unexpected_object"
    assert _sha(world.db) == before
    assert world.scalar("SELECT count(*) FROM pragma_table_info('packs') WHERE name = 'member_gen'") == 0
    report = admin.verify_store(world.settings)
    assert report["ok"] is False and "partial_schema" in report["problems"]


@pytest.mark.parametrize("command", ["install", "rotate"])
def test_refusal_with_wal_frames_left_keeps_file_bytes(world, command):
    """거부 검사는 읽기 전용 연결에서 한다. 남은 WAL 프레임이 거부 실행에서 본 파일로 반영되지 않는다."""
    world.create_packs(PACK)
    if command == "install":
        world.open()
        try:
            world.seed_node("ver:stray")
        finally:
            world.close()
    _leave_wal_frames(world.root)
    wal = Path(f"{world.db}-wal")
    assert wal.stat().st_size > 0
    before = (_sha(world.db), _sha(wal))
    call = admin.install_apply if command == "install" else admin.rotate_apply
    with pytest.raises(admin.AdminError) as caught:
        call(world.settings)
    assert caught.value.error == ("reserved_ids_present" if command == "install" else "not_installed")
    assert (_sha(world.db), _sha(wal)) == before


@pytest.mark.parametrize("variant", ["unauthorized", "hard_link"])
def test_binding_refusal_writes_nothing(world, variant):
    if variant == "unauthorized":
        _write_ledger_state(world.root, "ready")
    else:
        os.link(world.db, world.root / "extra-link.db")
    before = _sha(world.db)
    for call in (admin.install_plan, admin.install_apply, admin.rotate_apply, admin.verify_store):
        with pytest.raises(admin.AdminError) as caught:
            call(world.settings)
        assert caught.value.error == "store_binding_refused", call
    assert _sha(world.db) == before
    assert world.scalar("SELECT count(*) FROM sqlite_master WHERE name = 'record_clock'") == 0


def test_non_single_settings_are_unsupported(world):
    from tests.test_factory_single_file import _single_settings

    multi = _single_settings(world.root.parent, SINGLE_SQLITE_FILE="")  # 단일 root가 아닌 폴더다.
    for call in (admin.install_plan, admin.install_apply, admin.rotate_plan, admin.verify_store):
        with pytest.raises(admin.AdminError) as caught:
            call(multi)
        assert caught.value.error == "unsupported_backend" and caught.value.rc == admin.RC_UNSUPPORTED


# ---------------------------------------------------------------------------
# I-T25(SQLite): 서비스가 파일을 연 동안의 설치와 epoch 갱신
# ---------------------------------------------------------------------------


def test_it25_open_store_refuses_install_and_rotate(world):
    child = subprocess.Popen([sys.executable, "-c", _HOLD_CODE, str(world.root)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "READY"
        before = _snapshot(world.root)
        started = time.monotonic()
        with pytest.raises(admin.AdminError) as caught:
            admin.install_apply(world.settings)
        assert caught.value.error == "store_in_use"
        # 수명 잠금은 기다리지 않는다(대기 0). write.lock의 대기(5초)보다 훨씬 빨리 거부된다.
        assert time.monotonic() - started < 2.0
        assert _snapshot(world.root) == before
        # 계획과 검증은 읽기 전용이라 서비스가 도는 동안에도 된다(6.2절 2번).
        assert admin.install_plan(world.settings)["schema_state"] == "absent"
    finally:
        child.communicate("\n", timeout=30)
    _installed(world)
    old = world.epoch()
    child = subprocess.Popen([sys.executable, "-c", _HOLD_CODE, str(world.root)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "READY"
        before = _snapshot(world.root)
        with pytest.raises(admin.AdminError) as caught:
            admin.rotate_apply(world.settings)
        assert caught.value.error == "store_in_use"
        assert _snapshot(world.root) == before
        assert admin.verify_store(world.settings)["ok"]
    finally:
        child.communicate("\n", timeout=30)
    assert world.epoch() == old


# ---------------------------------------------------------------------------
# rotate-epoch
# ---------------------------------------------------------------------------


def test_rotate_epoch_plan_and_apply(world):
    with pytest.raises(admin.AdminError) as caught:
        admin.rotate_apply(world.settings)
    assert caught.value.error == "not_installed"
    assert admin.rotate_plan(world.settings) == {"mode": "plan", "schema_state": "absent", "would_rotate": False}
    _installed(world)
    _unit_data(world)
    old = world.epoch()
    before = admin.verify_store(world.settings)
    assert admin.rotate_plan(world.settings)["would_rotate"] is True
    assert world.epoch() == old
    assert admin.rotate_apply(world.settings) == {"mode": "apply", "result": "rotated"}
    assert world.epoch() not in (None, old)
    after = _verify(world)
    assert after["digest"] == before["digest"]
    assert after["record_line"]["last_seq"] == before["record_line"]["last_seq"]


def test_rotate_staged_copy_on_files_with_and_without_clock(world, tmp_path):
    plain = tmp_path / "plain.db"
    shutil.copy2(world.db, plain)
    before = _sha(plain)
    assert admin.rotate_staged_copy(plain) is False
    assert _sha(plain) == before
    _installed(world)
    staged = tmp_path / "staged.db"
    shutil.copy2(world.db, staged)
    old = world.epoch()
    assert admin.rotate_staged_copy(staged) is True
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith("staged.db")] == ["staged.db"]
    conn = admin.connect_read(staged, immutable=True)
    try:
        assert conn.execute("SELECT epoch FROM record_clock").fetchone()[0] not in (None, old)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# I-T20: tzdata 재계산 대상
# ---------------------------------------------------------------------------


class _ShiftedSeoul(tzinfo):
    """다른 tzdata 판을 흉내 낸 Asia/Seoul(+05:00 고정)."""

    key = "Asia/Seoul"

    def utcoffset(self, dt):
        return timedelta(hours=5)

    def dst(self, dt):
        return timedelta(0)

    def tzname(self, dt):
        return "SHIFTED"


def test_it20_tzdata_report_lists_only_states_whose_value_changes(world, monkeypatch):
    from opencrab.versions import timevalue as tv
    from opencrab.versions import write as vwrite

    _installed(world)
    real_zone = tv.zone
    with monkeypatch.context() as shifted:
        shifted.setattr(tv, "zone", lambda name, item=None: _ShiftedSeoul() if name == "Asia/Seoul"
                        else real_zone(name, item=item))
        shifted.setattr(vwrite, "tzdata_version", lambda: "2000a")
        old = world.record(batch(law_item("law:Z:date", "d", valid_from="2026-01-01", body="date"),
                                 law_item("law:Z:offset", "o", valid_from="2026-01-01T00:00:00+09:00",
                                          body="offset")))
    assert [i["result"] for i in old["items"]] == ["recorded", "recorded"], old
    same = world.record(batch(law_item("law:Z:same", "s", valid_from="2026-01-01", body="same")))
    assert same["items"][0]["result"] == "recorded"
    date_vid = old["items"][0]["version_id"]
    report = _verify(world)["tzdata"]
    assert report["current"] == tv.tzdata_version() != "2000a"
    assert report["checked"] == 2  # 같은 판의 상태는 다시 계산하지 않는다
    assert report["stale"] == [{"version_id": date_vid, "recorded_from_seq": 1, "stored_tzdata": "2000a",
                                "reason": "changed"}]
    assert report["stale_count"] == 1
    other = _verify(world, pack=OTHER)
    assert other["tzdata"]["checked"] == 0 and other["tzdata"]["stale"] == []
    assert other["pack_scope"]["version_rows"]["versions"] == 0


# ---------------------------------------------------------------------------
# I-T14: 백업, 이후 쓰기, 복원
# ---------------------------------------------------------------------------


def test_it14_restore_rotates_epoch_and_keeps_digest_and_results(world, tmp_path):
    _installed(world)
    _rich_data(world)
    world.open()
    try:
        first = world.call(mode="as_of", logical_ids=["law:X:1"], valid_at="2026-08-01", expand="content_edges",
                           limit=1)
    finally:
        world.close()
    assert first.get("next_cursor"), first
    old_epoch = world.epoch()
    old_seq = world.scalar("SELECT last_seq FROM record_clock")
    set_dir = _backup(world.built, tmp_path / "bk").set_dir
    at_set = _verify(world, file=str(set_dir / "single.db"), as_user=world.user_id)
    assert at_set["source"] == "file"
    res = at_set["results"]
    assert {"unit", "evidence", "candidate", "edge"} <= set(res["row_kinds"]), res
    assert {"KR", "FR"} <= set(res["jurisdictions"]), res
    assert res["locators"] > 0 and res["pages"] > res["queries"]
    assert res["locator_errors"] == {}, res
    live = _verify(world, as_user=world.user_id)
    assert live["digest"] == at_set["digest"] and live["results"] == at_set["results"]
    # 백업 뒤 쓰기. 복원은 이것을 없앤다.
    world.record(batch(law_item("law:N:1", "n", body="after backup")))
    assert _verify(world)["digest"]["sha256"] != at_set["digest"]["sha256"]
    rc, out = _restore(set_dir, world.settings, apply=True)
    assert rc == 0, out
    assert "S2b" in out
    new_epoch = world.epoch()
    assert new_epoch not in (None, old_epoch)
    restored = _verify(world, as_user=world.user_id)
    assert restored["digest"] == at_set["digest"]
    assert restored["results"] == at_set["results"]
    assert restored["record_line"]["epoch"] == new_epoch != at_set["record_line"]["epoch"]
    for key in ("last_seq", "last_recorded_us"):
        assert restored["record_line"][key] == at_set["record_line"][key]
    world.open()
    try:
        stale = world.call(mode="as_of", logical_ids=["law:X:1"], valid_at="2026-08-01", known_seq=old_seq,
                           epoch=old_epoch)
        cursor = world.call(cursor=first["next_cursor"], limit=1)
        fresh = world.call(mode="as_of", logical_ids=["law:X:1"], valid_at="2026-08-01", known_seq=old_seq,
                           epoch=new_epoch)
    finally:
        world.close()
    assert stale["error"] == "epoch_mismatch", stale
    assert (cursor["error"], cursor["detail"]) == ("cursor_stale", "epoch_changed"), cursor
    assert "error" not in fresh, fresh


def _with_triggers_off(path: Path, change) -> None:
    """보호 트리거와 외래 키 검사를 잠시 끄고 바꾼 뒤 같은 정의로 되돌린다(설치 상태는 installed로 남는다)."""
    conn = admin._connect_write(path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        triggers = conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'").fetchall()
        conn.execute("BEGIN")
        for name, _sql in triggers:
            conn.execute(f'DROP TRIGGER "{name}"')
        change(conn)
        for _name, sql in triggers:
            conn.execute(sql)
        conn.execute("COMMIT")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _tamper(path: Path, variant: str) -> None:
    def change(conn: sqlite3.Connection) -> None:
        closed = ("(version_id, recorded_from_seq) IN (SELECT version_id, recorded_from_seq FROM version_states "
                  "WHERE recorded_to_seq IS NOT NULL)")
        body = conn.execute(f"SELECT source_id FROM state_evidence WHERE {closed} AND ordinal = 0").fetchone()[0]
        if variant == "vector":
            vt = admin.vec_tables(conn)[0]
            cur = conn.execute(f"UPDATE {vt} SET embedding = ? WHERE node_id = ?", ("[0.5, 0.5, 0.5, 0.5]", body))  # noqa: S608
        elif variant == "integrity":
            cur = conn.execute("UPDATE doc_source_integrity SET source_integrity = NULL WHERE source_id = ?", (body,))
        elif variant == "visibility":
            cur = conn.execute("UPDATE packs SET visibility = 'public' WHERE pack_id = ?", (PACK,))
        elif variant == "orphan_unit":
            # 어느 논리 대상에도 이어지지 않는 판본 행. 팩을 주지 않은 digest는 판본 표 전부를 담아야 한다.
            cur = conn.execute("INSERT INTO result_units VALUES ('law:orphan', 'KR', 'Asia/Seoul')")
        else:
            cur = conn.execute(f"UPDATE state_evidence SET length_bytes = 1, offset_bytes = 0 WHERE {closed}")
        assert cur.rowcount >= 1

    _with_triggers_off(path, change)


@pytest.mark.parametrize("variant,table", [("vector", "vectors"), ("integrity", "doc_source_integrity"),
                                           ("visibility", "packs"), ("closed_evidence", "state_evidence"),
                                           ("orphan_unit", "result_units")])
def test_it14_one_changed_row_changes_the_digest(world, tmp_path, variant, table):
    _installed(world)
    _unit_data(world)
    assert not os.path.exists(f"{world.db}-wal") or os.path.getsize(f"{world.db}-wal") == 0
    base_copy = tmp_path / "base.db"
    shutil.copy2(world.db, base_copy)
    base = _verify(world, file=str(base_copy), as_user=world.user_id)
    assert base["digest"] == _verify(world)["digest"]
    copy = tmp_path / f"{variant}.db"
    shutil.copy2(world.db, copy)
    _tamper(copy, variant)
    got = admin.verify_store(world.settings, file=str(copy), as_user=world.user_id)
    assert got["digest"]["sha256"] != base["digest"]["sha256"]
    changed = sorted(t for t, v in got["digest"]["tables"].items() if v != base["digest"]["tables"][t])
    assert changed == [table]
    assert base["results"]["locator_errors"] == {}
    if variant in ("integrity", "closed_evidence"):
        assert got["results"]["sha256"] != base["results"]["sha256"]
    if variant == "integrity":
        assert got["results"]["locator_errors"].get("full_text_unavailable", 0) > 0


_KILL_AFTER_S6 = (
    "import os, sys\n"
    "from opencrab.config import Settings\n"
    "from opencrab.stores import single_restore as sr\n"
    "root, set_dir = sys.argv[1], sys.argv[2]\n"
    "s = Settings(STORAGE_MODE='sqlite', LOCAL_DATA_DIR=root, SINGLE_SQLITE_FILE=root + '/single.db',"
    f" EMBEDDING_BACKEND='openai', EMBED_DIM={_DIM})\n"
    "real = os.rename\n"
    "def rename(src, dst, *a, **k):\n"
    "    real(src, dst, *a, **k)\n"
    "    if os.path.basename(str(dst)) == 'single.db':\n"
    "        os._exit(9)\n"
    "os.rename = rename\n"
    "sr.restore_single(set_dir, s, apply=True, on_event=lambda line: print(line, flush=True))\n"
    "os._exit(0)\n"
)


def test_it14_kill_right_after_publish_leaves_the_new_epoch(world, tmp_path):
    _installed(world)
    _unit_data(world)
    set_dir = _backup(world.built, tmp_path / "bk").set_dir
    at_set = _verify(world, file=str(set_dir / "single.db"))
    world.record(batch(law_item("law:N:1", "n", body="after backup")))
    child = subprocess.run([sys.executable, "-c", _KILL_AFTER_S6, str(world.root), str(set_dir)],
                           capture_output=True, text=True, timeout=300)
    assert child.returncode == 9, (child.stdout, child.stderr)
    assert "S2b" in child.stdout
    published = _verify(world, file=str(world.db))
    assert published["record_line"]["epoch"] != at_set["record_line"]["epoch"]
    assert published["digest"] == at_set["digest"]


def test_s2b_failure_publishes_nothing(world, tmp_path, monkeypatch):
    _installed(world)
    _unit_data(world)
    set_dir = _backup(world.built, tmp_path / "bk").set_dir

    def refuse(path):
        raise admin.AdminError("staged_checkpoint_incomplete", "injected", admin.RC_UNSUPPORTED)

    monkeypatch.setattr(admin, "rotate_staged_copy", refuse)
    world.record(batch(law_item("law:N:1", "n", body="after backup")))
    before = _snapshot(world.root)
    rc, out = _restore(set_dir, world.settings, apply=True)
    assert rc == 1, out
    assert "S2b" in out
    assert _snapshot(world.root) == before
    assert _temps(world.root) == []


def test_s2b_interrupt_leaves_no_temp_copy(world, tmp_path, monkeypatch):
    _installed(world)
    _unit_data(world)
    set_dir = _backup(world.built, tmp_path / "bk").set_dir

    def interrupt(path):
        raise KeyboardInterrupt

    monkeypatch.setattr(admin, "rotate_staged_copy", interrupt)
    before = _snapshot(world.root)
    with pytest.raises(KeyboardInterrupt):
        _restore(set_dir, world.settings, apply=True)
    assert _temps(world.root) == []
    assert _snapshot(world.root) == before


# ---------------------------------------------------------------------------
# verify의 경계 사례(구현 판정 지적 반영)
# ---------------------------------------------------------------------------


def test_verify_reads_whole_body_locators_that_start_with_a_multibyte_char(world):
    _installed(world)
    out = world.record(batch(law_item("law:K:1", "k", body="가나다 본문", chunks=["라마 조각"],
                                      evidence=[{"purpose": "basis", "ordinal": 0},
                                                {"purpose": "basis", "ordinal": 1}])))
    assert out["items"][0]["result"] == "recorded", out
    world.open()
    try:
        rows = world.call(mode="as_of", logical_ids=["law:K:1"], valid_at="2026-08-01", limit=100)["items"]
    finally:
        world.close()
    locs = [loc for item in rows for loc in admin._locators(item)]
    assert locs, rows
    conn = admin.connect_read(world.db, immutable=False)
    try:
        docs = admin._doc_reader(conn)
        for loc in locs:
            got = admin._range_result(docs, [PACK], loc, None, None)
            assert "error" not in got, (loc["source_id"], got)
    finally:
        conn.close()
    res = _verify(world, as_user=world.user_id)["results"]
    assert res["locators"] > 0
    assert res["locator_errors"] == {}, res


@pytest.mark.filterwarnings("error:Binding .*named parameter:DeprecationWarning")
def test_edge_to_a_revision_brings_in_the_arrival_target(world):
    _installed(world)
    d = world.record(batch(law_item("law:D:1", "d", body="target one")))
    cid = d["items"][0]["content_id"]
    s = world.record(batch(law_item("law:S:1", "s", body="source", edges=[{"relation": "cites", "to_id": cid}])))
    assert s["items"][0]["result"] == "recorded", s
    conn = admin.connect_read(world.db, immutable=False)
    try:
        assert conn.execute(admin._EDGE_ARRIVALS, {"lid": "law:S:1"}).fetchall() == [("law:D:1",)]
    finally:
        conn.close()


def test_valid_points_stay_inside_the_queryable_calendar(world):
    hi = admin._CALENDAR[1]
    assert admin._valid_points({hi - 1}) == [hi - 2, hi - 1]
    _installed(world)
    out = world.record(batch(law_item("law:C:1", "c", valid_from="9999-12-31T23:59:59.999998Z", body="late")))
    assert out["items"][0]["result"] == "recorded", out
    res = _verify(world, as_user=world.user_id)["results"]
    assert res["rows"] > 0


@pytest.mark.parametrize("variant,column", [("other_space", "ontology_nodes.node_id"),
                                            ("orphan_node", "graph_nodes.node_id")])
def test_reserved_rows_outside_version_ownership_count_after_install(world, variant, column):
    _installed(world)
    _unit_data(world)
    assert _verify(world)["reserved"]["row_ids_total"] == 0
    cid = world.scalar("SELECT content_id FROM content_revisions ORDER BY content_id LIMIT 1")

    def change(conn: sqlite3.Connection) -> None:
        if variant == "other_space":
            # 등록부 키는 (공간, id)다. 판본 노드와 같은 id라도 다른 공간의 행은 판본 소유가 아니다.
            conn.execute("INSERT INTO ontology_nodes (space, node_type, node_id) VALUES ('extra', 'Document', ?)",
                         (cid,))
        else:
            conn.execute("INSERT INTO graph_nodes (node_type, node_id, space_id, properties) "
                         "VALUES ('Document', 'ver:orphan', 'resource', ?)", (json.dumps({"pack_id": PACK}),))

    _with_triggers_off(world.db, change)
    report = admin.verify_store(world.settings)
    assert report["ok"] is False and "reserved_ids_present" in report["problems"]
    assert report["reserved"]["row_ids"][column] == 1
    with pytest.raises(admin.AdminError) as caught:
        admin.install_apply(world.settings)
    assert caught.value.error == "reserved_ids_present"


def test_verify_file_refuses_a_file_with_wal_frames(world, tmp_path):
    copy = tmp_path / "copy.db"
    shutil.copy2(world.db, copy)
    Path(f"{copy}-wal").write_bytes(b"x" * 32)
    with pytest.raises(admin.AdminError) as caught:
        admin.verify_store(world.settings, file=str(copy))
    assert caught.value.error == "file_has_wal"


# ---------------------------------------------------------------------------
# I-T16, I-T19: 옛 코드(#839 직전 main)의 쓰기
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def old_tree(tmp_path_factory) -> Path:
    """#839 병합 커밋의 부모 트리의 ``opencrab`` 패키지.

    기록이 없으면 건너뛰지 않고 실패한다. 건너뛰면 CI에서 이 검사가 조용히 사라진다. 얕은 clone은
    ``git fetch --unshallow``로 기록을 받는다(``docs/gate-recipes.md``).
    """
    hint = ("old-code test needs git history with the #839 merge commit; "
            "run 'git fetch --unshallow' (CI checkout uses fetch-depth: 0)")
    found = subprocess.run(["git", "-C", str(_REPO), "log", "-1", "--format=%H", "-F", "--grep", "(#839) (#858)"],
                           capture_output=True, text=True)
    commit = found.stdout.strip()
    if found.returncode != 0 or not commit:
        pytest.fail(f"{hint}: merge commit not found ({found.stderr.strip()})")
    tar = subprocess.run(["git", "-C", str(_REPO), "archive", "--format=tar", f"{commit}^", "opencrab"],
                         capture_output=True)
    if tar.returncode != 0:
        pytest.fail(f"{hint}: parent tree not available ({tar.stderr.decode(errors='replace').strip()})")
    dest = tmp_path_factory.mktemp("old-code")
    with tarfile.open(fileobj=io.BytesIO(tar.stdout)) as archive:
        archive.extractall(dest, filter="data")
    assert not (dest / "opencrab" / "versions").exists()
    return dest


# 옛 코드는 이름을 바꾸기 전이라 STORAGE_MODE=sqlite를 모른다(#773).
_OLD_CODE = (
    "import hashlib, json, sys\n"
    "from pathlib import Path\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import opencrab\n"
    "assert opencrab.__file__.startswith(sys.argv[1]), opencrab.__file__\n"
    "from opencrab.config import Settings\n"
    "from opencrab.stores import factory\n"
    "root, action, pack, owner, nodes = sys.argv[2:7]\n"
    "def embed(texts):\n"
    f"    return [[hashlib.sha256(str(t).encode()).digest()[i] / 255.0 for i in range({_DIM})] for t in texts]\n"
    "factory._make_kure_embedding_function = lambda settings: embed\n"
    "s = Settings(STORAGE_MODE='local', LOCAL_DATA_DIR=root, SINGLE_SQLITE_FILE=root + '/single.db',"
    f" EMBEDDING_BACKEND='openai', EMBED_DIM={_DIM})\n"
    "made = []\n"
    "try:\n"
    "    for name in ('make_graph_store', 'make_doc_store', 'make_vector_store', 'make_sql_store'):\n"
    "        made.append(getattr(factory, name)(s))\n"
    "    graph, docs, vec, sql = made\n"
    "    if action == 'create_pack':\n"
    "        from opencrab.pack.ownership import create_pack\n"
    "        create_pack(sql, owner, pack)\n"
    "        print(json.dumps({'ok': 1, 'err': 0}))\n"
    "    else:\n"
    "        from opencrab.auth import Principal, principal_scope\n"
    "        from opencrab.ontology.builder import OntologyBuilder\n"
    "        from opencrab.pack.load import load_nodes_incremental\n"
    "        builder = OntologyBuilder(graph, docs, sql, vec=vec)\n"
    "        with principal_scope(Principal(user_id=owner, is_local=True, disabled=False)):\n"
    "            r = load_nodes_incremental(pack, Path(nodes), builder, {}, {}, graph, docs, {}, vec=vec, sql=sql)\n"
    "        print(json.dumps({'ok': r[0], 'err': r.ingest_err}))\n"
    "finally:\n"
    "    for store in reversed(made):\n"
    "        store.close()\n"
)


def _old(old_tree: Path, world: AdminWorld, tmp_path: Path, action: str, pack: str, node: str = "old-node"):
    nodes = tmp_path / f"{node}.jsonl"
    nodes.write_text(json.dumps({"id": node, "label": node, "node_type": "Document", "space": "resource"}) + "\n",
                     encoding="utf-8")
    return subprocess.run([sys.executable, "-c", _OLD_CODE, str(old_tree), str(world.root), action, pack,
                           world.user_id, str(nodes)], capture_output=True, text=True, timeout=300, cwd=tmp_path)


def _old_ok(result) -> bool:
    if result.returncode != 0:
        return False
    out = json.loads(result.stdout.strip().splitlines()[-1])
    return out["ok"] == 1 and out["err"] == 0


def test_it16_it19_old_code_after_install_and_after_restore(world, tmp_path, old_tree):
    pack = world.built.pack_id
    pre_install = _backup(world.built, tmp_path / "pre").set_dir
    _installed(world)
    # I-T19: 설치 뒤 새로 연결한 옛 코드의 적재기 쓰기(배치 검사 경로)는 거부된다.
    refused = _old(old_tree, world, tmp_path, "load", pack, "old-after-install")
    assert not _old_ok(refused), (refused.stdout, refused.stderr)
    assert "unexpected trigger on protected SQLite storage" in refused.stdout + refused.stderr
    assert world.scalar("SELECT count(*) FROM graph_nodes WHERE node_id = 'old-after-install'") == 0
    # 대조군: 옛 코드의 등록부 직접 쓰기(_insert_pack)는 배치 검사를 거치지 않아 확정된다.
    control = _old(old_tree, world, tmp_path, "create_pack", "p-old-control")
    assert _old_ok(control), (control.stdout, control.stderr)
    assert world.scalar("SELECT count(*) FROM packs WHERE pack_id = 'p-old-control'") == 1
    # I-T16: 설치 전 백업을 복원하면 같은 옛 적재기가 쓴다.
    rc, out = _restore(pre_install, world.settings, apply=True)
    assert rc == 0, out
    assert "S2b" not in out
    assert world.scalar("SELECT count(*) FROM sqlite_master WHERE name = 'record_clock'") == 0
    # #955: 백업에 든 원문 변경 기록도 옛 코드를 막는다. 문서의 되돌리기 문장 묶음을 그대로 실행한다.
    guide = (_REPO / "docs" / "migrations.md").read_text(encoding="utf-8")
    logged = _old(old_tree, world, tmp_path, "load", pack, "old-with-change-log")
    assert not _old_ok(logged), (logged.stdout, logged.stderr)
    assert "unexpected trigger on protected SQLite storage" in logged.stdout + logged.stderr
    assert world.scalar("SELECT count(*) FROM graph_nodes WHERE node_id = 'old-with-change-log'") == 0
    remove = "BEGIN IMMEDIATE;" + guide.partition("```sql\nBEGIN IMMEDIATE;")[2].partition("```")[0]
    with contextlib.closing(sqlite3.connect(world.db)) as conn:
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name LIKE 'doc_source_changes%'").fetchone()[0]
        conn.executescript(remove)
    assert world.scalar("SELECT count(*) FROM sqlite_master WHERE name LIKE 'doc_source_changes%'") == 0
    # #504: 백업에 든 주입 시각 열도 옛 적재기를 막는다. 문서의 되돌리기 문장을 실행하면 지나간다.
    timed = _old(old_tree, world, tmp_path, "load", pack, "old-with-pack-times")
    assert not _old_ok(timed), (timed.stdout, timed.stderr)
    assert "unsupported single SQLite object: packs" in timed.stdout + timed.stderr
    drop = "ALTER TABLE packs DROP COLUMN ingested_at;"
    assert drop in guide.splitlines()
    with contextlib.closing(sqlite3.connect(world.db)) as conn:
        conn.execute(drop)
    # #822, #1033: 백업에 든 선택 색인도 하나씩 옛 코드를 막는다. 문서의 되돌리기 문장을 실행하면 쓴다.
    for name in ("idx_edges_pack", "idx_edges_in"):
        indexed = _old(old_tree, world, tmp_path, "load", pack, "old-with-index")
        assert not _old_ok(indexed), (name, indexed.stdout, indexed.stderr)
        assert "single SQLite graph schema is unavailable" in indexed.stdout + indexed.stderr
        drop = f"DROP INDEX IF EXISTS {name};"
        assert drop in guide.splitlines()
        with contextlib.closing(sqlite3.connect(world.db)) as conn:
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)).fetchone()
            conn.execute(drop)
    # #975, #1056: 문서 저장소의 선택 색인은 옛 코드를 막지 않는다.
    assert present(world.db) == NAMES
    accepted = _old(old_tree, world, tmp_path, "load", pack, "old-after-restore")
    assert _old_ok(accepted), (accepted.stdout, accepted.stderr)
    assert world.scalar("SELECT count(*) FROM graph_nodes WHERE node_id = 'old-after-restore'") == 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_versions_commands(world, monkeypatch):
    from click.testing import CliRunner

    from opencrab import cli, config

    monkeypatch.setattr(config, "get_settings", lambda: world.settings)
    runner = CliRunner()

    def run(*args):
        got = runner.invoke(cli.main, ["versions", *args])
        return got.exit_code, json.loads(got.output) if got.output.strip() else None

    rc, out = run("install")
    assert (rc, out["mode"], out["schema_state"]) == (0, "plan", "absent")
    assert world.scalar("SELECT count(*) FROM sqlite_master WHERE name = 'record_clock'") == 0
    rc, out = run("rotate-epoch", "--apply")
    assert (rc, out["error"]) == (1, "not_installed")
    rc, out = run("install", "--apply")
    assert (rc, out["result"]) == (0, "installed")
    rc, out = run("install", "--apply")
    assert (rc, out["result"]) == (0, "already_installed")
    old = world.epoch()
    rc, out = run("rotate-epoch")
    assert (rc, out["would_rotate"]) == (0, True)
    rc, out = run("rotate-epoch", "--apply")
    assert (rc, out["result"]) == (0, "rotated") and world.epoch() != old
    rc, out = run("verify", "--as", world.user_id)
    assert rc == 0 and out["ok"] is True and out["results"]["targets"] == 0
    rc, out = run("verify", "--export-snapshot")
    assert (rc, out["error"]) == (2, "unsupported_backend")
    conn = sqlite3.connect(str(world.db))
    try:
        conn.execute("DROP INDEX idx_versions_pack")
        conn.commit()
    finally:
        conn.close()
    rc, out = run("verify")
    assert rc == 1 and out["problems"] == ["partial_schema"]


def test_cli_install_refuses_an_unsupported_packs_layout(world, monkeypatch):
    """받지 않는 ``packs`` 배치의 거부는 운영 거부 형식과 종료 코드 2로 끝난다(#866)."""
    from click.testing import CliRunner

    from opencrab import cli, config

    monkeypatch.setattr(config, "get_settings", lambda: world.settings)
    conn = sqlite3.connect(str(world.db))
    try:
        conn.execute("ALTER TABLE packs ADD COLUMN member_gen TEXT")
        conn.commit()
    finally:
        conn.close()
    runner = CliRunner()
    plan = runner.invoke(cli.main, ["versions", "install"])
    assert (plan.exit_code, json.loads(plan.output)["blocked"]) == (0, ["unsupported_layout"])
    got = runner.invoke(cli.main, ["versions", "install", "--apply"])
    assert (got.exit_code, json.loads(got.output)["error"]) == (2, "unsupported_layout")


# ---------------------------------------------------------------------------
# 범위 읽기 판정(ontology_get_source_range와 verify --as가 같은 함수를 쓴다)
# ---------------------------------------------------------------------------


def test_source_range_judgment_cuts_and_staleness():
    from opencrab.stores._source_integrity import source_range_from_record, strict_utf8_digest

    text = "가나다"
    digest = strict_utf8_digest(text)
    marks = {"source_id": "s1", "text": text, "pack_id": PACK, "text_digest": digest, "complete": True,
             "state_kind": "complete"}
    record = {"source_id": "s1", "text": text, "metadata": {"pack_id": PACK}, "_source_classification": marks}
    locator = {"version": "v1", "source_id": "s1", "pack_id": PACK, "source_digest": digest}
    whole = source_range_from_record(record, locator, [PACK], 0, 9)
    assert (whole.get("text"), whole.get("total_bytes")) == (text, 9), whole
    assert source_range_from_record(record, locator, [PACK], 1, 3)["error"] == "invalid_source_range"
    docs = SimpleNamespace(get_source_scoped_exact=lambda *_args: record)
    assert admin._range_result(docs, [PACK], locator, 1, 3) == {"error": "invalid_source_range"}  # #1148: digest input
    assert source_range_from_record(record, {**locator, "source_digest": "0" * 64}, [PACK], 0, 3)["error"] == \
        "stale_source_locator"
    assert source_range_from_record(None, locator, [PACK], 0, 3)["error"] == "source_not_found"
    unknown = {**record, "_source_classification": {**marks, "complete": False}}
    assert source_range_from_record(unknown, locator, [PACK], 0, 3)["error"] == "full_text_unavailable"
    assert source_range_from_record(record, locator, [OTHER], 0, 3)["error"] == "full_text_unavailable"
