"""운영 기록에 고정 안내를 남기고 외부 예외 문장과 소스 줄을 뺀다(#909)."""

from __future__ import annotations

import ast
import asyncio
import errno
import io
import logging
import os
import sqlite3
import ssl
import threading
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from opencrab.observability import db_errors

_MARKER = "private-detail-909"


@contextmanager
def _output(name, formatter=None):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(formatter)
    logger = logging.getLogger(name)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        yield stream
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
        handler.close()


class _BrokenError(RuntimeError):
    def __str__(self):
        raise ValueError(_MARKER)

    def __repr__(self):
        raise ValueError(_MARKER)


def test_record_values():
    logger = logging.getLogger("sample.worker")
    for exc in (RuntimeError(_MARKER), _BrokenError(), KeyboardInterrupt(_MARKER)):
        with _output(logger.name) as stream:
            logger.error(exc)
            logger.warning("%s %r", exc, exc)
            logger.info("%(failure)s", {"failure": exc})
        name = type(exc).__name__
        assert stream.getvalue().splitlines() == [name, f"{name} {name!r}", name]


def test_operator_action():
    """운영자 안내는 한 번만 정의한다. 잘못된 문자열 변환도 기록을 지우지 않는다."""
    from opencrab.mcp.tools._registry import safe_tool_error
    from opencrab.observability.error_origin import OperatorActionError

    class BrokenActionError(OperatorActionError):
        def __str__(self):
            raise ValueError(_MARKER)

    logger = logging.getLogger("sample.action")
    with _output(logger.name) as stream:
        logger.error(OperatorActionError("Restore from backup."))
        try:
            raise BrokenActionError(_MARKER)
        except BrokenActionError as exc:
            logger.error("startup: %s", exc, exc_info=True)
            assert safe_tool_error("sample", exc) == "sample failed (BrokenActionError)"
    out = stream.getvalue()
    assert "OperatorActionError Restore from backup." in out
    assert "startup: BrokenActionError" in out and "in test_operator_action" in out
    assert _MARKER not in out


def test_operator_action_inputs():
    """설정한 벡터 파일 경로와 운영체제의 오류 문장을 고정 안내에 붙이지 않는다."""
    from opencrab.stores import _single_file, single_create
    from opencrab.stores._data_folder import MissingStoreFileError

    for outside in (f"/{_MARKER}/sample.db", f"../{_MARKER}/sample.db"):
        settings = SimpleNamespace(storage_mode="sqlite", single_sqlite_file="", vector_backend_resolved="sqlite-vec",
                                   local_data_dir=".", vector_db_file=outside)
        with (
            patch.object(single_create.layout, "platform_supports_single_file", return_value=True),
            patch.object(single_create.layout, "data_names", return_value=[outside, f"{outside}-wal", "vectors.db"]),
        ):
            try:
                single_create.starts_as_one_file(settings)
            except MissingStoreFileError as exc:
                assert str(exc).startswith("VECTOR_DB_FILE, vectors.db is in LOCAL_DATA_DIR") and _MARKER not in str(exc)
            else:
                raise AssertionError("저장소 파일 유실을 허용했다.")
    with patch.object(_single_file.os, "lstat", side_effect=PermissionError(errno.EACCES, _MARKER)):
        try:
            _single_file.reject_single_root("sample")
        except _single_file.UnreadableFolderError as exc:
            assert _MARKER not in str(exc) and "cannot be inspected" in str(exc)
            assert "EACCES" in db_errors.redacted_chain_text(exc)
        else:
            raise AssertionError("읽지 못한 폴더를 허용했다.")


def test_lock_holder(tmp_path):
    """기록은 쓰기 잠금을 쥔 프로세스를 알리고 잠금 파일의 경로는 뺀다. 다른 잠금을 쥔 채 기다린 형도 같다."""
    from opencrab.locking import file_lock, write_lock

    ready, done = threading.Event(), threading.Event()

    def hold():
        with write_lock(str(tmp_path), purpose="sample-load"):
            ready.set()
            done.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    errors = []
    try:
        assert ready.wait(30)
        for outer in (nullcontext(), file_lock("other.lock", str(tmp_path))):
            try:
                with outer, write_lock(str(tmp_path), timeout=0.05):
                    raise AssertionError("쥔 잠금을 얻었다.")
            except TimeoutError as exc:
                errors.append(exc)
    finally:
        done.set()
        holder.join()
    assert [type(exc).__name__ for exc in errors] == ["WriteLockBusyError", "TimeoutError"]
    for exc in errors:
        text = db_errors.redacted_chain_text(exc)
        assert f"timed out after 0.05s. Holder: pid={os.getpid()}, started_at=" in text
        assert "purpose=sample-load." in text
        assert str(tmp_path) in str(exc) and str(tmp_path) not in text


