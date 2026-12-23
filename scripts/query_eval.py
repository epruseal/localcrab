#!/usr/bin/env python3
"""실제 질의 평가 도구(#663). 설명과 자료 형식은 docs/issue-663-query-eval.md에 있다.

    prepare --set DIR --copy DIR                       백업 세트로 질의용 사본을 만든다
    pool    --copy DIR --questions F --vectors F --out DIR   여러 길로 판정할 후보를 모은다
    run     --copy DIR --questions F --vectors F --out F     셋의 질의를 돌려 결과 id를 남긴다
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
          "no_answer_reason", "note"}
REQUIRED = {"id", "question", "type", "origin", "split", "status"}
ARGS = {"pack_ids", "spaces"}
LIMIT = 10
HITS_AT = (1, 3, 5, 10)
POOL_DEPTH = 20
POOL_TEXT = 1500


class EvalError(Exception):
    """정해진 오류 코드와 질의 번호만 싣는다. 자료의 글, 팩과 id를 싣지 않는다."""

    def __init__(self, code: str, questions: list[str] | None = None) -> None:
        super().__init__(code + (": " + ", ".join(questions) if questions else ""))
        self.code = code


# ---------------------------------------------------------------- 자료 형식


def _ident(value: Any) -> tuple[str, str, str]:
    if not (isinstance(value, dict) and set(value) == {"pack", "kind", "id"} and value["kind"] in KINDS
            and all(isinstance(v, str) and v for v in value.values())):
        raise ValueError
    return value["pack"], value["kind"], value["id"]


def _check_question(row: Any) -> None:
    if not isinstance(row, dict) or not REQUIRED <= set(row) <= FIELDS:
        raise ValueError
    if not all(isinstance(row[k], str) and row[k].strip() for k in REQUIRED):
        raise ValueError
    if row["type"] not in TYPES or row["origin"] not in ("log", "written") or row["split"] not in ("dev", "test"):
        raise ValueError
    args = row.get("args", {})
    if not isinstance(args, dict) or not set(args) <= ARGS or not all(
        isinstance(v, list) and v and all(isinstance(x, str) for x in v) for v in args.values()
    ):
        raise ValueError
    answers = row.get("answers", [])
    if row["status"] not in STATUSES or (row["status"] == "answered") != bool(answers):
        raise ValueError
    if (row["status"] == "no_answer") != bool(row.get("no_answer_reason")):
        raise ValueError
    good: set[tuple[str, str, str]] = set()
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


def prepare(set_dir: Path, copy: Path) -> dict[str, Any]:
    source, root = Path(os.path.realpath(set_dir)), Path(os.path.realpath(copy))
    if any(_inside(root, other) or _inside(other, root) for other in [source, *_configured_roots()]):
        raise EvalError("copy_overlaps_store_or_set")
    if os.path.lexists(copy):
        raise EvalError("copy_exists")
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
    owner = os.getuid()
    try:
        for name in (MARK, *DB_FILES, "ledger.json", "manifest.json", "marker.json"):
            info = os.lstat(root / name)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != owner:
                raise EvalError("copy_files")
        mark = json.loads((root / MARK).read_text(encoding="utf-8"))
    except (OSError, ValueError):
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
    """질의 벡터를 파일에 한 번만 받아 둔다. pool과 모든 run이 같은 벡터를 쓴다."""

    def __init__(self, path: Path) -> None:
        self.path, self.requests, self.failed = path, 0, False
        self.settings: Any = None
        self.known: dict[str, list[float]] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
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
                except Exception:
                    self.failed = True  # 검색 경로가 다시 물어도 서버에 요청하지 않는다
                    raise
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as sink:
                    sink.write(json.dumps({"key": key, "vector": vector}) + "\n")
                self.known[key] = vector
            out.append(self.known[key])
        return out


# ---------------------------------------------------------------- 저장소와 관측


@contextmanager
def _store(root: Path, vectors: QueryVectors | None) -> Iterator[dict[str, Any]]:
    """사본을 제품의 factory로 연다. 설정이 사본을 가리키는지 저장소를 만들기 전에 확인한다."""
    from opencrab import auth
    from opencrab.config import get_settings
    from opencrab.mcp import tools

    single = root / "single.db"
    before = {k: os.environ.get(k) for k in ("LOCAL_DATA_DIR", "SINGLE_SQLITE_FILE")}
    os.environ.update(LOCAL_DATA_DIR=str(root), SINGLE_SQLITE_FILE=str(single))
    get_settings.cache_clear()
    release: Callable[[], None] | None = None
    try:
        settings = get_settings()
        if settings.single_sqlite_file != str(single) or os.path.realpath(settings.local_data_dir) != str(root):
            raise EvalError("settings_do_not_point_at_copy")
        if tools._context:
            raise EvalError("store_already_open")
        ctx = tools._get_context()
        principal = auth.get_local_user(ctx["sql"])
        if principal is None:
            raise EvalError("local_user")
        _settle_index(ctx["docs"])
        if vectors is not None:
            vectors.settings = settings
            ctx["vector"]._ef = vectors
            release = _make_read_only(ctx)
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


def _settle_index(docs: Any) -> None:
    """밀린 BM25 행을 모두 넣는다. 읽기 전용으로 바꾼 뒤에는 넣지 못하고, 검색은 그 실패를 알리지 않는다."""
    from opencrab.stores import _node_bm25_sqlite as nbm

    if not docs.node_bm25_ready():
        raise EvalError("bm25_not_ready")
    while nbm.has_pending(docs._conn):
        if not docs._node_bm25_drain_tx(docs._conn, lambda c: nbm.drain(c, docs._row_to_node, 500)):
            raise EvalError("bm25_pending")


def _make_read_only(ctx: dict[str, Any]) -> Callable[[], None]:
    """single.db로 가는 두 길(공유 연결과 SQLAlchemy 연결) 모두에 query_only를 건다. 공유 연결을 놓는 함수를 돌려준다."""
    from sqlalchemy import event

    shared, engine = ctx["graph"]._shared, ctx["sql"]._engine
    owner = object()
    # 저장소의 훅처럼 등록하면 지금 있는 연결과 앞으로 만들 연결에 모두 걸린다.
    shared.acquire(owner, lambda conn: conn.execute("PRAGMA query_only=ON"))
    event.listen(engine, "connect", lambda conn, _record: conn.execute("PRAGMA query_only=ON"))
    engine.dispose()  # 이미 만든 연결을 버려 다음 연결부터 훅이 걸리게 한다
    return functools.partial(shared.release, owner)


class Legs:
    """저장소의 조회 자리에서 레그의 호출 수와 예외를 센다. 검색 경로는 예외를 빈 결과로 바꾸므로 여기서만 보인다."""

    SITES = (("vector", "vector", "query"), ("bm25", "docs", "node_bm25_search"),
             ("fts", "docs", "keyword_search"), ("graph", "graph", "find_neighbors"))

    def __init__(self, ctx: dict[str, Any]) -> None:
        self.calls: Counter[str] = Counter()
        self.errors: Counter[str] = Counter()
        self.outcome: Any = None
        for leg, store, method in self.SITES:
            setattr(ctx[store], method, self._watch(leg, getattr(ctx[store], method)))
        query = ctx["hybrid"].query

        @functools.wraps(query)
        def observed(*args: Any, **kwargs: Any) -> Any:
            self.outcome = query(*args, **kwargs)
            return self.outcome

        ctx["hybrid"].query = observed

    def _watch(self, leg: str, call: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(call)
        def watched(*args: Any, **kwargs: Any) -> Any:
            self.calls[leg] += 1
            try:
                found = call(*args, **kwargs)
            except BaseException:
                self.errors[leg] += 1
                raise
            if found is None and leg == "bm25":  # 색인이 준비되지 않았다는 뜻이다
                self.errors[leg] += 1
            return found

        return watched

    def reset(self) -> None:
        self.calls.clear()
        self.errors.clear()
        self.outcome = None

    def problem(self) -> str | None:
        if self.errors:
            return "leg_error_" + min(self.errors)
        missing = {"vector", "bm25", "fts"} - set(self.calls)
        return "leg_missing_" + min(missing) if missing else None


def _doc_id(props: dict[str, Any]) -> str | None:
    value = props.get("document_id") or props.get("source_id")
    return value if isinstance(value, str) and value else None


class Identity:
    """검색 결과의 id를 사본에서 확인한 (팩, 종류, id)로 바꾼다. 확인하지 못한 것은 벡터 행(row)으로만 남긴다."""

    def __init__(self, ctx: dict[str, Any]) -> None:
        self.ctx = ctx
        self.of = functools.lru_cache(maxsize=None)(self._of)

    def _of(self, pack: str, node_id: str | None, source_id: str | None) -> frozenset[tuple[str, str, str]]:
        ids: set[tuple[str, str, str]] = set()
        for value in {node_id, source_id} - {None, ""}:
            props = self.ctx["graph"].get_node_by_id_scoped(value, [pack])
            if props is not None:
                ids.add((pack, "node", value))
                if doc := _doc_id(props):
                    ids.add((pack, "document", doc))
            if self.ctx["docs"].get_source_scoped_exact(value, [pack]) is not None:
                ids.add((pack, "source", value))
        if source_id or not ids:
            if value := source_id or node_id:
                ids.add((pack, "row", value))
        return frozenset(ids)

    def result(self, result: Any) -> list[tuple[str, str, str]]:
        """결과 하나와 실제로 접힌 구성원의 id. 응답 메타데이터의 접힘 표시는 쓰지 않는다."""
        ids: set[tuple[str, str, str]] = set()
        for item in [result, *result.folded_members]:
            pack = (item.metadata or {}).get("pack_id")
            if isinstance(pack, str) and pack:
                ids |= self.of(pack, item.node_id, item.source_id)
        return sorted(ids)

    def exists(self, ident: tuple[str, str, str]) -> bool:
        pack, kind, value = ident
        if kind == "row":
            row = self.ctx["vector"].get_by_id(value)
            return row is not None and (row.get("metadata") or {}).get("pack_id") == pack
        if kind == "document":
            return self.ctx["graph"]._shared.connection().execute(
                "SELECT 1 FROM doc_nodes WHERE json_extract(properties, '$.pack_id') = ? AND "
                "? IN (json_extract(properties, '$.document_id'), json_extract(properties, '$.source_id')) LIMIT 1",
                (pack, value)).fetchone() is not None
        return (pack, kind, value) in self.of(pack, value, None)


def _version_args(ctx: dict[str, Any], scope: frozenset[str], mark: dict[str, Any]) -> dict[str, str]:
    """판본 저장소면 두 시점을 백업을 뜬 때로 고정한다. 아니면 시점 인자를 받지 않는다."""
    from opencrab.versions import search

    found = search.resolve(graph=ctx["graph"], docs=ctx["docs"], vec=ctx["vector"], sql=ctx["sql"],
                           full_scope=scope, args=search.normalize_args({}))
    return {} if found is None else dict.fromkeys(("valid_at", "known_at"), mark["set_created_at"])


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
            "vector_ann_coarse_k": s.vector_ann_coarse_k, "bm25_env": env}


def _ask(row: dict[str, Any], legs: Legs, identity: Identity, extra: dict[str, str]) -> dict[str, Any]:
    from opencrab.mcp.tools import dispatch_tool

    legs.reset()
    try:
        answer = dispatch_tool("ontology_query", {"question": row["question"], "limit": LIMIT,
                                                  **row.get("args", {}), **extra})
    except Exception:  # noqa: BLE001 -- 예외의 글에는 자료가 들어갈 수 있다
        return {"id": row["id"], "error": "query_exception"}
    if not isinstance(answer, dict) or "error" in answer or legs.outcome is None:
        return {"id": row["id"], "error": "query_error"}
    if problem := legs.problem():
        return {"id": row["id"], "error": problem}
    shown, full = answer["results"], legs.outcome.results[:LIMIT]
    if [r["node_id"] for r in shown] != [r.node_id for r in full[: len(shown)]]:
        return {"id": row["id"], "error": "order_differs"}
    return {"id": row["id"], "trimmed": len(shown) < len(full),
            "results": [identity.result(r) for r in full[: len(shown)]]}


def run(copy: Path, questions: Path, vectors: Path, out: Path) -> dict[str, Any]:
    from opencrab.mcp.tools import _current_read_scope

    rows = load_questions(questions)
    root, mark = _check_copy(copy)
    if out.exists():
        raise EvalError("out_exists")
    cache = QueryVectors(vectors)
    with _store(root, cache) as ctx:
        identity = Identity(ctx)
        stale = [r["id"] for r in rows
                 if not all(identity.exists(_ident(i)) for a in r.get("answers", []) for i in a["ids"])]
        if stale:
            raise EvalError("stale_answers", stale)
        extra = _version_args(ctx, _current_read_scope(ctx), mark)
        legs = Legs(ctx)
        found = [_ask(row, legs, identity, extra) for row in rows]
        meta = {"format": FORMAT, "set": mark["set"], "single_sha256": mark["single_sha256"], "code": _commit(),
                "search": _settings_of_search(), "input_digest": input_digest(rows)}
    bad = [f"{r['id']} {r['error']}" for r in found if "error" in r]
    _write_private(out, json.dumps({"meta": {**meta, "complete": not bad}, "results": found}))
    if bad:
        raise EvalError("incomplete_run", bad)
    return {"questions": len(rows), "embedding_requests": cache.requests}


# ---------------------------------------------------------------- pool


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


_TERM = re.compile(r"제\s*\d+\s*조(?:의\s*\d+)?|별[표지]\s*(?:제\s*)?\d+|[0-9A-Za-z][0-9A-Za-z_.\-/']*|[가-힣]{2,}")


def terms_of(question: str) -> list[str]:
    """글자 그대로 찾을 낱말. 조문과 별표의 번호는 붙은 하나로 둔다."""
    return sorted({t for t in (_squash(m.group()) for m in _TERM.finditer(question)) if len(t) >= 2})


def _direct(ctx: dict[str, Any], rows: list[dict[str, Any]], scopes: dict[str, set[str]],
            ) -> dict[str, list[tuple[str, str, str]]]:
    """노드와 원문을 한 번 훑어 질의의 낱말이 글자 그대로 든 것을 찾는다. 드문 낱말일수록 무겁게 센다."""
    wanted = {r["id"]: terms_of(r["question"]) for r in rows}
    where: dict[str, list[int]] = {t: [] for ts in wanted.values() for t in ts}
    keys: list[tuple[str, str, str]] = []
    conn = ctx["graph"]._shared.connection()
    for kind, sql in (("node", "SELECT node_id, properties, '' FROM doc_nodes"),
                      ("source", "SELECT source_id, metadata, text FROM doc_sources")):
        for value, props, body in conn.execute(sql):
            try:
                pack = json.loads(props).get("pack_id")
            except (ValueError, AttributeError):
                continue
            if not isinstance(pack, str):
                continue
            text = _squash(f"{value} {props if kind == 'node' else ''} {body}")
            hit = [t for t in where if t in text]
            if hit:
                keys.append((pack, kind, value))
                for term in hit:
                    where[term].append(len(keys) - 1)
    out = {}
    for row in rows:
        score: dict[int, float] = defaultdict(float)
        for term in wanted[row["id"]]:
            for index in where[term]:
                score[index] += 1.0 / math.log2(2 + len(where[term]))
        ranked = sorted((i for i in score if keys[i][0] in scopes[row["id"]]), key=lambda i: (-score[i], keys[i]))
        out[row["id"]] = [keys[i] for i in ranked[:POOL_DEPTH]]
    return out


def _text_of(ctx: dict[str, Any], ident: tuple[str, str, str]) -> str:
    pack, kind, value = ident
    if kind == "source":
        return (ctx["docs"].get_source_scoped_exact(value, [pack]) or {}).get("text") or ""
    if kind == "node":
        return json.dumps(ctx["graph"].get_node_by_id_scoped(value, [pack]) or {}, ensure_ascii=False, default=str)
    return (ctx["vector"].get_by_id(value) or {}).get("document") or ""


def pool(copy: Path, questions: Path, vectors: Path, out: Path) -> dict[str, Any]:
    """길마다 상위 후보를 모아 섞는다. candidates에는 어느 길의 몇 위인지 적지 않고 paths에만 적는다."""
    from opencrab.mcp.tools import _current_read_scope

    rows = load_questions(questions)
    root, _mark = _check_copy(copy)
    out.mkdir(mode=0o700)
    cache = QueryVectors(vectors)
    candidates, paths = [], []
    with _store(root, cache) as ctx:
        identity, legs, hybrid = Identity(ctx), Legs(ctx), ctx["hybrid"]
        full = _current_read_scope(ctx)
        scopes = {r["id"]: set(full) & set(r.get("args", {}).get("pack_ids", full)) for r in rows}
        direct = _direct(ctx, rows, scopes)
        for row in rows:
            legs.reset()
            text, spaces = row["question"], row.get("args", {}).get("spaces")
            packs = sorted(scopes[row["id"]])
            ways: dict[str, list[list[tuple[str, str, str]]]] = {
                "query": [identity.result(r) for r in hybrid.query(
                    question=text, spaces=spaces, limit=POOL_DEPTH, pack_ids=packs, full_scope=full).results],
                "vector": [identity.result(r) for r in hybrid._vector_search(text, spaces, POOL_DEPTH, pack_ids=packs)],
                "direct": [sorted(identity.of(p, v, None)) or [(p, k, v)] for p, k, v in direct[row["id"]]],
            }
            for way, hits in (("bm25", hybrid._bm25_search_with_warnings(text, spaces, POOL_DEPTH, pack_ids=packs)[0]),
                              ("fts", hybrid._fts_search(text, spaces, POOL_DEPTH, pack_ids=packs))):
                ways[way] = [sorted(identity.of((h.get("metadata") or {}).get("pack_id") or "", h.get("node_id"),
                                                h.get("source_id"))) for h in hits]
            if problem := legs.problem():
                raise EvalError(problem, [row["id"]])
            # 이미 정한 정답이 있으면 그래프 이웃도 후보다.
            around = [(p, v) for a in row.get("answers", []) for p, k, v in map(_ident, a["ids"]) if k == "node"]
            ways["around"] = [sorted(identity.of(p, str(n["properties"].get("id")), None)) for p, v in around
                              for n in ctx["graph"].find_neighbors(v, limit=POOL_DEPTH, pack_ids=[p])
                              if n.get("properties", {}).get("id")]
            merged: dict[tuple[str, str, str], list[tuple[str, str, str]]] = {}
            for way, found in ways.items():
                for rank, ids in enumerate(found, 1):
                    strong = [i for i in ids if i[1] != "document"]
                    if strong:
                        merged.setdefault(strong[0], ids)
                        paths.append({"id": row["id"], "candidate": strong[0], "way": way, "rank": rank})
            order = sorted(merged)
            random.Random(row["id"]).shuffle(order)
            candidates.append({"id": row["id"], "question": text, "candidates": [
                {"ids": merged[k], "text": _text_of(ctx, k)[:POOL_TEXT]} for k in order]})
    for name, lines in (("candidates.jsonl", candidates), ("paths.jsonl", paths)):
        _write_private(out / name, "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines))
    return {"questions": len(rows), "embedding_requests": cache.requests}


# ---------------------------------------------------------------- score


def judge(row: dict[str, Any], results: list[list[Any]]) -> tuple[list[int], int]:
    """순위마다의 이득 등급과 판정하지 않은 결과의 수.

    결과 하나는 아직 맞히지 않은 정답 하나에만 이득을 준다. 등급이 높은 정답이 먼저고 같으면 목록의 앞쪽이다.
    """
    answers = [(a["grade"], {_ident(i) for i in a["ids"]}) for a in row.get("answers", [])]
    rejected = {_ident(i) for i in row.get("rejected", [])}
    left, grades, unjudged = set(range(len(answers))), [], 0
    for raw in results[:LIMIT]:
        ids = {tuple(i) for i in raw}
        match = [n for n, (_, good) in enumerate(answers) if good & ids]
        fresh = sorted((n for n in match if n in left), key=lambda n: (-answers[n][0], n))
        if fresh:
            left.discard(fresh[0])
        grades.append(answers[fresh[0]][0] if fresh else 0)
        # 문서 id는 "이 결과를 보았다"는 표시가 되지 못한다. 같은 문서의 다른 조각일 수 있다.
        if not match and not {i for i in ids if i[1] != "document"} & rejected:
            unjudged += 1
    return grades, unjudged


def measure(row: dict[str, Any], results: list[list[Any]]) -> dict[str, float | None]:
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
    return out


def _mean(values: list[float | None]) -> dict[str, float | int | None]:
    real = [v for v in values if v is not None]
    return {"value": round(sum(real) / len(real), 4) if real else None, "n": len(real)}


def _load_run(path: Path, digest: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["meta"]["format"] != FORMAT or data["meta"]["complete"] is not True:
            raise EvalError("incomplete_run")
        if data["meta"]["input_digest"] != digest:
            raise EvalError("run_is_for_other_questions")
        data["by_id"] = {r["id"]: r for r in data["results"]}
    except (OSError, ValueError, KeyError, TypeError):
        raise EvalError("run_format") from None
    return data


def _summary(rows: list[dict[str, Any]], by_id: dict[str, Any]) -> dict[str, Any]:
    answered = [r for r in rows if r["status"] == "answered"]
    each = {r["id"]: measure(r, by_id[r["id"]]["results"]) for r in answered}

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
    rows = [r for r in rows if split in (None, r["split"]) and origin in (None, r["origin"])]
    out: dict[str, Any] = {"judgments": judgment_digest(rows)[:12],
                           "runs": [_summary(rows, d["by_id"]) for d in loaded]}
    if len(loaded) == 2:
        a, b = loaded
        pending = sorted({q for s in out["runs"] for q in s["unjudged"]})
        change: dict[str, Any] = {}
        for name in measure({}, []):
            pairs = [(r["id"], measure(r, a["by_id"][r["id"]]["results"])[name],
                      measure(r, b["by_id"][r["id"]]["results"])[name]) for r in rows if r["status"] == "answered"]
            sure = [(q, x, y) for q, x, y in pairs if x is not None and y is not None and q not in pending]
            change[name] = {"better": [q for q, x, y in sure if y > x], "worse": [q for q, x, y in sure if y < x],
                            "same": sum(1 for _, x, y in sure if x == y),
                            "mean_change": round(sum(y - x for _, x, y in sure) / len(sure), 4) if sure else None}
        out["compare"] = {"final": not pending, "needs_judgment": pending, "change": change,
                          "same_copy": a["meta"]["single_sha256"] == b["meta"]["single_sha256"]}
    return out


# ---------------------------------------------------------------- 명령


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="실제 질의 평가 도구(#663)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--set", type=Path, required=True)
    p.add_argument("--copy", type=Path, required=True)
    for name in ("pool", "run"):
        p = sub.add_parser(name)
        for option in ("--copy", "--questions", "--vectors", "--out"):
            p.add_argument(option, type=Path, required=True)
    p = sub.add_parser("score")
    p.add_argument("--questions", type=Path, required=True)
    p.add_argument("--split", choices=("dev", "test"))
    p.add_argument("--origin", choices=("log", "written"))
    p.add_argument("runs", type=Path, nargs="+")
    args = parser.parse_args(argv)
    if args.command == "score" and len(args.runs) > 2:
        parser.error("실행은 하나나 둘이다")
    disabled = logging.root.manager.disable
    logging.disable(logging.CRITICAL)  # 제품의 로그에는 질의와 원문이 들어갈 수 있다
    try:
        if args.command == "prepare":
            prepare(args.set, args.copy)
            done: dict[str, Any] = {"prepared": True}
        elif args.command == "score":
            done = score(args.questions, args.runs, args.split, args.origin)
        else:
            done = {"pool": pool, "run": run}[args.command](args.copy, args.questions, args.vectors, args.out)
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
