"""팩 제목의 읽기와 ``packs set-title``(#1119). 단일 SQLite, 다섯 파일과 PostgreSQL이 같은 시험을 돈다. 합성 자료만 쓴다."""

from __future__ import annotations

import json
import shutil
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

pytest.importorskip("fastapi")

from apps.api import main as api  # noqa: E402
from opencrab.auth import Principal, create_user  # noqa: E402
from opencrab.locking import write_lock  # noqa: E402
from opencrab.pack import ownership  # noqa: E402
from tests._version_pg_env import PG_URL  # noqa: E402
from tests.test_cli_bundle_1057 import _cells  # noqa: E402
from tests.test_factory_single_file import (  # noqa: E402
    _fresh_single_registry as single_registry,  # noqa: F401  (autouse 고정물)
)
from tests.test_pack_audit import A, B, World, _content  # noqa: E402
from tests.test_pack_register_command import LAYOUTS, PgWorld, _table  # noqa: E402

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


def _registry(world: World, pack: str = A) -> tuple[Any, ...]:
    """닫힌 저장소에서 읽은 등록 행의 제목과 설명, 두 시각이 그대로인지."""
    [(title, description, ingested, updated)] = world.run(
        "sql", "SELECT title, description, ingested_at, updated_at FROM packs WHERE pack_id = :p", {"p": pack})
    return title, description, str(ingested)[:19] == OLD, str(updated)[:19] == OLD


def _whole(world: World) -> dict[str, list[str]]:
    """모든 저장소의 모든 표의 행."""
    listing = ("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()" if world.layout == "postgres"
               else "SELECT name FROM sqlite_master WHERE type = 'table'")
    out = {}
    for role in ("sql", "graph", "docs", "vec") if world.layout == "five" else ("sql",):
        for (table,) in world.run(role, listing):
            out[f"{role}.{table}"] = sorted(map(repr, world.run(role, f'SELECT * FROM "{table}"')))
    names = {name.split(".")[1]: rows for name, rows in out.items()}
    assert all(names[table] for table in ("packs", "graph_nodes", "graph_edges", "doc_nodes"))
    assert any(ANCHOR in row for row in names[_table(world)])
    return out


def _packs(world: World, *args: str) -> Any:
    """``opencrab packs`` 명령 하나를 부른다."""
    from opencrab import auth, cli, config

    def stores(_cfg: Any, **wanted: bool) -> SimpleNamespace:
        # 팩토리는 public 스키마를 쓴다. 이 시험의 스키마에서 연 저장소를 준다.
        graph = world.env.graph if wanted.get("graph") else None
        return SimpleNamespace(graph=graph, doc=None, vector=None, sql=world.env.sql, close=lambda: None)

    with world.monkeypatch.context() as patched:
        patched.setattr(config, "get_settings", lambda: world.settings)
        patched.setattr(auth, "require_local_principal", lambda *a, **k: world.principal)
        patched.setenv("COLUMNS", "400")
        if world.layout == "postgres":
            patched.setattr(cli, "_make_stores", stores)
        return CliRunner().invoke(cli.main, ["packs", *args])


def _cli(world: World, *args: str) -> tuple[int, dict[str, Any]]:
    result = _packs(world, "set-title", *args)
    return result.exit_code, json.loads(result.stdout)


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
    table, shown = _packs(world, "list"), _packs(world, "show", A)
    assert table.exit_code == shown.exit_code == 0, (table.output, shown.output)
    return {"list": listed, "rest": rest, "visibility": changed, "top": ranked[:1],
            "cli": _cells(table.stdout, A)[1], "show": json.loads(shown.stdout)["title"]}


# ---------------------------------------------------------------------------
# 읽기
# ---------------------------------------------------------------------------


def _same(world: World, want: str) -> None:
    """MCP, REST, CLI의 목록과 순위가 같은 제목을 낸다."""
    assert _shown(world, want) == {"list": want, "rest": want, "visibility": want, "top": [(A, want)],
                                   "cli": want, "show": want}


def _manifest(world: World, title: str) -> None:
    stage = world.root / "packs" / A / "stage"
    stage.mkdir(parents=True)
    (stage / "manifest.json").write_text(json.dumps({"pack_id": A, "title": title}), encoding="utf-8")


@pytest.mark.parametrize("registry", [A, f" {A} ", "", None])
def test_a_title_that_is_the_pack_id_gives_way_to_the_anchor(world, registry):
    """등록부의 제목이 비었거나 팩 id면 목록, 질의 순위와 REST가 앵커의 제목을 쓴다."""
    _set_property(world, "title", "Harbor pilot ontology pack")
    world.run("sql", "UPDATE packs SET title = :t WHERE pack_id = :p", {"t": registry, "p": A})
    _same(world, "Harbor pilot ontology pack")


