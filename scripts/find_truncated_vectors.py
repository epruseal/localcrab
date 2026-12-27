#!/usr/bin/env python3
"""로컬 폴백이 앞부분만 임베딩해 저장한 긴 글의 벡터를 찾는다(#967). 저장소에 쓰지 않는다.

#657 전의 로컬 GGUF 폴백은 512토큰을 넘는 입력의 뒷부분을 알리지 않고 버렸다. 이 도구는 백업 세트의
DB 파일에서 그런 벡터를 찾아 실행 폴더에 적는다. 벡터를 바꾸지는 않는다. 설계: docs/issue-967-truncated-vectors.md

    python scripts/find_truncated_vectors.py --db <백업 세트>/single.db --run-dir <새 폴더>

- 백업 사본만 받는다. 파일 옆에 -wal, -shm, -journal이 있으면 쓰는 중인 DB로 보고 거부한다.
- 글은 설정한 원격 임베딩 서버(OPENAI_API_BASE) 하나로만 보낸다. 요청은 한 번에 하나다.
- 화면에는 건수만 낸다. id는 실행 폴더의 rows.jsonl에 적는다. 글은 어디에도 적지 않는다.
- 같은 명령을 다시 실행하면 끝낸 행을 건너뛰고 이어서 한다.

종료 코드: 0 끝냄, 1 거부하거나 멈춤, 3 시간 제한으로 일부만 함.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import heapq
import json
import os
import sqlite3
import sys
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import numpy as np

from opencrab.config import expand_user_path, user_path
from opencrab.stores import resilient_embedding
from opencrab.stores._graph_common import IDENT_RE
from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction

VERSION = 1
# 옛 폴백이 읽은 토큰 수. 시작 토큰은 들어가고 끝 토큰은 잘렸다.
LIMIT = 512
# 원격 모델(KURE-v1)의 한도. 넘는 창은 원격도 자르므로 비교하지 않는다.
REMOTE_LIMIT = 8192
# 글 전체의 벡터와 이만큼 가까우면 앞부분과 견주지 않고 정상으로 센다.
SAME = 0.999
# 전체와 앞부분 가운데 한쪽이 이만큼 더 가까워야 가른다.
MARGIN = 0.01
# 앞부분과 이만큼 가까워야 잘림으로 확정한다. #657 뒤에 창으로 나눠 합친 정상 벡터도 앞부분 쪽에 가까울 수 있다.
HEAD = 0.99
# 어느 쪽과도 이만큼 가깝지 않으면 다른 모델이나 다른 글에서 온 벡터로 보고 보류한다.
NEAR = 0.9
# 원격 모델이 저장 때와 같은지 보는 짧은 글의 수와 기준.
CONTROL_ROWS = 50
CONTROL_SAME = 0.99
CONTROL_SHARE = 0.95
# 원격이 긴 입력을 스스로 자르는지 볼 때 가장 긴 창의 끝에 덧붙이는 글자 수.
TAIL_CHARS = 1000

CUT, NORMAL, HOLD = "cut", "normal", "hold"
REPORT_SECONDS = 60.0


class StopRunError(RuntimeError):
    """비교를 이어갈 수 없다. 문장에 글, 주소와 경로를 넣지 않는다."""


class RemoteError(StopRunError):
    """원격이 답하지 않았거나 답을 쓸 수 없다."""


# ---------------------------------------------------------------------------
# 토큰
# ---------------------------------------------------------------------------


class Tokenizer:
    """폴백 모델의 토크나이저. 어휘만 올리고 가중치는 읽지 않는다."""

    def __init__(self, model_path: str) -> None:
        from llama_cpp import Llama

        if not model_path or not os.path.isfile(model_path):
            raise StopRunError("폴백 모델 파일이 없다(LOCAL_GGUF_PATH 또는 --model)")
        try:
            self._llm = Llama(model_path=model_path, vocab_only=True, n_ctx=64, n_batch=64, verbose=False)
        except Exception:
            # 라이브러리의 예외 문장은 경로를 담는다.
            raise StopRunError("폴백 모델의 어휘를 읽지 못했다") from None

    def count(self, text: str) -> int:
        """시작과 끝 토큰을 넣은 토큰 수. 옛 폴백이 센 방법과 같다."""
        try:
            return len(self._llm.tokenize(text.encode("utf-8")))
        except (RuntimeError, UnicodeEncodeError):
            # 라이브러리의 예외 문장은 글을 담는다.
            raise ValueError("토큰을 세지 못했다") from None


def may_exceed(text: str) -> bool:
    """토큰을 세지 않고 거르는 검사. 조각 하나는 글자 하나보다 짧지 않다. 토크나이저가 정규화를 어디까지
    하는지에 기대지 않게 정규화 앞뒤의 글자 수 가운데 큰 쪽을 쓴다. 앞에 붙는 빈칸, 시작과 끝 토큰까지 더해도
    한도 안이면 넘을 수 없다."""
    return max(len(text), len(unicodedata.normalize("NFKC", text))) + 3 > LIMIT


def head(tokenizer: Any, text: str, most: int = LIMIT + 1) -> str:
    """``most`` 토큰(시작과 끝 토큰을 넣어 센 수) 안에 드는 가장 긴 앞부분. 옛 폴백은 끝 토큰 없이 512개를
    읽었으므로 기본값이 하나 크다."""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if tokenizer.count(text[:middle]) <= most:
            low = middle
        else:
            high = middle - 1
    return text[:low]


# ---------------------------------------------------------------------------
# 원격
# ---------------------------------------------------------------------------


class _Checked:
    """원격 하나. 응답의 개수, 차원, 유한성과 영벡터를 확인한다."""

    def __init__(self, embed: Callable[[list[str]], list[list[float]]], dim: int) -> None:
        self._embed, self._dim = embed, dim

    def __call__(self, input: list[str]) -> list[list[float]]:  # noqa: A002
        vectors = self._embed(input)
        if len(vectors) != len(input):
            raise ValueError("응답의 벡터 수가 다르다")
        for vector in vectors:
            if len(vector) != self._dim:
                raise ValueError("응답의 차원이 다르다")
            norm = float(np.linalg.norm(np.asarray(vector, dtype=np.float64)))
            if not abs(norm - 1.0) < 1e-3:  # NaN도 여기에 걸린다
                raise ValueError("응답이 쓸 수 있는 벡터가 아니다")
        return vectors


REMOTE_FAILED = "원격 임베딩이 실패했다. 폴백을 쓰지 않고 멈춘다. 같은 명령으로 이어서 할 수 있다"


def _no_fallback(_input: list[str]) -> list[list[float]]:
    raise RemoteError(REMOTE_FAILED)


class Remote:
    """지금의 쓰기와 같은 방법(9000자 창과 평균)으로 임베딩하되 원격 하나만 쓴다."""

    def __init__(self, embed: Callable[[list[str]], list[list[float]]], dim: int) -> None:
        self._one = _Checked(embed, dim)
        # 실패한 뒤의 확인 요청이 건너뜀 없이 나가게 한다.
        self._chain = ResilientEmbeddingFunction(primary=self._one, fallback=_no_fallback, health_ttl=0, max_backoff=0)

    def whole(self, text: str) -> np.ndarray:
        return np.asarray(self._chain([text])[0], dtype=np.float32)

    def parts(self, texts: list[str]) -> list[np.ndarray]:
        """글마다 나누지 않고 한 번에 임베딩한다."""
        try:
            return [np.asarray(vector, dtype=np.float64) for vector in self._one(texts)]
        except Exception:
            raise RemoteError(REMOTE_FAILED) from None


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    a, b = np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)
    norm = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(a @ b) / norm if norm > 0 else float("nan")


def classify(same: float, cut: float | None, unsplit: float | None = None) -> tuple[str, str]:
    """(분류, 사유). ``same``은 글 전체의 벡터, ``cut``은 앞부분의 벡터, ``unsplit``은 9000자로 나누지 않고
    원격에 한 번에 넣은 벡터와의 유사도다."""
    if same >= SAME:
        return NORMAL, "same"
    if cut is None or not max(same, cut, same if unsplit is None else unsplit) >= NEAR:
        return HOLD, "far"
    # 잘렸다고 하려면 뒷부분까지 읽은 어느 벡터보다도 앞부분에 가까워야 한다.
    if cut - (same if unsplit is None else max(same, unsplit)) >= MARGIN:
        return (CUT if cut >= HEAD else HOLD), "head"
    if unsplit is not None and unsplit - same >= MARGIN:
        return HOLD, "unsplit"
    if same - cut >= MARGIN:
        return NORMAL, "whole"
    return HOLD, "close"


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------


def _sha(value: str | bytes | None) -> str:
    if value is None:
        return "null"
    return hashlib.sha256(value.encode("utf-8", "surrogatepass") if isinstance(value, str) else bytes(value)).hexdigest()


class Source:
    """백업 사본의 벡터 표. ``immutable``로 열어 옆에 아무 파일도 만들지 않는다."""

    def __init__(self, path: Path, table: str, dim: int) -> None:
        from opencrab.stores.sqlite_vec_store import _declared_dim, _is_vec0
        from opencrab.versions.admin import connect_read

        if not path.is_file():
            raise StopRunError("DB 파일이 없다")
        # -wal은 링크가 아니라 원본 옆에 생긴다.
        path = path.resolve()
        self.path = path
        if self._in_use():
            raise StopRunError("DB 옆에 -wal, -shm이나 -journal이 있다. 백업 세트의 사본을 준다")
        if not IDENT_RE.match(table):
            raise StopRunError("벡터 표 이름이 올바르지 않다")
        self.table, self.dim = table, dim
        self.identity = {**self._stat(), "table": table, "dim": dim}
        self.conn = connect_read(path, immutable=True)
        try:
            self.conn.execute("PRAGMA query_only=ON")
            row = self.conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()
            if row is None or not _is_vec0(row[0]) or _declared_dim(row[0]) != dim:
                raise StopRunError("설정한 이름과 차원의 벡터 표가 없다")
            self.incarnations = self._incarnations()
        except BaseException:
            self.close()  # #985: 만들다 만 객체는 부른 쪽이 닫지 못한다.
            raise

    def _in_use(self) -> bool:
        return any(Path(f"{self.path}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal"))

    def _stat(self) -> dict[str, int]:
        stat = self.path.stat()
        return {"bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns}

    def require_unchanged(self) -> None:
        if self._in_use() or not self._stat().items() <= self.identity.items():
            raise StopRunError("진단하는 동안 DB 파일이 바뀌었다. 백업 세트의 사본으로 새 폴더에서 다시 한다")

    def _incarnations(self) -> dict[str, str]:
        if "incarnation" not in {row[1] for row in self.conn.execute("PRAGMA table_info(packs)")}:
            return {}
        return dict(self.conn.execute("SELECT pack_id, incarnation FROM packs"))

    def texts(self) -> Iterator[tuple[Any, Any, Any]]:
        # 벡터 열을 읽지 않으면 훑는 비용이 작다.
        return self.conn.execute(f"SELECT node_id, pack_id, document FROM {self.table}")  # noqa: S608

    def protected(self, ids: list[str]) -> set[str]:
        """판본이 소유했거나 예약된 id. 저장소가 이 벡터의 변경을 거부한다(#808)."""
        from opencrab.versions.owned import is_reserved, owned_source_ids

        return owned_source_ids(self.conn, ids) | {value for value in ids if is_reserved(value)}

    def row(self, node_id: str) -> dict[str, Any]:
        pack, vector, text, meta = self.conn.execute(
            f"SELECT pack_id, embedding, document, metadata FROM {self.table} WHERE node_id = ?",  # noqa: S608
            (node_id,),
        ).fetchone()
        blob = bytes(vector)
        return {
            "text": text, "vector": np.frombuffer(blob, dtype="<f4"),
            "record": {"id": node_id, "pack": pack, "incarnation": self.incarnations.get(pack),
                       "text_sha": _sha(text), "vector_sha": _sha(blob), "meta_sha": _sha(meta)},
        }

    def close(self) -> None:
        self.conn.close()


# ---------------------------------------------------------------------------
# 실행 폴더
# ---------------------------------------------------------------------------


def _write_json(path: Path, value: Any) -> None:
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


class Run:
    """실행 폴더. ``manifest.json``의 ``complete``가 참일 때만 끝난 진단이다."""

    def __init__(self, folder: Path, binding: dict[str, Any]) -> None:
        self.folder = folder
        self.manifest_path = folder / "manifest.json"
        self.rows_path = folder / "rows.jsonl"
        # 잠그기 전에는 아무것도 적지 않는다. 처음 만드는 중에 죽었으면 빈 rows.jsonl과 manifest.tmp가 남는다.
        if not self.manifest_path.exists():
            if folder.exists() and {item.name for item in folder.iterdir()} - {"rows.jsonl", "manifest.tmp"}:
                raise StopRunError("실행 폴더가 비어 있지 않다")
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._handle = self.rows_path.open("a", encoding="utf-8")
        try:
            self._open(binding)
        except BaseException:
            self._handle.close()
            raise

    def _open(self, binding: dict[str, Any]) -> None:
        try:
            fcntl.flock(self._handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise StopRunError("같은 실행 폴더를 다른 실행이 쓰고 있다") from None
        if self.manifest_path.exists():
            self.manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        elif self.rows_path.stat().st_size:
            raise StopRunError("실행 폴더에 manifest.json 없이 행 기록만 있다. 새 폴더를 준다")
        else:
            self.manifest = {"binding": binding, "scan": None, "control": None, "complete": False}
            self.save()
        if self.manifest.get("binding") != binding:
            raise StopRunError("실행 폴더가 다른 DB, 원격, 모델이나 기준으로 만든 것이다. 새 폴더를 준다")
        if self.manifest["complete"] and self.manifest["rows_sha256"] != self._digest():
            raise StopRunError("끝난 진단의 행 기록이 바뀌었다. 새 폴더에서 다시 한다")
        self.done = self._load_rows()

    def _digest(self) -> str:
        with self.rows_path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    def save(self) -> None:
        _write_json(self.manifest_path, self.manifest)

    def _load_rows(self) -> dict[str, str]:
        """끝낸 행의 분류. 강제 종료로 잘린 마지막 줄은 지우고 그 행을 다시 한다."""
        out, end = {}, 0
        with self.rows_path.open("r+b") as handle:
            for line in handle:
                if not line.endswith(b"\n"):
                    break
                end += len(line)
                record = json.loads(line)
                out[record["id"]] = f"{record['class']}:{record['reason']}"
            handle.truncate(end)
        return out

    def add(self, record: dict[str, Any]) -> None:
        self._handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        self._handle.flush()
        self.done[record["id"]] = f"{record['class']}:{record['reason']}"

    def finish(self) -> None:
        os.fsync(self._handle.fileno())
        self.manifest.update(complete=True, rows=len(self.done), rows_sha256=self._digest())
        self.save()

    def close(self) -> None:
        self._handle.close()


# ---------------------------------------------------------------------------
# 진단
# ---------------------------------------------------------------------------


def scan(source: Source, tokenizer: Any) -> dict[str, Any]:
    """견줄 행과 대조군을 고른다. 순서를 id의 해시로 정해, 일부만 끝나도 치우치지 않은 표본이 된다."""
    counts: Counter[str] = Counter()
    long_rows: list[tuple[str, str, int]] = []

    def short_rows() -> Iterator[tuple[str, str]]:
        for node_id, pack, text in source.texts():
            counts["rows"] += 1
            if not isinstance(text, str) or not text.strip():
                counts["no_text"] += 1
                continue
            key = _sha(node_id)
            if may_exceed(text):
                counts["tokenized"] += 1
                try:
                    tokens = [tokenizer.count(window) for window in resilient_embedding._split_windows(text)]
                    # 9000자 분할이 없던 때의 폴백은 글 전체를 512토큰에서 잘랐다.
                    cuttable = max(tokens) > LIMIT or len(tokens) > 1 and tokenizer.count(text) > LIMIT
                except ValueError:
                    counts["tokenize_failed"] += 1
                    continue
                if cuttable:
                    counts["long"] += 1
                    if not pack:
                        counts["long_unowned"] += 1
                    elif max(tokens) > REMOTE_LIMIT:
                        counts["long_over_remote_limit"] += 1
                    else:
                        long_rows.append((key, node_id, max(tokens)))
                    continue
            yield key, node_id

    control = heapq.nsmallest(CONTROL_ROWS, short_rows())
    protected = source.protected([node_id for _, node_id, _ in long_rows])
    counts["long_protected"] = len(protected)
    chosen = sorted(row for row in long_rows if row[1] not in protected)
    return {"counts": dict(counts), "control": [node_id for _, node_id in control],
            "longest": max(chosen, key=lambda row: row[2])[1] if chosen else None,
            "candidates": [node_id for _, node_id, _ in chosen]}


def check_control(source: Source, remote: Remote, ids: list[str]) -> dict[str, Any]:
    """잘릴 수 없는 짧은 글로 원격 모델이 저장 때와 같은지 본다."""
    if not ids:
        raise StopRunError("원격 모델을 확인할 짧은 글이 없다")
    values = []
    for node_id in ids:
        row = source.row(node_id)
        values.append(cosine(row["vector"], remote.whole(row["text"])))
    values.sort()
    share = sum(value >= CONTROL_SAME for value in values) / len(values)
    result = {"rows": len(values), "share": round(share, 4), "min": round(values[0], 6),
              "median": round(values[len(values) // 2], 6), "passed": share >= CONTROL_SHARE}
    return result


def reads_to_the_end(source: Source, tokenizer: Any, remote: Remote, node_id: str) -> bool:
    """원격이 가장 긴 창을 끝까지 읽는지 본다. 끝에 다른 글자를 덧붙여도 벡터가 그대로면 그 앞에서 자른 것이다.
    그런 원격과 견주면 잘린 벡터가 정상으로 나온다."""
    window = max(resilient_embedding._split_windows(source.row(node_id)["text"]), key=tokenizer.count)
    # 덧붙인 뒤에도 원격 모델의 한도 안에 들게 한다.
    base = head(tokenizer, window, REMOTE_LIMIT - TAIL_CHARS - 1)
    alone, longer = remote.parts([base, f"{base} {base[:TAIL_CHARS][::-1]}"])
    return cosine(alone, longer) < SAME


def examine(source: Source, tokenizer: Any, remote: Remote, node_id: str) -> dict[str, Any]:
    row = source.row(node_id)
    text, stored = row["text"], row["vector"]
    windows = resilient_embedding._split_windows(text)
    whole = remote.whole(text)
    same, cut, unsplit = cosine(stored, whole), None, None
    if not same >= SAME:
        vectors = remote.parts([head(tokenizer, window) for window in windows])
        cut = cosine(stored, np.mean(vectors, axis=0))
        if len(windows) > 1:
            # 9000자 분할이 없던 때의 폴백과 원격. 둘 다 글 전체를 한 번에 받아 자기 한도에서 잘랐다.
            first, once = remote.parts([head(tokenizer, text), head(tokenizer, text, REMOTE_LIMIT)])
            cut, unsplit = max(cut, cosine(stored, first)), cosine(stored, once)
    kind, reason = classify(same, cut, unsplit)
    record = {**row["record"], "class": kind, "reason": reason, "windows": len(windows), "same": round(same, 6),
              "cut": None if cut is None else round(cut, 6), "unsplit": None if unsplit is None else round(unsplit, 6)}
    if reason == "head":
        # 판단의 근거로 새 벡터를 함께 둔다. 고치기(repair-rows --rebuild-vectors)는 지금의 글로 다시 만든다.
        blob = whole.astype("<f4").tobytes()
        record.update(new_vector=base64.b64encode(blob).decode("ascii"), new_vector_sha=_sha(blob))
    return record


def examine_or_hold(source: Source, tokenizer: Any, remote: Remote, node_id: str, probe: str) -> dict[str, Any]:
    """원격이 이 글에서만 두 번 실패하면 보류로 적고 넘어간다. 짧은 글도 실패하면 원격이 죽은 것이므로 멈춘다."""
    for _ in range(2):
        try:
            return examine(source, tokenizer, remote, node_id)
        except RemoteError:
            remote.whole(source.row(probe)["text"])
    return {**source.row(node_id)["record"], "class": HOLD, "reason": "remote_failed"}


def summary(run: Run, total: int) -> dict[str, Any]:
    kinds = Counter(run.done.values())
    return {"candidates": total, "done": len(run.done),
            CUT: sum(n for key, n in kinds.items() if key.startswith(CUT)),
            NORMAL: sum(n for key, n in kinds.items() if key.startswith(NORMAL)),
            HOLD: {key.split(":")[1]: n for key, n in sorted(kinds.items()) if key.startswith(HOLD)}}


def diagnose(
    source: Source, tokenizer: Any, remote: Remote, run: Run, *, max_seconds: float | None = None,
    say: Callable[[str], None] = print, clock: Callable[[], float] = time.monotonic,
) -> bool:
    """끝까지 했으면 True, 시간 제한으로 멈췄으면 False."""
    if run.manifest["complete"]:
        say(json.dumps({"complete": True, **summary(run, len(run.manifest["scan"]["candidates"]))}, ensure_ascii=False))
        return True
    begun = clock()
    if run.manifest["scan"] is None:
        run.manifest["scan"] = scan(source, tokenizer)
        run.save()
    found = run.manifest["scan"]
    say(json.dumps({"scan": found["counts"], "candidates": len(found["candidates"]),
                    "seconds": round(clock() - begun, 1)}, ensure_ascii=False))
    # 재개할 때도 다시 본다. 그 사이 원격의 모델이 바뀌었을 수 있다.
    run.manifest["control"] = check_control(source, remote, found["control"])
    run.save()
    say(json.dumps({"control": run.manifest["control"]}, ensure_ascii=False))
    if not run.manifest["control"]["passed"]:
        raise StopRunError("짧은 글의 벡터가 원격과 다르다. 원격 모델이 저장 때와 다르므로 비교하지 않는다")
    if found["longest"] and not reads_to_the_end(source, tokenizer, remote, found["longest"]):
        raise StopRunError("원격이 긴 글의 뒷부분을 읽지 않는다. 비교하면 잘린 벡터가 정상으로 나오므로 멈춘다")

    todo = [node_id for node_id in found["candidates"] if node_id not in run.done]
    started = said = clock()
    for index, node_id in enumerate(todo, 1):
        run.add(examine_or_hold(source, tokenizer, remote, node_id, found["control"][0]))
        now = clock()
        if now - said >= REPORT_SECONDS and index < len(todo):
            said = now
            say(json.dumps({**summary(run, len(found["candidates"])),
                            "minutes_left": round((now - started) / index * (len(todo) - index) / 60, 1)},
                           ensure_ascii=False))
        if max_seconds is not None and now - begun >= max_seconds and index < len(todo):
            say(json.dumps({"complete": False, **summary(run, len(found["candidates"])),
                            "minutes_left": round((now - started) / index * (len(todo) - index) / 60, 1)},
                           ensure_ascii=False))
            return False
    source.require_unchanged()
    run.finish()
    say(json.dumps({"complete": True, **summary(run, len(found["candidates"]))}, ensure_ascii=False))
    return True


def binding(source: Source, model: str, endpoint: str, model_path: str) -> dict[str, Any]:
    """이어서 할 때 같아야 하는 것. 주소는 해시로만 적는다."""
    return {
        "version": VERSION, "db": source.identity, "remote_model": model, "remote_sha": _sha(endpoint),
        "tokenizer_bytes": os.path.getsize(model_path),
        "window": [resilient_embedding.EMBED_WINDOW_CHARS, resilient_embedding._WINDOW_MIN_TAIL],
        "criteria": {"limit": LIMIT, "remote_limit": REMOTE_LIMIT, "same": SAME, "margin": MARGIN, "head": HEAD, "near": NEAR,
                     "control": [CONTROL_ROWS, CONTROL_SAME, CONTROL_SHARE, TAIL_CHARS]},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--db", required=True, type=user_path, help="백업 세트의 DB 파일(벡터 표가 든 파일)")
    parser.add_argument("--run-dir", required=True, type=user_path, help="결과를 둘 폴더. 이어서 할 때는 같은 폴더")
    parser.add_argument("--remote-index", type=int, default=0, help="OPENAI_API_BASE 목록에서 쓸 원격의 순서(0부터)")
    parser.add_argument("--model", type=expand_user_path, default=None, help="폴백 GGUF 파일. 없으면 설정이나 기본 위치의 파일")
    parser.add_argument("--max-seconds", type=float, default=None, help="이 시간이 지나면 멈춘다. 이어서 할 수 있다")
    args = parser.parse_args(argv)

    from opencrab.config import get_settings
    from opencrab.stores.llamacpp_embedding import _HF_FILENAME, _default_gguf_dir
    from opencrab.stores.openai_embedding import OpenAIEmbeddingFunction

    settings = get_settings()
    source = run = None
    try:
        endpoints = settings.openai_api_bases
        if not 0 <= args.remote_index < len(endpoints):
            raise StopRunError("그 순서의 원격이 설정에 없다")
        endpoint = endpoints[args.remote_index]
        model_path = args.model or settings.local_gguf_path or os.path.join(_default_gguf_dir(), _HF_FILENAME)
        source = Source(args.db, settings.vector_collection, settings.embed_dim)
        tokenizer = Tokenizer(model_path)
        run = Run(args.run_dir, binding(source, settings.openai_embed_model, endpoint, model_path))
        remote = Remote(OpenAIEmbeddingFunction(
            api_base=endpoint, model=settings.openai_embed_model, dim=settings.embed_dim,
            timeout=settings.openai_timeout, api_key=settings.openai_api_key), settings.embed_dim)
        return 0 if diagnose(source, tokenizer, remote, run, max_seconds=args.max_seconds,
                             say=lambda line: print(line, flush=True)) else 3
    except (StopRunError, sqlite3.Error) as exc:
        # SQLite의 문장은 경로나 글을 담을 수 있어 형 이름만 낸다.
        print(f"멈춤: {exc if isinstance(exc, StopRunError) else type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        if run is not None:
            run.close()
        if source is not None:
            source.close()


if __name__ == "__main__":
    raise SystemExit(main())
