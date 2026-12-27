"""잘린 벡터 진단(#967). 벡터 표는 실제 ``SqliteVecStore``로 만들고 토크나이저와 원격만 가짜다.

가짜 모델은 낱말마다 고정 벡터를 두고 평균한다. 글의 뒤로 갈수록 다른 낱말을 쓰므로 앞부분의 벡터와 전체의
벡터가 다르다. 옛 폴백은 시작 토큰을 넣어 앞 512토큰만 읽는다.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import sqlite3
import types

import numpy as np
import pytest

from opencrab.stores.resilient_embedding import _split_windows
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from scripts import find_truncated_vectors as tool

DIM = 64
TABLE = "vectors_kure"
SECRET = "비밀표지"


def _unit(vector):
    vector = np.asarray(vector, dtype=np.float64)
    return vector / np.linalg.norm(vector)


def _word_vector(word, model="kure", cache={}):  # noqa: B006
    if (word, model) not in cache:
        seed = int.from_bytes(hashlib.sha256(f"{model}:{word}".encode()).digest()[:8], "big")
        cache[word, model] = np.random.default_rng(seed).normal(size=DIM)
    return cache[word, model]


def _embed_words(words, model="kure"):
    return _unit(np.sum([_word_vector(word, model) for word in words], axis=0))


def _pool(vectors):
    return _unit(np.mean(vectors, axis=0))


class FakeTokenizer:
    """낱말 하나가 토큰 하나다. 시작과 끝 토큰을 더한다."""

    def __init__(self, *_args):
        pass

    def count(self, text):
        if "세지못함" in text:
            raise ValueError("토큰을 세지 못했다")
        return len(text.split()) + 2


class FakeRemote:
    def __init__(self, model="kure", limit=None):
        self.model, self.requests, self.fail_after, self.limit = model, [], None, limit
        self.refuse, self.refusals = None, 0

    def __call__(self, texts):
        if self.fail_after is not None and len(self.requests) >= self.fail_after:
            raise TimeoutError(f"no answer for {texts[0]}")
        if self.refuse and self.refusals and any(self.refuse in text for text in texts):
            self.refusals -= 1
            raise TimeoutError(f"no answer for {texts[0]}")
        self.requests.append(list(texts))
        return [_embed_words(text.split()[: self.limit], self.model).tolist() for text in texts]


def old_fallback(text, *, split=True):
    windows = _split_windows(text) if split else [text]
    noise = np.random.default_rng(1).normal(scale=1e-3, size=DIM)
    return _pool([_embed_words(window.split()[: tool.LIMIT - 1]) for window in windows]) + noise


def new_fallback(text):
    """#657 뒤의 폴백. 창을 한도 안으로 나눠 토큰 수로 가중 평균한다."""
    pooled = []
    for window in _split_windows(text):
        words = window.split()
        parts = [words[i : i + 300] for i in range(0, len(words), 300)]
        pooled.append(_unit(np.sum([len(part) * _embed_words(part) for part in parts], axis=0)))
    return _pool(pooled)


def remote_vector(text):
    return _pool([_embed_words(window.split()) for window in _split_windows(text)])


def document(name, words):
    rng = random.Random(name)
    return " ".join(f"{name}{i // 200}w{rng.randrange(40):02d}" for i in range(words))


def build(folder, rows, *, extra=None):
    """rows: id -> (글, 벡터, 팩)."""
    folder.mkdir(exist_ok=True)
    path = folder / "single.db"
    store = SqliteVecStore(db_path=str(path), embedding_function=lambda texts: [], dim=DIM, collection_name=TABLE)
    store.upsert_precomputed(
        [text for text, _, _ in rows.values()], [{"pack_id": pack, "space": "concept"} for _, _, pack in rows.values()],
        list(rows), [list(map(float, vector)) for _, vector, _ in rows.values()])
    store.close()
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE packs (pack_id TEXT, incarnation TEXT)")
    conn.execute("INSERT INTO packs VALUES ('p', 'inc-p')")
    for statement in extra or ():
        conn.execute(statement)
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    assert sorted(item.name for item in folder.iterdir() if item.name.startswith("single.db")) == ["single.db"]
    return path


