"""scripts/query_eval.py의 시험(#663). 자료는 모두 지어낸 것이고 임베딩 서버를 부르지 않는다."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import query_eval as qe
from tests.test_factory_single_file import _authorized_root, _hash_embed

PACK = "p"


def _id(value, kind="node", pack=PACK):
    return {"pack": pack, "kind": kind, "id": value}


def _q(name="q1", answers=(), status=None, **more):
    row = {"id": name, "question": "비밀 질의", "type": "concept", "origin": "log", "split": "dev",
           "status": status or ("answered" if answers else "undecided"),
           "answers": [{"grade": g, "ids": [_id(i) for i in ids]} for g, ids in answers]}
    return {**row, **more}


def _r(*values, kind="node", pack=PACK, of=()):
    """조각 하나가 보이는 결과. values는 그 조각의 여러 id이고 of는 (종류, id)다."""
    return {"seen": [[[pack, kind, v] for v in values]], "of": [[pack, k, v] for k, v in of]}


def _write(path: Path, rows) -> Path:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


# ---------------------------------------------------------------- 지표


def test_metrics_match_a_hand_calculation():
    row = _q(answers=[(2, ["a"]), (1, ["b"])])
    got = qe.measure(row, [_r("x"), _r("b"), _r("a")])
    assert [got[f"hit@{k}"] for k in (1, 3, 5, 10)] == [0, 1, 1, 1]
    assert got["mrr@10"] == pytest.approx(1 / 3)
    assert got["ndcg@10"] == pytest.approx((1 / math.log2(3) + 3 / math.log2(4)) / (3 + 1 / math.log2(3)))


def test_repeated_answer_gains_once_and_keeps_its_place():
    row = _q(answers=[(2, ["a", "a-chunk"]), (2, ["b"])])
    assert qe.judge(row, [_r("a"), _r("a-chunk"), _r("b")]) == ([2, 0, 2], 0)


def test_one_result_gains_one_answer_and_the_higher_grade_first():
    row = _q(answers=[(1, ["a"]), (2, ["b"])])
    assert qe.judge(row, [_r("a", "b"), _r("a")]) == ([2, 1], 0)


def test_same_id_in_another_pack_or_kind_is_not_the_answer():
    row = _q(answers=[(2, ["a"])])
    assert qe.judge(row, [_r("a", pack="other"), _r("a", kind="source")]) == ([0, 0], 2)


@pytest.mark.parametrize("owner", [("document", "law"), ("node", "article")])
def test_owner_counts_as_an_answer_but_not_as_a_reading(owner):
    """같은 문서나 노드의 다른 조각은 정답도, 판정한 결과도 아니다. 문서나 노드 전체가 정답이면 맞힌 것이다."""
    result = _r("chunk-2", kind="row", of=[owner])
    assert qe.judge(_q(answers=[(2, ["chunk-1"])]), [result]) == ([0], 1)
    assert qe.judge(_q(rejected=[_id(owner[1], owner[0])]), [result]) == ([0], 1)
    assert qe.judge(_q(rejected=[_id("chunk-2", "row")]), [result]) == ([0], 0)
    whole = _q(answers=[(2, ["chunk-1"])])
    whole["answers"][0]["ids"].append(_id(owner[1], owner[0]))
    assert qe.judge(whole, [result]) == ([2], 0)


def test_every_shown_piece_must_be_read():
    both = {"seen": [_r("a")["seen"][0], _r("b")["seen"][0]], "of": []}
    assert qe.judge(_q(rejected=[_id("a")]), [both]) == ([0], 1)
    assert qe.judge(_q(rejected=[_id("a"), _id("b")]), [both]) == ([0], 0)


def test_partial_only_and_empty_results():
    got = qe.measure(_q(answers=[(1, ["a"])]), [_r("a")])
    assert got["hit@1"] is None and got["mrr@10"] is None and got["ndcg@10"] == 1
    got = qe.measure(_q(answers=[(2, ["a"])]), [])
    assert got["hit@10"] == 0 and got["mrr@10"] == 0 and got["ndcg@10"] == 0


# ---------------------------------------------------------------- 형식


@pytest.mark.parametrize("change", [
    {"unknown": 1},
    {"args": {"auto_pack": True}},
    {"args": {"limit": 20}},
    {"type": "other"},
    {"id": "팩 이름"},
    {"status": "no_answer", "answers": []},
    {"status": "answered", "answers": []},
    {"status": "undecided"},
    {"rejected": [_id("a")]},
    {"tags": ["묶음"]},
    {"tags": ["t", "t"]},
    {"tags": "t"},
    {"answers": [{"grade": 2, "ids": [_id("a")]}, {"grade": 1, "ids": [_id("a")]}]},
    {"answers": [{"grade": 3, "ids": [_id("a")]}]},
    {"answers": [{"grade": 2, "ids": [{"pack": PACK, "id": "a"}]}]},
])
def test_bad_question_is_refused_without_its_text(tmp_path, change):
    path = _write(tmp_path / "q.jsonl", [{**_q(answers=[(2, ["a"])]), **change}])
    with pytest.raises(qe.EvalError) as caught:
        qe.load_questions(path)
    assert str(caught.value) == "question_format line 1"


def test_duplicate_question_ids_are_refused(tmp_path):
    with pytest.raises(qe.EvalError, match="question_ids"):
        qe.load_questions(_write(tmp_path / "q.jsonl", [_q(), _q()]))


def test_example_set_is_valid():
    rows = qe.load_questions(qe.REPO / "tests/fixtures/query_eval_example.jsonl")
    assert {r["status"] for r in rows} == set(qe.STATUSES)


# ---------------------------------------------------------------- 견주기


def _run_file(path: Path, rows, results, *, form=qe.FORMAT, digest=None, data="s", packs=None):
    """packs를 주면 자동 선택을 켠 실행이다. 질의마다 고른 팩이다."""
    path.write_text(json.dumps({
        "meta": {"format": form, "input_digest": digest or qe.input_digest(rows),
                 "data": data, "auto_pack": packs is not None, "answers": [[r["id"], *i] for r in rows for i in qe._answer_ids(r)]},
        "results": [{"id": q, "trimmed": False, "results": r, "packs": packs and packs[q]}
                    for q, r in results.items()]}), encoding="utf-8")
    return path


def test_compare_reports_better_worse_and_same(tmp_path):
    rows = [_q(n, [(2, ["a"])], rejected=[_id("x")]) for n in ("up", "down", "same")]
    questions = _write(tmp_path / "q.jsonl", rows)
    good, bad = [_r("a"), _r("x")], [_r("x"), _r("a")]
    a = _run_file(tmp_path / "a", rows, {"up": bad, "down": good, "same": good})
    b = _run_file(tmp_path / "b", rows, {"up": good, "down": bad, "same": good}, data="t")
    got = qe.score(questions, [a, b])["compare"]
    assert got["final"] and not got["same_data"]
    assert got["change"]["mrr@10"] == {"better": ["up"], "worse": ["down"], "same": 1, "mean_change": 0.0}


def test_pack_choice_separates_wrong_from_none(tmp_path):
    """가장 높은 등급의 정답이 있는 팩만 맞는 팩이다. 팩을 준 질의와 정답이 없는 질의는 세지 않는다."""
    part = {"grade": 1, "ids": [_id("b", pack="part")]}
    rows = [{**(row := _q(n, [(2, ["a"])])), "answers": [*row["answers"], part], "tags": ["t"]}
            for n in ("right", "partial", "none", "given")]
    rows += [_q("only-part", answers=[]) | {"status": "answered", "answers": [part]},
             _q("empty", status="no_answer", no_answer_reason="없음")]
    questions = _write(tmp_path / "q.jsonl", rows)
    results = {r["id"]: [] for r in rows}
    chosen = {"right": [PACK], "partial": ["part"], "none": [], "given": None, "only-part": ["part"], "empty": ["z"]}
    off = _run_file(tmp_path / "off", rows, results)
    a = _run_file(tmp_path / "a", rows, results, packs=chosen)
    b = _run_file(tmp_path / "b", rows, results, packs={**chosen, "partial": [], "none": [PACK], "right": ["z"]})
    got = qe.score(questions, [a, b])
    assert [r["auto_pack"] for r in got["runs"]] == [True, True]
    first = got["runs"][0]
    assert {k: first["all"][f"pack_{k}"] for k in ("right", "wrong", "none")} == {
        "right": {"value": 0.5, "n": 4}, "wrong": {"value": 0.25, "n": 4}, "none": {"value": 0.25, "n": 4}}
    assert first["by_tag"]["t"]["pack_right"] == {"value": 0.3333, "n": 3}
    change = got["compare"]["change"]
    assert (change["pack_right"]["better"], change["pack_right"]["worse"]) == (["none"], ["right"])
    assert (change["pack_wrong"]["better"], change["pack_wrong"]["worse"]) == (["partial"], ["right"])
    assert "pack_none" not in change
    plain = qe.score(questions, [off])["runs"][0]
    assert plain["auto_pack"] is False and plain["all"]["pack_right"] == {"value": None, "n": 0}


def test_unjudged_result_in_both_runs_blocks_the_verdict(tmp_path):
    """미판정 결과가 두 실행에 모두 있어도 순위가 바뀌면 승패를 확정하지 않는다."""
    rows = [_q("q1", [(2, ["a"])])]
    questions = _write(tmp_path / "q.jsonl", rows)
    a = _run_file(tmp_path / "a", rows, {"q1": [_r("a"), _r("new")]})
    b = _run_file(tmp_path / "b", rows, {"q1": [_r("new"), _r("a")]})
    got = qe.score(questions, [a, b])["compare"]
    assert not got["final"] and got["needs_judgment"] == ["q1"]
    assert got["change"]["hit@1"] == {"better": [], "worse": [], "same": 0, "mean_change": None}
    # 같은 순위를 새 정답표로 다시 센다. 실행을 다시 하지 않는다.
    rows[0]["answers"].append({"grade": 2, "ids": [_id("new")]})
    got = qe.score(_write(questions, rows), [a, b])["compare"]
    assert got["final"] and got["change"]["hit@1"]["same"] == 1


def test_answers_added_after_the_run_must_be_known_to_exist(tmp_path):
    rows = [_q("q1", [(2, ["a"])])]
    a = _run_file(tmp_path / "a", rows, {"q1": [_r("a")]})
    b = _run_file(tmp_path / "b", rows, {"q1": [_r("only-b")]}, data="t")
    same = _run_file(tmp_path / "c", rows, {"q1": [_r("only-b")]})
    questions = _write(tmp_path / "q.jsonl", [_q("q1", [(2, ["a"]), (2, ["only-b"])])])
    assert qe.score(questions, [a, same])["compare"]["final"]
    with pytest.raises(qe.EvalError, match="unverified_answers: q1"):
        qe.score(questions, [a, b])  # 자료가 다르면 b에만 있는 id가 a에도 있는지 알 수 없다
    _write(questions, [_q("q1", [(2, ["typo"])])])
    with pytest.raises(qe.EvalError, match="unverified_answers: q1"):
        qe.score(questions, [a, same])


def test_run_file_with_a_repeated_question_is_refused(tmp_path):
    rows = [_q()]
    run = _run_file(tmp_path / "r", rows, {"q1": []})
    data = json.loads(run.read_text())
    data["results"] *= 2
    run.write_text(json.dumps(data))
    with pytest.raises(qe.EvalError, match="run_format"):
        qe.score(_write(tmp_path / "q.jsonl", rows), [run])


def test_undecided_and_no_answer_stay_out_of_the_means(tmp_path):
    rows = [_q("a", [(2, ["a"])]), _q("u"), _q("n", status="no_answer", no_answer_reason="적재 안 함")]
    questions = _write(tmp_path / "q.jsonl", rows)
    got = qe.score(questions, [_run_file(tmp_path / "r", rows, {"a": [_r("a")], "u": [_r("z")], "n": [_r("y")]})])
    summary = got["runs"][0]
    assert summary["all"]["hit@1"] == {"value": 1.0, "n": 1}
    assert summary["by_type"]["short"]["hit@1"] == {"value": None, "n": 0}
    assert summary["no_answer"] == {"n": 1, "returned_any": 1} and summary["undecided"] == 1
    assert summary["unjudged"] == ["n"]


@pytest.mark.parametrize(("more", "code"), [({"form": 0}, "run_format"),
                                             ({"digest": "0"}, "run_is_for_other_questions")])
def test_score_refuses_a_run_it_cannot_read(tmp_path, more, code):
    rows = [_q()]
    run = _run_file(tmp_path / "r", rows, {"q1": []}, **more)
    with pytest.raises(qe.EvalError, match=code):
        qe.score(_write(tmp_path / "q.jsonl", rows), [run])


def test_terms_keep_article_numbers_together():
    assert {"제23조의2", "별표3", "abc-12"} <= set(qe.terms_of("제 23조의 2와 별표 3, ABC-12 규격"))
    assert {"과태료는", "과태료"} <= set(qe.terms_of("과태료는 얼마"))


# ---------------------------------------------------------------- 사본과 전체 길


def _digests(folder: Path):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir()}


@pytest.fixture(scope="module")
def backup(tmp_path_factory):
    """백업 세트 모양의 읽기 전용 폴더와, 라이브 노릇을 하는 단일 저장소."""
    base = tmp_path_factory.mktemp("eval")
    with pytest.MonkeyPatch.context() as patch:
        built = _authorized_root(base, patch)
    folder = base / "verified.set"
    folder.mkdir()
    for name in qe.DB_FILES:
        shutil.copyfile(built.root / name, folder / name)
        os.chmod(folder / name, 0o400)
    files = {n: {"sha256": d} for n, d in _digests(folder).items()}
    (folder / "MANIFEST.json").write_text(json.dumps({"created_at": "2026-01-01T00:00:00+00:00", "files": files}))
    os.chmod(folder, 0o500)
    yield SimpleNamespace(set=folder, live=built.root, pack=built.pack_id)
    os.chmod(folder, 0o700)


@pytest.fixture
def world(backup, tmp_path, monkeypatch):
    """환경 파일은 라이브 단일 DB를 가리킨다. 도구는 그 파일을 열지 않아야 한다."""
    from opencrab.config import get_settings
    from opencrab.mcp import tools

    monkeypatch.setattr(tools, "_context", {})  # 앞의 시험이 연 저장소가 남아 있을 수 있다
    env = tmp_path / "env"
    env.write_text(f"SINGLE_SQLITE_FILE={backup.live / 'single.db'}\nLOCAL_DATA_DIR={backup.live}\n")
    monkeypatch.setenv("LOCALCRAB_ENV_FILE", str(env))
    monkeypatch.setenv("EMBED_DIM", "4")
    monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:9/secret-host")
    for name in ("SINGLE_SQLITE_FILE", "LOCAL_DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    asked: list[str] = []

    def embed(_settings, text):
        asked.append(text)
        return _hash_embed([text])[0]

    monkeypatch.setattr(qe, "_remote_embed", embed)
    rows = [
        {**_q("node"), "question": "node one", "status": "answered",
         "answers": [{"grade": 2, "ids": [_id("n1", pack=backup.pack)]}]},
        {**_q("source"), "question": "source text", "args": {"pack_ids": [backup.pack]}, "status": "answered",
         "answers": [{"grade": 2, "ids": [_id("src1", "source", backup.pack)]}]},
    ]
    yield SimpleNamespace(**vars(backup), asked=asked, rows=rows, copy=tmp_path / "copy", tmp=tmp_path,
                          questions=_write(tmp_path / "q.jsonl", rows), vectors=tmp_path / "vectors.jsonl")
    get_settings.cache_clear()


def _prepare(world):
    assert qe.main(["prepare", "--set", str(world.set), "--copy", str(world.copy)]) == 0


def _args(world, command, out):
    return [command, "--copy", str(world.copy), "--questions", str(world.questions),
            "--vectors", str(world.vectors), "--out", str(world.tmp / out)]


def test_whole_path_leaves_the_set_and_the_live_store_alone(world, capsys):
    before = _digests(world.set), _digests(world.live)
    _prepare(world)
    assert qe.main(_args(world, "pool", "pool")) == 0
    assert qe.main(_args(world, "run", "run1.json")) == 0
    assert qe.main(_args(world, "run", "run2.json")) == 0
    assert (_digests(world.set), _digests(world.live)) == before
    assert world.asked == ["node one", "source text"]  # 후보 모으기와 두 실행이 벡터를 나눠 쓴다

    pooled = [json.loads(x) for x in (world.tmp / "pool/candidates.jsonl").read_text().splitlines()]
    assert {"n1", "src1", "v1"} <= {i[2] for q in pooled for c in q["candidates"] for i in c["ids"]}
    assert set(pooled[0]["candidates"][0]) == {"ids", "text", "chars"}  # 어느 길에서 왔는지 판정자에게 보이지 않는다
    texts = {tuple(i): c["text"] for q in pooled for c in q["candidates"] for i in c["ids"]}
    assert "node one" in texts[world.pack, "node", "n1"]
    assert texts[world.pack, "source", "src1"] == "source text one"
    assert texts[world.pack, "row", "v1"] == "vector text one"
    ways = {}
    for line in (world.tmp / "pool/paths.jsonl").read_text().splitlines():
        path = json.loads(line)
        ids = next(q for q in pooled if q["id"] == path["id"])["candidates"][path["candidate"]]["ids"]
        ways.setdefault(path["way"], set()).update(i[2] for i in ids)
    assert "n1" in ways["bm25"] and "src1" in ways["fts"] and "v1" in ways["vector"]
    assert {"n1", "src1", "v1"} <= ways["query"] and ways["auto_pack"] and {"n1", "src1"} <= ways["direct"]

    one, two = (json.loads((world.tmp / f"run{n}.json").read_text()) for n in (1, 2))
    assert one["results"] == two["results"]
    earlier = capsys.readouterr()
    assert earlier.out.count("embedding_requests") == 3
    assert qe.main(["score", "--questions", str(world.questions), str(world.tmp / "run1.json"),
                    str(world.tmp / "run2.json")]) == 0
    printed = capsys.readouterr()
    summary = json.loads(printed.out)
    assert summary["runs"][0]["all"]["hit@10"] == {"value": 1.0, "n": 2}
    assert not summary["compare"]["change"]["mrr@10"]["better"]

    results = (world.tmp / "run1.json").read_text()
    for secret in ("node one", "source text", "secret-host"):
        assert secret not in earlier.out + earlier.err + printed.out + printed.err + results
    for secret in (world.pack, "n1", "src1"):
        assert secret not in earlier.out + earlier.err + printed.out + printed.err
    for path in (world.copy, world.tmp / "pool", world.tmp / "run1.json", world.vectors):
        assert path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(("command", "step", "flags"), [("pool", "_pool_one", []), ("run", "_ask", ["--auto-pack"])])
def test_an_interrupted_command_goes_on_from_the_next_question(world, monkeypatch, capsys, command, step, flags):
    _prepare(world)
    assert qe.main([*_args(world, command, "whole"), *flags]) == 0
    make, asked = getattr(qe, step), []

    def stop_at_the_second(row, *args):
        asked.append(row["id"])
        if len(asked) == 2:
            raise KeyboardInterrupt
        return make(row, *args)

    monkeypatch.setattr(qe, step, stop_at_the_second)
    with pytest.raises(KeyboardInterrupt):
        qe.main([*_args(world, command, "cut"), *flags])
    part = world.tmp / "cut.part"
    assert not (world.tmp / "cut").exists() and part.stat().st_mode & 0o077 == 0
    with part.open("a") as sink:
        sink.write('["source", {"끊긴')
    # 다른 조건으로는 이어 가지 않고 남긴 것을 지우지도 않는다.
    _write(world.questions, [{**world.rows[0], "question": "other"}, world.rows[1]])
    assert qe.main([*_args(world, command, "cut"), *flags]) == 1
    assert "progress_is_for_other_conditions" in capsys.readouterr().err
    if command == "pool":  # 정답이 달라지면 그래프 이웃의 후보도 달라진다
        _write(world.questions, [world.rows[0], {**world.rows[1], "rejected": [_id("n1", pack=world.pack)]}])
        assert qe.main(_args(world, command, "cut")) == 1
    _write(world.questions, world.rows)
    monkeypatch.setattr(qe, "_direct", None)  # 저장소를 다시 훑지 않는다
    assert qe.main([*_args(world, command, "cut"), *flags]) == 0
    assert asked == ["node", "source", "source"] and not part.exists()
    names = ["candidates.jsonl", "paths.jsonl"] if command == "pool" else [""]
    for name in names:
        assert (world.tmp / "cut" / name).read_text() == (world.tmp / "whole" / name).read_text()


def test_progress_drops_a_cut_line_before_it_adds_the_next(monkeypatch, tmp_path):
    monkeypatch.setattr(qe, "_configured_roots", list)
    qe.Progress(tmp_path / "out", {}).get("a", lambda: 1)
    with (tmp_path / "out.part").open("a") as sink:
        sink.write('["b", {"끊긴')
    assert qe.Progress(tmp_path / "out", {}).get("b", lambda: "줄\u2028나눔") == "줄\u2028나눔"
    assert qe.Progress(tmp_path / "out", {}).done == {"a": 1, "b": "줄\u2028나눔"}


def test_store_refuses_writes_on_both_connection_paths(world):
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    _prepare(world)
    root, _ = qe._check_copy(world.copy)
    with qe._store(root, qe.QueryVectors(world.vectors)) as ctx:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            ctx["graph"]._shared.connection().execute("DELETE FROM packs")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            ctx["docs"]._fts_read_conn().execute("DELETE FROM packs")
        with ctx["sql"]._engine.connect() as conn, pytest.raises(OperationalError, match="readonly"):
            conn.execute(text("DELETE FROM packs"))


@pytest.mark.parametrize(("leg", "store", "method"), qe.Legs.SITES)
def test_a_failing_leg_fails_the_run(world, monkeypatch, capsys, leg, store, method):
    _prepare(world)
    original = qe.Legs.__init__

    def broken(self, ctx):
        def fail(*_args, **_kwargs):
            raise RuntimeError("비밀 자료")
        setattr(ctx[store], method, fail)
        original(self, ctx)

    monkeypatch.setattr(qe.Legs, "__init__", broken)
    assert qe.main(_args(world, "run", "run.json")) == 1
    error = capsys.readouterr().err
    assert f"node leg_error_{leg}" in error and "비밀" not in error
    assert not (world.tmp / "run.json").exists()


def test_only_the_failed_question_is_asked_again(world, monkeypatch, capsys):
    """실패가 다음 질의에 번지지 않고, 끝낸 질의는 남아 다시 묻지 않는다."""
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    _prepare(world)
    search = LocalSQLDocStore.keyword_search

    def fail_once(self, query, *args, **kwargs):
        if query == "node one":
            raise RuntimeError
        return search(self, query, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(LocalSQLDocStore, "keyword_search", fail_once)
        assert qe.main(_args(world, "run", "run.json")) == 1
    assert capsys.readouterr().err.strip() == "ERROR incomplete_run: node leg_error_fts"
    assert not (world.tmp / "run.json").exists()
    ask, asked = qe._ask, []
    monkeypatch.setattr(qe, "_ask", lambda row, *args: asked.append(row["id"]) or ask(row, *args))
    assert qe.main(_args(world, "run", "run.json")) == 0
    assert asked == ["node"] and not (world.tmp / "run.json.part").exists()
    assert [r["id"] for r in json.loads((world.tmp / "run.json").read_text())["results"]] == ["node", "source"]


def test_a_leg_that_was_not_called_or_not_ready_fails_the_run(world, monkeypatch, capsys):
    from opencrab.ontology.query import HybridQuery
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    _prepare(world)
    with monkeypatch.context() as patch:
        patch.setattr(HybridQuery, "_fts_search", lambda *_a, **_k: [])
        assert qe.main(_args(world, "run", "a.json")) == 1
    with monkeypatch.context() as patch:
        patch.setattr(LocalSQLDocStore, "node_bm25_search", lambda *_a, **_k: None)
        assert qe.main(_args(world, "run", "b.json")) == 1
    with monkeypatch.context() as patch:
        patch.setattr(HybridQuery, "_graph_expand", lambda *_a, **_k: [])
        assert qe.main(_args(world, "run", "c.json")) == 1
        assert qe.main(_args(world, "pool", "pool")) == 1
    error = capsys.readouterr().err
    assert "node leg_missing_fts" in error and "node leg_error_bm25" in error
    assert error.count("leg_missing_graph") == 3  # run의 두 질의와 pool의 첫 질의


def test_a_leg_that_failed_only_in_the_whole_scope_search_fails_the_pool(world, monkeypatch, capsys):
    """pool은 질의마다 두 번 검색한다. 첫 검색의 실패가 다음 검색의 성공에 가려지지 않는다."""
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    _prepare(world)
    search, asked = LocalSQLDocStore.keyword_search, []

    def fail_first(self, query, *args, **kwargs):
        asked.append(query)
        if len(asked) == 1:
            raise RuntimeError
        return search(self, query, *args, **kwargs)

    monkeypatch.setattr(LocalSQLDocStore, "keyword_search", fail_first)
    assert qe.main(_args(world, "pool", "pool")) == 1
    assert capsys.readouterr().err.strip() == "ERROR leg_error_fts: node" and asked == ["node one"]


@pytest.mark.parametrize(("leg", "store", "method", "good"), [
    ("fts", "docs", "keyword_search", 2), ("vector", "vector", "query", 2), ("bm25", "docs", "node_bm25_search", 2)])
def test_a_leg_that_failed_only_when_the_pool_asks_it_alone(world, monkeypatch, capsys, leg, store, method, good):
    """pool의 두 질의가 성공한 뒤 레그 하나를 직접 부를 때의 실패다."""
    _prepare(world)
    original, asked = qe.Legs.__init__, []

    def broken(self, ctx):
        call = getattr(ctx[store], method)

        def late(*args, **kwargs):
            asked.append(1)
            if len(asked) > good:
                raise RuntimeError("비밀 자료")
            return call(*args, **kwargs)
        setattr(ctx[store], method, late)
        original(self, ctx)

    monkeypatch.setattr(qe.Legs, "__init__", broken)
    assert qe.main(_args(world, "pool", "pool")) == 1
    assert capsys.readouterr().err.strip() == f"ERROR leg_error_{leg}: node"


@pytest.mark.parametrize("command", ["run", "pool"])
def test_a_query_whose_legs_all_failed_names_a_leg(world, monkeypatch, capsys, command):
    _prepare(world)
    original = qe.Legs.__init__

    def broken(self, ctx):
        def fail(*_args, **_kwargs):
            raise RuntimeError("비밀 자료")
        for _leg, store, method in qe.Legs.SITES[:3]:
            setattr(ctx[store], method, fail)
        original(self, ctx)

    monkeypatch.setattr(qe.Legs, "__init__", broken)
    assert qe.main(_args(world, command, "out")) == 1
    error = capsys.readouterr().err
    assert "leg_error_bm25" in error and "비밀" not in error and "unexpected" not in error


def test_auto_pack_run_keeps_the_chosen_pack(world, capsys):
    _prepare(world)
    assert qe.main([*_args(world, "run", "auto.json"), "--auto-pack"]) == 0
    assert qe.main(_args(world, "run", "plain.json")) == 0
    auto, plain = (json.loads((world.tmp / f"{n}.json").read_text()) for n in ("auto", "plain"))
    assert auto["meta"]["auto_pack"] is True and plain["meta"]["auto_pack"] is False
    # 둘째 질의는 팩을 주었으므로 제품이 자동 선택을 끈다.
    assert [r["packs"] for r in auto["results"]] == [[world.pack], None]
    assert [r["packs"] for r in plain["results"]] == [None, None]
    assert auto["meta"]["data"] == plain["meta"]["data"]
    out = capsys.readouterr()
    assert world.pack not in out.out + out.err


def test_a_question_without_results_chooses_no_pack(world):
    _prepare(world)
    _write(world.questions, [{**_q("none"), "question": "zzz", "args": {"spaces": ["policy"]}}])
    assert qe.main([*_args(world, "run", "run.json"), "--auto-pack"]) == 0
    assert json.loads((world.tmp / "run.json").read_text())["results"][0]["packs"] == []


def test_manifests_in_the_copy_are_part_of_the_data(world):
    _prepare(world)
    root, _ = qe._check_copy(world.copy)

    def state():
        with qe._store(root, None) as ctx:
            return ctx["data"]

    before = state()
    folder = world.copy / "packs/x/stage"
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text("{}")
    after = state()
    (folder / "manifest.json").write_text("[]")
    assert len({before, after, state()}) == 3


def test_a_response_in_another_order_fails_the_run(world, monkeypatch, capsys):
    from opencrab.mcp import tools

    _prepare(world)
    dispatch = tools.dispatch_tool

    def reverse(name, arguments):
        answer = dispatch(name, arguments)
        return {**answer, "results": answer["results"][::-1]}

    monkeypatch.setattr(tools, "dispatch_tool", reverse)
    assert qe.main(_args(world, "run", "run.json")) == 1
    assert "node order_differs" in capsys.readouterr().err


def test_direct_lookup_reads_korean_names_every_store_and_the_scope(world):
    from opencrab.stores._json import dump_props

    _prepare(world)
    with sqlite3.connect(world.copy / "single.db") as conn:
        conn.execute("UPDATE doc_nodes SET properties = ? WHERE node_id = 'n1'",
                     (dump_props({"pack_id": world.pack, "name": "신고 기한", "space": "law"}),))
    conn.close()
    rows = [{"id": "ko", "question": "신고 기한은"}, {"id": "row", "question": "vector"},
            {"id": "space", "question": "신고", "args": {"spaces": ["other"]}}, {"id": "pack", "question": "신고"}]
    root, _ = qe._check_copy(world.copy)
    with qe._store(root, None) as ctx:
        found = qe._direct(ctx, rows, {**dict.fromkeys(("ko", "row", "space"), {world.pack}), "pack": {"other"}})
    assert found == {"ko": [(world.pack, "node", "n1")], "row": [(world.pack, "row", "v1")], "space": [], "pack": []}


def test_unexpected_error_does_not_print_its_text(monkeypatch, capsys, tmp_path):
    def fail(_path):
        raise RuntimeError("비밀 자료")

    import logging

    monkeypatch.setattr(qe, "load_questions", fail)
    assert qe.main(["score", "--questions", str(tmp_path / "q"), str(tmp_path / "r")]) == 2
    error = capsys.readouterr().err
    assert error.startswith("ERROR unexpected RuntimeError at ") and "비밀" not in error
    assert logging.root.manager.disable == 0


def test_product_code_of_another_folder_is_refused(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(qe, "REPO", tmp_path)
    assert qe.main(["score", "--questions", "q", "r"]) == 1
    assert capsys.readouterr().err.split() == ["ERROR", "foreign_product_code"]


def test_pending_index_rows_are_settled_before_the_queries(world, capsys):
    from opencrab.stores import _node_bm25_sqlite as nbm

    _prepare(world)
    conn = sqlite3.connect(world.copy / "single.db")
    with conn:
        conn.execute("UPDATE doc_nodes SET properties = json_set(properties, '$.name', 'zebra')")
    assert nbm.has_pending(conn)
    assert qe.main(_args(world, "run", "run.json")) == 0
    assert not nbm.has_pending(conn)
    with conn:
        conn.execute(f"UPDATE {nbm.META} SET value = 'building' WHERE key = 'state'")
    conn.close()
    assert qe.main(_args(world, "run", "other.json")) == 1
    assert "bm25_not_ready" in capsys.readouterr().err


def test_embedding_failure_asks_once_and_fails_the_run(world, monkeypatch, capsys):
    _prepare(world)
    asked = []

    def down(_settings, text):
        asked.append(text)
        raise RuntimeError("http://secret-host")

    monkeypatch.setattr(qe, "_remote_embed", down)
    assert qe.main(_args(world, "run", "run.json")) == 1
    assert asked == ["node one"]
    error = capsys.readouterr().err
    assert "node leg_error_vector" in error and "secret" not in error


@pytest.mark.parametrize("stored", [False, True])
def test_an_unusable_vector_is_not_kept_for_the_next_run(world, monkeypatch, stored):
    """원격은 벡터가 없는 글에 영벡터를 준다(#1476). 받아 두면 서버가 나아도 같은 실패가 되풀이된다."""
    _prepare(world)
    good = qe._remote_embed
    if stored:  # 앞 판이 받아 둔 영벡터
        with monkeypatch.context() as patch:
            patch.setattr(qe.QueryVectors, "__init__", _keep_all(qe.QueryVectors.__init__))
            patch.setattr(qe, "_remote_embed", lambda settings, text: [0.0] * len(good(settings, text)))
            assert qe.main(_args(world, "run", "run.json")) == 1
        assert "[0.0, 0.0" in world.vectors.read_text()
    else:
        with monkeypatch.context() as patch:
            patch.setattr(qe, "_remote_embed", lambda settings, text: [0.0] * len(good(settings, text)))
            assert qe.main(_args(world, "run", "run.json")) == 1
        assert not world.vectors.exists()
    assert qe.main(_args(world, "run", "run.json")) == 0


def _keep_all(init):
    def keep(self, path):
        init(self, path)
        self.usable = lambda vector: True

    return keep


def test_an_evaluation_without_a_remote_server_says_so(world, monkeypatch, capsys):
    """로컬 모델로 바꾸지 않는다(#1443). 받아 둔 질의 벡터가 있으면 서버가 없어도 된다."""
    from opencrab.config import get_settings

    _prepare(world)
    monkeypatch.setenv("OPENAI_API_BASE", "")
    get_settings.cache_clear()
    assert qe.main(_args(world, "run", "run.json")) == 1
    assert capsys.readouterr().err.strip() == "ERROR no_embedding_server" and world.asked == []
    monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:9/secret-host")
    get_settings.cache_clear()
    assert qe.main(_args(world, "run", "run.json")) == 0
    monkeypatch.setenv("OPENAI_API_BASE", "")
    get_settings.cache_clear()
    assert qe.main(_args(world, "run", "run2.json")) == 0


def test_stale_answer_stops_the_run_by_question_id(world, capsys):
    _prepare(world)
    world.rows[1]["answers"][0]["ids"] = [_id("gone", "source", world.pack)]
    _write(world.questions, world.rows)
    assert qe.main(_args(world, "run", "run.json")) == 1
    assert capsys.readouterr().err.strip() == "ERROR stale_answers: source"
    assert not (world.tmp / "run.json").exists() and world.asked == []


def test_answers_written_after_the_run_are_confirmed_without_asking_again(world, capsys):
    _prepare(world)
    answers = world.rows[0].pop("answers")
    world.rows[0]["status"] = "undecided"
    _write(world.questions, [{**world.rows[0], "question": "zzz"}, world.rows[1]])
    assert qe.main(_args(world, "run", "run.json")) == 0
    out, asked = world.tmp / "run.json", list(world.asked)
    before = json.loads(out.read_text())

    def confirm(found, question="zzz"):
        _write(world.questions, [{**world.rows[0], "question": question, "status": "answered", "answers": found},
                                 world.rows[1]])
        return qe.main(["confirm", "--copy", str(world.copy), "--questions", str(world.questions), str(out)])

    def score():
        return qe.main(["score", "--questions", str(world.questions), str(out)])

    assert confirm([{"grade": 2, "ids": [_id("gone", pack=world.pack)]}]) == 1
    assert confirm(answers, question="other") == 1
    assert "stale_answers: node" in (error := capsys.readouterr().err) and "run_is_for_other_questions" in error
    assert json.loads(out.read_text()) == before
    more = [*answers, {"grade": 1, "ids": [_id("v1", "row", world.pack)]}]
    assert confirm(more) == 0 and score() == 0
    after = json.loads(out.read_text())
    assert after["results"] == before["results"] and world.asked == asked
    assert ["node", world.pack, "node", "n1"] in after["meta"]["answers"] and out.stat().st_mode & 0o077 == 0
    with sqlite3.connect(world.copy / "single.db") as conn:
        conn.execute("CREATE TABLE other(x)")
    conn.close()
    assert confirm(more) == 1
    assert "run_is_for_other_data" in capsys.readouterr().err


def _item(world, node_id, text, *, members=(), **meta):
    return SimpleNamespace(metadata={"pack_id": world.pack, **meta}, node_id=node_id, text=text,
                           folded_members=list(members))


def test_result_names_the_pieces_it_shows(world):
    _prepare(world)
    root, _ = qe._check_copy(world.copy)
    pack = world.pack
    node, source, row = (pack, "node", "n1"), (pack, "source", "src1"), (pack, "row", "v1")
    with qe._store(root, None) as ctx:
        identity = qe.Identity(ctx)
        # 저장소의 행 v1은 노드 n1의 조각이고 글은 노드에 없다고 하자.
        pieces = {(pack, "n1"): {row: "vector text one"}}
        ctx["vector"].get_by_id = lambda _id: {"document": "vector text one", "metadata": {
            "pack_id": pack, "node_id": "n1", "document_id": "law"}}
        assert identity.result(_item(world, "n1", "vector text one"), pieces) == {
            "seen": [[row]], "of": [(pack, "document", "law"), node]}
        # 노드의 색인용 글을 담은 행은 노드와 같은 조각이다. 결과에는 그 글이 나오지 않는다(#1068).
        real, own = ctx["vector"].get_by_id, (pack, "row", "n1")
        ctx["vector"].get_by_id = lambda _id: {"document": "n1 Document node one pack id p", "metadata": {
            "pack_id": pack, "source": pack, "node_id": "n1", "space": "resource"}}
        assert identity.result(_item(world, "n1", "node one"), {(pack, "n1"): {own: "n1 Document node one"}}) == {
            "seen": [[node, own]], "of": []}
        # 읽을 노드가 없어 글이 비면 그 행이 보인 것이 아니다.
        assert identity.result(_item(world, "n1", ""), {(pack, "n1"): {own: "n1"}})["seen"] == [[node]]
        ctx["vector"].get_by_id = real
        # 재정렬은 조각의 글에서 앞뒤 빈칸을 떼고 잇는다.
        assert identity.result(_item(world, "n1", "vector text one\nnext"), {(pack, "n1"): {row: "\n vector text one "}})[
            "seen"] == [[row]]
        # 글이 보이지 않는 조각은 세지 않는다.
        assert identity.result(_item(world, "n1", "node one"), pieces) == {"seen": [[node]], "of": []}
        # 응답에 적힌 접힘은 믿지 않고 실제 구성원만 센다.
        forged = _item(world, "src1", "", folded_duplicates={"count": 1, "members": [{"node_id": "n1"}]})
        assert identity.result(forged, {(pack, "src1"): {source: "x"}}) == {"seen": [], "of": []}
        folded = _item(world, "src1", "source text one", members=[_item(world, "n1", "node one")])
        assert identity.result(folded, {(pack, "src1"): {source: "source text one"}})["seen"] == [[node], [source]]


@contextmanager
def _writes(ctx, pack):
    from opencrab.stores.sql_store import shared_write_unit

    shared = ctx["graph"]._shared
    with shared_write_unit(ctx["sql"]):
        shared.validate_pack_writes({pack: shared.pack_incarnation(pack)})
        shared._uow.requested_pack = pack
        yield


def test_a_source_that_only_the_product_added_is_a_shown_piece(world):
    """BM25만 찾은 근거 노드다. 제품은 같은 id의 원문을 결과의 글로 쓰지만 어느 검색도 그 원문을 돌려주지 않는다(#1277)."""
    _prepare(world)
    root, _ = qe._check_copy(world.copy)
    pack, body = world.pack, "ferries leave the pier at nine. " * 200  # 응답에서는 잘린다
    node, source = (pack, "node", "ev1"), (pack, "source", "ev1")
    with qe._store(root, None) as ctx, _writes(ctx, pack):
        props = {"pack_id": pack, "title": "harbor timetable"}
        ctx["graph"].upsert_node("TextUnit", "ev1", props, "evidence")
        ctx["docs"].upsert_node_doc("evidence", "TextUnit", "ev1", props)
        ctx["docs"].upsert_source("ev1", body, {"pack_id": pack, "space": "evidence", "document_id": "guide"})
    rows = [{**_q(name), "question": "harbor timetable", "args": args, "status": "answered",
             "answers": [{"grade": 2, "ids": [_id("ev1", "source", pack)]}, {"grade": 1, "ids": [_id("ev1", pack=pack)]}]}
            for name, args in (("all", {}), ("space", {"spaces": ["evidence"]}))]
    _write(world.questions, rows)
    assert qe.main(_args(world, "run", "run.json")) == 0
    for answer in json.loads((world.tmp / "run.json").read_text())["results"]:
        assert {"seen": [[list(source)]], "of": [[pack, "document", "guide"], list(node)]} in answer["results"]
    assert qe.score(world.questions, [world.tmp / "run.json"])["runs"][0]["all"]["hit@10"]["value"] == 1


def test_an_added_source_counts_only_when_the_result_shows_all_of_it(world):
    _prepare(world)
    root, _ = qe._check_copy(world.copy)
    pack, body = world.pack, "a" * 300 + " and the rest"
    node, source, row = (pack, "node", "n1"), (pack, "source", "n1"), (pack, "row", "n1")
    chunk = {"pack_id": pack, "node_id": "n1"}
    index = {**chunk, "source": pack, "space": "evidence"}  # 노드의 색인용 글을 담은 행의 모양이다(#1068)

    def store(text):
        with _writes(ctx, pack):
            ctx["docs"].upsert_source("n1", text, {"pack_id": pack})

    def seen(text, found=None, meta=None, owner=pack):
        ctx["vector"].get_by_id = lambda _id: found and {"document": found, "metadata": meta}
        pieces = {(owner, "n1"): {row: found}} if found else {}
        return qe.Identity(ctx).result(_item(world, "n1", text, pack_id=owner), pieces)["seen"]

    with qe._store(root, None) as ctx:
        store("")
        assert seen(body) == [[node]]
        store(f"\n{body}\n")
        assert seen(f"\n{body}\n\nname: node one") == seen(body) == [[source]]
        assert seen(body[:300]) == seen("node one") == seen(None) == [[node]]  # 앞부분만 보이거나 보이지 않는다
        assert seen(body, owner="other") == []  # 원문은 다른 팩의 것이다
        assert seen(body, "text of the row", chunk) == [[node]]  # 원문의 조각을 찾았으면 그 조각만 본다
        assert seen(body, "text of the row", index) == [[node, row], [source]]
        assert seen(body, body, index) == [[node, row]]  # 모양은 색인용 행이지만 글이 원문이다. 이미 찾은 조각이다


def test_chunk_of_a_node_is_pooled_with_its_text_and_scored(world):
    """이름만 있는 노드에 달린 벡터 조각이 정답인 배치다. 결과에는 조각의 id가 남지 않는다."""
    _prepare(world)
    root, _ = qe._check_copy(world.copy)
    with qe._store(root, None) as ctx:
        store, texts = ctx["vector"], {"c1": "renewal is due in march", "c2": "fees are fixed"}
        meta = json.dumps({"pack_id": world.pack, "node_id": "n1"})
        with store._conn as conn:
            conn.executemany(f"INSERT INTO {store._table}(node_id, pack_id, embedding, document, metadata) "
                             "VALUES (?, ?, ?, ?, ?)", [(i, world.pack, json.dumps(_hash_embed([t])[0]), t, meta)
                                                        for i, t in texts.items()])
    row = {**_q("chunk"), "question": "renewal is due in march", "status": "undecided"}
    _write(world.questions, [row])
    assert qe.main(_args(world, "pool", "pool")) == 0 and qe.main(_args(world, "run", "run.json")) == 0
    shown = {tuple(i): c["text"] for c in json.loads((world.tmp / "pool/candidates.jsonl").read_text())["candidates"]
             for i in c["ids"]}
    assert shown[world.pack, "row", "c1"] == "renewal is due in march"
    assert shown[world.pack, "row", "c2"] == "fees are fixed"
    row.update(status="answered", answers=[{"grade": 2, "ids": [_id("c1", "row", world.pack)]}],
               rejected=[_id("n1", "node", world.pack)])
    _write(world.questions, [row])
    assert qe.score(world.questions, [world.tmp / "run.json"])["runs"][0]["all"]["hit@10"]["value"] == 1


def test_a_node_that_only_the_document_table_has_is_pooled_and_scored(world):
    """노드 BM25는 문서 표를 읽는다. 그래프에 없는 노드도 결과에 나오므로 id로 판정할 수 있어야 한다(#1204)."""
    _prepare(world)
    root, _ = qe._check_copy(world.copy)
    with sqlite3.connect(world.copy / "single.db") as conn:
        assert conn.execute("DELETE FROM graph_nodes WHERE node_id = 'n1'").rowcount == 1
        (space,), = conn.execute("SELECT space FROM doc_nodes WHERE node_id = 'n1'")
        conn.execute("UPDATE doc_nodes SET properties = json_set(properties, '$.space', 'other') WHERE node_id = 'n1'")
    conn.close()
    _write(world.questions, world.rows[:1])
    assert qe.main(_args(world, "pool", "pool")) == 0 and qe.main(_args(world, "run", "run.json")) == 0
    shown = {tuple(i): c["text"] for c in json.loads((world.tmp / "pool/candidates.jsonl").read_text())["candidates"]
             for i in c["ids"]}
    assert "node one" in shown[world.pack, "node", "n1"]
    result = qe.score(world.questions, [world.tmp / "run.json"])["runs"][0]
    assert result["all"]["hit@10"] == {"value": 1.0, "n": 1}
    with qe._store(root, None) as ctx:
        identity = qe.Identity(ctx)
        assert identity.read((world.pack, "node", "n1")) and identity.read(("other", "node", "n1")) is None
        assert identity.in_scope((world.pack, "node", "n1"), {world.pack}, [space])
        assert not identity.in_scope((world.pack, "node", "n1"), {world.pack}, ["other"])
    with sqlite3.connect(world.copy / "single.db") as conn:
        columns = [name for _n, name, *_ in conn.execute("PRAGMA table_info(doc_nodes)")]
        values = ", ".join("'other'" if c == "space" else c for c in columns)
        conn.execute(f"INSERT INTO doc_nodes({', '.join(columns)}) SELECT {values} FROM doc_nodes WHERE node_id = 'n1'")
    conn.close()
    with qe._store(root, None) as ctx, pytest.raises(qe.EvalError, match="ambiguous_node"):
        qe.Identity(ctx).read((world.pack, "node", "n1"))


def test_a_result_that_no_store_names_fails_the_run(world, monkeypatch, capsys):
    _prepare(world)
    monkeypatch.setattr(qe.Identity, "result", lambda *_: {"seen": [], "of": []})
    assert qe.main(_args(world, "run", "run.json")) == 1
    err = capsys.readouterr().err
    assert "node unknown_result" in err and "source unknown_result" in err
    assert not (world.tmp / "run.json").exists()


def test_answer_scope_is_the_scope_of_the_question(world, capsys):
    _prepare(world)
    for change in ({"args": {"spaces": ["없는 공간"]}}, {"args": {"pack_ids": ["other"]}}):
        _write(world.questions, [{**world.rows[0], **change}])
        assert qe.main(_args(world, "run", "run.json")) == 1
    assert capsys.readouterr().err.splitlines() == ["ERROR stale_answers: node", "ERROR empty_scope: node"]
    root, _ = qe._check_copy(world.copy)
    with qe._store(root, None) as ctx:
        identity, packs = qe.Identity(ctx), {world.pack}
        for value, kind, there in (("n1", "node", True), ("src1", "source", True), ("v1", "row", True),
                                   ("n1", "source", False), ("none", "document", False)):
            assert identity.in_scope((world.pack, kind, value), packs, None) is there
        assert identity.in_scope((world.pack, "node", "n1"), packs, ["space1"]) is False  # 노드 속성에 공간이 없다
        assert not identity.in_scope(("other", "row", "v1"), {"other"}, None)


@pytest.mark.parametrize("where", ["set", "live"])
def test_prepare_refuses_an_overlapping_folder(world, capsys, where):
    before = _digests(world.set), _digests(world.live)
    target = getattr(world, where) / "copy"
    assert qe.main(["prepare", "--set", str(world.set), "--copy", str(target)]) == 1
    assert "copy_overlaps_store_or_set" in capsys.readouterr().err
    assert (_digests(world.set), _digests(world.live)) == before


def test_prepare_refuses_an_existing_folder_and_a_changed_set(world, tmp_path, capsys):
    world.copy.mkdir()
    assert qe.main(["prepare", "--set", str(world.set), "--copy", str(world.copy)]) == 1
    changed = tmp_path / "changed"
    shutil.copytree(world.set, changed)
    os.chmod(changed, 0o700)
    os.chmod(changed / "billing.db", 0o600)
    with (changed / "billing.db").open("ab") as out:
        out.write(b"x")
    assert qe.main(["prepare", "--set", str(changed), "--copy", str(tmp_path / "other")]) == 1
    linked = tmp_path / "linked"
    linked.mkdir()
    for name in ("MANIFEST.json", *qe.DB_FILES):
        (linked / name).symlink_to(world.set / name)
    assert qe.main(["prepare", "--set", str(linked), "--copy", str(tmp_path / "third")]) == 1
    assert capsys.readouterr().err.split() == ["ERROR", "out_exists", "ERROR", "set_digest", "ERROR", "set_files"]


def test_outputs_stay_outside_stores_and_sets(world, tmp_path, capsys):
    _prepare(world)
    before = _digests(world.live), _digests(world.copy)
    loose = tmp_path / "loose"
    loose.mkdir()
    (loose / "MANIFEST.json").write_text("{}")
    for option in ("--out", "--vectors"):
        for folder in (world.live, world.copy, loose):
            args = _args(world, "run", "run.json")
            args[args.index(option) + 1] = str(folder / "new.json")
            assert qe.main(args) == 1
    assert set(capsys.readouterr().err.split()) == {"ERROR", "out_inside_store_or_set"}
    assert (_digests(world.live), _digests(world.copy)) == before
    assert [p.name for p in loose.iterdir()] == ["MANIFEST.json"]
    target = tmp_path / "target"
    target.write_text("")
    world.vectors.symlink_to(target)
    assert qe.main(_args(world, "run", "run.json")) == 1
    assert "vectors_file" in capsys.readouterr().err and target.read_text() == ""


def test_run_refuses_folders_the_tool_did_not_make_and_linked_files(world, tmp_path, capsys):
    shutil.copytree(world.live, world.copy)
    assert qe.main(_args(world, "run", "run.json")) == 1  # 표지가 없다
    shutil.rmtree(world.copy)
    _prepare(world)
    victim = tmp_path / "victim.db"
    os.link(world.copy / "billing.db", victim)
    assert qe.main(_args(world, "run", "run.json")) == 1  # 과금 DB가 다른 자리와 이어져 있다
    victim.unlink()
    victim.write_bytes((world.copy / "billing.db").read_bytes())
    (world.copy / "billing.db").unlink()
    (world.copy / "billing.db").symlink_to(victim)
    assert qe.main(_args(world, "run", "run.json")) == 1
    (world.copy / "billing.db").unlink()
    (world.copy / "billing.db").write_bytes(victim.read_bytes())
    mark = tmp_path / "mark.json"
    (world.copy / qe.MARK).rename(mark)
    (world.copy / qe.MARK).symlink_to(mark)
    assert qe.main(_args(world, "run", "run.json")) == 1  # 표지가 링크다
    assert capsys.readouterr().err.split() == ["ERROR", "copy_files"] * 4


def test_version_store_is_refused(world, monkeypatch, capsys):
    from opencrab.versions import search

    _prepare(world)
    monkeypatch.setattr(search, "resolve", lambda **_: object())
    assert qe.main(_args(world, "run", "run.json")) == 1
    assert "version_store" in capsys.readouterr().err


def test_changed_copy_is_not_the_same_data(world):
    _prepare(world)
    for name in ("one", "two"):
        assert qe.main(_args(world, "run", name)) == 0
    with sqlite3.connect(world.copy / "single.db") as conn:
        conn.execute("UPDATE doc_nodes SET properties = json_set(properties, '$.name', 'zebra')")
    conn.close()
    # three는 밀린 색인을 넣은 뒤에 묻는다. four는 그 상태에 그대로 묻는다.
    for name in ("three", "four"):
        assert qe.main(_args(world, "run", name)) == 0
    one, two, three, four = (json.loads((world.tmp / n).read_text())["meta"]["data"]
                             for n in ("one", "two", "three", "four"))
    assert one == two != three == four


def test_output_inside_a_configured_folder_is_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(qe, "_configured_roots", lambda: [tmp_path / "data"])
    with pytest.raises(qe.EvalError, match="out_inside_store_or_set"):
        qe._new_path(tmp_path / "data" / "run.json")
    assert qe._new_path(tmp_path / "run.json") == tmp_path / "run.json"
