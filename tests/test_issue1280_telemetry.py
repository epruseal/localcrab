"""#1280: 추적과 로그 공급자를 켠 프로세스에서도 fastapi가 토큰과 예외 문장을 내보내지 않는다."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SECRET = "sentinel1280"  # _telemetry_probe의 값
_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_no_token_and_no_error_text_leaves_the_apps(tmp_path):
    pytest.importorskip("fastapi.telemetry", reason="fastapi 0.142부터 스스로 기록을 남긴다")
    done = subprocess.run(
        [sys.executable, "-m", "tests._telemetry_probe"], cwd=tmp_path, capture_output=True, text=True, timeout=120,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "LOCAL_DATA_DIR": str(tmp_path / "data"),
             "STORAGE_MODE": "sqlite", "LOCALCRAB_ENV_FILE": os.devnull, "PYTHONPATH": str(_REPO_ROOT)},
    )
    assert done.returncode == 0, done.stderr[-3000:]
    seen = json.loads(done.stdout.splitlines()[-1])
    # 끄지 않은 앱에서는 값이 잡힌다. 그래야 아래의 빈 목록에 뜻이 있다.
    assert seen["plain"]["status"] == [404, 404, 404, 500]
    assert sum(SECRET in span for span in seen["plain"]["spans"]) == 3, seen["plain"]
    assert sum(SECRET in log for log in seen["plain"]["logs"]) == 1, seen["plain"]
    for app in ("cli", "rest"):
        labels = seen[app].pop("labels")
        assert seen[app] == {"status": [401, 401, 404, 500], "spans": [], "logs": []}
        assert labels and not any(SECRET in label for label in labels)  # 측정값은 그대로 나간다
