"""문서 저장소의 팩 소유 판정이 문자열이 아닌 값을 어떻게 읽는지 고정한다(#222, #226).

``list_sources_scoped``는 팩 복제의 범위다. 배열이나 객체 ``pack_id``를 "없음"으로 읽으면 ``source``를
대신 보게 되어 소유가 아닌 원문이 복제에 들어간다.
"""

from __future__ import annotations

import json
import os
import uuid

import pytest

PACK, OTHER = "pack-a", "pack-z"

_SHAPES = {
    "match": PACK, "other": OTHER, "array": [PACK], "array-two": [PACK, OTHER], "array-falsy": [0], "array-null": [None],
    "array-empty": [], "object": {"x": PACK}, "object-empty": {}, "null": None, "empty": "", "zero": 0, "zero-float": 0.0,
    "false": False, "true": True, "one": 1,
}
# 값이 없는 것으로 치는 형상. 이때만 source를 대신 본다.
_ABSENT = {"null", "empty", "zero", "zero-float", "false"}
_CONTAINERS = {"list-of-dict": [{"pack_id": PACK}], "list-of-dict-source": [{"source": PACK}], "list-scalar": [PACK], "text": PACK, "null": None}


@pytest.fixture(params=["sqlite", "postgres"])
def store(request, tmp_path):
    if request.param == "sqlite":
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

        docs = LocalSQLDocStore(str(tmp_path / "doc_store.db"))
        yield docs
        docs.close()
        return
    url = os.environ.get("OPENCRAB_PG_TEST_URL")
    if not url:
        pytest.skip("OPENCRAB_PG_TEST_URL not set")
    from sqlalchemy import create_engine, text

    from opencrab.stores._pg_url import normalize_pg_url
    from opencrab.stores.pg_doc_store import PgDocStore

    engine = create_engine(normalize_pg_url(url))
    schema = f"t773_{uuid.uuid4().hex[:10]}"
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    docs = PgDocStore(engine, schema=schema)
    yield docs
    docs.close()
    with engine.begin() as conn:
        conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    engine.dispose()


def test_source_scope_reads_only_string_owners(store) -> None:
    for name, value in _SHAPES.items():
        store.upsert_source(f"pack:{name}", "text", {"pack_id": value})
        store.upsert_source(f"both:{name}", "text", {"pack_id": value, "source": PACK})
        store.upsert_source(f"source:{name}", "text", {"source": value})
    for name, value in _CONTAINERS.items():
        store.upsert_source(f"container:{name}", "text", value)
    got = {row["source_id"] for row in store.list_sources_scoped([PACK], limit=1000)}
    assert got == {"pack:match", "both:match", "source:match", *(f"both:{name}" for name in _ABSENT)}


def test_node_scope_reads_only_string_owners(store) -> None:
    for name, value in _SHAPES.items():
        store.upsert_node_doc("subject", "Entity", f"pack:{name}", {"pack_id": value})
    for name, value in _CONTAINERS.items():
        store.upsert_node_doc("subject", "Entity", f"container:{name}", value)
    assert {row["node_id"] for row in store.list_nodes_scoped([PACK], limit=1000)} == {"pack:match"}


def test_node_scope_keeps_the_space_filter(store) -> None:
    store.upsert_node_doc("concept", "Entity", "in-space", {"pack_id": PACK})
    store.upsert_node_doc("subject", "Entity", "other-space", {"pack_id": PACK})
    assert {row["node_id"] for row in store.list_nodes_scoped([PACK], space="concept", limit=100)} == {"in-space"}


@pytest.mark.parametrize("name", ["one", "true", "array", "array-two", "array-falsy", "array-null", "array-empty", "object", "object-empty"])
def test_sqlite_node_scope_matches_the_text_of_a_non_string_owner(tmp_path, name) -> None:
    """#226의 기준선이다. SQLite는 문자열이 아닌 ``pack_id``를 글자로 바꿔 비교하므로 그 글자를 댄 범위에 든다."""
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    value = _SHAPES[name]
    scope = json.dumps(value, separators=(",", ":")) if isinstance(value, (list, dict)) else str(value)
    docs = LocalSQLDocStore(str(tmp_path / "doc_store.db"))
    try:
        docs.upsert_node_doc("subject", "Entity", "row", {"pack_id": value})
        assert [row["node_id"] for row in docs.list_nodes_scoped([scope], limit=100)] == ["row"]
    finally:
        docs.close()
