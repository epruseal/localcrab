"""게시된 단일 SQLite DB에서 없어진 원본 표를 찾는다(#954).

저장소는 빠진 표를 ``CREATE TABLE IF NOT EXISTS``로 만든다. 새 설치에는 맞지만 게시된 DB에서 원본 표가
없어졌다면 유실을 0건인 정상 표로 바꾼다. 그래서 단일 DB를 여는 쪽은 저장소를 만들기 전에 이 모듈로
원본 표를 확인한다. 판정은 읽기만 하며 표의 내용은 보지 않는다.

다시 만들 수 있는 표(원문 FTS, 노드 BM25)는 대상이 아니다. 판본 표는 게시 뒤에 설치하므로 게시 manifest로
유무를 알 수 없다. 단일 모드가 읽지 않는 ``billing_events``도 뺀다.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

# 저장소를 한 번 열면 늘 생기고 단일 모드보다 먼저 있던 표다. 정상 이력의 단일 DB에는 모두 있다.
# 새 표를 만드는 판본에서 이 목록에 그 표를 넣으면 이전 판본의 단일 DB가 열리지 않는다. 그런 표는
# PUBLISHED_SOURCE_TABLES에 넣는다.
# 한 줄은 저장소가 함께 만드는 표와, 그 표가 있던 저장소에만 생기는 뒤 판의 표다. 첫 판에는 ``users``의 줄이 없었다.
_TABLE_GROUPS = (
    (("graph_nodes", "graph_edges"), ("graph_migration_receipts",)),
    (("doc_nodes", "doc_sources", "audit_log"), ("doc_source_integrity", "doc_source_changes", "doc_sources_fts", "doc_nodes_bm25_meta")),
    (("ontology_nodes", "ontology_edges", "impact_records", "lever_simulations", "rebac_policies"), ("users", "api_tokens", "packs")),
    (("users", "api_tokens", "packs"), ()),
)
REQUIRED_SOURCE_TABLES = tuple(name for together, _later in _TABLE_GROUPS for name in together)

# 정상 이력에서 없을 수 있는 원본 표다. 뒤 판본이 더했거나, 기능을 처음 쓸 때 생기거나, 게시 도구가 만든다.
# 게시 manifest의 tables에 있을 때만 유실로 본다.
PUBLISHED_SOURCE_TABLES = (
    "doc_source_integrity", "graph_migration_receipts",
    "pack_delete_operations", "pack_delete_active",
    "node_aliases", "duplicate_candidates", "approval_queue", "workflow_runs", "action_log",
)

# vec0 가상 표의 이름은 설정이 정한다. manifest에는 가상 표가 없고 그림자 표만 있으므로 이 접미사로 찾는다.
# 셋이 모두 있어야 vec0 표로 본다. 하나만 보면 이름이 비슷한 일반 표를 유실로 잘못 읽는다.
_VEC0_SHADOW_SUFFIXES = ("_vector_chunks00", "_chunks", "_rowids")
VECTOR_TABLE_LABEL = "vec0 vector table"

# 새 설치의 빈 root에만 있는 표다(#973). 벡터 저장소가 vec0 표를 처음 만드는 트랜잭션에서 지운다. 그래서 manifest에만
# 있고 DB에 없으면 vec0 표를 만든 적이 있다는 뜻이다. 이 판정이 없으면 그 표의 유실이 빈 새 표로 가려진다.
VECTOR_TABLE_PENDING = "vector_table_pending"

SCHEMA_QUERY = "SELECT name, sql FROM main.sqlite_master WHERE type='table'"


class SourceTablesMissingError(RuntimeError):
    """게시된 단일 DB에 원본 표가 없다. 문장에는 표 이름과 할 일만 담는다."""

    def __init__(self, tables: Iterable[str]) -> None:
        self.tables = tuple(tables)
        super().__init__(
            f"single SQLite database lost source tables: {', '.join(self.tables)}. "
            "The database was not opened, so no empty table hides the loss. "
            "Stop the services and restore a backup set with python -m opencrab.stores.single_restore."
        )


def lost_source_tables(schema: Iterable[tuple[str, str | None]]) -> tuple[str, ...]:
    """게시하지 않은 DB 하나의 ``SCHEMA_QUERY`` 행만으로 없어진 표를 찾는다(#1456).

    함께 생긴 표도 나중에 생긴 표도 없으면 유실로 보지 않는다. 벡터 표의 이름은 설정이 정하므로 근거가 아니다.
    """
    from opencrab.stores._single_file import ascii_identifier
    from opencrab.stores.sqlite_vec_store import _is_vec0

    present = {ascii_identifier(name) for name, sql in schema if not _is_vec0(sql)}
    return tuple(name for together, later in _TABLE_GROUPS if present.intersection((*together, *later))
                 for name in together if name not in present)


def missing_source_tables(schema: Iterable[tuple[str, str | None]], manifest: dict[str, Any]) -> tuple[str, ...]:
    """``SCHEMA_QUERY``의 행과 게시 manifest로 없어진 원본 표의 이름을 돌려준다.

    같은 이름의 뷰는 표가 아니므로 없는 것으로 센다. 이름과 차원이 다른 벡터 표는 벡터 저장소의 기존 보호가
    거부한다. 여기서는 ``vec0`` 표가 하나도 남지 않은 경우만 본다. manifest에 ``tables``가 없으면 고정 필수
    표만 확인한다.
    """
    from opencrab.stores._single_file import ascii_identifier
    from opencrab.stores.sqlite_vec_store import _is_vec0

    rows = list(schema)
    present = {ascii_identifier(name) for name, _ in rows}
    tables = manifest.get("tables")
    published = {ascii_identifier(name) for name in tables} if isinstance(tables, dict) else set()
    expected = (*REQUIRED_SOURCE_TABLES, *(name for name in PUBLISHED_SOURCE_TABLES if name in published))
    missing = [name for name in expected if name not in present]
    first = _VEC0_SHADOW_SUFFIXES[0]
    bases = [name.removesuffix(first) for name in published if name.endswith(first)]
    had_vector = any(all(base + suffix in published for suffix in _VEC0_SHADOW_SUFFIXES) for base in bases)
    had_vector = had_vector or (VECTOR_TABLE_PENDING in published and VECTOR_TABLE_PENDING not in present)
    if had_vector and not any(_is_vec0(sql) for _, sql in rows):
        missing.append(VECTOR_TABLE_LABEL)
    return tuple(missing)
