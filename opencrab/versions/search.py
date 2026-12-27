"""혼합 검색의 시점 판본(#810 계약 HS1).

호출 하나의 좌표는 레그를 돌리기 전에 판본 표가 있는 파일의 읽기 트랜잭션 하나에서 한 번 해석한다
(5.1절). 해석 결과(``VersionScope``)를 모든 레그, 그래프 확장, 결과 블록이 그대로 쓴다.
판정 내용은 ``judge``가, 좌표 해석은 ``coords``와 ``read``가 소유한다. 이 모듈은 그 함수들을 검색 레그가
쓰는 모양으로 묶는다.

판본 저장소가 아니면(5.4절) ``resolve``가 ``None``을 돌려주고 레그는 아무 조건도 받지 않는다.

판본 저장소는 단일 SQLite 파일과 판본을 설치한 PostgreSQL 저장소다(#882). PostgreSQL에서는 판본 행이
있는데 설치가 불완전하거나 네 저장소가 한 저장소로 묶이지 않으면 조건 없는 검색으로 돌아가지 않고 거부한다.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from opencrab.versions import coords, judge, read, read_args, read_tx
from opencrab.versions import schema as vschema
from opencrab.versions.coords import ReadError
from opencrab.versions.read_args import Request

PREFIX = judge.RESERVED_REVISION_PREFIX
_PREFIX_LEN = len(PREFIX)
# 메타데이터 node_id가 이 접두사로 시작하는 일반 행은 병합 키를 행 id로 바꾼다(7.1절).
_NORMALIZED_META_PREFIXES = ("vrev:", "ver:")

TIME_ARGS = ("valid_at", "known_at")
REPLAY_ARGS = ("known_seq", "epoch", "valid_window")
ARG_NAMES = TIME_ARGS + REPLAY_ARGS

# 판본 범위에서 노드 BM25가 메모리 경로를 쓸 때의 레그 저하 경고(6.3절, H-04a).
DEGRADED_WARNING = "BM25 leg degraded: version scope needs the node index"


class VersionEpochMismatchError(ReadError):
    """레그 스냅숏의 기록선이 해석한 기록선과 다르다(13절). 호출 전체를 ``epoch_mismatch``로 끝낸다."""

    def __init__(self) -> None:
        super().__init__("epoch_mismatch", "the store record line changed during the search")


def is_revision(row_id: Any) -> bool:
    return isinstance(row_id, str) and row_id.startswith(PREFIX)


def normalize_args(raw: Mapping[str, Any]) -> dict[str, Any]:
    """검색 좌표 인자의 문법과 쌍 검사(13절). 판본 읽기 도구의 ``as_of``와 같은 규칙이다.

    명시적 ``null``은 생략과 같다. 정규화한 인자만 돌려준다. 저장소를 읽지 않는다.
    """
    given = {k: raw.get(k) for k in ARG_NAMES if raw.get(k) is not None}
    if not given:
        return {}
    req = read_args.normalize({"mode": "as_of", **given})
    return {k: v for k, v in req.args.items() if k != "mode"}


def _lit(value: Any) -> str:
    """SQL 리터럴. 정수와 문자열만 받는다."""
    if isinstance(value, bool):
        raise TypeError("a boolean is not a SQL literal here")
    if isinstance(value, int):
        return str(int(value))
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    raise TypeError(f"unsupported SQL literal: {type(value).__name__}")


_BIND = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)")


def inline_binds(sql: str, params: Mapping[str, Any]) -> str:
    """``judge``가 낸 바인드 조각을 리터럴 조각으로 바꾼다.

    레그마다 ``?``, ``?N``, ``:name`` 바인드 형식이 섞여 있다. 한 조각을 모든 자리에 넣으려면 조각에 바인드가
    없어야 한다. ``params``에 없는 이름은 바꾸지 않는다.
    """
    return _BIND.sub(lambda m: _lit(params[m.group(1)]) if m.group(1) in params else m.group(0), sql)


def window_sql(window: Mapping[str, tuple[int, int]]) -> str:
    """유효 구간 사전의 리터럴 ``VALUES`` 질의(``judge.window_values_sql``의 리터럴 형태)."""
    sql, params = judge.window_values_sql(window, "w")
    return inline_binds(sql, params)


def _names(values: Iterable[str]) -> str:
    return ", ".join(_lit(v) for v in values)


def _plain(name: str) -> str:
    return name


def revision_space_sql(expr: str, kind: str, spaces: Iterable[str], *, table: Any = _plain) -> str:
    """5.5절. 개정본 행의 space는 개정본 노드의 ``space_id``다.

    ``expr``는 바깥 질의의 표 별칭으로 한정한 열이다. 한정하지 않으면 하위 질의의 같은 이름 열을 가리킨다.
    """
    names = _names(spaces)
    if kind == "source":
        return (f"EXISTS (SELECT 1 FROM {table('content_sources')} xs JOIN {table('graph_nodes')} xn "
                f"ON xn.node_id = xs.content_id WHERE xs.source_id = {expr} AND xn.space_id IN ({names}))")
    if kind == "node":
        return (f"EXISTS (SELECT 1 FROM {table('graph_nodes')} xn WHERE xn.node_id = {expr} "
                f"AND xn.space_id IN ({names}))")
    raise ValueError(f"unsupported row kind: {kind!r}")


class PgStore:
    """판본을 설치한 PostgreSQL 저장소 하나(#882). 판본 표는 그래프 스키마에 있다."""

    def __init__(self, engine: Any, schema: str) -> None:
        self.engine = engine
        self.schema = schema

    def table(self, name: str) -> str:
        return f'"{self.schema}".{name}'

    @contextlib.contextmanager
    def snapshot(self) -> Iterator[Any]:
        """읽기 전용 반복 읽기 트랜잭션 하나(판본 읽기와 같은 격리)."""
        with self.engine.connect() as conn:
            conn = conn.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
            with conn.begin():
                yield conn


@dataclass(frozen=True)
class VersionScope:
    """한 호출의 해석한 좌표(5.1절). 판본 저장소에서만 만든다."""

    shared: Any
    graph: Any
    args: dict[str, Any]
    epoch: str
    b: int
    known_at: str | None
    known_at_source: str
    query_us: int
    valid_at: dict[str, Any] | None
    window: dict[str, tuple[int, int]]
    tzdata_version: str | None
    present: bool
    full_scope: tuple[str, ...]
    wsql: str = field(repr=False, default="")
    pg: PgStore | None = field(repr=False, default=None)

    # -- 방언 -------------------------------------------------------------
    def table(self, name: str) -> str:
        """판본 표와 그래프 표의 이름. PostgreSQL은 그래프 스키마로 한정한다."""
        return self.pg.table(name) if self.pg is not None else name

    def _sql(self, frag: str) -> str:
        """바인드가 없는 리터럴 조각을 연결의 문장에 넣을 수 있게 한다.

        PostgreSQL 문장은 SQLAlchemy ``text``로 실행한다. ``text``는 문자열 리터럴 안의 콜론도 바인드로 읽으므로
        콜론을 이스케이프한다. SQLite 문장은 드라이버가 리터럴을 구분하므로 그대로 둔다.
        """
        return frag.replace(":", "\\:") if self.pg is not None else frag

    # -- 응답(8.1절) ------------------------------------------------------
    @property
    def given(self) -> bool:
        return bool(self.args)

    def as_of(self) -> dict[str, Any]:
        out: dict[str, Any] = {"epoch": self.epoch, "known_seq": self.b, "known_at": self.known_at,
                               "known_at_source": self.known_at_source}
        if "known_at" in self.args:
            out["known_at_original"] = self.args["known_at"]
        va = dict(self.valid_at) if self.valid_at is not None else None
        out["valid_at_source"] = va.pop("source") if va is not None else "window"
        out["valid_at"] = va
        out["valid_window"] = coords.window_json(self.window) if self.window else None
        out["tzdata_version"] = self.tzdata_version
        out["query_started_at"] = coords.iso(self.query_us)
        return out

    def always_as_of(self) -> bool:
        """``next_offset``과 무관하게 ``as_of``를 내는가(8.1절의 앞 두 조건)."""
        return self.given or self.present

    # -- 레그 조건(5.2절, 5.4절, 5.5절) ---------------------------------
    def row_sql(self, expr: str, kind: str) -> str:
        """행 id 식 하나의 조건. 바인드가 없는 리터럴 조각이다.

        표식이 거짓이면 접두사 조건뿐이다. 참이면 5.2절 수용 조건 전체다.
        """
        if not self.present:
            return self._sql(f"(substr({expr}, 1, {_PREFIX_LEN}) <> {_lit(PREFIX)})")
        return self._sql(judge.acceptance_condition(expr, kind, b_param=_lit(int(self.b)), window_sql=self.wsql,
                                                    table=self.table))

    def space_sql(self, expr: str, kind: str, spaces: Iterable[str]) -> str:
        """``revision_space_sql``의 이 저장소 형태."""
        return self._sql(revision_space_sql(expr, kind, spaces, table=self.table))

    def keeps_without_versions(self, row_id: Any) -> bool:
        """표식이 거짓일 때 ``row_sql``의 접두사 조건과 같은 판정을 SQL 없이 한다(#842 M1).

        SQL의 ``substr``은 NULL에 NULL을 내어 행을 버린다. 숫자는 글자로 바꿔 본다. 노드 id는 문자열이라
        다른 값(길이 0 BLOB 등)은 이 검사에 오기 전에 같은 스냅숏의 SQL 조건이 먼저 거른다.
        """
        return row_id is not None and not str(row_id).startswith(PREFIX)

    def general_sql(self, expr: str, meta_space_sql: str | None) -> str:
        """개정본이 아닌 원문 행만 받는 조건. 메타데이터 space 조건(바인드 가능)은 그대로 붙인다."""
        not_rev = self._sql(f"substr({expr}, 1, {_PREFIX_LEN}) <> {_lit(PREFIX)}")
        meta = f" AND ({meta_space_sql})" if meta_space_sql else ""
        return f"({not_rev}{meta})"

    def source_sql(self, expr: str, meta_space_sql: str | None, spaces: list[str] | None) -> str:
        """원문 행(벡터, FTS)의 조건. 개정본이 아닌 행은 메타데이터 space, 개정본은 수용과 노드 space다.

        ``expr``는 바깥 질의의 표 별칭으로 한정한 행 id 열이다(예: ``d.source_id``).
        """
        general = self.general_sql(expr, meta_space_sql)
        if not self.present:
            return general
        is_rev = self._sql(f"substr({expr}, 1, {_PREFIX_LEN}) = {_lit(PREFIX)}")
        return f"({general} OR ({is_rev} AND {self.revision_sql(expr, spaces)}))"

    def revision_sql(self, expr: str, spaces: list[str] | None) -> str:
        """개정본 원문 행만 놓고 보는 조건: 수용과 개정본 노드의 space."""
        rev_space = f" AND {self.space_sql(expr, 'source', spaces)}" if spaces else ""
        return f"{self.row_sql(expr, 'source')}{rev_space}"

    def check_epoch(self, conn: Any) -> None:
        """레그 스냅숏의 기록선을 해석한 값과 비교한다(13절). 표식이 거짓이면 읽지 않는다."""
        if not self.present:
            return
        sql = f"SELECT epoch FROM {self.table('record_clock')} WHERE id = 1"
        if self.pg is not None:
            from sqlalchemy import text

            row = conn.execute(text(sql)).fetchone()
        else:
            row = conn.execute(sql).fetchone()
        if row is None or str(row[0]) != self.epoch:
            raise VersionEpochMismatchError()

    def check_epoch_now(self) -> None:
        """새 스냅숏에서 기록선을 비교한다. 앞서 읽은 결과를 그 뒤의 읽기 없이 쓰려는 호출자의 것이다(#1254)."""
        if self.present:
            with self._snapshot_reader():
                pass

    @contextlib.contextmanager
    def pg_snapshot(self) -> Iterator[Any]:
        """PostgreSQL 레그의 읽기 스냅숏(13절). 기록선을 확인한 연결을 낸다. 레그 질의는 이 연결에서 돈다."""
        if self.pg is None:
            raise RuntimeError("pg_snapshot needs a PostgreSQL version store")
        with self.pg.snapshot() as conn:
            self.check_epoch(conn)
            yield conn

    def source_judge(self, packs: Iterable[str], spaces: list[str] | None) -> SourceJudge:
        return SourceJudge(self, sorted(set(packs)), list(spaces) if spaces else None)

    # -- 병합 키(7.1절) --------------------------------------------------
    def content_ids(self, source_ids: Iterable[str]) -> dict[str, str]:
        """개정본 원문 id의 개정본 id. ``content_sources`` 행은 쓴 뒤 바뀌지 않는다."""
        ids = sorted({s for s in source_ids if is_revision(s)})
        if not ids:
            return {}
        if self.pg is not None:
            from sqlalchemy import text

            with self.pg.snapshot() as pconn:
                rows = pconn.execute(text(f"SELECT source_id, content_id FROM {self.table('content_sources')} "
                                          "WHERE source_id = ANY(:ids)"), {"ids": ids}).fetchall()
            return {str(s): str(c) for s, c in rows}
        conn = self.shared.connection()
        rows = conn.execute("SELECT source_id, content_id FROM content_sources "
                            "WHERE source_id IN (SELECT value FROM json_each(?))", (json.dumps(ids),)).fetchall()
        return {str(s): str(c) for s, c in rows}

    def merge_key(self, row_id: Any, meta_node_id: Any, content: Mapping[str, str]) -> Any:
        """원문 적중의 병합 키. 개정본 원문은 개정본 id, 예약 접두사 메타데이터를 가진 일반 행은 행 id다."""
        if is_revision(row_id):
            return content.get(row_id, row_id)
        if isinstance(meta_node_id, str) and meta_node_id.startswith(_NORMALIZED_META_PREFIXES):
            return row_id
        return meta_node_id or row_id

    # -- 읽기 문맥 -------------------------------------------------------
    @contextlib.contextmanager
    def _snapshot_reader(self) -> Iterator[read_tx.Reader]:
        if self.pg is not None:
            with self.pg_snapshot() as conn:
                yield read_tx.PgReader(self.graph, conn)
            return
        with self.shared.read_transaction() as conn:
            self.check_epoch(conn)
            yield read_tx.SqliteReader(self.graph, conn)

    @contextlib.contextmanager
    def _reader(self, packs: Iterable[str]) -> Iterator[read.Ctx]:
        with self._snapshot_reader() as r:
            ctx = read.Ctx(r, Request(args={}, limit=1), {}, self.epoch, self.b, self.known_at,
                           self.known_at_source, self.query_us, sorted(set(packs), key=judge.utf8), "")
            ctx.window = dict(self.window)
            ctx.valid_at = self.valid_at
            ctx.tzdata_version = self.tzdata_version
            ctx.params = {"b": self.b}
            read._scope_sql(ctx)
            yield ctx

    @staticmethod
    def _state_of(ctx: read.Ctx, content_id: str) -> dict[str, Any] | None:
        if not ctx.packs:
            return None
        rows = ctx.reader.rows(
            "search:state",
            read.version_select(ctx.reader, "s") + "WHERE s.content_id = :cid AND " + read.open_at("s")
            + " AND " + read._scope_sql(ctx), ctx.p(cid=content_id))
        return read.as_record(rows[0]) if rows else None

    # -- version 블록(8.2절) --------------------------------------------
    def blocks(self, content_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """개정본 결과의 ``version`` 블록. 결과 단위 상태는 읽기 범위 전체의 판본으로 정한다."""
        ids = sorted({c for c in content_ids if is_revision(c)}, key=judge.utf8)
        if not ids or not self.present:
            return {}
        out: dict[str, dict[str, Any]] = {}
        # 결과 단위 판정은 호출 하나에서 단위마다 한 번이다(8.2절). 같은 단위의 결과는 판정을 나눠 쓴다.
        units: dict[tuple[str, str], tuple[Any, Any, Any]] = {}
        with self._reader(self.full_scope) as ctx:
            for cid in ids:
                rec = self._state_of(ctx, cid)
                if rec is not None:
                    out[cid] = self._block(ctx, rec, units)
        return out

    def _block(self, ctx: read.Ctx, rec: dict[str, Any],
               units: dict[tuple[str, str], tuple[Any, Any, Any]]) -> dict[str, Any]:
        item = read.version_item(rec, self.b)
        state = item["state"]
        block: dict[str, Any] = {k: rec[k] for k in ("logical_id", "version_id", "content_id", "jurisdiction",
                                                     "source_key", "parallel_key", "version_key")}
        axis = rec["axis_kind"]
        block["axis"] = axis
        if axis == "event":
            block.update(inclusion="not_applicable", indeterminate_reason=None, event_at=state["event_at"])
            zone = None
            unit_status, count = "not_applicable", None
        else:
            key = (rec["logical_id"], rec["jurisdiction"])
            if key not in units:
                recs = read._unit_records(ctx, key[0], key[1], source_keys=False)
                zone = read._zone_of(ctx, key[0], key[1])
                units[key] = (zone, *read._judge_unit(ctx, recs, zone))
            zone, st, judged = units[key]
            mine = judged[rec["version_id"]]
            block.update(inclusion=mine.cls.kind, indeterminate_reason=mine.cls.reason,
                         valid_from=state["valid_from"], valid_to=state["valid_to"])
            unit_status, count = st.status, len(st.candidates)
        block.update(recorded_from_seq=rec["recorded_from_seq"], recorded=state["recorded"], time_zone=zone,
                     basis_kind=rec["basis_kind"], unit_status=unit_status, unit_candidate_count=count)
        if rec["has_condition"]:
            block["legal_applicability"] = "not_determined"
        return block

    # -- 그래프 확장(6.5절) ---------------------------------------------
    def expand(self, anchors: list[str], *, packs: list[str], spaces: list[str] | None,
               limit: int) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        """개정본 앵커의 내용 엣지를 한 단계 확장한다.

        돌려주는 값은 (도착 결과 목록, 도착 노드 id별 해석 목록)이다. 도착 결과는 앵커마다 ``limit``개까지다.
        해석 표는 결과 후보와 따로 모든 논리 대상 도착을 담는다.
        """
        results: list[dict[str, Any]] = []
        arrivals: dict[str, list[dict[str, Any]]] = {}
        if not anchors or not self.present or not packs:
            return results, arrivals
        with self._reader(packs) as ctx:
            for anchor in anchors:
                rec = self._state_of(ctx, anchor)
                if rec is None:
                    continue
                taken = 0
                emitted: set[str] = set()
                for _key, edge in read._edge_rows(ctx, rec):
                    to_id = edge["to_id"]
                    if edge["arrival"] == "revision" and not self._accepts_node(ctx.reader, to_id):
                        continue
                    node = self._node(ctx.reader, to_id, packs, spaces)
                    if node is None:
                        continue
                    if edge["arrival"] == "logical_target":
                        arrivals.setdefault(to_id, []).append(_arrival(edge))
                    if to_id in emitted or taken >= limit:
                        continue
                    emitted.add(to_id)
                    taken += 1
                    results.append({"anchor_id": anchor, "edge": edge, "node_type": node[0], "props": node[1]})
        for rows in arrivals.values():
            rows.sort(key=lambda a: (judge.utf8(a["from_content_id"]), judge.utf8(a["relation"]),
                                     judge.utf8(a["arrival_jurisdiction"] or "")))
        return results, arrivals

    def _accepts_node(self, reader: read_tx.Reader, node_id: str) -> bool:
        return reader.one("search:accept", f"SELECT 1 WHERE {self.row_sql(_lit(node_id), 'node')}") is not None

    def _node(self, reader: read_tx.Reader, node_id: str, packs: list[str],
              spaces: list[str] | None) -> tuple[str, dict] | None:
        sql, params = self.graph.scoped_node_query(node_id, sorted(set(packs)), safe=self.pg is None)
        row = reader.one("search:node", sql, params)
        if row is None:
            return None
        if spaces and row[2] not in spaces:
            return None
        props = self.graph.scoped_node_props(row)
        return str(row[0]), props


def _arrival(edge: Mapping[str, Any]) -> dict[str, Any]:
    return {"from_content_id": edge["content_id"], "from_version_id": edge["version_id"],
            "relation": edge["relation"], "arrival_jurisdiction": edge["arrival_jurisdiction"],
            "status": edge["status"], "candidate_count": edge.get("candidate_count"),
            "time_zone": edge.get("time_zone")}


class SourceJudge:
    """벡터 레그의 개정본 원문 판정(6.1절). 질의 하나의 읽기 스냅숏 안에서만 묻는다.

    행 조건(잘린 행의 id 묶음)과 집합(범위의 수용 원문 전부)을 같은 조각에서 낸다. 판정은 기억해 두고, 스냅숏을
    닫은 뒤에는 새로 묻지 않는다(``seal``). 개정본 원문의 space는 개정본 노드의 space다(5.5절).
    """

    def __init__(self, scope: VersionScope, packs: list[str], spaces: list[str] | None) -> None:
        self.scope = scope
        self.packs = packs
        self.spaces = spaces
        self.decided: dict[str, bool] = {}
        self.complete = False
        self._conn: Any = None
        self.calls = {"rows": 0, "set": 0, "exact": 0}

    def bind(self, conn: Any) -> None:
        self._conn = conn

    def seal(self) -> None:
        self._conn = None

    def _cond(self, expr: str) -> str:
        cond = self.scope.row_sql(expr, "source")
        if self.spaces:
            cond += " AND " + self.scope.space_sql(expr, "source", self.spaces)
        return cond

    def general_sql(self, expr: str, meta_space_sql: str | None) -> str:
        """개정본이 아닌 행의 조건(PostgreSQL 벡터 레그의 색인 후보)."""
        return self.scope.general_sql(expr, meta_space_sql)

    def accepted_sql(self) -> str:
        """범위의 수용 개정본 원문 id 질의(5.3절 집합 형태). space가 있으면 개정본 노드 space로 거른다.

        PostgreSQL 벡터 레그가 개정본 후보를 이 집합으로 제한한 정확 순위로 고른다(#882).
        """
        pack_cond = f"cv.pack_id IN ({_names(self.packs)})" if self.packs else "1 = 0"
        sql = judge.accepted_ids_query(b_param=_lit(int(self.scope.b)), window_sql=self.scope.wsql,
                                       pack_condition=pack_cond, table=self.scope.table)
        if self.spaces:
            sql = (f"SELECT a.source_id FROM ({sql}) a WHERE "
                   + revision_space_sql("a.source_id", "source", self.spaces, table=self.scope.table))
        return self.scope._sql(sql)

    def prefetch(self, ids: Iterable[Any]) -> None:
        """개정본 원문 id 묶음의 판정을 행 조건으로 한 번에 구한다."""
        if not self.scope.present or self.complete:
            return
        todo = sorted({i for i in ids if is_revision(i) and i not in self.decided})
        if not todo or self._conn is None:
            return
        self.calls["rows"] += 1
        got = {str(r[0]) for r in self._conn.execute(
            f"SELECT j.value FROM json_each(?) j WHERE {self._cond('j.value')}", (json.dumps(todo),))}
        for i in todo:
            self.decided[i] = i in got

    def load_all(self) -> None:
        """범위의 수용 원문 전부(집합 형태). 정확 대체와 ANN 범위 후보가 쓴다."""
        if not self.scope.present or self.complete or self._conn is None:
            return
        self.calls["set"] += 1
        pack_cond = f"cv.pack_id IN (SELECT value FROM json_each({_lit(json.dumps(self.packs))}))"
        sql = judge.accepted_ids_query(b_param=_lit(int(self.scope.b)), window_sql=self.scope.wsql,
                                       pack_condition=pack_cond)
        if self.spaces:
            sql = (f"SELECT a.source_id FROM ({sql}) a WHERE "
                   + revision_space_sql("a.source_id", "source", self.spaces))
        got = {str(r[0]) for r in self._conn.execute(sql)}
        self.decided = {i: True for i in got}
        self.complete = True

    def accepts(self, row_id: str) -> bool:
        if not self.scope.present:
            return False
        if row_id in self.decided:
            return self.decided[row_id]
        if self.complete or self._conn is None:
            return False
        self.prefetch([row_id])
        return self.decided.get(row_id, False)

    def finish(self, conn: Any, rows: Iterable[Mapping[str, Any]]) -> None:
        """스냅숏을 닫기 전에 기록선을 확인하고 남은 행의 판정을 구한다."""
        self.scope.check_epoch(conn)
        self.prefetch(r.get("id") for r in rows)
        self.seal()


def _unavailable(args: Mapping[str, Any]) -> None:
    if args:
        raise ReadError(read_tx.UNAVAILABLE, "time arguments need a store with version writes enabled")


@contextlib.contextmanager
def _resolve_snapshot(shared: Any) -> Iterator[Any]:
    """The read transaction of the resolution (5.1).

    #842 M1: a new read connection loads the whole schema on its first read, and the
    version schema makes that the largest cost of one call. So an idle thread connection
    holds the read transaction (deferred ``BEGIN``, ``ROLLBACK`` at the end), as the vector
    leg does for its snapshot. Inside a unit of work (of this file or of another SQLite file
    on this thread) or an open transaction the resolution keeps ``read_transaction``, which
    refuses a unit of work as before.
    """
    from opencrab.stores._single_file import sqlite_unit_active

    conn = shared.connection()
    if shared.in_unit_of_work or sqlite_unit_active() or conn.in_transaction:
        with shared.read_transaction() as ro:
            yield ro
        return
    try:
        # BEGIN is inside the try: an interrupted BEGIN can leave the transaction open,
        # and the ROLLBACK below then closes it.
        conn.execute("BEGIN")
        yield conn
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")


def _pg_store(graph: Any) -> PgStore | None:
    """그래프가 실제 PostgreSQL 그래프 저장소면 그 엔진과 스키마다. 판본 표는 그래프 스키마에 있다."""
    from opencrab.stores.pg_graph_store import PGGraphStore

    if not isinstance(graph, PGGraphStore) or getattr(graph, "_engine", None) is None:
        return None
    return PgStore(graph._engine, graph._schema)


def resolve(*, graph: Any, docs: Any, vec: Any, sql: Any, full_scope: Iterable[str],
            args: Mapping[str, Any]) -> VersionScope | None:
    """호출의 좌표를 한 번 해석한다(5.1절). 판본 저장소가 아니면 ``None``이다(5.4절).

    판본 저장소가 아닌데 시간 인자나 재현 인자를 받으면 ``version_read_unavailable``이다. 판본 표가 없는
    파일은 스레드 연결의 ``sqlite_master`` 한 건 조회로 끝낸다. 읽기 트랜잭션을 열지 않는다.

    #893: 판본 행이 있는데 설치가 완료 상태가 아니거나 저장소들이 한 공유 파일이 아니면 조건 없는 검색으로
    돌아가지 않고 시간 인자와 무관하게 ``version_read_unavailable``로 거부한다. PostgreSQL(#882)과 같은 기준이다.
    """
    args = dict(args)
    shared = read_tx._single_shared(graph, docs, vec, sql)
    if shared is None:
        if _sqlite_mixed_version_data(graph, docs, vec, sql):
            raise ReadError(read_tx.UNAVAILABLE,
                            "this store has version rows, but its stores are not one shared SQLite file")
        return _resolve_pg(graph=graph, docs=docs, vec=vec, sql=sql, full_scope=full_scope, args=args)
    if not _sqlite_version_tables(shared.connection()):
        _unavailable(args)
        return None
    with _resolve_snapshot(shared) as conn:
        if vschema.schema_state(conn) != vschema.VersionSchemaState.INSTALLED:
            if _sqlite_version_data(conn):
                raise ReadError(read_tx.UNAVAILABLE,
                                "this store has version rows, but its version schema is incomplete")
            _unavailable(args)
            return None
        coords_ = _coordinates(read_tx.SqliteReader(graph, conn), args, full_scope)
    return _scope(shared, graph, args, coords_, None)


def _resolve_pg(*, graph: Any, docs: Any, vec: Any, sql: Any, full_scope: Iterable[str],
                args: dict[str, Any]) -> VersionScope | None:
    """단일 SQLite가 아닌 배치의 좌표 해석(#882).

    판본 저장소는 판본을 설치했고, 네 저장소가 한 PostgreSQL 저장소이며, 판본 쓰기와 같은 배치 판정
    (``pg_write.layout_error``)을 통과한 배치다. 그 밖의 배치는 PostgreSQL 저장소들이 쓰는 스키마에 판본 행이
    없으면 판본 저장소가 아니다(H-T11, 기존 ``vrev:`` 일반 행 호환). 판본 행이 있으면 조건 없는 검색으로
    돌아가지 않고 ``version_read_unavailable``로 거부한다.
    """
    from opencrab.versions import pg_schema, pg_write

    pg = _pg_store(graph)
    if pg is not None and pg_write.same_store(graph, docs, vec, sql):
        with pg.snapshot() as conn:
            if (pg_schema.tables_present(conn, pg.schema)
                    and pg_write.layout_error(conn, pg.schema, vec._table) is None):
                coords_ = _coordinates(read_tx.PgReader(graph, conn), args, full_scope)
                return _scope(None, graph, args, coords_, pg)
    if _pg_version_data(graph, docs, vec, sql):
        raise ReadError(read_tx.UNAVAILABLE,
                        "this store has version rows, but its version schema, layout or vector protection is "
                        "incomplete, or its stores are not one PostgreSQL schema")
    _unavailable(args)
    return None


# 판본 데이터를 담는 표. 기록 시계와 순번 0 행은 설치만으로 생기므로 뺀다.
_VERSION_DATA = tuple(t for t in vschema.TABLES if t not in ("record_tx", "record_clock"))


# 판본 표 이름의 목록. SQLite 이름은 대소문자를 가리지 않으므로 ``schema_state``처럼 대소문자 없이 비교한다.
# 이름은 모두 ASCII다. 그래서 연결에 등록한 ``lower`` 함수 대신 ``COLLATE NOCASE``를 쓴다.
_TABLE_LIST = ", ".join(f"'{t}'" for t in vschema.TABLES)


def _sqlite_version_tables(conn: Any) -> set[str]:
    """파일에 있는 판본 표(소문자 이름). ``sqlite_master`` 한 건 조회다."""
    return {str(r[0]).lower() for r in conn.execute(
        f"SELECT name FROM main.sqlite_master WHERE type = 'table' AND name COLLATE NOCASE IN ({_TABLE_LIST})")}  # noqa: S608


def _sqlite_version_data(conn: Any) -> bool:
    """파일의 판본 데이터 표에 행이 하나라도 있는가(#893). 호출자의 연결에서 읽는다."""
    present = _sqlite_version_tables(conn)
    return any(conn.execute(f'SELECT 1 FROM main."{t}" LIMIT 1').fetchone() is not None  # noqa: S608
               for t in _VERSION_DATA if t in present)


def _sqlite_mixed_version_data(graph: Any, docs: Any, vec: Any, sql: Any) -> bool:
    """한 공유 파일로 묶이지 않은 배치에서 저장소들이 쓰는 공유 파일에 판본 행이 있는가(#893).

    판본 표는 공유 파일에만 설치되므로 공유 파일이 없는 저장소는 보지 않는다. 같은 공유 파일은 한 번만 본다.
    닫혔거나 읽을 수 없는 공유 파일은 판본 행이 없다고 입증할 수 없으므로 ``version_read_unavailable``로 거부한다.
    """
    from opencrab.stores._single_file import SharedSqliteFile

    seen: set[int] = set()
    for store in (graph, docs, vec, sql):
        shared = getattr(store, "shared_file", None)
        if not isinstance(shared, SharedSqliteFile) or id(shared) in seen:
            continue
        seen.add(id(shared))
        try:
            found = _sqlite_version_data(shared.connection())
        except (RuntimeError, ValueError, sqlite3.Error) as exc:
            raise ReadError(read_tx.UNAVAILABLE,
                            "a shared SQLite file of these stores cannot be checked for version rows") from exc
        if found:
            return True
    return False


def _pg_version_data(graph: Any, docs: Any, vec: Any, sql: Any) -> bool:
    """PostgreSQL 저장소들이 실제로 쓰는 스키마에 판본 행이 하나라도 있는가(#882).

    그래프와 문서 저장소는 설정한 스키마를, 벡터와 등록부 저장소는 자기 연결의 검색 경로가 고르는 표의 스키마를
    본다. 엔진마다 한 연결로 조사한다. 연결할 수 없는 엔진은 행을 내지 못하므로 건너뛴다.
    """
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore

    probes: dict[int, tuple[Any, set[str], list[str]]] = {}

    def add(engine: Any, schema: str | None = None, table: str | None = None) -> None:
        if getattr(getattr(engine, "dialect", None), "name", None) != "postgresql":
            return
        _engine, schemas, tables = probes.setdefault(id(engine), (engine, set(), []))
        if schema is not None:
            schemas.add(schema)
        if table is not None:
            tables.append(table)

    for store in (graph, docs):
        if isinstance(store, (PGGraphStore, PgDocStore)):
            add(getattr(store, "_engine", None), schema=store._schema)
    # 벡터 저장소는 SQLAlchemy PostgreSQL 엔진과 표 이름을 가진 저장소만 본다.
    add(getattr(vec, "_engine", None), table=getattr(vec, "_table", None))
    add(getattr(sql, "_engine", None), table="packs")
    for engine, schemas, tables in probes.values():
        try:
            with engine.connect() as conn:
                for table in tables:
                    found = conn.execute(text(
                        "SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE c.oid = to_regclass(:t)"), {"t": table}).scalar()
                    if found is not None:
                        schemas.add(found)
                rels = conn.execute(text(
                    "SELECT quote_ident(n.nspname) || '.' || quote_ident(c.relname) FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = ANY(:s) "
                    "AND c.relkind IN ('r', 'p') AND c.relname = ANY(:t)"),
                    {"s": sorted(schemas), "t": list(_VERSION_DATA)}).scalars().all()
                if rels and conn.execute(text(" UNION ALL ".join(
                        f"(SELECT 1 FROM {rel} LIMIT 1)" for rel in rels))).first() is not None:  # noqa: S608
                    return True
        except OperationalError:
            continue
    return False


def _coordinates(r: read_tx.Reader, args: dict[str, Any], full_scope: Iterable[str]) -> tuple[Any, ...]:
    started = coords.now_us()
    epoch, h, h_us = read._clock(r)
    b, known_at, source = read._resolve_known(r, args, epoch, h, max(started, h_us))
    packs = sorted(set(full_scope), key=judge.utf8)
    ctx = read.Ctx(r, Request(args={}, limit=1), args, epoch, b, known_at, source, started, packs, "")
    ctx.params = {"b": b}
    if packs:
        read._scope_sql(ctx)
    read._as_of_coords(ctx)
    present = False
    if packs:
        row = r.one("search:present", f"SELECT 1 FROM {r.table('versions')} v WHERE v.first_recorded_seq <= :b AND "
                    + read._scope_sql(ctx, source_keys=False, logical_ids=False) + " LIMIT 1", ctx.p())
        present = row is not None
    return epoch, b, known_at, source, started, ctx.valid_at, dict(ctx.window or {}), ctx.tzdata_version, \
        present, tuple(packs)


def _scope(shared: Any, graph: Any, args: dict[str, Any], c: tuple[Any, ...], pg: PgStore | None) -> VersionScope:
    epoch, b, known_at, source, started, valid_at, window, tzdata, present, packs = c
    return VersionScope(shared, graph, args, epoch, b, known_at, source, started, valid_at, window,
                        tzdata, present, packs, wsql=window_sql(window), pg=pg)
