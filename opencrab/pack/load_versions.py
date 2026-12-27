"""by-pack 판본 입력 적재기(#808 계약 5.1절, 8.3절, 10.3절, 18절 U2, #848).

팩 빌드가 낸 ``versions.jsonl``(샤드 포함)을 판본 쓰기 함수로 적재한다. 한 줄이 한 묶음이고 한 트랜잭션이다.
줄의 키는 ``build``(필수), ``sources``(선택), ``items``(필수)다. ``pack_id``와 ``dry_run``은 적재기가 정한다.
모든 줄의 ``build``가 같아야 한다.

- 옛 빌드 거부(W-T05b): 팩별 빌드 기록과 대조해 옛 빌드의 실행을 거부한다. 대조와 기록 갱신은 각 줄의 판본
  쓰기 트랜잭션 안에서 한다(``opencrab.versions.loader_build``).
- ``fill_expected``(8.3절): 원자료를 권위로 삼는 전량 재적재용이다. 쓰기 전에 모든 줄을 ``dry_run``으로 읽고
  ``expected``가 없는 ``record`` 항목만 채운다. 미등록은 ``"absent"``, 현재 상태는 digest와 무관하게 처음
  읽은 ``{epoch, recorded_from_seq}``다. 철회 상태와 ``retract`` 항목은 채우지 않는다. 철회의 복구는
  철회 순번을 적은 명시적 항목으로만 한다(W-05).
- 한 호출의 모든 줄은 호출이 시작할 때의 팩 세대에만 쓴다. 그 뒤에 팩이 지워지고 다시 만들어지면 다음
  줄에서 ``pack_write_rejected``로 멈춘다(#1001).
- 첫 거부에서 멈춘다. 앞 줄의 확정은 그대로 남는다. 응답의 ``version_ids``는 쓴 판본과 ``unchanged`` 판본의
  id 전부다. 외부 적재 오케스트레이터가 이 목록을 ``incremental_finalize(version_input=...)``에 넘긴다.

노드, 엣지, 청크 적재와 마감은 하지 않는다. 그 순서는 외부 오케스트레이터가 정한다(10.3절).

관측 경계(``docs/observability-rules.md``): 실행마다 새 식별자를 둔다. 쓰기 전 거부, 시작, 확정한 줄, 멈춤,
실패, 완료를 같은 식별자와 단조 경과 시간으로 기록한다. 이벤트는 고정 단계, 집계, 오류 이름만 담는다. 입력
원문, 예외 원문, 팩 이름과 내용은 기록하지 않는다. 가드와 principal의 거부는 이 경계 밖이다.
"""

from __future__ import annotations

import copy
import json
import logging
import uuid
from collections import Counter
from pathlib import Path
from time import monotonic
from typing import Any

from opencrab.locking import write_lock
from opencrab.pack.live_data import require_live_data
from opencrab.pack.prepared_write import WritePlan, prepared_write
from opencrab.versions.entry import plan_versions
from opencrab.versions.errors import VersionWriteError

logger = logging.getLogger(__name__)

LINE_FIELDS = frozenset({"build", "sources", "items"})


class LoaderLineError(VersionWriteError):
    """쓰기 전의 줄 검증 거부. 응답에 줄 번호(1부터)를 더한다. 아무것도 쓰지 않았다."""

    def __init__(self, line: int, error: str, *, detail: str = "", item: int | None = None) -> None:
        super().__init__(error, item=item, detail=detail)
        self.line = line

    def payload(self) -> dict[str, Any]:
        out = super().payload()
        out["line"] = self.line
        return out


def _event(level: int, message: str, *args: Any) -> None:
    try:
        logger.log(level, message, *args)
    except Exception:  # 관측 실패가 이미 확정한 줄이나 원래 오류를 가리지 않는다.
        pass


def _elapsed_ms(start: float) -> int:
    return int((monotonic() - start) * 1000)