def test_the_manifest_comes_before_the_anchor_and_the_registry_before_both(world):
    _manifest(world, " Manifest words ")
    for anchor in ("", "Anchor words"):  # 매니페스트만 있는 팩과 둘 다 있는 팩
        _set_property(world, "title", anchor)
        _same(world, "Manifest words")
    shutil.rmtree(world.root / "packs")
    _manifest(world, "  ")  # 공백뿐인 제목은 앵커의 제목을 가리지 않는다.
    _same(world, "Anchor words")
    world.run("sql", "UPDATE packs SET title = 'Registry words' WHERE pack_id = :p", {"p": A})
    _same(world, "Registry words")


@pytest.mark.parametrize(("anchor", "manifest"), [(A, None), ("", None), ("  ", None), ("", "  ")])
def test_a_pack_without_a_title_shows_its_id(world, anchor, manifest):
    """대조군. 어디에도 제목이 없으면 id를 낸다. 공백뿐인 제목도 없는 것이다."""
    if manifest is not None:
        _manifest(world, manifest)
    _set_property(world, "title", anchor)
    world.run("sql", "UPDATE packs SET title = NULL WHERE pack_id = :p", {"p": A})
    _same(world, A)


@pytest.mark.parametrize("anchor", ["Anchor words", "", A])
def test_a_manifest_title_that_is_the_pack_id_does_not_hide_the_anchor(world, anchor):
    """#1134: ``assemble-pack-v1``은 제목을 주지 않으면 매니페스트의 제목에 팩 id를 쓴다."""
    _manifest(world, A)
    _set_property(world, "title", anchor)
    world.run("sql", "UPDATE packs SET title = NULL WHERE pack_id = :p", {"p": A})
    _same(world, anchor or A)


def _forked(world: World, new: str, **texts: str) -> tuple[Any, ...]:
    """A의 포크가 보이는 제목, 등록부의 글과 앵커의 글."""
    world.open()
    try:
        answer = world.call("pack_fork", pack_id=A, new_pack_id=new, **texts)
        assert answer["status"] == "ok", answer
        [shown] = [p["title"] for p in world.call("content_pack_list")["packs"] if p["pack_id"] == new]
        anchor = world.ctx["graph"].pack_anchor_texts([new])[new]
    finally:
        world.close()
    title, description, *_ = _registry(world, new)
    return shown, (title or "", description or ""), anchor


@pytest.mark.parametrize("registry", [A, None])
def test_a_fork_takes_the_texts_that_the_source_shows(world, registry):
    """#1134: 등록부에 없는 글은 매니페스트와 앵커의 것을 쓴다."""
    _set_property(world, "title", "Anchor words")
    _set_property(world, "description", "anchor text")
    world.run("sql", "UPDATE packs SET title = :t, description = NULL WHERE pack_id = :p", {"t": registry, "p": A})
    assert _forked(world, "copy-1") == ("Anchor words", ("Anchor words", "anchor text"), ("Anchor words", "anchor text"))
    _manifest(world, "Manifest words")
    assert _forked(world, "copy-2") == ("Manifest words", ("Manifest words", "anchor text"), ("Manifest words", "anchor text"))


def test_a_fork_of_a_pack_without_a_title_shows_its_own_id(world):
    """원본의 id를 제목이나 설명으로 옮기지 않는다."""
    _manifest(world, A)
    _set_property(world, "description", "")
    world.run("sql", "UPDATE packs SET description = NULL WHERE pack_id = :p", {"p": A})
    assert _forked(world, "copy") == ("copy", ("", ""), ("", ""))


def test_a_fork_takes_a_manifest_text_that_the_registry_cannot_hold(world):
    """512자가 넘는 제목은 자르고, 짝이 없는 서로게이트는 바꾼다. 목록은 이런 글도 보인다."""
    _manifest(world, "t" * 511 + "\ud83d more")
    world.run("sql", "UPDATE packs SET title = NULL WHERE pack_id = :p", {"p": A})
    title = "t" * 511 + "?"
    assert _forked(world, "copy") == (title, (title, "old words"), (title, "old words"))


