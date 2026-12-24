"""설정한 모델이 KURE-v1이 아니면 로컬 폴백이 KURE-v1으로 대신 임베딩하지 않는다(#1241).

공장이 만든 함수를 그대로 쓰고, HTTP 전송과 ``llama_cpp``와 내려받기만 바꾼다.
"""

from __future__ import annotations

import logging
import sys
from types import SimpleNamespace

import httpx
import pytest

from opencrab.config import Settings
from opencrab.stores import llamacpp_embedding
from opencrab.stores._embedding_utils import LocalModelUnavailableError
from opencrab.stores.factory import _make_kure_embedding_function
from opencrab.stores.llamacpp_embedding import is_kure_v1
from opencrab.stores.sqlite_vec_store import SqliteVecStore

LOCAL = [0.0, 1.0]
OFF = "임베딩 폴백이 꺼져 있다"


@pytest.fixture
def local(monkeypatch, tmp_path):
    """원격은 모두 끊겨 있다. ``opened``는 올린 모델 파일, ``downloads``는 내려받은 수다. 받아 둔 KURE-v1이 있다."""
    made = SimpleNamespace(opened=[], downloads=0)
    home = tmp_path / "models"
    home.mkdir()
    made.kure = home / llamacpp_embedding._HF_FILENAME
    made.kure.write_bytes(b"x")

    def refuse(self, request):
        raise httpx.ConnectError("끊김")

    def model(model_path, **_kw):
        made.opened.append(model_path)
        return SimpleNamespace(
            tokenize=lambda text: [1], create_embedding=lambda text: {"data": [{"embedding": LOCAL}]}, close=lambda: None)

    def download(**_kw):
        made.downloads += 1
        raise OSError("없음")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(llamacpp_embedding, "_default_gguf_dir", lambda: str(home))
    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=model))
    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=download))
    return made


def _chain(model: str, path: str = ""):
    chain = _make_kure_embedding_function(
        Settings(OPENAI_API_BASE="http://localhost:1/v1", OPENAI_EMBED_MODEL=model, LOCAL_GGUF_PATH=path, EMBED_DIM=2))
    chain._fallback._idle_unload_seconds = 0
    return chain


@pytest.mark.parametrize(("model", "same"), [
    ("text-embedding-kure-v1", True), ("nlpai-lab/KURE-v1", True), ("kure", True), ("KURE-v1-Q8_0.gguf", True), ("kure-v1.0", True),
    ("KURE-v3", False), ("kure-v2", False), ("kure-v10", False), ("kure-v1.5", False), ("BAAI/bge-m3", False), ("e5-v1", False), ("", False)])
def test_the_name_tells_whether_the_model_is_kure_v1(model, same):
    assert is_kure_v1(model) is same


@pytest.mark.parametrize("model", ["BAAI/bge-m3", "KURE-v3"])
def test_another_model_has_no_local_fallback(local, caplog, tmp_path, model):
    with caplog.at_level(logging.INFO):
        chain = _chain(model)
        assert OFF in caplog.text
        store = SqliteVecStore(str(tmp_path / "v.db"), embedding_function=chain, dim=2)
        try:
            with pytest.raises(LocalModelUnavailableError, match="KURE-v1.*LOCAL_GGUF_PATH"):
                store.upsert_texts(texts=["a"], ids=["a"], metadatas=[{"pack_id": "p"}])
            with pytest.raises(LocalModelUnavailableError):
                store.query("a", 1, {"pack_id": "p"})
            assert store.count() == 0
        finally:
            store.close()
    assert local.opened == [] and local.downloads == 0
    assert "임베딩 폴백을 쓸 수 없다: 로컬 대체 모델은 KURE-v1인데" in caplog.text


@pytest.mark.parametrize("model", ["text-embedding-kure-v1", "nlpai-lab/KURE-v1", "kure"])
def test_kure_v1_keeps_its_fallback(local, caplog, model):
    with caplog.at_level(logging.INFO):
        assert _chain(model)(["a"]) == [LOCAL]
    assert local.opened == [str(local.kure)] and OFF not in caplog.text


@pytest.mark.parametrize("model", ["BAAI/bge-m3", "kure"])
def test_the_given_file_is_used_for_any_model(local, caplog, tmp_path, model):
    path = tmp_path / "mine.gguf"
    path.write_bytes(b"x")
    with caplog.at_level(logging.INFO):
        assert _chain(model, str(path))(["a"]) == [LOCAL]
    assert local.opened == [str(path)] and OFF not in caplog.text


def test_a_given_file_that_is_missing_is_downloaded_only_for_kure_v1(local, tmp_path):
    missing = str(tmp_path / "missing.gguf")
    with pytest.raises(LocalModelUnavailableError, match="KURE-v1인데"):
        _chain("BAAI/bge-m3", missing)(["a"])
    assert local.downloads == 0
    with pytest.raises(LocalModelUnavailableError, match="다운로드 실패: OSError"):
        _chain("kure", missing)(["a"])
    assert local.downloads == 1 and local.opened == []


def test_a_missing_library_is_the_same_kind_of_error(local, monkeypatch):
    monkeypatch.setitem(sys.modules, "llama_cpp", None)
    with pytest.raises(LocalModelUnavailableError, match="llama-cpp-python"):
        _chain("kure")(["a"])