def test_trace_frames():
    """추적은 경로의 마지막 두 부분만 쓰고 반복 프레임을 접는다."""
    def repeat(depth):
        if depth:
            repeat(depth - 1)
        else:
            raise RuntimeError("private-detail-909")

    logger = logging.getLogger("sample.trace")
    with _output(logger.name) as stream, patch("linecache.getline", return_value=_MARKER):
        try:
            repeat(12)
        except RuntimeError as exc:
            exc.add_note(_MARKER)
            line = exc.__traceback__.tb_lineno
            logger.exception("write failed")
    text = stream.getvalue()
    short = Path("tests") / Path(__file__).name
    assert _MARKER not in text and "raise RuntimeError" not in text
    assert str(Path(__file__).resolve().parent.parent) not in text
    assert f'File "{short}", line {line}, in test_trace_frames' in text
    assert "[Previous line repeated 9 more times]" in text
    assert text.count("in repeat") == 4
    assert "Redacted exception chain: RuntimeError" in text


def test_sqlite_chain():
    logger = logging.getLogger("sample.sqlite")
    with closing(sqlite3.connect(":memory:")) as conn, _output(logger.name) as stream:
        try:
            conn.execute('SELECT * FROM "private-detail-909"')
        except sqlite3.OperationalError as exc:
            wrapped = RuntimeError(_MARKER)
            wrapped.__cause__ = exc
            logger.warning("query: %s", wrapped, exc_info=wrapped)
    out = stream.getvalue()
    assert _MARKER not in out
    assert out.count("RuntimeError <- OperationalError [SQLITE_ERROR]") == 2


def test_console_and_hook_keep_their_condition():
    exc = OSError(errno.EACCES, _MARKER)
    assert db_errors.safe_error_text(exc) == "PermissionError"
    assert _MARKER in db_errors.log_safe_text(exc)
    previous = Mock()
    db_errors._wrap_excepthook(previous)(type(exc), exc, None)
    previous.assert_called_once_with(type(exc), exc, None)


def test_tool_response_and_trace():
    from opencrab.mcp.tools import _registry

    with _output(_registry.logger.name) as stream:
        try:
            raise _BrokenError()
        except _BrokenError as exc:
            assert _registry.safe_tool_error("sample", exc) == "sample failed (_BrokenError)"
    out = stream.getvalue()
    assert "sample failed" in out and "test_tool_response_and_trace" in out
    assert "Redacted exception chain: _BrokenError" in out
    assert _MARKER not in out and "str() failed" not in out


def test_store_startup():
    from opencrab.stores import local_graph_store as graph

    store = Mock()
    store._lock_free_bootstrap.return_value = False
    store._bootstrap_lock.side_effect = OSError(errno.EACCES, _MARKER)
    with _output(graph.logger.name) as stream:
        graph.LocalGraphStore._init_db(store)
    assert stream.getvalue().strip() == "LocalGraphStore init failed: PermissionError [EACCES]"


def test_search_retry():
    from opencrab.ontology import query

    vector = Mock(available=True)
    vector.query.side_effect = [_BrokenError(), RuntimeError(_MARKER)]
    with _output(query.logger.name) as stream:
        try:
            query.HybridQuery._vector_search(SimpleNamespace(_vector=vector), "q", None, 1, pack_ids=["p"])
        except query.LegFailedError:
            pass
        else:
            raise AssertionError("재시도 실패가 사라졌다.")
    assert vector.query.call_count == 2
    out = stream.getvalue()
    assert "Vector search failed (_BrokenError)" in out
    assert "Vector search error: RuntimeError" in out and _MARKER not in out


def test_preformatted_errors():
    from opencrab.billing.hooks import BillingHooks
    from opencrab.mcp.tools import graph
    from opencrab.pack.load import _safe_str

    with (
        patch.object(BillingHooks, "_ensure_tables"),
        patch("opencrab.stores.sql_store.write_lock_for_store", side_effect=RuntimeError(_MARKER)),
    ):
        hooks = BillingHooks(Mock())
        result = hooks.emit("query")
    assert result["ok"] is False and result["error"] == _MARKER
    assert result["error_summary"] == "RuntimeError"
    billing = Mock()
    billing.on_edge_write.return_value = result
    with _output(graph.logger.name) as stream:
        graph._bill_edge({"billing": billing}, "sample", "links")
    assert "RuntimeError" in stream.getvalue() and _MARKER not in stream.getvalue()
    assert _safe_str(RuntimeError(_MARKER)) == "RuntimeError"


def test_schema_reasons():
    from opencrab.grammar import requirements
    from opencrab.schemas import pack_registry

    section = {"relations": [{_MARKER: True}, {"relation": "x", "direction": "wrong"}]}
    with patch("opencrab.schemas.loader.load_type_schema", return_value=section), _output(requirements.logger.name) as stream:
        assert requirements.requirements_of("Document") == ()
    out = stream.getvalue()
    assert "unknown key" in out and "direction must be in or out" in out and _MARKER not in out
    with patch.object(pack_registry, "_PACKS_DIR") as folder, _output(pack_registry.logger.name) as stream:
        folder.glob.return_value = [Path("sample.yaml")]
        with patch.object(pack_registry.yaml, "safe_load", return_value={"name": "sample", "types": ["/" + _MARKER]}):
            assert pack_registry.list_packs() == []
    assert "sample.yaml" in stream.getvalue() and "unusable type name" in stream.getvalue()
    assert _MARKER not in stream.getvalue()