def test_a_fork_with_its_own_texts_or_a_named_source_stays_as_it_was(world):
    """대조군. 준 글이 앞이고, 다음이 등록부의 글이다. 빈 글을 주면 비운다."""
    world.run("sql", "UPDATE packs SET title = 'Registry words' WHERE pack_id = :p", {"p": A})
    assert _forked(world, "copy-1") == ("Registry words", ("Registry words", "old words"), ("Registry words", "old words"))
    given = {"title": "Mine", "description": ""}
    assert _forked(world, "copy-2", **given) == ("Mine", ("Mine", ""), ("Mine", ""))


# ---------------------------------------------------------------------------
# 바꾸기
# ---------------------------------------------------------------------------


NOTE = "the title of the anchor node stays; load the changed pack file again to change it"


def test_the_plan_shows_both_values_and_writes_nothing(world):
    before = _whole(world)
    code, out = _cli(world, A, "--title", " Harbor pilot handbook ", "--description", "berth crane tide")
    assert (code, out) == (0, {
        "schema": "localcrab.pack-title/v1", "mode": "plan", "pack_id": A, "applied": False, "note": NOTE,
        "before": {"title": A, "description": "old words"}, "after": NEW,
    })
    assert _whole(world) == before


def test_apply_changes_the_registry_row_and_nothing_else(world):
    before = _whole(world)
    code, out = _cli(world, A, "--title", NEW["title"], "--description", NEW["description"], "--apply")
    assert (code, out["mode"], out["applied"], out["after"], out["note"]) == (0, "apply", True, NEW, NOTE)
    assert _registry(world) == (NEW["title"], NEW["description"], True, False)
    now = _whole(world)
    assert set(now) == set(before)
    assert [table for table in before if now[table] != before[table]] == ["sql.packs"]
    [old], [new] = ([row for row in rows["sql.packs"] if row not in other["sql.packs"]]
                    for rows, other in ((before, now), (now, before)))
    assert "old words" in old and NEW["title"] in new
    assert len(now["sql.packs"]) == len(before["sql.packs"])
    # 앵커의 제목은 옛 값이고, 읽는 자리는 모두 새 제목을 쓴다.
    _same(world, NEW["title"])


def test_one_value_leaves_the_other_and_an_empty_description_clears_it(world):
    assert _cli(world, A, "--title", "Harbor", "--apply")[0] == 0
    assert _registry(world) == ("Harbor", "old words", True, False)
    assert _cli(world, A, "--description", "", "--apply")[0] == 0
    assert _registry(world) == ("Harbor", "", True, False)
    assert _registry(world, B) == (B, "old words", True, True)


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


def test_the_update_itself_checks_the_owner_and_the_status(world):
    """명령의 확인과 따로, UPDATE도 소유자의 ready 팩만 바꾼다."""
    world.run("sql", "UPDATE packs SET status = 'partial' WHERE pack_id = :p", {"p": B})
    stranger = Principal(user_id="stranger", is_local=False, disabled=False)
    before = _whole(world)
    world.open()
    try:
        for principal, pack in ((stranger, A), (world.principal, B)):
            with write_lock(str(world.root), purpose="test"), pytest.raises(ownership.PackNotFoundError):
                ownership.set_pack_texts(world.ctx["sql"], principal, pack, {"title": "x"})
    finally:
        world.close()
    assert _whole(world) == before


def test_only_the_registry_is_opened(tmp_path, monkeypatch):
    """그래프, 문서와 벡터 저장소를 열지 않는다. 임베딩 모델도 읽지 않는다."""
    from opencrab.stores import factory

    w = World("single", tmp_path, monkeypatch).open()
    w.call("pack_create", title=A, pack_id=A, description="old words", **_content(A))
    w.close()

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a content store was opened")

    for name in ("make_graph_store", "make_doc_store", "make_vector_store"):
        monkeypatch.setattr(factory, name, refuse)
    for flag in ([], ["--apply"]):
        assert _cli(w, A, "--title", "Harbor", *flag)[0] == 0


def test_the_apply_waits_for_the_write_lock(tmp_path, monkeypatch):
    """잠금을 얻지 못하면 바꾸지 않는다. 계획은 잠금을 잡지 않는다."""
    from opencrab.pack import register

    w = World("single", tmp_path, monkeypatch).open()
    w.call("pack_create", title=A, pack_id=A, description="old words", **_content(A))
    w.close()

    def busy(*_args: Any, **_kwargs: Any) -> Any:
        raise TimeoutError

    monkeypatch.setattr(register, "write_lock", busy)
    assert _cli(w, A, "--title", "Harbor")[0] == 0
    code, out = _cli(w, A, "--title", "Harbor", "--apply")
    assert (code, out["error"]) == (1, "store_in_use")
    assert _registry(w)[0] == A
