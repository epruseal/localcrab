"""시험 결과가 실행 순서와 실행 위치에 기대지 않는다는 스위트 자신의 계약(``tests/conftest.py``).

시험 파일을 나눠 돌리거나 하나만 돌려도 결과가 같아야 한다. 데이터 디렉터리 격리의 계약은
``test_suite_data_dir_isolation.py``에 있다.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import opencrab.config as config
from tests import conftest

_REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module", params=["first", "second"])
def turn(request):
    """차례마다 시험 단위 픽스처보다 먼저 설정을 읽는다.

    앞 차례가 남긴 캐시가 여기서 보이면 안 된다. 여기서 채운 캐시는 시험에 보이면 안 된다. 시험을 모을 때
    import한 모듈이 캐시를 채운 상태와 같다.
    """
    assert type(config.get_settings()) is config.Settings
    return request.param


def test_settings_and_environment_do_not_reach_the_next_test(turn, tmp_path, monkeypatch):
    """앞에서 바꾼 환경 변수와 설정 캐시를 뒤 시험이 읽지 않는다(#838, #890, #683).

    두 차례가 같은 일을 한다. 먼저 깨끗한 상태를 확인하고, 그다음 제품 코드처럼 환경 변수를 직접 더하고,
    바꾸고, 지운다. 캐시는 가짜 설정으로 채운 채 끝낸다. 첫 차례의 값이 남으면 둘째 차례의 확인이 실패한다.
    """
    # os.environ을 단언에 직접 쓰면 실패할 때 pytest가 다른 환경 변수의 값까지 출력한다.
    added, kept = "OPENCRAB_LEFT_BY_A_TEST" in os.environ, "LOCALCRAB_ENV_FILE" in os.environ
    data_dir = os.environ["LOCAL_DATA_DIR"]
    assert not added
    assert kept
    assert data_dir == conftest._TEST_DATA_DIR

    os.environ["OPENCRAB_LEFT_BY_A_TEST"] = turn
    # monkeypatch는 직접 바꾼 값으로 되돌린다. 그 뒤에 원래 값으로 되돌려야 한다.
    os.environ["LOCAL_DATA_DIR"] = str(tmp_path / "left")
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path / "own"))
    # 캐시를 비우지 않은 시험도 방금 바꾼 환경 변수를 읽는다.
    assert config.get_settings().local_data_dir == str(tmp_path / "own")
    del os.environ["LOCALCRAB_ENV_FILE"]

    class _FakeSettings:
        pass

    monkeypatch.setattr(config, "Settings", _FakeSettings)
    config.get_settings.cache_clear()
    assert type(config.get_settings()) is _FakeSettings


@pytest.mark.skipif(not os.environ.get("OPENCRAB_PG_TEST_URL"), reason="OPENCRAB_PG_TEST_URL not set")
def test_pg_extensions_do_not_belong_to_a_test_schema():
    """빈 데이터베이스에서 어느 시험이 먼저 돌아도 확장이 지워질 시험용 스키마에 들어가지 않는다."""
    from sqlalchemy import create_engine, text

    engine = create_engine(os.environ["OPENCRAB_PG_TEST_URL"])
    try:
        with engine.connect() as conn:
            schemas = dict(conn.execute(text(
                "SELECT extname, extnamespace::regnamespace::text FROM pg_extension "
                "WHERE extname IN ('vector', 'pg_trgm')")).fetchall())
    finally:
        engine.dispose()
    assert schemas == {"vector": "public", "pg_trgm": "public"}


def test_crabharness_resolves_to_this_checkout():
    """어느 파일을 골라 돌려도 dev 설치에 없는 crabharness를 이 체크아웃에서 찾는다(#971)."""
    from crabharness import models

    assert Path(models.__file__).resolve() == _REPO_ROOT / "crabharness" / "crabharness" / "models.py"


def _pytest(tmp_path: Path, *tests: str, cwd: Path = _REPO_ROOT) -> str:
    """시험을 새 pytest 프로세스에서 적은 순서대로 돌리고 출력을 돌려준다."""
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=",
         f"--basetemp={tmp_path / 'basetemp'}", *(str(_REPO_ROOT / "tests" / test) for test in tests)],
        cwd=cwd, capture_output=True, text=True, timeout=300,
    )
    assert run.returncode == 0, run.stdout[-4000:] + run.stderr[-2000:]
    return run.stdout


def test_single_sqlite_files_run_before_the_tool_handlers(tmp_path):
    """이슈 #890의 순서다. 단일 SQLite 시험의 설정이 남으면 ``TestSchemaPackDelegation``이 실패한다."""
    _pytest(tmp_path, "test_single_file_vector_ann.py", "test_single_root_item_paths.py", "test_tools_handlers_direct.py")


def test_child_processes_import_this_checkout_from_any_directory(tmp_path):
    """다른 체크아웃에서 pytest를 불러도 하위 프로세스가 시험 대상 코드를 import한다(#701)."""
    other = tmp_path / "other-checkout"
    (other / "opencrab").mkdir(parents=True)
    (other / "opencrab" / "__init__.py").write_text(
        "raise ImportError('imported the wrong checkout')\n", encoding="utf-8")
    out = _pytest(tmp_path, "test_single_restore.py::test_t23_busy_lifetime_lock_refuses_apply",
                  "test_single_restore.py::test_t40_module_entry_point_subprocess", cwd=other)
    assert "2 passed" in out
