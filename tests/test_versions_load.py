"""by-pack 판본 입력 적재기 시험(#848, #808 계약 8.3절, 10.3절, 18절 U2, W-T05b, W-T08, W-T22).

``opencrab.pack.load_versions.load_versions``를 실제 저장소 클래스 위에서 부른다. 합성 자료만 쓴다. 공통 계약
사례(W-T01~W-T22)의 적재기 재실행은 ``tests/test_versions_write.py``의 ``loader`` 매개변수가 맡는다. 이
모듈은 적재기만의 동작(빌드 기록, 줄 검사, ``fill_expected``, 첫 거부 멈춤, 실행 기록)을 본다.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from opencrab.auth import principal_scope
from opencrab.pack import load_versions as lv
from opencrab.pack.load_versions import LoaderLineError, load_versions
from opencrab.stores.sql_store import shared_write_unit
from opencrab.versions import schema as vschema
from tests._version_env import PACK, VersionEnv, batch, event_item, law_item


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = VersionEnv(tmp_path / "store", monkeypatch)
    yield e
    assert e.violations() == {}
    e.close()


def _build(day: int, ident: str | None = None, *, offset: str = "Z") -> dict[str, str]:
    return {"id": ident or f"build-{day}", "built_at": f"2026-12-{day:02d}T00:00:00{offset}"}


def _line(*items, build, sources=None) -> dict:
    out = {"build": build, "items": list(items)}
    if sources is not None:
        out["sources"] = sources
    return out


def _file(env, *lines, name="versions.jsonl") -> Path:
    path = env.next_input_path(name)
    path.write_text("".join((json.dumps(line, ensure_ascii=False) if not isinstance(line, str) else line) + "\n"
                            for line in lines), encoding="utf-8")
    return path


def _load(env, path, *, pack=PACK, **kw) -> dict:
    with principal_scope(env.principal):
        return load_versions(pack, path, graph=env.graph, docs=env.docs, vec=env.vec, sql=env.sql, **kw)


def _recorded(env, pack=PACK):
    row = env.conn.execute(f"SELECT build_id, built_at FROM {vschema.LOADER_TABLE} WHERE pack_id = ?",  # noqa: S608
                           (pack,)).fetchone()
    return None if row is None else tuple(row)


def _expected(env, version_id):
    seq = env.scalar("SELECT recorded_from_seq FROM version_states WHERE version_id = ? AND recorded_to_seq IS NULL",
                     (version_id,))
    return {"epoch": env.scalar("SELECT epoch FROM record_clock"), "recorded_from_seq": seq}


# --- 적재 결과와 채널 -----------------------------------------------------------------------------


def test_load_writes_each_line_as_one_batch_with_loader_channel(env):
    path = _file(env, _line(law_item("law:L:1"), build=_build(1)),
                 _line(law_item("law:L:2"), event_item("e1"), build=_build(1)))
    report = _load(env, path)
    assert report["stopped"] is None and report["mode"] == "apply" and report["lines"] == 2
    assert [b["line"] for b in report["batches"]] == [1, 2]
    assert [b["seq"] for b in report["batches"]] == [1, 2]
    assert len(report["version_ids"]) == 3
    assert report["build"] == _build(1)
    assert [r[0] for r in env.conn.execute("SELECT channel FROM record_tx WHERE seq > 0 ORDER BY seq")] == ["loader", "loader"]
    assert _recorded(env) == ("build-1", "2026-12-01T00:00:00Z")


def test_version_ids_include_unchanged_versions(env):
    """``version_ids``는 쓴 판본과 ``unchanged`` 판본의 id 전부다(8.3절). 마감의 판본 입력이 된다."""
    first = _load(env, _file(env, _line(law_item("law:L:1"), build=_build(1))))
    again = _load(env, _file(env, _line(law_item("law:L:1"), law_item("law:L:2"), build=_build(2))))
    assert [i["result"] for i in again["batches"][0]["items"]] == ["unchanged", "recorded"]
    assert again["version_ids"][0] == first["version_ids"][0] and len(again["version_ids"]) == 2


# --- W-T05b: 옛 빌드 거부 -------------------------------------------------------------------------


def test_wt05b_older_build_is_refused_and_writes_nothing(env):
    _load(env, _file(env, _line(law_item("law:L:1"), build=_build(5))))
    before = env.counts()
    report = _load(env, _file(env, _line(law_item("law:L:2"), build=_build(4))))
    assert report["stopped"]["line"] == 1 and report["stopped"]["kind"] == "conflict"
    error = report["stopped"]["error"]
    assert error["error"] == "version_build_stale"
    assert error["state"] == {"recorded_build": _build(5)}
    assert env.counts() == before and _recorded(env) == ("build-5", "2026-12-05T00:00:00Z")


def test_wt05b_same_time_other_build_is_refused_and_same_build_restarts(env):
    _load(env, _file(env, _line(law_item("law:L:1"), build=_build(5))))
    other = _load(env, _file(env, _line(law_item("law:L:2"), build=_build(5, "build-x"))))
    assert other["stopped"]["error"]["error"] == "version_build_stale"
    # 같은 빌드의 재시작은 받는다. 오프셋 표기가 달라도 같은 순간이면 같은 시각이다.
    restart = _load(env, _file(env, _line(law_item("law:L:1"), law_item("law:L:2"),
                                          build={"id": "build-5", "built_at": "2026-12-05T09:00:00+09:00"})))
    assert restart["stopped"] is None
    assert [i["result"] for i in restart["batches"][0]["items"]] == ["unchanged", "recorded"]


def test_wt05b_newer_build_advances_the_record_and_a_refused_run_keeps_it(env):
    vid = _load(env, _file(env, _line(law_item("law:L:1"), build=_build(1))))["version_ids"][0]
    newer = _load(env, _file(env, _line(law_item("law:L:1", body="v2", expected=_expected(env, vid)),
                                        build=_build(3))))
    assert newer["batches"][0]["items"][0]["result"] == "corrected"
    assert _recorded(env)[0] == "build-3"
    # 거부된 실행(입력 거부)은 기록을 바꾸지 않는다.
    bad = _load(env, _file(env, _line(law_item("law:L:9", valid_from="nope"), build=_build(4))))
    assert bad["stopped"]["error"]["error"] == "invalid_time_value"
    assert _recorded(env)[0] == "build-3"
    assert _load(env, _file(env, _line(law_item("law:L:2"), build=_build(2))))["stopped"]["error"]["error"] == (
        "version_build_stale")


def test_wt05b_all_unchanged_run_advances_the_record(env):
    _load(env, _file(env, _line(law_item("law:L:1"), build=_build(1))))
    before = env.counts()
    same = _load(env, _file(env, _line(law_item("law:L:1"), build=_build(3))))
    assert [i["result"] for i in same["batches"][0]["items"]] == ["unchanged"]
    assert same["batches"][0]["seq"] is None and env.counts() == before
    assert _recorded(env)[0] == "build-3"
    assert _load(env, _file(env, _line(law_item("law:L:1"), build=_build(2))))["stopped"]["error"]["error"] == (
        "version_build_stale")


def test_wt05b_overlapping_old_run_is_refused_at_its_next_line(env, monkeypatch):
    """옛 실행의 첫 줄 뒤에 새 빌드가 적재되면 옛 실행의 다음 줄은 거부된다. 앞 줄의 확정은 남는다."""
    from opencrab.versions import entry

    real = entry.record
    calls: list[int] = []

    def record_then_newer(batch_, **kw):
        out = real(batch_, **kw)
        if not calls and kw["loader_build"].id == "build-1":
            calls.append(1)
            newer = _load(env, _file(env, _line(law_item("law:L:new"), build=_build(2))))
            assert newer["stopped"] is None
        return out

    monkeypatch.setattr(entry, "record", record_then_newer)
    report = _load(env, _file(env, _line(law_item("law:L:1"), build=_build(1)),
                              _line(law_item("law:L:2"), build=_build(1))))
    assert calls == [1]
    assert report["stopped"]["line"] == 2 and report["stopped"]["error"]["error"] == "version_build_stale"
    assert [b["line"] for b in report["batches"]] == [1]
    assert env.scalar("SELECT count(*) FROM logical_targets WHERE logical_id = 'law:L:2'") == 0
    assert env.scalar("SELECT count(*) FROM logical_targets WHERE logical_id = 'law:L:1'") == 1
    assert _recorded(env)[0] == "build-2"


def test_wt05b_first_line_refusal_keeps_the_old_record_and_later_refusal_keeps_the_claim(env):
    """첫 줄 거부는 기록을 바꾸지 않는다. 뒤 줄 거부 때는 앞 줄이 올린 기록이 남는다."""
    _load(env, _file(env, _line(law_item("law:L:1", valid_to="2026-07-01"), build=_build(1))))
    overlap = law_item("law:L:1", version_key="r2", valid_from="2026-03-01")
    first = _load(env, _file(env, _line(overlap, build=_build(2))))
    assert first["stopped"]["line"] == 1 and first["stopped"]["error"]["error"] == "version_period_overlap"
    assert _recorded(env)[0] == "build-1"
    later = _load(env, _file(env, _line(law_item("law:L:3"), build=_build(3)), _line(overlap, build=_build(3)),
                             _line(law_item("law:L:4"), build=_build(3))))
    assert later["stopped"]["line"] == 2 and [b["line"] for b in later["batches"]] == [1]
    assert _recorded(env)[0] == "build-3"
    # 첫 거부에서 멈춘다. 셋째 줄은 쓰지 않는다.
    assert env.scalar("SELECT count(*) FROM logical_targets WHERE logical_id = 'law:L:4'") == 0


def test_recreated_pack_does_not_inherit_the_build_record(env):
    from opencrab.pack import load as pack_load
    from opencrab.pack.ownership import create_pack

    _load(env, _file(env, _line(law_item("law:L:1"), build=_build(5))))
    with principal_scope(env.principal):
        pack_load.delete_pack(PACK, env.graph, env.docs, env.vec, sql=env.sql)
    assert _recorded(env) is None
    create_pack(env.sql, env.user_id, PACK)
    assert _load(env, _file(env, _line(law_item("law:L:1"), build=_build(1))))["stopped"] is None


def test_loader_refuses_without_the_build_table_and_other_entries_still_write(env):
    """적재 기록 표가 없으면 적재기만 쓰기 불가다. 판본 스키마 판정과 다른 입구의 쓰기는 그대로다."""
    with shared_write_unit(env.sql) as conn:
        conn.execute(f"DROP TABLE {vschema.LOADER_TABLE}")
    assert vschema.schema_state(env.conn) == vschema.VersionSchemaState.INSTALLED
    before = env.counts()
    report = _load(env, _file(env, _line(law_item("law:L:1"), build=_build(1))))
    assert report["stopped"]["kind"] == "unavailable"
    assert report["stopped"]["error"]["error"] == "version_write_unavailable"
    assert env.counts() == before
    assert env.direct(batch(law_item("law:L:1")), channel="mcp")["seq"] == 1
    env.install()
    assert vschema.loader_table_state(env.conn) == vschema.LoaderTableState.OK
    assert _load(env, _file(env, _line(law_item("law:L:1"), build=_build(1))))["stopped"] is None


def test_loader_build_must_come_with_the_loader_channel(env):
    from opencrab.versions.loader_build import parse_build
    from opencrab.versions.write import record_versions

    with pytest.raises(ValueError, match="loader"):
        record_versions(batch(law_item()), graph=env.graph, docs=env.docs, vec=env.vec, sql=env.sql,
                        principal=env.principal, channel="mcp", loader_build=parse_build(_build(1)))


# --- 줄 검사 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(("lines", "line", "error"), [
    (["{not json"], 1, "invalid_request"),
    ([{"items": []}], 1, "invalid_request"),
    ([{"build": {"id": "b", "built_at": "2026-12-01T00:00:00Z"}}], 1, "invalid_request"),
    ([{"build": {"id": "b", "built_at": "2026-12-01T00:00:00Z"}, "items": [], "pack_id": "p2"}], 1,
     "invalid_request"),
    ([["not", "an", "object"]], 1, "invalid_request"),
    ([{"build": {"id": "b", "built_at": "2026-12-01T00:00:00"}, "items": []}], 1, "invalid_request"),
    ([{"build": {"id": "", "built_at": "2026-12-01T00:00:00Z"}, "items": []}], 1, "invalid_request"),
    ([{"build": {"id": "b", "built_at": "2026-12-01T00:00:00Z", "x": 1}, "items": []}], 1, "invalid_request"),
    ([{"build": {"id": "b", "built_at": "2026-12-01T00:00:00Z"}, "items": []},
      {"build": {"id": "c", "built_at": "2026-12-01T00:00:00Z"}, "items": []}], 2, "invalid_request"),
    ([{"build": {"id": "b", "built_at": "2026-12-01T00:00:00Z"}, "items": []},
      {"build": {"id": "b", "built_at": "2026-12-01T00:00:00Z"}, "items": [], "recorded_at": 1}], 2,
     "recorded_time_not_client_settable"),
])
def test_line_shape_errors_write_nothing(env, lines, line, error):
    _load(env, _file(env, _line(law_item("law:L:0"), build=_build(9))))
    before, record = env.counts(), _recorded(env)
    with pytest.raises(LoaderLineError) as info:
        _load(env, _file(env, *lines))
    assert (info.value.line, info.value.error) == (line, error)
    assert info.value.payload()["line"] == line
    assert env.counts() == before and _recorded(env) == record


def test_recorded_keys_are_checked_before_the_line_shape(env):
    """기록 축 키는 줄 모양보다 먼저 거부한다. 다른 입구와 같은 오류 이름이다(7.5절)."""
    with pytest.raises(LoaderLineError) as info:
        _load(env, _file(env, {"seq": 1, "unknown": True}))
    assert info.value.error == "recorded_time_not_client_settable"


def test_empty_input_is_refused(env):
    with pytest.raises(LoaderLineError) as info:
        _load(env, _file(env, ""))
    assert (info.value.line, info.value.error) == (0, "invalid_request")


def test_shards_are_one_input_with_continuous_line_numbers(env):
    """샤드(``versions.00.jsonl``, ``versions.01.jsonl``)는 한 입력이다. 줄 번호는 샤드를 이어 센다."""
    folder = env.d / "shards"
    folder.mkdir()
    for n, item in enumerate([law_item("law:S:1"), law_item("law:S:2")]):
        (folder / f"versions.{n:02d}.jsonl").write_text(json.dumps(_line(item, build=_build(1))) + "\n",
                                                         encoding="utf-8")
    report = _load(env, folder / "versions.jsonl")
    assert report["lines"] == 2 and [b["line"] for b in report["batches"]] == [1, 2]
    assert report["stopped"] is None


# --- dry_run과 fill_expected(8.3절) ----------------------------------------------------------------


def test_dry_run_writes_nothing_and_keeps_the_record(env):
    _load(env, _file(env, _line(law_item("law:L:1"), build=_build(1))))
    before, record = env.counts(), _recorded(env)
    report = _load(env, _file(env, _line(law_item("law:L:1"), law_item("law:L:2"), build=_build(2))), dry_run=True)
    assert report["mode"] == "dry_run" and report["version_ids"] == []
    assert [i["result"] for i in report["batches"][0]["items"]] == ["unchanged", "recorded"]
    assert env.counts() == before and _recorded(env) == record
    stale = _load(env, _file(env, _line(law_item("law:L:3"), build=_build(1, "old"))), dry_run=True)
    assert stale["stopped"]["error"]["error"] == "version_build_stale"


def test_fill_expected_fills_record_items_only(env):
    """미등록은 absent, 현재 상태는 digest와 무관하게 그 순번이다. 철회 상태와 철회 항목은 채우지 않는다."""
    same = _load(env, _file(env, _line(law_item("law:L:same"), law_item("law:L:edit"), law_item("law:L:gone"),
                                       build=_build(1))))
    gone = same["version_ids"][2]
    with principal_scope(env.principal):
        env.direct(batch(law_item("law:L:gone", op="retract", expected=_expected(env, gone))))
    explicit = law_item("law:L:new2", expected="absent")
    path = _file(env, _line(law_item("law:L:same"), law_item("law:L:edit", body="edited"), law_item("law:L:new"),
                            explicit, build=_build(2)))
    report = _load(env, path, fill_expected=True)
    assert report["filled"] == 3 and report["stopped"] is None
    assert [i["result"] for i in report["batches"][0]["items"]] == ["unchanged", "corrected", "recorded",
                                                                   "recorded"]
    # 철회 상태의 판본은 채우지 않는다. 철회의 복구는 명시적 항목으로만 한다(W-05).
    restore = _load(env, _file(env, _line(law_item("law:L:gone"), build=_build(3))), fill_expected=True)
    assert restore["filled"] == 0
    assert restore["stopped"]["error"]["error"] == "version_precondition_required"
    retract = _load(env, _file(env, _line(law_item("law:L:same", op="retract"), build=_build(4))),
                    fill_expected=True)
    assert retract["filled"] == 0
    assert retract["stopped"]["error"]["error"] == "version_precondition_required"


@pytest.mark.parametrize("body", ["mine", "Article 3 text"])
def test_fill_expected_meets_a_concurrent_correction_as_a_conflict(env, monkeypatch, body):
    """채운 뒤 확정 전에 다른 정정이 오면 ``version_state_conflict``다. 채운 값이 새 상태를 덮지 않는다."""
    from opencrab.versions import entry

    first = _load(env, _file(env, _line(law_item("law:L:1"), build=_build(1))))
    vid = first["version_ids"][0]
    real = entry.record

    def preview_then_correct(batch_, **kw):
        out = real(batch_, **kw)
        if batch_.get("dry_run"):
            env.direct(batch(law_item("law:L:1", body="other", expected=_expected(env, vid))))
        return out

    monkeypatch.setattr(entry, "record", preview_then_correct)
    report = _load(env, _file(env, _line(law_item("law:L:1", body=body), build=_build(2))), fill_expected=True)
    assert report["filled"] == 1
    assert report["stopped"]["error"]["error"] == "version_state_conflict"
    assert env.scalar("SELECT count(*) FROM content_revisions WHERE version_id = ?", (vid,)) == 2


# --- W-T22: 법령 적재기의 기준 종류 -------------------------------------------------------------


def test_wt22_loader_stores_the_basis_kind_the_builder_decided(env):
    """적재기는 빌더가 정한 ``basis_kind``를 그대로 넘긴다. 빠진 값을 채우지 않는다(#811 7.1절)."""
    kinds = ["article_explicit", "law_default_checked", "law_default_unchecked"]
    items = [law_item(f"law:K:{k}", time_extra={"basis_kind": k}) for k in kinds] + [law_item("law:K:none")]
    report = _load(env, _file(env, _line(*items, build=_build(1))))
    assert report["stopped"] is None
    got = dict(env.conn.execute(
        "SELECT v.logical_id, s.basis_kind FROM version_states s JOIN versions v ON v.version_id = s.version_id"))
    assert got == {**{f"law:K:{k}": k for k in kinds}, "law:K:none": None}
    bad = _load(env, _file(env, _line(law_item("law:K:bad", time_extra={"basis_kind": "guessed"}),
                                      build=_build(2))))
    assert bad["stopped"]["error"]["error"] == "invalid_time_value" and bad["stopped"]["kind"] == "input"


# --- 가드와 관측 경계 ---------------------------------------------------------------------------


def test_loader_requires_a_bound_principal(env):
    path = _file(env, _line(law_item(), build=_build(1)))
    with pytest.raises(RuntimeError, match="principal"):
        load_versions(PACK, path, graph=env.graph, docs=env.docs, vec=env.vec, sql=env.sql)
    assert env.scalar("SELECT count(*) FROM record_tx WHERE seq > 0") == 0


def test_loader_refuses_without_live_data_dir(env, monkeypatch):
    path = _file(env, _line(law_item(), build=_build(1)))
    monkeypatch.delenv("LOCAL_DATA_DIR")
    with pytest.raises(SystemExit, match="load_versions"):
        _load(env, path)
    assert env.scalar("SELECT count(*) FROM record_tx WHERE seq > 0") == 0


def test_loader_logs_run_events_without_input_text(env, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger=lv.__name__)
    secret = "private-body-text-848"
    _load(env, _file(env, _line(law_item("law:L:1", body=secret), build=_build(1)),
                     _line(law_item("law:L:1", body=secret, valid_from="2026-02-01"), build=_build(1))))
    messages = [r.getMessage() for r in caplog.records if r.name == lv.__name__]
    run = {m.split("run=")[1].split()[0] for m in messages}
    assert len(run) == 1
    assert [m.split()[2] for m in messages] == ["start", "line", "stopped"]
    assert all("elapsed_ms=" in m for m in messages[1:])
    assert "error=version_precondition_required" in messages[-1]
    assert not any(secret in m or "law:L:1" in m or PACK in m.split() for m in messages)

    def boom(_texts):
        raise RuntimeError(secret)

    caplog.clear()
    monkeypatch.setattr(env.vec, "prepare_upsert_vectors", boom)
    with pytest.raises(RuntimeError):
        _load(env, _file(env, _line(law_item("law:L:2", body="x"), build=_build(2))))
    ours = [r.getMessage() for r in caplog.records if r.name in (lv.__name__, "opencrab.versions.entry")]
    failed = [m for m in ours if "failed" in m]
    assert failed and "error_type=RuntimeError" in failed[-1]
    assert not any(secret in m for m in ours)


def test_loader_logging_failure_does_not_change_commit_or_refusal(env, monkeypatch):
    def broken(*args):
        raise OSError("log unavailable")

    monkeypatch.setattr(lv.logger, "log", broken)
    path = _file(env, _line(law_item(), build=_build(2)))
    assert _load(env, path)["batches"][0]["seq"] == 1
    stale = _load(env, _file(env, _line(law_item(), build=_build(1))))
    assert stale["stopped"]["error"]["error"] == "version_build_stale"


def test_new_build_during_embedding_refuses_old_batch_inside_transaction(env, monkeypatch):
    prepare = env.vec.prepare_upsert_vectors

    def interleave(texts):
        monkeypatch.setattr(env.vec, "prepare_upsert_vectors", prepare)
        newer = _load(env, _file(env, _line(law_item("law:L:new"), build=_build(3))))
        assert newer["stopped"] is None
        return prepare(texts)

    monkeypatch.setattr(env.vec, "prepare_upsert_vectors", interleave)
    old = _load(env, _file(env, _line(law_item("law:L:old"), build=_build(2))))
    assert old["stopped"]["error"]["error"] == "version_build_stale"
    assert _recorded(env)[0] == "build-3"
    assert env.scalar("SELECT count(*) FROM logical_targets WHERE logical_id = 'law:L:old'") == 0


@pytest.mark.parametrize("resume", [False, True], ids=["atomic", "journal"])
@pytest.mark.parametrize("layout", ["upper", "mismatch", "absent"])
def test_delete_loader_layout(env, resume, layout):
    """원자 삭제와 저널 재개가 설치 및 적재와 같은 표 판정을 사용한다."""
    from opencrab.pack import load
    from opencrab.pack.ownership import create_pack
    from tests._version_env import OTHER

    with shared_write_unit(env.sql) as conn:
        conn.execute("DROP TABLE version_loader_builds")
        if layout != "absent":
            conn.execute(vschema.LOADER_TABLE_DDL.replace(vschema.LOADER_TABLE, vschema.LOADER_TABLE.upper()))
    if layout == "absent":
        env.direct(batch(law_item()))
    else:
        assert vschema.loader_table_state(env.conn) == vschema.LoaderTableState.OK
        assert _load(env, _file(env, _line(law_item(), build=_build(5))))["stopped"] is None
        assert _load(env, _file(env, _line(law_item("law:other"), build=_build(3))), pack=OTHER)["stopped"] is None
        if layout == "mismatch":
            with shared_write_unit(env.sql) as conn:
                conn.execute("DROP TABLE version_loader_builds")
                conn.execute("CREATE TABLE version_loader_builds(pack_id TEXT, build_id TEXT, built_at TEXT)")
                conn.execute("INSERT INTO version_loader_builds VALUES (?, 'foreign', 'unrelated')", (PACK,))
            assert vschema.loader_table_state(env.conn) == vschema.LoaderTableState.MISMATCH
    if resume:
        load._start_single_file_delete(env.shared, env.sql, env.principal, PACK, str(env.d))

    def delete():
        with principal_scope(env.principal):
            if resume:
                return load._single_file_delete(env.shared, env.sql, env.principal, PACK, env.graph, env.docs,
                                                env.vec, True, 5)
            return load.delete_pack(PACK, env.graph, env.docs, env.vec, sql=env.sql)

    if layout == "mismatch":
        before = env.counts()
        with pytest.raises(RuntimeError, match="version_loader_builds"):
            delete()
        assert env.counts() == before
        assert _recorded(env) == ("foreign", "unrelated")
        assert env.scalar("SELECT count(*) FROM packs WHERE pack_id = ?", (PACK,)) == 1
        state = env.scalar("SELECT state FROM pack_delete_operations WHERE pack_id = ?", (PACK,))
        assert state == ("pending" if resume else None)
        return
    delete()
    assert env.scalar("SELECT count(*) FROM versions WHERE pack_id = ?", (PACK,)) == 0
    if layout == "upper":
        assert _recorded(env) is None
        assert _recorded(env, OTHER)[0] == "build-3"
        if not resume:
            create_pack(env.sql, env.user_id, PACK)
            assert _load(env, _file(env, _line(law_item(), build=_build(1))))["stopped"] is None


@pytest.mark.parametrize(("dry_run", "expected", "calls"), [
    (True, None, [True, True]),
    (True, "absent", [True]),
    (False, None, [True, False]),
    (False, "absent", [True, False]),
])
def test_fill_only_repeats_preview_for_a_changed_dry_run(env, monkeypatch, dry_run, expected, calls):
    from opencrab.versions import entry

    record = entry.record
    observed = []

    def observe(request, **kwargs):
        observed.append(request.get("dry_run", False))
        return record(request, **kwargs)

    monkeypatch.setattr(entry, "record", observe)
    path = _file(env, _line(law_item(expected=expected), build=_build(1)))
    report = _load(env, path, fill_expected=True, dry_run=dry_run)
    assert report["stopped"] is None and report["filled"] == int(expected is None)
    assert observed == calls
    assert (_recorded(env) is None) == dry_run


def test_filled_preview_matches_apply(env):
    assert _load(env, _file(env, _line(law_item(), build=_build(1))))["stopped"] is None
    path = _file(env, _line(law_item(body="changed"), law_item("law:L:new"), build=_build(2)))
    before = env.counts(), _recorded(env)
    preview = _load(env, path, fill_expected=True, dry_run=True)
    assert (env.counts(), _recorded(env)) == before
    applied = _load(env, path, fill_expected=True)
    assert preview["filled"] == applied["filled"] == 2
    for report in (preview, applied):
        assert [row["result"] for row in report["batches"][0]["items"]] == ["corrected", "recorded"]


@pytest.mark.parametrize("when", ["before_auth", "after_auth", "embedding"])
@pytest.mark.parametrize("day", [1, 9])
def test_owner_swap_does_not_reveal_new_build_or_state(env, monkeypatch, when, day):
    """다른 연결이 팩을 교체해도 새 소유자의 빌드와 판본 상태를 노출하지 않는다.

    미리보기는 잠금 없이 읽으므로 인가의 앞뒤에서 교체한다. 소유권과 판본은 고정한 한 시점에서 읽는다. 쓰기는
    인가부터 저장까지 ``write.lock``을 쥐므로(#331) 임베딩하는 동안에만 교체될 수 있다.
    """
    from concurrent.futures import ThreadPoolExecutor

    from opencrab.auth import Principal, create_user
    from opencrab.pack import load, write_gate
    from opencrab.pack.ownership import create_pack

    user = create_user(env.sql, "other-writer")
    replacement = Principal(user_id=user, is_local=False, disabled=False)
    path = _file(env, _line(law_item(), build=_build(day)))
    foreign = _file(env, _line(law_item(body="new owner"), build=_build(5, "private-build")))
    original = write_gate.authorize

    def swap():
        with principal_scope(env.principal):
            load.delete_pack(PACK, env.graph, env.docs, env.vec, sql=env.sql)
        create_pack(env.sql, user, PACK)
        with principal_scope(replacement):
            result = load_versions(PACK, foreign, graph=env.graph, docs=env.docs, vec=env.vec, sql=env.sql)
            assert result["stopped"] is None

    def replace_at_auth(*args, **kwargs):
        monkeypatch.setattr(write_gate, "authorize", original)
        with ThreadPoolExecutor(max_workers=1) as pool:
            if when == "before_auth":
                pool.submit(swap).result(timeout=30)
            result = original(*args, **kwargs)
            if when == "after_auth":
                pool.submit(swap).result(timeout=30)
        return result

    def replace_while_embedding(texts):
        monkeypatch.setattr(env.vec, "_ef", embed)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(swap).result(timeout=30)
        return embed(texts)

    dry_run = when != "embedding"
    if dry_run:
        monkeypatch.setattr(write_gate, "authorize", replace_at_auth)
    else:
        embed = env.vec._ef
        monkeypatch.setattr(env.vec, "_ef", replace_while_embedding)
    report = _load(env, path, dry_run=dry_run)
    assert _recorded(env)[0] == "private-build"
    assert "private-build" not in repr(report) and "state_digest" not in repr(report)
    if dry_run:
        assert report["stopped"] is None and len(report["batches"]) == 1
        assert report["batches"][0]["items"][0]["state"] == {"kind": "absent"}
    else:
        assert report["stopped"]["error"]["error"] == "pack_write_rejected"
    assert _load(env, path, dry_run=dry_run)["stopped"]["kind"] == "not_found"


@pytest.mark.parametrize("raw", [False, True])
def test_loader_rejects_outer_transaction_before_writing(env, raw, monkeypatch):
    from opencrab.versions.errors import VersionWriteError

    path = _file(env, _line(law_item(), build=_build(1)), _line(law_item(body="changed"), build=_build(1)))
    before = env.counts(), env.loader_rows()
    monkeypatch.setattr(lv, "_read_lines", lambda p: pytest.fail("바깥 트랜잭션에서 입력을 읽었다"))

    def check():
        with pytest.raises(VersionWriteError, match="version_write_unavailable") as refused:
            _load(env, path)
        detail = refused.value.payload()["detail"]
        assert "transaction" in detail and "line" in detail
        assert str(env.d) not in detail and path.name not in detail and PACK not in detail
        assert env.conn.in_transaction

    if raw:
        env.conn.execute("BEGIN")
        try:
            check()
        finally:
            env.conn.rollback()
    else:
        with shared_write_unit(env.sql):
            check()
    assert (env.counts(), env.loader_rows()) == before


def test_checkpoint_failure_log_is_sanitized(env, monkeypatch, caplog):
    secret = "private-checkpoint-message"

    def fail(_conn):
        raise RuntimeError(secret)

    monkeypatch.setattr(env.shared._checkpointer, "_checkpoint_if_wal_large", fail)
    result = _load(env, _file(env, _line(law_item(), build=_build(1))))
    assert result["batches"][0]["seq"] == 1 and env.scalar("SELECT last_seq FROM record_clock") == 1
    assert secret not in caplog.text and "Traceback" not in caplog.text
    assert "code=checkpoint_failed" in caplog.text


@pytest.mark.parametrize("effect", ["trigger", "cascade"])
@pytest.mark.parametrize("operation", ["load", "delete", "resume"])
def test_loader_table_unexpected_side_effects_are_refused(env, effect, operation):
    from opencrab.pack import load

    assert _load(env, _file(env, _line(law_item(), build=_build(1))))["stopped"] is None
    if operation == "resume":
        load._start_single_file_delete(env.shared, env.sql, env.principal, PACK, str(env.d))
    with shared_write_unit(env.sql) as conn:
        if effect == "trigger":
            conn.execute("CREATE TABLE witness(pack_id TEXT)")
            event = "UPDATE" if operation == "load" else "DELETE"
            conn.execute(f"CREATE TRIGGER unexpected AFTER {event} ON version_loader_builds "
                         "BEGIN DELETE FROM witness; END")
        else:
            conn.execute("CREATE TABLE witness(pack_id TEXT REFERENCES version_loader_builds(pack_id) ON DELETE CASCADE)")
        conn.execute("INSERT INTO witness VALUES (?)", (PACK,))
    before = env.counts(), env.loader_rows()
    if operation == "load":
        result = _load(env, _file(env, _line(law_item(), build=_build(2))))
        assert result["stopped"] is not None
    else:
        with principal_scope(env.principal), pytest.raises(RuntimeError):
            if operation == "resume":
                load._single_file_delete(env.shared, env.sql, env.principal, PACK, env.graph, env.docs,
                                         env.vec, True, 5)
            else:
                load.delete_pack(PACK, env.graph, env.docs, env.vec, sql=env.sql)
    assert env.scalar("SELECT count(*) FROM witness") == 1
    assert (env.counts(), env.loader_rows()) == before
