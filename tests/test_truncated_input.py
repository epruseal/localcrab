"""잘린 입력이 증분 마감까지 가지 않는다(#1022).

증분 마감은 입력에 없는 행을 지운다. 그래서 잘린 파일을 온전한 것으로 읽으면 없어진 뒷부분의 행이 지워진다.
두 가지를 본다. 전량 다시 쓰기가 잘린 파일을 남기지 않는 것과, 완결 표지가 있는 잘린 입력을 적재가 거부하는 것이다.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from opencrab.auth import principal_scope
from opencrab.pack import jsonl_io
from opencrab.pack import load as pack_load
from opencrab.pack.jsonl_io import (
    ShardedAppender,
    count_jsonl,
    iter_jsonl,
    jsonl_exists,
    jsonl_sealed,
    seal_jsonl,
    shard_paths,
    write_jsonl_sharded,
)
from opencrab.pack.load_versions import _read_lines
from tests.test_pack_load_r22_finalize_protect import _LAYOUTS
from tests.test_single_incremental_load import _FIRST, PACK, _Env


def _rows(tag, n):
    return [{"id": i, "tag": tag} for i in range(n)]


_LIMIT = 2 * (len(json.dumps(_rows("old", 1)[0])) + 1)  # 조각 하나에 두 줄이 든다
# 모양마다 행 수다. 옛 값과 새 값의 행은 tag가 달라 섞이면 드러난다.
_OLD = {"absent": None, "empty": 0, "base": 2, "two": 4, "four": 8}
_NEW = {"empty": 0, "base": 1, "two": 4, "three": 6}


@pytest.fixture
def p(tmp_path):
    return tmp_path / "nodes.jsonl"


def _seed(path, shape):
    count = _OLD[shape]
    if count is None:
        return None
    rows = _rows("old", count)
    files = write_jsonl_sharded(path, rows, limit=_LIMIT)
    assert len(files) == max(1, count // 2), "전제"
    return rows


def _read(path):
    """읽은 행, 없으면 `None`, 거부면 `"rejected"`."""
    try:
        return list(iter_jsonl(path)) if jsonl_exists(path) else None
    except RuntimeError:
        return "rejected"


def _temps(path):
    return [q for q in path.parent.iterdir() if q.name.startswith(".")]


# ───────────────────── 전량 다시 쓰기 ─────────────────────


def _bad_value():
    return [*_rows("new", 5), {"id": 5, "x": {1}}]


def _bad_text():
    return [*_rows("new", 5), {"id": 5, "x": "\ud800"}]


def _bad_source():
    yield from _rows("new", 5)
    raise OSError("원본을 읽지 못했다")


@pytest.mark.parametrize("sealed", [False, True])
@pytest.mark.parametrize("shape", sorted(_OLD))
@pytest.mark.parametrize(("records", "error"), [
    (_bad_value, TypeError), (_bad_text, UnicodeEncodeError), (_bad_source, OSError)])
def test_a_failed_rewrite_keeps_the_old_version(p, records, error, shape, sealed):
    """다섯 줄을 쓴 뒤 여섯째에서 실패한다. 종전에는 다섯 줄이 정상 파일로 남았다."""
    before = _seed(p, shape)
    if sealed and before is not None:
        seal_jsonl(p)
    with pytest.raises(error):
        write_jsonl_sharded(p, records(), limit=_LIMIT)
    assert _read(p) == before
    assert _temps(p) == []
    assert jsonl_sealed(p) is (sealed and before is not None)


class _Killed(BaseException):
    """프로세스가 멈춘 것과 같다. 이 뒤의 파일 작업은 하나도 실행되지 않는다."""


def _stop_at(monkeypatch, step):
    """`step`번째 파일 작업부터 모두 막는다. 실제로 끝난 작업의 수를 센다."""
    done = SimpleNamespace(count=0)

    def guard(real):
        def call(*args, **kwargs):
            if done.count >= step:
                raise _Killed
            done.count += 1
            return real(*args, **kwargs)
        return call

    monkeypatch.setattr(jsonl_io.os, "replace", guard(os.replace))
    monkeypatch.setattr(jsonl_io.shutil, "rmtree", guard(shutil.rmtree))
    for name in ("unlink", "touch"):
        monkeypatch.setattr(Path, name, guard(getattr(Path, name)))
    return done


@pytest.mark.parametrize("sealed", [False, True])
@pytest.mark.parametrize("new", sorted(_NEW))
@pytest.mark.parametrize("old", sorted(_OLD))
def test_stopping_anywhere_never_leaves_a_readable_mixture(tmp_path, monkeypatch, old, new, sealed):
    """이름 바꾸기, 지우기, 빈 base 만들기의 모든 지점에서 멈춘다. 되풀이한 쓰기는 닫힌다."""
    rows = _rows("new", _NEW[new])
    seen = set()
    for step in range(200):
        p = tmp_path / str(step) / "nodes.jsonl"
        before = _seed(p, old)
        if sealed and before is not None:
            seal_jsonl(p)
        with monkeypatch.context() as patch:
            _stop_at(patch, step)
            try:
                write_jsonl_sharded(p, rows, limit=_LIMIT)
                finished = True
            except _Killed:
                finished = False
        after = _read(p)
        assert after in (before, rows, "rejected"), (step, after)
        seen.add("old" if after == before else "new" if after == rows else "rejected")
        # 멈춘 자리에서 다시 시작한 쓰기도 도중에 멈출 수 있다.
        with monkeypatch.context() as patch:
            _stop_at(patch, 1)
            try:
                write_jsonl_sharded(p, rows, limit=_LIMIT)
            except _Killed:
                pass
        assert _read(p) in (before, rows, "rejected"), step
        left = _temps(p)
        assert write_jsonl_sharded(p, rows, limit=_LIMIT) == shard_paths(p)
        assert _read(p) == rows
        assert _temps(p) == left, "자기가 만든 것만 지운다"
        assert jsonl_sealed(p) is (sealed and before is not None)
        if finished:
            break
    else:
        pytest.fail("쓰기가 끝나지 않았다")
    assert "new" in seen or rows == before
    # 파일 여럿을 바꾸는 조합은 거부 상태를 실제로 지난다. 시험이 그 자리를 밟았다는 확인이다.
    if len(rows) > 2 or old in ("two", "four"):
        assert "rejected" in seen


@pytest.mark.parametrize("cut", ["shard", "line"])
def test_a_stopped_rewrite_does_not_revive_a_truncated_input(tmp_path, monkeypatch, cut):
    """표지가 이미 잘림을 알리는 파일을 다시 쓰다 멈춰도, 잘린 옛 행이 정상으로 돌아오지 않는다."""
    rows = _rows("new", 1)
    for step in range(200):
        p = tmp_path / str(step) / "nodes.jsonl"
        _seed(p, "four" if cut == "shard" else "base")
        seal_jsonl(p)
        _cut(p, cut)
        assert _read(p) == "rejected", "전제"
        with monkeypatch.context() as patch:
            _stop_at(patch, step)
            try:
                write_jsonl_sharded(p, rows, limit=_LIMIT)
                break
            except _Killed:
                pass
        assert _read(p) in (rows, "rejected"), step
    assert step > 1 and _read(p) == rows


def test_a_rewrite_can_read_the_file_that_it_replaces(p):
    """옛 파일을 읽으며 새 판본을 만든다. 종전에는 읽기 전에 비워졌다."""
    write_jsonl_sharded(p, _rows("old", 4))
    write_jsonl_sharded(p, (dict(row, tag="new") for row in iter_jsonl(p)))
    assert _read(p) == _rows("new", 4)


def test_a_rewrite_keeps_the_mode_bits(p):
    write_jsonl_sharded(p, _rows("old", 2))
    p.chmod(0o640)
    for path in write_jsonl_sharded(p, _rows("new", 6), limit=_LIMIT):
        assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_a_repeated_rewrite_keeps_the_mode_of_the_old_shards(p, monkeypatch):
    """멈춘 쓰기가 남긴 빈 base 는 기본 권한이다. 그것을 옛 권한으로 읽으면 가려 둔 내용이 열린다."""
    previous = os.umask(0o022)
    try:
        _seed(p, "two")
        for path in shard_paths(p):
            path.chmod(0o600)
        with monkeypatch.context() as patch:
            _stop_at(patch, 1)
            with pytest.raises(_Killed):
                write_jsonl_sharded(p, _rows("new", 6), limit=_LIMIT)
        assert stat.S_IMODE(p.stat().st_mode) == 0o644, "전제: 빈 base 가 남았다"
        for path in write_jsonl_sharded(p, _rows("new", 6), limit=_LIMIT):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        os.umask(previous)


def test_only_the_owner_can_open_a_version_that_is_being_written(p):
    seen = []

    def rows():
        yield from _rows("new", 2)
        seen.extend(stat.S_IMODE(q.stat().st_mode) for q in _temps(p))

    write_jsonl_sharded(p, rows())
    assert seen == [0o700]


def test_a_rewrite_does_not_touch_other_files_in_the_folder(p):
    """임시 이름이 정해져 있으면 다른 논리 파일의 조각을 덮고 지울 수 있다."""
    rows = _rows("old", 4)
    other = p.with_name(".nodes.jsonl.tmp")
    write_jsonl_sharded(p, rows)
    files = write_jsonl_sharded(other, rows, limit=_LIMIT)
    with pytest.raises(TypeError):
        write_jsonl_sharded(p, _bad_value(), limit=_LIMIT)
    assert _read(p) == rows
    write_jsonl_sharded(p, _rows("new", 6), limit=_LIMIT)
    assert shard_paths(other) == files and _read(other) == rows


def test_a_long_file_name_can_be_rewritten(tmp_path):
    p = tmp_path / ("n" * 244 + ".jsonl")
    for count in (2, 1):
        write_jsonl_sharded(p, _rows("new", count))
        assert _read(p) == _rows("new", count)


@pytest.mark.parametrize("broken", ["coexist", "gap"])
@pytest.mark.parametrize("new", sorted(_NEW))
def test_a_rewrite_closes_a_layout_that_was_already_broken(tmp_path, monkeypatch, new, broken):
    """이미 거부되던 배치에서 시작해도, 끝날 때까지 거부되고 끝나면 새 판본이다."""
    rows = _rows("new", _NEW[new])
    for step in range(200):
        p = tmp_path / str(step) / "nodes.jsonl"
        _seed(p, "four")
        if broken == "coexist":
            p.write_text('{"id": "옛 base"}\n', encoding="utf-8")
        else:
            p.with_name("nodes.01.jsonl").unlink()
        assert _read(p) == "rejected", "전제"
        with monkeypatch.context() as patch:
            _stop_at(patch, step)
            try:
                write_jsonl_sharded(p, rows, limit=_LIMIT)
                break
            except _Killed:
                pass
        assert _read(p) in (rows, "rejected"), step
    assert step > 1 and _read(p) == rows


def test_an_interrupted_read_modify_write_does_not_close_by_repeating(p, monkeypatch):
    """문서에 적은 한계다. 읽기부터 멈추므로 원본에서 다시 써야 한다. 멈춘 쓰기의 새 조각은 지우지 않는다."""
    _seed(p, "four")

    def again():
        return write_jsonl_sharded(p, (dict(row, tag="new") for row in iter_jsonl(p)), limit=_LIMIT)

    with monkeypatch.context() as patch:
        _stop_at(patch, 3)
        with pytest.raises(_Killed):
            again()
    left = _temps(p)
    assert [len(list(q.iterdir())) for q in left] == [2], "전제: 옮기지 못한 새 조각이 있다"
    with pytest.raises(RuntimeError, match="원본에서 전량을 다시 쓴다"):
        again()
    assert _temps(p) == left and len(list(left[0].iterdir())) == 2
    write_jsonl_sharded(p, _rows("new", 8), limit=_LIMIT)
    assert _read(p) == _rows("new", 8)


# ───────────────────── 완결 표지 ─────────────────────


def _cut(path, how):
    files = [q for q in sorted(path.parent.iterdir()) if q.name.startswith("nodes") and q.suffix == ".jsonl"]
    if how == "shard":
        files[-1].unlink()
    elif how == "line":
        lines = files[-1].read_bytes().splitlines(keepends=True)
        files[-1].write_bytes(b"".join(lines[:-1]))
    elif how == "extra":
        files[-1].with_name(f"nodes.{len(files):02d}.jsonl").write_text('{"id": 99}\n', encoding="utf-8")
    else:
        for q in files:
            q.unlink()


_READERS = {
    "iter_jsonl": lambda q: list(iter_jsonl(q)),
    "iter_jsonl_missing_ok": lambda q: list(iter_jsonl(q, missing_ok=True)),
    "count_jsonl": count_jsonl,
    "logical_sha256": jsonl_io.logical_sha256,
    "jsonl_exists": jsonl_exists,
    "versions": _read_lines,
}


@pytest.mark.parametrize("reader", sorted(_READERS))
@pytest.mark.parametrize("how", ["shard", "line", "extra", "all"])
def test_every_reader_refuses_an_input_that_differs_from_its_seal(p, how, reader):
    _seed(p, "four")
    seal_jsonl(p)
    assert _read(p) == _rows("old", 8), "표지가 맞으면 그대로 읽는다"
    _cut(p, how)
    with pytest.raises(RuntimeError, match="완결 표지와 파일이 다르다"):
        _READERS[reader](p)


def test_an_unsealed_input_reads_as_before(p):
    """표지가 없으면 견줄 것이 없다. 마지막 조각이 없어도 지금처럼 읽힌다."""
    _seed(p, "four")
    _cut(p, "shard")
    assert _read(p) == _rows("old", 6)


@pytest.mark.parametrize("raw", [b"", b"{", b"[]", b"{}", b"\xff", b'{"files": 3}', b'{"files": null}'])
def test_an_unreadable_seal_is_not_a_missing_one(p, raw):
    _seed(p, "base")
    seal_jsonl(p).write_bytes(raw)
    with pytest.raises(RuntimeError, match="완결 표지"):
        shard_paths(p)


def test_a_seal_that_cannot_be_read_is_not_a_missing_one(p):
    """대상이 없어진 링크와, 파일 없이 빈 목록만 적힌 표지다."""
    _seed(p, "base")
    seal = seal_jsonl(p)
    saved = seal.with_name("saved-seal")
    seal.rename(saved)
    seal.symlink_to(saved.name)
    assert _read(p) == _rows("old", 2)
    saved.unlink()
    assert jsonl_sealed(p) and _read(p) == "rejected"
    p.unlink()
    seal.unlink()
    seal.write_text('{"files": []}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="완결 표지"):
        list(iter_jsonl(p, missing_ok=True))


def test_a_shard_lost_after_a_stopped_rewrite_is_still_found(p, monkeypatch):
    """새 판본의 앞 조각들이 옛 조각과 크기까지 같다. 새 표지를 쓰기 전에 멈추고, 그 뒤 마지막 조각이 없어진다."""
    _seed(p, "four")
    seal = seal_jsonl(p)
    last = p.with_name("nodes.04.jsonl")
    replace = os.replace

    def stop(src, dst):
        if dst == seal and last.exists():
            raise OSError("표지를 쓰지 못했다")
        return replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(jsonl_io.os, "replace", stop)
        with pytest.raises(OSError, match="표지를 쓰지 못했다"):
            write_jsonl_sharded(p, _rows("new", 10), limit=_LIMIT)
    assert _read(p) == "rejected"
    last.unlink()
    assert _read(p) == "rejected"


def test_a_copy_that_moves_the_seal_first_is_refused_until_it_ends(tmp_path):
    """표지를 나중에 옮기면 끊긴 복사가 표지 없는 정상 입력으로 읽힌다."""
    source = tmp_path / "source" / "nodes.jsonl"
    files = write_jsonl_sharded(source, _rows("new", 8), limit=_LIMIT)
    seal = seal_jsonl(source)
    for name, order, partial in (("seal-last", [*files, seal], _rows("new", 6)),
                                 ("seal-first", [seal, *files], "rejected")):
        target = tmp_path / name / "nodes.jsonl"
        target.parent.mkdir()
        for path in order[:order.index(files[3])]:
            shutil.copy2(path, target.parent / path.name)
        assert _read(target) == partial, name
        for path in order:
            shutil.copy2(path, target.parent / path.name)
        assert _read(target) == _rows("new", 8), name


def test_a_rewrite_renews_a_seal_but_does_not_create_one(p):
    write_jsonl_sharded(p, _rows("old", 2), limit=_LIMIT)
    assert not jsonl_sealed(p)
    seal_jsonl(p)
    for count in (8, 1, 0):
        write_jsonl_sharded(p, _rows("new", count), limit=_LIMIT)
        assert jsonl_sealed(p) and _read(p) == _rows("new", count)


def test_sealing_again_accepts_a_deliberate_edit(p):
    _seed(p, "four")
    seal_jsonl(p)
    _cut(p, "shard")
    seal_jsonl(p)
    assert _read(p) == _rows("old", 6)


def test_there_is_nothing_to_seal_without_a_file(p):
    with pytest.raises(FileNotFoundError):
        seal_jsonl(p)
    assert not jsonl_sealed(p)


def test_appending_to_a_sealed_file_is_refused(p):
    """이어 쓰기는 도중에 멈춘 앞부분을 남긴다. 전량 표지와 함께 쓰면 잘린 입력이 표지를 얻는다."""
    _seed(p, "base")
    seal_jsonl(p)
    before = p.read_bytes()
    with pytest.raises(RuntimeError, match="이어 쓰지 않는다"):
        ShardedAppender(p)
    assert p.read_bytes() == before and _read(p) == _rows("old", 2)


# ───────────────────── 적재 ─────────────────────


@pytest.fixture(params=_LAYOUTS)
def env(request, tmp_path, monkeypatch):
    env = _Env(request.param, tmp_path / request.param, monkeypatch)
    try:
        env.run(*_FIRST, env.d / "initial")
        yield env
    finally:
        env.close()


def _inputs(env, cut=None):
    """새 값을 담은 입력 셋. `cut`인 파일만 표지를 만든 뒤 마지막 줄을 뺀다."""
    nodes, edges, chunks = _FIRST
    nodes = [dict(row, label=row["label"] + " 새 값") for row in nodes]
    chunks = [dict(row, text=row["text"] + " 새 값") for row in chunks]
    work = env.d / "work"
    work.mkdir()
    out = {}
    for name, rows in (("nodes", nodes), ("edges", edges), ("chunks", chunks)):
        path = work / f"{name}.jsonl"
        write_jsonl_sharded(path, rows)
        seal_jsonl(path)
        if name == cut:
            lines = path.read_bytes().splitlines(keepends=True)
            path.write_bytes(b"".join(lines[:-1]))
        out[name] = path
    return out


def _loaders(env, files, live):
    id_map = {key: (space, node_type) for key, (node_type, space, _props) in live["nodes"].items()}
    return {
        "load_nodes": ("nodes", lambda: pack_load.load_nodes(PACK, files["nodes"], env.builder, {})),
        "load_nodes_incremental": ("nodes", lambda: pack_load.load_nodes_incremental(
            PACK, files["nodes"], env.builder, {}, live["nodes"], env.graph, env.docs,
            live["doc_node_spaces"], vec=env.vec, sql=env.sql)),
        "load_edges": ("edges", lambda: pack_load.load_edges(PACK, files["edges"], env.builder, id_map)),
        "load_chunks": ("chunks", lambda: pack_load.load_chunks(
            PACK, files["chunks"], env.vec, env.docs, sql=env.sql)),
        "load_chunks_incremental": ("chunks", lambda: pack_load.load_chunks_incremental(
            PACK, files["chunks"], env.vec, env.docs, live["chunks"], sql=env.sql)),
    }


_LOADERS = {"load_nodes": "nodes", "load_nodes_incremental": "nodes", "load_edges": "edges",
            "load_chunks": "chunks", "load_chunks_incremental": "chunks"}


@pytest.mark.parametrize("name", sorted(_LOADERS))
def test_a_loader_refuses_a_truncated_input_before_it_changes_a_row(env, name):
    files = _inputs(env, cut=_LOADERS[name])
    before = env.snapshot()
    with principal_scope(env.principal):
        live = pack_load.live_pack_state(PACK, env.graph, env.docs, env.vec)
        with pytest.raises(RuntimeError, match="완결 표지와 파일이 다르다"):
            _loaders(env, files, live)[name][1]()
    assert env.snapshot() == before


def test_a_sealed_complete_input_loads_as_usual(env, caplog):
    """대조군. 같은 입력이 온전하면 새 값이 들어가고 미확인 기록이 없다."""
    files = _inputs(env)
    caplog.set_level(logging.INFO, logger=pack_load.log.name)
    with principal_scope(env.principal):
        live = pack_load.live_pack_state(PACK, env.graph, env.docs, env.vec)
        loaders = _loaders(env, files, live)
        nodes = loaders["load_nodes_incremental"][1]()
        chunks = loaders["load_chunks_incremental"][1]()
    assert (nodes[1], nodes[4]) == (len(_FIRST[0]), 0)
    assert (chunks[1], chunks[4]) == (len(_FIRST[2]), 0)
    assert "reason=input_unsealed" not in caplog.text


@pytest.mark.parametrize("name", sorted(_LOADERS))
def test_an_unsealed_input_leaves_a_record(env, caplog, name):
    files = _inputs(env)
    for path in files.values():
        path.with_name(path.name + ".seal").unlink()
    caplog.set_level(logging.INFO, logger=pack_load.log.name)
    with principal_scope(env.principal):
        live = pack_load.live_pack_state(PACK, env.graph, env.docs, env.vec)
        _loaders(env, files, live)[name][1]()
    assert f"file={_LOADERS[name]}.jsonl reason=input_unsealed" in caplog.text


def test_skipping_chunks_without_a_vector_store_still_checks_the_input(tmp_path, monkeypatch, caplog):
    """벡터 저장소가 없으면 청크를 건너뛰고 0건을 돌려준다. 틀린 입력까지 0건 성공이 되면 안 된다."""
    env = _Env("five", tmp_path / "five", monkeypatch)
    down = SimpleNamespace(available=False)
    caplog.set_level(logging.INFO, logger=pack_load.log.name)
    try:
        path = _inputs(env)["chunks"]

        def skipped():
            with principal_scope(env.principal):
                return pack_load.load_chunks(PACK, path, down, env.docs, sql=env.sql)

        assert skipped() == (0, 0)
        assert "reason=input_unsealed" not in caplog.text
        lines = path.read_bytes().splitlines(keepends=True)
        path.write_bytes(b"".join(lines[:-1]))
        with pytest.raises(RuntimeError, match="완결 표지와 파일이 다르다"):
            skipped()
        # 표지가 없으면 잘림은 알 수 없다. 확인하지 못했다는 기록만 는다.
        path.with_name(path.name + ".seal").unlink()
        assert skipped() == (0, 0)
        assert "file=chunks.jsonl reason=input_unsealed" in caplog.text
        # 표지가 없어도 배치가 잘못된 입력은 거부한다(#1353).
        path.with_name("chunks.03.jsonl").write_text("{}\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="base와 shard가 동시에 존재"):
            skipped()
    finally:
        env.close()
