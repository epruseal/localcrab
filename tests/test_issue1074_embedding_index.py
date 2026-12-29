"""#1074: 원격 임베딩 응답의 벡터를 항목의 ``index``로 그 글에 붙인다.

실제 ``OpenAIEmbeddingFunction``과 httpx 클라이언트를 쓰고 전송 계층만 바꾼다. 가짜 서버는 글마다 다른 벡터를
주므로 짝이 어긋나면 값으로 드러난다.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from opencrab.stores import resilient_embedding
from opencrab.stores.openai_embedding import OpenAIEmbeddingFunction
from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction
from opencrab.stores.sqlite_vec_store import SqliteVecStore

DIM = 8
TEXTS = [f"t{i}" for i in range(DIM)]
Items = list[dict[str, Any]]


def _vector(text: str) -> list[float]:
    """글의 숫자 자리만 1인 단위 벡터."""
    place = int(text.strip("t")[0])
    return [1.0 if i == place else 0.0 for i in range(DIM)]


def _serve(
    monkeypatch: pytest.MonkeyPatch, change: Callable[[Items], Items], *, only_host: str | None = None
) -> list[str]:
    """가짜 서버를 두고 요청을 받은 호스트의 목록을 돌려준다."""
    hosts: list[str] = []

    def handle(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        texts = json.loads(request.content)["input"]
        items: Items = [{"index": i, "embedding": _vector(text)} for i, text in enumerate(texts)]
        if only_host is None or request.url.host == only_host:
            items = change(items)
        return httpx.Response(200, json={"data": items})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return hosts


def _remote(host: str = "embed-a", batch: int = 32) -> OpenAIEmbeddingFunction:
    return OpenAIEmbeddingFunction(api_base=f"http://{host}/v1", model="m", dim=DIM, batch=batch)


def _without_index(items: Items) -> Items:
    return [{"embedding": item["embedding"]} for item in items]


def _set_index(place: int, value: Any) -> Callable[[Items], Items]:
    def change(items: Items) -> Items:
        items[place]["index"] = value
        return items

    return change


REFUSED = {
    "duplicate": _set_index(1, 0),
    "out_of_range": _set_index(1, DIM),
    "negative": _set_index(1, -1),
    "text": _set_index(1, "1"),
    "float": _set_index(1, 1.0),
    "bool": _set_index(1, True),
    "only_some": lambda items: [items[0], *_without_index(items[1:])],
    "one_missing": lambda items: items[:-1],
    "one_extra": lambda items: [*items, {**items[0], "index": len(items)}],
    "one_missing_without_index": lambda items: _without_index(items[:-1]),
    "one_extra_without_index": lambda items: _without_index([*items, items[0]]),
}


@pytest.mark.parametrize("batch", [32, 3], ids=["one_request", "several_requests"])
@pytest.mark.parametrize("change", [lambda items: items, lambda items: items[::-1], _without_index,
                                    lambda items: [{**item, "index": None} for item in items],
                                    lambda items: [{**items[0], "index": None}, *_without_index(items[1:])]],
                         ids=["in_order", "reversed", "no_index", "null_index", "null_or_no_index"])
def test_each_text_gets_its_own_vector(monkeypatch, change, batch):
    _serve(monkeypatch, change)
    assert _remote(batch=batch)(TEXTS) == [_vector(text) for text in TEXTS]


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_a_response_that_does_not_fit_the_texts_is_refused(monkeypatch, name):
    _serve(monkeypatch, REFUSED[name])
    with pytest.raises(RuntimeError, match="Embedding server returned"):
        _remote()(TEXTS)


@pytest.mark.parametrize("name", ["duplicate", "one_missing", "one_extra_without_index", "only_some"])
def test_a_missing_vector_does_not_hide_a_wrong_pairing(monkeypatch, name):
    """벡터 하나가 ``null``이어도 개수나 인덱스가 어긋나면 답 전체를 거부한다(#1476)."""
    def change(items: Items) -> Items:
        items[1]["embedding"] = None
        return REFUSED[name](items)

    _serve(monkeypatch, change)
    with pytest.raises(RuntimeError, match="Embedding server returned"):
        _remote()(TEXTS)


def test_counts_that_cancel_out_across_requests_are_refused(monkeypatch):
    """첫 요청이 하나 많고 다음 요청이 하나 적으면 합은 글 수와 같다."""
    calls = []

    def change(items: Items) -> Items:
        calls.append(len(items))
        plain = _without_index(items)
        return [*plain, plain[0]] if len(calls) == 1 else plain[:-1]

    _serve(monkeypatch, change)
    with pytest.raises(RuntimeError, match="5 vectors for 4 texts"):
        _remote(batch=4)(TEXTS)
    assert calls == [4]


def test_a_reordered_response_stores_each_vector_with_its_text(monkeypatch, tmp_path):
    _serve(monkeypatch, lambda items: items[::-1])
    store = SqliteVecStore(str(tmp_path / "v.db"), embedding_function=_remote(), dim=DIM)
    try:
        store.upsert_texts(texts=TEXTS, ids=TEXTS, metadatas=[{"pack_id": "p"} for _ in TEXTS])
        for text in TEXTS:
            assert store.query(text, n_results=1)[0]["id"] == text
    finally:
        store.close()


def test_a_refused_response_stores_nothing(monkeypatch, tmp_path):
    _serve(monkeypatch, REFUSED["duplicate"])
    store = SqliteVecStore(str(tmp_path / "v.db"), embedding_function=_remote(), dim=DIM)
    try:
        with pytest.raises(RuntimeError, match="Embedding server returned"):
            store.upsert_texts(texts=TEXTS, ids=TEXTS, metadatas=[{"pack_id": "p"} for _ in TEXTS])
        assert store.count() == 0
    finally:
        store.close()


def _no_fallback(_texts: list[str]) -> list[list[float]]:
    raise AssertionError("the local fallback was called")


def test_the_chain_reorders_and_moves_past_a_refused_endpoint(monkeypatch):
    chain = ResilientEmbeddingFunction(primary=[_remote("embed-a"), _remote("embed-b")], fallback=_no_fallback)
    _serve(monkeypatch, lambda items: items[::-1])
    assert chain(TEXTS) == [_vector(text) for text in TEXTS]
    hosts = _serve(monkeypatch, lambda items: REFUSED["duplicate"](items[::-1]), only_host="embed-a")
    assert chain(TEXTS) == [_vector(text) for text in TEXTS]
    assert hosts == ["embed-a", "embed-b"]


def test_a_refused_only_endpoint_is_skipped_like_any_failure(monkeypatch):
    """거부는 다른 실패와 같이 센다. 장치 안의 모델이 이 호출과 건너뛰는 동안의 한 건짜리 호출을 맡는다."""
    hosts = _serve(monkeypatch, REFUSED["duplicate"])
    local: list[list[str]] = []

    def fallback(texts: list[str]) -> list[list[float]]:
        local.append(texts)
        return [_vector(text) for text in texts]

    clock = [100.0]
    chain = ResilientEmbeddingFunction(primary=_remote(), fallback=fallback, health_ttl=15.0, clock=lambda: clock[0])
    assert chain(TEXTS) == [_vector(text) for text in TEXTS]
    assert chain(["t1"]) == [_vector("t1")]
    assert (hosts, local) == (["embed-a"], [TEXTS, ["t1"]])
    clock[0] += 16.0
    _serve(monkeypatch, lambda items: items)
    assert chain(["t2"]) == [_vector("t2")]
    assert local == [TEXTS, ["t1"]]


def test_the_windows_of_a_long_text_stay_with_that_text(monkeypatch):
    """긴 글의 창은 이웃 글과 한 요청에 실린다. 창과 글이 섞이면 평균 벡터가 달라진다."""
    monkeypatch.setattr(resilient_embedding, "EMBED_WINDOW_CHARS", 2)
    monkeypatch.setattr(resilient_embedding, "_WINDOW_MIN_TAIL", 1)
    _serve(monkeypatch, lambda items: items[::-1])
    chain = ResilientEmbeddingFunction(primary=_remote(), fallback=_no_fallback)
    vectors = chain(["t0", "t1t2", "t3"])
    assert [vectors[0], vectors[2]] == [_vector("t0"), _vector("t3")]
    assert [i for i, value in enumerate(vectors[1]) if value > 0] == [1, 2]
