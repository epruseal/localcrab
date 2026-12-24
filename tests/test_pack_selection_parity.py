"""목록 검색은 팩의 등록 행, manifest, 앵커로 점수와 순서를 정한다(#91, #997).

``content_pack_list(query=...)``의 제목과 설명은 등록 행, manifest, 앵커 노드의 순서로 채운다. 등록부, manifest 파일과 그래프는 모두 실제 저장소다. 자료는 합성이다.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

pytest.importorskip("fastapi")

from opencrab.auth import Principal, bootstrap_local_user, principal_scope  # noqa: E402
from opencrab.config import get_settings  # noqa: E402
from opencrab.ontology import pack_registry  # noqa: E402
from opencrab.pack.ownership import create_pack, list_packs_for  # noqa: E402


@pytest.fixture
def world(tmp_path, monkeypatch):
    from opencrab.stores import factory

    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENCRAB_BM25_DEBOUNCE", "0")
    get_settings.cache_clear()

    class _EF:
        def __call__(self, input):  # noqa: A002 (임베딩 함수의 인자 이름이다)
            return [[1.0] + [0.0] * 1023 for _ in input]

        def name(self):
            return "kure_v1"

    monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda settings: _EF())
    cfg = get_settings()
    sql = factory.make_sql_store(cfg)
    user_id, _secret = bootstrap_local_user(sql)
    w = SimpleNamespace(
        dir=tmp_path, sql=sql, graph=factory.make_graph_store(cfg), docs=factory.make_doc_store(cfg),
        vec=factory.make_vector_store(cfg),
        principal=Principal(user_id=user_id, is_local=True, disabled=False),
    )
    yield w
    for store in (w.vec, w.graph, w.docs):
        store.close()
    sql._engine.dispose()
    get_settings.cache_clear()


def _pack(world, pack_id: str, *, title=None, description=None, anchor: dict[str, Any] | None = None,
          manifest: dict[str, Any] | None = None) -> None:
    create_pack(world.sql, world.principal.user_id, pack_id, title=title, description=description)
    if anchor is not None:
        world.graph.upsert_node("Dataset", f"dataset:{pack_id}", {"pack_id": pack_id, **anchor},
                                space_id="resource")
    if manifest is not None:
        stage = world.dir / "packs" / pack_id / "stage"
        stage.mkdir(parents=True)
        (stage / "manifest.json").write_text(json.dumps({"pack_id": pack_id, **manifest}), encoding="utf-8")


def _listed(world, query: str, graph=None) -> list[tuple[str, float, list[str]]]:
    from opencrab.mcp import tools

    ctx = {"graph": graph or world.graph, "sql": world.sql}
    with principal_scope(world.principal), patch.object(tools, "_get_context", return_value=ctx):
        out = tools.content_pack_list(query=query)
    return [(p["pack_id"], p["score"], p["matched"]) for p in out["packs"]]


# --- 첫 자리 -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pack", "query"),
    [
        ({"title": "Harbor notes", "manifest": {"source": {"label": "tide-office"}}}, "tide office tables"),
        ({"title": "Harbor notes", "manifest": {"category": "shipping", "keywords": ["shipping"], "tags": ["cargo"]}},
         "shipping cargo"),
        ({"anchor": {"title": "Harbor pilot handbook"}}, "harbor pilot handbook"),
        ({"title": "p-one", "anchor": {"title": "unused", "description": "berth crane tide schedule"}},
         "berth crane tide schedule"),
        ({"manifest": {"title": "Lighthouse keeper log"}, "anchor": {"title": "unused"}}, "lighthouse keeper log"),
    ],
    ids=["source_label", "category", "anchor_title", "anchor_description", "manifest_title"],
)
def test_each_kind_of_text_finds_its_pack(world, pack, query):
    _pack(world, "p-one", **pack)
    _pack(world, "p-two", title="Unrelated garden", description="soil and seeds")
    assert [p[0] for p in _listed(world, query)] == ["p-one"]


@pytest.mark.parametrize("anchor", [None, {"title": "의료법 모음"}])
def test_the_words_of_an_id_that_is_the_title_still_find_the_pack(world, anchor):
    """등록부의 제목이 id면 id의 낱말 일부로도 찾는다(#1119). 앵커의 제목은 거기에 더해진다."""
    _pack(world, "medical-law-kr", title="medical-law-kr", anchor=anchor)
    _pack(world, "medical-law-jp", title="Other words")  # 대조군. 제목이 따로 있으면 id의 낱말은 1점이다(#1153).
    want = [("medical-law-kr", 10.0, ["law", "medical"]), ("medical-law-jp", 2.0, ["law", "medical"])]
    assert _listed(world, "medical law") == want
    found = [p for p, _score, _matched in _listed(world, "의료법 모음")]
    assert found == (["medical-law-kr"] if anchor else [])


def test_a_manifest_that_is_not_utf8_leaves_the_other_manifests(world):
    _pack(world, "p-one", manifest={"title": "x"})
    _pack(world, "p-two", manifest={"title": "Lighthouse keeper log"})
    (world.dir / "packs" / "p-one" / "stage" / "manifest.json").write_bytes(b'{"title": "\xff"}')
    assert [p for p, _score, _matched in _listed(world, "lighthouse keeper log")] == ["p-two"]


def test_category_counts_once_for_both_paths(world):
    """category는 tags와 같은 가점(4점)을 준다. 이미 tags에 있으면 두 번 세지 않는다."""
    _pack(world, "p-one", manifest={"category": "Shipping", "tags": ["shipping"], "keywords": ["shipping"]})
    _pack(world, "p-two", manifest={"category": "Shipping", "keywords": ["shipping"]})
    assert [(p, s) for p, s, _m in _listed(world, "shipping")] == [("p-one", 9.0), ("p-two", 9.0)]


@pytest.mark.parametrize("order", [("p-a", "p-b", "p-c"), ("p-c", "p-b", "p-a")])
def test_equal_scores_follow_pack_id(world, order):
    for pack_id in order:
        _pack(world, pack_id, title="Harbor pilot")
    assert [p[0] for p in _listed(world, "harbor pilot")] == ["p-a", "p-b", "p-c"]


def test_outer_blanks_do_not_change_the_score(world):
    """질의와 제목의 바깥 공백은 점수를 바꾸지 않는다."""
    _pack(world, "p-a", title="cedar ")
    _pack(world, "p-b", title="cedar")
    for query in ("cedar", " cedar "):
        assert [(p, s) for p, s, _m in _listed(world, query)] == [("p-a", 55.0), ("p-b", 55.0)]


def test_lone_surrogate_in_the_query(world):
    _pack(world, "p-a", title="cedar?")
    assert [(p, s) for p, s, _m in _listed(world, "cedar\ud800")] == [("p-a", 55.0)]


def test_full_order_is_the_same_for_several_candidates(world):
    _pack(world, "p-c", title="harbor pilot")
    _pack(world, "p-b", title="harbor")
    _pack(world, "p-d", anchor={"title": "pilot"})
    _pack(world, "p-a", manifest={"keywords": ["harbor"]})
    _pack(world, "p-e", manifest={"category": "harbor"})
    rows = list_packs_for(world.sql, world.principal)
    chosen = pack_registry.score_packs(
        "harbor pilot", pack_registry.load_candidates(rows, str(world.dir), world.graph))
    listed = _listed(world, "harbor pilot")
    assert [(p.pack_id, s, m) for p, s, m in chosen] == listed
    assert [p for p, _s, _m in listed] == ["p-c", "p-b", "p-d", "p-a", "p-e"]


# --- 채우는 순서와 앵커 읽기 -------------------------------------------------------------------


class _SpyGraph:
    """실제 그래프로 넘기면서 앵커를 읽은 팩을 기록한다. ``fail``이면 읽을 때 예외를 낸다."""

    def __init__(self, graph, fail: bool = False):
        self._graph, self._fail, self.reads = graph, fail, []

    def __getattr__(self, name):
        return getattr(self._graph, name)

    def pack_anchor_texts(self, pack_ids):
        self.reads.append(list(pack_ids))
        if self._fail:
            raise RuntimeError("anchor read failed")
        return self._graph.pack_anchor_texts(pack_ids)


def test_registry_row_then_manifest_then_anchor(world):
    anchor = {"title": "anchorword", "description": "anchordesc"}
    manifest = {"title": "manifestword", "description": "manifestdesc"}
    _pack(world, "p-row", title="rowword", description="rowdesc", manifest=manifest, anchor=anchor)
    _pack(world, "p-manifest", manifest=manifest, anchor=anchor)
    _pack(world, "p-anchor", anchor=anchor)
    _pack(world, "p-mixed", title="rowword", manifest={"title": "manifestword"}, anchor=anchor)
    rows = [{"pack_id": p, "title": t, "description": d} for p, t, d in [
        ("p-row", "rowword", "rowdesc"), ("p-manifest", None, None), ("p-anchor", "", ""), ("p-mixed", "rowword", None)]]
    spy = _SpyGraph(world.graph)
    infos = {p.pack_id: (p.title, p.description)
             for p in pack_registry.load_candidates(rows, str(world.dir), spy)}
    assert infos == {
        "p-row": ("rowword", "rowdesc"),
        "p-manifest": ("manifestword", "manifestdesc"),
        "p-anchor": ("anchorword", "anchordesc"),
        "p-mixed": ("rowword", "anchordesc"),
    }
    assert spy.reads == [["p-anchor", "p-mixed"]]


def _boom_graph(world, kind):
    if kind == "none":
        return None
    if kind == "unavailable":
        return SimpleNamespace(available=False)
    return _SpyGraph(world.graph, fail=True)


@pytest.mark.parametrize("kind", ["none", "unavailable", "raises"])
def test_unreadable_anchor_leaves_registry_and_manifest_only(world, kind, caplog):
    _pack(world, "p-one", anchor={"title": "Harbor pilot handbook"})
    _pack(world, "p-two", anchor={"title": "Harbor pilot handbook"})
    _pack(world, "p-row", title="Tide office tables")
    graph = _boom_graph(world, kind)
    rows = [{"pack_id": p, "title": t, "description": "d"} for p, t in
            [("p-one", None), ("p-two", None), ("p-row", "Tide office tables")]]
    infos = pack_registry.load_candidates(rows, str(world.dir), graph)
    assert [p.title for p in infos] == ["", "", "Tide office tables"]
    # 그래프가 없는 것은 오류가 아니다. 읽기 실패만 경고한다.
    assert ("pack anchor read failed" in caplog.text) is (kind == "raises")


def test_list_search_survives_an_anchor_read_failure(world):
    """앵커만 읽지 못하면 이미 얻은 노드 수는 그대로 보인다."""
    from opencrab.mcp import tools

    _pack(world, "p-one", anchor={"title": "Harbor pilot handbook"})
    _pack(world, "p-row", title="Harbor tables", anchor={"title": "unused"})
    ctx = {"graph": _SpyGraph(world.graph, fail=True), "sql": world.sql}
    with principal_scope(world.principal), patch.object(tools, "_get_context", return_value=ctx):
        out = tools.content_pack_list(query="harbor")
    assert out["node_count_known"] is True
    assert [(p["pack_id"], p["node_count"]) for p in out["packs"]] == [("p-row", 1)]


def test_a_title_on_another_node_is_neither_shown_nor_scored(world):
    """목록은 점수를 매기는 제목만 보인다(#1119). 다른 노드의 제목으로는 찾지 않는다."""
    from opencrab.mcp import tools

    _pack(world, "p-one")
    world.graph.upsert_node("Document", "n1", {"pack_id": "p-one", "source_package_title": "Harbor pilot handbook"},
                            space_id="resource")
    ctx = {"graph": world.graph, "sql": world.sql}
    with principal_scope(world.principal), patch.object(tools, "_get_context", return_value=ctx):
        shown = {p["pack_id"]: p["title"] for p in tools.content_pack_list()["packs"]}
    assert shown["p-one"] == "p-one"
    assert _listed(world, "harbor pilot handbook") == []


def test_anchor_of_another_pack_is_ignored_and_numbers_become_text(world):
    _pack(world, "p-foreign")
    world.graph.upsert_node("Dataset", "dataset:p-foreign", {"pack_id": "p-other", "title": "Harbor pilot handbook"},
                            space_id="resource")
    _pack(world, "p-number", anchor={"title": 42})
    rows = [{"pack_id": p, "title": None, "description": None} for p in ("p-foreign", "p-number")]
    infos = pack_registry.load_candidates(rows, str(world.dir), world.graph)
    assert [(p.title, p.description) for p in infos] == [("", ""), ("42", "")]
    assert [p[0] for p in _listed(world, "42")] == ["p-number"]


def test_anchor_without_a_registry_row_is_not_a_candidate(world):
    world.graph.upsert_node("Dataset", "dataset:p-graph-only",
                            {"pack_id": "p-graph-only", "title": "Harbor pilot handbook"}, space_id="resource")
    assert _listed(world, "harbor pilot handbook") == []


# --- 별칭 표가 없는 검색 -------------------------------------------------------------------------


def test_a_word_the_pack_does_not_hold_scores_nothing_until_the_manifest_lists_it(world):
    """코드에 고정한 별칭은 없다. 팩에 없는 낱말은 manifest의 keywords와 tags로 적는다."""
    _pack(world, "p-one", title="Harbor pilot handbook")
    _pack(world, "p-two", title="Garden", manifest={"keywords": ["도선사"], "tags": ["도선사"]})
    _pack(world, "p-word", title="도선사")
    assert not hasattr(pack_registry, "_ALIASES")
    assert [p[0] for p in _listed(world, "도선사")] == ["p-word", "p-two"]