def test_embedding_reasons():
    from opencrab.stores import resilient_embedding as embedding
    from opencrab.stores._embedding_utils import (
        EmbeddingAnswerError,
        LocalModelUnavailableError,
        require_dim,
    )

    def remote(texts):
        return require_dim([[float(len(t))] for t in texts], 2, "sample")

    with patch.object(embedding, "PROCESS_USAGE", embedding.EmbeddingUsage()):
        chain = embedding.ResilientEmbeddingFunction(remote, Mock(side_effect=LocalModelUnavailableError(_MARKER)))
    with _output(embedding.logger.name) as stream:
        try:
            chain(["sample"])
        except EmbeddingAnswerError as exc:
            assert "returned 1 dimensions" in str(exc)
        else:
            raise AssertionError("차원 불일치가 사라졌다.")
    out = stream.getvalue()
    assert "sample returned 1 dimensions" in out and "LocalModelUnavailableError" in out and _MARKER not in out
    local = LocalModelUnavailableError(_MARKER, log_reason="download_failed")
    assert "download_failed" in db_errors.redacted_chain_text(local)
    assert _MARKER not in db_errors.redacted_chain_text(local)

    from opencrab.stores.openai_embedding import OpenAIEmbeddingFunction

    with _output(embedding.logger.name) as stream:
        try:
            OpenAIEmbeddingFunction._check_model(SimpleNamespace(_model="KURE-v1"), "KURE-v2")
        except EmbeddingAnswerError as exc:
            embedding.logger.warning("answer: %s", exc)
            assert "set OPENAI_EMBED_MODEL" in embedding._failure_summary(exc)
        else:
            raise AssertionError("다른 모델의 벡터를 허용했다.")
    assert "if they are the same model, set OPENAI_EMBED_MODEL" in stream.getvalue()


def test_uvicorn_access_and_bind():
    """실제 서버의 시작 경로를 쓰되 소켓을 열지 않는다."""
    from uvicorn import Config, Server
    from uvicorn.logging import AccessFormatter

    fmt = AccessFormatter('%(client_addr)s "%(request_line)s" %(status_code)s', use_colors=False)
    with _output("uvicorn.access", fmt) as stream:
        logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "sample", "GET", "/items", "1.1", 200)
    assert stream.getvalue().strip() == 'sample "GET /items HTTP/1.1" 200 OK'

    async def start():
        server = Server(Config(app=Mock(), log_config=None))
        server.config.ssl = None
        server.lifespan = SimpleNamespace(startup=AsyncMock(), shutdown=AsyncMock(), should_exit=False)
        error = OSError(errno.EADDRINUSE, _MARKER)
        with patch.object(asyncio.get_running_loop(), "create_server", side_effect=error):
            try:
                await server.startup()
            except SystemExit as exc:
                assert exc.code  # Uvicorn의 판에 따라 1이나 3이다.
            else:
                raise AssertionError("서버가 포트 충돌을 무시했다.")

    with _output("uvicorn.error") as stream:
        asyncio.run(start())
    assert stream.getvalue().strip() == "OSError [EADDRINUSE]"


_LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log"}


