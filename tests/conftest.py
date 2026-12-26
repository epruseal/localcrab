"""Ensure the tests directory is importable so sibling helper modules
(e.g. ``_vec_helpers``) can be imported by test modules regardless of pytest's
import mode."""

import atexit
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import warnings

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# crabharness는 opencrab과 따로 배포하는 패키지라 dev 설치에 들어 있지 않다. 이 경로를
# 시험 파일 몇 개가 import할 때 넣어 주던 동안에는 그 파일과 함께 모은 시험만 통과했다
# (이슈 #971). 어느 파일을 골라 돌려도 이 체크아웃의 crabharness를 찾게 여기서 넣는다.
sys.path.insert(0, os.path.join(_REPO_ROOT, "crabharness"))
sys.path.insert(0, os.path.dirname(__file__))

# 테스트 스위트가 사용자의 실제 데이터 디렉터리(LOCAL_DATA_DIR 미설정 시
# get_settings().local_data_dir 의 HOME 파생 기본값, 또는 실행 셸이 이미
# export 해둔 임의의 실경로)에 쓰지 못하도록 세션 전체를 강제 격리한다
# (이슈 #126).
#
# 계기: 개별 테스트가 store/context 생성을 mock 하면서도 _write_lock()
# (opencrab/mcp/tools/__init__.py) 은 그대로 통과시켜, 실제 경로에
# write.lock 을 남기는 사례가 반복됐다(tests/test_mcp.py 등). 과거에는
# 부분적으로만 mock 된 테스트가 실제 경로에 잘못된 스키마의 .db 까지
# 만든 적도 있다. 원인은 개별 테스트의 실수가 아니라, LOCAL_DATA_DIR 이
# 비어 있으면 어떤 코드 경로든 조용히 실제 HOME 기반 기본값으로
# 폴백한다는 구조 자체다 — 그래서 개별 테스트를 고치는 대신(A) 모든
# 테스트가 거쳐가는 지점에서 폴백 자체를 차단한다(B, 근본 원인).
#
# LOCALCRAB_ENV_FILE 아래 블록과 달리 setdefault 가 아니라 무조건 override 다.
# 개발자/CI 셸이 이미 LOCAL_DATA_DIR 을(설령 진짜 프로덕션 경로를) export 해둔
# 채로 pytest 를 실행하는 경우가 바로 이 이슈가 막으려는 시나리오 자체이므로,
# "호출자가 명시하면 존중한다" 는 여기서는 안전장치가 아니라 구멍이다(코드
# 리뷰 지적). LOCAL_DATA_DIR 의 기본값 파생 로직 자체를 검증하는 테스트
# (tests/test_config_defaults.py)는 monkeypatch.delenv/setenv 로 이 값을
# 테스트 범위 안에서 직접 지우거나 바꾸므로 이 override 와 충돌하지 않는다.
# 모듈 최상단인 이유는 LOCALCRAB_ENV_FILE 과 동일 — get_settings() 는
# lru_cache 이고 일부 모듈은 임포트 시점에 Settings 를 만들므로 fixture 로는
# 늦는다.
_TEST_DATA_DIR = tempfile.mkdtemp(prefix="localcrab-test-data-")
atexit.register(shutil.rmtree, _TEST_DATA_DIR, ignore_errors=True)
os.environ["LOCAL_DATA_DIR"] = _TEST_DATA_DIR

# 테스트는 호스트의 운영 env 파일을 읽지 않는다.
#
# Settings 는 표준 위치(~/.openclaw/localcrab-kure.env)를 자동으로 읽는다
# (config._default_env_files, 2026-08-04). 운영 배선이 실행 경로마다 갈리던
# 결함을 닫기 위한 것인데, 그대로 두면 이 머신에서만 "기본값" 테스트가 깨진다
# — 실제로 OPENAI_API_BASE(단일 base 기대)와 VECTOR_BACKEND(pg 모드 기대)가
# 운영값에 덮여 3건이 실패했다. 호스트마다 결과가 달라지는 테스트는 게이트로서
# 쓸모가 없으므로 세션 전체를 격리한다.
#
# fixture 가 아니라 모듈 최상단인 이유: get_settings() 는 lru_cache 이고 일부
# 모듈은 임포트 시점에 Settings 를 만든다. fixture 로는 늦는다.
# setdefault 이므로 호출자가 LOCALCRAB_ENV_FILE 을 명시하면 그대로 존중된다
# (표준 env 로딩 자체를 검증하는 테스트가 이 경로로 실제 파일을 지정한다).
os.environ.setdefault("LOCALCRAB_ENV_FILE", os.devnull)

