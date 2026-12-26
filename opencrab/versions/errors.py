"""판본 쓰기 오류와 응답 모양(#808 계약 14절)."""

from __future__ import annotations

from typing import Any

from opencrab.common.error_name import ErrorName

# DB 트리거가 RAISE로 내는 이름이다. 쓰기 함수는 sqlite3 오류 문장에서 이 이름을 찾아 오류로 바꾼다.
TRIGGER_ERRORS = (
    "reserved_id",
    "version_content_immutable",
    "version_history_immutable",
    "version_owner_mismatch",
    "version_edge_endpoint_mismatch",
)


class VersionWriteError(Exception):
    """판본 쓰기의 거부. ``payload()``가 14절의 오류 응답이다."""

    def __init__(self, error: str, *, item: int | None = None, version_id: str | None = None,
                 detail: str = "", state: dict[str, Any] | None = None) -> None:
        super().__init__(f"{error}: {detail}" if detail else error)
        self.error = error
        self.item = item
        self.version_id = version_id
        self.detail = detail
        self.state = state

    def payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": ErrorName(self.error), "item": self.item, "version_id": self.version_id,
                               "detail": self.detail}
        if self.state is not None:
            out["state"] = self.state
        return out


class ReservedIdError(ValueError):
    """기존 쓰기 경로가 예약 접두사 id를 쓰려 했다(#808 계약 W-07, 9.3절)."""

    error = "reserved_id"

    def __init__(self, ident: str) -> None:
        super().__init__(f"reserved_id: version-owned id prefix is reserved: {ident!r}")
        self.ident = ident


class VersionOwnedRowError(ValueError):
    """기존 쓰기 경로가 판본 소유 행을 바꾸거나 지우려 했다(#807 모델 8.1절)."""

    def __init__(self, error: str, ident: str) -> None:
        super().__init__(f"{error}: {ident!r}")
        self.error = error
        self.ident = ident


class VersionVectorUnprotectedError(RuntimeError):
    """판본 표가 있는 PostgreSQL 스키마에서 벡터 표에 보호 트리거가 없다(#881)."""

    error = "version_vector_table_unprotected"

    def __init__(self, table: str) -> None:
        super().__init__(f"version_vector_table_unprotected: run 'opencrab versions install --apply' ({table!r})")
        self.table = table


class VersionMigrationUnsupportedError(RuntimeError):
    """판본 표를 모르는 이관 도구가 판본 표가 있는 저장소를 만났다(#808 계약 10.4절)."""

    error = "version_migration_unsupported"

    def __init__(self, detail: str) -> None:
        super().__init__(f"version_migration_unsupported: {detail}")
        self.detail = detail


def trigger_error_name(exc: BaseException) -> str | None:
    """sqlite3 오류 문장에서 판본 트리거의 오류 이름을 찾는다."""
    text = str(exc)
    for name in TRIGGER_ERRORS:
        if name in text:
            return name
    return None