def _unsafe_lines(source: str) -> list[int]:
    """잡은 예외나 예외 인자를 문자열로 만들어 기록하는 호출을 찾는다."""
    errors: set[str] = set()
    strings: set[str] = set()
    lines = []

    def raw(node):
        return isinstance(node, ast.Name) and node.id in errors

    def converted(node):
        if isinstance(node, ast.FormattedValue):
            return raw(node.value)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            values = node.right.elts if isinstance(node.right, ast.Tuple) else [node.right]
            return any(raw(value) for value in values)
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name in {"format_exc", "format_exception"}:
                return True
            if name in {"str", "repr", "ascii", "format", "log_safe_text"}:
                return any(raw(a) for a in node.args) or any(raw(k.value) for k in node.keywords)
        return False

    class Check(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            nonlocal errors, strings
            previous = errors, strings
            errors = {a.arg for a in (*node.args.args, *node.args.kwonlyargs)
                      if a.annotation and ast.unparse(a.annotation).endswith(("Exception", "Error"))}
            strings = set()
            self.generic_visit(node)
            errors, strings = previous

        def visit_AsyncFunctionDef(self, node):
            self.visit_FunctionDef(node)

        def visit_ExceptHandler(self, node):
            nonlocal errors
            previous = errors
            if node.name:
                errors = errors | {node.name}
            self.generic_visit(node)
            errors = previous

        def visit_Assign(self, node):
            if errors and any(converted(n) for n in ast.walk(node.value)):
                strings.update(t.id for t in node.targets if isinstance(t, ast.Name))
            self.generic_visit(node)

        def visit_Call(self, node):
            if isinstance(node.func, ast.Attribute) and node.func.attr in _LOG_METHODS:
                if any(converted(n) or isinstance(n, ast.Name) and n.id in strings for n in ast.walk(node)):
                    lines.append(node.lineno)
            self.generic_visit(node)

    Check().visit(ast.parse(source))
    return lines


def test_no_exception_formatting_before_logging():
    for value in ("str(fault)", "repr(fault)", 'f"{fault!r}"', '"%s" % fault', '"{}".format(fault)',
                  'str(fault).splitlines()[0]', "traceback.format_exc()", "log_safe_text(fault)"):
        assert _unsafe_lines(f"try: run()\nexcept Exception as fault: log.error({value})") == [2]
    assert _unsafe_lines("try: run()\nexcept Exception as exc:\n    text = str(exc)\n    logger.info(text)") == [4]
    assert not _unsafe_lines('try: run()\nexcept Exception as fault: log.error("%s", fault, exc_info=True)')
    root = Path(__file__).resolve().parents[1]
    bad = []
    for folder in ("opencrab", "apps", "scripts", "crabharness/crabharness"):
        for path in (root / folder).rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if "log" in source and any(f".{method}(" in source for method in _LOG_METHODS):
                bad.extend((str(path.relative_to(root)), line) for line in _unsafe_lines(source))
    assert not bad, bad


def test_lifespan_error():
    """Starlette가 먼저 문자열로 만든 예외도 uvicorn 기록에 남지 않는다."""
    from contextlib import asynccontextmanager

    from uvicorn import Config
    from uvicorn.lifespan.on import LifespanOn

    from opencrab.request_context import RequestContextApp

    @asynccontextmanager
    async def lifespan(app):
        raise OSError(errno.EACCES, _MARKER)
        yield

    app = RequestContextApp(lifespan=lifespan)
    with _output("uvicorn.error") as stream:
        server = LifespanOn(Config(app, lifespan="on", log_config=None))
        asyncio.run(server.startup())
    assert server.startup_failed
    out = stream.getvalue()
    assert _MARKER not in out and "PermissionError [EACCES]" in out
    assert "in lifespan" in out and str(Path(__file__).parent) not in out


def test_source_write():
    from opencrab.pack import source_writer

    docs = Mock(available=True)
    docs.upsert_source.side_effect = _BrokenError()
    with _output(source_writer.logger.name) as stream:
        receipt = source_writer._write_source_legs(
            None, None, docs, None, graph=None, text="sample", source_id="row", meta={},
            pack_id="p", pack_row={}, origin="server", fork_copy=True, create_load=False,
            write_vector=False, write_graph=False, source_copy_state=None, _atomic_inner=False,
            _precomputed_vectors=None, _expected_pack_incarnation=None,
        )
    assert receipt["stores"]["documents"] == "error: _BrokenError"
    assert "upsert_source failed for source_id=row: _BrokenError" in stream.getvalue()
    assert "in _write_source_legs" in stream.getvalue() and _MARKER not in stream.getvalue()


def test_batch_and_single_warnings():
    from opencrab.pack import load

    docs = SimpleNamespace(available=False, foreign_node_ids=lambda *a, **kw: set())
    vec = SimpleNamespace(available=True, upsert_texts=Mock(side_effect=[RuntimeError(_MARKER), _BrokenError()]))
    with (
        patch.object(load, "require_live_data"),
        patch.object(load, "_require_bound_principal"),
        patch.object(load, "authorize"),
        patch.object(load, "check_data_dir"),
        patch.object(load, "_iter_input", return_value=[{"id": "row", "text": "sample"}]),
        _output(load.log.name) as stream,
    ):
        assert load.load_chunks("p", Path("chunks.jsonl"), vec, docs, sql=Mock(spec=[])) == (0, 1)
    assert vec.upsert_texts.call_count == 2
    out = stream.getvalue()
    assert "청크 배치 오류(p), 건별 재시도: RuntimeError" in out
    assert "청크 개별 오류(p) row: _BrokenError" in out and _MARKER not in out


def test_node_grammar_reason():
    from opencrab.grammar.validator import GrammarValidationError
    from opencrab.pack import load

    reason = ("property", "label", "str", "int")
    add = Mock(side_effect=GrammarValidationError(_MARKER, reason=reason))
    graph = SimpleNamespace(stored_form=dict)
    builder = SimpleNamespace(_sql=Mock(spec=[]), _docs=None, _vec=None, _graph=graph, add_node=add)
    with (
        patch.object(load, "require_live_data"),
        patch.object(load, "_require_bound_principal"),
        patch.object(load, "check_data_dir"),
        patch.object(load, "_iter_input", return_value=[{"id": "row", "node_type": "Concept"}]),
        _output(load.log.name) as stream,
    ):
        assert load.load_nodes("p", Path("nodes.jsonl"), builder, {}) == (0, 1, 0)
    assert "label" in stream.getvalue() and _MARKER not in stream.getvalue()


def test_prune_reason():
    """일관성 검사에서 그만둔 까닭은 전체 검색으로 넘어가는 경고에 남는다."""
    from opencrab.stores import _node_bm25_prune as prune
    from opencrab.stores import _node_bm25_sqlite as index

    conn = Mock()
    conn.execute.side_effect = [
        Mock(fetchone=lambda: (1,)), Mock(fetchone=lambda: (1, 1)), [("sample", 1, 1)], [], [],
    ]
    with (
        patch.dict("os.environ", OPENCRAB_BM25_PRUNE="1"),
        patch.object(index, "is_ready", return_value=True),
        patch.object(index, "pending_count", return_value=0),
        patch.object(index, "serving_fault", return_value=None),
        patch.object(index, "_scope_statistics", return_value=(1, 1, {"sample": 1}, None)),
        patch.object(prune, "eligible", return_value=True),
        patch.object(prune, "select", side_effect=prune.PruneFallbackError("match count")),
        _output(index.logger.name) as stream,
    ):
        index._search(conn, Mock(), "sample", pack_ids=["p"], spaces=None, limit=1)
    assert "fell back to the full scan: match count" in stream.getvalue()


def test_startup_advice():
    from opencrab.stores import _data_folder

    settings = SimpleNamespace(is_local=True, single_sqlite_file="", local_data_dir=_MARKER)
    with patch.object(_data_folder, "_known_empty", return_value=True):
        try:
            _data_folder.refuse_folder_without_user(settings)
        except _data_folder.UninitialisedFolderError as exc:
            assert _MARKER in str(exc)
            text = db_errors.redacted_traceback(exc)
            assert "Run 'opencrab init'" in text and _MARKER in text
        else:
            raise AssertionError("사용자가 없는 폴더를 허용했다.")


def test_registry_mismatch_keeps_the_action():
    """등록되지 않은 팩이 여럿이어도 조치까지 기록한다."""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from opencrab.pack.read_scope import RegistryGraphMismatchError, assert_registry_covers_graph

    engine = create_engine("sqlite://", poolclass=StaticPool, hide_parameters=True)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE packs (pack_id TEXT)")
    graph = SimpleNamespace(available=True, list_pack_ids=lambda: {f"{i:02d}-{'sample' * 16}" for i in range(12)})
    try:
        assert_registry_covers_graph(SimpleNamespace(_engine=engine), graph)
    except RegistryGraphMismatchError as exc:
        assert db_errors.redacted_chain_text(exc).endswith("opencrab packs delete PACK_ID --unregistered")
    else:
        raise AssertionError("등록되지 않은 팩을 허용했다.")


def test_startup_recovery_reasons():
    """거부한 팩 이름과 조치는 남기고 인증 값은 가린다."""
    from opencrab import auth
    from opencrab.pack import read_scope
    from opencrab.stores import _pg_data_dir

    def check(call, advice, *, show_pack=False):
        try:
            call()
        except RuntimeError as exc:
            text = db_errors.redacted_traceback(exc)
            assert advice in text and (_MARKER in text) == show_pack
            if not show_pack:
                assert type(exc) is RuntimeError
        else:
            raise AssertionError("시작 거부가 사라졌다.")

    with patch.dict("os.environ", LOCALCRAB_MCP_TOKEN=_MARKER):
        check(auth.refuse_stale_shared_secret_env, "LOCALCRAB_MCP_TOKEN")
    sql = MagicMock()
    connection = sql._engine.connect.return_value.__enter__.return_value
    connection.execute.return_value.fetchall.return_value = []
    graph = Mock(available=True)
    graph.list_pack_ids.return_value = {_MARKER}
    check(lambda: read_scope.assert_registry_covers_graph(sql, graph), "opencrab packs register", show_pack=True)
    assert "claim-data-dir" in db_errors.redacted_chain_text(_pg_data_dir.DataDirMismatchError())
    exc = _pg_data_dir.DataDirFileError(PermissionError(errno.EACCES, _MARKER))
    assert "data-dir-id" in db_errors.redacted_chain_text(exc)
    assert _MARKER not in db_errors.redacted_chain_text(exc)


def test_loader_receipt_summary():
    """끝점 조회 안내만 가리고 저장소의 형과 고정 조치는 남긴다."""
    from opencrab.pack.load import _failure_text

    text = _failure_text([
        ("graph", f"unavailable (endpoint type lookup failed: {_MARKER})"),
        ("docs", "error: MissingStoreFileError: Restore from backup."),
        ("audit", "error: RuntimeError"),
        ("vector", "error: rolled back"),
    ])
    assert _MARKER not in text
    assert "graph: endpoint_lookup_failed" in text and "audit: error: RuntimeError" in text
    assert "docs: error: MissingStoreFileError: Restore from backup." in text
    assert "vector: error: rolled back" in text


def test_update_billing_summary():
    """노드 수정도 과금 오류의 기록용 요약을 쓴다."""
    from opencrab.mcp.tools import graph

    result = {"space": "concept", "node_type": "Entity", "stores": {"graph": "ok"}}
    ctx = {"builder": Mock(), "billing": Mock(), "hybrid": Mock()}
    ctx["builder"].update_node_properties.return_value = result
    ctx["billing"].on_node_write.return_value = {"ok": False, "error": _MARKER, "error_summary": "TimeoutError"}
    with (
        patch("opencrab.mcp.tools._get_context", return_value=ctx),
        patch("opencrab.auth.current_principal"),
        _output(graph.logger.name) as stream,
    ):
        assert graph.ontology_update_node("row") == result
    assert "TimeoutError" in stream.getvalue() and _MARKER not in stream.getvalue()


def test_loader_refusals():
    """한 건씩 처리하는 갈래도 소유 거부와 메타데이터 손상을 구별한다."""
    from opencrab.pack import load

    docs = Mock()
    docs.foreign_node_ids.return_value = {"row"}
    vector = Mock()
    vector.get_by_id.return_value = {"property_decode_error": True}
    with _output(load.log.name) as stream:
        for run in (lambda: load._filter_chunk_owners(docs, "p", ["row"]), lambda: load._vector_reader(vector)("row")):
            try:
                run()
            except Exception as exc:
                load.log.warning("chunk: %s", exc)
    assert "another pack owns this id" in stream.getvalue()
    assert "stored vector metadata cannot be decoded" in stream.getvalue()

    from opencrab.stores import _vector_base

    try:
        _vector_base.reject_foreign_slot_writes(["row"], [{"pack_id": "p"}], {"row": "q"})
    except ValueError as exc:
        assert "different pack" in db_errors.redacted_chain_text(exc)
    else:
        raise AssertionError("다른 팩의 벡터를 덮어썼다.")
    changed = _vector_base.slot_owner_changed("row")
    changed.__cause__ = sqlite3.IntegrityError(_MARKER)
    text = db_errors.redacted_chain_text(changed)
    assert "changed attribution" in text and _MARKER not in text


def test_package_chain():
    """모든 고리의 형과 발생 위치를 확인한다. 숨긴 문맥도 검사한다."""
    from opencrab.observability.error_origin import OperatorActionError, with_log_reason

    def inside(error):
        try:
            exec(compile("raise error from None", db_errors.__file__, "exec"), {"error": error})
        except Exception as exc:
            return exc

    def summary(error):
        text = db_errors.redacted_chain_text(error)
        trace = db_errors.redacted_traceback(error)
        assert trace.endswith(f"Redacted exception chain: {text}")
        assert _MARKER not in trace
        return text

    class ForeignError(RuntimeError):
        pass

    class BrokenRuntimeError(_BrokenError):
        __module__ = "opencrab.sample"

    inner = inside(RuntimeError("first\n  reason"))
    outer = inside(RuntimeError("second"))
    outer.__cause__ = inner
    assert summary(outer) == "RuntimeError second <- RuntimeError first reason"
    with patch.object(db_errors, "raised_in_package", wraps=db_errors.raised_in_package) as origin:
        logging.getLogger("sample.chain").warning("%s %s", outer, outer, exc_info=outer)
        assert origin.call_count == 2
    assert summary(inside(RuntimeError("a" * 2000))) == "RuntimeError " + "a" * 2000
    assert summary(inside(RuntimeError("a" * 2001))) == "RuntimeError " + "a" * 2000 + "..."
    wrapped = inside(RuntimeError(f"wrapped {_MARKER}"))
    wrapped.__cause__ = with_log_reason(inside(RuntimeError(_MARKER)), "reason")
    assert summary(wrapped) == "RuntimeError <- RuntimeError reason"
    assert summary(inside(BrokenRuntimeError())) == "BrokenRuntimeError"

    class MixedError(RuntimeError, ValueError):
        __module__ = "opencrab.sample"

    for kind in (ValueError, TypeError, LookupError, ForeignError, MixedError):
        assert summary(inside(kind(_MARKER))) == kind.__name__
    try:
        raise RuntimeError(_MARKER)
    except RuntimeError as outside:
        assert summary(outside) == "RuntimeError"
        wrapped = inside(RuntimeError(_MARKER))
        assert wrapped.__suppress_context__
        assert summary(wrapped) == "RuntimeError <- RuntimeError"
    inner.__cause__ = OSError(_MARKER)
    assert summary(outer) == "RuntimeError <- RuntimeError <- OSError"
    for other in (ValueError(_MARKER), ExceptionGroup(_MARKER, [ValueError(_MARKER)])):
        wrapped = inside(RuntimeError(_MARKER))
        wrapped.orig = other
        assert _MARKER not in summary(wrapped)
    wrapped = inside(RuntimeError(_MARKER))
    wrapped.__cause__ = OperatorActionError("Restore\n now.")
    assert summary(wrapped) == "RuntimeError <- OperatorActionError Restore now."


def test_diagnostic_names():
    """드라이버가 아닌 예외의 diag와 SSL 번호를 다른 체계의 이름으로 적지 않는다."""
    error = RuntimeError(_MARKER)
    error.diag = SimpleNamespace(sqlstate=_MARKER)
    assert db_errors.safe_error_text(error) == "RuntimeError"
    tls = ssl.SSLError(1, _MARKER)
    tls.reason = "CERTIFICATE_VERIFY_FAILED"
    assert db_errors.redacted_chain_text(tls) == "SSLError [CERTIFICATE_VERIFY_FAILED]"
    assert db_errors.redacted_chain_text(ssl.SSLError(1, _MARKER)) == "SSLError"


def test_large_group():
    group = ExceptionGroup("group", [ValueError(_MARKER) for _ in range(600)])
    text = db_errors.redacted_traceback(group)
    assert text.count("<exception chain truncated>") == 1
    assert text.count("sub-exception ") == db_errors._MAX_CHAIN - 1
    assert _MARKER not in text


def test_config_refusals():
    """설정 검증이 예외를 감싸도 조치만 남긴다."""
    from opencrab.config import Settings
    from opencrab.mcp import protocol
    from opencrab.stores import _pg_url, factory

    cfg = Settings(STORAGE_MODE="sqlite", SINGLE_SQLITE_FILE="", VECTOR_BACKEND="sqlite-vec", VECTOR_ANN="typo")
    for call, advice in (
        (lambda: protocol.parse_enabled_versions(_MARKER), "this build supports"),
        (lambda: protocol.parse_allowed_origins(_MARKER), "bare http(s) origin"),
        (lambda: _pg_url._parse(_MARKER), "database URL could not be parsed"),
        (lambda: Settings(VECTOR_BACKEND="chroma"), "Leave VECTOR_BACKEND empty"),
        (lambda: Settings(VECTOR_BACKEND=_MARKER), "pgvector"),
        (lambda: Settings(EMBED_DIM=_MARKER), "EMBED_DIM: Input should be a valid integer"),
        (lambda: factory.make_vector_store(cfg), "binary"),
        (lambda: factory._single_mode_checks(cfg.model_copy(update={"vector_backend": "pgvector"})), "requires the sqlite-vec"),
    ):
        try:
            call()
        except (ValueError, RuntimeError) as exc:
            text = db_errors.redacted_traceback(exc)
            assert advice in text and _MARKER not in text
        else:
            raise AssertionError("잘못된 설정을 허용했다.")


def test_first_tool_vector_dimension():
    """첫 도구 호출의 기록에 설정과 표의 차원을 남긴다. 응답은 형 이름만 쓴다."""
    from opencrab.auth import Principal, principal_scope
    from opencrab.mcp import tools
    from opencrab.mcp.server import MCPServer
    from opencrab.stores import factory
    from opencrab.stores.sqlite_vec_store import SqliteVecStore

    def mismatch(settings):
        sql = "CREATE VIRTUAL TABLE sample USING vec0(embedding float[8])"
        conn = Mock()
        conn.execute.side_effect = [[("sample", "table", sql)], [("sample", sql)]]
        SqliteVecStore._check_existing_table(SimpleNamespace(_table="sample", _dim=16, _shared=None), conn)

    with (
        principal_scope(Principal("sample", True, False)),
        patch.object(tools, "_context", {}),
        patch("opencrab.config.get_settings"),
        patch.object(factory, "make_graph_store"),
        patch.object(factory, "make_vector_store", mismatch),
        _output("opencrab") as stream,
    ):
        result = MCPServer().handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "ontology_impact", "arguments": {"node_id": "sample"}},
        })
    assert "VectorTableMismatchError" in str(result) and "EMBED_DIM" not in str(result)
    assert "EMBED_DIM=16" in stream.getvalue() and "sample(차원 8)" in stream.getvalue()