def short_rows(count=30):
    texts = {f"short{i}": document(f"s{i}", 40) for i in range(count)}
    return {name: (text, remote_vector(text), "p") for name, text in texts.items()}


def cut_rows(count, words=900):
    texts = {f"cut{i}": document(f"c{i}", words) for i in range(count)}
    return {name: (text, old_fallback(text), "p") for name, text in texts.items()}


class Session:
    def __init__(self, path, run_dir, embed=None, model="m"):
        self.embed = embed or FakeRemote()
        self.source = tool.Source(path, TABLE, DIM)
        self.lines = []
        gguf = run_dir.parent / "model.gguf"
        gguf.write_bytes(b"fake")
        try:
            self.run = tool.Run(run_dir, tool.binding(self.source, model, "http://user:pw@host/v1", str(gguf)))
        except BaseException:
            self.source.close()
            raise

    def go(self, **kwargs):
        try:
            return tool.diagnose(self.source, FakeTokenizer(), tool.Remote(self.embed, DIM), self.run,
                                 say=self.lines.append, **kwargs)
        finally:
            self.run.close()
            self.source.close()


def read_rows(run_dir):
    return {row["id"]: row for row in map(json.loads, (run_dir / "rows.jsonl").read_text("utf-8").splitlines())}


def manifest(run_dir):
    return json.loads((run_dir / "manifest.json").read_text("utf-8"))


# 9000자를 넘는 글(낱말 하나가 열 글자쯤이다)
MANY = 2600