# #959: 서버가 뜰 때 뒤에서 저장소를 여는 일을 끈다. 켠 동작은 test_issue959_warm_start.py가 본다.
os.environ["OPENCRAB_WARM_START"] = "0"

# 이슈 #414: SQLAlchemy 2.1 은 드라이버 미명시 postgresql:// 의 기본 DBAPI 를
# psycopg2 에서 psycopg(v3) 로 바꿨고, 이 저장소는 psycopg2-binary 만 설치한다.
# OPENCRAB_PG_TEST_URL 로 지정하는 시험용 DSN 이 드라이버를 명시하지 않으면
# create_engine() 이 fixture setup 단계에서 ModuleNotFoundError 로 죽는다.
# fixture 가 아니라 모듈 최상단인 이유: LOCAL_DATA_DIR/LOCALCRAB_ENV_FILE 과
# 동일하게, 이 값을 모듈 임포트 시점에 읽는 시험 파일이 있어 fixture 로는
# 늦는다. 값이 없으면 아무것도 하지 않는다(미설정 시 스킵 동작 보존).
_pg_test_url = os.environ.get("OPENCRAB_PG_TEST_URL")
if _pg_test_url:
    from opencrab.stores._pg_url import normalize_pg_url

    os.environ["OPENCRAB_PG_TEST_URL"] = normalize_pg_url(_pg_test_url)


@pytest.fixture(scope="session", autouse=True)
def _pg_test_db_tripwire():
    """세션 전체 하드 게이트.

    OPENCRAB_PG_TEST_URL이 설정되어 있는데 가리키는 데이터베이스 이름이
    ``_test``로 끝나지 않으면, 실수로 운영/개발 DB를 겨냥한 채 파괴적 PG
    테스트를 실행하는 사고를 막기 위해 세션 전체를 즉시 중단한다.
    (기존 tests/test_pg_env.py 의 테스트 단위 tripwire를 세션 단위로 승격.)

    env가 설정되지 않은 경우 아무 임포트도 하지 않고 즉시 반환한다.
    """
    pg_url = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not pg_url:
        return
    db_name = pg_url.rsplit("/", 1)[-1].split("?", 1)[0]
    if not db_name.endswith("_test"):
        pytest.exit(
            f"[PG tripwire] OPENCRAB_PG_TEST_URL이 가리키는 데이터베이스 "
            f"{db_name!r}가 '_test'로 끝나지 않습니다. 운영/개발 DB에 대해 "
            "파괴적 PG 테스트가 실행되는 것을 막기 위해 전체 테스트 세션을 "
            "중단합니다. OPENCRAB_PG_TEST_URL을 전용 *_test 데이터베이스"
            "(예: opencrab_test)로 설정하세요.",
            returncode=1,
        )


@pytest.fixture(scope="session", autouse=True)
def _pg_data_dir_check_off():
    """Many tests use one PostgreSQL database with a new data directory each.

    The product refuses that (#947). ``tests/test_issue947_pg_data_dir.py`` turns the
    check on again for its own tests. The scope is the session, because fixtures with
    a wider scope than one test also write.
    """
    from opencrab.stores import _pg_data_dir

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_pg_data_dir, "_prepare", lambda *_: ())
        patch.setattr(_pg_data_dir, "_compare", lambda *_: None)
        yield