def test_ann_reasons(tmp_path):
    """DB의 정수 변환 오류와 파일 검사 사유를 구별한다."""
    from opencrab.stores import sqlite_vec_store as vec

    store = object.__new__(vec.SqliteVecStore)
    store._db_path = str(tmp_path / "sample.db")
    Path(store._db_path).touch()
    store._table, store._dim, store._has_bit_column = "sample", 8, True
    store._ann_file_path = lambda: str(tmp_path / "sample.ann")
    store._rowids_autoincrement = store._ann_bit_layout_ok = lambda conn: True
    with (
        closing(sqlite3.connect(":memory:")) as conn,
        patch.object(vec.SqliteVecStore, "_conn", conn),
        patch.object(vec, "remove_stale_tmp"),
        patch.object(vec, "discard_ann_file", return_value=True) as discard,
        _output(vec.logger.name) as stream,
    ):
        conn.execute("CREATE TABLE sample_rowids(id INTEGER PRIMARY KEY AUTOINCREMENT)")
        conn.execute("INSERT INTO sample_rowids DEFAULT VALUES")
        conn.execute("UPDATE sqlite_sequence SET seq=?", (_MARKER,))
        saved = vec.AnnLineage(1, 1, 1)
        with (
            patch.object(vec, "ann_file_lineage", return_value=saved),
            patch.object(vec, "open_ann_file", lambda path, dim, check: check(saved)),
        ):
            store._discard_foreign_ann_file()
            assert store._load_ann_cache() is None
        Path(store._ann_file_path()).touch()
        store._discard_foreign_ann_file()
        assert store._load_ann_cache() is None
    assert discard.call_count == 4 and _MARKER not in stream.getvalue()
    assert stream.getvalue().count("reason=ValueError") == stream.getvalue().count("reason=short_header") == 2


