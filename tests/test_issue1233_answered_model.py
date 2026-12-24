"""임베딩 서버가 다른 모델이나 다른 차원으로 답한 벡터를 쓰지 않는다(#1233).

실제 ``OpenAIEmbeddingFunction``과 httpx 클라이언트를 쓰고 전송 계층만 바꾼다.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from opencrab.stores import openai_embedding, resilient_embedding
from opencrab.stores._embedding_utils import EmbeddingAnswerError
from opencrab.stores.llamacpp_embedding import LlamaCppEmbeddingFunction
from opencrab.stores.openai_embedding import OpenAIEmbeddingFunction
from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction
from opencrab.stores.sqlite_vec_store import SqliteVecStore

ASKED, OTHER = "kure-b", "kure-a"
UNIT = [1.0, 0.0]
WARNING = "다른 이름으로 답했다"


@pytest.fixture
def server(monkeypatch):
    """``answers``는 요청마다 답할 이름이고 마지막 것을 되풀이한다. ``listed``가 ``None``이면 목록이 없다."""
    made = SimpleNamespace(answers=[ASKED], listed=[ASKED, OTHER], vector=[3.0, 0.0], asked=[], now=1000.0)

    def handle(self, request):
        path = request.url.path.rsplit("/", 1)[1]
        made.asked.append(path)
        if path == "models":
            if made.listed is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"data": [{"id": name} for name in made.listed]})
        name = made.answers.pop(0) if len(made.answers) > 1 else made.answers[0]
        items = [{"index": i, "embedding": made.vector} for i, _ in enumerate(json.loads(request.content)["input"])]
        return httpx.Response(200, json={"data": items, **({} if name is None else {"model": name})})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setattr(openai_embedding, "time", SimpleNamespace(monotonic=lambda: made.now))
    return made


def _remote(**more):
    return OpenAIEmbeddingFunction(api_base="http://user:pass@secret-host:1234/v1", model=ASKED, dim=2, **more)


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if WARNING in r.getMessage()]


@pytest.mark.parametrize("name", [ASKED, ASKED.upper(), None, "", 7])
def test_the_same_name_or_no_name_costs_nothing(server, caplog, name):
    server.answers = [name]
    assert _remote(batch=1)(["a", "b"]) == [UNIT, UNIT]
    assert server.asked == ["embeddings", "embeddings"] and _warnings(caplog) == []


def test_a_vector_of_another_listed_model_is_neither_stored_nor_asked(server, tmp_path):
    server.answers = [OTHER.upper()]
    store = SqliteVecStore(str(tmp_path / "v.db"), embedding_function=_remote(), dim=2)
    try:
        with pytest.raises(EmbeddingAnswerError, match="answered with model KURE-A, not kure-b"):
            store.upsert_texts(texts=["a"], ids=["a"], metadatas=[{"pack_id": "p"}])
        with pytest.raises(EmbeddingAnswerError):
            store.query("a", 1, {"pack_id": "p"})
        assert store.count() == 0
    finally:
        store.close()


def test_the_other_model_moves_the_call_to_the_fallback_and_the_log_tells_why(server, caplog):
    server.answers = [OTHER]
    chain = ResilientEmbeddingFunction(_remote(), lambda texts: [[0.0, 1.0] for _ in texts])
    with caplog.at_level(logging.INFO):
        assert chain(["a"]) == [[0.0, 1.0]]
    [failed] = [r.getMessage() for r in caplog.records if "primary 실패" in r.getMessage()]
    assert "answered with model kure-a, not kure-b" in failed
    assert "secret-host" not in caplog.text and "user:pass" not in caplog.text


@pytest.mark.parametrize("listed", [[ASKED], [OTHER], [], None], ids=["alias", "one_model", "empty", "no_list"])
def test_a_name_that_can_be_an_alias_is_used_with_one_warning(server, caplog, listed):
    server.answers, server.listed = [OTHER], listed
    remote = _remote(batch=1)
    assert remote(["a", "b"]) == [UNIT, UNIT] and remote(["c"]) == [UNIT]
    [warning] = _warnings(caplog)
    assert ASKED in warning and OTHER in warning
    assert server.asked.count("models") == 1


def test_the_list_is_read_again_after_a_while(server, caplog):
    server.answers, server.listed = [OTHER], [OTHER]
    remote = _remote()
    assert remote(["a"]) == [UNIT]
    server.now += openai_embedding._MODELS_AGE
    assert remote(["a"]) == [UNIT]
    server.listed = [OTHER, ASKED]
    server.now += openai_embedding._MODELS_AGE - 1
    assert remote(["a"]) == [UNIT]
    server.now += 1
    with pytest.raises(EmbeddingAnswerError):
        remote(["a"])
    # 목록을 읽지 못하면 앞의 판정을 지킨다.
    server.listed = None
    server.now += openai_embedding._MODELS_AGE
    with pytest.raises(EmbeddingAnswerError):
        remote(["a"])
    assert server.asked.count("models") == 4 and len(_warnings(caplog)) == 1


def test_each_batch_and_window_is_checked(server, monkeypatch):
    server.answers = [ASKED, OTHER]
    with pytest.raises(EmbeddingAnswerError):
        _remote(batch=1)(["a", "b"])

    monkeypatch.setattr(resilient_embedding, "EMBED_WINDOW_CHARS", 2000)
    server.answers = [ASKED, OTHER]
    chain = ResilientEmbeddingFunction(_remote(batch=1), lambda texts: [[0.0, 1.0] for _ in texts])
    assert chain(["가" * 4000]) == [[0.0, 1.0]]


def test_another_dimension_is_refused_with_both_numbers(server):
    server.vector = [1.0, 0.0, 0.0]
    with pytest.raises(EmbeddingAnswerError, match="returned 3 dimensions, but EMBED_DIM is 2"):
        _remote()(["a"])
    assert server.asked == ["embeddings"]


def test_the_local_model_has_the_same_check(tmp_path, monkeypatch):
    path = tmp_path / "m.gguf"
    path.write_bytes(b"x")
    local = LlamaCppEmbeddingFunction(gguf_path=str(path), dim=2, idle_unload_seconds=0)
    model = SimpleNamespace(
        tokenize=lambda text: [1], create_embedding=lambda text: {"data": [{"embedding": [1.0, 0.0, 0.0]}]})
    monkeypatch.setattr(local, "_acquire", lambda *_a: model)
    monkeypatch.setattr(local, "_return_lease", lambda: None)
    with pytest.raises(EmbeddingAnswerError, match="returned 3 dimensions, but EMBED_DIM is 2"):
        local(["a"])


@pytest.mark.parametrize("name", ["http://model-host/m", "user@host"])
def test_an_address_in_the_name_is_not_written(server, caplog, name):
    server.answers = [name]
    assert _remote()(["a"]) == [UNIT]
    [warning] = _warnings(caplog)
    assert name not in warning and "redacted" in warning
    assert openai_embedding._shown("a\nb" + "c" * 200) == "a?b" + "c" * 77