@pytest.fixture(scope="session", autouse=True)
def bm25_leg_budget():
    """검색이 오래 걸렸다는 경고를 끄고, 제품의 상한(ms)을 돌려준다(이슈 #1188).

    이 경고는 벽시계만 따른다. 실행기가 다른 일에 밀리면 응답을 견주는 시험이 드물게 갈렸다.
    경고 자체를 보는 시험은 상한을 스스로 정한다. 하위 프로세스에는 닿지 않는다.
    """
    from opencrab.stores import _node_bm25_sqlite

    with pytest.MonkeyPatch.context() as patch:
        budget = _node_bm25_sqlite.LEG_BUDGET_MS
        patch.setattr(_node_bm25_sqlite, "LEG_BUDGET_MS", 1e9)
        yield budget


@pytest.fixture(scope="session", autouse=True)
def _no_second_embedding_server():
    """답이 늦어서 다음 임베딩 서버에도 묻는 일이 없게 한다(#1254).

    그 시간은 벽시계만 따른다. 실행기가 밀리면 요청의 수를 세는 시험이 드물게 갈린다. 이 동작을 보는 시험
    (``tests/test_issue1254_slow_embedding_server.py``)은 시간을 스스로 정한다. 하위 프로세스에는 닿지 않는다.
    """
    from opencrab.stores import resilient_embedding

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(resilient_embedding, "_ASK_NEXT_AFTER", 60.0)
        yield


@pytest.fixture(scope="session", autouse=True)
def _pg_extensions_in_public(_pg_test_db_tripwire):
    """PostgreSQL 확장을 첫 시험 전에 public 스키마에 설치한다.

    확장은 데이터베이스에 하나뿐이고, 저장소의 ``CREATE EXTENSION IF NOT EXISTS``는
    search_path의 첫 스키마에 설치한다. 빈 데이터베이스에서 시험용 스키마가 먼저 확장을
    가져가면 다른 스키마를 쓰는 시험은 ``vector`` 타입을 찾지 못한다. 설치하지 못하면
    경고만 남기고 PostgreSQL을 쓰는 시험이 실패나 건너뜀으로 알리게 한다.
    """
    pg_url = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not pg_url:
        return
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import SQLAlchemyError

    engine = create_engine(pg_url)
    for extension in ("vector", "pg_trgm"):
        try:
            with engine.begin() as conn:
                conn.execute(text(f"CREATE EXTENSION IF NOT EXISTS {extension} WITH SCHEMA public"))
        except SQLAlchemyError as exc:
            warnings.warn(f"PostgreSQL 확장 {extension}을 설치하지 못했다: {type(exc).__name__}", stacklevel=2)
    engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def _run_from_repo_root():
    """시험을 저장소 루트에서 돌린다(이슈 #701).

    ``python -c``와 ``python -m``은 작업 디렉터리를 import 경로 맨 앞에 둔다. 다른
    체크아웃에서 pytest를 부르면 하위 프로세스가 시험 대상이 아닌 그 체크아웃의
    ``opencrab``을 import한다. 하위 프로세스는 이 디렉터리를 물려받는다.
    """
    started_in = os.getcwd()
    os.chdir(_REPO_ROOT)
    yield
    os.chdir(started_in)


def _rebuild_threads() -> set[threading.Thread]:
    return {thread for thread in threading.enumerate() if thread.name == "bm25-rebuild"}


@pytest.fixture(scope="module", autouse=True)
def _no_rebuild_thread_left():
    """시험 파일이 끝날 때 BM25 재구축 스레드가 늘었으면 실패로 알린다(이슈 #534).

    남은 스레드는 닫은 저장소를 읽고, 전체 실행에서는 쌓여 주소 공간을 채운다. ``HybridQuery``를
    만든 쪽이 저장소를 닫기 전에 ``stop_bm25_worker()``를 부른다.
    """
    before = _rebuild_threads()
    yield
    left = len(_rebuild_threads() - before)
    if left:
        pytest.fail(f"{left} bm25-rebuild thread(s) left: call HybridQuery.stop_bm25_worker() before the stores close")


