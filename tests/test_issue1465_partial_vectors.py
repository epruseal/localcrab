"""묶음의 일부만 쓸 수 없는 벡터일 때 나머지 글을 받은 벡터로 저장한다(#1465, #1476).

세 저장 방식의 실제 저장소를 쓰고 임베딩의 답만 지어낸다. 저장된 벡터는 글마다 대조한다.
"""

from __future__ import annotations

import logging

import httpx
import pytest

from opencrab.auth import principal_scope
from opencrab.observability.error_origin import receipt_text
from opencrab.pack import load as pack_load
from opencrab.pack import repair
from opencrab.pack.ownership import create_pack
from opencrab.stores import _prepared_embeddings as embeddings
from opencrab.stores._embedding_utils import l2_normalize
from opencrab.stores._vector_base import InvalidEmbeddingError, embed_and_validate
from opencrab.stores.openai_embedding import OpenAIEmbeddingFunction
from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction
from tests._version_env import PACK
from tests.test_issue1166_item_shapes import dep  # noqa: F401
from tests.test_issue1439_partial_answers import _no_model
from tests.test_prepared_load import SECOND, _chunk, _Loads, _node

EACH_LOADER = pytest.mark.parametrize("incremental", [True, False])


def _vector(text, dim):
    """글마다 다른 벡터. 마지막 글자와 길이로 정한다."""
    return [float(ord(text[-1])), float(len(text))] + [0.0] * (dim - 2)


def _answers(app, bad, *, stops_after=None):
    """``bad``에 든 글에 영벡터를 주는 서버. 받은 묶음의 목록을 돌려준다. ``stops_after``번 답한 뒤에는 멈춘다."""
    calls = []

    def answer(texts):
        calls.append(list(texts))
        app.embedder.calls.append((list(texts), app.embedder.locked()))
        if stops_after is not None and len(calls) > stops_after:
            raise ConnectionError("the server stopped")
        return [[0.0] * app.vec._dim if text in bad else _vector(text, app.vec._dim) for text in texts]

    app.vec._ef = answer
    return calls


def _rows(texts):
    return [_chunk(i, text) for i, text in enumerate(texts)]


def _check(loads, wanted):
    """원문과 벡터가 ``wanted``의 글뿐이고, 벡터가 저마다 제 글의 것이다."""
    rows = loads.rows()
    assert {key: row[0] for key, row in rows["chunks"].items()} == wanted
    assert {key: row[:2] for key, row in rows["vectors"].items()} == {
        key: (text, _vector(text, loads.dep.vec._dim)) for key, text in wanted.items()}


def _counts(incremental, ok, failed):
    return (ok, 0, 0, 0, failed) if incremental else (ok, failed)


@EACH_LOADER
@pytest.mark.parametrize("stops_after", [None, 1])
@pytest.mark.parametrize("bad", ["", "가", "나", "라", "나라", "다", "가나다라"])
def test_only_the_bad_text_of_a_batch_fails(dep, incremental, stops_after, bad):  # noqa: F811
    """한 번만 묻는다. 그래서 답을 준 뒤 서버가 멈춰도 같다. 다음 증분 적재는 실패한 글만 묻는다. ``다``는 두 행이다."""
    loads, texts = _Loads(dep), list("가다나다라")
    calls = _answers(dep, bad, stops_after=stops_after)
    good = {f"c{i}": text for i, text in enumerate(texts) if text not in bad}
    counts = loads([], _rows(texts), prepared=False, incremental=incremental)[1]
    assert counts[:5] == _counts(incremental, len(good), len(texts) - len(good))
    assert calls == [texts]
    _check(loads, good)

    calls = _answers(dep, "")
    assert loads([], _rows(texts), prepared=False)[1][:5] == (len(texts) - len(good), 0, 0, len(good), 0)
    assert calls == ([[text for text in texts if text in bad]] if bad else [])
    _check(loads, {f"c{i}": text for i, text in enumerate(texts)})


@pytest.mark.parametrize("prepared", [True, False])
def test_a_changed_text_with_a_bad_vector_keeps_the_stored_row(dep, prepared):  # noqa: F811
    """옛 원문과 옛 벡터가 함께 남는다. 그래서 다음 적재가 그 글만 다시 바뀐 것으로 세고 넣는다."""
    loads = _Loads(dep)
    _answers(dep, "")
    loads([], _rows("가나다"), prepared=prepared)
    for counts in ((0, 2, 0, 0, 1), (0, 0, 0, 2, 1)):
        _answers(dep, "마")
        assert loads([], _rows("라마바"), prepared=prepared)[1][:5] == counts
        _check(loads, {"c0": "라", "c1": "나", "c2": "바"})
    calls = _answers(dep, "")
    assert loads([], _rows("라마바"), prepared=prepared)[1][:5] == (0, 1, 0, 2, 0)
    assert calls == [["마"]]
    _check(loads, {"c0": "라", "c1": "마", "c2": "바"})


