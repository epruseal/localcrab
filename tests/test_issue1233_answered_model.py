"""임베딩 서버가 다른 모델이나 다른 차원으로 답한 벡터를 쓰지 않는다(#1233).

실제 ``OpenAIEmbeddingFunction``과 httpx 클라이언트를 쓰고 전송 계층만 바꾼다.
"""

from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from opencrab.stores import openai_embedding, resilient_embedding
from opencrab.stores._embedding_utils import EmbeddingAnswerError, LocalModelUnavailableError
from opencrab.stores.llamacpp_embedding import LlamaCppEmbeddingFunction
from opencrab.stores.openai_embedding import OpenAIEmbeddingFunction
from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction
from opencrab.stores.sqlite_vec_store import SqliteVecStore

ASKED, OTHER = "kure-b", "kure-a"
UNIT = [1.0, 0.0]
WARNING = "다른 이름으로 답했다"
PATHS = ["/Users/someone/models/kure-v3.gguf", "C:\\Users\\someone\\kure-v3.gguf", "~/models/kure-v3.gguf", "../models/kure-v3.gguf"]


@pytest.fixture
def server(monkeypatch):
    """``answers``는 요청마다 답할 이름이고 마지막 것을 되풀이한다. ``listed``가 ``None``이면 목록이 없다."""
    made = SimpleNamespace(on_list=lambda: None, data=None, keys=[], answers=[ASKED], listed=[ASKED, OTHER], roots={}, vector=[3.0, 0.0], asked=[], now=1000.0, delay=0.0, down=False)

    def handle(self, request):
        path = request.url.path.rsplit("/", 1)[1]
        made.asked.append(path)
        made.keys.append(request.headers.get("authorization"))
        if path == "models":
            made.now += made.delay
            made.on_list()
            if made.data is not None:
                return httpx.Response(200, json={"data": made.data})
            if made.listed is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"data": [
                {"id": name, **({"root": made.roots[name]} if name in made.roots else {})} for name in made.listed]})
        if made.down:
            return httpx.Response(500)
        name = made.answers.pop(0) if len(made.answers) > 1 else made.answers[0]
        items = [{"index": i, "embedding": made.vector} for i, _ in enumerate(json.loads(request.content)["input"])]
        return httpx.Response(200, json={"data": items, **({} if name is None else {"model": name})})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setattr(openai_embedding, "time", SimpleNamespace(monotonic=lambda: made.now))
    return made


def _remote(model=ASKED, host="user:pass@secret-host:1234", **more):
    return OpenAIEmbeddingFunction(api_base=f"http://{host}/v1", model=model, dim=2, **more)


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
        with pytest.raises(EmbeddingAnswerError, match="answered with model KURE-A, not kure-b; .* set OPENAI_EMBED_MODEL"):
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


@pytest.mark.parametrize(("roots", "same"), [
    ({ASKED: "/m/a", OTHER: "/m/a"}, True), ({ASKED: "/m/a", OTHER: "/m/b"}, False),
    ({ASKED: "/m/a"}, False), ({ASKED: "", OTHER: ""}, False), ({ASKED: None, OTHER: None}, False)])
def test_two_names_of_one_root_are_one_model(server, caplog, roots, same):
    server.answers, server.roots = [OTHER], roots
    if same:
        assert _remote()(["a"]) == [UNIT]
    else:
        with pytest.raises(EmbeddingAnswerError):
            _remote()(["a"])
    assert _warnings(caplog) == []


@pytest.mark.parametrize(("data", "used"), [({}, False), ("", False), ([{"name": "x"}], False), ([], True)])
def test_only_a_real_list_replaces_the_list(server, data, used):
    server.answers = [OTHER]
    remote = _remote()
    with pytest.raises(EmbeddingAnswerError):
        remote(["a"])
    server.data = data
    server.now += 600
    if used:
        assert remote(["a"]) == [UNIT]
    else:
        with pytest.raises(EmbeddingAnswerError):
            remote(["a"])


