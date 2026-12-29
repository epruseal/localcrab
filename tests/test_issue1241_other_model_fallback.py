"""설정한 모델이 KURE-v1이 아니면 로컬 폴백이 KURE-v1으로 대신 임베딩하지 않는다(#1241).

공장이 만든 함수를 그대로 쓰고, HTTP 전송과 ``llama_cpp``와 내려받기만 바꾼다.
"""

from __future__ import annotations

import sys
from itertools import product
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from opencrab.auth import bootstrap_local_user
from opencrab.config import Settings, get_settings
from opencrab.stores import llamacpp_embedding, resilient_embedding
from opencrab.stores._embedding_utils import (
    LocalModelUnavailableError,
    kure_version,
    told_kure_version,
)
from opencrab.stores.factory import _make_kure_embedding_function, embedding_fallback_off
from opencrab.stores.sql_store import SQLStore
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from tests.test_issue627_tool_argument_validation import _app
from tests.test_issue773_startup_refusal import _start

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


@pytest.mark.parametrize(("model", "version"), [
    ("text-embedding-kure-v1", 1), ("nlpai-lab/KURE-v1", 1), ("kure", 1), ("KURE-v1-Q8_0.gguf", 1), ("kure-v1.0", 1), ("v3/kure-v1", 1), ("v3-kure-v1", 1),
    ("KURE-3", 3), ("KURE3", 3), ("kure-q8_0", 1), ("kure-8bit", 1), ("kure-1024", 1), ("kure-v20250101", 1), ("kure-v1-v20250101", 1),
    ("kure_3", 3), ("KURE-10", 10), ("KURE-1.5", 1.5),
    # 마지막 이름에 판이 없으면 판이 적힌 가장 가까운 폴더를 따른다(#1439).
    ("kure-lab/KURE-3", 3), ("kure-lab.KURE-3", 3), ("kure-lab/other", None), ("kure-lab/bge-m3", None), ("kure/3.gguf", None),
    ("models/KURE-v1/model.gguf", 1), ("KURE-v1-GGUF/ggml-model-Q8_0.gguf", 1), ("models/KURE-3/model.gguf", 3), ("kure/model.gguf", None),
    ("KURE-3/KURE-v1/model.gguf", 1), ("KURE-3/kure-files/model.gguf", 3), ("KURE-v1/KURE-v3.gguf", 3), ("KURE-3/kure.gguf", 3), ("KURE-v3/kure-q8_0.gguf", 3), ("KURE-v1/kure-q8_0.gguf", 1),
    # 판만 적은 폴더. 답의 검사가 읽는 판과 같아야 한다.
    ("models/kure/v3/kure-q8_0.gguf", 3), ("kure/v1/kure-q8_0.gguf", 1), ("kure/v3/v1/kure.gguf", None), ("v3/kure-q8_0.gguf", 1),
    ("KURE-v1/kure-v1-v2/m.gguf", None),
    ("hub/models--nlpai-lab--KURE-v1/snapshots/0a1b2c", 1), ("hub/models--kure-lab--KURE-3/snapshots/0a1b2c", 3),
    ("hub/models--kure-lab--bge-m3/snapshots/0a1b2c", None),
    # 마지막 이름이 다른 모델이면 폴더의 판은 조직의 이름이다(#1476).
    ("kure-v1-lab/bge-m3", None), (r"KURE-v1-lab\\other.v2", None), ("hub/models--kure-lab--bge-m3", None),
    ("models--kure-v1-lab--bge-m3/snapshots/0a1b2c", None), ("hub/models--kure-v1-lab--bge-m3/snapshots/0a1b2c/model.gguf", None),
    ("models--kure-v3-lab--KURE-v1-Q8_0", 1), ("models--kure-v1-lab--KURE-3", 3), ("models--kure-v1", 1),
    ("hub/models--nlpai-lab--KURE-v1/snapshots/0a1b2c/model.safetensors", 1), ("KURE-v1/onnx/model.onnx", 1),
    # 캐시가 아닌 폴더의 이름은 그대로 읽는다.
    ("KURE-v1/snapshots/KURE-v3.gguf", 3), ("models/snapshots/KURE-v1-Q8_0.gguf", 1), ("KURE-v1/snapshots/model.gguf", 1),
    ("kure-v1-v2", None), ("kure-3-v1", None), ("kure-v1-kure-v1.0", 1), ("models/nlpai-lab/KURE-v1/", 1), ("nlpai-lab/kure/", 1), (r"kure-3\KURE-v1-Q4_K_M.gguf", 1),
    ("KURE-v3", 3), ("kure-v2", 2), ("kure-v10", 10), ("kure-v1.5", 1.5), ("BAAI/bge-m3", None), ("e5-v1", None), ("", None)])
