"""scripts/query_eval.py의 시험(#663). 자료는 모두 지어낸 것이고 임베딩 서버를 부르지 않는다."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import sqlite3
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


def _r(*values, kind="node", pack=PACK):
    return [[pack, kind, v] for v in values]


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


def test_document_id_counts_only_when_the_answer_names_the_document():
    result = [*_r("chunk-2"), *_r("law", kind="document")]
    assert qe.judge(_q(answers=[(2, ["chunk-1"])]), [result]) == ([0], 1)
    whole = _q(answers=[(2, ["chunk-1"])])
    whole["answers"][0]["ids"].append(_id("law", "document"))
    assert qe.judge(whole, [result]) == ([2], 0)
    # 거부한 문서 id는 같은 문서의 다른 조각을 판정한 것으로 만들지 않는다.
    assert qe.judge(_q(rejected=[_id("law", "document")]), [result]) == ([0], 1)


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
    {"status": "no_answer", "answers": []},
    {"status": "answered", "answers": []},
    {"status": "undecided"},
    {"rejected": [_id("a")]},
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


def _run_file(path: Path, rows, results, *, complete=True, digest=None, sha="s"):
    path.write_text(json.dumps({
        "meta": {"format": qe.FORMAT, "complete": complete, "input_digest": digest or qe.input_digest(rows),
                 "single_sha256": sha},
        "results": [{"id": q, "trimmed": False, "results": r} for q, r in results.items()]}), encoding="utf-8")
    return path


def test_compare_reports_better_worse_and_same(tmp_path):
    rows = [_q(n, [(2, ["a"])], rejected=[_id("x")]) for n in ("up", "down", "same")]
    questions = _write(tmp_path / "q.jsonl", rows)
    good, bad = [_r("a"), _r("x")], [_r("x"), _r("a")]
    a = _run_file(tmp_path / "a", rows, {"up": bad, "down": good, "same": good})
    b = _run_file(tmp_path / "b", rows, {"up": good, "down": bad, "same": good}, sha="t")
    got = qe.score(questions, [a, b])["compare"]
    assert got["final"] and not got["same_copy"]
    assert got["change"]["mrr@10"] == {"better": ["up"], "worse": ["down"], "same": 1, "mean_change": 0.0}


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


def test_undecided_and_no_answer_stay_out_of_the_means(tmp_path):
    rows = [_q("a", [(2, ["a"])]), _q("u"), _q("n", status="no_answer", no_answer_reason="적재 안 함")]
    questions = _write(tmp_path / "q.jsonl", rows)
    got = qe.score(questions, [_run_file(tmp_path / "r", rows, {"a": [_r("a")], "u": [_r("z")], "n": [_r("y")]})])
    summary = got["runs"][0]
    assert summary["all"]["hit@1"] == {"value": 1.0, "n": 1}
    assert summary["by_type"]["short"]["hit@1"] == {"value": None, "n": 0}
    assert summary["no_answer"] == {"n": 1, "returned_any": 1} and summary["undecided"] == 1
    assert summary["unjudged"] == ["n"]


@pytest.mark.parametrize(("more", "code"), [({"complete": False}, "incomplete_run"),
                                             ({"digest": "0"}, "run_is_for_other_questions")])
def test_score_refuses_a_run_it_cannot_read(tmp_path, more, code):
    rows = [_q()]
    run = _run_file(tmp_path / "r", rows, {"q1": []}, **more)
    with pytest.raises(qe.EvalError, match=code):
        qe.score(_write(tmp_path / "q.jsonl", rows), [run])


def test_terms_keep_article_numbers_together():
    assert {"제23조의2", "별표3", "abc-12"} <= set(qe.terms_of("제 23조의 2와 별표 3, ABC-12 규격"))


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
    assert set(pooled[0]["candidates"][0]) == {"ids", "text"}  # 어느 길에서 왔는지 판정자에게 보이지 않는다
    ways = {json.loads(x)["way"] for x in (world.tmp / "pool/paths.jsonl").read_text().splitlines()}
    assert {"query", "vector", "bm25", "fts", "direct"} <= ways

    one, two = (json.loads((world.tmp / f"run{n}.json").read_text()) for n in (1, 2))
    assert one["results"] == two["results"] and one["meta"]["complete"]
    assert capsys.readouterr().out.count("embedding_requests") == 3
    assert qe.main(["score", "--questions", str(world.questions), str(world.tmp / "run1.json"),
                    str(world.tmp / "run2.json")]) == 0
    printed = capsys.readouterr()
    summary = json.loads(printed.out)
    assert summary["runs"][0]["all"]["hit@10"] == {"value": 1.0, "n": 2}
    assert not summary["compare"]["change"]["mrr@10"]["better"]

    results = (world.tmp / "run1.json").read_text()
    for secret in ("node one", "source text", "secret-host"):
        assert secret not in printed.out + printed.err + results
    assert world.pack not in printed.out + printed.err
    for path in (world.copy, world.tmp / "pool", world.tmp / "run1.json", world.vectors):
        assert path.stat().st_mode & 0o077 == 0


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
    assert json.loads((world.tmp / "run.json").read_text())["meta"]["complete"] is False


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
    error = capsys.readouterr().err
    assert "node leg_missing_fts" in error and "node leg_error_bm25" in error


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


def test_direct_lookup_stays_in_the_scope_of_the_question(world):
    _prepare(world)
    root, _ = qe._check_copy(world.copy)
    with qe._store(root, None) as ctx:
        found = qe._direct(ctx, world.rows, {"node": {world.pack}, "source": {"other"}})
    assert (world.pack, "node", "n1") in found["node"] and found["source"] == []


def test_unexpected_error_does_not_print_its_text(monkeypatch, capsys, tmp_path):
    def fail(_path):
        raise RuntimeError("비밀 자료")

    monkeypatch.setattr(qe, "load_questions", fail)
    assert qe.main(["score", "--questions", str(tmp_path / "q"), str(tmp_path / "r")]) == 2
    error = capsys.readouterr().err
    assert error.startswith("ERROR unexpected RuntimeError at ") and "비밀" not in error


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


def test_stale_answer_stops_the_run_by_question_id(world, capsys):
    _prepare(world)
    world.rows[1]["answers"][0]["ids"] = [_id("gone", "source", world.pack)]
    _write(world.questions, world.rows)
    assert qe.main(_args(world, "run", "run.json")) == 1
    assert capsys.readouterr().err.strip() == "ERROR stale_answers: source"
    assert not (world.tmp / "run.json").exists() and world.asked == []


def test_forged_fold_metadata_is_not_an_identity(world):
    _prepare(world)
    root, _ = qe._check_copy(world.copy)
    with qe._store(root, None) as ctx:
        identity = qe.Identity(ctx)
        forged = {"pack_id": world.pack, "folded_duplicates": {"count": 1, "members": [{"node_id": "n1"}]}}
        item = SimpleNamespace(metadata=forged, node_id="v1", source_id="v1", folded_members=[])
        assert identity.result(item) == [(world.pack, "row", "v1")]
        member = SimpleNamespace(metadata={"pack_id": world.pack}, node_id="n1", source_id=None, folded_members=[])
        item.folded_members = [member]
        assert (world.pack, "node", "n1") in identity.result(item)
        for ident, there in ((("n1", "node"), True), (("src1", "source"), True), (("v1", "row"), True),
                             (("n1", "source"), False), (("none", "document"), False)):
            assert identity.exists((world.pack, ident[1], ident[0])) is there
        assert not identity.exists(("other", "row", "v1"))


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
    assert capsys.readouterr().err.split() == ["ERROR", "copy_exists", "ERROR", "set_digest"]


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
    assert capsys.readouterr().err.split() == ["ERROR", "copy_files"] * 3


def test_version_store_gets_the_backup_time(world, monkeypatch):
    from opencrab.versions import search

    _prepare(world)
    root, mark = qe._check_copy(world.copy)
    with qe._store(root, None) as ctx:
        assert qe._version_args(ctx, frozenset(), mark) == {}
        monkeypatch.setattr(search, "resolve", lambda **_: object())
        assert qe._version_args(ctx, frozenset(), mark) == {
            "valid_at": "2026-01-01T00:00:00+00:00", "known_at": "2026-01-01T00:00:00+00:00"}
