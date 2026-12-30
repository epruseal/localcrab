"""``OPENAI_API_BASE``를 비우면 로컬 모델이 주된 길이다(#1443).

공장이 만든 함수를 그대로 쓰고, ``llama_cpp``와 내려받기와 HTTP 전송만 바꾼다.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from pydantic import ValidationError

from opencrab import cli
from opencrab.auth import bootstrap_local_user
from opencrab.config import Settings, get_settings
from opencrab.mcp import http_app
from opencrab.stores import llamacpp_embedding, resilient_embedding
from opencrab.stores._embedding_utils import LocalModelUnavailableError
from opencrab.stores.factory import (
    LocalModelNotReadyError,
    _make_kure_embedding_function,
    embedding_fallback_off,
    refuse_unready_local_model,
)
from opencrab.stores.resilient_embedding import (
    EmbeddingUsage,
    RemoteUnavailableError,
    fallback_trace,
    question,
    remote_only,
)
from opencrab.stores.sql_store import SQLStore
from tests.test_issue627_tool_argument_validation import _app
from tests.test_issue773_startup_refusal import _SERVERS, _start

EMPTY = ["", "  ", " , "]
REMOTE = "http://localhost:1/v1"
WHOLE = b"GGUF rest"
WARNING = "embedding: the local fallback model"


@pytest.fixture
def local(monkeypatch, tmp_path):
    """받아 둔 KURE-v1 파일과 가짜 라이브러리가 있다. ``opened``는 올린 모델, ``sent``는 원격으로 보낸 요청의 수다."""
    made = SimpleNamespace(opened=[], sent=0, downloads=0, vector=[0.6, 0.8], told={"general.architecture": "bert", "bert.embedding_length": "2"})
    home = tmp_path / "models"
    home.mkdir()
    made.kure = home / llamacpp_embedding._HF_FILENAME
    made.kure.write_bytes(WHOLE)

    def refuse(_self, _request):
        made.sent += 1
        raise httpx.ConnectError("끊김")

    def model(model_path, vocab_only=False, **_kw):
        if not Path(model_path).is_file() or Path(model_path).read_bytes() != WHOLE:
            raise ValueError(f"Failed to load model from file: {model_path}")
        if vocab_only:
            return SimpleNamespace(close=lambda: None, metadata=made.told)
        made.opened.append(model_path)
        return SimpleNamespace(tokenize=lambda text: [1], close=lambda: None,
                               create_embedding=lambda text: {"data": [{"embedding": made.vector}]})

    def download(**_kw):
        made.downloads += 1
        raise OSError("없음")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(llamacpp_embedding, "_default_gguf_dir", lambda: str(home))
    monkeypatch.setattr(llamacpp_embedding, "_daemon_timer", lambda delay, fn: SimpleNamespace(start=lambda: None))
    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=model))
    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=download))
    return made


@pytest.fixture
def usage(monkeypatch):
    fresh = EmbeddingUsage()
    monkeypatch.setattr(resilient_embedding, "PROCESS_USAGE", fresh)
    monkeypatch.setattr(http_app, "PROCESS_USAGE", fresh)
    return fresh


def _settings(**values) -> Settings:
    return Settings(**{"OPENAI_API_BASE": "", "EMBED_DIM": 2, "LOCAL_GGUF_PATH": "", **values})


def _counts(usage) -> list:
    snap = usage.snapshot()
    return [snap[key] for key in ("primary_calls", "primary_failures", "fallback_calls", "fallback_failures")]


# ---------------------------------------------------------------------------
# 임베딩
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("base", EMPTY)
def test_the_local_model_is_the_main_path(local, usage, caplog, base):
    chain = _make_kure_embedding_function(_settings(OPENAI_API_BASE=base))
    caplog.set_level("INFO")
    with fallback_trace() as trace:
        assert chain(["a", "b"]) == [pytest.approx(local.vector)] * 2
        with question():
            assert chain(["a"]) == [pytest.approx(local.vector)]
    assert not trace.last_from_fallback and _counts(usage) == [2, 0, 0, 0]
    assert usage.snapshot()["fallback_since"] is None and chain.remotes == [] and local.sent == 0
    assert "폴백" not in caplog.text and "primary" not in caplog.text


def test_a_failure_of_the_local_model_is_counted_and_raised(local, usage, caplog):
    chain = _make_kure_embedding_function(_settings())
    local.kure.unlink()
    with pytest.raises(LocalModelUnavailableError):
        chain(["a"])
    assert _counts(usage) == [0, 1, 0, 0] and "로컬 임베딩 실패: LocalModelUnavailableError reason=download_failed" in caplog.text


def test_an_unusable_local_vector_reaches_the_store(local, usage):
    local.vector = [0.0, 0.0]
    assert _make_kure_embedding_function(_settings())(["a"]) == [[0.0, 0.0]]
    assert _counts(usage) == [0, 1, 0, 0]


def test_work_that_needs_a_remote_server_stops(local, usage):
    chain = _make_kure_embedding_function(_settings())
    with remote_only(), pytest.raises(RemoteUnavailableError):
        chain(["a"])
    assert local.opened == [] and _counts(usage) == [0, 0, 0, 0]


def test_a_remote_server_keeps_the_local_model_a_fallback(local, usage):
    chain = _make_kure_embedding_function(_settings(OPENAI_API_BASE=REMOTE))
    with fallback_trace() as trace:
        assert chain(["a"]) == [pytest.approx(local.vector)]
    assert trace.last_from_fallback and local.sent == 1 and _counts(usage) == [0, 1, 1, 0]


# ---------------------------------------------------------------------------
# 적재, 질의, /status
# ---------------------------------------------------------------------------


@pytest.fixture
def folder(monkeypatch, tmp_path):
    """사용자가 있는 새 데이터 폴더. 돌려주는 함수는 원격의 주소를 정한다."""
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path)

    def use(base: str) -> str:
        for name, value in {"LOCAL_DATA_DIR": str(tmp_path / "data"), "STORAGE_MODE": "sqlite", "EMBED_DIM": "2",
                            "OPENAI_API_BASE": base, "LOCAL_GGUF_PATH": ""}.items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()
        sql = SQLStore(f"sqlite:///{tmp_path}/data/opencrab.db")
        _user, token = bootstrap_local_user(sql)
        sql.close()
        return token

    yield use
    get_settings.cache_clear()


def _run(*args: str):
    done = CliRunner().invoke(cli.main, list(args))
    return done, " ".join(done.output.split())


@pytest.mark.parametrize("base", ["", REMOTE])
def test_load_and_question(local, usage, folder, tmp_path, base):
    folder(base)
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "a.txt").write_text("나사를 조인다", encoding="utf-8")
    done, text = _run("ingest", str(tmp_path / "in"), "-e", ".txt")
    assert done.exit_code == 0, text
    done, answer = _run("query", "나사", "--json-envelope")
    assert done.exit_code == 0 and "나사를 조인다" in answer
    if base:
        assert "Embedding calls: remote 0 (failed " in text and WARNING in answer and local.sent > 0
    else:
        assert "Embedding calls: local model " in text and "(failed 0)" in text and "remote" not in text
        assert WARNING not in answer and local.sent == 0


def test_ingest_stops_before_the_first_file(local, folder, tmp_path):
    folder("")
    (tmp_path / "a.txt").write_text("나사", encoding="utf-8")
    local.kure.write_bytes(b"<html>")
    done, text = _run("ingest", str(tmp_path / "a.txt"))
    assert done.exit_code != 0 and "OPENAI_API_BASE" in text and "opencrab[gguf]" in text and "Ingest" not in text


def test_another_dimension_makes_no_vector_table(local, folder, tmp_path):
    """표를 만든 뒤에 멈추면 틀린 차원이 폴더에 남아, 설정을 고쳐도 열리지 않는다."""
    folder("")
    (tmp_path / "a.txt").write_text("나사", encoding="utf-8")
    local.told["bert.embedding_length"], local.vector = "3", [0.6, 0.8, 0.0]
    before = {path.name for path in (tmp_path / "data").iterdir()}
    done, text = _run("ingest", str(tmp_path / "a.txt"))
    assert done.exit_code != 0 and "EMBED_DIM" in text
    assert {path.name for path in (tmp_path / "data").iterdir()} == before


@pytest.mark.parametrize("base", ["", REMOTE])
@pytest.mark.parametrize("kind", ["serve", "rest"])
def test_status_names_the_local_model_only_without_a_remote(usage, folder, kind, base):
    token = folder(base)
    with _app(kind) as app:
        shown = TestClient(app).get("/status", headers={"Authorization": f"Bearer {token}"}).json()
    assert shown == {"embedding": usage.snapshot() | ({} if base else {"primary_backend": "local"})}


# ---------------------------------------------------------------------------
# 시작 검사
# ---------------------------------------------------------------------------


class _Broken:
    """설치됐지만 네이티브 파일을 열지 못하는 라이브러리."""

    def __getattr__(self, name):
        raise RuntimeError("Failed to load shared library")


@pytest.mark.parametrize(("why", "break_it"), [
    ("llama-cpp-python을 불러오지", lambda made, patch: patch.setitem(sys.modules, "llama_cpp", None)),
    ("llama-cpp-python을 불러오지", lambda made, patch: patch.setitem(sys.modules, "llama_cpp", _Broken())),
    ("내려받지 못했다", lambda made, patch: made.kure.unlink()),
    ("huggingface_hub도 없다", lambda made, patch: (made.kure.unlink(), patch.setitem(sys.modules, "huggingface_hub", None))),
    ("온전한 GGUF가 아니다", lambda made, patch: made.kure.write_bytes(b"<html>")),
    ("온전한 GGUF가 아니다", lambda made, patch: made.kure.write_bytes(WHOLE[:4])),
    ("온전한 GGUF가 아니다", lambda made, patch: (made.kure.unlink(), made.kure.mkdir())),
    ("차원이 EMBED_DIM과 다르다", lambda made, patch: made.told.update({"bert.embedding_length": "1024"}))],
    ids=["library", "native", "download", "hub", "content", "cut", "folder", "dimension"])
def test_the_start_is_refused_with_both_ways_out(local, monkeypatch, tmp_path, why, break_it):
    refuse_unready_local_model(_settings())
    break_it(local, monkeypatch)
    with pytest.raises(LocalModelNotReadyError, match=why) as told:
        refuse_unready_local_model(_settings())
    text = str(told.value)
    assert "OPENAI_API_BASE에" in text and "opencrab[gguf]" in text and "LOCAL_GGUF_PATH" in text and str(tmp_path) not in text
    refuse_unready_local_model(_settings(OPENAI_API_BASE=REMOTE))
    assert local.opened == [], "시작할 때 모델을 올리지 않는다"


def test_a_file_that_does_not_tell_its_dimension_is_accepted(local):
    """첫 임베딩의 검사가 본다."""
    local.told.clear()
    refuse_unready_local_model(_settings())


def test_a_received_file_is_used_without_another_connection(local, monkeypatch, tmp_path):
    """``LOCAL_GGUF_PATH``의 파일이 없으면 그 폴더에 받는다. 받은 이름이 달라도 첫 임베딩과 다음 시작이 다시 받지 않는다."""
    mine = tmp_path / "mine"

    def download(local_dir, filename, **_kw):
        local.downloads += 1
        (Path(local_dir) / filename).write_bytes(WHOLE)
        return str(Path(local_dir) / filename)

    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=download))
    settings = _settings(LOCAL_GGUF_PATH=str(mine / "other.gguf"))
    for _ in range(2):
        refuse_unready_local_model(settings)
        assert _make_kure_embedding_function(settings)(["a"]) == [pytest.approx(local.vector)]
    assert local.downloads == 1 and local.opened == [str(mine / local.kure.name)] * 2


def test_another_model_needs_its_own_file(local, tmp_path):
    with pytest.raises(LocalModelNotReadyError, match="OPENAI_EMBED_MODEL"):
        refuse_unready_local_model(_settings(OPENAI_EMBED_MODEL="BAAI/bge-m3"))
    mine = tmp_path / "mine.gguf"
    mine.write_bytes(WHOLE)
    refuse_unready_local_model(_settings(OPENAI_EMBED_MODEL="BAAI/bge-m3", LOCAL_GGUF_PATH=str(mine)))
    assert embedding_fallback_off(_settings(OPENAI_EMBED_MODEL="BAAI/bge-m3")) == "", "폴백이 아니므로 그 안내는 없다"


def test_nothing_is_downloaded_without_the_library(local, monkeypatch):
    local.kure.unlink()
    monkeypatch.setitem(sys.modules, "llama_cpp", None)
    with pytest.raises(LocalModelUnavailableError, match="llama-cpp-python"):
        _make_kure_embedding_function(_settings(OPENAI_API_BASE=REMOTE))(["a"])
    assert local.downloads == 0


def test_another_model_without_a_file_says_so_before_the_library(local, monkeypatch):
    monkeypatch.setitem(sys.modules, "llama_cpp", None)
    with pytest.raises(LocalModelUnavailableError, match="KURE-v1인데"):
        _make_kure_embedding_function(_settings(OPENAI_API_BASE=REMOTE, OPENAI_EMBED_MODEL="BAAI/bge-m3"))(["a"])


@pytest.mark.parametrize("entry", _SERVERS)
def test_no_server_starts_without_the_local_model(tmp_path, entry):
    """라이브러리가 있는 환경에서도 거부하도록 GGUF가 아닌 파일을 준다."""
    (tmp_path / "bad.gguf").write_bytes(b"<html>")
    sql_dir = tmp_path / "data"
    sql_dir.mkdir()
    sql = SQLStore(f"sqlite:///{sql_dir}/opencrab.db")
    bootstrap_local_user(sql)
    sql.close()
    done = _start(entry, tmp_path, OPENAI_API_BASE="", LOCAL_GGUF_PATH=str(tmp_path / "bad.gguf"))
    assert done.returncode != 0
    assert "OPENAI_API_BASE가 비어 있어" in done.stderr and "opencrab[gguf]" in done.stderr
    if entry == "http":
        assert "Traceback" not in done.stderr, "명령이 먼저 거부하면 이유만 보인다"


@pytest.mark.parametrize("kind", ["serve", "rest"])
def test_an_http_app_checks_it_when_it_is_served(local, folder, kind):
    """``opencrab serve``를 거치지 않고 앱을 띄워도 같다."""
    folder("")
    local.kure.write_bytes(b"<html>")
    with _app(kind) as app, pytest.raises(LocalModelNotReadyError, match="OPENAI_API_BASE"), TestClient(app):
        pass


# ---------------------------------------------------------------------------
# 내리는 시간
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("base", "value", "seconds"), [
    (REMOTE, None, 120), ("", None, 1800), (REMOTE, "", 120), ("", " ", 1800), (REMOTE, "0", 0), ("", "0", 0), (REMOTE, "7.5", 7.5), ("", "60", 60)])
def test_the_time_in_memory_follows_the_setting(base, value, seconds):
    given = {} if value is None else {"LOCAL_GGUF_IDLE_SECONDS": value}
    chain = _make_kure_embedding_function(_settings(OPENAI_API_BASE=base, **given))
    assert chain._fallback._idle_unload_seconds == seconds


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "soon"])
def test_a_wrong_time_is_a_settings_error(value):
    with pytest.raises(ValidationError, match="LOCAL_GGUF_IDLE_SECONDS"):
        _settings(LOCAL_GGUF_IDLE_SECONDS=value)


@pytest.mark.parametrize(("value", "kept"), [("0", True), ("60", False)])
def test_zero_keeps_the_model_in_memory(local, value, kept):
    model = _make_kure_embedding_function(_settings(LOCAL_GGUF_IDLE_SECONDS=value))._fallback
    now = [0.0]
    model._clock = lambda: now[0]
    model(["a"])
    now[0] = 1e6
    assert model.release_if_idle() is not kept and model.loaded is kept


def test_the_envelope_warning_is_the_one_the_query_writes():
    """위의 질의 시험이 찾는 문장이 바뀌면 여기서 드러난다."""
    from opencrab.ontology import query

    assert WARNING in json.dumps([value for value in vars(query).values() if isinstance(value, str)])


def test_query_without_local_model(local, folder, tmp_path):
    """모델을 잃어도 벡터 검색 실패를 알리고 낱말로 찾은 글을 돌려준다."""
    from opencrab.ontology.leg_failure import VECTOR_FAILED

    folder("")
    path = tmp_path / "leaf.txt"
    path.write_text("나사를 조인다", encoding="utf-8")
    assert _run("ingest", str(path))[0].exit_code == 0
    local.kure.unlink()
    done, answer = _run("query", "나사", "--json-envelope")
    assert done.exit_code == 0 and VECTOR_FAILED in done.stderr, answer
    assert "나사를 조인다" in json.dumps(json.loads(done.stdout)["results"], ensure_ascii=False)


def test_first_vector_writers(local, tmp_path, monkeypatch):
    """쓰기 입구는 첫 벡터 표에 틀린 차원을 고정하지 않는다."""
    from opencrab.stores import single_create
    from opencrab.stores.factory import make_vector_store
    from scripts import import_obsidian_vault, recover_source_vectors, seed_ontology

    root = tmp_path / "store"
    root.mkdir()
    monkeypatch.setenv("LOCAL_DATA_DIR", str(root))
    cfg = _settings(LOCAL_DATA_DIR=str(root), STORAGE_MODE="sqlite", VECTOR_BACKEND="sqlite-vec",
                    SINGLE_SQLITE_FILE="", EMBED_DIM=3)
    single_create.create_root(cfg, issue_token=False)
    monkeypatch.setattr("opencrab.config.get_settings", lambda: cfg)
    path = tmp_path / "batch.json"
    path.write_text('{"ok": true}', encoding="utf-8")
    for args in (["claim-status", "leaf", "validated"], ["versions", "record", "--input", str(path)],
                 ["versions", "load", "--pack", "garden", "--input", str(path)],
                 ["versions", "migrate", "--pack", "garden", "--input", str(tmp_path), "--plan", str(path), "--apply"]):
        done, text = _run(*args)
        assert done.exit_code == 1 and ("EMBED_DIM" in text or "version_write_failed" in text), (args, text)
    with pytest.raises(LocalModelNotReadyError, match="EMBED_DIM"):
        seed_ontology.seed()
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("petal", encoding="utf-8")
    monkeypatch.setattr(import_obsidian_vault, "get_settings", lambda: cfg)
    with pytest.raises(LocalModelNotReadyError, match="EMBED_DIM"):
        import_obsidian_vault.import_vault(vault, root)
    with pytest.raises(LocalModelNotReadyError, match="EMBED_DIM"):
        recover_source_vectors._main(["--approved", str(path), "--run-dir", str(tmp_path / "run"),
                                      "--backup-to", str(tmp_path), "--apply"])
    cfg.embed_dim = 2
    make_vector_store(cfg).close()
    # 쓰지 않는 계획에는 모델이 없어도 된다.
    local.kure.unlink()
    assert recover_source_vectors._main(["--approved", str(path), "--run-dir", str(tmp_path / "run")]) == 1
    for args in (["record"], ["load", "--pack", "garden"]):
        done, text = _run("versions", *args, "--input", str(path), "--dry-run")
        assert done.exit_code == 1 and "LocalModelNotReadyError" not in text, (args, text)