def test_the_name_tells_the_version_of_kure(model, version):
    assert kure_version(model) == version


def test_the_fallback_is_never_another_version_than_the_accepted_answer():
    """폴백을 허락하는 이름이면 답의 검사도 KURE-v1만 받는다. 어긋나면 KURE-v3의 벡터에 KURE-v1의 폴백이 섞인다."""
    parts = ["models", "kure", "kure-lab", "v1", "v3", "KURE-v1", "KURE-3", "kure-v1-v3", "kure-q8_0.gguf", "m.gguf", "bge-m3",
             "kure-v1-lab", "models--kure-v3-lab--KURE-v1", "models--kure-v1-lab--bge-m3", "snapshots"]
    names = ["/".join(name) for size in (1, 2, 3) for name in product(parts, repeat=size)]
    allowed = [name for name in names if kure_version(name) == 1]
    assert allowed and [name for name in allowed if told_kure_version(name) != 1] == []


@pytest.mark.parametrize("model", [
    "KURE-v1-f16.gguf", "KURE-v1-fp16", "kure-v1-bf16", "kure-v1-int8", "kure-v1-IQ4_XS.gguf", "KURE-v1.i1-Q4_K_M.gguf", "kure-v1-mlx",
    "kure-v1-mlx-8bit", "kure-v1-onnx", "nlpai-lab/KURE-v1:fastest", "kure:latest", "text-embedding-kure-v1@q8_0", "text-embedding-kure-v1:2",
    "hf.co/mykor/KURE-v1-gguf:Q8_0", "nlpai-lab.KURE-v1-GGUF", "kure_v1_q8_0", "kure-embedding-v1", "embedding-kure-v1", "KURE-v1 Q8"])
def test_the_names_in_use_stay_kure_v1(model):
    assert kure_version(model) == 1


@pytest.mark.parametrize("model", ["BAAI/bge-m3", "KURE-v3", "kure-lab/KURE-3", "kure-lab/other"])
def test_another_model_has_no_local_fallback(local, caplog, tmp_path, model):
    store = SqliteVecStore(str(tmp_path / "v.db"), embedding_function=_chain(model), dim=2)
    try:
        with pytest.raises(LocalModelUnavailableError, match="KURE-v1.*LOCAL_GGUF_PATH"):
            store.upsert_texts(texts=["a"], ids=["a"], metadatas=[{"pack_id": "p"}])
        with pytest.raises(LocalModelUnavailableError):
            store.query("a", 1, {"pack_id": "p"})
        assert store.count() == 0
    finally:
        store.close()
    assert local.opened == [] and local.downloads == 0
    assert "임베딩 폴백을 쓸 수 없다: LocalModelUnavailableError reason=local_model_mismatch" in caplog.text


@pytest.mark.parametrize(("model", "mended"), [
    ("kure-v1-lab/bge-m3", False), ("hub/models--kure-lab--bge-m3", False), ("KURE-v1/model.gguf", True)])
def test_a_missing_window_is_not_mended_with_another_model(local, monkeypatch, model, mended):
    """긴 글의 한 창만 영벡터다. 다른 모델의 창을 로컬 KURE-v1로 채워 평균하지 않는다(#1476)."""
    def post(url, *, json, **_kw):
        data = [{"embedding": [float(text.startswith("가")), 0.0]} for text in json["input"]]
        return httpx.Response(200, request=httpx.Request("POST", url), json={"data": data})

    monkeypatch.setattr(httpx, "post", post)
    text = "가" * resilient_embedding.EMBED_WINDOW_CHARS + "나" * 2000
    [vector] = _chain(model)([text])
    assert (vector == [0.0, 0.0]) is not mended and (vector[1] > 0) is mended
    assert bool(local.opened) is mended