@EACH_LOADER
def test_rows_of_another_pack_and_bad_vectors_leave_the_batch_in_order(dep, incremental):  # noqa: F811
    """소유 검사와 벡터 검사가 같은 묶음에서 서로 다른 행을 뺀다."""
    loads = _Loads(dep)
    second = create_pack(dep.sql, dep.user_id, SECOND)
    _answers(dep, "라")
    loads([_node("c1")], [], prepared=False, pack=second)
    before = loads.rows(second)
    counts = loads([], _rows("가나다라마"), prepared=False, incremental=incremental)[1]
    assert counts[:5] == _counts(incremental, 3, 2)
    _check(loads, {"c0": "가", "c2": "다", "c4": "마"})
    assert loads.rows(second) == before


@EACH_LOADER
def test_a_refused_source_next_to_a_bad_vector_keeps_the_pairs(dep, incremental, monkeypatch):  # noqa: F811
    """나쁜 글을 뺀 묶음의 쓰기가 실패해 한 건씩 다시 쓸 때도 벡터가 제 글의 것이다."""
    loads, write = _Loads(dep), dep.docs.upsert_source

    def reject(key, text, meta):
        if key == "c3":
            raise ValueError("원문 거부")
        return write(key, text, meta)

    monkeypatch.setattr(dep.docs, "upsert_source", reject)
    calls = _answers(dep, "나")
    counts = loads([], _rows("가나다라마"), prepared=False, incremental=incremental)[1]
    assert counts[:5] == _counts(incremental, 3, 2)
    assert calls == [list("가나다라마")]
    _check(loads, {"c0": "가", "c2": "다", "c4": "마"})


# ───────────────────── 잠금 앞에서 준비한 적재 ─────────────────────


@EACH_LOADER
@pytest.mark.parametrize("stops_after", [None, 1])
@pytest.mark.parametrize("size", [1, 20])
def test_a_prepared_load_asks_nothing_under_the_lock(dep, incremental, stops_after, size, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger=embeddings.__name__)
    loads, texts = _Loads(dep), [f"온실 {chr(0xAC00 + i)}" for i in range(size)]
    bad = texts[7 % size]
    calls = _answers(dep, {bad}, stops_after=stops_after)
    counts = loads([], _rows(texts), prepared=True, incremental=incremental)[1]
    assert counts[:5] == _counts(incremental, size - 1, 1)
    assert calls == [texts] and loads.held == []
    assert f"texts={size} failed=1" in caplog.text and "under_lock=0 reasons=-" in caplog.text
    _check(loads, {f"c{i}": text for i, text in enumerate(texts) if text != bad})


@EACH_LOADER
def test_a_prepared_node_with_a_bad_vector_is_not_asked_again(dep, incremental, caplog):  # noqa: F811
    """노드는 한 건씩 쓴다. 배치마다 임베딩하는 자리가 달라도 결과와 요청이 같다."""
    caplog.set_level(logging.INFO, logger=embeddings.__name__)
    loads, asked = _Loads(dep), []

    def answer(texts):
        asked.extend((text, dep.embedder.locked()) for text in texts)
        return [[0.0] * dep.vec._dim if "노드 n2" in text else _vector(text, dep.vec._dim) for text in texts]

    dep.vec._ef = answer
    counts = loads([_node(f"n{i}") for i in range(1, 5)], [], prepared=True, incremental=incremental)[0]
    assert counts[:5] == ((3, 0, 0, 0, 1) if incremental else (3, 0, 1))
    assert len(asked) == 4 and not any(held for _text, held in asked)
    assert "texts=4 failed=1" in caplog.text and "under_lock=0 reasons=-" in caplog.text
    vectors = loads.rows()["vectors"]
    assert {key: row[1] for key, row in vectors.items()} == {
        key: _vector(vectors[key][0], dep.vec._dim) for key in ("n1", "n3", "n4")}


def test_texts_found_in_the_table_and_repeated_texts_keep_their_places(dep):  # noqa: F811
    """표에 있던 글, 새로 묻는 글, 되풀이한 글과 이미 나쁜 벡터를 받은 글이 한 묶음에 섞인다."""
    loads, texts = _Loads(dep), list("가나다나라다마가")
    calls = _answers(dep, "다마")
    with embeddings.request_scope("load"):
        embeddings.prepare(dep.vec, [["마", "가"]], max_bytes=100000)
        loads([], _rows(texts), prepared=False)
        with pytest.raises(InvalidEmbeddingError) as info:
            dep.vec.prepare_upsert_vectors(texts)
    assert calls == [["마", "가"], list("나다라"), list("나다라")], "잠금 안에서 읽기만 하는 표는 새 답을 두지 않는다"
    assert info.value.partial == [None if text in "다마" else _vector(text, dep.vec._dim) for text in texts]
    _check(loads, {f"c{i}": text for i, text in enumerate(texts) if text not in "다마"})