def _read_lines(path: Path | str) -> list[tuple[int, dict[str, Any]]]:
    """줄을 읽고 모양을 검사한다. 기록 축 키 검사를 줄 모양 검사보다 먼저 한다(#808 계약 7.5절)."""
    from opencrab.pack.jsonl_io import iter_jsonl_lines
    from opencrab.versions.request import reject_recorded_keys

    out: list[tuple[int, dict[str, Any]]] = []
    for number, text in enumerate(iter_jsonl_lines(path), start=1):
        if not text.strip():
            continue
        try:
            raw = json.loads(text)
        except ValueError:
            raise LoaderLineError(number, "invalid_request", detail="the line is not valid JSON") from None
        try:
            reject_recorded_keys(raw)
        except VersionWriteError as exc:
            raise LoaderLineError(number, exc.error, detail=exc.detail, item=exc.item) from None
        if not isinstance(raw, dict):
            raise LoaderLineError(number, "invalid_request", detail="a line must be an object")
        extra = sorted(set(raw) - LINE_FIELDS)
        if extra:
            raise LoaderLineError(number, "invalid_request",
                                  detail="a line takes only build, sources and items; got " + ", ".join(extra))
        if "build" not in raw or "items" not in raw:
            raise LoaderLineError(number, "invalid_request", detail="a line needs build and items")
        out.append((number, raw))
    if not out:
        raise LoaderLineError(0, "invalid_request", detail="the versions input has no lines")
    return out


def _common_build(lines: list[tuple[int, dict[str, Any]]]) -> Any:
    from opencrab.versions.loader_build import parse_build

    first_line, first = lines[0]
    try:
        build = parse_build(first["build"])
    except VersionWriteError as exc:
        raise LoaderLineError(first_line, exc.error, detail=exc.detail) from None
    for number, raw in lines[1:]:
        if raw["build"] != first["build"]:
            raise LoaderLineError(number, "invalid_request", detail="every line must carry the same build")
    return build


def _batch(pack_name: str, raw: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"pack_id": pack_name, "items": copy.deepcopy(raw["items"])}
    if "sources" in raw:
        out["sources"] = copy.deepcopy(raw["sources"])
    if dry_run:
        out["dry_run"] = True
    return out


def _fill(batch: dict[str, Any], report: dict[str, Any]) -> int:
    """``dry_run`` 결과로 빠진 ``expected``를 채운다. 채운 항목 수를 돌려준다."""
    filled = 0
    states = {row["item"]: row.get("state") for row in report.get("items", [])}
    for index, item in enumerate(batch["items"]):
        if not isinstance(item, dict) or "expected" in item or item.get("op") != "record":
            continue
        state = states.get(index)
        if not isinstance(state, dict):
            continue
        if state.get("kind") == "absent":
            item["expected"] = "absent"
        elif state.get("kind") == "current":
            item["expected"] = {"epoch": state["epoch"], "recorded_from_seq": state["recorded_from_seq"]}
        else:
            continue
        filled += 1
    return filled


def _count(result: dict[str, Any]) -> dict[str, int]:
    return dict(Counter(str(row.get("result")) for row in result.get("items", [])))