def test_rows_are_split_into_cut_normal_and_hold(tmp_path) -> None:
    long_text = {name: document(name, words) for name, words in {
        "remote": 900, "cut": 900, "cutwin": MANY, "cutfirst": MANY, "cuttail": 810, "pooled": 900,
        "pooledwin": MANY, "other": 900}.items()}
    # 앞 창은 낱말이 길어 적고 뒤 창은 짧아 많다. 창 평균과 글 전체의 평균이 크게 다르다.
    long_text["unsplit"] = " ".join([word + "x" * 25 for word in document("a", 280).split()] + [document("b", 1300)])
    assert len(_split_windows(long_text["cutwin"])) > 1
    assert len(long_text["cuttail"]) > 9000 and len(_split_windows(long_text["cuttail"])) == 1
    rows = short_rows()
    rows.update({
        "remote": (long_text["remote"], remote_vector(long_text["remote"]), "p"),
        "cut": (long_text["cut"], old_fallback(long_text["cut"]), "p"),
        "cutwin": (long_text["cutwin"], old_fallback(long_text["cutwin"]), "p"),
        # 9000자 분할이 들어오기 전의 폴백은 글 전체를 한 번에 넣고 잘랐다.
        "cutfirst": (long_text["cutfirst"], old_fallback(long_text["cutfirst"], split=False), "p"),
        "cuttail": (long_text["cuttail"], old_fallback(long_text["cuttail"]), "p"),
        "pooled": (long_text["pooled"], new_fallback(long_text["pooled"]), "p"),
        "pooledwin": (long_text["pooledwin"], new_fallback(long_text["pooledwin"]), "p"),
        "other": (long_text["other"], _embed_words(long_text["other"].split(), "another"), "p"),
        # 9000자 분할이 들어오기 전의 원격은 글 전체를 한 번에 읽었다.
        "unsplit": (long_text["unsplit"], _embed_words(long_text["unsplit"].split()), "p"),
    })
    # 창마다 512토큰 안이지만 글 전체는 넘는다. 분할 전의 폴백만 이런 글을 잘랐다.
    sparse = " ".join(word + "x" * 20 for word in document("sparse", 600).split())
    assert len(_split_windows(sparse)) > 1
    assert all(FakeTokenizer().count(window) <= tool.LIMIT for window in _split_windows(sparse))
    rows["cutsparse"] = (sparse, old_fallback(sparse, split=False), "p")
    path = build(tmp_path / "set", rows)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    names = sorted(item.name for item in path.parent.iterdir())

    session = Session(path, tmp_path / "run")
    assert session.go() is True

    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert sorted(item.name for item in path.parent.iterdir()) == names
    found = read_rows(tmp_path / "run")
    assert {name: row["class"] for name, row in found.items()} == {
        "remote": "normal", "cut": "cut", "cutwin": "cut", "cutfirst": "cut", "cuttail": "cut",
        "pooled": "normal", "pooledwin": "normal", "other": "hold", "unsplit": "hold", "cutsparse": "cut"}
    assert (found["other"]["reason"], found["unsplit"]["reason"]) == ("far", "unsplit")
    source = tool.Source(path, TABLE, DIM)
    metas = dict(source.conn.execute(f"SELECT node_id, metadata FROM {TABLE}"))
    source.close()
    assert list(found) == sorted(found, key=lambda name: hashlib.sha256(name.encode()).hexdigest())
    for name, row in found.items():
        text, vector, _ = rows[name]
        assert (row["pack"], row["incarnation"]) == ("p", "inc-p")
        assert row["text_sha"] == hashlib.sha256(text.encode()).hexdigest()
        assert row["meta_sha"] == hashlib.sha256(metas[name].encode()).hexdigest()
        assert row["vector_sha"] == hashlib.sha256(np.asarray(vector, dtype="<f4").tobytes()).hexdigest()
        assert ("new_vector" in row) == (row["class"] == "cut")
        if row["class"] == "cut":
            blob = base64.b64decode(row["new_vector"])
            assert row["new_vector_sha"] == hashlib.sha256(blob).hexdigest()
            assert np.frombuffer(blob, dtype="<f4") == pytest.approx(remote_vector(text), abs=1e-6)
    last = json.loads(session.lines[-1])
    assert last == {"complete": True, "candidates": 10, "done": 10, "cut": 5, "normal": 3,
                    "hold": {"far": 1, "unsplit": 1}}
    done = manifest(tmp_path / "run")
    assert done["complete"] and done["rows"] == 10
    assert done["rows_sha256"] == hashlib.sha256((tmp_path / "run" / "rows.jsonl").read_bytes()).hexdigest()