@pytest.fixture(autouse=True)
def _fresh_process_settings():
    """시험이 끝나면 환경 변수를 되돌리고 ``get_settings`` 캐시를 비운다(이슈 #838, #890, #683).

    둘 다 프로세스 전역이다. 시험이 환경 변수나 ``Settings``를 바꾼 채 채운 캐시를 남기면
    뒤 시험이 이미 지워진 디렉터리나 가짜 설정을 읽는다. 환경 변수는 제품 코드도 바꾼다
    (``merge_sqlite_stores.main``의 ``SQLITE_TMPDIR``). ``monkeypatch``가 되돌린 뒤에
    정리해야 하므로 이 픽스처를 먼저 준비한다(``_cli_write_needs_principal``의 인자 순서).
    시험이 ``get_settings``를 바꿔 끼울 수 있어 원래 함수를 미리 잡아 둔다. 캐시는 두 번
    비운다. 시험을 모을 때 import한 모듈(``apps.api.main``)이 채운 값은 시작할 때, 이 시험이
    채운 값은 다음 파일의 모듈 범위 픽스처가 읽기 전에 끝에서 지운다.
    """
    from opencrab.config import get_settings

    get_settings.cache_clear()
    environ = dict(os.environ)
    yield
    # 바뀐 이름만 고친다. 전부 비웠다 채우면 그사이 남은 스레드가 LOCAL_DATA_DIR 없이 읽는다.
    for name in os.environ.keys() - environ.keys():
        del os.environ[name]
    for name, value in environ.items():
        if os.environ.get(name) != value:
            os.environ[name] = value
    get_settings.cache_clear()


@pytest.fixture
def src_dir(tmp_path):
    """Source files for ``ingest``/``extract`` live outside the data directory.

    The CLI refuses files under ``LOCAL_DATA_DIR`` (#520). Some tests set
    ``LOCAL_DATA_DIR`` to ``tmp_path``. Those tests put their input here.
    This directory is a sibling of ``tmp_path`` and is outside the data
    directory. Pytest removes it with the rest of the temp tree.
    """
    path = tmp_path.parent / f"{tmp_path.name}-src"
    path.mkdir()
    return path


@pytest.fixture
def mock_embedding(monkeypatch):
    """`make_vector_store()`가 만드는 저장소에 결정적 임베딩을 넣는다.

    기본 임베딩은 서버나 내려받은 모델 파일이 있어야 한다. 시험은 둘 다 쓰지 않는다.
    """
    from _vec_helpers import MockEF

    from opencrab.stores import factory

    monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda settings: MockEF(settings.embed_dim))


@pytest.fixture
def unavailable_graph(tmp_path):
    """A graph store that answers ``available=False``, as after a failed open."""
    from opencrab.stores.local_graph_store import LocalGraphStore

    store = LocalGraphStore(str(tmp_path / "unavailable-graph.db"))
    store._available = False
    yield store
    store.close()


@pytest.fixture
def unavailable_docs(tmp_path):
    """A document store that answers ``available=False``, as after a failed open."""
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    store = LocalSQLDocStore(str(tmp_path / "unavailable-docs.db"))
    store._available = False
    yield store
    store.close()


@pytest.fixture
def bind_test_principal():
    """Bind a fixed ``Principal`` for the duration of a test.

    #145: ``dispatch_tool``/the tool handlers in ``opencrab.mcp.tools.*``
    now call ``current_principal()`` unconditionally (it raises LookupError
    with no scope bound -- #143: no anonymous fallback). In production a
    principal is always bound upstream (opencrab/mcp/http_app.py's
    per-request token verification, or opencrab/cli.py's stdio local-user
    binding) before dispatch_tool ever runs; test modules that call
    dispatch_tool()/handler functions directly must open that scope
    themselves. Opt in per-module via
    ``pytestmark = pytest.mark.usefixtures("bind_test_principal")`` rather
    than session-autouse, so tests that specifically pin the "no principal
    bound" behaviour (tests/test_auth.py's
    TestCurrentPrincipal::test_current_principal_raises_outside_scope) keep
    seeing a genuinely empty scope.
    """
    from opencrab.auth import Principal, principal_scope

    principal = Principal(user_id="test-user", is_local=True, disabled=False)
    with principal_scope(principal):
        yield principal