def test_bad_vectors_do_not_end_the_preparation(dep):  # noqa: F811
    """나쁜 벡터가 든 묶음이 넷 이어져도 서버는 답한 것이다. 서버가 멈추면 지금처럼 세 묶음 뒤에 그만둔다."""
    groups = [list(pair) for pair in ("가마", "나바", "다사", "라아", "자차")]
    calls = _answers(dep, "가나다라")
    with embeddings.request_scope("load"):
        embeddings.prepare(dep.vec, groups, max_bytes=100000)
        assert calls == groups
        for text in "가나다라마바사아자차":
            assert embeddings.known(dep.vec, text) == (None if text in "가나다라" else _vector(text, dep.vec._dim))
    calls = _answers(dep, "", stops_after=0)
    with embeddings.request_scope("load"):
        embeddings.prepare(dep.vec, groups, max_bytes=100000)
    assert calls == groups[:3]


def test_texts_with_bad_vectors_count_toward_the_memory_limit(dep):  # noqa: F811
    calls = _answers(dep, "가나다")
    with embeddings.request_scope("load"):
        embeddings.prepare(dep.vec, [["가"], ["나"], ["다"]], max_bytes=embeddings._ENTRY_BYTES + 200)
    assert calls == [["가"], ["나"]]


@EACH_LOADER
def test_deferred_nodes_next_to_a_bad_vector_are_asked_once(dep, incremental, caplog):  # noqa: F811
    """원문이 모두 거부되어 노드의 글로 칸을 채울 때도 나쁜 글만 실패한다."""
    loads, asked = _Loads(dep), []

    def answer(texts):
        asked.extend(texts)
        return [[0.0] * dep.vec._dim if "본문" in text or "노드 c2" in text else _vector(text, dep.vec._dim) for text in texts]

    dep.vec._ef = answer
    loads([_node(f"c{i}") for i in range(1, 4)], [_chunk(i) for i in range(1, 4)], prepared=True, incremental=incremental)
    vectors = loads.rows()["vectors"]
    assert {key: row[1] for key, row in vectors.items()} == {
        key: _vector(vectors[key][0], dep.vec._dim) for key in ("c1", "c3")}
    assert len(asked) == len(set(asked)) == 6
    assert "1건 reason=node_vector_write_failed" in caplog.text


def test_a_bad_text_is_not_asked_again_when_the_batch_request_fails(dep):  # noqa: F811
    """칸을 채우는 묶음에 준비할 때 나쁜 벡터를 받은 글과 준비하지 않은 글이 섞이고, 묶음의 요청이 한 번 실패한다."""
    loads, asked, nodes = _Loads(dep), [], [_node(f"c{i}") for i in range(1, 5)]
    refused = f"c2 Document {'노드 c2 ' * 3}pack id {PACK} owner id {dep.user_id}"  # 저장된 노드 c2의 글과 같은 원문이다.
    chunks = [_chunk(i, refused if i == 2 else f"본문 {i}") for i in range(1, 5)]

    def answer(texts):
        if not dep.embedder.locked():  # 준비할 때는 모든 원문의 벡터가 나쁘다.
            return [[0.0] * dep.vec._dim for _text in texts]
        asked.append(list(texts))
        if len(asked) == 1:
            raise ConnectionError("one request failed")
        return [_vector(text, dep.vec._dim) for text in texts]

    dep.vec._ef = answer
    loads(nodes, chunks, prepared=True)
    assert [len(texts) for texts in asked] == [3, 1, 1, 1] and not any(refused in texts for texts in asked)
    vectors = loads.rows()["vectors"]
    assert {key: row[1] for key, row in vectors.items()} == {
        key: _vector(vectors[key][0], dep.vec._dim) for key in ("c1", "c3", "c4")}


# ───────────────────── 수리 ─────────────────────


@pytest.mark.parametrize("stops_after", [None, 1])
def test_a_repair_uses_the_good_vectors_of_the_batch(dep, stops_after):  # noqa: F811
    calls = _answers(dep, "나", stops_after=stops_after)
    made, answers = repair._embed(dep.vec, list("가나다"))
    assert answers and calls == [list("가나다")]
    assert made[::2] == [_vector(text, dep.vec._dim) for text in "가다"]
    assert isinstance(made[1], InvalidEmbeddingError)


# ───────────────────── 예외 ─────────────────────