@pytest.mark.parametrize("model", ["text-embedding-kure-v1", "nlpai-lab/KURE-v1", "kure"])
def test_kure_v1_keeps_its_fallback(local, model):
    assert _chain(model)(["a"]) == [LOCAL]
    assert local.opened == [str(local.kure)]


@pytest.mark.parametrize("model", ["BAAI/bge-m3", "kure"])
def test_the_given_file_is_used_for_any_model(local, tmp_path, model):
    path = tmp_path / "mine.gguf"
    path.write_bytes(b"x")
    assert _chain(model, str(path))(["a"]) == [LOCAL]
    assert local.opened == [str(path)]


@pytest.mark.parametrize(("model", "path", "off"), [
    ("BAAI/bge-m3", "", True), ("KURE-v3", "", True), ("kure-lab/KURE-3", "", True), ("models/KURE-v1/model.gguf", "", False), ("BAAI/bge-m3", "missing.gguf", True),
    ("BAAI/bge-m3", "mine.gguf", False), ("kure", "", False), ("kure", "missing.gguf", False)])
def test_the_line_tells_whether_the_fallback_is_off(tmp_path, model, path, off):
    (tmp_path / "mine.gguf").write_bytes(b"x")
    settings = Settings(OPENAI_EMBED_MODEL=model, LOCAL_GGUF_PATH=str(tmp_path / path) if path else "")
    assert embedding_fallback_off(settings).startswith(OFF) is off


@pytest.mark.parametrize("model", ["BAAI/bge-m3", "text-embedding-kure-v1"])
@pytest.mark.parametrize("kind", ["serve", "rest"])
def test_an_http_server_tells_it_at_the_start(tmp_path, monkeypatch, caplog, kind, model):
    for name, value in {"LOCAL_DATA_DIR": str(tmp_path), "STORAGE_MODE": "sqlite", "OPENAI_EMBED_MODEL": model, "LOCAL_GGUF_PATH": ""}.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    try:
        sql = SQLStore(f"sqlite:///{tmp_path}/opencrab.db")
        bootstrap_local_user(sql)
        sql.close()
        with _app(kind) as app, TestClient(app):
            told = [r.getMessage() for r in caplog.records if OFF in r.getMessage()]
    finally:
        get_settings.cache_clear()
    assert len(told) == (model == "BAAI/bge-m3")


@pytest.mark.parametrize("model", ["BAAI/bge-m3", "text-embedding-kure-v1"])
@pytest.mark.parametrize("entry", ["stdio", "module"])
def test_a_stdio_server_tells_it_at_the_start(tmp_path, entry, model):
    done = _start(entry, tmp_path, OPENCRAB_BOOTSTRAP_ON_EMPTY="1", OPENAI_EMBED_MODEL=model)
    assert done.returncode == 0, done.stderr
    assert done.stderr.count(OFF) == (model == "BAAI/bge-m3") and OFF not in done.stdout


def test_a_given_file_that_is_missing_is_downloaded_only_for_kure_v1(local, tmp_path):
    missing = str(tmp_path / "missing.gguf")
    with pytest.raises(LocalModelUnavailableError, match="KURE-v1인데"):
        _chain("BAAI/bge-m3", missing)(["a"])
    assert local.downloads == 0
    with pytest.raises(LocalModelUnavailableError, match="다운로드 실패: OSError"):
        _chain("kure", missing)(["a"])
    assert local.downloads == 1 and local.opened == []


@pytest.mark.parametrize(("library", "text"), [("llama_cpp", "llama-cpp-python"), ("huggingface_hub", "huggingface_hub 미설치")])
def test_a_missing_library_is_the_same_kind_of_error(local, monkeypatch, library, text):
    monkeypatch.setitem(sys.modules, library, None)
    if library == "huggingface_hub":
        local.kure.unlink()
    with pytest.raises(LocalModelUnavailableError, match=text):
        _chain("kure")(["a"])