def test_calls_at_the_same_time_read_one_list(server):
    """첫 목록을 읽는 동안 다른 호출의 답이 모두 온다. 잠금이 없으면 저마다 읽고, 늦은 목록이 새 목록을 덮는다."""
    server.answers = [OTHER]
    remote, threads = _remote(), 4
    more = threading.Event()

    def wait():
        if server.asked.count("models") > 1:
            more.set()
        else:
            more.wait(timeout=0.5)

    server.on_list = wait
    with ThreadPoolExecutor(threads) as pool:
        done = [pool.submit(remote, ["a"]) for _ in range(threads)]
        assert all(isinstance(each.exception(timeout=30), EmbeddingAnswerError) for each in done)
    assert server.asked.count("models") == 1 and not more.is_set()


def test_the_list_is_asked_with_the_key(server):
    server.answers = [OTHER]
    with pytest.raises(EmbeddingAnswerError):
        _remote(host="secret-host", api_key="k")(["a"])
    assert server.keys == ["Bearer k", "Bearer k"]


@pytest.mark.parametrize("listed", ["only_the_answer", "no_list"])
@pytest.mark.parametrize(("asked", "answered"), [
    ("text-embedding-kure-v1", "kure-v3"), ("KURE-v3", "text-embedding-kure-v1"), ("kure", "nlpai-lab/KURE-v3"), ("kure-v1", "KURE-3"),
    ("kure-v1", "kure-lab/KURE-3"), ("kure-v1", "kure-v2-v3"), ("kure-v1-v2", "kure-v3"), ("kure-v1", "kure-v3:v1"), ("KURE-v3", "kure-lab/bge")])
def test_another_version_of_kure_is_refused_without_the_list(server, listed, asked, answered):
    server.answers, server.listed = [answered], [answered] if listed == "only_the_answer" else None
    with pytest.raises(EmbeddingAnswerError, match=f"answered with model {answered}, not {asked}"):
        _remote(asked)(["a"])
    assert server.asked == ["embeddings"]


@pytest.mark.parametrize("path", [
    "models/KURE-3/model.gguf", "/models/kure/v3/model.gguf", "/models/kure/v3", "/models/KURE-v3/kure-q8_0.gguf", "/models/KURE-v1/KURE-v3.gguf"])
def test_the_folder_of_the_answered_file_tells_the_version(server, path):
    """파일의 경로로 답하는 서버의 판은 폴더에서 읽는다. 경로는 오류에 적지 않는다."""
    server.answers = [path]
    with pytest.raises(EmbeddingAnswerError, match=f"answered with model {path.rpartition('/')[2]}, not kure-v1"):
        _remote("kure-v1")(["a"])
    assert server.asked == ["embeddings"]


@pytest.mark.parametrize(("asked", "answered"), [
    ("KURE-v3", "/models/KURE-v3/kure-q8_0.gguf"), ("kure-v1", "/models/kure/v1"), ("kure-v1", "kure-v1-rev2"), ("kure-v1", "/models/kure/model.gguf"),
    ("text-embedding-kure-v1", "nlpai-lab/KURE-v1"), ("text-embedding-kure-v1", "bge-m3"), ("bge-m3", "kure-v3")])
def test_the_version_alone_refuses_no_other_name(server, caplog, asked, answered):
    server.answers, server.listed = [answered], [answered]
    assert _remote(asked)(["a"]) == [UNIT] and len(_warnings(caplog)) == 1


def test_one_list_serves_all_the_names(server, caplog):
    server.answers, server.listed = ["x", "y", OTHER], [ASKED, OTHER]
    remote = _remote(batch=1)
    assert remote(["a", "b"]) == [UNIT, UNIT]
    with pytest.raises(EmbeddingAnswerError):
        remote(["c"])
    assert server.asked.count("models") == 1 and len(_warnings(caplog)) == 2