def test_rows_that_cannot_be_judged_or_changed_are_only_counted(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(tool, "REMOTE_LIMIT", 4000)
    text = document("x", 900)
    vector = old_fallback(text)
    rows = short_rows()
    rows.update({
        "unowned": (text, vector, ""), "owned": (f"{text} {document('y', 90)} {SECRET}", vector, "p"), "good": (text, vector, "p"),
        "huge": (" ".join(["a"] * 4400), _embed_words(["a"]), "p"), "odd": (text + " 세지못함", vector, "p"),
        "blank": (" ", vector, "p"),
    })
    path = build(tmp_path / "set", rows, extra=[
        "CREATE TABLE content_sources (source_id TEXT)", "INSERT INTO content_sources VALUES ('owned')"])
    session = Session(path, tmp_path / "run")
    session.go()

    assert not any(SECRET in text for request in session.embed.requests for text in request)
    assert list(read_rows(tmp_path / "run")) == ["good"]
    counts = manifest(tmp_path / "run")["scan"]["counts"]
    assert counts["rows"] == len(rows)
    assert {key: counts[key] for key in ("long", "long_unowned", "long_protected", "no_text", "tokenize_failed")} == {
        "long": 4, "long_unowned": 1, "long_protected": 1, "no_text": 1, "tokenize_failed": 1}
    assert counts["long_over_remote_limit"] == 1


@pytest.mark.parametrize(("tokens", "expected"), [(tool.LIMIT, 0), (tool.LIMIT + 1, 1)])
def test_only_texts_over_the_limit_are_candidates(tmp_path, tokens, expected) -> None:
    text = document("edge", tokens - 2)
    path = build(tmp_path / "set", {**short_rows(), "edge": (text, remote_vector(text), "p")})
    Session(path, tmp_path / "run").go()
    assert len(manifest(tmp_path / "run")["scan"]["candidates"]) == expected


def test_the_length_filter_never_drops_a_text_over_the_limit() -> None:
    # 글자 하나가 토큰 하나인 가장 촘촘한 글과, 정규화하면 여러 글자가 되는 글자.
    assert not tool.may_exceed("가" * (tool.LIMIT - 3))
    assert tool.may_exceed("가" * (tool.LIMIT - 2))
    assert tool.may_exceed("\ufdfa" * 40)
    # 토크나이저가 합치지 않을 수도 있는, 정규화하면 짧아지는 글자.
    assert tool.may_exceed("\u1100\u1161" * 300)


def test_head_is_the_longest_part_that_the_old_fallback_read() -> None:
    words = document("h", 900).split()
    part = tool.head(FakeTokenizer(), " ".join(words))
    # 시작 토큰까지 512개를 읽고 끝 토큰은 읽지 못했다.
    assert part.split() == words[: tool.LIMIT - 1]
    whole = " ".join(words[:100])
    assert tool.head(FakeTokenizer(), whole) == whole


@pytest.mark.parametrize(
    ("same", "cut", "expected"),
    [
        (0.9995, None, ("normal", "same")),
        (0.90, 0.999, ("cut", "head")),
        (0.985, 0.999, ("cut", "head")),
        (0.995, 0.999, ("hold", "close")),
        (0.98, 0.93, ("normal", "whole")),
        (0.89, 0.80, ("hold", "far")),
        # 옛 양자화의 폴백이 자른 벡터이거나, #657 뒤에 창으로 나눠 합친 벡터다.
        (0.93, 0.98, ("hold", "head")),
        (float("nan"), float("nan"), ("hold", "far")),
    ],
)
def test_classification_compares_the_two_sides(same, cut, expected) -> None:
    assert tool.classify(same, cut) == expected


@pytest.mark.parametrize(
    ("same", "cut", "unsplit", "expected"),
    [
        (0.90, 0.999, 0.90, ("cut", "head")),
        # 앞부분과 글 전체를 한 번에 넣은 벡터가 서로 비슷하면 어느 쪽이 만들었는지 모른다.
        (0.70, 0.9999, 1.0, ("hold", "unsplit")),
        (0.70, 1.0, 0.9999, ("hold", "unsplit")),
        (0.93, 0.80, 0.999, ("hold", "unsplit")),
        (0.985, 0.90, 0.99, ("normal", "whole")),
        (0.88, 0.80, 0.89, ("hold", "far")),
    ],
)
def test_a_vector_that_may_be_an_unsplit_remote_one_is_not_cut(same, cut, unsplit, expected) -> None:
    assert tool.classify(same, cut, unsplit) == expected


def test_a_vector_near_the_head_but_not_equal_is_held_with_a_new_vector(tmp_path) -> None:
    text = document("q", 900)
    vector = old_fallback(text)
    blurred = _unit(vector + 0.25 * _unit(np.random.default_rng(3).normal(size=DIM)))
    path = build(tmp_path / "set", {**short_rows(5), "q": (text, blurred, "p")})
    Session(path, tmp_path / "run").go()
    row = read_rows(tmp_path / "run")["q"]
    assert (row["class"], row["reason"]) == ("hold", "head") and 0.9 < row["cut"] < 0.99
    assert np.frombuffer(base64.b64decode(row["new_vector"]), dtype="<f4") == pytest.approx(remote_vector(text), abs=1e-6)


def test_another_remote_model_stops_before_any_comparison(tmp_path) -> None:
    path = build(tmp_path / "set", {**short_rows(), **cut_rows(2)})
    session = Session(path, tmp_path / "run", FakeRemote("another"))
    with pytest.raises(tool.StopRunError, match="원격 모델"):
        session.go()
    assert read_rows(tmp_path / "run") == {}
    assert manifest(tmp_path / "run")["control"]["passed"] is False
    assert not manifest(tmp_path / "run")["complete"]


@pytest.mark.parametrize("limit", [tool.LIMIT - 1, 700, 880])
def test_a_remote_that_cuts_long_input_stops_before_any_comparison(tmp_path, limit) -> None:
    path = build(tmp_path / "set", {**short_rows(), **cut_rows(2)})
    with pytest.raises(tool.StopRunError, match="뒷부분"):
        Session(path, tmp_path / "run", FakeRemote(limit=limit)).go()
    assert read_rows(tmp_path / "run") == {}


def test_no_short_text_stops_because_the_remote_cannot_be_checked(tmp_path) -> None:
    path = build(tmp_path / "set", cut_rows(1))
    with pytest.raises(tool.StopRunError, match="짧은 글"):
        Session(path, tmp_path / "run").go()


def test_a_remote_failure_stops_and_the_same_command_resumes(tmp_path) -> None:
    path = build(tmp_path / "set", {**short_rows(5), **cut_rows(4)})
    embed = FakeRemote()
    embed.fail_after = 5 + 1 + 2 * 2 + 1  # 대조군 다섯, 긴 글 확인 하나, 두 행을 끝내고 셋째 행의 앞부분에서 실패
    with pytest.raises(tool.StopRunError, match="폴백을 쓰지 않고"):
        Session(path, tmp_path / "run", embed).go()
    first = read_rows(tmp_path / "run")
    assert len(first) == 2 and not manifest(tmp_path / "run")["complete"]

    again = Session(path, tmp_path / "run")
    assert again.go() is True
    assert len(again.embed.requests) == 5 + 1 + 2 * 2
    rows = read_rows(tmp_path / "run")
    assert len(rows) == 4 and {name: rows[name] for name in first} == first
    assert {row["class"] for row in rows.values()} == {"cut"}


@pytest.mark.parametrize(("refusals", "expected"), [(1, "cut"), (100, "hold")])
def test_a_text_that_the_remote_refuses_does_not_block_the_rest(tmp_path, refusals, expected) -> None:
    rows = {**short_rows(5), **cut_rows(3)}
    # 가장 긴 글은 원격 확인에 쓰인다. 거절당하는 글과 겹치지 않게 따로 둔다.
    longest = document("top", 950)
    path = build(tmp_path / "set", {**rows, "top": (longest, old_fallback(longest), "p")})
    embed = FakeRemote()
    embed.refuse, embed.refusals = "c1", refusals
    assert Session(path, tmp_path / "run", embed).go() is True
    found = read_rows(tmp_path / "run")
    assert found.pop("cut1")["class"] == expected
    assert {row["class"] for row in found.values()} == {"cut"} and len(found) == 3


def test_two_runs_cannot_share_a_folder(tmp_path) -> None:
    path = build(tmp_path / "set", {**short_rows(5), **cut_rows(1)})
    first = Session(path, tmp_path / "run")
    with pytest.raises(tool.StopRunError, match="다른 실행"):
        Session(path, tmp_path / "run")
    assert first.go() is True


def test_a_database_changed_during_the_run_is_not_complete(tmp_path) -> None:
    path = build(tmp_path / "set", {**short_rows(5), **cut_rows(1)})
    session = Session(path, tmp_path / "run")
    os.utime(path, ns=(1, 1))
    with pytest.raises(tool.StopRunError, match="바뀌었다"):
        session.go()
    assert not manifest(tmp_path / "run")["complete"]

    # WAL에만 쓴 변경은 본체의 크기와 시각을 바꾸지 않는다.
    session = Session(path, tmp_path / "run2")
    writer = sqlite3.connect(path)
    writer.execute("UPDATE packs SET incarnation = 'inc-new'")
    writer.commit()
    with pytest.raises(tool.StopRunError, match="바뀌었다"):
        session.go()
    writer.close()
    assert not manifest(tmp_path / "run2")["complete"]


def test_a_finished_run_whose_rows_changed_is_not_reported_as_complete(tmp_path) -> None:
    path = build(tmp_path / "set", {**short_rows(5), **cut_rows(2)})
    Session(path, tmp_path / "run").go()
    rows_path = tmp_path / "run" / "rows.jsonl"
    rows_path.write_bytes(rows_path.read_bytes().splitlines(keepends=True)[0])
    with pytest.raises(tool.StopRunError, match="행 기록이 바뀌었다"):
        Session(path, tmp_path / "run")


def test_a_start_that_was_killed_or_raced_leaves_a_usable_folder(tmp_path, monkeypatch) -> None:
    path = build(tmp_path / "set", {**short_rows(5), **cut_rows(1)})
    folder = tmp_path / "run"
    folder.mkdir()
    (folder / "rows.jsonl").write_bytes(b"")
    (folder / "manifest.tmp").write_text("{", "utf-8")
    # 늦게 온 실행이 manifest.json이 없다고 본 뒤에도, 잠그지 못하면 아무것도 적지 않는다.
    exists = tool.Path.exists
    first = Session(path, folder)
    written = (folder / "manifest.json").read_bytes()
    with monkeypatch.context() as patch, pytest.raises(tool.StopRunError, match="다른 실행"):
        patch.setattr(tool.Path, "exists", lambda item: item.name != "manifest.json" and exists(item))
        patch.setattr(tool.Path, "iterdir", lambda _item: iter(()))
        Session(path, folder, model="other")
    assert (folder / "manifest.json").read_bytes() == written
    assert first.go() is True

    (folder / "manifest.json").unlink()
    with pytest.raises(tool.StopRunError, match="행 기록만"):
        Session(path, folder)


def test_a_time_limit_leaves_an_unfinished_run_that_resumes(tmp_path) -> None:
    path = build(tmp_path / "set", {**short_rows(5), **cut_rows(4)})
    ticks = iter(range(0, 100000, 30))
    session = Session(path, tmp_path / "run")
    assert session.go(max_seconds=100, clock=lambda: float(next(ticks))) is False
    partial = json.loads(session.lines[-1])
    assert partial["complete"] is False and 0 < partial["done"] < 4 and partial["minutes_left"] > 0
    assert not manifest(tmp_path / "run")["complete"]

    assert Session(path, tmp_path / "run").go() is True
    assert len((tmp_path / "run" / "rows.jsonl").read_text("utf-8").splitlines()) == 4
    done = Session(path, tmp_path / "run")
    assert done.go() is True and done.embed.requests == []


def test_a_line_cut_by_a_kill_is_done_again(tmp_path) -> None:
    path = build(tmp_path / "set", {**short_rows(5), **cut_rows(3)})
    Session(path, tmp_path / "run").go()
    rows_path = tmp_path / "run" / "rows.jsonl"
    whole = rows_path.read_bytes()
    rows_path.write_bytes(whole[:-20])
    state = manifest(tmp_path / "run")
    state["complete"] = False
    (tmp_path / "run" / "manifest.json").write_text(json.dumps(state), "utf-8")

    Session(path, tmp_path / "run").go()
    assert rows_path.read_bytes() == whole


def test_a_run_folder_is_bound_to_its_database_and_remote(tmp_path, monkeypatch) -> None:
    path = build(tmp_path / "set", {**short_rows(5), **cut_rows(1)})
    Session(path, tmp_path / "run").go()
    with pytest.raises(tool.StopRunError, match="새 폴더"):
        Session(path, tmp_path / "run", model="other")
    other = build(tmp_path / "set2", {**short_rows(6), **cut_rows(1)})
    with pytest.raises(tool.StopRunError, match="새 폴더"):
        Session(other, tmp_path / "run")
    for owner, name, value in [
        (tool, "LIMIT", 500), (tool, "REMOTE_LIMIT", 4096), (tool, "SAME", 0.9), (tool, "MARGIN", 0.1),
        (tool, "NEAR", 0.1), (tool, "HEAD", 0.1), (tool, "CONTROL_ROWS", 2), (tool.resilient_embedding, "EMBED_WINDOW_CHARS", 8000),
        (tool.os.path, "getsize", lambda _path: 1),
    ]:
        with monkeypatch.context() as patch, pytest.raises(tool.StopRunError, match="새 폴더"):
            patch.setattr(owner, name, value)
            Session(path, tmp_path / "run")
    (tmp_path / "used").mkdir()
    (tmp_path / "used" / "note").write_text("x")
    with pytest.raises(tool.StopRunError, match="비어 있지"):
        Session(path, tmp_path / "used")


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_a_database_in_use_is_refused(tmp_path, suffix) -> None:
    path = build(tmp_path / "set", short_rows(2))
    (path.parent / f"{path.name}{suffix}").write_bytes(b"")
    link = tmp_path / "link.db"
    link.symlink_to(path)
    for given in (path, link):
        with pytest.raises(tool.StopRunError, match="백업"):
            tool.Source(given, TABLE, DIM)


def test_a_missing_or_different_vector_table_is_refused(tmp_path) -> None:
    path = build(tmp_path / "set", short_rows(2))
    for table, dim in (("other", DIM), (TABLE, DIM * 2), ("packs", DIM)):
        with pytest.raises(tool.StopRunError, match="벡터 표"):
            tool.Source(path, table, dim)
    with pytest.raises(tool.StopRunError, match="DB 파일"):
        tool.Source(tmp_path / "none.db", TABLE, DIM)


@pytest.mark.parametrize(
    "answer",
    [[], [[1.0] + [0.0] * (DIM - 1)] * 2, [[1.0]], [[0.0] * DIM], [[float("nan")] * DIM], [[float("inf")] * DIM]],
    ids=["none", "too-many", "short", "zero", "nan", "inf"],
)
def test_a_bad_answer_stops_the_run(answer) -> None:
    remote = tool.Remote(lambda texts: answer, DIM)
    with pytest.raises(tool.StopRunError):
        remote.whole("a")
    with pytest.raises(tool.StopRunError):
        remote.parts(["a"])


def test_no_text_or_address_reaches_the_output_or_the_run_folder(tmp_path, capfd, caplog) -> None:
    caplog.set_level("DEBUG")
    text = SECRET + " " + document("z", 900)
    rows = {**short_rows(3), "z": (text, old_fallback(text), "p")}
    rows["short0"] = (SECRET, remote_vector(SECRET), "p")
    path = build(tmp_path / "set", rows)
    embed = FakeRemote()
    embed.fail_after = 4
    session = Session(path, tmp_path / "run", embed)
    with pytest.raises(tool.StopRunError) as caught:
        session.go()
    second = Session(path, tmp_path / "run")
    second.go()

    out, err = capfd.readouterr()
    written = "".join(item.read_text("utf-8") for item in (tmp_path / "run").iterdir())
    for place in (out, err, caplog.text, written, str(caught.value), "".join(session.lines + second.lines)):
        assert SECRET not in place and "user:pw" not in place and "z0w" not in place


@pytest.mark.parametrize("error", [RuntimeError, ValueError])
def test_the_tokenizer_error_does_not_carry_the_text(tmp_path, monkeypatch, error) -> None:
    class Llama:
        def __init__(self, **kwargs):
            assert kwargs["vocab_only"] is True
            if "broken" in kwargs["model_path"]:
                raise ValueError(f"Failed to load model from file: {kwargs['model_path']}")

        def tokenize(self, text):
            raise error(f'Failed to tokenize: text="{text!r}"')

    fake = types.ModuleType("llama_cpp")
    fake.Llama = Llama
    monkeypatch.setitem(__import__("sys").modules, "llama_cpp", fake)
    model = tmp_path / "m.gguf"
    model.write_bytes(b"x")
    with pytest.raises(ValueError) as caught:
        tool.Tokenizer(str(model)).count(SECRET)
    assert SECRET not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    with pytest.raises(tool.TokenizerError):
        tool.Tokenizer(str(tmp_path / "none.gguf"))
    broken = tmp_path / "broken.gguf"
    broken.write_bytes(b"x")
    with pytest.raises(tool.TokenizerError) as caught:
        tool.Tokenizer(str(broken))
    assert "broken" not in str(caught.value) and caught.value.__suppress_context__


def _command(tmp_path, monkeypatch, embeds):
    """``main``을 실제 설정으로 부른다. 원격 주소마다 가짜 하나를 둔다."""
    from opencrab import config
    from opencrab.stores import openai_embedding

    model = tmp_path / "m.gguf"
    model.write_bytes(b"x")
    for name, value in {"OPENAI_API_BASE": ",".join(embeds), "EMBED_DIM": str(DIM), "LOCAL_GGUF_PATH": str(model),
                        "VECTOR_COLLECTION": TABLE, "EMBED_COLLECTION": TABLE}.items():
        monkeypatch.setenv(name, value)
    config.get_settings.cache_clear()
    monkeypatch.setattr(tool, "Tokenizer", FakeTokenizer)
    monkeypatch.setattr(openai_embedding, "OpenAIEmbeddingFunction", lambda **kwargs: embeds[kwargs["api_base"]])
    return ["--db", str(tmp_path / "set" / "single.db"), "--run-dir", str(tmp_path / "run")]


def test_the_command_uses_one_remote_and_never_the_next(tmp_path, monkeypatch, capsys) -> None:
    build(tmp_path / "set", {**short_rows(3), **cut_rows(1)})
    first, second = FakeRemote(), FakeRemote()
    argv = _command(tmp_path, monkeypatch, {"http://one/v1": first, "http://two/v1": second})
    first.fail_after = 5
    assert tool.main(argv) == 1
    assert "폴백을 쓰지 않고" in capsys.readouterr().err
    assert second.requests == []

    # 다른 원격으로는 같은 폴더를 이어서 할 수 없다.
    assert tool.main([*argv, "--remote-index", "1"]) == 1
    first.fail_after = None
    assert tool.main(argv) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["cut"] == 1
    assert second.requests == []
    assert tool.main([*argv, "--remote-index", "2"]) == 1

    asked = len(first.requests)
    assert tool.main([*argv[:-1], str(tmp_path / "run2"), "--remote-index", "1"]) == 0
    assert second.requests and len(first.requests) == asked


def test_the_command_reports_an_unfinished_run(tmp_path, monkeypatch) -> None:
    build(tmp_path / "set", {**short_rows(3), **cut_rows(2)})
    argv = _command(tmp_path, monkeypatch, {"http://one/v1": FakeRemote()})
    assert tool.main([*argv, "--max-seconds", "0"]) == 3
    assert tool.main(argv) == 0


def test_the_longer_text_stays_within_the_limit_of_the_model() -> None:
    """한도에 가까운 창에 덧붙인 글이 한도를 넘으면 모델이 자르므로 끝까지 읽는 원격도 거부한다."""
    asked: list[int] = []

    def embed(texts):
        asked.extend(FakeTokenizer().count(text) for text in texts)
        return [remote_vector(text) for text in texts]

    assert tool.embedding_reach.reads_to_the_end(embed, FakeTokenizer(), document("w", 8100))
    assert asked[0] == tool.REMOTE_LIMIT - tool.TAIL_CHARS - 1 and asked[0] < asked[1] <= tool.REMOTE_LIMIT
