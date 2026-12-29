"""
OpenCrab configuration via Pydantic Settings.

All values can be overridden via environment variables or a .env file.
"""

from __future__ import annotations

import logging
import os
import threading
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import (
    Field,
    PrivateAttr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from opencrab.observability.error_origin import with_log_reason

if TYPE_CHECKING:
    from sqlalchemy.engine import URL

logger = logging.getLogger(__name__)

# 운영 환경파일의 표준 위치. systemd 유닛의 EnvironmentFile 과 같은 파일을 가리킨다.
# LOCALCRAB_ENV_FILE 로 덮어쓸 수 있어 다른 호스트/테스트에 이식 가능하다.
DEFAULT_ENV_FILE = "~/.openclaw/localcrab-kure.env"


def _default_env_files() -> tuple[str, ...]:
    """Settings 가 읽을 env 파일 목록. 뒤에 오는 파일이 앞을 덮는다.

    변경 이유(2026-08-04): OPENAI_API_BASE 가 systemd 유닛의 EnvironmentFile 에만
    배선돼 있어, 서비스를 거치지 않는 실행 경로에서는 코드 기본값
    "http://localhost:1234/v1" 이 그대로 쓰였다. ssh 로 적재 CLI 를 직접 돌린
    실측에서 원격 GPU 두 대(도달 가능)를 못 보고 로컬 GGUF(CPU) 폴백으로
    적재 전량을 오래 임베딩했다. 경고 로그 외에 눈에 띄는 신호가 없었다.

    같은 클래스가 두 번째다. 2026-07-07 에는 반대 방향으로 터졌다 — 서비스가
    repo .env 를 읽지 않아(WorkingDirectory=~) LOCAL_DATA_DIR 을 env 파일 쪽에
    고정해야 했다. 실행 경로마다 설정 소스가 갈리는 구조가 원인이므로, 경로별
    배선을 하나 더 늘리는 대신(.zshrc 는 비대화형 ssh 에서 로드조차 안 된다)
    Settings 가 표준 위치를 직접 읽게 한다. 이제 systemd·CLI·cron·테스트가
    같은 파일을 본다.

    우선순위: 실제 환경변수 > CWD .env > 표준 위치.
    실제 환경변수가 env_file 보다 우선하는 것은 pydantic-settings 규칙이므로,
    EnvironmentFile 로 값을 주입하는 기존 서비스의 동작은 바뀌지 않는다.
    파일이 없으면 pydantic-settings 가 조용히 건너뛴다.

    lru_cache 를 걸지 않는다. get_settings() 가 이미 캐시하고, 테스트가
    HOME/LOCALCRAB_ENV_FILE 을 monkeypatch 한 뒤 Settings() 를 새로 만드는
    경로를 막지 않기 위해서다(_default_local_data_dir 과 같은 이유).
    """
    override = os.environ.get("LOCALCRAB_ENV_FILE")
    base = override if override else DEFAULT_ENV_FILE
    return (str(Path(base).expanduser()), ".env")


def _default_local_data_dir() -> str:
    """LOCAL_DATA_DIR 미설정 시 기본값: 실행 사용자 홈 하위 XDG 스타일 경로.

    default_factory 로 인스턴스화 시점마다 평가되므로(모듈 임포트 시 고정 아님)
    HOME 이 바뀌면(테스트의 monkeypatch 등) 다음 Settings() 호출부터 즉시 반영된다.
    """
    return str(Path.home() / ".local" / "share" / "localcrab")


def expand_user_path(value: str) -> str:
    """경로 문자열의 선행 "~"/"~user" 를 홈 디렉터리로 펼친다.

    ``pathlib.Path(value).expanduser()`` 대신 ``os.path.expanduser`` 를 쓴다.
    전자는 빈 문자열에 ``PosixPath('.')`` 를 돌려줘 "미설정" 센티널(예:
    ``local_gguf_path`` 의 "자동 다운로드" 의미)을 ``.`` 로 오염시키지만,
    후자는 빈 문자열을 그대로 ``""`` 로 둔다(#67).
    """
    return os.path.expanduser(value) if value else value


def user_path(value: str) -> Path:
    """명령행이 받은 경로를 ``Path``로 만든다. ``~``는 ``expand_user_path``가 펼친다(#349)."""
    return Path(expand_user_path(value))


def resolve_data_folder(value: str | Path) -> str:
    """데이터 폴더를 ``..``가 없는 절대 경로 하나로 고정한다(#702).

    SQLite는 링크를 푼 뒤 ``..``를 처리하고 SQLAlchemy는 ``..``를 글자로 먼저 지운다. ``..``가 없으면
    저장소, 잠금, 검사가 같은 폴더를 본다. 두 방식이 다른 폴더를 가리키는 값은 거부한다. 한쪽을 고르면
    다른 폴더에 있던 사용자와 토큰이 조용히 바뀐다. 링크의 이름은 남긴다.
    """
    folder = os.path.abspath(value)
    known = True
    parts = Path(value).parts
    for index, part in enumerate(parts):
        if part == "..":
            try:
                os.stat(os.path.realpath(Path(*parts[:index])))
            except (FileNotFoundError, NotADirectoryError):
                pass  # 아직 만들지 않은 폴더다.
            except OSError:
                known = False  # 살펴볼 수 없는 구간은 링크여도 글자로 풀린다. 어느 폴더인지 알 수 없다.
    if not known or os.path.realpath(folder) != os.path.realpath(value):
        raise with_log_reason(ValueError(
            "The data folder path has '..' after a symbolic link or after a folder that cannot be read, so it can mean "
            "two folders, and earlier versions used both. Read docs/migrations.md section 19, then use the absolute path "
            "of one folder."
        ))
    return folder


# LOCAL_DATA_DIR/LOCAL_GGUF_PATH 처럼 사용자가 파일시스템 경로를 직접 입력하는
# 필드 이름 목록. 새 path 성격 필드가 생기면 여기에 이름만 추가하면
# _expand_path_fields validator 가 자동으로 적용된다(개별 validator 반복 없음).
#
# 제외: opencrab/pack/live_data.py::require_live_data() 가 읽는 LOCAL_DATA_DIR
# 원시 문자열은 그 함수 자신의 불변식(어떤 정규화도 금지, expanduser 포함)에
# 따라 이 목록과 무관하게 별도로 취급된다 — 이 필드 목록은 Settings 모델 값에만
# 적용되고 그 함수는 os.environ 을 직접 읽으므로 서로 간섭하지 않는다.
_PATH_LIKE_FIELDS = ("local_data_dir", "local_gguf_path", "single_sqlite_file")

# 지운 백엔드를 고르던 설정값(#773). 필드의 허용값에서 빼기만 하면 대안을 알 수 없는 오류가 된다.
_REMOVED_VALUES: dict[str, dict[str, str]] = {
    "STORAGE_MODE": {
        "docker": "the Neo4j, MongoDB and Chroma services are no longer supported",
        "kuzu": "the Kuzu graph store is no longer supported",
    },
    "VECTOR_BACKEND": {"chroma": "the Chroma vector store is no longer supported"},
    "EMBEDDING_BACKEND": {"local": "the MiniLM embedding was part of the Chroma vector store"},
}
_REMOVED_VALUE_HELP: dict[str, str] = {
    "STORAGE_MODE": "Use STORAGE_MODE=sqlite or STORAGE_MODE=pg. "
    "Your old data does not move by itself. Read docs/migrations.md section 8 before you change the setting.",
    "VECTOR_BACKEND": "Leave VECTOR_BACKEND empty to use sqlite-vec (STORAGE_MODE=sqlite) or pgvector (STORAGE_MODE=pg). "
    "Your old vectors do not move by themselves. Read docs/migrations.md section 6 before you change the setting.",
    "EMBEDDING_BACKEND": "Use EMBEDDING_BACKEND=openai (an OpenAI-compatible server with a local GGUF fallback). "
    "The old vectors have another dimension, so load the source data again. "
    "Read docs/migrations.md section 6 before you change the setting.",
}


# 처음 잡은 호출만 경고하고 놓지 않는다. 여러 스레드가 함께 첫 설정을 만들어도 경고는 하나다.
_old_mode_name_noted = threading.Lock()


def _warn_old_mode_name() -> None:
    """옛 이름을 쓴 설정을 프로세스마다 한 번 알린다."""
    if _old_mode_name_noted.acquire(blocking=False):
        logger.warning("STORAGE_MODE=local is the old name of STORAGE_MODE=sqlite. The old name still works.")


def canonical_storage_mode(value: str) -> str:
    """저장소 모드의 옛 이름 ``local``을 ``sqlite``로 바꾼다(#773). 다른 값은 그대로 돌려준다.

    설정과 스크립트의 명령행 인자가 이 함수 하나를 쓴다. 옛 이름을 적은 배포가 설정을 고치지 않고 떠야 한다.
    """
    if value == "local":
        _warn_old_mode_name()
        return "sqlite"
    return value


class Settings(BaseSettings):
    """Application-wide settings loaded from environment / .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    def __init__(self, **kwargs):
        """env_file 기본값을 인스턴스화 시점에 계산한다.

        model_config 에 직접 넣으면 클래스 정의(=모듈 임포트) 시점에 Path.home()
        이 고정돼, HOME 이나 LOCALCRAB_ENV_FILE 을 monkeypatch 하는 테스트가
        무력해진다. 호출자가 _env_file 을 명시하면 그것을 그대로 존중한다.
        """
        kwargs.setdefault("_env_file", _default_env_files())
        try:
            super().__init__(**kwargs)
        except ValidationError as exc:
            # Pydantic wraps our ValueError. Its own messages name the rule but not the input.
            reasons = []
            for error in exc.errors(include_input=False):
                reason = getattr(error.get("ctx", {}).get("error"), "log_reason", None)
                if reason:
                    reasons.append(reason)
                elif error["type"] not in ("value_error", "assertion_error") and error["loc"]:
                    reasons.append(f"{str(error['loc'][0]).upper()}: {error['msg']}")
            if reasons:
                with_log_reason(exc, " ".join(reasons))
            raise

    # ------------------------------------------------------------------
    # Storage mode:
    #   "sqlite" — SQLite(graph/doc/sql) + sqlite-vec(vector). 외부 서비스가 필요 없다.
    #              옛 이름 "local"도 받아 "sqlite"로 바꾼다(canonical_storage_mode).
    #   "pg"     — PG-unified: 4스토어(graph/doc/sql/vector) 전부 PostgreSQL 한
    #              서버·SQLAlchemy 공유 엔진으로 통합. MVCC 다중 라이터가 필요한
    #              운영(운영 기준: MCP 서빙 중 동시 write, 벡터 수백만 스케일)에
    #              권장. 설계/실측: docs/vector-backends.md pgvector 절.
    # ------------------------------------------------------------------
    storage_mode: Literal["sqlite", "pg"] = Field(default="sqlite", alias="STORAGE_MODE")
    local_data_dir: str = Field(default_factory=_default_local_data_dir, alias="LOCAL_DATA_DIR")
    single_sqlite_file: str = Field(default="", alias="SINGLE_SQLITE_FILE")

    # ------------------------------------------------------------------
    # PostgreSQL (pg mode) / SQLite (sqlite mode)
    # ------------------------------------------------------------------
    postgres_url: str = Field(
        default="postgresql://opencrab:opencrab@localhost:5432/opencrab",
        alias="POSTGRES_URL",
    )

    # ------------------------------------------------------------------
    # 임베딩 백엔드 (EMBEDDING_BACKEND 환경변수)
    #
    # 값은 "openai" 하나다. OpenAI 호환 임베딩 서버(LM Studio 등)를 먼저 쓰고 로컬 GGUF로
    # 내려간다(ResilientEmbeddingFunction). 서버가 죽어도 GGUF 폴백으로 계속 동작하므로
    # 외부 서버가 필수 의존성은 아니다. 이 값을 적은 옛 설정이 그대로 뜨도록 필드를 남긴다.
    # ------------------------------------------------------------------
    embedding_backend: Literal["openai"] = Field(default="openai", alias="EMBEDDING_BACKEND")

    # OpenAI 호환 임베딩 서버 설정
    # LM Studio, Ollama, vLLM, 실제 OpenAI 등 /v1/embeddings 구현 서버 모두 호환.
    # 대안: openai 패키지 미설치라 httpx 직접 호출 방식 채택.
    # 기본값은 LM Studio 로컬 기본 포트. 원격 서버는 OPENAI_API_BASE 로 지정.
    # 서버 미가동이어도 로컬 GGUF 폴백(ResilientEmbeddingFunction)으로 동작한다.
    # 빈 값을 적으면 원격을 쓰지 않고 로컬 모델이 주된 길이 된다(#1443).
    #
    # 다중 원격 지원(변경 이유): 원격 GPU 서버가 1대뿐이면 재부팅/점검 중
    # GGUF 폴백(CPU, 느림)으로 떨어진다. 콤마로 여러 URL 을 나열하면
    # ResilientEmbeddingFunction 이 순서대로 시도해 GGUF 로 내려가기 전에
    # 다른 원격 서버를 우선 시도한다. 환경변수 이름은 그대로 두어(하위호환)
    # 단일 URL도 같은 설정을 쓰며, 질문은 서버가 하나여도 복구 확인 때 폴백을 앞당긴다(#1428).
    # 예: OPENAI_API_BASE="http://embed-host-1:1234/v1,http://embed-host-2:1234/v1"
    openai_api_base: str = Field(
        default="http://localhost:1234/v1",
        alias="OPENAI_API_BASE",
    )
    # 서버에 로드된 임베딩 모델 id. /v1/models 로 확인.
    # 예: "text-embedding-kure-v1" (KURE-v1), "text-embedding-3-small" 등
    openai_embed_model: str = Field(
        default="text-embedding-kure-v1",
        alias="OPENAI_EMBED_MODEL",
    )
    # OpenAI API key. 실제 OpenAI / 인증 게이트웨이 사용 시 설정.
    # 미설정(빈 문자열)이면 Authorization 헤더 없이 호출(LM Studio 등 무인증 서버).
    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    # 임베딩 차원. 사용 모델에 맞게 설정. 변경 시 컬렉션 재적재 필요.
    # KURE-v1 = 1024, multilingual-e5-small = 384, text-embedding-3-small = 1536.
    embed_dim: int = Field(default=1024, alias="EMBED_DIM")

    # OpenAI 호환 서버 HTTP 타임아웃(초). 기본 8s.
    # 로컬 네트워크 기준 정상 응답은 1-3s이므로 8s면 충분.
    # 느린 원격 네트워크나 대형 배치 요청이라면 OPENAI_TIMEOUT 환경변수로 늘릴 것.
    # 연결은 이 값과 2초 가운데 작은 쪽까지만 기다린다(#1428).
    openai_timeout: float = Field(default=8.0, alias="OPENAI_TIMEOUT")

    # 재정렬 서버(#663, docs/issue-663-rerank.md). 주소가 비면 쓰지 않는다. 예: "http://host:8080".
    # 질의와 검색된 글이 이 서버로 나간다.
    rerank_api_base: str = Field(default="", alias="RERANK_API_BASE")
    rerank_model: str = Field(default="", alias="RERANK_MODEL")
    rerank_api_key: str = Field(default="", alias="RERANK_API_KEY")
    # 연결, 보내기, 응답 읽기의 기다림마다 걸리는 상한(초).
    rerank_timeout: float = Field(default=3.0, gt=0, allow_inf_nan=False, alias="RERANK_TIMEOUT")
    # 모델이 읽은 글의 가장 높은 relevance가 이보다 낮으면 질의가 경고한다. 폭은 모델과 서버마다 달라 기본값이 없다.
    rerank_min_relevance: float | None = Field(default=None, allow_inf_nan=False, alias="RERANK_MIN_RELEVANCE")

    # 질문에 적힌 조문과 별표의 번호나 품번이 어느 결과에도 없으면 질의가 경고한다(#664, #1302).
    query_reference_warning: bool = Field(default=True, alias="QUERY_REFERENCE_WARNING")

    # 이름 있는 파일락(write.lock 포함) 획득 대기 상한(초), 호출자가 timeout 을
    # 안 정했을 때의 기본값. #69: fcntl.flock(LOCK_EX) 가 인자 없이 걸리면
    # 느리거나 죽은 보유자 하나가 모든 후속 쓰기 호출을 영구 정지시켰다.
    # 이 값은 락 획득 대기 시간의 상한일 뿐 보유 시간의 상한이 아니다.
    # 정상적인 쓰기 도구 한 번(임베딩 호출 포함)이 앞선 보유자로 인해
    # 대기할 수 있는 시간을 넉넉히 잡는다.
    write_lock_timeout: float = Field(default=120.0, alias="WRITE_LOCK_TIMEOUT")

    # pgvector 표 이름. 운영 DB의 실제 표 이름이므로 기본값을 바꾸지 않는다.
    embed_collection: str = Field(
        default="opencrab_vectors_kure",
        alias="EMBED_COLLECTION",
    )

    # 로컬 GGUF 경로 (폴백용).
    # 미설정 시 _ensure_local_gguf() 가 자동 다운로드(KURE-v1-Q8_0, ~635MB). OPENAI_EMBED_MODEL 이
    # KURE-v1 이 아니면 내려받지 않고 폴백을 끈다(#1241).
    # 다른 모델을 쓰려면 LOCAL_GGUF_PATH 로 직접 경로 지정.
    local_gguf_path: str = Field(default="", alias="LOCAL_GGUF_PATH")
    # 로컬 모델을 마지막 사용 뒤 몇 초 동안 메모리에 두는지. 0이면 내리지 않는다. 비우면 원격이 있을 때 120, 없을 때 1800이다(#1443).
    local_gguf_idle_seconds: float | None = Field(
        default=None, ge=0, allow_inf_nan=False, alias="LOCAL_GGUF_IDLE_SECONDS")

    @field_validator("rerank_min_relevance", "local_gguf_idle_seconds", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("storage_mode", "vector_backend", "embedding_backend", mode="before")
    @classmethod
    def _check_backend_value(cls, v: object, info: ValidationInfo) -> object:
        """지운 백엔드를 고른 설정을 이유와 대안을 적은 오류로 거부하고 옛 모드 이름을 바꾼다(#773)."""
        alias = cls.model_fields[str(info.field_name)].alias or ""
        reason = _REMOVED_VALUES[alias].get(v) if isinstance(v, str) else None
        if reason:
            raise with_log_reason(ValueError(f"{alias}={v} was removed: {reason}. {_REMOVED_VALUE_HELP[alias]}"))
        return canonical_storage_mode(v) if alias == "STORAGE_MODE" and isinstance(v, str) else v

    @field_validator(*_PATH_LIKE_FIELDS, mode="after")
    @classmethod
    def _expand_path_fields(cls, v: str) -> str:
        """#67: "~"/"~user" 로 시작하는 값을 홈 디렉터리 절대경로로 펼친다.

        절대/상대(물결 없음) 경로는 변화 없이 통과한다. 빈 문자열
        센티널(local_gguf_path 의 "자동 다운로드")도 그대로 보존된다
        (expand_user_path 참고).
        """
        return expand_user_path(v)

    @field_validator("local_data_dir", mode="after")
    @classmethod
    def _fix_data_folder(cls, v: str) -> str:
        """데이터 폴더를 한 번만 고정한다. 빈 값은 그대로 둔다. ``init``과 자동 생성이 거부한다."""
        return resolve_data_folder(v) if v.strip() else v

    _single_file_detected: bool = PrivateAttr(default=False)
    _folder_given: bool = PrivateAttr(default=False)

    @property
    def single_file_detected(self) -> bool:
        """``single_sqlite_file``이 설정에 적은 값이 아니라 폴더에서 찾은 값이면 참이다."""
        return self._single_file_detected

    @property
    def folder_given(self) -> bool:
        """데이터 폴더가 설정이 아니라 명령의 인자에서 왔으면 참이다(``at_folder``)."""
        return self._folder_given

    @model_validator(mode="after")
    def _detect_after_load(self) -> Settings:
        self.detect_single_file()
        return self

    def detect_single_file(self) -> None:
        """``SINGLE_SQLITE_FILE``을 적지 않았으면 데이터 폴더가 단일 root인지 보고 값을 채운다(#973).

        적은 값은 바꾸지 않는다. 폴더의 배치를 바꾼 명령은 이미 쥔 이 객체에서 다시 부른다.
        """
        from opencrab.stores._single_layout import detected_single_file

        if self.single_sqlite_file and not self._single_file_detected:
            return
        usable = self.storage_mode == "sqlite" and self.local_data_dir.strip()
        found = detected_single_file(self.local_data_dir) if usable else ""
        if found != self.single_sqlite_file:
            self.single_sqlite_file = found
        self._single_file_detected = bool(found)

    def at_folder(self, folder: str | Path) -> Settings:
        """같은 설정으로 다른 데이터 폴더를 본다. 배치는 그 폴더에서 다시 찾는다."""
        other = self.model_copy(update={"local_data_dir": resolve_data_folder(folder)})
        other._folder_given = True
        other.detect_single_file()
        return other

    # ------------------------------------------------------------------
    # 벡터 스토어 백엔드 (VECTOR_BACKEND 환경변수) — 임베딩 백엔드와 독립 축.
    #
    # 옵션:
    #   ""(미설정, 기본) : STORAGE_MODE=sqlite 이면 "sqlite-vec", pg 이면 "pgvector".
    #   "sqlite-vec"       : sqlite-vec(vec0). 다른 스토어와 같은 SQLite WAL 규율을 쓴다.
    #                        앱이 KURE(1024d) EF 로 직접 임베딩 후 INSERT(vec0 는 원시벡터
    #                        저장). VECTOR_DB_FILE 의 vec0 테이블 사용.
    #   "pgvector"         : pgvector(PostgreSQL 확장). PG-unified((B) 경로) 구현
    #                        완료 — HNSW(m16/ef_construction64), 쿼리 시 세션
    #                        hnsw.ef_search=PG_EF_SEARCH(기본 500). STORAGE_MODE=pg
    #                        이면 자동 선택(vector_backend_resolved), sqlite 모드에서
    #                        VECTOR_BACKEND=pgvector 명시 설정으로 벡터만 PG를 쓰는
    #                        조합도 가능(벡터만 PG로 보내는 조합). 실측: docs/vector-backends.md.
    #
    # 설계: docs/vector-backends.md §2. embedding 은 백엔드와 무관하게
    #       동일(ResilientEmbeddingFunction, KURE). 바뀌는 것은 저장/검색 백엔드뿐.
    # ------------------------------------------------------------------
    vector_backend: Literal["", "sqlite-vec", "pgvector"] = Field(default="", alias="VECTOR_BACKEND")
    # sqlite-vec 백엔드 벡터 DB 파일명(LOCAL_DATA_DIR 하위). graph.db/doc_store.db 와
    # 같은 디렉터리라 단일 LOCAL_DATA_DIR 백업이 벡터까지 포함.
    vector_db_file: str = Field(default="vectors.db", alias="VECTOR_DB_FILE")
    # sqlite-vec vec0 테이블명(KURE 1024d 단일 표준).
    vector_collection: str = Field(
        default="vectors_kure", alias="VECTOR_COLLECTION"
    )

    # ------------------------------------------------------------------
    # 벡터 ANN 가속 (VECTOR_ANN 환경변수) — sqlite-vec 백엔드 전용.
    #
    # 옵션:
    #   ""(미설정, 기본) : off. 기존 exact 브루트포스 경로 100% 불변.
    #   "binary"         : binary 2단계 양자화(docs/vector-backends.md §4.1). 전역(pack 미지정) 검색을
    #                      ① bit 해밍 coarse(부호 1bit 사본, 후보 C개 추림) →
    #                      ② float cosine rerank 로 답해 179k×1024d 브루트포스
    #                      p95 ~868ms 를 ~30ms 대로 낮춘다. 팩이 _PACK_KNN_MAX(32)개
    #                      이하이고 행이 적은 pack-scoped 검색은 partition 사전필터로
    #                      빠르므로 exact 유지(안전 기본). 그보다 큰 팩 범위 질의도 이 경로를
    #                      타며 후보는 범위 안에서 조건에 맞는 행으로 고른다(#705).
    #                      행이 많은 팩은 ① 없이 맞는 행을 모두 rerank 한다(#1473).
    #
    # 전제: vec0 테이블에 embedding_bit 컬럼 필요. 신규/빈 DB 는 생성 시 자동 포함,
    #       기존 DB 는 scripts/migrate_add_binary_quantization.py 로 비파괴 backfill
    #       (재임베딩 없음 — float 원본의 부호 비트만 파생). 컬럼이 없으면 경고 후
    #       exact 경로로 자동 폴백(동작은 안전, 가속만 없음).
    # 설계: docs/vector-backends.md §4.1.
    # 롤백: VECTOR_ANN 미설정으로 되돌리면 즉시 exact 경로로 복귀(스키마 원복 불필요
    #       — bit 컬럼은 남아 있어도 미사용일 뿐이며 쓰기 시 계속 동기 유지됨).
    # ------------------------------------------------------------------
    vector_ann: str = Field(
        default="",
        alias="VECTOR_ANN",
        # Literal["", "binary"] — pydantic-settings 호환을 위해 str 사용
    )
    # binary 2단계의 coarse 후보 수 C (recall 튜닝 노브). C↑ → exact 근접·느려짐.
    # recall@10 >= 0.95 게이트를 통과하는 최소값을 벤치로 채택(docs/vector-backends.md §4.1).
    # 전역 검색은 hamming 상위 C개를 후보로 쓴다. 큰 팩 범위 질의는 max(C, 4096)개를 조건에 맞는
    # 행의 후보 예산으로 쓴다(#705). 코드는 상한으로 자르지 않으며 캐시 행 수가 실제 상한이다.
    vector_ann_coarse_k: int = Field(default=512, alias="VECTOR_ANN_COARSE_K")

    # ------------------------------------------------------------------
    # pgvector HNSW 런타임 노브 (VECTOR_BACKEND=pgvector 전용, PG_EF_SEARCH 환경변수)
    #
    # 쿼리 세션 파라미터 hnsw.ef_search 값(recall/속도 트레이드오프). 프리플라이트
    # (소규모)에서 정한 기본값 150은 Phase 2 통합 게이트(약 18만 행 KURE 1024d 전량,
    # docs/vector-backends.md §4.2)에서 recall@10 0.9440으로 게이트(≥0.95) 미달
    # 확인됨 — 500으로 상향. ef별 recall/global p95 실측 곡선(약 18만 행 전량,
    # 200쿼리, seed=1234, RPi5):
    #   ef=150: recall=0.9370  p50/p95=5.11/10.48ms
    #   ef=300: recall=0.9490  p50/p95=7.99/15.52ms
    #   ef=400: recall=0.9500  p50/p95=10.20/21.11ms  (게이트 경계, 마진 부족)
    #   ef=500: recall=0.9600  p50/p95=12.00/24.61ms  ← 채택(마진 확보, 게이트
    #           대비 지연 4배 여유)
    #   ef=550+: recall=1.0000  p50/p95=683.87/712.41ms — 지연 급증(하드웨어/
    #           캐시 한계로 추정, 동시 부하 없는 단독 측정에서도 재현) → 500
    #           초과는 피할 것.
    # ------------------------------------------------------------------
    pg_ef_search: int = Field(default=500, alias="PG_EF_SEARCH")

    # ------------------------------------------------------------------
    # MCP server
    # ------------------------------------------------------------------
    mcp_server_name: str = Field(default="opencrab", alias="MCP_SERVER_NAME")
    mcp_server_version: str = Field(default="2.0.0", alias="MCP_SERVER_VERSION")
    # HTTP transport (opencrab serve --transport http). Bind host defaults to
    # loopback; expose on a trusted network (e.g. Tailscale) via --host 0.0.0.0.
    # #145: auth is per-user bearer tokens (opencrab.auth.verify_token against
    # the users/api_tokens tables), never read from config -- the shared
    # --auth-token(-file)/LOCALCRAB_MCP_TOKEN(_FILE) mechanism this comment
    # used to describe was deleted.
    mcp_http_host: str = Field(default="127.0.0.1", alias="MCP_HTTP_HOST")
    mcp_http_port: int = Field(default=8765, alias="MCP_HTTP_PORT")
    # #932, #933: seconds that `serve --transport http` and `python -m apps.api.main`
    # wait for running requests after a stop signal. A running write is cut only
    # after this time, so the value is as long as a stop allows. The cleanup after
    # it has its own limit (http_app._CLEANUP_SECONDS). Keep the sum below the stop
    # timeout of the service manager (systemd: TimeoutStopSec, 90 seconds by default).
    mcp_http_shutdown_timeout: float = Field(default=70.0, gt=0, allow_inf_nan=False, alias="MCP_HTTP_SHUTDOWN_TIMEOUT")
    # #959: `serve --transport http` loads the search caches in the background when it
    # starts, so that the first query does not wait for them. It builds the cache of the
    # source search again after many sources changed (#1253). 0 turns both off.
    warm_start: bool = Field(default=True, alias="OPENCRAB_WARM_START")
    # #136: dual-era protocol gates. MCP_PROTOCOL_VERSIONS restricts the
    # built-in supported set (comma-separated; subset only -- an unknown
    # version refuses startup; unset/blank = every built-in version). Turning
    # every legacy version off turns the legacy handshake off.
    # MCP_ALLOWED_ORIGINS allowlists non-loopback
    # browser Origins for the /mcp Origin guard (bare http(s)://host[:port]
    # entries; a malformed entry refuses startup). Parsing/validation lives in
    # opencrab/mcp/protocol.py.
    mcp_protocol_versions: str | None = Field(default=None, alias="MCP_PROTOCOL_VERSIONS")
    mcp_allowed_origins: str | None = Field(default=None, alias="MCP_ALLOWED_ORIGINS")

    # ------------------------------------------------------------------
    # Logging
    # ------------------------------------------------------------------
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    # ------------------------------------------------------------------
    # REST 앱(apps/api)만 읽는 값(#88)
    # ------------------------------------------------------------------
    opencrab_tier: str = Field(default="free", alias="OPENCRAB_TIER")
    opencrab_cors_origins: str = Field(
        default="http://localhost:3000,http://127.0.0.1:3000", alias="OPENCRAB_CORS_ORIGINS"
    )
    # PORT는 다른 프로그램도 쓰는 이름이다. 정수로 두면 현재 디렉터리의 .env에 있는 남의 값이 모든 명령을
    # 막는다. REST 앱이 띄울 때만 정수로 바꾼다.
    port: str = Field(default="8001", alias="PORT")

    # ------------------------------------------------------------------
    # Derived helpers
    # ------------------------------------------------------------------

    @property
    def is_local(self) -> bool:
        """True when the graph, doc and SQL stores are SQLite files."""
        return self.storage_mode == "sqlite"

    @property
    def openai_api_bases(self) -> list[str]:
        """openai_api_base 를 콤마 기준으로 split 한 리스트.

        예: "http://a:1234/v1, http://b:1234/v1" -> ["http://a:1234/v1", "http://b:1234/v1"]
        각 항목 strip, 빈 항목(연속 콤마·trailing 콤마 등) 제거. 단일 URL(콤마 없음)이면
        길이 1 리스트 — 기존 단일 엔드포인트 동작과 100% 동일하다.
        """
        return [b.strip() for b in self.openai_api_base.split(",") if b.strip()]

    @property
    def vector_backend_resolved(self) -> str:
        """VECTOR_BACKEND가 있으면 그 값, 없으면 저장소 모드에 맞는 값을 돌려준다."""
        return self.vector_backend or ("pgvector" if self.storage_mode == "pg" else "sqlite-vec")

    @property
    def sqlite_url(self) -> URL:
        from opencrab.stores.sql_store import sqlite_file_url

        return sqlite_file_url(f"{self.local_data_dir}/opencrab.db")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the singleton Settings instance (cached after first call)."""
    return Settings()