def test_the_list_is_read_again_after_a_while(server, caplog):
    server.answers, server.listed = [OTHER], [OTHER]
    remote = _remote()
    assert remote(["a"]) == [UNIT]
    server.now += 600
    assert remote(["a"]) == [UNIT]
    server.listed = [OTHER, ASKED]
    server.now += 600 - 1
    assert remote(["a"]) == [UNIT]
    server.now += 1
    with pytest.raises(EmbeddingAnswerError):
        remote(["a"])
    # 목록을 읽지 못하면 앞서 읽은 목록을 쓴다.
    server.listed = None
    server.now += 600
    with pytest.raises(EmbeddingAnswerError):
        remote(["a"])
    assert server.asked.count("models") == 4 and len(_warnings(caplog)) == 1
    # 읽지 못한 때부터도 10분 동안 다시 읽지 않는다. 목록에서 빠진 이름은 다시 쓴다.
    server.listed = [OTHER]
    server.now += 600 - 1
    with pytest.raises(EmbeddingAnswerError):
        remote(["a"])
    server.now += 1
    assert remote(["a"]) == [UNIT]
    assert server.asked.count("models") == 5 and len(_warnings(caplog)) == 1


def test_the_time_of_the_list_counts_for_the_attempt_budget(server):
    """목록을 읽느라 예산이 다하면 실패한 적이 있는 다음 서버는 이번에 빠지고, 다음 호출의 첫 후보가 된다."""
    server.answers, server.delay = [OTHER], 5.0
    calls: list[str] = []

    def second(texts):
        calls.append("second")
        if len(calls) == 1:
            raise RuntimeError("잠깐 실패")
        return [[0.0, 1.0] for _ in texts]

    chain = ResilientEmbeddingFunction([_remote(), second], lambda texts: [UNIT for _ in texts], attempt_budget=5.0, clock=lambda: server.now)
    assert chain(["a"]) == [UNIT] and calls == ["second"]
    server.now = 1005.0 + 600
    assert chain(["a"]) == [UNIT] and calls == ["second"]
    assert chain(["a"]) == [[0.0, 1.0]] and server.asked.count("models") == 2


@pytest.mark.parametrize(("error", "raised"), [
    (LocalModelUnavailableError("로컬 모델이 없다"), EmbeddingAnswerError), (OSError("다른 까닭"), OSError)])
def test_the_refusal_comes_up_only_when_the_local_model_is_not_available(server, caplog, error, raised):
    def local(texts):
        raise error

    server.answers = [OTHER]
    chain = ResilientEmbeddingFunction(_remote(), local, clock=lambda: server.now)
    # 둘째 호출은 서버를 건너뛰는 동안이다. 까닭은 그대로다.
    for _ in range(2):
        with pytest.raises(raised) as caught:
            chain(["a"])
    assert server.asked.count("embeddings") == 1
    if raised is EmbeddingAnswerError:
        assert "answered with model kure-a" in str(caught.value) and caught.value.__cause__ is error
        assert "LocalModelUnavailableError" in caplog.text and "로컬 모델이 없다" not in caplog.text
    # 서버의 마지막 실패가 다른 것이면 로컬의 오류가 그대로 올라온다.
    server.now += 100
    server.down = True
    with pytest.raises(type(error)):
        chain(["a"])


def test_each_batch_and_window_is_checked(server, monkeypatch):
    server.answers = [ASKED, OTHER]
    with pytest.raises(EmbeddingAnswerError):
        _remote(batch=1)(["a", "b"])

    monkeypatch.setattr(resilient_embedding, "EMBED_WINDOW_CHARS", 2000)
    server.answers = [ASKED, OTHER]
    chain = ResilientEmbeddingFunction(_remote(batch=1), lambda texts: [[0.0, 1.0] for _ in texts])
    assert chain(["가" * 4000]) == [[0.0, 1.0]]


@pytest.mark.parametrize("vector", [None, []])
def test_an_answer_without_vectors_still_tells_another_model(server, vector):
    """벡터가 하나도 없어도 다른 모델의 답이면 거부한다(#1476)."""
    server.answers, server.vector = [OTHER], vector
    with pytest.raises(EmbeddingAnswerError, match="answered with model kure-a, not kure-b"):
        _remote()(["a"])
    server.answers = [ASKED]
    assert _remote()(["a", "b"]) == [[0.0, 0.0]] * 2


