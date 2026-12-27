"""#826: 질의가 도는 동안 읽기 범위에서 빠진 팩은 응답에 아무것도 남기지 않는다.

읽는 사람은 두 팩의 주인이 아니며 둘 다 공개라서 읽는다. 시험은 질의 도중 한 팩을 비공개로 바꾸거나 지운다.
대조군은 같은 저장소에 곧바로 다시 보낸 같은 질의다. 그때는 그 팩이 처음부터 범위에 없다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import json
import sqlite3
import threading

import pytest
from fastapi import HTTPException

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.ontology.query import HybridQuery, QueryOutcome
from opencrab.pack import load as pack_load
from opencrab.pack.ownership import create_pack, set_visibility
from opencrab.services import canonical_ids, settled_scope
from opencrab.services.settled_scope import MAX_COMPUTATIONS, SCOPE_CHANGED, settle
from opencrab.stores import _node_bm25_sqlite as nbm
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.stores.sql_store import SQLStore
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from opencrab.versions import search as vsearch
from opencrab.versions.coords import ReadError
from tests._version_env import OTHER, PACK, batch, law_item
from tests._version_search_env import FakeBilling, SearchEnv, mark_embedder

needs_fts = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 43, 0),
                               reason="FTS5 contentless_delete needs SQLite 3.43 or newer")

A, AB = frozenset("a"), frozenset("ab")


# -- 공통 함수 -----------------------------------------------------------------


def scopes(*values):
    """차례대로 돌려주는 범위 조회. 예외는 낸다. ``calls``가 횟수다."""

    def read():
        value = values[read.calls]
        read.calls += 1
        if isinstance(value, Exception):
            raise value
        return value

    read.calls = 0
    return read


def recorder(outcome=lambda scope: sorted(scope)):
    def compute(scope):
        compute.seen.append(scope)
        return outcome(scope)

    compute.seen = []
    return compute


@pytest.mark.parametrize("after", [A, AB], ids=["same", "one more"])
def test_a_scope_that_still_holds_computes_once(after):
    read, compute = scopes(A, after), recorder()
    assert settle(read, compute) == ["a"]
    assert compute.seen == [A] and read.calls == 2


def test_a_withdrawn_pack_discards_the_answer_and_computes_with_the_new_scope():
    read, compute = scopes(AB, A, A), recorder()
    assert settle(read, compute) == ["a"]
    assert compute.seen == [AB, A] and read.calls == 3


def test_a_pack_swapped_for_another_one_computes_again():
    """개수가 같아도 빠진 팩이 있으면 다시 계산한다."""
    other = frozenset("ac")
    compute = recorder()
    assert settle(scopes(AB, other, other), compute) == ["a", "c"]
    assert compute.seen == [AB, other]


def test_a_scope_that_shrinks_every_time_stops_with_an_error():
    steps = [frozenset(range(n)) for n in range(MAX_COMPUTATIONS + 1, 0, -1)]
    compute = recorder()
    with pytest.raises(ReadError) as exc:
        settle(scopes(*steps), compute)
    assert exc.value.error == SCOPE_CHANGED
    assert compute.seen == steps[:-1]


def test_an_error_of_a_withdrawn_pack_is_discarded():
    def outcome(scope):
        if "b" in scope:
            raise ValueError("depends on b")
        return "answer"

    assert settle(scopes(AB, A, A), recorder(outcome)) == "answer"


@pytest.mark.parametrize("after", [AB, RuntimeError("registry")], ids=["scope holds", "check fails"])
def test_an_error_propagates_unchanged_when_no_withdrawal_is_known(after):
    error = ValueError("own error")

    def outcome(scope):
        raise error

    compute = recorder(outcome)
    with pytest.raises(ValueError) as exc:
        settle(scopes(AB, after), compute)
    assert exc.value is error and compute.seen == [AB]


@pytest.mark.parametrize("values", [(RuntimeError("registry"),), (AB, RuntimeError("registry"))],
                         ids=["first read", "check"])
def test_a_failed_scope_read_fails_the_query(values):
    with pytest.raises(RuntimeError, match="registry"):
        settle(scopes(*values), recorder())


# -- 진입점 셋 -------------------------------------------------------------------


class ReaderEnv(SearchEnv):
    """팩 둘이 공개이고, 질의는 주인이 아닌 사람이 보낸다."""

    def __init__(self, d, monkeypatch) -> None:
        self.reader: Principal | None = None
        super().__init__(d, monkeypatch)
        for pack in (PACK, OTHER):
            set_visibility(self.sql, self.principal, pack, "public-read")
        self.owner = self.principal
        self.outsider = Principal(user_id=create_user(self.sql, "reader"), is_local=False, disabled=False)

    @property
    def principal(self) -> Principal:
        return self.reader or Principal(user_id=self.user_id, is_local=True, disabled=False)

    def ask(self, entry: str, question: str = "omega", **args) -> dict:
        args = {"pack_ids": [PACK, OTHER], "limit": 20, **args}
        self.reader = self.outsider
        try:
            if entry == "mcp":
                return self.query(question, include_pack_provenance=True, **args)
            if entry == "rest":
                try:
                    return self.rest(question, **args)
                except HTTPException as exc:
                    return {"status": exc.status_code, **exc.detail}
            argv = ["--limit", str(args["limit"])]
            for pack in args["pack_ids"] or []:
                argv += ["--pack-id", pack]
            for name in ("offset", "known_seq", "epoch"):
                if name in args:
                    argv += ["--" + name.replace("_", "-"), str(args[name])]
            if args.get("valid_window"):
                argv += ["--valid-window", json.dumps(args["valid_window"])]
            if args.get("include_unpackaged"):
                argv += ["--include-unpackaged"]
            res = self.cli(question, *argv)
            assert res.stdout, res.output
            out = json.loads(res.stdout)
            assert res.exit_code == (1 if "error" in out else 0), res.output
            return {**out, "stderr": res.stderr}
        finally:
            self.reader = None

    def withdraw(self, how: str) -> None:
        with principal_scope(self.owner):
            if how == "private":
                set_visibility(self.sql, self.owner, OTHER, "private")
            else:
                pack_load.delete_pack(OTHER, self.graph, self.docs, self.vec, sql=self.sql)


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = ReaderEnv(tmp_path / "s", monkeypatch)
    for pack, word in ((PACK, "kept"), (OTHER, "gone")):
        e.record(batch(*(law_item(f"law:{word}:{i}", "a", body=f"zz-near omega {word} article {i}",
                                  valid_from="2025-01-01") for i in range(3)), pack=pack))
        for i in range(3):
            e.seed_node(f"plain:{word}:{i}", pack=pack, props={"summary": f"omega {word} plain " + "pad " * i})
            e.seed_source(f"src:{word}:{i}", f"zz-close omega {word} source {i}", pack=pack)
    yield e
    e.close()


def withdraw_at(env, monkeypatch, owner, name: str, how: str, *, before: bool) -> list[int]:
    """``owner.name``의 첫 호출 바로 앞이나 뒤에서 팩을 뺀다. 돌려준 목록의 길이가 호출 수다."""
    real = getattr(owner, name)
    calls: list[int] = []

    def inject(*args, **kwargs):
        calls.append(1)
        first = len(calls) == 1
        if first and before:
            env.withdraw(how)
        out = real(*args, **kwargs)
        if first and not before:
            env.withdraw(how)
        return out

    monkeypatch.setattr(owner, name, inject)
    return calls


# 첫 범위 조회 직후, 첫 레그가 읽기 전, 첫 레그가 읽은 뒤, 마지막 레그가 읽은 뒤.
POINTS = {
    "after the scope": (vsearch, "resolve", True),
    "before the first leg": (HybridQuery, "_bm25_search_with_warnings", True),
    "after the first leg": (HybridQuery, "_bm25_search_with_warnings", False),
    "after the last leg": (HybridQuery, "_graph_expand", False),
}


@needs_fts
@pytest.mark.parametrize("how", ["private", "deleted"])
@pytest.mark.parametrize("point", POINTS)
@pytest.mark.parametrize("entry", ["mcp", "rest", "cli"])
def test_a_pack_withdrawn_during_the_query_leaves_no_trace(env, monkeypatch, entry, point, how):
    before = env.ask(entry)
    assert "gone" in json.dumps(before["results"])
    owner, name, early = POINTS[point]
    calls = withdraw_at(env, monkeypatch, owner, name, how, before=early)
    raced = env.ask(entry)
    assert len(calls) == 2
    assert "gone" not in json.dumps(raced) and OTHER not in json.dumps(raced)
    assert "kept" in json.dumps(raced["results"])
    # 같은 저장소에 다시 보낸 질의와 행, 점수, 순서, 경고가 모두 같다.
    assert raced == env.ask(entry)
    # 저장소를 다시 열어 캐시가 빈 질의와도 같다. 버린 계산의 캐시 값이 섞이지 않았다.
    env.reopen()
    assert raced == env.ask(entry)
    scores = {i["node_id"]: i["score"] for i in before["results"]}
    assert any(scores.get(i["node_id"], i["score"]) != i["score"] for i in raced["results"]), "the pack changed no score"


@needs_fts
@pytest.mark.parametrize("entry", ["mcp", "rest", "cli"])
def test_the_next_window_drops_a_pack_withdrawn_while_it_is_read(env, monkeypatch, entry):
    """첫 응답의 좌표로 다음 창을 읽는 동안 팩이 빠진다. 좌표는 그대로이고 그 팩의 행만 없어진다."""
    as_of = env.ask(entry)["as_of"]
    window = {"offset": 2, **{name: as_of[name] for name in ("known_seq", "epoch", "valid_window")}}
    assert "gone" in json.dumps(env.ask(entry, **window)["results"])
    calls = withdraw_at(env, monkeypatch, HybridQuery, "_graph_expand", "private", before=False)
    raced = env.ask(entry, **window)
    assert len(calls) == 2 and "gone" not in json.dumps(raced) and "kept" in json.dumps(raced["results"])
    assert {name: raced["as_of"][name] for name in ("known_seq", "epoch", "valid_window")} == {
        name: as_of[name] for name in ("known_seq", "epoch", "valid_window")}
    assert raced == env.ask(entry, **window)


@needs_fts
@pytest.mark.parametrize("entry", ["mcp", "rest", "cli"])
def test_a_query_without_a_withdrawal_runs_each_leg_once(env, monkeypatch, entry):
    from opencrab.pack import read_scope as scopes_mod

    counts: dict[str, int] = {}

    def count(owner, name):
        real = getattr(owner, name)

        def spy(*args, **kwargs):
            counts[name] = counts.get(name, 0) + 1
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, spy)

    legs = ("_vector_search", "_bm25_search_with_warnings", "_fts_search", "_graph_expand")
    for name in legs:
        count(HybridQuery, name)
    from opencrab.pack import ownership

    count(ownership, "readable_pack_ids")
    assert scopes_mod.read_scope(env.sql, env.outsider) >= {PACK, OTHER}
    counts.clear()
    env.ask(entry)
    assert counts == {**dict.fromkeys(legs, 1), "readable_pack_ids": 2}


@needs_fts
def test_the_settled_answer_uses_one_pack_set_everywhere(env, monkeypatch):
    """확정된 계산의 BM25 통계와 캐시 키, pending 경고, 표준 식별자가 모두 남은 팩만 쓴다."""
    statistics, identities = [], []
    real_stats, real_enrich = nbm._scope_statistics, canonical_ids.enrich

    def stats(conn, session, pack_set, *args):
        statistics.append(list(pack_set))
        return real_stats(conn, session, pack_set, *args)

    def enrich(graph, items, *, pack_ids, failed):
        identities.append(set(pack_ids))
        return real_enrich(graph, items, pack_ids=pack_ids, failed=failed)

    monkeypatch.setattr(nbm, "_scope_statistics", stats)
    monkeypatch.setattr(canonical_ids, "enrich", enrich)
    # 빠질 팩의 대기 키. 검색 시 소진을 꺼서 경고가 남게 한다.
    monkeypatch.setattr(type(env.docs), "_node_bm25_try_drain", lambda *a, **k: None)
    env.conn.execute(f"INSERT INTO {nbm.PENDING}(space, node_id) VALUES ('resource', 'plain:gone:0')")
    env.conn.commit()
    pending = "BM25 coverage pending changes"
    assert pending in json.dumps(env.ask("mcp"))
    statistics.clear()
    identities.clear()

    withdraw_at(env, monkeypatch, HybridQuery, "_graph_expand", "private", before=False)
    raced = env.ask("mcp")
    assert statistics == [sorted([PACK, OTHER]), [PACK]]
    assert OTHER in identities[0] and OTHER not in identities[-1] and len(identities) == 2
    assert pending not in json.dumps(raced)


@needs_fts
@pytest.mark.parametrize("entry", ["mcp", "rest"])
def test_auto_pack_does_not_choose_a_pack_withdrawn_during_the_search(env, monkeypatch, entry):
    args = {"pack_ids": None, "auto_pack": True}
    chosen = env.ask(entry, "gone", **args)
    assert [p["pack_id"] for p in chosen["selected_packs"]] == [OTHER]
    calls = withdraw_at(env, monkeypatch, type(env.docs), "node_bm25_search", "private", before=False)
    raced = env.ask(entry, "gone", **args)
    assert calls and OTHER not in [p["pack_id"] for p in raced["selected_packs"]]
    assert OTHER not in json.dumps(raced) and "gone article" not in json.dumps(raced)
    assert raced == env.ask(entry, "gone", **args)


@needs_fts
def test_the_rest_keyword_fallback_drops_a_withdrawn_pack(env, monkeypatch):
    """대체 검색은 요청 팩이 아니라 읽기 범위 전체를 본다."""
    monkeypatch.setattr(HybridQuery, "query", lambda self, *a, **k: QueryOutcome([], []))
    assert "gone" in json.dumps(env.ask("rest", "plain", pack_ids=[PACK])["keyword_fallback"])
    calls = withdraw_at(env, monkeypatch, HybridQuery, "keyword_search", "private", before=False)
    raced = env.ask("rest", "plain", pack_ids=[PACK])
    assert len(calls) == 2
    assert raced["keyword_fallback"] and "gone" not in json.dumps(raced["keyword_fallback"])


@needs_fts
@pytest.mark.parametrize("entry", ["mcp", "rest", "cli"])
def test_an_error_that_only_a_withdrawn_pack_causes_is_not_returned(env, monkeypatch, entry):
    """빠진 팩에만 있는 시간대 때문에 나는 좌표 오류."""
    item = law_item("law:gone:zone", "z", body="omega gone zone", valid_from="2025-01-01", jurisdiction="US")
    item["version"]["jurisdiction_time_zone"] = "America/New_York"
    env.record(batch(item, pack=OTHER))
    day = {"from": "2030-01-01T00:00:00.000000Z", "to": "2030-01-01T00:00:00.000001Z"}
    window = {"Asia/Seoul": day}
    assert env.ask(entry, valid_window=window)["error"] == "valid_window_zone_missing"
    calls = withdraw_at(env, monkeypatch, vsearch, "resolve", "private", before=True)
    raced = env.ask(entry, valid_window=window)
    assert len(calls) == 2 and "error" not in raced and raced["results"]
    assert raced == env.ask(entry, valid_window=window)


@needs_fts
def test_effects_happen_once_for_the_settled_answer(env, monkeypatch):
    withdraw_at(env, monkeypatch, HybridQuery, "_graph_expand", "private", before=False)
    env.ask("mcp")
    assert len(env.billing.calls) == 1


@needs_fts
def test_rest_writes_one_audit_event_and_the_cli_prints_a_warning_once(env, monkeypatch):
    import apps.api.main as api

    events = []
    monkeypatch.setattr(api, "_write_event", lambda docs, kind, *a: events.append(kind))
    calls = withdraw_at(env, monkeypatch, HybridQuery, "_graph_expand", "private", before=False)
    env.ask("rest")
    assert len(calls) == 2 and events == ["query"]
    with principal_scope(env.owner):
        set_visibility(env.sql, env.owner, OTHER, "public-read")
    calls.clear()
    out = env.ask("cli", include_unpackaged=True)
    assert len(calls) == 2
    # 첫 경고는 확정된 계산에만, 둘째 경고는 두 계산 모두에 있다.
    assert out["stderr"].count("--pack-id values are unavailable") == 1
    assert out["stderr"].count("--include-unpackaged is not honoured") == 1


@needs_fts
@pytest.mark.parametrize("entry", ["mcp", "rest", "cli"])
def test_a_failed_check_after_an_error_keeps_the_error_name(env, monkeypatch, entry):
    from opencrab.pack import ownership

    real, reads = ownership.readable_pack_ids, []

    def flaky(sql, principal):
        reads.append(1)
        if len(reads) == 2:
            raise RuntimeError("registry")
        return real(sql, principal)

    monkeypatch.setattr(ownership, "readable_pack_ids", flaky)
    day = {"from": "2030-01-01T00:00:00.000000Z", "to": "2030-01-01T00:00:00.000001Z"}
    assert env.ask(entry, valid_window={"Asia/Tokyo": day})["error"] == "valid_window_zone_missing"
    assert len(reads) == 2


@needs_fts
@pytest.mark.parametrize("nth", [1, 2, 3])
def test_a_withdrawal_from_another_connection_inside_a_leg_snapshot(env, monkeypatch, nth):
    """레그의 읽기 스냅숏이 열린 동안 다른 스레드의 연결이 팩을 비공개로 바꾼다."""
    real, seen, errors = vsearch.VersionScope.check_epoch, [], []

    def withdraw():
        try:
            env.withdraw("private")
        except Exception as exc:  # noqa: BLE001 -- the test asserts on it
            errors.append(exc)

    def check(self, conn):
        out = real(self, conn)
        seen.append(1)
        if len(seen) == nth:
            thread = threading.Thread(target=withdraw)
            thread.start()
            thread.join(60)
            assert not thread.is_alive()
        return out

    assert "gone" in json.dumps(env.ask("mcp")["results"])
    monkeypatch.setattr(vsearch.VersionScope, "check_epoch", check)
    raced = env.ask("mcp")
    assert len(seen) > nth and errors == []
    assert "gone" not in json.dumps(raced) and "kept" in json.dumps(raced["results"])
    assert raced == env.ask("mcp")


class FiveFileEnv(ReaderEnv):
    """등록부와 검색 표가 서로 다른 파일에 있는 배치. 판본은 없다."""

    def __init__(self, d, monkeypatch) -> None:
        d.mkdir(parents=True)
        monkeypatch.setenv("LOCAL_DATA_DIR", str(d))
        self.d, self.monkeypatch, self.billing, self.reader = d, monkeypatch, FakeBilling(), None
        self.graph = LocalGraphStore(str(d / "graph.db"))
        self.docs = LocalSQLDocStore(str(d / "doc_store.db"))
        self.vec = SqliteVecStore(str(d / "vectors.db"), embedding_function=mark_embedder(4), dim=4)
        self.sql = SQLStore(f"sqlite:///{d / 'opencrab.db'}")
        self.hybrid = HybridQuery(self.vec, self.graph, doc_store=self.docs)
        self.user_id = create_user(self.sql, "owner", is_local=True)
        self.owner = self.principal
        for pack, word in ((PACK, "kept"), (OTHER, "gone")):
            create_pack(self.sql, self.user_id, pack)
            set_visibility(self.sql, self.owner, pack, "public-read")
            for i in range(3):
                node = {"pack_id": pack, "summary": f"omega {word} plain " + "pad " * i}
                self.graph.upsert_node("Document", f"plain:{word}:{i}", dict(node), "resource")
                self.docs.upsert_node_doc("resource", "Document", f"plain:{word}:{i}", dict(node))
                text, meta = f"zz-close omega {word} source {i}", {"pack_id": pack, "space": "resource"}
                self.docs.upsert_source(f"src:{word}:{i}", text, dict(meta))
                self.vec.upsert_texts([text], [dict(meta)], [f"src:{word}:{i}"])
        self.outsider = Principal(user_id=create_user(self.sql, "reader"), is_local=False, disabled=False)


@needs_fts
@pytest.mark.parametrize("entry", ["mcp", "rest", "cli"])
def test_stores_in_separate_files_drop_a_withdrawn_pack(tmp_path, monkeypatch, entry):
    env = FiveFileEnv(tmp_path / "five", monkeypatch)
    try:
        assert "gone" in json.dumps(env.ask(entry)["results"])
        calls = withdraw_at(env, monkeypatch, HybridQuery, "_fts_search", "private", before=False)
        raced = env.ask(entry)
        assert len(calls) == 2
        assert "gone" not in json.dumps(raced) and "kept" in json.dumps(raced["results"])
        assert raced == env.ask(entry)
    finally:
        env.close()


@needs_fts
@pytest.mark.parametrize("entry", ["mcp", "rest", "cli"])
def test_a_scope_that_never_settles_is_an_error_without_the_pack(env, monkeypatch, entry):
    monkeypatch.setattr(settled_scope, "MAX_COMPUTATIONS", 1)
    withdraw_at(env, monkeypatch, HybridQuery, "_graph_expand", "private", before=False)
    raced = env.ask(entry)
    assert raced["error"] == SCOPE_CHANGED and "results" not in raced
    assert OTHER not in json.dumps(raced) and env.billing.calls == []
    if entry == "rest":
        assert raced["status"] == 503