# ---------------------------------------------------------------------------
# #145: CLI writes must carry an actor
# ---------------------------------------------------------------------------

# Tests that are SUPPOSED to hit "no local user", keyed by exact node ID.
# The only reason that lands here is "the test asserts the refusal itself".
# The other legitimate cases never reach the gate at all and so need no entry:
# --dry-run resolves no principal, and argument validation (a missing API key,
# say) fails first. The stale-entry check below is what proved that -- listing
# the no-API-key test made this fixture fail on its first run.
PRINCIPAL_REFUSAL_EXPECTED = {
    "tests/test_auth_boundary.py::TestCliWriteActor::test_ingest_without_local_user_fails_before_writing":
        "asserts the refusal",
    "tests/test_auth_boundary.py::TestPrincipalResolutionCreatesNothing::test_local_refusal_leaves_no_files":
        "asserts the refusal, and that it creates nothing on the way out",
    **{
        f"tests/test_versions_entries.py::test_cli_principal_is_required[{state}-{cmd}]":
            "로컬 사용자 부재를 저장소 장애와 구분하는 CLI 거부 응답을 검사한다"
        for state in ("missing_store", "missing_table", "no_user")
        for cmd in ("record", "load")
    },
    "tests/test_issue973_new_install.py::test_the_example_data_needs_a_user_before_it_opens_a_store":
        "사용자가 없는 폴더에서 예시 자료가 파일을 만들지 않는지 검사한다",
    "tests/test_issue973_new_install.py::test_a_vault_needs_a_user_in_the_folder_that_takes_it":
        "사용자가 없는 폴더에 vault를 가져오면 파일을 만들지 않고 거부하는지 검사한다",
    "tests/test_pack_register_command.py::test_the_local_user_of_the_command[five]":
        "사용자가 없는 경우와 비활성인 경우의 답이 다른지 검사한다",
}