def test_another_dimension_is_refused_with_both_numbers(server):
    server.vector = [1.0, 0.0, 0.0]
    with pytest.raises(EmbeddingAnswerError, match="returned 3 dimensions, but EMBED_DIM is 2"):
        _remote()(["a"])
    assert server.asked == ["embeddings"]


@pytest.mark.parametrize(("text", "sizes", "wrong"), [("a", [3], 3), ("abcd", [0, 2], 0), ("abcd", [2, 3], 3)])
def test_the_local_model_has_the_same_check_in_each_window(server, monkeypatch, caplog, text, sizes, wrong):
    local = LlamaCppEmbeddingFunction(gguf_path="", dim=2, n_ctx=2, idle_unload_seconds=0)
    model = SimpleNamespace(
        tokenize=lambda raw: raw, create_embedding=lambda _text: {"data": [{"embedding": [1.0] * sizes.pop(0)}]})
    monkeypatch.setattr(local, "_acquire", lambda *_a: model)
    monkeypatch.setattr(local, "_return_lease", lambda: None)
    server.down = True
    with pytest.raises(EmbeddingAnswerError, match=f"local GGUF model returned {wrong} dimensions, but EMBED_DIM is 2"):
        ResilientEmbeddingFunction(_remote(), local)([text])
    assert f"returned {wrong} dimensions" in caplog.text


def test_another_call_that_succeeds_does_not_take_the_reason_away(server):
    """거부된 호출이 로컬 모델을 기다리는 동안 다른 호출이 성공한다."""
    def local(texts):
        server.answers = [ASKED]
        server.now += 100
        assert chain(["b"]) == [UNIT]
        raise LocalModelUnavailableError("로컬 모델이 없다")

    server.answers = [OTHER]
    chain = ResilientEmbeddingFunction(_remote(), local, clock=lambda: server.now)
    with pytest.raises(EmbeddingAnswerError, match="answered with model kure-a"):
        chain(["a"])


def test_an_address_in_the_name_is_not_written(server, caplog):
    server.answers = ["http://model-host/m"]
    assert _remote()(["a"]) == [UNIT]
    [warning] = _warnings(caplog)
    assert "model-host" not in warning and "redacted" in warning


@pytest.mark.parametrize(("name", "shown"), [
    ("Org/모델-v1.5_x:q8+b@q8", "Org/모델-v1.5_x:q8+b@q8"), ("a\nb %s", "a?b??s"), ("a" * 90, "a" * 80),
    ("nlpai-lab/KURE-v3", "nlpai-lab/KURE-v3"), ("text-embedding-kure-v1@q8_0", "text-embedding-kure-v1@q8_0"), ("kure:latest", "kure:latest"),
    ("host:1234/kure-v3", "kure-v3"), ("user:pass@host/kure-v3", "kure-v3"), ("/" + "d" * 90 + "/kure-v3", "kure-v3"),
    ("http://host", "<name redacted>"), ("/Users/someone/", "<name redacted>"), *((path, "kure-v3.gguf") for path in PATHS)])
def test_the_letters_of_a_written_name(name, shown):
    assert openai_embedding._shown(name) == shown


@pytest.mark.parametrize("path", PATHS)
def test_the_folder_of_a_model_file_is_not_written(server, caplog, path):
    """llama.cpp는 모델 파일의 경로를 이름으로 답할 수 있다. 경고, 오류, 실패의 기록을 차례로 본다."""
    def local(_texts):
        raise LocalModelUnavailableError("로컬 모델이 없다")

    server.answers, server.listed = [path], []
    assert _remote("KURE-v3")(["a"]) == [UNIT]
    assert "kure-v3.gguf" in _warnings(caplog)[0]
    server.listed = ["KURE-v3", path]
    with pytest.raises(EmbeddingAnswerError, match="answered with model kure-v3.gguf, not") as error:
        ResilientEmbeddingFunction(_remote("KURE-v3"), local)(["a"])
    assert "EmbeddingAnswerError: the embedding server answered with model kure-v3.gguf" in caplog.text
    assert not any(folder in caplog.text + str(error.value) for folder in ("someone", "models/", ":\\"))
