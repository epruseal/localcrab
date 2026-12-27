"""
공용 JSONL 입출력 헬퍼 + 분할저장(shard) 계층.

배경(2026-07-15): GitHub 50MB 경고/100MB 하드리밋 대응. 논리 파일 하나
(예: chunks.jsonl)를 바이트 상한(SHARD_LIMIT, 기본 40MB)으로 물리 분할하되,
생산·소비 코드는 "논리적 단일 스트림"으로 다룬다.

물리 스킴 (loud-fail 설계):
  - 미분할: chunks.jsonl 단일 파일 그대로.
  - 분할:   chunks.00.jsonl, chunks.01.jsonl, ... (zero-pad 2자리, base 파일 제거).
    미개조 소비자가 base만 읽고 일부 데이터만 조용히 얻는 silent partial read를
    FileNotFoundError로 즉사시키기 위해, 분할 시 base 이름의 파일은 존재하지 않는다.
  - base와 shard가 동시에 존재하면 손상 상태로 보고 RuntimeError.
  - 완결 표지(chunks.jsonl.seal)가 있으면 물리 파일의 이름과 크기를 견주고 다르면 RuntimeError(#1022).

라인은 절대 쪼개지 않는다(라인 1개가 상한을 넘어도 그대로 기록).
기존 write_jsonl 호출자는 write_jsonl_sharded로 자동 위임되어 무료 전환된다.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from opencrab.observability.error_origin import with_log_reason

SHARD_LIMIT = int(os.environ.get("JSONL_SHARD_LIMIT", 40 * 1024 * 1024))
_MAX_SHARDS = 100  # 2자리 zero-pad — 논리 파일당 최대 ~4GB(40MB×100)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def slug(value: str) -> str:
    out = [c if c.isalnum() else "-" for c in value.lower().strip()]
    return "-".join("".join(out).strip("-").split("-"))[:80] or "unknown"


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


# ── shard 경로 계층 ──────────────────────────────────────────

def _shard_path(path: Path, idx: int) -> Path:
    if idx >= _MAX_SHARDS:
        # `python -O` 는 `assert` 문 전체를 바이트코드에서 제거한다 — 이 한도가 방어선의
        # 전부이므로(TestShardBoundaries 참고) 최적화 플래그로 조용히 무력화되면 안 된다.
        raise RuntimeError(f"shard 개수 한도 초과({idx}) — 상한/스킴 재검토 필요: {path}")
    return path.with_name(f"{path.stem}.{idx:02d}{path.suffix}")


def _scan_shard_candidates(path: Path) -> tuple[list[Path], list[str]]:
    """`path.parent` 를 **한 번** `scandir` 해서 (2자리 zero-pad shard, stray 이름) 로 분류한다.

    발견(`re.escape(stem) + r"\\.(\\d+)" + ...`)과 stray 판정(`[0-9]{2}` fullmatch)이
    같은 정규식의 캡처 그룹에서 갈리므로 둘이 따로 어긋날 수 없다. `Path.glob` 은 쓰지
    않는다 — `stem` 자체에 `[`·`*` 같은 glob 메타문자가 있으면 그것을 패턴으로 오해해
    실재하는 shard 를 못 찾는다(재현: `foo[bar].00.jsonl` 미발견).

    :func:`shard_paths`(읽기, stray 를 즉시 `RuntimeError` 로 거부)와
    :func:`write_jsonl_sharded`(rewrite 의 구 shard 정리, stray 는 무시하고 2자리
    shard 목록만 필요)가 이 열거 로직 **하나**를 공용한다(2026-08-13 리뷰 지적) —
    write 쪽이 예전처럼 `glob(f"{stem}.[0-9][0-9]{suffix}")` 를 따로 쓰면 stem
    메타문자 함정이 그쪽에서 재발한다.

    stray 판정 자체(무엇을 거부하는가)는 여기서 내리지 않는다 — 호출부가 무엇을 할지
    (죽을지 무시할지)를 정한다. 이 함수는 분류만 한다.
    """
    stem_re = re.escape(path.stem)
    suffix_re = re.escape(path.suffix)
    pat = re.compile(stem_re + r"\.(\d+)" + suffix_re + r"$")
    gz_pat = re.compile(stem_re + r"(?:\.\d+)?" + suffix_re + r"\.gz$")
    shards: list[Path] = []
    stray: list[str] = []
    if path.parent.exists():
        for entry in os.scandir(path.parent):
            if gz_pat.match(entry.name):
                stray.append(entry.name)          # gz 인접 — 읽기 미지원, 무언 무시 금지
                continue
            m = pat.match(entry.name)
            if not m:
                continue
            if re.fullmatch(r"[0-9]{2}", m.group(1)):
                shards.append(path.parent / entry.name)
            else:
                stray.append(entry.name)
    return shards, stray


def shard_paths(path: Path | str) -> list[Path]:
    """논리 경로 → 실제 물리 파일 목록.
    base만 → [base] / shards만 → 정렬된 shard들 / 둘 다 → RuntimeError / 없음 → [].

    **번호가 `00` 부터 연속이 아니면 죽는다.** 이 모듈의 존재 이유는 "부분만 읽고
    조용히 넘어가는 것"을 막는 것인데(base 를 단일 `open()` 하면 `FileNotFoundError` 로
    즉사시키는 설계), 정작 **조각이 중간에 빠진 경우**는 남은 것을 이어붙여 통과시켰다.
    전송 중단이나 실수 삭제로 `.01` 이 없으면 적재기가 **불완전한 팩을 오류 없이 삼킨다** —
    같은 클래스의 사고를 같은 파일이 한쪽만 막고 있었던 것이다(2026-08-11 리뷰 지적,
    재현: `.00`·`.02` 만 두면 2행이 그대로 읽혔다).

    **매치는 넓게(`\\d+`, 유니코드 숫자 포함), 판정은 좁게(정확히 두 자리 ASCII
    숫자)** 한다(`_scan_shard_candidates` 참고). `.100`·`.1`·비ASCII 숫자로 끝나는
    이름은 전부 "shard 형태이지만 이 스킴이 지원하지 않는 이름"(stray)으로 잡아
    `RuntimeError` 를 낸다 — 구 glob 은 `[0-9][0-9]` 밖의 숫자 꼬리를 아예 못 봐서
    조용히 무시했다(같은 silent-partial-read 클래스). **`.gz` 로 끝나는 인접
    파일**(`{stem}{suffix}.gz` 도 `{stem}.<숫자>{suffix}.gz` 도)도 stray 로 잡는다 —
    이 모듈은 읽기를 지원하지 않지만(생산 경로 0), 존재를 조용히 무시하면 gz 만 남은
    팩이 "부재"로 읽힌다(2026-08-13 리뷰 지적). 그 외 압축 포맷은 이 함수의 범위 밖이다.

    **마지막 조각이 빠지거나 줄 경계에서 잘린 파일은 이름만으로 알 수 없다.** 완결 표지
    (:func:`seal_jsonl`)가 있으면 물리 파일의 이름과 크기를 표지와 견주고, 다르면
    `RuntimeError` 를 낸다(#1022). 표지가 없으면 견줄 것이 없으므로 그대로 읽는다.
    """
    path = Path(path)
    found = _physical_files(path)
    _check_seal(path, found)
    return found


def _physical_files(path: Path) -> list[Path]:
    """:func:`shard_paths` 에서 완결 표지 대조를 뺀 부분. 표지를 만들 때만 따로 쓴다."""
    shards, stray = _scan_shard_candidates(path)
    if stray:
        raise RuntimeError(
            f"지원 밖 shard 이름 발견: {sorted(stray)} — "
            f"이 스킴은 `{path.stem}.NN{path.suffix}`(두 자리 zero-pad)만 shard 로 읽는다: {path}")
    shards.sort()
    if path.exists() and shards:
        raise RuntimeError(
            f"base와 shard가 동시에 존재(끝나지 않은 다시 쓰기/부분 마이그레이션/롤백 잔재): {path}\n"
            "손으로 하나를 지우면 옛 조각과 새 조각이 섞인 채 읽힐 수 있다. 원본에서 전량을 다시 쓴다.")
    if path.exists():
        return [path]
    if shards:
        want = [_shard_path(path, i) for i in range(len(shards))]
        if shards != want:
            got = [p.name for p in shards]
            missing = [p.name for p in want if p not in shards]
            raise RuntimeError(
                f"shard 번호가 00 부터 연속이 아니다: {path}\n"
                f"  발견: {got}\n  기대: {[p.name for p in want]}\n"
                f"  빠진 것: {missing}\n"
                "이어붙이면 불완전한 팩을 오류 없이 적재한다 — 전송 중단이나 실수 삭제를 의심하라.")
    return shards


# ── 완결 표지 (#1022) ────────────────────────────────────────
#
# 표지는 `<이름>.jsonl.seal` 이고 전량을 다 쓴 때의 물리 파일 이름과 바이트 수를 담는다. 증분 마감은
# 입력에 없는 행을 지우므로, 잘린 입력을 온전한 것으로 읽으면 없어진 뒷부분의 행이 지워진다.
# 만드는 쪽이 켠다. 이 모듈을 거치지 않고 파일을 고치는 도구가 있어 기본으로 만들지 않는다.

def _seal_path(path: Path) -> Path:
    return path.with_name(path.name + ".seal")


@contextmanager
def _staging(path: Path) -> Iterator[Path]:
    """`path` 와 같은 폴더에 새 판본을 쓸 임시 폴더를 만들고, 끝나면 지운다.

    이름이 매번 새것이라 다른 파일을 덮거나 지우지 않는다. 소유자만 여는 폴더라 권한을 맞추기 전의 내용이
    새지 않는다. 강제 종료하면 남고, 다음 쓰기는 그것을 지우지 않는다.
    """
    tmp = tempfile.mkdtemp(prefix=".jsonl-", dir=path.parent)
    try:
        yield Path(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _write_seal(path: Path, files: list[Path] | None) -> None:
    """`files` 를 전량으로 적는다. `None` 은 다시 쓰는 중이라는 뜻이고 어떤 파일과도 맞지 않는다."""
    listed = None if files is None else [[p.name, p.stat().st_size] for p in files]
    with _staging(path) as tmp:
        with open(tmp / "seal", "w", encoding="utf-8", newline="\n") as f:
            json.dump({"files": listed}, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp / "seal", _seal_path(path))


def _check_seal(path: Path, found: list[Path]) -> None:
    if not jsonl_sealed(path):
        return
    seal = _seal_path(path)
    try:
        want = json.loads(seal.read_bytes())["files"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"완결 표지를 읽을 수 없다: {seal}") from exc
    have = [[p.name, p.stat().st_size] for p in found]
    if not have or have != want:
        reason = f"완결 표지와 파일이 다르다: {path}"
        advice = (
            "잘렸거나 조각이 빠졌거나 다시 쓰기가 끝나지 않았다. 원본을 되찾거나 다시 만든다. 일부러 고친 파일이면 전량인지 "
            "확인한 뒤 seal_jsonl 로 표지를 다시 만든다. 확인 없이 다시 만들면 손상을 승인하게 된다."
        )
        raise with_log_reason(RuntimeError(f"{reason}\n  표지: {want}\n  지금: {have}\n{advice}"), f"{reason} {advice}")


def seal_jsonl(path: Path | str) -> Path:
    """지금 있는 물리 파일을 전량으로 선언하고 표지를 만든다. 반환: 표지 경로.

    전량을 다 쓴 것을 아는 쪽만 부른다. 이미 있는 표지는 바꾼다. 다른 곳으로 복사할 때는 표지를 먼저
    옮긴다. 표지가 없는 동안은 덜 옮긴 파일이 정상으로 읽힌다. 크기만 적으므로 크기가 같은 손상은 찾지 못한다.
    """
    path = Path(path)
    found = _physical_files(path)
    if not found:
        raise FileNotFoundError(f"jsonl 없음(단일/분할 모두): {path}")
    _write_seal(path, found)
    return _seal_path(path)


def jsonl_sealed(path: Path | str) -> bool:
    """완결 표지가 있는가. 맞는지는 :func:`shard_paths` 가 본다. 대상이 없는 링크도 있는 것으로 본다."""
    return os.path.lexists(_seal_path(Path(path)))


def jsonl_exists(path: Path | str) -> bool:
    return bool(shard_paths(path))


def count_jsonl(path: Path | str) -> int:
    """전 shard 라인수 합 (wc -l 동등, 스트리밍).

    `newline="\\n"` 로 열어 레코드 경계를 LF 하나로 고정한다. 기본값(`newline=None`)의
    universal-newlines 번역은 홑 CR 도 줄 경계로 삼는다. CR 은 이스케이프 없이는
    JSON 문자열 값 안에 못 쓰지만, 토큰 사이 공백으로는 유효하다. 콜론이나 쉼표
    뒤처럼 토큰 사이에 CR 이 있으면 그 레코드를 조용히 둘로 쪼갠다(#382)."""
    return sum(sum(1 for _ in open(p, encoding="utf-8", newline="\n")) for p in shard_paths(path))


def logical_sha256(path: Path | str) -> str:
    """전 shard 바이트를 순서대로 연결한 sha256 — 마이그레이션 무손실 검증용."""
    h = hashlib.sha256()
    for p in shard_paths(path):
        with open(p, "rb") as f:
            # 블록 크기는 **결과에 영향이 없다**(2026-08-05 측정: 4,000행 다중 shard 에서
            # 1<<20 / 2<<20 / 1<<21 / 1<<3 전부 같은 sha). 스트리밍 해시라 청크 경계가
            # 달라도 바이트 열이 같기 때문이다. 성능 상수일 뿐 계약이 아니다.
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
    return h.hexdigest()


def iter_jsonl_lines(path: Path | str, missing_ok: bool = False) -> Iterator[str]:
    """파싱 없는 raw 라인 스트림(개행 제거, 빈 줄 포함): 자체 파싱/오류집계 소비자용.

    `newline="\\n"` 로 열어 레코드 경계를 LF 하나로 고정한다(#382, count_jsonl 참고)."""
    for _, _, line in numbered_lines(path, missing_ok):
        yield line


def numbered_lines(path: Path | str, missing_ok: bool = False) -> Iterator[tuple[Path, int, str]]:
    """실제 파일과 그 안의 줄 번호를 함께 낸다. 빈 줄도 센다."""
    paths = shard_paths(path)
    if not paths and not missing_ok:
        raise FileNotFoundError(f"jsonl 없음(단일/분할 모두): {path}")
    for p in paths:
        with open(p, encoding="utf-8", newline="\n") as f:
            for number, line in enumerate(f, 1):
                yield p, number, line.rstrip("\n")


def iter_jsonl(path: Path | str, missing_ok: bool = False) -> Iterator[dict]:
    """논리 스트림 리더 — 단일 파일/분할 모두 투명 흡수, 빈 줄 skip."""
    for line in iter_jsonl_lines(path, missing_ok=missing_ok):
        if line.strip():
            yield json.loads(line)


# ── writer ──────────────────────────────────────────────────

class ShardedAppender:
    """shard-aware append writer (context manager).

    마지막 물리 파일에 이어 쓰고, 상한 초과 시 롤오버한다:
    현재 파일이 base형이면 base → {stem}.00{suffix} rename(기존 바이트 무변경) 후
    다음 번호 shard를 새로 연다. 기존 내용을 재분할하지 않으므로
    외부 증분 데이터의 '전량 재빌드 금지' 제약과 정합.
    """

    def __init__(self, path: Path | str, limit: int = None):
        self.logical = Path(path)
        if jsonl_sealed(self.logical):
            # 이어 쓰기는 도중에 멈춘 앞부분을 남기는 계약이다(#471). 전량 표지와 함께 쓸 수 없다.
            raise RuntimeError(
                f"완결 표지가 있는 파일에는 이어 쓰지 않는다: {self.logical}\n"
                "전량을 다시 쓰거나, 표지를 지우고 이어 쓴 뒤 seal_jsonl 로 다시 만든다.")
        self.limit = limit if limit is not None else SHARD_LIMIT
        paths = shard_paths(self.logical)
        self.logical.parent.mkdir(parents=True, exist_ok=True)
        self._open_current(paths[-1] if paths else self.logical)

    def _open_current(self, path: Path) -> None:
        """`path` 를 append 로 열고 size 와 구분 개행 필요 여부를 그 파일에서 읽는다.

        최초 열기와 롤오버가 이 한 곳을 공용한다(#471). 비어 있지 않은 파일이 개행으로
        끝나지 않으면(앞선 쓰기가 줄 중간에서 끊긴 잔재) 첫 `write_line` 이 구분 개행을
        먼저 쓴다. 거부하지 않고 구분하는 이유: 거부하면 한 번의 중단이 이 논리 파일의
        이후 모든 append 를 막는다. 구분하면 잘린 줄은 자기 줄에 고립된다. 뒤따르는 정상
        레코드의 저장 바이트는 보존되고 그 줄만 고치면 다시 읽힌다.

        개행만 빠진 완전한 레코드는 이 개행으로 복구된다. 열기만 하고 쓰지 않으면 파일은
        바뀌지 않는다.

        비어 있지 않은 기존 파일은 끝 바이트를 읽으므로 읽기 권한이 필요하다. 읽기에
        실패하면 어떤 바이트도 쓰기 전에 PermissionError 가 전파된다.

        단일 작성자를 전제한다: size 추적이 이미 인스턴스별이라 동시 작성자는 계약 밖이다.
        """
        self.current = path
        self.size = path.stat().st_size if path.exists() else 0
        self._pending_sep = False
        if self.size > 0:
            with open(path, "rb") as probe:
                probe.seek(-1, os.SEEK_END)
                self._pending_sep = probe.read(1) != b"\n"
        # newline="\n": 쓰기 계약을 읽기 계약(count_jsonl/iter_jsonl_lines)과 대칭으로
        # 만든다. Linux(os.linesep == "\n")에서는 바이트 출력을 바꾸지 않는다(#382).
        self._f = open(path, "a", encoding="utf-8", newline="\n")

    def _rollover(self):
        # close() 를 지워도 결과는 같다(2026-08-05 측정: 20KB 버퍼 잔류 상태에서도 첫 shard
        # 내용 동일). rename 이 inode 를 따라가고 `self._f` 재대입 시 옛 객체가 같은 inode 로
        # flush 되기 때문이다. **그래도 명시적으로 닫는다** — 그 등가성은 CPython 의 참조계수
        # 즉시 해제에 기대는 것이고, 다른 구현·다른 GC 타이밍에서는 성립하지 않는다.
        self._f.close()
        if self.current == self.logical:                     # base형 → .00 rename
            renamed = _shard_path(self.logical, 0)
            self.current.rename(renamed)
            self.current = renamed
        # maxsplit=1 이 계약이다. 논리 이름에 점이 있으면(chunks.v1.jsonl) 분할 stem 이
        # `chunks.v1.03` 이 되고 rsplit(".", 2)[1] 은 'v1' 을 집어 int() 에서 터진다.
        idx = int(self.current.stem.rsplit(".", 1)[1]) + 1
        self._open_current(_shard_path(self.logical, idx))

    def _close_tail(self) -> None:
        """개행 없이 끝난 기존 줄을 구분 개행으로 닫는다(#471). 닫을 것이 없으면 아무 일도 안 한다."""
        if self._pending_sep:
            self._f.write("\n")
            self.size += 1
            self._pending_sep = False

    def write_line(self, line: str):
        """개행 미포함 직렬화 라인 1개 기록."""
        nbytes = len(line.encode("utf-8")) + 1
        self._close_tail()
        if self.size > 0 and self.size + nbytes > self.limit:
            self._rollover()
            self._close_tail()                   # 롤오버 대상이 미종결 파일이었던 경우
        self._f.write(line + "\n")
        self.size += nbytes

    def write(self, rec) -> None:
        self.write_line(json.dumps(rec, ensure_ascii=False))

    def flush(self):
        self._f.flush()

    def close(self):
        self._f.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def write_jsonl_sharded(path: Path | str, records, limit: int = None) -> list[Path]:
    """전량 rewrite (기존 open('w') 대체). 총량이 상한 이하면 base 단일 파일,
    초과면 전부 번호 shard로 기록하고 base·잉여 구 shard를 제거한다.
    반환: 기록된 물리 파일 목록.

    주의: str 레코드는 이미 직렬화된 JSON 라인으로 간주해 그대로 기록한다
    (dict만 json.dumps. 구 write_jsonl은 str도 dumps했음).

    **새 판본을 임시 파일에 다 쓴 뒤에 바꿔 넣는다(#1022).** 종전에는 원래 파일을 비우고 썼다. 레코드 하나가
    직렬화되지 않으면 그 앞까지만 담긴 파일이 줄 경계에서 끝나 정상으로 읽혔다. 지금은 쓰는 도중에
    실패하거나 멈추면 구 판본이 그대로 남는다. 바꿔 넣는 도중에 멈추면 :func:`shard_paths` 가 거부하는
    상태가 남고, 원본에서 같은 쓰기를 다시 하면 닫힌다(:func:`_swap_in`). 자기 파일을 읽어 고치는 쓰기는
    그 상태를 읽지 못하므로 다시 해도 닫히지 않는다. 표지가 있던 파일은 새 판본의 표지를 얻는다.

    보장은 프로세스의 중단까지다. 전원 상실 때 여러 이름 바꾸기의 순서까지 보장하지는 않는다. 옮기기 전의
    fsync 는 이름만 새것이고 내용이 빈 파일이 남는 것을 막는다. 심볼릭 링크는 따라가지 않고 그 자리를 새
    파일로 바꾼다. 구 판본의 권한 비트를 이어받는다. 쓰는 쪽은 하나다."""
    path = Path(path)
    limit = limit if limit is not None else SHARD_LIMIT
    path.parent.mkdir(parents=True, exist_ok=True)
    # stem 을 glob 에 보간하지 않는다 — `foo[bar]` 처럼 메타문자가 있으면 실재하는
    # 구 shard 를 못 찾아 정리에서 빠진다(shard_paths 와 같은 함정의 형제, 2026-08-13
    # 리뷰 지적). shard_paths 와 같은 scandir+정규식 열거를 공유하되, 여기서는 stray
    # 를 거부하지 않고(rewrite 정리는 raise 할 이유가 없다) 2자리 shard 집합만 쓴다.
    old_shards, _ = _scan_shard_candidates(path)
    # 조각을 먼저 본다. 멈춘 다시 쓰기가 남긴 빈 base 의 권한은 구 판본의 것이 아니다.
    old = sorted(old_shards) or ([path] if path.exists() else [])
    mode = old[0].stat().st_mode & 0o777 if old else None
    staged: list[Path] = []
    size, f = 0, None

    with _staging(path) as tmp:
        def _open_next():
            nonlocal f
            if staged:
                _shard_path(path, len(staged))       # 개수 상한 검사
            staged.append(tmp / f"{len(staged):02d}")
            f = open(staged[-1], "w", encoding="utf-8", newline="\n")

        def _finish():
            f.flush()
            os.fsync(f.fileno())
            f.close()

        try:
            _open_next()
            for rec in records:
                line = rec if isinstance(rec, str) else json.dumps(rec, ensure_ascii=False)
                nbytes = len(line.encode("utf-8")) + 1
                if size > 0 and size + nbytes > limit:
                    _finish()
                    _open_next()
                    size = 0
                f.write(line + "\n")
                size += nbytes
            _finish()
        finally:
            if f is not None:
                f.close()
        if mode is not None:
            for part in staged:
                os.chmod(part, mode)
        # 옛 표지를 지우면 그 표지가 알리던 옛 파일의 잘림이 정상으로 돌아온다. 그대로 두면 새 표지를 쓰기
        # 전에 멈춘 새 판본이 뒤에 잘렸을 때 옛 표지와 맞을 수 있다. 그래서 다시 쓰는 중이라고 적는다.
        sealed = jsonl_sealed(path)
        if sealed:
            _write_seal(path, None)
        written = _swap_in(path, staged, old_shards)
        if sealed:
            _write_seal(path, written)
        return written


def _swap_in(path: Path, staged: list[Path], old_shards: list[Path]) -> list[Path]:
    """다 쓴 임시 파일을 제자리로 옮긴다. 반환: 새 물리 파일 목록.

    파일 여럿을 한 번에 바꾸는 연산은 없다. 그래서 도중의 상태를 모두 :func:`shard_paths` 가 거부하는
    상태로 만든다. 순서가 계약이다.

    - 새 판본이 파일 하나: base 를 한 번에 바꾼다. 구 shard 가 남아 있는 동안은 공존이라 거부된다.
    - 새 판본이 shard 여럿이고 구 판본이 있다: base 를 끝까지 남긴다. 구 판본이 shard 였으면 빈 base 를 먼저
      둔다. 구 shard 와 새 shard 가 섞인 채 번호가 이어지는 상태를 공존으로 거부하기 위해서다.
    - 구 판본이 없다: 번호가 큰 것부터 옮겨 `00` 을 마지막에 둔다. 그때까지 번호가 `00` 부터 이어지지 않는다.
      빈 base 를 두면 그 순간이 빈 정상 판본으로 읽힌다.
    """
    if len(staged) == 1:
        os.replace(staged[0], path)
        for stale in old_shards:
            stale.unlink(missing_ok=True)
        return [path]
    targets = [_shard_path(path, i) for i in range(len(staged))]
    if old_shards:
        path.touch()
    for tmp, target in reversed(list(zip(staged, targets, strict=True))):
        os.replace(tmp, target)
    for stale in set(old_shards) - set(targets):
        stale.unlink(missing_ok=True)
    path.unlink(missing_ok=True)
    return targets


def write_jsonl(path: Path, records: list) -> None:
    """기존 API 호환 — shard-aware rewrite로 위임."""
    write_jsonl_sharded(path, records)
