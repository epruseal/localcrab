"""
Store factory — returns the right backend based on STORAGE_MODE setting.

Usage:
    from opencrab.stores.factory import make_graph_store, make_vector_store, ...
    graph  = make_graph_store(settings)
    vector = make_vector_store(settings)
    docs   = make_doc_store(settings)
    sql    = make_sql_store(settings)
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from opencrab.observability.error_origin import OperatorActionError, with_log_reason
from opencrab.observability.stderr import write_stderr
from opencrab.stores._data_folder import (
    refuse_folder_without_user,
    refuse_missing_registry,
    refuse_missing_store_files,
)
from opencrab.stores._embedding_utils import kure_version
from opencrab.stores._legacy_data import (
    _present,
    legacy_data_present,
    refuse_empty_store_files,
    refuse_empty_vector_table,
    refuse_unmigrated_graph,
    warn_unread_json_documents,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from opencrab.config import Settings
    from opencrab.stores._graph_protocol import GraphStore

logger = logging.getLogger(__name__)


@lru_cache(maxsize=8)
def _get_pg_engine(url: str) -> Any:
    """PG-unified(storage_mode=="pg") 모드에서 4스토어(sql/vector/doc/graph)가
    공유할 SQLAlchemy 엔진을 URL당 1회만 생성해 캐시한다(단일 커넥션 풀).

    lru_cache 를 쓰는 이유: make_graph_store/make_vector_store/make_doc_store/
    make_sql_store 는 기존 시그니처(settings 단일 인자)를 그대로 유지해야 하므로
    프로세스 전역 상태를 팩토리 함수 사이에서 명시적으로 전달할 방법이 없다.
    URL 을 캐시 키로 쓰면 같은 POSTGRES_URL 로 호출되는 모든 make_* 가 같은
    Engine 인스턴스를 받는다(다른 URL 이면 별도 엔진 — 테스트에서 여러 DSN을
    쓰는 경우에도 안전). 프로세스 수명 동안 유지되며, 각 스토어는
    dsn_or_engine 이 Engine 인스턴스이면 close() 에서 dispose 하지 않는다
    (owns_engine=False — 다른 스토어가 계속 쓰는 풀을 끊지 않기 위함).

    ``hide_parameters=True``(#888): 예외 문장과 INFO 로그에 바인드 매개변수를 싣지 않는다. 포괄 처리기가
    예외를 로그에 남겨도 입력 원문과 팩 내용이 매개변수로 남지 않는다.
    """
    from sqlalchemy import create_engine

    from opencrab.stores._pg_url import normalize_pg_url, pg_connect_args

    return create_engine(normalize_pg_url(url), pool_pre_ping=True, hide_parameters=True,
                         connect_args=pg_connect_args(url))


# 단일 SQLite 모드(#671). 경로별 공유 파일 등록부이며 모듈 잠금이 지킨다. 닫힌 객체는 남겨 두고
# 다음 호출이 새 객체로 바꾼다. 소유자 없는 객체는 호출 쪽이 닫는다(_build_on_single_file).
#
# 이 잠금은 등록부 조회와 열기(_open_single_file), 훅을 등록하는 저장소 생성 전체(_build_on_single_file),
# billing 결속 조회(make_billing_sql_store)를 지킨다. 새 잠금 객체를 만들지 않고 이 잠금으로 같은 공유
# 파일 위의 저장소 생성을 한 번에 하나씩 직렬화한다. 잠금을 쥔 채 기다릴 수 있는 방향은 아래와 같다.
#   1. 이 잠금 -> shared.lock: 저장소 생성자의 acquire와 생성 실패 정리.
#   2. 이 잠금 -> write.lock: create_tables=True 생성자의 DDL.
#   3. write.lock -> shared.lock: 쓰기 단위(write_lock은 활성 단위 안에서 들어갈 수 없다).
#   4. write.lock -> 이 잠금: 쓰기 도구의 첫 호출이 write.lock 안에서 컨텍스트를 만들 때.
#   5. 이 잠금 -> 수명 잠금 flock: 새 공유 파일을 열 때 최대 WRITE_LOCK_TIMEOUT(기본 120초).
#   6. shared.lock -> 이 잠금: 금지한다. 작업 단위 안의 생성은 이 잠금을 잡기 전에 _refuse_inside_unit이
#      거부한다. 1번과 맞물리면 시간 제한 없는 교착이 된다.
# 임시 소유자는 이 잠금 안에서 conns_lock만 잡아 등록한다. 마지막 해제와 등록을 같은 잠금으로 가른다.
# hold_single_file의 실제 acquire는 이 잠금 밖이므로 쓰기 단위 대기가 레지스트리 조회를 막지 않는다.
_SINGLE_FILES: dict[str, Any] = {}
_SINGLE_FILES_LOCK = threading.RLock()


def _refuse_inside_unit() -> None:
    """작업 단위(shared.lock을 쥔 구간) 안의 저장소 생성을 거부한다.

    write_lock과 billing 잠금이 이미 같은 방식으로 거부한다. 이 거부는 _SINGLE_FILES_LOCK을 잡기 전에
    일어나야 한다. 단위를 쥔 스레드가 이 잠금을 기다리면 위 6번 관계가 서기 때문이다.
    """
    from opencrab.stores._single_file import sqlite_unit_active

    if sqlite_unit_active():
        raise RuntimeError("single SQLite store construction cannot enter an active unit of work")


def _single_path(settings: Settings) -> str:
    """단일 파일의 경로. 등록부의 열쇠이므로 같은 파일을 늘 같은 글로 적는다.

    ``root//single.db``가 다른 열쇠가 되면 한 파일의 공유 객체가 둘이 된다. 그 하나를 닫을 때 다른 하나의 잠금이
    풀린다(#1219). 폴더의 다른 표기는 ``_single_mode_checks``가 거부한다.
    """
    return os.path.join(*os.path.split(settings.single_sqlite_file))


def _single_mode_checks(settings: Settings) -> str:
    """단일 모드 설정을 검사하고 single.db 경로를 돌려준다. 파일을 만지기 전에 거부한다."""
    if settings.storage_mode != "sqlite":
        raise RuntimeError("single SQLite requires STORAGE_MODE=sqlite")
    if settings.vector_backend_resolved != "sqlite-vec":
        raise RuntimeError("single SQLite requires the sqlite-vec vector backend")
    path = _single_path(settings)
    message = "single SQLite requires LOCAL_DATA_DIR to be the database directory"
    if not os.path.isabs(path):
        raise RuntimeError(message)
    root = os.path.dirname(path)
    # MCP 쓰기 잠금은 환경변수 LOCAL_DATA_DIR을 우선하고 저장소 쓰기 잠금은 DB 디렉터리를 쓴다.
    # 둘이 갈라지면 write.lock이 서로 다른 파일이 되므로 둘 다 root와 같아야 한다.
    if os.path.realpath(settings.local_data_dir) != root:
        raise RuntimeError(message)
    # 폴더를 인자로 받은 명령은 그 폴더의 잠금을 직접 잡으므로 환경변수와 달라도 된다(#973).
    env_dir = "" if getattr(settings, "folder_given", False) else os.environ.get("LOCAL_DATA_DIR")
    if env_dir:
        from opencrab.config import expand_user_path

        if os.path.realpath(expand_user_path(env_dir)) != root:
            raise RuntimeError(message)
    return path


def _open_single_file(path: str, owner: object | None = None) -> Any:
    """열린 공유 객체를 돌려준다. owner가 있으면 반환 전에 임시 소유자로 등록한다.

    원본 표가 없어진 DB는 거부한다(#954). 저장소를 만들면 빈 표가 유실을 가린다. 열린 객체를 다시 쓸 때도
    그 사이에 표가 없어졌을 수 있으므로 매번 확인한다. 거부해도 다른 소유자가 쓰는 객체는 닫지 않는다.
    """
    from opencrab.stores._single_file import SharedSqliteFile

    _refuse_inside_unit()
    with _SINGLE_FILES_LOCK:
        shared = _SINGLE_FILES.get(path)
        if shared is None or not (shared.reserve(owner) if owner is not None else not shared._closed):
            shared = SharedSqliteFile(path, checked=True)
            try:
                root = os.path.dirname(path)
                root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    shared.validate_binding(root, root_fd, root_fd, "ledger.json", "manifest.json", "marker.json")
                finally:
                    os.close(root_fd)
            except BaseException:
                shared.close()
                raise
            if owner is not None:
                shared.reserve(owner)
            _SINGLE_FILES[path] = shared
    # 등록부 잠금 밖이다. 거부할 때 공유 락을 기다려도 다른 열기를 막지 않는다. 등록한 소유자가 객체를 열어 둔다.
    try:
        shared.require_source_tables()
    except BaseException:
        shared.release(owner)
        _close_if_unowned(shared)
        raise
    return shared


def _close_if_unowned(shared: Any) -> None:
    """소유자가 없는 공유 객체를 닫아 수명 잠금을 푼다."""
    with shared.lock:
        if not shared._users and not shared._closed:
            shared.close()


@contextlib.contextmanager
def _reserved_single_file(path: str) -> Iterator[Any]:
    """객체 선택부터 호출 종료까지 임시 소유자로 공유 파일 수명을 지킨다."""
    owner = object()
    shared = _open_single_file(path, owner)
    try:
        yield shared
    finally:
        shared.release(owner)


def _build_on_single_file(shared: Any, build: Any) -> Any:
    """저장소를 만든다. 생성이 실패하고 소유자가 없으면 공유 객체를 닫아 수명 잠금을 푼다.

    훅을 등록하는 생성은 _SINGLE_FILES_LOCK 안에서 한 번에 하나씩 일어난다(같은 공유 파일에 두 스레드가
    동시에 훅을 거는 일을 막는다). 작업 단위 안의 호출은 호출자가 이 잠금 앞에서 이미 거부했다.
    """
    with _SINGLE_FILES_LOCK:
        try:
            return build()
        except BaseException:
            _close_if_unowned(shared)
            raise


def _refuse_new_root(settings: Settings, store: Any) -> Any:
    """저장소를 여는 동안 폴더가 단일 파일이 되었으면 닫고 거부한다(#973). 아니면 그대로 돌려준다.

    생성자는 이 거부를 비가용으로 바꾼다. 여기서 이유를 알린다. 벡터 파일이 폴더 밖에 있으면 생성자가 보지 못한다.
    """
    from opencrab.stores._single_file import UnreadableFolderError, reject_single_root

    try:
        reject_single_root(settings.local_data_dir)
    except UnreadableFolderError:
        pass  # 볼 수 없는 폴더의 저장소는 비가용이다(#700).
    except BaseException:
        store.close()
        raise
    return store


def _path_to_open(path: str, create: bool) -> str:
    """다섯 파일의 저장소가 열 경로. SQLite는 없는 파일을 만들며 열므로 미리보기는 메모리의 DB로 대신한다(#1455)."""
    return path if create or _present(os.path.realpath(path)) else ":memory:"


def make_graph_store(settings: Settings, *, create: bool = True) -> Any:
    """Return PGGraphStore (pg) or LocalGraphStore (sqlite).

    ``create=False``는 SQLite에서 파일에 쓰지 않고 연다(#1455). pg에서는 뜻이 없다.

    서버의 시작 경로는 모두 이 함수를 지난다. 그래서 지운 백엔드의 데이터만 남은 폴더를
    여기서 거부한다(#773).
    """
    if getattr(settings, "single_sqlite_file", ""):
        from opencrab.stores.local_graph_store import LocalGraphStore

        path = _single_mode_checks(settings)
        refuse_empty_store_files(settings)
        with _reserved_single_file(path) as shared:
            return _build_on_single_file(shared, lambda: LocalGraphStore(db_path=path, shared=shared, create=create))
    refuse_empty_store_files(settings)
    refuse_missing_store_files(settings)
    refuse_empty_vector_table(settings, make_vector_store)
    if settings.storage_mode == "pg":
        from opencrab.stores.pg_graph_store import PGGraphStore

        graph: Any = PGGraphStore(_get_pg_engine(settings.postgres_url))
    else:
        from opencrab.stores.local_graph_store import LocalGraphStore

        path = _path_to_open(os.path.join(settings.local_data_dir, "graph.db"), create)
        graph = _refuse_new_root(settings, LocalGraphStore(db_path=path, create=create))
    try:
        refuse_unmigrated_graph(settings, graph)
    except BaseException:
        graph.close()
        raise
    return graph


def refuse_unmigrated_setup(settings: Settings) -> None:
    """로컬 사용자를 만들거나 만들라고 안내하기 전에 시작 검사를 먼저 한다(#773).

    안내대로 ``opencrab init``을 실행하면 옮기지 않은 옛 데이터 옆에 빈 저장소가 생긴다. 옛 데이터가
    없으면 저장소를 열지 않는다. 단일 파일 배치는 사용자를 만들지 않으므로 대상이 아니다. 로컬 SQLite는
    파일을 읽기만 해서 답하므로 이 검사가 잠금 파일을 남기지 않는다. 단일 root는 먼저 거부한다. 그 폴더에도
    ``opencrab init``을 권하지 않는다.
    """
    if settings.single_sqlite_file:
        return
    if settings.is_local:
        from opencrab.stores._single_file import reject_single_root

        reject_single_root(settings.local_data_dir)
    if not legacy_data_present(settings):
        return
    if settings.is_local:
        refuse_empty_store_files(settings)
        refuse_empty_vector_table(settings, make_vector_store)
    else:
        make_graph_store(settings).close()


def refuse_unready_folder(settings: Settings, *, need_user: bool = True) -> None:
    """덜 갖춰진 데이터 폴더로 시작하지 않는다. 저장소를 하나라도 열기 전에 부른다(#973).

    순서가 안내를 정한다. 단일 root, 옛 데이터, 없어진 파일이 있는 폴더에 ``opencrab init``부터 권하지 않는다.
    ``need_user=False``는 사용자를 만들거나 만들라고 안내하기 직전과, 사용자 없이도 도는 진단 명령이 쓴다.
    """
    refuse_unmigrated_setup(settings)
    refuse_missing_registry(settings)
    refuse_missing_store_files(settings, at_start=True)
    if need_user:
        refuse_folder_without_user(settings)


def storage_notice(settings: Settings, graph: GraphStore | None) -> str:
    """설정, 벡터 파일의 유무와 이미 연 그래프의 판정을 본다. init은 그래프를 열지 않는다."""
    from opencrab.stores._single_layout import platform_supports_single_file

    windows = not platform_supports_single_file()
    ending: list[str] = []
    steps: list[str] = []

    def message() -> str:
        if not ending:
            return ""
        return f"3.0.0에서 {', '.join(ending)} 지원이 끝나므로 {'하고 '.join(steps)}하세요."

    if windows:
        ending.append("Windows 직접 실행")
        steps.append("WSL의 Linux 등 다른 OS로 실행 환경을 이전")
    if graph is not None:
        try:
            state = graph.graph_schema_state()
        except Exception:  # 판정을 못 해도 시작과 진단을 계속한다.
            return message()
        if state == "legacy":
            ending.append("복합 키 그래프")
            if settings.single_sqlite_file:
                steps.append("docs/migrations.md 5절에 따라 새 폴더에 단일 파일을 다시 준비")
                return message()
            steps.append(f"'python scripts/migrate_graph_identity.py --backend {settings.storage_mode}'로 그래프 이관을 계획")
        elif state != "target":
            return message()

    if settings.single_sqlite_file:
        return message()
    if settings.is_local:
        mixed = settings.vector_backend_resolved == "pgvector"
        ending.append("다섯 파일 배치" + ("(SQLite와 pgvector)" if mixed else ""))
        if mixed:
            steps.append("docs/migrations.md 7절에 따라 'python scripts/migrate_sqlite_to_pg.py --only sql --dry-run'으로 "
                         "새 PostgreSQL 이관과 팩 재적재를 준비")
        else:
            move = "데이터 폴더를 그쪽으로 옮긴 뒤 " if windows else ""
            steps.append(move + "하드 링크를 지원하는 파일 시스템에서 'opencrab storage import'로 단일 파일 이관을 확인")
    elif settings.vector_backend_resolved == "sqlite-vec":
        ending.append("PostgreSQL과 sqlite-vec 조합")
        if os.path.isfile(os.path.join(settings.local_data_dir, settings.vector_db_file)):
            steps.append("'python scripts/migrate_sqlite_to_pg.py --only vector --dry-run'으로 pgvector 이관을 확인")
        else:
            steps.append("벡터를 쓴 적이 없으면 VECTOR_BACKEND=pgvector로 바꾸고, 있던 파일이 없어졌으면 백업부터 확인")

    return message()


def warn_storage(settings: Settings, graph: GraphStore | None, *, log: logging.Logger | None = None) -> None:
    """시작마다 한 번만 알린다. stdio의 표준 출력은 JSON-RPC가 쓴다."""
    try:
        line = storage_notice(settings, graph)
        if not line:
            return
        if log is None:
            write_stderr(line)
        else:
            log.warning(line)
    except Exception:
        pass  # 기록 실패로 시작을 막지 않는다.


def embedding_fallback_off(settings: Settings) -> str:
    """로컬 폴백이 꺼지는 설정이면 그 까닭이다. 서버가 시작할 때 한 줄로 알린다(#1241). 켜지면 빈 글이다."""
    if not settings.openai_api_bases:
        return ""  # 로컬 모델이 주된 길이다. 쓸 수 없으면 ``refuse_unready_local_model``이 시작을 막는다(#1443).
    if kure_version(settings.openai_embed_model) == 1 or os.path.exists(settings.local_gguf_path):
        return ""
    return ("임베딩 폴백이 꺼져 있다: OPENAI_EMBED_MODEL의 이름이 KURE-v1을 가리키지 않고 LOCAL_GGUF_PATH에 파일이 없다. "
            "원격 임베딩 서버가 모두 멈추면 임베딩도 실패한다")


class LocalModelNotReadyError(OperatorActionError):
    """원격 임베딩 서버가 없는 설정인데 로컬 모델을 쓸 수 없다(#1443)."""


_NOT_READY = {
    "local_model_mismatch": "OPENAI_EMBED_MODEL의 이름이 KURE-v1을 가리키지 않고 LOCAL_GGUF_PATH에 파일이 없다",
    "llama_cpp_missing": "llama-cpp-python을 불러오지 못했다",
    "huggingface_hub_missing": "모델 파일이 없고 그것을 받을 huggingface_hub도 없다",
    "download_failed": "KURE-v1을 내려받지 못했다",
    "not_gguf": "모델 파일이 온전한 GGUF가 아니다",
    "wrong_dim": "모델의 차원이 EMBED_DIM과 다르다",
}


def refuse_unready_local_model(settings: Settings) -> None:
    """원격이 없는 설정에서 로컬 모델을 쓸 수 없으면 시작하지 않는다(#1443). 어휘만 열어 보고 가중치는 올리지 않는다.

    파일이 없으면 여기서 내려받는다. 원격이 하나라도 있으면 아무것도 하지 않는다.
    """
    from opencrab.stores._embedding_utils import LocalModelUnavailableError

    if settings.openai_api_bases:
        return
    try:
        _local_model(settings).prepare()
    except LocalModelUnavailableError as exc:
        raise LocalModelNotReadyError(
            f"OPENAI_API_BASE가 비어 있어 로컬 모델로만 임베딩하는데 그 모델을 쓸 수 없다: {_NOT_READY[exc.log_reason]}. "
            "OPENAI_API_BASE에 임베딩 서버의 주소를 적거나, 로컬 모델을 준비한다. 로컬 모델은 pip install 'opencrab[gguf]'로 "
            "설치하고, LOCAL_GGUF_PATH에 GGUF 파일을 적거나 비워 두어 KURE-v1(약 635MB)을 받게 한다."
        ) from exc


def _local_model(settings: Settings) -> Any:
    from opencrab.stores import llamacpp_embedding

    idle = settings.local_gguf_idle_seconds
    if idle is None:
        idle = (llamacpp_embedding.IDLE_UNLOAD_SECONDS if settings.openai_api_bases
                else llamacpp_embedding.LOCAL_ONLY_IDLE_UNLOAD_SECONDS)
    return llamacpp_embedding.LlamaCppEmbeddingFunction(
        gguf_path=settings.local_gguf_path,
        dim=settings.embed_dim,
        idle_unload_seconds=idle,
        download=kure_version(settings.openai_embed_model) == 1,
    )


def _make_kure_embedding_function(settings: Settings) -> Any:
    """Assemble the KURE embedding function (primary=OpenAI 호환 서버(들) /
    fallback=로컬 GGUF). sqlite-vec와 pgvector가 같은 임베딩 경로를 쓴다. 임베딩은 벡터 스토어 백엔드와
    무관하게 동일하다.

    settings.openai_api_bases 가 콤마로 여러 URL 을 담고 있으면 엔드포인트별로
    OpenAIEmbeddingFunction 을 하나씩 만들어 리스트로 ResilientEmbeddingFunction
    에 전달한다 — 순서대로 시도되는 체인(첫 URL 이 죽어도 다음 URL 을 우선
    시도한 뒤에야 GGUF 폴백으로 내려간다). 단일 URL(기본값)이면 리스트 길이 1
    이라 기존 동작과 동일하다.

    local_gguf_path 가 비어있으면 llamacpp_embedding._ensure_local_gguf() 가
    KURE-v1-Q8_0 을 자동 다운로드. 모든 원격이 장애일 때 폴백으로 사용됨. openai_embed_model 이
    KURE-v1 이 아니면 내려받지 않고, local_gguf_path 의 파일이 있을 때만 폴백을 쓴다(#1241).
    openai_api_bases 가 비어 있으면 로컬 모델이 주된 길이다(#1443).
    """
    from opencrab.stores.openai_embedding import OpenAIEmbeddingFunction
    from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction

    primary_efs = [
        OpenAIEmbeddingFunction(
            api_base=api_base,
            model=settings.openai_embed_model,
            dim=settings.embed_dim,
            timeout=settings.openai_timeout,
            api_key=settings.openai_api_key,
        )
        for api_base in settings.openai_api_bases
    ]
    # 호출당 실패한 원격 시도 시간 상한: 시간 초과의 두 배(primary 둘이 모두
    # 시간 초과까지 가는 최악을 허용). 시간 초과가 양수가 아니면 예산을 끈다
    # (예산은 양수여야 한다). 근거: docs/issue-581-embed-backoff.md
    return ResilientEmbeddingFunction(
        primary=primary_efs,
        fallback=_local_model(settings),
        attempt_budget=(2 * settings.openai_timeout if settings.openai_timeout > 0 else None),
    )


def make_vector_store(settings: Settings, *, create: bool = True) -> Any:
    """벡터 스토어 백엔드를 VECTOR_BACKEND(resolved) 로 선택해 반환.

    VECTOR_BACKEND 명시 설정이 없으면 vector_backend_resolved 가 저장소 모드로
    고른다(sqlite는 "sqlite-vec", pg는 "pgvector").
      "sqlite-vec" : sqlite-vec(vec0). 앱이 KURE EF 로 직접 임베딩 후 INSERT.
                     다른 스토어와 같은 SQLite WAL 규율을 쓴다.
      "pgvector"   : pgvector(PostgreSQL 확장). STORAGE_MODE=pg 이면 sql/doc/graph
                     와 동일 공유 SQLAlchemy 엔진을 주입받는다. storage_mode!="pg"
                     여도 VECTOR_BACKEND=pgvector 를 명시하면 벡터만 PG 를 쓸 수
                     있다(벡터만 PG로 보내는 조합. 이 경우 postgres_url 로 자체 엔진 생성).

    설계: docs/vector-backends.md §2. 임베딩은 백엔드와 무관하게 동일.

    ``create=False``는 SQLite에서 파일에 쓰지 않고 연다(#1455). pgvector에서는 뜻이 없다.
    """
    single_path = _single_mode_checks(settings) if getattr(settings, "single_sqlite_file", "") else ""
    backend = settings.vector_backend_resolved

    if backend == "sqlite-vec":
        # VECTOR_ANN 유효성 검증: ""(off, 기본) / "binary"(2단계 양자화, docs/vector-backends.md §4.1)만 허용.
        # 잘못된 값은 막연한 런타임 오류 대신 기동 시 명확한 설정 오류로 안내.
        if settings.vector_ann not in ("", "binary"):
            choices = "(유효값: 미설정(off) 또는 'binary')"
            raise with_log_reason(
                ValueError(f"Unknown VECTOR_ANN: {settings.vector_ann!r} {choices}"), f"Unknown VECTOR_ANN {choices}"
            )
        from opencrab.stores.sqlite_vec_store import SqliteVecStore

        if single_path:
            with _reserved_single_file(single_path) as shared:
                def build() -> Any:
                    return SqliteVecStore(
                        db_path=single_path,
                        embedding_function=_make_kure_embedding_function(settings),
                        dim=settings.embed_dim,
                        collection_name=settings.vector_collection,
                        ann=settings.vector_ann,
                        ann_coarse_k=settings.vector_ann_coarse_k,
                        shared=shared,
                        guard_existing_table=True,
                        create=create,
                    )

                return _build_on_single_file(shared, build)

        from opencrab.stores._single_file import reject_single_root

        # 벡터 파일이 하위 폴더나 밖에 있으면 생성자의 검사가 데이터 폴더를 보지 못한다(#973).
        reject_single_root(settings.local_data_dir)
        refuse_missing_store_files(settings)
        db_path = _path_to_open(os.path.join(settings.local_data_dir, settings.vector_db_file), create)
        ef = _make_kure_embedding_function(settings)
        return _refuse_new_root(settings, SqliteVecStore(
            db_path=db_path,
            embedding_function=ef,
            dim=settings.embed_dim,
            collection_name=settings.vector_collection,
            ann=settings.vector_ann,
            ann_coarse_k=settings.vector_ann_coarse_k,
            guard_existing_table=True,
            create=create,
        ))

    if backend == "pgvector":
        from opencrab.stores.pg_vector_store import PgVectorStore

        # storage_mode=="pg" 이면 sql/doc/graph 와 동일 공유 엔진. 아니면
        # (VECTOR_BACKEND=pgvector 명시 + sqlite 모드 등) 벡터 전용 DSN 으로
        # PgVectorStore 가 자체 엔진을 생성한다(dsn_or_engine=str 경로).
        dsn_or_engine: Any = (
            _get_pg_engine(settings.postgres_url)
            if settings.storage_mode == "pg"
            else settings.postgres_url
        )
        ef = _make_kure_embedding_function(settings)
        return PgVectorStore(
            dsn_or_engine,
            embedding_function=ef,
            dim=settings.embed_dim,
            collection_name=settings.embed_collection,
            ef_search=settings.pg_ef_search,
        )

    raise with_log_reason(
        ValueError(f"Unknown VECTOR_BACKEND: {backend!r}"), "Unknown VECTOR_BACKEND. Use sqlite-vec or pgvector."
    )


def make_doc_store(settings: Settings, *, create: bool = True) -> Any:
    """Return LocalSQLDocStore (sqlite) or PgDocStore (pg).

    WHY db_path = LOCAL_DATA_DIR / "doc_store.db":
        Keeps the SQLite file in the same directory as graph.db and
        opencrab.db, so a single LOCAL_DATA_DIR backup captures all local
        state.  A fixed filename ("doc_store.db") makes the path predictable
        for operators and migration tooling.

    ``create=False``는 SQLite에서 빠진 표와 색인을 만들지 않고 연다(#942, #1455). pg에서는 뜻이 없다.
    """
    if getattr(settings, "single_sqlite_file", ""):
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        path = _single_mode_checks(settings)
        with _reserved_single_file(path) as shared:
            return _build_on_single_file(shared, lambda: LocalSQLDocStore(path, shared=shared, create=create))
    if settings.is_local:
        from pathlib import Path

        from opencrab.stores._sql_doc_base import DOC_STORE_SCHEMA
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        refuse_missing_store_files(settings)
        db_path = _path_to_open(str(Path(settings.local_data_dir) / "doc_store.db"), create)
        docs = _refuse_new_root(settings, LocalSQLDocStore(db_path, create=create))
        if not create:
            docs._stand_in_tables(docs._conn, DOC_STORE_SCHEMA)
        warn_unread_json_documents(settings, docs)
        return docs
    from opencrab.stores.pg_doc_store import PgDocStore

    return PgDocStore(_get_pg_engine(settings.postgres_url))


def make_sql_store(settings: Settings, *, create: bool = True) -> Any:
    """sqlite는 SQLite를 쓰고 pg는 공유 PostgreSQL 엔진을 쓴다.

    ``create=False``는 SQLite에서 빠진 표와 열을 만들지 않고 연다(#1455). 호출자가 파일이 있는지 먼저 본다.
    팩 등록부가 옛 판이면 거부한다. pg에서는 뜻이 없다.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from opencrab.stores.sql_store import SQLStore, sqlite_file_url

    if settings.storage_mode == "pg" and not getattr(settings, "single_sqlite_file", ""):
        return SQLStore(url=settings.postgres_url, engine=_get_pg_engine(settings.postgres_url))
    if getattr(settings, "single_sqlite_file", ""):
        path = _single_mode_checks(settings)
        with _reserved_single_file(path) as shared:
            store = _build_on_single_file(
                shared, lambda: SQLStore(url=sqlite_file_url(path), create_tables=create, shared=shared))
    else:
        store = SQLStore(url=settings.sqlite_url, create_tables=create)
    if create or not store.available:
        return store
    try:
        old = store.lacks_packs_columns()
    except SQLAlchemyError as exc:  # 잠겼거나 손상된 파일이다. 표를 만들며 열 때처럼 비가용으로 준다.
        logger.warning("SQL store unavailable (reason=registry_unreadable, exception=%s)", type(exc).__name__)
        store.close()
        return store
    if old:
        store.close()
        raise OperatorActionError(
            "The pack registry is empty or from an older version, and a preview does not change it. "
            "Run 'opencrab status' once to update the registry, then try again."
        )
    return store


@contextlib.contextmanager
def hold_single_file(settings: Settings) -> Iterator[Any]:
    """write.lock을 잡기 전에 단일 파일의 결속 결정을 끝내고 블록 동안 공유 객체를 연 채 둔다.

    write.lock을 쥔 스레드의 첫 공유 파일 열기는 수명 잠금 순서 위반으로 거부된다(assert_lifetime_lock_order).
    write.lock을 factory보다 먼저 잡는 진입(MCP 쓰기 도구, crabharness 적용)은 이 함수 아래에서 잠가
    첫 factory 호출이 이미 열린 공유 객체를 재사용하게 한다. 결속 검증이 실패하면 write.lock이 생기기
    전에 거부되므로 미승인 root에 새 파일이 남지 않는다. 블록에는 공유 객체를 준다. SINGLE_SQLITE_FILE이
    비어 있으면 아무것도 하지 않고 None을 준다.

    임시 소유자가 객체 선택부터 실제 acquire까지 수명을 지킨다. acquire는 레지스트리 잠금 밖에서
    실행한다. 블록이 끝나면 소유자를 풀고 마지막 소유자이면 공유 객체가 닫힌다.
    """
    if not getattr(settings, "single_sqlite_file", ""):
        yield None
        return
    path = _single_mode_checks(settings)
    with _reserved_single_file(path) as shared:
        owner = object()
        shared.acquire(owner, None)
    try:
        yield shared
    finally:
        shared.release(owner)


def make_auth_sql_store(settings: Settings) -> Any:
    """인증 조회용 SQL 저장소를 연다. 조회할 것이 없다고 확정되면 None을 돌려준다(비단일 모드만).

    인증 경로 셋(require_local_principal, maybe_bootstrap_on_empty, HTTP 토큰 조회)이 이 함수 하나를
    지난다. 모두 읽기만 하므로 create_tables=False로 연다. DDL을 돌리면 write.lock과 새 파일이 생긴다.

    단일 모드는 공유 파일 위에서 열고 결속 검증을 거친다. 열기 단계의 오류(RuntimeError, ValueError,
    OSError, sqlite3.Error)는 SingleFileUnavailableError로 바꿔 올린다. HTTP 조회가 이 예외를 503으로
    답하게 하려는 것이다. 비가용 저장소는 닫고 같은 예외를 올려, 호출자에게 공유 파일의 소유자가 새지
    않게 한다. 비단일 모드는 옛 규칙 그대로다. sqlite 모드는 opencrab.db가 파일로 없으면 None이다(연결이
    파일을 만들기 때문이다). 비가용 저장소는 그대로 돌려준다.
    """
    import sqlite3

    from opencrab.observability.db_errors import safe_error_text
    from opencrab.stores._single_file import SingleFileUnavailableError, sqlite_busy_or_locked
    from opencrab.stores.sql_store import SQLStore, sqlite_file_url

    if getattr(settings, "single_sqlite_file", ""):
        # 프로그램 오류는 아래 변환(503)에 가려지지 않게 변환 try 앞에서 거부한다.
        _refuse_inside_unit()
        try:
            path = _single_mode_checks(settings)
            with _reserved_single_file(path) as shared:
                store = _build_on_single_file(
                    shared, lambda: SQLStore(url=sqlite_file_url(path), create_tables=False, shared=shared)
                )
            if not getattr(store, "available", False):
                store.close()
                raise SingleFileUnavailableError("single SQLite store is not available")
            return store
        except SingleFileUnavailableError:
            raise
        except sqlite3.Error as exc:
            reason = "store-busy" if sqlite_busy_or_locked(exc) else "store-unavailable"
            # #906: 경고는 #713과 같이 식별자만 싣는다. 올리는 예외의 문장은 그대로 둔다. CLI가 이
            # 문장으로 단일 모드 안내를 보이고, HTTP는 `reason`만 쓴다.
            logger.warning("single SQLite auth store open failed (%s): %s", reason, safe_error_text(exc))
            raise SingleFileUnavailableError(str(exc), reason=reason) from exc
        except (RuntimeError, ValueError, OSError) as exc:
            reason = "store-busy" if isinstance(exc, TimeoutError) else "store-unavailable"
            logger.warning("single SQLite auth store open failed (%s): %s", reason, safe_error_text(exc))
            raise SingleFileUnavailableError(str(exc), reason=reason) from exc
    if settings.is_local:
        from pathlib import Path

        from opencrab.stores._single_file import reject_single_root

        reject_single_root(settings.local_data_dir)  # 살펴볼 수 없는 폴더를 이유 있게 거부한다(#700).
        if not Path(settings.local_data_dir, "opencrab.db").is_file():
            return None
        return SQLStore(url=settings.sqlite_url, create_tables=False)
    return SQLStore(url=settings.postgres_url, create_tables=False)


def make_billing_sql_store(settings: Settings, sql_store: Any) -> Any:
    """Return the SQLStore ``BillingHooks`` should use.

    issue #105: billing_events used to share `sql_store`'s file/engine with
    ontology_nodes/ontology_edges — tables written under
    the cross-process write.lock. SQLite's default (non-WAL) journal mode
    takes a whole-FILE write lock, so an unlocked billing insert could block
    behind, or lose to, an unrelated long write (e.g. bulk pack_ingest) for
    as long as that write took — see ``opencrab.billing.hooks``'s module
    docstring for the full analysis of why WAL and retry-with-backoff both
    fail to fix this and only file separation does.

    PG mode: `sql_store` is returned as-is. PostgreSQL uses row-level
    locking, not a whole-file lock, so this contention never existed there —
    no reason to open a second connection.

    Local (SQLite) mode: a new SQLStore on its own file, `billing.db`,
    next to graph.db/doc_store.db/opencrab.db in the same LOCAL_DATA_DIR
    (fixed filename, no env var — same convention as doc_store.db; nobody
    has asked to configure this path). It starts EMPTY — a pre-#105 install's
    old rows are deliberately left where they are, in opencrab.db's
    billing_events; see ``opencrab.billing.hooks``'s module docstring
    ("NO AUTOMATIC MIGRATION") for why an automatic copy was tried and
    reverted, and what to do if that history is ever needed. Built with
    `create_tables=False`: SQLStore normally also creates the generic
    ontology_nodes/ontology_edges/impact_records/lever_simulations/
    rebac_policies schema on connect, which billing.db has no use for
    (BillingHooks._ensure_tables() creates billing_events itself) and would
    otherwise sit there as 5 confusingly-empty tables in a file meant to
    hold exactly one.
    """
    if getattr(settings, "single_sqlite_file", ""):
        # 결속을 마친 열린 SQL 저장소가 아니면 billing 파일을 만들지 않는다. 호출 순서에 기대지 않는다.
        _refuse_inside_unit()  # _SINGLE_FILES_LOCK을 잡기 전이어야 한다.
        path = _single_path(settings)
        shared = getattr(sql_store, "shared_file", None)
        with _SINGLE_FILES_LOCK:
            bound = _SINGLE_FILES.get(path)
        if shared is None or shared is not bound or shared._closed:
            raise RuntimeError("single SQLite billing requires the bound SQL store")
        from opencrab.stores.sql_store import SQLStore, sqlite_file_url

        # billing.db는 root 안 파일이다. 공유 객체 없이 여는 이 한 호출만 root 검사를 건너뛴다(B11).
        return SQLStore(
            url=sqlite_file_url(f"{os.path.dirname(path)}/billing.db"), create_tables=False, allow_single_root=True
        )

    if settings.storage_mode == "pg":
        return sql_store

    from pathlib import Path

    from opencrab.stores.sql_store import SQLStore, sqlite_file_url

    db_path = Path(settings.local_data_dir) / "billing.db"
    return SQLStore(url=sqlite_file_url(db_path), create_tables=False)
