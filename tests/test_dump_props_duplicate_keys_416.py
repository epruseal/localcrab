"""#416: dump_props rejects output with a duplicate JSON key name."""

from __future__ import annotations

import json
import sqlite3

import pytest

from opencrab.stores._json import dump_props


class _OddKey(str):
    """A str subclass that never compares equal, so a dict holds it next to the plain key."""

    def __hash__(self) -> int:
        return id(self)

    def __eq__(self, other: object) -> bool:
        return self is other


@pytest.mark.parametrize("obj", [
    {1: "a", "1": "b"},
    {True: "a", "true": "b"},
    {None: "a", "null": "b"},
    {"m": {1: "x", "1": "y"}},
    {"l": [{"ok": 1}, {1: "x", "1": "y"}]},
    {chr(0x10000): 1, chr(0xD800) + chr(0xDC00): 2},
    {_OddKey("pack_id"): "pa", "pack_id": "pb"},
])
def test_dump_props_rejects_duplicate_key_names(obj):
    with pytest.raises(ValueError, match="duplicate key"):
        dump_props(obj)


@pytest.mark.parametrize("obj", [
    {"pack_id": "pa", "title": "오", "n": [1, {"a": None}]},
    {1: "a", "2": "b", "nested": {3: [4]}},
    {},
    [{"a": 1}, {"a": 2}],
])
@pytest.mark.parametrize("ensure_ascii", [True, False])
def test_dump_props_output_is_unchanged_without_collision(obj, ensure_ascii):
    assert dump_props(obj, ensure_ascii=ensure_ascii) == json.dumps(
        obj, ensure_ascii=ensure_ascii, allow_nan=False)


def test_doc_store_write_with_colliding_keys_raises_and_writes_nothing(tmp_path):
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    store = LocalSQLDocStore(str(tmp_path / "doc_store.db"))
    try:
        with pytest.raises(ValueError):
            store.upsert_node_doc("concept", "Concept", "n1", {_OddKey("pack_id"): "pa", "pack_id": "pb"})
    finally:
        store.close()
    conn = sqlite3.connect(str(tmp_path / "doc_store.db"))
    assert conn.execute("SELECT count(*) FROM doc_nodes").fetchone()[0] == 0
    conn.close()
