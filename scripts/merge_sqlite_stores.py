#!/usr/bin/env python3
"""여러 SQLite 파일을 한 파일로 합치는 명령. 사용법과 본체는 ``opencrab/stores/single_merge.py``에 있다(#671, #973)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from opencrab.stores import single_merge  # noqa: E402

main = single_merge.main

if __name__ == "__main__":
    sys.exit(main())
sys.modules[__name__] = single_merge  # 이 이름으로 가져온 코드도 본체의 이름을 쓴다.