def test_the_error_tells_neither_a_value_nor_a_text(caplog):
    good = [12345.25, 1.0]
    with pytest.raises(InvalidEmbeddingError) as info:
        embed_and_validate(lambda _: [good, [float("nan"), 0.0], [0.0, 0.0]], 2, ["비공개"] * 3)
    exc = info.value
    assert exc.partial == [good, None, None]
    logging.getLogger(__name__).warning("거부 %s", exc, exc_info=exc)
    assert "거부" in caplog.text and str(exc) == "Each embedding must be finite and nonzero in float32."
    for output in (str(exc), repr(exc), repr(exc.args), caplog.text, receipt_text(exc)):
        assert "12345.25" not in output and "비공개" not in output


@pytest.mark.parametrize("vectors", [[[1.0]], [[1.0], [1.0, 2.0]], [[1.0], [0.0], [1.0]]])
def test_an_answer_of_the_wrong_shape_gives_no_vector(vectors):
    """개수나 차원이 어긋나면 짝을 믿을 수 없다(#948)."""
    with pytest.raises(RuntimeError) as info:
        embed_and_validate(lambda _: vectors, 1, ["가", "나"])
    assert not hasattr(info.value, "partial")


# ───────────────────── 서버의 답부터 저장까지(#1476) ─────────────────────


@EACH_LOADER
@pytest.mark.parametrize("bad", ["null", "empty", "short", "null_items", "zero"])
def test_a_malformed_vector_fails_its_own_chunk_and_the_next_batch_is_sent(dep, monkeypatch, incremental, bad):  # noqa: F811
    """답은 역순이고 같은 글이 두 번 있다. 다음 묶음도 같은 서버에 간다."""
    loads, sent, dim = _Loads(dep), [], dep.vec._dim
    value = {"null": None, "empty": [], "short": [9.0], "null_items": [None] * dim, "zero": [0.0] * dim}[bad]
    texts = list("가나다가라마")

    def unit(text):
        return l2_normalize([1.0, float("가다라마".index(text))] + [0.0] * (dim - 2))

    def post(url, *, json, **_kw):
        group = json["input"]
        sent.append("".join(group))
        data = [{"index": i, "embedding": value if text == "나" else unit(text)} for i, text in enumerate(group)]
        return httpx.Response(200, request=httpx.Request("POST", url), json={"data": data[::-1]})

    monkeypatch.setattr(httpx, "post", post)
    dep.vec._ef = chain = ResilientEmbeddingFunction(OpenAIEmbeddingFunction("http://embed", "toy", dim), _no_model)
    path = loads.file(_rows(texts))
    with principal_scope(dep.principal):
        if incremental:
            counts = pack_load.load_chunks_incremental(PACK, path, dep.vec, dep.docs, {}, 4, sql=dep.sql)
        else:
            counts = pack_load.load_chunks(PACK, path, dep.vec, dep.docs, 4, sql=dep.sql)
    assert counts[:5] == _counts(incremental, 5, 1)
    assert sent == ["가나다가", "라마"] and chain._failures == [0]
    rows, wanted = loads.rows(), {f"c{i}": text for i, text in enumerate(texts) if text != "나"}
    assert {key: row[0] for key, row in rows["chunks"].items()} == wanted
    assert {key: row[:2] for key, row in rows["vectors"].items()} == {
        key: (text, [round(x, 4) for x in unit(text)]) for key, text in wanted.items()}


@EACH_LOADER
@pytest.mark.parametrize("prepared", [True, False])
def test_a_repeated_malformed_text_does_not_rest_the_server(dep, monkeypatch, incremental, prepared):  # noqa: F811
    """틀린 길이를 받은 글이 다음 묶음에 또 있다. 준비가 그 글만 다시 물으면 답 전체의 길이가 틀려 서버가 쉰다."""
    loads, sent, dim = _Loads(dep), [], dep.vec._dim
    # 적재의 묶음은 256건이다. 두 묶음의 정상 글은 같고 틀린 글이 저마다 하나씩 있다. 첫 자리의 길이가 틀린다.
    batch = ["나", *["가"] * 255]
    texts = [*batch, *batch, "다"]

    def post(url, *, json, **_kw):
        sent.append(sorted(set(json["input"])))
        return httpx.Response(200, request=httpx.Request("POST", url), json={"data": [
            {"index": i, "embedding": [9.0] if text == "나" else l2_normalize(_vector(text, dim))}
            for i, text in enumerate(json["input"])]})

    monkeypatch.setattr(httpx, "post", post)
    dep.vec._ef = chain = ResilientEmbeddingFunction(OpenAIEmbeddingFunction("http://embed", "toy", dim), _no_model)
    counts = loads([], _rows(texts), prepared=prepared, incremental=incremental)[1]
    assert counts[:5] == _counts(incremental, 511, 2) and chain._failures == [0]
    assert sum("나" in group for group in sent) == (1 if prepared else 2) and sent[-1] == ["다"]
    wanted = {f"c{i}": text for i, text in enumerate(texts) if text != "나"}
    assert {key: row[0] for key, row in loads.rows()["vectors"].items()} == wanted