def test_vault_warning():
    from scripts import import_obsidian_vault as vault

    receipt = {"stores": {"graph": f"unavailable (endpoint type lookup failed: {_MARKER})"}}
    with _output(vault.logger.name) as stream:
        assert not vault._WriteTally("edge").record(receipt, "sample")
    assert "graph: endpoint_lookup_failed" in stream.getvalue() and _MARKER not in stream.getvalue()


def test_close_thread():
    from opencrab.mcp import http_app

    with (
        patch.object(threading, "excepthook") as hook,
        patch.object(http_app, "_close_mcp_stores", side_effect=OSError(errno.EIO, _MARKER)),
        _output(http_app.logger.name) as stream,
    ):
        asyncio.run(http_app._close_after_last_call())
    assert not hook.called
    assert "OSError [EIO]" in stream.getvalue() and _MARKER not in stream.getvalue()


def test_broken_graph_error():
    from opencrab.ontology import builder

    graph = Mock(available=True)
    graph.upsert_node.side_effect = _BrokenError()
    writer = builder.OntologyBuilder(graph, None, None)
    with patch.object(writer, "_graph_holds_node", return_value=False), _output(builder.logger.name) as stream:
        result = writer._write_node_legs(
            None, "resource", "Document", "item", {}, "", pack_id="p", pack_row={}, pack_anchor=False,
            write_vector=False, _vector_hold=None, _patch=False, _expected_current_digest=None, _atomic_inner=False,
            _precomputed_vector=None, _loader_write=False, _row_audit=False, _audit_details=None,
        )
    assert result["stores"]["graph"] == "error: _BrokenError"
    assert "_BrokenError" in stream.getvalue() and _MARKER not in stream.getvalue()


