#!/usr/bin/env python3
"""실제 질의 평가 도구(#663). 설명과 자료 형식은 docs/issue-663-query-eval.md에 있다.

    prepare --set DIR --copy DIR                       백업 세트로 질의용 사본을 만든다
    pool    --copy DIR --questions F --vectors F --out DIR   여러 길로 판정할 후보를 모은다
    run     --copy DIR --questions F --vectors F --out F [--auto-pack]   셋의 질의를 돌려 결과 id를 남긴다
    confirm --copy DIR --questions F RUN               실행 뒤에 적은 정답이 그 사본에 있는지 확인해 RUN에 남긴다
    score   --questions F RUN [RUN]                    지표를 낸다. 실행이 둘이면 견준다

질의와 정답은 비공개 자료다. 표준 출력과 오류 출력에는 질의 번호, 정해진 오류 코드와 집계만 낸다. 만드는 파일은
소유자만 읽는다.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import logging
import math
import os
import random
import re
import sqlite3
import stat
import subprocess
import sys
import traceback
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
FORMAT = 1
MARK = "query-eval.json"
DB_FILES = ("single.db", "billing.db")
TYPES = ("identifier", "concept", "situation", "short", "context")
KINDS = ("node", "source", "row", "document")
STATUSES = ("answered", "no_answer", "undecided")
FIELDS = {"id", "question", "args", "type", "domain", "origin", "split", "status", "answers", "rejected",
          "no_answer_reason", "tags", "note"}
REQUIRED = {"id", "question", "type", "origin", "split", "status"}
ARGS = {"pack_ids", "spaces"}
LIMIT = 10
QUESTION_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")  # 공개 출력에 나온다. 묶음의 이름(tags)도 같은 모양이다
HITS_AT = (1, 3, 5, 10)
POOL_DEPTH = 20
POOL_TEXT = 4000


Ident = tuple[str, str, str]  # (팩, 종류, id)


class EvalError(Exception):
    """정해진 오류 코드와 질의 번호만 싣는다. 자료의 글, 팩과 id를 싣지 않는다."""

    def __init__(self, code: str, questions: list[str] | None = None) -> None:
        super().__init__(code + (": " + ", ".join(questions) if questions else ""))
        self.code = code


# ---------------------------------------------------------------- 자료 형식


def _ident(value: Any) -> Ident:
    if not (isinstance(value, dict) and set(value) == {"pack", "kind", "id"} and value["kind"] in KINDS
            and all(isinstance(v, str) and v for v in value.values())):
        raise ValueError
    return value["pack"], value["kind"], value["id"]


def _check_question(row: Any) -> None:
    if not isinstance(row, dict) or not REQUIRED <= set(row) <= FIELDS:
        raise ValueError
    if not all(isinstance(row[k], str) and row[k].strip() for k in REQUIRED):
        raise ValueError
    if not QUESTION_ID.fullmatch(row["id"]):
        raise ValueError
    if row["type"] not in TYPES or row["origin"] not in ("log", "written") or row["split"] not in ("dev", "test"):
        raise ValueError
    args = row.get("args", {})
    if not isinstance(args, dict) or not set(args) <= ARGS or not all(
        isinstance(v, list) and v and all(isinstance(x, str) for x in v) for v in args.values()
    ):
        raise ValueError
    tags = row.get("tags", [])
    if not isinstance(tags, list) or not all(QUESTION_ID.fullmatch(t) for t in tags) or len(set(tags)) != len(tags):
        raise ValueError
    answers = row.get("answers", [])
    if row["status"] not in STATUSES or (row["status"] == "answered") != bool(answers):
        raise ValueError
    if (row["status"] == "no_answer") != bool(row.get("no_answer_reason")):
        raise ValueError
    good: set[Ident] = set()
    for answer in answers:
        if set(answer) != {"grade", "ids"} or answer["grade"] not in (1, 2) or not answer["ids"]:
            raise ValueError
        ids = {_ident(i) for i in answer["ids"]}
        if ids & good:  # 한 id가 정답 둘에 있으면 어느 정답을 맞힌 것인지 정할 수 없다
            raise ValueError
        good |= ids
    if good & {_ident(i) for i in row.get("rejected", [])}:
        raise ValueError


def load_questions(path: Path) -> list[dict[str, Any]]:
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            _check_question(row)
        except (ValueError, TypeError, KeyError, AttributeError):
            raise EvalError(f"question_format line {number}") from None
        rows.append(row)
    if not rows or len({r["id"] for r in rows}) != len(rows):
        raise EvalError("question_ids")
    return rows


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def input_digest(rows: list[dict[str, Any]]) -> str:
    """질의 입력만의 해시. 판정이 바뀌어도 그대로다."""
    return _digest(sorted([r["id"], r["question"], r.get("args", {})] for r in rows))


def judgment_digest(rows: list[dict[str, Any]]) -> str:
    return _digest(sorted([r["id"], r["status"], r.get("answers", []), r.get("rejected", [])] for r in rows))


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(text)


# ---------------------------------------------------------------- 사본


def _inside(a: Path, b: Path) -> bool:
    return a == b or b in a.parents


def _sha_copy(source: Path, target: Path) -> str:
    digest = hashlib.sha256()
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with source.open("rb") as src, os.fdopen(fd, "wb") as dst:
        while block := src.read(1 << 22):
            digest.update(block)
            dst.write(block)
    return digest.hexdigest()


def _bind(root: Path) -> None:
    """사본의 결속 행과 결속 파일 셋을 사본의 경로로 쓴다. 결속의 규칙은 _single_file.validate_single_file_binding이다."""
    db = root / "single.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute("UPDATE single_file_metadata SET root=?, database_path=?", (str(root), str(db)))
        conn.commit()
        rows = conn.execute("SELECT db_uuid, generation FROM single_file_metadata").fetchall()
    finally:
        conn.close()
    if len(rows) != 1:
        raise EvalError("copy_binding")
    ident = {"db_uuid": rows[0][0], "generation": rows[0][1]}
    base = {"root": str(root), "database": str(db), **ident}
    manifest = json.dumps(base, sort_keys=True)
    digest = hashlib.sha256(manifest.encode()).hexdigest()
    _write_private(root / "manifest.json", manifest)
    _write_private(root / "marker.json", json.dumps({**ident, "manifest_digest": digest}))
    _write_private(root / "ledger.json", json.dumps({**base, "manifest_digest": digest, "state": "authorized"}))


def _configured_roots() -> list[Path]:
    """지금 설정이 가리키는 저장소 폴더. 사본이 그 안이나 바깥에 겹치면 거부한다."""
    from opencrab.config import Settings

    settings = Settings()
    roots = [Path(settings.local_data_dir)]
    if settings.single_sqlite_file:
        roots.append(Path(settings.single_sqlite_file).parent)
    return [Path(os.path.realpath(r)) for r in roots]


def _new_path(path: Path) -> Path:
    """새 출력의 실제 경로. 설정된 저장소, 백업 세트와 단일 저장소의 안이면 거부한다."""
    if os.path.lexists(path):
        raise EvalError("out_exists")
    return _outside_stores(path)


def _outside_stores(path: Path) -> Path:
    real = Path(os.path.realpath(path.parent)) / path.name
    if any(_inside(real, r) for r in _configured_roots()) or any(
        (folder / name).exists() for folder in real.parents for name in ("MANIFEST.json", "ledger.json")
    ):
        raise EvalError("out_inside_store_or_set")
    return real


def _plain_file(path: Path, code: str) -> None:
    """링크가 아니고 이 자리에만 있는 내 파일인지 본다."""
    try:
        info = os.lstat(path)
    except OSError:
        raise EvalError(code) from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise EvalError(code)


def prepare(set_dir: Path, copy: Path) -> dict[str, Any]:
    source, root = Path(os.path.realpath(set_dir)), Path(os.path.realpath(copy))
    if any(_inside(root, other) or _inside(other, root) for other in [source, *_configured_roots()]):
        raise EvalError("copy_overlaps_store_or_set")
    _new_path(copy)
    for name in ("MANIFEST.json", *DB_FILES):
        if not stat.S_ISREG(os.lstat(source / name).st_mode if os.path.lexists(source / name) else 0):
            raise EvalError("set_files")
    try:
        listed = json.loads((source / "MANIFEST.json").read_text(encoding="utf-8"))
        expected = {name: listed["files"][name]["sha256"] for name in DB_FILES}
        created = str(listed["created_at"])
    except (OSError, ValueError, KeyError, TypeError):
        raise EvalError("set_manifest") from None
    # 세트의 파일은 WAL이 비어 있다. 남아 있으면 본 파일만 복사한 사본은 다른 자료가 된다.
    if any((source / f"{n}-wal").exists() and (source / f"{n}-wal").stat().st_size for n in DB_FILES):
        raise EvalError("set_has_wal")
    root.mkdir(mode=0o700)
    for name in DB_FILES:
        if _sha_copy(source / name, root / name) != expected[name]:
            raise EvalError("set_digest")
    _bind(root)
    with _store(root, None):  # 스키마와 색인을 맞춰 둔다
        pass
    info = {"format": FORMAT, "set": source.name, "set_created_at": created, "single_sha256": expected["single.db"]}
    _write_private(root / MARK, json.dumps(info))
    return info


def _check_copy(copy: Path) -> tuple[Path, dict[str, Any]]:
    """도구가 만든 사본인지, 파일이 링크가 아니고 이 폴더에만 있는지 본다. 저장소를 열기 전에 부른다."""
    root = Path(os.path.realpath(copy))
    if any(_inside(root, r) or _inside(r, root) for r in _configured_roots()):
        raise EvalError("copy_overlaps_store_or_set")
    for name in (MARK, *DB_FILES, "ledger.json", "manifest.json", "marker.json"):
        _plain_file(root / name, "copy_files")
    try:
        mark = json.loads((root / MARK).read_text(encoding="utf-8"))
    except ValueError:
        raise EvalError("copy_files") from None
    if mark.get("format") != FORMAT:
        raise EvalError("copy_format")
    return root, mark


# ---------------------------------------------------------------- 질의 벡터


def _remote_embed(settings: Any, text: str) -> list[float]:
    """첫 번째 서버에 한 번만 묻는다. 다른 서버나 로컬 모델로 바꾸지 않는다."""
    from opencrab.stores.openai_embedding import OpenAIEmbeddingFunction

    return OpenAIEmbeddingFunction(api_base=settings.openai_api_bases[0], model=settings.openai_embed_model,
                                   dim=settings.embed_dim, timeout=settings.openai_timeout,
                                   api_key=settings.openai_api_key)([text])[0]


class QueryVectors:
    """질의 벡터를 파일에 한 번만 받아 둔다. pool과 모든 run이 같은 벡터를 쓴다. 쓸 수 없는 벡터는 두지 않는다."""

    def __init__(self, path: Path) -> None:
        from opencrab.stores._embedding_utils import usable_vector

        self.usable = usable_vector
        self.path, self.requests, self.failed = _outside_stores(path), 0, False
        self.settings: Any = None
        self.known: dict[str, list[float]] = {}
        if os.path.lexists(path):
            _plain_file(path, "vectors_file")
            for line in path.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                if self.usable(row["vector"]):
                    self.known[row["key"]] = row["vector"]

    def __call__(self, texts: list[str]) -> list[list[float]]:
        out = []
        for text in texts:
            key = _digest([self.settings.openai_embed_model, self.settings.embed_dim, text])
            if key not in self.known:
                if self.failed:
                    raise RuntimeError("embedding stopped")
                self.requests += 1
                try:
                    vector = [float(x) for x in _remote_embed(self.settings, text)]
                    if not self.usable(vector):
                        raise RuntimeError("unusable embedding")
                except Exception:
                    self.failed = True  # 검색 경로가 다시 물어도 서버에 요청하지 않는다
                    raise
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as sink:
                    sink.write(json.dumps({"key": key, "vector": vector}) + "\n")
                self.known[key] = vector
            out.append(self.known[key])
        return out


class Progress:
    """끝낸 일을 하나씩 파일에 남긴다. 중단된 뒤 같은 조건으로 다시 부르면 남은 것만 한다."""

    def __init__(self, out: Path, conditions: dict[str, Any]) -> None:
        self.path, self.done = _outside_stores(out.with_name(out.name + ".part")), {}
        head = json.dumps(conditions, sort_keys=True)
        if not os.path.lexists(self.path):
            _write_private(self.path, head + "\n")
            return
        _plain_file(self.path, "progress_file")
        raw = self.path.read_bytes()
        whole = raw[: raw.rfind(b"\n") + 1]  # 쓰다가 끊긴 마지막 줄은 버린다
        first, *rows = whole.decode("ascii").splitlines() or [""]
        if first != head:
            raise EvalError("progress_is_for_other_conditions")
        os.truncate(self.path, len(whole))
        self.done = dict(json.loads(row) for row in rows)

    def get(self, key: str, make: Callable[[], Any]) -> Any:
        """남겨 둔 값이나 새로 만든 값. JSON을 거친 모양이라 이어 간 실행과 한 번에 끝낸 실행이 같다."""
        if key not in self.done:
            line = json.dumps([key, make()])  # ASCII만 써서 글 안의 줄 나눔 문자가 줄을 가르지 않는다
            with self.path.open("a", encoding="ascii") as sink:
                sink.write(line + "\n")
            self.done[key] = json.loads(line)[1]
        return self.done[key]


# ---------------------------------------------------------------- 저장소와 관측


@contextmanager
def _store(root: Path, vectors: QueryVectors | None) -> Iterator[dict[str, Any]]:
    """사본을 제품의 factory로 연다. 설정이 사본을 가리키는지 저장소를 만들기 전에 확인한다."""
    from opencrab import auth
    from opencrab.config import get_settings
    from opencrab.mcp import tools
    from opencrab.stores import _source_fts_rank

    single = root / "single.db"
    before = {k: os.environ.get(k) for k in ("LOCAL_DATA_DIR", "SINGLE_SQLITE_FILE")}
    os.environ.update(LOCAL_DATA_DIR=str(root), SINGLE_SQLITE_FILE=str(single))
    get_settings.cache_clear()
    release: Callable[[], None] | None = None
    try:
        settings = get_settings()
        if settings.single_sqlite_file != str(single) or os.path.realpath(settings.local_data_dir) != str(root):
            raise EvalError("settings_do_not_point_at_copy")
        if vectors is not None and not vectors.known and not settings.openai_api_bases:
            raise EvalError("no_embedding_server")
        if tools._context:
            raise EvalError("store_already_open")
        ctx = tools._get_context()
        principal = auth.get_local_user(ctx["sql"])
        if principal is None:
            raise EvalError("local_user")
        _settle_index(ctx["docs"])
        _refuse_version_store(ctx)
        ctx["data"] = _data_state(ctx)
        if vectors is not None:
            vectors.settings = settings
            ctx["vector"]._ef = vectors
            release = _make_read_only(ctx)
            if not _source_fts_rank.has_word_list(ctx["docs"]._fts_read_conn()):
                raise EvalError("word_list")  # 검색이 제품과 다른 길로 돌아 시간이 달라진다
        with auth.principal_scope(principal):
            yield ctx
    finally:
        if release is not None:
            release()
        if tools.close_context(tools.CONTEXT_CLOSE_SECONDS) is False:
            raise EvalError("store_close")
        for key, value in before.items():
            os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
        get_settings.cache_clear()


def _refuse_version_store(ctx: dict[str, Any]) -> None:
    """판본 저장소에서는 후보와 정답도 시점을 따라야 한다. 아직 지원하지 않으므로 틀린 점수를 내기 전에 멈춘다."""
    from opencrab.versions import search

    if search.resolve(graph=ctx["graph"], docs=ctx["docs"], vec=ctx["vector"], sql=ctx["sql"], full_scope=(),
                      args=search.normalize_args({})) is not None:
        raise EvalError("version_store")


def _data_state(ctx: dict[str, Any]) -> str:
    """질의할 자료의 표시. WAL을 본 파일에 옮긴 뒤 본 파일의 정체, 크기와 고친 시각으로 만든다.

    팩 자동 선택은 DB 밖의 manifest도 읽으므로 사본에 있으면 그 내용도 넣는다.
    """
    shared = ctx["graph"]._shared
    shared.connection().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    info = os.stat(shared.db_path)
    manifests = sorted((Path(shared.db_path).parent / "packs").rglob("manifest.json"))
    return _digest([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                    [[str(p), hashlib.sha256(p.read_bytes()).hexdigest()] for p in manifests]])


def _settle_index(docs: Any) -> None:
    """밀린 BM25 행을 모두 넣는다. 읽기 전용으로 바꾼 뒤에는 넣지 못하고, 검색은 그 실패를 알리지 않는다."""
    from opencrab.stores import _node_bm25_sqlite as nbm

    if not docs.node_bm25_ready():
        raise EvalError("bm25_not_ready")
    while nbm.has_pending(docs._conn):
        if not docs._node_bm25_drain_tx(docs._conn, lambda c: nbm.drain(c, docs._row_to_node, 500)):
            raise EvalError("bm25_pending")


def _make_read_only(ctx: dict[str, Any]) -> Callable[[], None]:
    """single.db로 가는 두 길(공유 연결과 SQLAlchemy 연결) 모두에 query_only를 건다. 공유 연결을 놓는 함수를 돌려준다.

    query_only는 임시 표도 막는다. 제품의 읽기 연결이 만드는 낱말 목록은 그 전에 만든다(#1063).
    """
    from sqlalchemy import event

    from opencrab.stores._source_fts_rank import open_word_list

    def read_only(conn: Any) -> None:
        open_word_list(conn)
        conn.execute("PRAGMA query_only=ON")

    shared, engine = ctx["graph"]._shared, ctx["sql"]._engine
    owner = object()
    # 저장소의 훅처럼 등록하면 지금 있는 연결과 앞으로 만들 연결에 모두 걸린다.
    shared.acquire(owner, read_only)
    event.listen(engine, "connect", lambda conn, _record: conn.execute("PRAGMA query_only=ON"))
    engine.dispose()  # 이미 만든 연결을 버려 다음 연결부터 훅이 걸리게 한다
    return functools.partial(shared.release, owner)


class Legs:
    """저장소의 조회 자리에서 레그의 호출 수, 예외와 찾은 조각을 모은다.

    검색 경로는 단계의 예외를 경고로 바꾸고(#1128), 벡터 행과 원문의 id를 결과에 남기지 않는다. 그래서 저장소의 반환값에서 읽는다.
    """

    SITES = (("vector", "vector", "query"), ("bm25", "docs", "node_bm25_search"),
             ("fts", "docs", "keyword_search"), ("graph", "graph", "find_neighbors"),
             # 레그는 아니다. 실패하면 제품은 유사도 없는 순위로 답하고 알리지 않는다(#1258). 두 순위를 섞지 않게 본다.
             ("similarity", "vector", "distances_of"))
    PIECES = {"vector": ("row", "id", "document"), "fts": ("source", "source_id", "text")}

    def __init__(self, ctx: dict[str, Any]) -> None:
        self.calls: Counter[str] = Counter()
        self.errors: Counter[str] = Counter()
        self.anchors = False
        self.ranked = False
        self.pieces: dict[tuple[str, str], dict[Ident, str]] = {}
        self.outcome: Any = None
        for leg, store, method in self.SITES:
            setattr(ctx[store], method, self._watch(leg, getattr(ctx[store], method)))
        query = ctx["hybrid"].query

        @functools.wraps(query)
        def observed(*args: Any, **kwargs: Any) -> Any:
            self._forget()
            self.outcome = query(*args, **kwargs)
            return self.outcome

        ctx["hybrid"].query = observed
        relations = ctx["hybrid"]._add_relations

        @functools.wraps(relations)
        def after_the_rank(*args: Any, **kwargs: Any) -> None:
            """결과의 관계(#1151)도 이웃을 읽지만 그래프 레그가 아니다. 실패만 센다."""
            self.ranked = True
            try:
                relations(*args, **kwargs)
            finally:
                self.ranked = False

        ctx["hybrid"]._add_relations = after_the_rank

    def _watch(self, leg: str, call: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(call)
        def watched(*args: Any, **kwargs: Any) -> Any:
            if not self.ranked:
                self.calls[leg] += 1
            try:
                found = call(*args, **kwargs)
            except BaseException:
                self.errors[leg] += 1
                raise
            if leg == "bm25":
                if found is None:  # 색인이 준비되지 않았다는 뜻이다
                    self.errors[leg] += 1
                self.anchors |= bool(found and found[0])
            elif leg in self.PIECES:
                self.anchors |= bool(found)
                kind, key, text = self.PIECES[leg]
                for hit in found:
                    meta = hit.get("metadata") or {}
                    pack, value = meta.get("pack_id"), hit[key]
                    if isinstance(pack, str) and pack:
                        owner = (pack, str(meta.get("node_id") or value))
                        self.pieces.setdefault(owner, {})[pack, kind, value] = hit.get(text) or ""
            return found

        return watched

    def _forget(self) -> None:
        self.calls.clear()
        self.pieces.clear()
        self.anchors = False

    def reset(self) -> None:
        self._forget()
        self.errors.clear()
        self.outcome = None

    def problem(self) -> str | None:
        """제품의 질의 한 번 뒤에 부른다. 앞의 세 레그가 무엇이든 찾았으면 그래프도 불러야 한다."""
        if self.errors:
            return "leg_error_" + min(self.errors)
        missing = {"vector", "bm25", "fts", *(["graph"] if self.anchors else [])} - set(self.calls)
        if missing:
            return "leg_missing_" + min(missing)
        # 서버가 실패한 질의는 재정렬 없는 순위로 답한다. 한 실행에 두 순위를 섞지 않는다(#663).
        from opencrab.ontology.query import _MODEL_FAILED

        failed = self.outcome is not None and _MODEL_FAILED in self.outcome.warnings
        return "rerank_error" if failed else None


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


class Identity:
    """검색 결과와 후보를 사본에서 확인한 (팩, 종류, id)로 바꾼다.

    결과 하나는 {"seen": [[id...]...], "of": [id...]}다. seen은 결과에 글이 보이는 조각이고 조각마다 id의 묶음이다.
    of는 그 조각이 속한 노드와 문서다. 조각의 글이 노드의 글에 들어 있으면 둘은 같은 조각이고 한 묶음이다.
    """

    def __init__(self, ctx: dict[str, Any]) -> None:
        self.ctx = ctx
        self.props = functools.lru_cache(maxsize=4096)(self._props)
        self.group = functools.lru_cache(maxsize=4096)(self._group)
        self.node_row = functools.lru_cache(maxsize=4096)(self._node_row)
        self.spaces = functools.cache(self._spaces)

    def _props(self, pack: str, node_id: str) -> dict[str, Any] | None:
        found = self.ctx["graph"].get_node_by_id_scoped(node_id, [pack])
        if isinstance(found, dict):
            return found
        # 노드 BM25는 문서 표를 읽으므로 그래프에 없는 노드도 결과에 나온다(#951, #1204).
        rows = []
        for space in self.spaces():
            props = (self.ctx["docs"].get_node_doc(space, node_id) or {}).get("properties")
            if isinstance(props, dict) and props.get("pack_id") == pack:
                rows.append({**props, "space": space})  # 검색은 속성이 아니라 표의 공간으로 거른다
        if len(rows) > 1:  # 결과에 공간이 없어 어느 행인지 정할 수 없다
            raise EvalError("ambiguous_node")
        return rows[0] if rows else None

    def _spaces(self) -> list[str]:
        """문서 표의 공간. 키가 (공간, id)라서 공간마다 물으면 표를 훑지 않는다."""
        rows = self.ctx["graph"]._shared.connection().execute("SELECT DISTINCT space FROM doc_nodes ORDER BY space")
        return [space for (space,) in rows]

    def read(self, ident: Ident) -> tuple[str, dict[str, Any]] | None:
        """조각의 글과 속성. 그 팩에 없으면 None이다."""
        pack, kind, value = ident
        if kind == "node":
            props = self.props(pack, value)
            return None if props is None else ("\n".join(_strings(props)), props)
        if kind == "source":
            row = self.ctx["docs"].get_source_scoped_exact(value, [pack])
            return None if row is None else (row.get("text") or "", row.get("metadata") or {})
        if kind == "row":
            row = self.ctx["vector"].get_by_id(value)
            meta = (row or {}).get("metadata") or {}
            return (row.get("document") or "", meta) if row is not None and meta.get("pack_id") == pack else None
        found = self.ctx["graph"]._shared.connection().execute(
            "SELECT properties FROM doc_nodes WHERE json_extract(properties, '$.pack_id') = ? AND "
            "? IN (json_extract(properties, '$.document_id'), json_extract(properties, '$.source_id')) LIMIT 1",
            (pack, value)).fetchone()
        return None if found is None else ("", json.loads(found[0]))

    def _node_row(self, ident: Ident) -> bool:
        """노드의 색인용 글을 담은 벡터 행인가. 결과에는 그 글이 아니라 노드의 내용이 나온다(#1068)."""
        from opencrab.ontology.result_text import is_node_document

        found = self.read(ident) if ident[1] == "row" else None
        return found is not None and is_node_document(ident[2], found[1])

    def _group(self, ident: Ident) -> tuple[frozenset[Ident], frozenset[Ident]]:
        """조각 하나의 (같은 조각의 id 묶음, 그 조각이 속한 노드와 문서)."""
        found = self.read(ident)
        if found is None:
            return frozenset(), frozenset()
        text, props = found
        pack, kind, value = ident
        same, of = {ident}, set()
        if kind != "node":
            owner = (pack, "node", str(props.get("node_id") or value))
            if (node := self.read(owner)) is not None:
                (same if self.node_row(ident) or _squash(text) in _squash(node[0]) else of).add(owner)
                of |= _documents(pack, node[1])
        return frozenset(same), frozenset(of | _documents(pack, props))

    def result(self, result: Any, pieces: dict[tuple[str, str], dict[Ident, str]]) -> dict[str, Any]:
        """결과 하나와 실제로 접힌 구성원. 응답 메타데이터의 접힘 표시는 쓰지 않는다.

        같은 노드의 조각이 여럿 합쳐진 결과에서는 글의 앞부분이 결과에 보이는 조각만 센다. 원문의 조각을 찾지 못한
        결과에도 제품은 같은 id의 원문을 보여 줄 수 있다(#1149). 그 원문의 글이 모두 결과에 있으면 보인 조각이다.
        색인용 행과 같은 모양의 원문 행도 있다. 글이 원문과 같으면 이미 찾은 조각이므로 더하지 않는다.
        """
        seen: set[frozenset[Ident]] = set()
        of: set[Ident] = set()
        for item in [result, *result.folded_members]:
            pack = (item.metadata or {}).get("pack_id")
            if not (isinstance(pack, str) and pack and item.node_id):
                continue
            # 재정렬은 글의 앞뒤 빈칸을 떼고 잇는다(reranker.py). 견줄 글도 뗀다.
            found = {i: text.strip() for i, text in pieces.get((pack, item.node_id), {}).items()}
            shown = [i for i, text in found.items()
                     if item.text and text and (self.node_row(i) or text[:200] in item.text)]
            if item.text and all(self.node_row(i) for i in found):
                own = (pack, "source", item.node_id)
                text = (self.read(own) or ("",))[0].strip()
                if text and text in item.text and text not in found.values():
                    shown.append(own)
            groups = [self.group(i) for i in shown] or [self.group((pack, "node", item.node_id))]
            seen |= {same for same, _ in groups if same}
            of |= {i for _, more in groups for i in more}
            if self.props(pack, item.node_id) is not None:
                of.add((pack, "node", item.node_id))
        return {"seen": sorted(sorted(g) for g in seen), "of": sorted(of - {i for g in seen for i in g})}

    def in_scope(self, ident: Ident, packs: set[str], spaces: list[str] | None) -> bool:
        if ident[0] not in packs:
            return False
        found = self.read(ident)
        return found is not None and (not spaces or found[1].get("space") in spaces)


def _documents(pack: str, props: dict[str, Any]) -> set[Ident]:
    value = props.get("document_id") or props.get("source_id")
    return {(pack, "document", value)} if isinstance(value, str) and value else set()


def _scopes(ctx: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, set[str]]:
    """질의마다 제품이 검색할 팩. 읽을 수 있는 팩과 질의가 준 팩의 교집합이다."""
    from opencrab.mcp.tools import _current_read_scope

    full = set(_current_read_scope(ctx))
    found = {r["id"]: full & set(r.get("args", {}).get("pack_ids", full)) for r in rows}
    if empty := [q for q, packs in found.items() if not packs]:
        raise EvalError("empty_scope", empty)
    return found


# ---------------------------------------------------------------- run


def _commit() -> str:
    done = subprocess.run(["git", "-C", str(REPO), "describe", "--always", "--dirty", "--abbrev=40"],
                          capture_output=True, text=True, check=False)
    return done.stdout.strip() or "unknown"


def _settings_of_search() -> dict[str, Any]:
    """검색 결과를 가를 수 있는 설정. 주소와 키는 넣지 않는다."""
    from opencrab.config import get_settings

    s = get_settings()
    env = {k: v for k, v in sorted(os.environ.items()) if k.startswith("OPENCRAB_BM25_")}
    return {"embed_model": s.openai_embed_model, "embed_dim": s.embed_dim, "vector_ann": s.vector_ann,
            "vector_ann_coarse_k": s.vector_ann_coarse_k, "env": env,
            "rerank": {"on": bool(s.rerank_api_base.strip()), "model": s.rerank_model}}


def _dispatch(row: dict[str, Any], legs: Legs, limit: int, auto_pack: bool) -> tuple[list[Any], list[str] | None]:
    """제품의 질의 한 번. 응답의 결과와 자동으로 고른 팩을 낸다. 자동 선택을 하지 않았으면 팩은 None이다."""
    from opencrab.mcp.tools import dispatch_tool

    legs.reset()
    try:
        answer = dispatch_tool("ontology_query", {"question": row["question"], "limit": limit, "auto_pack": auto_pack,
                                                  **row.get("args", {})})
    except Exception:  # noqa: BLE001 -- 예외의 글에는 자료가 들어갈 수 있다
        raise EvalError("query_exception") from None
    if legs.errors:  # 세 검색이 모두 실패한 답은 오류다. 어느 레그인지가 먼저다.
        raise EvalError(str(legs.problem()))
    if not isinstance(answer, dict) or "error" in answer or legs.outcome is None:
        raise EvalError("query_error")
    if problem := legs.problem():
        raise EvalError(problem)
    if not answer["pack_filter"]["auto_pack"]:  # 질의가 팩을 주면 제품이 자동 선택을 끈다
        return answer["results"], None
    return answer["results"], [p["pack_id"] for p in answer["selected_packs"]]


def _ask(row: dict[str, Any], legs: Legs, identity: Identity, auto_pack: bool) -> dict[str, Any]:
    shown, packs = _dispatch(row, legs, LIMIT, auto_pack)
    full = legs.outcome.results[:LIMIT]
    if [r["node_id"] for r in shown] != [r.node_id for r in full[: len(shown)]]:
        raise EvalError("order_differs")
    results = [identity.result(r, legs.pieces) for r in full[: len(shown)]]
    if not all(r["seen"] or r["of"] for r in results):  # 무엇인지 모르는 결과는 끝내 판정할 수 없다
        raise EvalError("unknown_result")
    return {"id": row["id"], "trimmed": len(shown) < len(full), "packs": packs, "results": results}


def _answer_ids(row: dict[str, Any]) -> list[Ident]:
    return [_ident(i) for a in row.get("answers", []) for i in a["ids"]]


def _checked_answers(rows: list[dict[str, Any]], ctx: dict[str, Any], identity: Identity) -> list[tuple[str, ...]]:
    """셋의 정답이 모두 사본에 있고 질의의 범위 안인지 확인한다."""
    scopes = _scopes(ctx, rows)
    stale = [r["id"] for r in rows if not all(
        identity.in_scope(i, scopes[r["id"]], r.get("args", {}).get("spaces")) for i in _answer_ids(r))]
    if stale:
        raise EvalError("stale_answers", stale)
    return sorted({(r["id"], *i) for r in rows for i in _answer_ids(r)})


def confirm(copy: Path, questions: Path, path: Path) -> dict[str, Any]:
    """질의를 다시 하지 않고 정답만 확인한다. 실행이 물었던 그 자료여야 한다."""
    rows = load_questions(questions)
    root, _mark = _check_copy(copy)
    _plain_file(path, "run_format")
    data = _load_run(path, input_digest(rows))
    del data["by_id"]
    with _store(root, None) as ctx:
        if ctx["data"] != data["meta"]["data"]:
            raise EvalError("run_is_for_other_data")
        data["meta"]["answers"] = _checked_answers(rows, ctx, Identity(ctx))
    fresh = _new_path(path.with_name(path.name + ".new"))
    _write_private(fresh, json.dumps(data))
    os.replace(fresh, path)
    return {"confirmed": len(data["meta"]["answers"])}


def run(copy: Path, questions: Path, vectors: Path, out: Path, auto_pack: bool = False) -> dict[str, Any]:
    rows = load_questions(questions)
    root, mark = _check_copy(copy)
    out, cache = _new_path(out), QueryVectors(vectors)
    with _store(root, cache) as ctx:
        identity = Identity(ctx)
        answers = _checked_answers(rows, ctx, identity)
        legs = Legs(ctx)
        meta = {"format": FORMAT, "set": mark["set"], "data": ctx["data"], "code": _commit(),
                "search": _settings_of_search(), "auto_pack": auto_pack, "input_digest": input_digest(rows)}
        progress = Progress(out, {"command": "run", **meta})
        found, bad = [], []
        for row in rows:
            try:
                found.append(progress.get(row["id"], functools.partial(_ask, row, legs, identity, auto_pack)))
            except EvalError as exc:  # 나머지 질의는 묻는다. 다시 부르면 실패한 것만 묻는다
                bad.append(f"{row['id']} {exc.code}")
    if bad:
        raise EvalError("incomplete_run", bad)
    _write_private(out, json.dumps({"meta": {**meta, "answers": answers}, "results": found}))
    progress.path.unlink()
    return {"questions": len(rows), "embedding_requests": cache.requests}


# ---------------------------------------------------------------- pool


_TERM = re.compile(r"제\s*\d+\s*조(?:의\s*\d+)?|별[표지]\s*(?:제\s*)?\d+|[0-9A-Za-z][0-9A-Za-z_.\-/']*|[가-힣]{2,}")


_PARTICLE = re.compile(r"(?<=[가-힣]{2})(?:에서|으로|은|는|이|가|을|를|의|에|로|과|와|도)$")


def terms_of(question: str) -> list[str]:
    """글자 그대로 찾을 낱말. 조문과 별표의 번호는 붙은 하나로 두고, 조사가 붙은 낱말은 뗀 것도 찾는다."""
    found = {_squash(m.group()) for m in _TERM.finditer(question)}
    return sorted(t for t in found | {_PARTICLE.sub("", t) for t in found} if len(t) >= 2)


def _pieces(ctx: dict[str, Any]) -> Iterator[tuple[Ident, str | None, str]]:
    """저장소의 모든 노드, 원문과 벡터 행의 (id, 공간, 글)."""
    conn = ctx["graph"]._shared.connection()
    for kind, sql in (("node", "SELECT node_id, properties, '' FROM doc_nodes"),
                      ("source", "SELECT source_id, metadata, text FROM doc_sources"),
                      ("row", f"SELECT node_id, metadata, document FROM {ctx['vector']._table}")):  # noqa: S608
        for value, raw, body in conn.execute(sql):
            try:
                props = json.loads(raw or "{}")
                pack = props.get("pack_id")
            except (ValueError, AttributeError):
                continue
            if isinstance(pack, str) and pack:
                text = " ".join([value, *(_strings(props) if kind == "node" else ()), body or ""])
                yield (pack, kind, value), props.get("space"), text


def _direct(ctx: dict[str, Any], rows: list[dict[str, Any]], scopes: dict[str, set[str]]) -> dict[str, list[Ident]]:
    """저장소를 한 번 훑어 질의의 낱말이 글자 그대로 든 것을 찾는다. 드문 낱말일수록 무겁게 센다."""
    wanted = {r["id"]: terms_of(r["question"]) for r in rows}
    where: dict[str, list[int]] = {t: [] for ts in wanted.values() for t in ts}
    keys: list[tuple[Ident, str | None]] = []
    for ident, space, text in _pieces(ctx):
        text = _squash(text)
        if hit := [t for t in where if t in text]:
            keys.append((ident, space))
            for term in hit:
                where[term].append(len(keys) - 1)
    out = {}
    for row in rows:
        spaces = row.get("args", {}).get("spaces")
        score: dict[int, float] = defaultdict(float)
        for term in wanted[row["id"]]:
            for index in where[term]:
                (pack, _, _), space = keys[index]
                if pack in scopes[row["id"]] and (not spaces or space in spaces):
                    score[index] += 1.0 / math.log2(2 + len(where[term]))
        out[row["id"]] = [keys[i][0] for i in sorted(score, key=lambda i: (-score[i], keys[i]))[:POOL_DEPTH]]
    return out


def _candidates(row: dict[str, Any], ways: dict[str, list[list[Ident]]], identity: Identity,
                ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """길마다의 조각을 같은 조각끼리 묶고 섞는다. 앞은 판정할 후보, 뒤는 어느 길의 몇 위였는지다."""
    groups: list[set[Ident]] = []
    seen_at = []
    for way, ranked in ways.items():
        for rank, pieces in enumerate(ranked, 1):
            for piece in pieces:
                same = set(identity.group(piece)[0])
                if not same:
                    continue
                for old in [g for g in groups if g & same]:
                    groups.remove(old)
                    same |= old
                groups.append(same)
                seen_at.append((piece, way, rank))
    groups.sort(key=sorted)
    random.Random(row["id"]).shuffle(groups)
    shown = []
    for group in groups:
        # 묶음에 노드가 있으면 다른 글은 노드의 글에 들어 있다.
        text = (identity.read(min(group, key=lambda i: (i[1] != "node", i))) or ("",))[0]
        shown.append({"ids": sorted(group), "text": text[:POOL_TEXT], "chars": len(text)})
    paths = [{"id": row["id"], "candidate": next(n for n, g in enumerate(groups) if piece in g), "way": way,
              "rank": rank} for piece, way, rank in seen_at]
    return shown, paths


def _pool_one(row: dict[str, Any], ctx: dict[str, Any], identity: Identity, legs: Legs, scope: set[str],
              direct: list[Ident]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """질의 하나의 후보와, 후보마다 어느 길의 몇 위였는지."""
    from opencrab.ontology.leg_failure import LegFailedError
    from opencrab.versions.coords import ReadError

    try:
        return _pool_ways(row, ctx, identity, legs, scope, direct)
    except (LegFailedError, ReadError):  # 직접 부른 레그의 실패와, 세 검색이 모두 실패한 질의다.
        if not legs.errors:
            raise
        raise EvalError(str(legs.problem()), [row["id"]]) from None


def _pool_ways(row: dict[str, Any], ctx: dict[str, Any], identity: Identity, legs: Legs, scope: set[str],
               direct: list[Ident]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    hybrid = ctx["hybrid"]
    text, spaces, packs = row["question"], row.get("args", {}).get("spaces"), sorted(scope)
    legs.reset()
    found = hybrid.query(question=text, spaces=spaces, limit=POOL_DEPTH, pack_ids=packs,
                         full_scope=set(packs)).results
    whole = [identity.result(r, legs.pieces)["seen"] for r in found]
    if problem := legs.problem():
        raise EvalError(problem, [row["id"]])
    try:
        _dispatch(row, legs, POOL_DEPTH, True)
    except EvalError as exc:
        raise EvalError(exc.code, [row["id"]]) from None
    chosen = [identity.result(r, legs.pieces)["seen"] for r in legs.outcome.results[:POOL_DEPTH]]
    legs.reset()
    ways = {
        "query": [[g[0] for g in seen] for seen in whole],
        "auto_pack": [[g[0] for g in seen] for seen in chosen],
        "vector": [[((r.metadata or {}).get("pack_id") or "", "row", r.source_id)]
                   for r in hybrid._vector_search(text, spaces, POOL_DEPTH, pack_ids=packs)],
        "bm25": [[(h.get("pack_id") or "", "node", h["node_id"])] for h in
                 hybrid._bm25_search_with_warnings(text, spaces, POOL_DEPTH, pack_ids=packs)[0]],
        "fts": [[((h.get("metadata") or {}).get("pack_id") or "", "source", h["source_id"])]
                for h in hybrid._fts_search(text, spaces, POOL_DEPTH, pack_ids=packs)],
        "direct": [[i] for i in direct],
        # 이미 정한 정답이 있으면 그래프 이웃도 후보다.
        "around": [[(p, "node", str(n["properties"]["id"]))] for p, k, v in _answer_ids(row)
                   if k == "node" and p in packs
                   for n in ctx["graph"].find_neighbors(v, limit=POOL_DEPTH, pack_ids=[p], spaces=spaces)
                   if (n.get("properties") or {}).get("id")],
    }
    if legs.errors:
        raise EvalError(str(legs.problem()), [row["id"]])
    return _candidates(row, ways, identity)


def pool(copy: Path, questions: Path, vectors: Path, out: Path) -> dict[str, Any]:
    """길마다 상위 후보를 모은다. candidates에는 어느 길의 몇 위인지 적지 않고 paths에만 적는다."""
    rows = load_questions(questions)
    root, mark = _check_copy(copy)
    out, cache = _new_path(out), QueryVectors(vectors)
    candidates, paths = [], []
    with _store(root, cache) as ctx:
        identity, legs, scopes = Identity(ctx), Legs(ctx), _scopes(ctx, rows)
        progress = Progress(out, {"command": "pool", "format": FORMAT, "set": mark["set"], "data": ctx["data"],
                                  "code": _commit(), "search": _settings_of_search(),
                                  "input_digest": input_digest(rows), "judgment_digest": judgment_digest(rows)})
        direct = progress.get("", lambda: _direct(ctx, rows, scopes))  # 빈 글은 질의 번호가 될 수 없다
        for row in rows:
            shown, where = progress.get(row["id"], functools.partial(
                _pool_one, row, ctx, identity, legs, scopes[row["id"]], [tuple(i) for i in direct[row["id"]]]))
            candidates.append({"id": row["id"], "question": row["question"], "candidates": shown})
            paths += where
    out.mkdir(mode=0o700)
    for name, lines in (("candidates.jsonl", candidates), ("paths.jsonl", paths)):
        _write_private(out / name, "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines))
    progress.path.unlink()
    return {"questions": len(rows), "embedding_requests": cache.requests}


# ---------------------------------------------------------------- score


def judge(row: dict[str, Any], results: list[dict[str, Any]]) -> tuple[list[int], int]:
    """순위마다의 이득 등급과 판정하지 않은 결과의 수.

    결과 하나는 아직 맞히지 않은 정답 하나에만 이득을 준다. 등급이 높은 정답이 먼저고 같으면 목록의 앞쪽이다.
    """
    answers = [(a["grade"], {_ident(i) for i in a["ids"]}) for a in row.get("answers", [])]
    rejected = {_ident(i) for i in row.get("rejected", [])}
    left, grades, unjudged = set(range(len(answers))), [], 0
    for result in results[:LIMIT]:
        seen = [{tuple(i) for i in group} for group in result["seen"]]
        ids = {tuple(i) for i in result["of"]}.union(*seen)
        match = [n for n, (_, good) in enumerate(answers) if good & ids]
        fresh = sorted((n for n in match if n in left), key=lambda n: (-answers[n][0], n))
        if fresh:
            left.discard(fresh[0])
        grades.append(answers[fresh[0]][0] if fresh else 0)
        # 보이는 조각을 모두 읽었어야 판정한 결과다. 속한 노드나 문서를 거부한 것은 이 조각을 읽은 것이 아니다.
        if not match and not (seen and all(group & rejected for group in seen)):
            unjudged += 1
    return grades, unjudged


def measure(row: dict[str, Any], results: list[dict[str, Any]], packs: list[str] | None = None,
            ) -> dict[str, float | None]:
    grades, _ = judge(row, results)
    wanted = [a["grade"] for a in row.get("answers", [])]
    first = next((n for n, g in enumerate(grades, 1) if g == 2), None)
    full = 2 in wanted  # 등급 1만 있는 질의는 hit와 MRR의 분모에 넣지 않는다

    def dcg(values: list[int]) -> float:
        return sum((2**g - 1) / math.log2(n + 1) for n, g in enumerate(values[:LIMIT], 1))

    out: dict[str, float | None] = {f"hit@{k}": float(first is not None and first <= k) if full else None
                                    for k in HITS_AT}
    out[f"mrr@{LIMIT}"] = (1 / first if first else 0.0) if full else None
    out[f"ndcg@{LIMIT}"] = dcg(grades) / dcg(sorted(wanted, reverse=True)) if wanted else None
    # 고른 팩에 가장 높은 등급의 정답이 있으면 맞게 고른 것이다.
    best = {i["pack"] for a in row.get("answers", []) if a["grade"] == max(wanted) for i in a["ids"]}
    choice = None if packs is None or not wanted else (
        "none" if not packs else "right" if best & set(packs) else "wrong")
    for name in ("right", "wrong", "none"):
        out[f"pack_{name}"] = None if choice is None else float(choice == name)
    return out


def _mean(values: list[float | None]) -> dict[str, float | int | None]:
    real = [v for v in values if v is not None]
    return {"value": round(sum(real) / len(real), 4) if real else None, "n": len(real)}


def _load_run(path: Path, digest: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["meta"]["format"] != FORMAT:
            raise EvalError("run_format")
        if data["meta"]["input_digest"] != digest:
            raise EvalError("run_is_for_other_questions")
        data["by_id"] = {r["id"]: r for r in data["results"]}
        if len(data["by_id"]) != len(data["results"]):
            raise EvalError("run_format")
    except (OSError, ValueError, KeyError, TypeError):
        raise EvalError("run_format") from None
    return data


def _known_answers(data: dict[str, Any]) -> set[tuple[str, ...]]:
    """그 실행의 사본에 있다고 확인된 (질의, id). 실행할 때의 정답과 실행이 돌려준 결과다."""
    known = {tuple(i) for i in data["meta"]["answers"]}
    for row in data["results"]:
        for result in row["results"]:
            known |= {(row["id"], *i) for group in [*result["seen"], result["of"]] for i in group}
    return known


def _measured(row: dict[str, Any], by_id: dict[str, Any]) -> dict[str, float | None]:
    got = by_id[row["id"]]
    return measure(row, got["results"], got.get("packs"))


def _summary(rows: list[dict[str, Any]], by_id: dict[str, Any]) -> dict[str, Any]:
    answered = [r for r in rows if r["status"] == "answered"]
    each = {r["id"]: _measured(r, by_id) for r in answered}

    def table(part: list[dict[str, Any]]) -> dict[str, Any]:
        names = measure({}, [])
        return {name: _mean([each[r["id"]][name] for r in part]) for name in names}

    shown = {r["id"]: by_id[r["id"]]["results"][:LIMIT] for r in rows if r["status"] != "undecided"}
    unjudged = {r["id"]: judge(r, shown[r["id"]])[1] for r in rows if r["id"] in shown}
    total = sum(map(len, shown.values()))
    none = [r for r in rows if r["status"] == "no_answer"]
    return {
        "all": table(answered),
        "by_type": {t: table([r for r in answered if r["type"] == t]) for t in TYPES},
        "by_tag": {t: table([r for r in answered if t in r.get("tags", [])])
                   for t in sorted({t for r in rows for t in r.get("tags", [])})},
        "partial_only": sum(1 for r in answered if all(a["grade"] == 1 for a in r["answers"])),
        "no_answer": {"n": len(none), "returned_any": sum(1 for r in none if shown[r["id"]])},
        "undecided": len(rows) - len(shown),
        "trimmed": sum(1 for r in rows if by_id[r["id"]]["trimmed"]),
        "unjudged_share": round(sum(unjudged.values()) / total, 4) if total else None,
        "unjudged": sorted(q for q, n in unjudged.items() if n),
    }


def score(questions: Path, runs: list[Path], split: str | None = None, origin: str | None = None) -> dict[str, Any]:
    rows = load_questions(questions)
    loaded = [_load_run(path, input_digest(rows)) for path in runs]
    known = [_known_answers(d) for d in loaded]
    same_data = len({d["meta"]["data"] for d in loaded}) == 1
    if same_data:  # 같은 자료면 한쪽에서 확인한 것으로 된다
        known = [set().union(*known)] * len(loaded)
    if unknown := sorted({r["id"] for r in rows for i in _answer_ids(r) if any((r["id"], *i) not in k for k in known)}):
        raise EvalError("unverified_answers", unknown)
    rows = [r for r in rows if split in (None, r["split"]) and origin in (None, r["origin"])]
    out: dict[str, Any] = {"judgments": judgment_digest(rows)[:12],
                           "runs": [{"auto_pack": d["meta"].get("auto_pack", False), **_summary(rows, d["by_id"])}
                                    for d in loaded]}
    if len(loaded) == 2:
        a, b = loaded
        pending = sorted({q for s in out["runs"] for q in s["unjudged"]})
        change: dict[str, Any] = {}
        for name in measure({}, []):
            if name == "pack_none":  # 고르지 않은 것은 그 자체로 낫거나 못하지 않다
                continue
            sign = -1 if name == "pack_wrong" else 1
            pairs = [(r["id"], _measured(r, a["by_id"])[name], _measured(r, b["by_id"])[name])
                     for r in rows if r["status"] == "answered"]
            sure = [(q, x, y) for q, x, y in pairs if x is not None and y is not None and q not in pending]
            change[name] = {"better": [q for q, x, y in sure if sign * (y - x) > 0],
                            "worse": [q for q, x, y in sure if sign * (y - x) < 0],
                            "same": sum(1 for _, x, y in sure if x == y),
                            "mean_change": round(sum(y - x for _, x, y in sure) / len(sure), 4) if sure else None}
        out["compare"] = {"final": not pending, "needs_judgment": pending, "change": change,
                          "same_data": same_data}
    return out


# ---------------------------------------------------------------- 명령


def main(argv: list[str] | None = None) -> int:
    sys.path.insert(0, str(REPO))
    from opencrab.config import user_path

    parser = argparse.ArgumentParser(description="실제 질의 평가 도구(#663)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--set", type=user_path, required=True)
    p.add_argument("--copy", type=user_path, required=True)
    for name in ("pool", "run"):
        p = sub.add_parser(name)
        for option in ("--copy", "--questions", "--vectors", "--out"):
            p.add_argument(option, type=user_path, required=True)
    p.add_argument("--auto-pack", action="store_true")  # run만 받는다
    p = sub.add_parser("confirm")
    for option in ("--copy", "--questions"):
        p.add_argument(option, type=user_path, required=True)
    p.add_argument("run", type=user_path)
    p = sub.add_parser("score")
    p.add_argument("--questions", type=user_path, required=True)
    p.add_argument("--split", choices=("dev", "test"))
    p.add_argument("--origin", choices=("log", "written"))
    p.add_argument("runs", type=user_path, nargs="+")
    args = parser.parse_args(argv)
    if args.command == "score" and len(args.runs) > 2:
        parser.error("실행은 하나나 둘이다")
    disabled = logging.root.manager.disable
    logging.disable(logging.CRITICAL)  # 제품의 로그에는 질의와 원문이 들어갈 수 있다
    try:
        import opencrab

        # 다른 작업 폴더의 가상환경으로 돌리면 그 폴더의 제품 코드를 재면서 이 폴더의 판을 적게 된다.
        if REPO not in Path(os.path.realpath(opencrab.__file__)).parents:
            raise EvalError("foreign_product_code")
        if args.command == "prepare":
            prepare(args.set, args.copy)
            done: dict[str, Any] = {"prepared": True}
        elif args.command == "score":
            done = score(args.questions, args.runs, args.split, args.origin)
        elif args.command == "confirm":
            done = confirm(args.copy, args.questions, args.run)
        elif args.command == "pool":
            done = pool(args.copy, args.questions, args.vectors, args.out)
        else:
            done = run(args.copy, args.questions, args.vectors, args.out, args.auto_pack)
    except EvalError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 -- 예외의 글에는 자료가 들어갈 수 있다
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        print(f"ERROR unexpected {type(exc).__name__} at {Path(frame.filename).name}:{frame.lineno}", file=sys.stderr)
        return 2
    finally:
        logging.disable(disabled)
    print(json.dumps(done, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
