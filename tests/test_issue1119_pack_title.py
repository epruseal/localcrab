"""팩 제목의 읽기와 ``packs set-title``(#1119). 단일 SQLite, 다섯 파일과 PostgreSQL이 같은 시험을 돈다. 합성 자료만 쓴다."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

pytest.importorskip("fastapi")

from apps.api import main as api  # noqa: E402
from opencrab import locking  # noqa: E402
from opencrab.auth import Principal, create_user, principal_scope  # noqa: E402
from opencrab.ontology.builder import OntologyBuilder  # noqa: E402
from opencrab.pack import ownership  # noqa: E402
from opencrab.pack.lifecycle import ensure_anchor  # noqa: E402
from opencrab.pack.titles import set_title  # noqa: E402
from opencrab.versions.admin import AdminError  # noqa: E402
from tests._pack_dates_env import raw_write  # noqa: E402
from tests._version_pg_env import PG_URL  # noqa: E402
from tests.test_factory_single_file import (  # noqa: E402
    _fresh_single_registry as single_registry,  # noqa: F401  (autouse 고정물)
)
from tests.test_pack_audit import A, B, World, _content  # noqa: E402
from tests.test_pack_register_command import LAYOUTS, PgWorld, _stores, _table  # noqa: E402

ANCHOR = f"dataset:{A}"
OLD = "2020-01-02 03:04:05"
NEW = {"title": "Harbor pilot handbook", "description": "berth crane tide"}


@pytest.fixture(params=LAYOUTS)
def world(request, tmp_path, monkeypatch):
    """팩 둘의 제목은 등록부에서도 앵커에서도 팩 id다."""
    if request.param == "postgres" and not PG_URL:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    if request.param == "postgres":
        w = PgWorld(tmp_path, monkeypatch)  # 저장소를 만드는 함수와 같이 엔진만 함께 쓴다.
    else:
        w = World(request.param, tmp_path, monkeypatch)
    try:
        w.open()
        for pack in (A, B):
            w.call("pack_create", title=pack, pack_id=pack, description="old words", **_content(pack))
        w.close()
        _set_property(w, "note", "kept")
        w.run("sql", f"UPDATE packs SET ingested_at = '{OLD}', updated_at = '{OLD}'")
        yield w
    finally:
        w.close()
        if request.param == "postgres":
            w.env.close()


def _set_property(world: World, key: str, value: str) -> None:
    """앵커의 속성 하나를 그래프와 문서에 바로 쓴다."""
    for role, table in (("graph", "graph_nodes"), ("docs", "doc_nodes")):
        changed = (f"properties = jsonb_set(properties, '{{{key}}}', CAST(:v AS jsonb))" if world.layout == "postgres"
                   else f"properties = json_set(properties, '$.{key}', json(:v))")
        world.run(role, f"UPDATE {table} SET {changed} WHERE node_id = :n", {"v": json.dumps(value), "n": ANCHOR})


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _state(world: World) -> dict[str, Any]:
    """닫힌 저장소에서 읽은 팩 A의 등록 행과 앵커, 그 앵커의 문서와 벡터."""
    [(title, description, ingested, updated)] = world.run(
        "sql", "SELECT title, description, ingested_at, updated_at FROM packs WHERE pack_id = :p", {"p": A})
    graph = world.run("graph", "SELECT properties FROM graph_nodes WHERE node_id = :n", {"n": ANCHOR})
    docs = world.run("docs", "SELECT properties FROM doc_nodes WHERE node_id = :n", {"n": ANCHOR})
    vectors = world.run("vec", f"SELECT document, metadata FROM {_table(world)} WHERE node_id = :n", {"n": ANCHOR})
    return {"registry": (title, description), "ingested": str(ingested)[:19], "touched": str(updated)[:19] != OLD,
            "graph": [_json(row[0]) for row in graph], "docs": [_json(row[0]) for row in docs],
            "vectors": [(row[0], _json(row[1])) for row in vectors]}


def _whole(world: World) -> dict[str, list[str]]:
    """제목 명령이 닿는 표의 모든 행."""
    tables = {"packs": "sql", "graph_nodes": "graph", "graph_edges": "graph", "doc_nodes": "docs",
              "doc_sources": "docs", "ontology_nodes": "sql", "ontology_edges": "sql"}
    out = {table: sorted(map(repr, world.run(role, f"SELECT * FROM {table}"))) for table, role in tables.items()}
    vectors = world.run("vec", f"SELECT node_id, document, metadata, embedding FROM {_table(world)}")
    return out | {"vectors": sorted(map(repr, vectors))}


def _cli(world: World, *args: str) -> tuple[int, dict[str, Any]]:
    from opencrab import auth, cli, config

    with world.monkeypatch.context() as patched:
        patched.setattr(config, "get_settings", lambda: world.settings)
        patched.setattr(auth, "require_local_principal", lambda *a, **k: world.principal)
        if world.layout == "postgres":
            # 팩토리는 public 스키마를 쓴다. 이 시험의 스키마에서 연 저장소를 주고 닫지 않게 한다.
            env = world.env
            stores = SimpleNamespace(graph=env.graph, doc=env.docs, vector=env.vec, sql=env.sql)
            for store in vars(stores).values():
                patched.setattr(store, "close", lambda: None)
            patched.setattr(cli, "_make_stores", lambda *a, **k: stores)
        result = CliRunner().invoke(cli.main, ["packs", "set-title", *args])
    return result.exit_code, json.loads(result.stdout)


def _set(world: World, *, apply: bool = True, principal: Principal | None = None, pack: str = A, **values: Any):
    values = {"title": None, "description": None} | values
    return set_title(_stores(world), principal or world.principal, pack, data_dir=str(world.root), apply=apply, **values)


def _api(world: World) -> tuple[Any, Any]:
    auth = api.AuthContext(user_id=world.user_id, tier="free", principal=world.principal)
    return auth, SimpleNamespace(sql=world.ctx["sql"], graph=world.ctx["graph"], settings=world.settings)


def _shown(world: World, query: str) -> dict[str, Any]:
    """읽는 자리들이 내는 팩 A의 제목과, 제목으로 물었을 때의 1위."""
    world.open()
    try:
        [listed] = [p["title"] for p in world.call("content_pack_list")["packs"] if p["pack_id"] == A]
        ranked = [(p["pack_id"], p["title"]) for p in world.call("content_pack_list", query=query)["packs"]]
        auth, ctx = _api(world)
        [rest] = [p["title"] for p in api.list_packs(auth, ctx)["packs"] if p["pack_id"] == A]
        changed = api.set_pack_visibility(A, api.VisibilityRequest(visibility="private"), auth, ctx)["title"]
    finally:
        world.close()
    return {"list": listed, "rest": rest, "visibility": changed, "top": ranked[:1]}


# ---------------------------------------------------------------------------
# 읽기
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("registry", [A, f" {A} ", "", None])
def test_a_title_that_is_the_pack_id_gives_way_to_the_anchor(world, registry):
    """등록부의 제목이 비었거나 팩 id면 목록, 질의 순위와 REST가 앵커의 제목을 쓴다."""
    _set_property(world, "title", "Harbor pilot handbook")
    world.run("sql", "UPDATE packs SET title = :t WHERE pack_id = :p", {"t": registry, "p": A})
    want = "Harbor pilot handbook"
    assert _shown(world, want) == {"list": want, "rest": want, "visibility": want, "top": [(A, want)]}


def test_the_manifest_comes_before_the_anchor_and_the_registry_before_both(world):
    _set_property(world, "title", "Anchor words")
    stage = world.root / "packs" / A / "stage"
    stage.mkdir(parents=True)
    (stage / "manifest.json").write_text(json.dumps({"pack_id": A, "title": "Manifest words"}), encoding="utf-8")
    want = "Manifest words"
    assert _shown(world, want) == {"list": want, "rest": want, "visibility": want, "top": [(A, want)]}
    want = "Registry words"
    world.run("sql", "UPDATE packs SET title = :t WHERE pack_id = :p", {"t": want, "p": A})
    assert _shown(world, want) == {"list": want, "rest": want, "visibility": want, "top": [(A, want)]}


def test_a_pack_without_a_title_shows_its_id(world):
    """대조군. 어디에도 제목이 없으면 id를 낸다. 앵커의 제목도 id인 팩이 그렇다."""
    assert _shown(world, A) == {"list": A, "rest": A, "visibility": A, "top": [(A, A)]}


# ---------------------------------------------------------------------------
# 바꾸기
# ---------------------------------------------------------------------------


def test_the_plan_shows_both_values_and_writes_nothing(world):
    before = _whole(world)
    code, out = _cli(world, A, "--title", " Harbor pilot handbook ", "--description", "berth crane tide")
    old = {"title": A, "description": "old words"}
    assert (code, out) == (0, {
        "schema": "localcrab.pack-title/v1", "mode": "plan", "pack_id": A, "applied": False,
        "registry": {"before": old, "after": NEW}, "anchor": {"before": old, "after": NEW},
    })
    assert _whole(world) == before


def test_apply_changes_the_two_values_everywhere_and_nothing_else(world):
    before, others = _state(world), _whole(world)
    code, out = _cli(world, A, "--title", NEW["title"], "--description", NEW["description"], "--apply")
    assert (code, out["mode"], out["applied"], out["anchor"]["after"]) == (0, "apply", True, NEW)
    after = _state(world)
    assert after["registry"] == (NEW["title"], NEW["description"])
    assert after["ingested"] == OLD and after["touched"]
    for store in ("graph", "docs"):
        [old], [new] = before[store], after[store]
        assert new == old | NEW and new["note"] == "kept"
    [(document, metadata)] = after["vectors"]
    assert NEW["title"] in document and NEW["description"] in document and "old words" not in document
    assert metadata == before["vectors"][0][1]
    # 다른 노드와 팩 B의 행은 그대로다. 앵커와 등록 행만 바뀐다.
    now = _whole(world)
    for table, rows in others.items():
        mine = f"'{A}'" if table == "packs" else f"'{ANCHOR}'"
        assert [row for row in now[table] if mine not in row] == [row for row in rows if mine not in row], table
        assert len(now[table]) == len(rows), table
    want = NEW["title"]
    assert _shown(world, want) == {"list": want, "rest": want, "visibility": want, "top": [(A, want)]}


def test_one_value_leaves_the_other_and_an_empty_description_clears_it(world):
    _set_property(world, "space", "resource")  # 문서에도 있던 키는 남는다
    assert _cli(world, A, "--title", "Harbor", "--apply")[0] == 0
    state = _state(world)
    assert state["docs"][0]["space"] == "resource" and "id" not in state["docs"][0]
    assert state["registry"] == ("Harbor", "old words") and state["graph"][0]["description"] == "old words"
    assert _cli(world, A, "--description", "", "--apply")[0] == 0
    state = _state(world)
    assert state["registry"] == ("Harbor", "") and state["graph"][0]["title"] == "Harbor"
    assert [row[0]["description"] for row in (state["graph"], state["docs"])] == ["", ""]


@pytest.mark.parametrize("apply", [False, True])
def test_a_refusal_writes_nothing(world, apply):
    """남의 팩, 없는 팩과 준비되지 않은 팩의 답이 같다."""
    world.open()
    other = Principal(user_id=create_user(world.ctx["sql"], "other"), is_local=False, disabled=False)
    ownership.create_pack(world.ctx["sql"], other.user_id, "theirs", title="t")
    ownership.create_pack(world.ctx["sql"], other.user_id, "theirs-public", title="t")
    ownership.set_visibility(world.ctx["sql"], other, "theirs-public", "public-read")
    world.close()
    world.run("sql", "UPDATE packs SET status = 'partial' WHERE pack_id = :p", {"p": B})
    before = _whole(world)
    flag = ["--apply"] if apply else []
    answers = [_cli(world, pack, "--title", "x", *flag) for pack in ("no-such-pack", "theirs", "theirs-public", B)]
    assert answers[0][0] == 1 and answers[0][1]["error"] == "pack_not_found"
    assert answers == [answers[0]] * 4
    for args, error in (([], "nothing_to_change"), (["--title", "  "], "empty_title"),
                        (["--title", "t" * 513], "title_too_long")):
        code, out = _cli(world, A, *args, *flag)
        assert (code, out["error"]) == (1, error)
    assert _whole(world) == before
    assert _cli(world, A, "--title", "t" * 512, *flag)[0] == 0


def test_the_embedding_comes_before_the_lock(world):
    world.open()
    vector, held = world.ctx["vector"], []
    real = vector._ef

    def spy(texts: list[str]) -> Any:
        held.append(str(world.root.resolve() / "write.lock") in getattr(locking._held, "locks", {}))
        return real(texts)

    vector._ef = spy
    try:
        _set(world, **NEW)
    finally:
        vector._ef = real
        world.close()
    assert held == [False]


def test_a_failed_embedding_leaves_the_registry_and_the_anchor(world):
    before = _whole(world)

    def fail(_texts: list[str]) -> Any:
        raise ConnectionError("private backend text")

    world.open()
    vector = world.ctx["vector"]
    real, vector._ef = vector._ef, fail
    with pytest.raises(AdminError) as raised:
        _set(world, **NEW)
    vector._ef = real
    world.close()
    assert raised.value.payload() == {"error": "embedding_failed", "detail": "nothing was written: ConnectionError"}
    assert _whole(world) == before


@pytest.mark.parametrize("leg", ["graph", "docs", "vector", "registry"])
def test_a_failed_write_is_undone_or_finished_by_the_same_command(world, monkeypatch, leg):
    """한 트랜잭션인 배치는 모두 되돌린다. 다섯 파일은 앵커를 먼저 쓰고, 같은 명령이 나머지를 마친다."""
    before = _whole(world)

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("write failed")

    world.open()
    with monkeypatch.context() as patched:
        if leg == "registry":
            patched.setattr(ownership, "set_pack_texts", fail)
        else:
            store, name = {"graph": ("graph", "reclassify_node"), "docs": ("docs", "upsert_node_doc"),
                           "vector": ("vector", "upsert_texts" if world.layout == "five" else "upsert_precomputed"),
                           }[leg]
            patched.setattr(world.ctx[store], name, fail)
        with pytest.raises((AdminError, RuntimeError)) as raised:
            _set(world, **NEW)
    world.close()
    if leg != "registry":
        assert raised.value.error == "anchor_not_written" and leg in raised.value.detail
    if world.layout == "five" and leg != "graph":
        state = _state(world)
        assert state["registry"] == (A, "old words") and state["graph"][0]["title"] == NEW["title"]
    else:
        assert _whole(world) == before
    assert _cli(world, A, "--title", NEW["title"], "--description", NEW["description"], "--apply")[0] == 0
    state = _state(world)
    assert state["registry"] == (NEW["title"], NEW["description"])
    assert [row[0]["title"] for row in (state["graph"], state["docs"])] == [NEW["title"]] * 2
    assert NEW["title"] in state["vectors"][0][0]


@pytest.mark.parametrize("anchor", ["missing", "foreign"])
def test_a_pack_without_its_anchor_changes_the_registry_only(world, anchor):
    """앵커를 만들지 않는다. 앵커 자리의 노드가 다른 팩의 것이면 그 노드도 바꾸지 않는다."""
    if anchor == "missing":
        for role, table in (("graph", "graph_nodes"), ("docs", "doc_nodes"), ("sql", "ontology_nodes")):
            world.run(role, f"DELETE FROM {table} WHERE node_id = :n", {"n": ANCHOR})
        world.run("vec", f"DELETE FROM {_table(world)} WHERE node_id = :n", {"n": ANCHOR})
    else:
        _set_property(world, "pack_id", B)
    before = _state(world)
    code, out = _cli(world, A, "--title", "Harbor", "--apply")
    assert code == 0 and out["anchor"] is None and out["applied"] and "packs repair-anchors" in out["note"]
    after = _state(world)
    assert after["registry"] == ("Harbor", "old words") and after["ingested"] == OLD and after["touched"]
    assert [after[name] for name in ("graph", "docs", "vectors")] == [before[name] for name in ("graph", "docs", "vectors")]
    if anchor == "missing":
        world.open()
        ctx = world.ctx
        builder = OntologyBuilder(ctx["graph"], ctx["docs"], ctx["sql"], vec=ctx["vector"])
        with principal_scope(world.principal):
            made = ensure_anchor(ctx["sql"], builder, ctx["graph"], ctx["docs"], ctx["vector"], A,
                                 principal=world.principal, apply=True)
        world.close()
        assert made["action"] == "created" and _state(world)["graph"][0]["title"] == "Harbor"


def test_the_vector_of_a_source_with_the_id_of_the_anchor_stays(world):
    """벡터 자리는 id마다 하나다. 원문의 글을 앵커의 글로 덮으면 그 원문을 의미 검색에서 찾지 못한다."""
    world.open()
    ctx = world.ctx
    raw_write(ctx["sql"], lambda: ctx["docs"].upsert_source(ANCHOR, "source body", {"pack_id": A}), A)
    raw_write(ctx["sql"], lambda: ctx["vector"].upsert_texts(["source body"], [{"pack_id": A, "chunk": 1}], [ANCHOR]), A)
    world.close()
    before = _state(world)["vectors"]
    assert before[0][0] == "source body"
    assert _cli(world, A, "--title", NEW["title"], "--apply")[0] == 0
    state = _state(world)
    assert state["vectors"] == before
    assert state["registry"][0] == state["graph"][0]["title"] == state["docs"][0]["title"] == NEW["title"]


def test_an_anchor_of_another_shape_is_refused(world):
    world.run("graph", "UPDATE graph_nodes SET node_type = 'Document' WHERE node_id = :n", {"n": ANCHOR})
    before = _whole(world)
    for flag in ([], ["--apply"]):
        code, out = _cli(world, A, "--title", "Harbor", *flag)
        assert (code, out["error"]) == (1, "anchor_shape")
    assert _whole(world) == before


def test_a_pack_made_again_during_the_embedding_is_refused(tmp_path, monkeypatch):
    """세대는 단일 SQLite만 있다. 계획 때의 세대와 잠금 안의 세대가 다르면 쓰지 않는다."""
    w = World("single", tmp_path, monkeypatch).open()
    w.call("pack_create", title=A, pack_id=A, **_content(A))
    w.close()
    before = _whole(w)
    w.open()
    shared, seen = w.ctx["sql"].shared_file, []

    def next_generation(_pack: str) -> str:
        seen.append(None)
        return str(len(seen)) * 32

    with monkeypatch.context() as patched:
        patched.setattr(shared, "pack_incarnation", next_generation)
        with pytest.raises(AdminError) as raised:
            _set(w, title="Harbor")
    w.close()
    assert raised.value.error == "changed" and len(seen) == 2
    assert _whole(w) == before