def load_versions(
    pack_name: str,
    path: Path | str,
    *,
    graph: Any,
    docs: Any,
    vec: Any,
    sql: Any,
    hybrid: Any = None,
    fill_expected: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """``versions.jsonl`` 하나를 적재한다. 응답은 실행 보고다.

    쓰기 전의 거부(줄 모양, 빌드 불일치, 기록 축 키)는 ``LoaderLineError``로 올린다. 쓰기 중의 거부는
    ``stopped``에 줄 번호, 분류와 14절 오류 객체로 담고 멈춘다. 앞 줄의 확정은 남는다. 예상 밖 실패는
    기록하고 그대로 올린다.
    """
    require_live_data("load_versions")
    from opencrab.pack.load import _require_bound_principal
    from opencrab.versions import entry

    principal = _require_bound_principal()
    shared = getattr(sql, "shared_file", None)
    if shared is not None and (shared.in_unit_of_work or shared.connection().in_transaction):
        raise VersionWriteError("version_write_unavailable", detail="the loader needs a separate transaction per line")
    run_id = uuid.uuid4().hex[:12]
    started = monotonic()
    mode = "dry_run" if dry_run else "apply"
    try:
        # 입력을 읽는 동안 다시 만들어진 팩에도 쓰지 않도록 먼저 읽는다.
        incarnation = entry.start_incarnation(pack_name, graph=graph, docs=docs, vec=vec, sql=sql)
        lines = _read_lines(path)
        build = _common_build(lines)
    except FileNotFoundError:
        _event(logging.WARNING, "versions load refused run=%s line=0 error=invalid_request elapsed_ms=%d",
               run_id, _elapsed_ms(started))
        raise LoaderLineError(0, "invalid_request", detail="the versions input does not exist") from None
    except LoaderLineError as exc:
        _event(logging.WARNING, "versions load refused run=%s line=%d error=%s elapsed_ms=%d",
                       run_id, exc.line, exc.error, _elapsed_ms(started))
        raise
    except (KeyboardInterrupt, SystemExit):
        _event(logging.WARNING, "versions load cancelled run=%s line=0 elapsed_ms=%d", run_id, _elapsed_ms(started))
        raise
    except Exception as exc:
        _event(logging.WARNING, "versions load failed run=%s line=0 error_type=%s elapsed_ms=%d",
                       run_id, type(exc).__name__, _elapsed_ms(started))
        raise
    _event(logging.INFO, "versions load start run=%s mode=%s lines=%d fill_expected=%s",
                run_id, mode, len(lines), bool(fill_expected))
    stores = {"graph": graph, "docs": docs, "vec": vec, "sql": sql, "hybrid": hybrid,
              "expected_incarnation": incarnation}

    def write_line(raw: dict[str, Any]) -> dict[str, Any]:
        batch = _batch(pack_name, raw)

        def plan() -> WritePlan | None:
            if incarnation == "":
                return None  # 시작할 때 쓸 수 있는 팩이 없었다. ``record``가 모든 줄을 거부한다.
            # 이 줄을 임베딩하는 동안의 변경은 잠금을 얻은 직후에, 시작한 뒤의 변경은 ``record``가 견준다. 잠금
            # 직후의 비교가 없으면, 그동안 남의 팩이 됐을 때 인가가 먼저 "팩 없음"으로 거부한다.
            return plan_versions(batch, graph=graph, docs=docs, vector=vec, sql=sql, principal=principal)

        with prepared_write("versions load", plan, write_lock):
            return entry.record(batch, principal=principal, channel="loader", loader_build=build, **stores)

    report: dict[str, Any] = {
        "run_id": run_id, "mode": mode, "pack_id": pack_name, "build": build.public(), "lines": len(lines),
        "fill_expected": bool(fill_expected), "filled": 0, "batches": [], "version_ids": [], "stopped": None,
    }
    number = lines[0][0]
    try:
        for number, raw in lines:
            if fill_expected or dry_run:
                preview = entry.record(_batch(pack_name, raw, dry_run=True), principal=principal,
                                       channel="loader", loader_build=build, **stores)
                if fill_expected:
                    filled = _fill(raw, preview)
                    report["filled"] += filled
                    if dry_run and filled:
                        # 실제 쓰기에 넘길 기대 상태로 다시 판정한다. 보충 전의 거부를 보고하지 않는다.
                        preview = entry.record(_batch(pack_name, raw, dry_run=True), principal=principal,
                                               channel="loader", loader_build=build, **stores)
                if dry_run:
                    report["batches"].append({"line": number, **preview})
        if dry_run:
            _event(logging.INFO, "versions load done run=%s mode=%s lines=%d committed=0 elapsed_ms=%d",
                        run_id, mode, len(lines), _elapsed_ms(started))
            return report
        for number, raw in lines:
            result = write_line(raw)
            report["batches"].append({"line": number, **result})
            report["version_ids"].extend(row["version_id"] for row in result["items"])
            counts = _count(result)
            _event(logging.INFO, "versions load line run=%s line=%d seq=%s results=%s elapsed_ms=%d",
                        run_id, number, result.get("seq"), ",".join(f"{k}:{v}" for k, v in sorted(counts.items())),
                        _elapsed_ms(started))
    except (KeyboardInterrupt, SystemExit):
        _event(logging.WARNING, "versions load cancelled run=%s line=%d elapsed_ms=%d",
               run_id, number, _elapsed_ms(started))
        raise
    except Exception as exc:
        refused = entry.refusal(exc)
        done = sum(1 for b in report["batches"] if "seq" in b)
        if refused is None:
            _event(logging.WARNING, "versions load failed run=%s line=%d error_type=%s committed_lines=%d elapsed_ms=%d",
                           run_id, number, type(exc).__name__, done, _elapsed_ms(started))
            raise
        report["stopped"] = {"line": number, "kind": refused.kind, "error": refused.payload}
        _event(logging.WARNING, "versions load stopped run=%s line=%d error=%s committed_lines=%d elapsed_ms=%d",
                       run_id, number, refused.payload.get("error"), done, _elapsed_ms(started))
        return report
    _event(logging.INFO, "versions load done run=%s mode=%s lines=%d committed=%d elapsed_ms=%d",
                run_id, mode, len(lines), len(lines), _elapsed_ms(started))
    return report