@pytest.fixture(autouse=True)
def _cli_write_needs_principal(request, _fresh_process_settings, monkeypatch):
    """Fail any test that trips the CLI write gate without declaring it.

    Written as a hook on the product function rather than a scan of the test
    files. A scan has to answer "which tests invoke a CLI write?", and that
    question leaks: CliRunner, subprocess, an argv wrapper, a parametrized
    command name, a direct Click callback call. Every earlier attempt in this
    change to enumerate call sites missed one. Wrapping the function itself
    needs no such answer -- whatever route the call takes, it arrives here.

    Two directions, both failures:
      - a refusal in a test that is not in PRINCIPAL_REFUSAL_EXPECTED means a
        test lost its local user and is now passing for the wrong reason
        (this is exactly how two ingest tests silently broke: they already
        failed in this environment for a missing optional dependency, so a
        baseline set comparison could not see the new cause)
      - no refusal in a test that IS listed means the entry is stale

    Only covers same-process calls. Subprocess tests run their own interpreter
    and assert on exit code and stderr directly.
    """
    import opencrab.auth as auth_mod

    refused = []
    real = auth_mod.require_local_principal

    def _wrapped(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        except RuntimeError as exc:
            if "opencrab init" in str(exc):
                refused.append(str(exc))
            raise

    monkeypatch.setattr(auth_mod, "require_local_principal", _wrapped)
    yield
    node_id = request.node.nodeid
    expected = node_id in PRINCIPAL_REFUSAL_EXPECTED
    if refused and not expected:
        pytest.fail(
            f"{node_id} tripped the CLI write gate (no local user). Either give "
            f"it the `bootstrapped` fixture / bootstrap inline, or add it to "
            f"conftest.PRINCIPAL_REFUSAL_EXPECTED with a reason."
        )
    if expected and not refused:
        pytest.fail(
            f"{node_id} is listed in conftest.PRINCIPAL_REFUSAL_EXPECTED but did "
            f"not trip the gate -- the entry is stale, remove it."
        )


# ---------------------------------------------------------------------------
# 이슈 #329: 전체 스위트 실행이 저장소 루트에 untracked/변경 항목을 남기면
# 실패시킨다.
# ---------------------------------------------------------------------------

_GATE_STATE: dict[str, object] = {}


def _git_status_lines(root: str) -> set[str] | None:
    """저장소 루트의 untracked/변경 항목을 파일 단위로 돌려준다.

    조회 자체가 실패하면(git 미설치, 타임아웃, 0이 아닌 종료 코드) None 을
    돌려준다 -- 빈 집합과 구분해야 "변경 없음"과 "판정 불가"를 헷갈리지
    않는다(issue #329 설계 검증 1차 라운드 지적).
    """
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=root, capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return set(proc.stdout.splitlines())


def pytest_sessionstart(session: pytest.Session) -> None:
    """issue #329 게이트: 세션 시작(수집 전) 시점 저장소 상태를 찍는다.

    전체 스위트 실행이 저장소 루트에 새 untracked 파일/변경을 남기면
    pytest_sessionfinish 에서 실패시킨다. 실제 사고: MagicMock 이
    write_lock_for_store() 의 DB URL 파싱 경로를 통과해 os.fspath() 기본
    폴백이 "MagicMock/<mock repr>/<id>" 형태의 경로를 만들고, 그 아래
    잠금 파일이 생성됐다(opencrab/stores/sql_store.py 의
    write_lock_for_store 참고). 근본원인은 닫았지만, 같은 부류의 새 결함이
    다시 CWD 에 쓰면 사람이 매번 알아채 지우는 대신 여기서 즉시 실패로
    드러나게 한다.

    CI는 한 작업 트리에서 세션 여럿을 동시에 돌린다(이슈 #1035). 세션마다 자기
    시작과 끝을 견주므로 한 세션이 남긴 항목은 그 세션이 반드시 잡는다. 그때 돌고
    있던 다른 세션도 함께 실패할 수 있으니, 원인은 남은 경로로 찾는다.

    .git 이 전혀 없는 체크아웃과 pytest-xdist 워커 프로세스(세션 하나를
    감싼다는 전제가 다중 프로세스에서 성립하지 않는다. 이 저장소는 xdist
    를 쓰지 않는다)에서는 판정 근거가 없으므로 아무 상태도 남기지 않고
    반환한다 -- pytest_sessionfinish 가 그 부재로 게이트 자체를 건너뛴다.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if not os.path.exists(os.path.join(root, ".git")):
        return
    if os.environ.get("PYTEST_XDIST_WORKER"):
        return
    before = _git_status_lines(root)
    if before is None:
        return  # 시작 시점 조회 실패: 과거 상태를 모르므로 건너뛴다
    _GATE_STATE["root"] = root
    _GATE_STATE["before"] = before


@pytest.hookimpl(hookwrapper=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int):
    """issue #329 게이트: 세션 종료(모든 teardown 이후) 시점과 비교한다.

    hookwrapper 로 등록하는 이유(설계 검증 3차 라운드 실측): 일반
    `pytest_sessionfinish` 구현으로 두면 pytest 코어가 세션/픽스처
    teardown 을 수행하는 것도 같은 훅의 다른 구현이므로, 이 게이트가
    그보다 먼저 불려 teardown 의 부작용을 놓친다(실측 순서:
    ['gate sessionfinish', 'session teardown']). `yield` 뒤 코드는 같은
    훅의 다른 모든 구현이 끝난 뒤 실행되므로 그 문제가 사라진다.
    """
    root = _GATE_STATE.get("root")
    before = _GATE_STATE.get("before")
    yield
    if root is None or before is None:
        return
    after = _git_status_lines(root)
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")

    def _report(message: str) -> None:
        if reporter is not None:
            reporter.write_line(message, red=True, bold=True)
        else:
            print(message, file=sys.stderr)

    if after is None:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        _report(
            "전체 테스트 세션 종료 후 git status 조회에 실패해 저장소 "
            "루트가 깨끗한지 판정할 수 없다 (issue #329)."
        )
        return
    new = after - before
    if new:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        _report(
            "전체 테스트 세션이 저장소 루트에 새 untracked/변경 항목을 "
            "남겼다 (issue #329):\n" + "\n".join(sorted(new))
        )