def test_external_details():
    """CLI의 표준 오류와 저장된 색인 형식은 원래 예외에만 남긴다."""
    from opencrab.ontology.extractor import LLMExtractor
    from opencrab.stores import _node_bm25_sqlite as index

    with patch("subprocess.run", return_value=SimpleNamespace(returncode=7, stderr=_MARKER)):
        for call, reason in (
            (lambda: LLMExtractor._call_llm(SimpleNamespace(backend="cli"), "sample"), "claude CLI exited 7"),
            (lambda: index._require_format({"format": _MARKER}), "BM25 index format"),
        ):
            try:
                call()
            except RuntimeError as exc:
                assert _MARKER in str(exc)
                text = db_errors.redacted_traceback(exc)
                assert reason in text and _MARKER not in text
            else:
                raise AssertionError("외부 오류가 사라졌다.")


def test_saved_diagnostics(tmp_path):
    """파일과 DB에서 읽은 검사 결과를 예외에 옮겨도 기록에는 검사 단계만 남긴다."""
    from opencrab.pack import jsonl_io
    from opencrab.stores import backup, single_create, single_merge

    path = tmp_path / "sample.jsonl"
    path.touch()
    jsonl_io._seal_path(path).write_text(f'{{"files": ["{_MARKER}"]}}', encoding="utf-8")
    (tmp_path / backup.MANIFEST_NAME).write_text(f'{{"format": "{_MARKER}"}}', encoding="utf-8")
    with (
        patch.object(single_merge, "plan", return_value={"collisions": []}),
        patch.object(single_merge, "refuse_missing_source_tables"),
        patch.object(single_merge, "merge", return_value={"partial": "sample"}),
        patch.object(single_merge, "verify", return_value={"ok": False, "quick_check": [_MARKER]}),
        patch.object(sqlite3, "connect") as connect,
    ):
        connect.return_value.execute.return_value.fetchone.return_value = (_MARKER,)
        for call, reason in (
            (lambda: jsonl_io.shard_paths(path), "seal_jsonl"),
            (lambda: backup.verify_sqlite(path), "failed integrity_check"),
            (lambda: backup._readonly_integrity(path), "failed integrity_check"),
            (lambda: backup.verify_backup_set(tmp_path), "unsupported format"),
            (lambda: single_create.merge_files(tmp_path, tmp_path, [], vectors=False), "differs from its sources"),
        ):
            try:
                call()
            except RuntimeError as exc:
                assert _MARKER in str(exc)
                text = db_errors.redacted_chain_text(exc)
                assert reason in text and _MARKER not in text
            else:
                raise AssertionError("검사 실패를 허용했다.")
