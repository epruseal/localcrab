"""issue #821: list_packs and count_exported_nodes_scoped read only indexes.

The new SQLite path must return exactly what the current guarded SQL returns.
Each test builds one store, reads the result with the index-only path, then
turns the path off (``_pack_index_reads_exact`` -> False) and reads the
current SQL result from the same data. The two results must be equal.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest

from opencrab.stores._sql_dialect import sqlite_json5_valid_supported
from opencrab.stores.local_graph_store import LocalGraphStore

pytestmark = pytest.mark.skipif(
    not sqlite_json5_valid_supported(),
    reason="the index-only path needs json_valid(x, 3) (SQLite 3.45 or later)",
)


@pytest.fixture
def store(tmp_path):
    s = LocalGraphStore(str(tmp_path / "graph.db"))
    yield s
    s.close()


def _insert(store: LocalGraphStore, node_id: str, raw: str, space: str | None = None) -> None:
    store._conn.execute(
        "INSERT INTO graph_nodes(node_type, node_id, space_id, properties) "
        "VALUES ('Item', :id, :space, :raw)",
        {"id": node_id, "space": space, "raw": raw},
    )
    store._conn.commit()


def _props(**kw: Any) -> str:
    return json.dumps(kw, ensure_ascii=False)


def _seed_odd_shapes(store: LocalGraphStore) -> None:
    """Rows that stress every rule the current SQL applies."""
    rows = [
        # Ordinary string packs, with anchors and plain members.
        ("dataset:alpha", _props(pack_id="alpha", title="Alpha T", description="Alpha D")),
        ("a1", _props(pack_id="alpha", title="member title", source_package_title="Zeta")),
        ("a2", _props(pack_id="alpha", body="x" * 500), "s1"),
        # Anchor title is empty text: COALESCE keeps '' and never falls back.
        ("dataset:beta", _props(pack_id="beta", title="", description="")),
        ("b1", _props(pack_id="beta", source_package_title="Beta Src")),
        # Anchor title is JSON null: falls back to MAX(source_package_title).
        ("dataset:gamma", _props(pack_id="gamma", title=None)),
        ("g1", _props(pack_id="gamma", source_package_title="Gamma A")),
        ("g2", _props(pack_id="gamma", source_package_title="Gamma B"), "s1"),
        # No anchor, no source title: empty title.
        ("d1", _props(pack_id="delta", title="not shown")),
        # Anchor node that belongs to ANOTHER pack: not an anchor of "eps".
        ("dataset:eps", _props(pack_id="alpha", title="wrong anchor")),
        ("e1", _props(pack_id="eps", source_package_title="Eps Src")),
        # Anchor with a non-string title value.
        ("dataset:num_title", _props(pack_id="num_title", title=42, description=7)),
        # Falsy and non-string pack_id values.
        ("f_empty", _props(pack_id="")),
        ("f_zero", _props(pack_id=0)),
        ("f_false", _props(pack_id=False)),
        ("f_true", _props(pack_id=True)),
        ("f_null", _props(pack_id=None)),
        ("f_absent", _props(name="no pack")),
        ("f_int", _props(pack_id=1)),
        ("dataset:1", _props(pack_id=1, title="int anchor")),
        # Integer and real spellings of one value are kept apart here: the
        # current SQL leaves the reported spelling of such a mixed group
        # undefined (see list_packs docstring).
        ("f_real", '{"pack_id": 2.5}'),
        ("f_real_dup", '{"pack_id": 2.50}'),
        ("f_str_zero", _props(pack_id="0")),
        ("f_str_one", _props(pack_id="1")),
        ("f_str_true", _props(pack_id="True")),
        ("f_array", _props(pack_id=[1, 2])),
        ("f_object", _props(pack_id={"k": "v"})),
        ("f_top_array", "[1, 2, 3]"),
        # JSON5 text: json_extract and json_valid(x, 3) both accept it.
        ("j5a", "{pack_id: 'alpha', title: 'j5',}"),
        ("j5b", "{pack_id: 'json5pack', source_package_title: 'J5 Src'}"),
        ("dataset:json5pack", "{pack_id: 'json5pack', title: 'J5 Anchor', description: 'J5 D',}"),
        # Non-ASCII pack id and source title.
        ("u1", _props(pack_id="unicode-팩", source_package_title="유니코드")),
    ]
    for row in rows:
        _insert(store, *row)


def _current(store: LocalGraphStore, monkeypatch, call):
    with monkeypatch.context() as m:
        m.setattr(type(store), "_pack_index_reads_exact", lambda self: False)
        return call()


def _assert_list_packs_equal(store: LocalGraphStore, monkeypatch, min_nodes: int) -> None:
    new = store.list_packs(min_nodes)
    old = _current(store, monkeypatch, lambda: store.list_packs(min_nodes))
    # Ties have no order in the current SQL, so compare the sorted rows and
    # the count order separately.
    key = lambda r: (r["pack_id"], r["node_count"], r["sample_title"], r["sample_description"])  # noqa: E731
    assert sorted(new, key=key) == sorted(old, key=key)
    assert [r["node_count"] for r in new] == [r["node_count"] for r in old]
    assert [r["node_count"] for r in new] == sorted((r["node_count"] for r in new), reverse=True)


@pytest.mark.parametrize("min_nodes", [0, 1, 2, 3])
def test_list_packs_index_only_equals_current_sql(store, monkeypatch, min_nodes):
    _seed_odd_shapes(store)
    assert store._pack_index_reads_exact() is True
    _assert_list_packs_equal(store, monkeypatch, min_nodes)


def test_list_packs_known_values_on_odd_shapes(store):
    """Pin the expected values so both paths cannot drift together."""
    _seed_odd_shapes(store)
    rows = {r["pack_id"]: r for r in store.list_packs(0)}
    assert rows["alpha"]["node_count"] == 5  # anchor, a1, a2, foreign anchor, j5a
    assert rows["alpha"]["sample_title"] == "Alpha T"
    assert rows["alpha"]["sample_description"] == "Alpha D"
    assert rows["beta"]["sample_title"] == ""
    assert rows["gamma"]["sample_title"] == "Gamma B"
    assert rows["delta"]["sample_title"] == ""
    assert rows["eps"]["sample_title"] == "Eps Src"
    assert rows["json5pack"]["sample_title"] == "J5 Anchor"
    assert rows["json5pack"]["sample_description"] == "J5 D"
    assert rows["unicode-팩"]["sample_title"] == "유니코드"
    # A number and a string with the same text are two groups.

    def groups(pid: str) -> list[tuple[int, str]]:
        return sorted(
            (r["node_count"], r["sample_title"]) for r in store.list_packs(0) if r["pack_id"] == pid
        )

    assert groups("1") == [(1, ""), (3, "int anchor")]  # number 1 and true; text "1"
    assert groups("0") == [(1, ""), (2, "")]  # text "0"; number 0 and false
    assert groups("2.5") == [(2, "")]
    assert groups("") == [(1, "")]
    assert groups("[1,2]") == [(1, "")]
    assert groups('{"k":"v"}') == [(1, "")]


def test_list_packs_empty_store(store, monkeypatch):
    assert store.list_packs(0) == []
    assert _current(store, monkeypatch, lambda: store.list_packs(0)) == []


_SCOPES = [
    ["alpha"],
    ["alpha", "beta", "gamma"],
    ["", "0", "1", "True", "False", "missing"],
    ["json5pack", "unicode-팩", "eps"],
    ["[1,2]", '{"k":"v"}'],
    [""],
]


@pytest.mark.parametrize("scope", _SCOPES)
@pytest.mark.parametrize("space", [None, "s1", "nope"])
def test_count_scoped_index_only_equals_current_sql(store, monkeypatch, scope, space):
    _seed_odd_shapes(store)
    new = store.count_exported_nodes_scoped(scope, space=space)
    old = _current(store, monkeypatch, lambda: store.count_exported_nodes_scoped(scope, space=space))
    assert new == old
    # The page query keeps its predicate; total and page agree.
    page = store.export_nodes_scoped(scope, limit=1000, space=space)
    assert new == len(page)


def test_count_scoped_known_values(store):
    _seed_odd_shapes(store)
    assert store.count_exported_nodes_scoped(["alpha"]) == 5
    # "" is never a pack; "0", "1", "True" match only the string rows.
    assert store.count_exported_nodes_scoped(["", "0", "1", "True"]) == 3
    assert store.count_exported_nodes_scoped([""]) == 0
    assert store.count_exported_nodes_scoped([]) == 0


def _corrupt(store: LocalGraphStore, node_id: str) -> None:
    store._conn.execute("DROP INDEX IF EXISTS idx_nodes_pack")
    store._conn.execute(
        "UPDATE graph_nodes SET properties = 'not valid json {' WHERE node_id = :id",
        {"id": node_id},
    )
    store._conn.commit()


def test_malformed_row_falls_back_to_current_sql(store, monkeypatch, caplog):
    _seed_odd_shapes(store)
    _corrupt(store, "a1")
    new_packs = store.list_packs(0)
    old_packs = _current(store, monkeypatch, lambda: store.list_packs(0))
    key = lambda r: (r["pack_id"], r["node_count"])  # noqa: E731
    assert sorted(new_packs, key=key) == sorted(old_packs, key=key)
    assert {r["pack_id"]: r["node_count"] for r in new_packs}["alpha"] == 4
    for scope in _SCOPES:
        new = store.count_exported_nodes_scoped(scope)
        old = _current(store, monkeypatch, lambda s=scope: store.count_exported_nodes_scoped(s))
        assert new == old


def test_unsupported_json5_build_uses_current_sql(store, monkeypatch):
    import opencrab.stores._sql_dialect as dialect_mod

    monkeypatch.setattr(dialect_mod, "_JSON5_VALID_SUPPORTED", False)
    assert store._pack_index_reads_exact() is False


def test_missing_pack_index_uses_current_sql(store):
    store._conn.execute("DROP INDEX idx_nodes_pack")
    store._conn.commit()
    assert store._pack_index_reads_exact() is False


def _issued(store: LocalGraphStore, call) -> list[tuple[str, dict[str, Any]]]:
    """Run ``call`` and return every statement it sent with its params."""
    issued: list[tuple[str, dict[str, Any]]] = []
    orig_all, orig_one = store._fetch_all, store._fetch_one

    def fetch_all(sql, params):
        issued.append((sql, params))
        return orig_all(sql, params)

    def fetch_one(sql, params):
        issued.append((sql, params))
        return orig_one(sql, params)

    store._fetch_all = fetch_all  # type: ignore[method-assign]
    store._fetch_one = fetch_one  # type: ignore[method-assign]
    try:
        call()
    finally:
        del store._fetch_all
        del store._fetch_one
    # Drop the gate's own checks (index lookup, one-time TEXT check).
    return [
        (sql, params)
        for sql, params in issued
        if "sqlite_master" not in sql
        and "typeof(properties)" not in sql
        and "pragma_index_list" not in sql
    ]


def _table_reads(store: LocalGraphStore, sql: str, params: dict[str, Any]) -> list[tuple[int, int]]:
    """``(cursor, column)`` for every ``Column`` opcode that reads the
    graph_nodes table itself (not an index) in the statement's bytecode.
    The query-plan text cannot show this: SQLite prints ``USING INDEX`` for
    an index-only COUNT over an expression index too."""
    conn = store._conn
    root = conn.execute(
        "SELECT rootpage FROM sqlite_master WHERE type = 'table' AND name = 'graph_nodes'"
    ).fetchone()[0]
    code = conn.execute("EXPLAIN " + sql, params).fetchall()
    cursors = {r[2] for r in code if r[1] in ("OpenRead", "ReopenIdx") and r[3] == root}
    return [(r[2], r[3]) for r in code if r[1] == "Column" and r[2] in cursors]


_PROPERTIES_COLUMN = 3  # node_type, node_id, space_id, properties


def _analyze(store: LocalGraphStore) -> None:
    store._conn.execute("ANALYZE")
    store._conn.commit()


def _seed_single_pack(store: LocalGraphStore, n: int = 400) -> None:
    for i in range(n):
        _insert(store, f"s{i}", _props(pack_id="solo", body="y" * 300))


@pytest.mark.parametrize("fixture", ["odd", "odd_analyzed", "single", "single_analyzed"])
def test_list_packs_counts_read_no_table_rows(store, fixture):
    _seed_single_pack(store) if fixture.startswith("single") else _seed_odd_shapes(store)
    if fixture.endswith("analyzed"):
        _analyze(store)
    issued = _issued(store, lambda: store.list_packs(0))
    groups = [s for s in issued if "WITH RECURSIVE" in s[0]]
    assert len(groups) == 1
    reads = _table_reads(store, *groups[0])
    # Only the two MIN(...) subqueries (first key, next key) read a row:
    # SQLite computes the MIN value from the row, once per distinct key.
    # The COUNT subquery and every other row read would add a cursor.
    assert {col for _cur, col in reads} <= {_PROPERTIES_COLUMN}, reads
    assert len({cur for cur, _col in reads}) <= 2, reads
    for sql, params in issued:
        if sql is groups[0][0]:
            continue
        plan = " ".join(r[-1] for r in store._conn.execute("EXPLAIN QUERY PLAN " + sql, params))
        assert "SCAN graph_nodes" not in plan, (sql, plan)


def test_list_packs_reads_source_title_only_when_anchor_title_is_null(store):
    _seed_odd_shapes(store)
    issued = _issued(store, lambda: store.list_packs(0))
    fallback = sorted(
        p["p"] for s, p in issued if "source_package_title" in s and "MAX(" in s and "GROUP BY" not in s
    )
    # gamma: anchor title null. The others have no anchor in the group.
    # alpha, beta (title ""), json5pack and num_title have a non-null
    # anchor title and must not read their group rows.
    assert fallback == sorted(
        ["", "0", "1", "True", "[1,2]", '{"k":"v"}', "delta", "eps", "gamma", "unicode-팩"]
    )


@pytest.mark.parametrize("fixture", ["odd", "odd_analyzed", "single", "single_analyzed"])
def test_count_scoped_reads_no_table_rows(store, fixture):
    _seed_single_pack(store) if fixture.startswith("single") else _seed_odd_shapes(store)
    if fixture.endswith("analyzed"):
        _analyze(store)
    scope = ["solo"] if fixture.startswith("single") else ["alpha", "beta", ""]
    issued = _issued(store, lambda: store.count_exported_nodes_scoped(scope))
    assert len(issued) == 1
    assert _table_reads(store, *issued[0]) == []


def test_tie_order_matches_current_sql(store, monkeypatch):
    """Equal counts: the order must match the guarded SQL, because
    content_pack_list keys the rows by str(pack_id) and keeps the last one."""
    for i, pid in enumerate(["b", "a", "c", "1", "e", "d"]):
        _insert(store, f"t{i}", _props(pack_id=pid))
        _insert(store, f"u{i}", _props(pack_id=pid))
    _insert(store, "n1", _props(pack_id=1))
    _insert(store, "n2", _props(pack_id=True))
    _insert(store, "n3", '{"pack_id": 2.5}')
    _insert(store, "n4", '{"pack_id": 2.5}')
    _insert(store, "big1", _props(pack_id="z"))
    _insert(store, "big2", _props(pack_id="z"))
    _insert(store, "big3", _props(pack_id="z"))
    _insert(store, "one1", _props(pack_id="y"))
    for min_nodes in (0, 2, 3):
        new = store.list_packs(min_nodes)
        old = _current(store, monkeypatch, lambda m=min_nodes: store.list_packs(m))
        assert new == old


def test_content_pack_list_same_with_number_and_string_collision(monkeypatch, tmp_path):
    """Tool level: a number 1 group and a string "1" group with equal counts
    both map to pack_id "1"; the tool must keep the same one as before."""
    from unittest.mock import patch

    from opencrab.auth import Principal, principal_scope
    from opencrab.mcp.tools import content_pack_list

    graph = LocalGraphStore(str(tmp_path / "g.db"))
    try:
        _insert(graph, "dataset:1", _props(pack_id="1", title="String One", description="S"))
        _insert(graph, "s2", _props(pack_id="1"))
        _insert(graph, "n1", _props(pack_id=1, title="x"))
        _insert(graph, "n2", _props(pack_id=1, source_package_title="Number One"))
        _insert(graph, "dataset:other", _props(pack_id="other", title="Other", description="O"))
        registry = [
            {"pack_id": pid, "owner_id": "u1", "visibility": "private", "title": "",
             "description": "", "forked_from": None, "created_at": None, "updated_at": None,
             "ingested_at": None}
            for pid in ("1", "other")
        ]
        principal = Principal(user_id="u1", is_local=True, disabled=False)
        with (
            patch("opencrab.mcp.tools._get_context", return_value={"graph": graph, "sql": object()}),
            patch("opencrab.ontology.pack_registry.load_pack_registry", return_value=[]),
            patch("opencrab.pack.ownership.list_packs_for", return_value=registry),
            principal_scope(principal),
        ):
            for kwargs in ({}, {"query": "one"}, {"query": "other", "limit": 1}):
                new = content_pack_list(**kwargs)
                old = _current(graph, monkeypatch, lambda k=kwargs: content_pack_list(**k))
                assert new == old
                assert new["node_count_known"] is True
            # The number group comes last and wins the aggregate. The title is the
            # one of the pack's own anchor, as in the scores (#1119).
            aggregate = {r["pack_id"]: r for r in graph.list_packs(0)}
            assert aggregate["1"]["sample_title"] == "Number One"
            row = next(p for p in content_pack_list()["packs"] if p["pack_id"] == "1")
            assert row["title"] == "String One"
    finally:
        graph.close()


def test_blob_properties_row_disables_index_only_path(tmp_path, monkeypatch):
    """A JSONB BLOB value: json_extract reads it, the guarded SQL does not.
    The store must notice it and keep the guarded result."""
    graph = LocalGraphStore(str(tmp_path / "blob.db"))
    try:
        _insert(graph, "a1", _props(pack_id="alpha"))
        graph._conn.execute(
            "INSERT INTO graph_nodes(node_type, node_id, space_id, properties) "
            "VALUES ('Item', 'blob1', NULL, jsonb('{\"pack_id\": \"alpha\"}'))"
        )
        graph._conn.commit()
        assert graph._pack_index_reads_exact() is False
        old_count = _current(graph, monkeypatch, lambda: graph.count_exported_nodes_scoped(["alpha"]))
        assert graph.count_exported_nodes_scoped(["alpha"]) == old_count == 1
        old_packs = _current(graph, monkeypatch, lambda: graph.list_packs(0))
        assert graph.list_packs(0) == old_packs
        assert old_packs[0]["node_count"] == 1
    finally:
        graph.close()


def test_text_check_runs_once_per_store(store):
    _seed_odd_shapes(store)
    first = _issued(store, lambda: store.count_exported_nodes_scoped(["alpha"]))
    assert store._graph_properties_all_text is True
    issued: list[str] = []
    orig = store._fetch_one

    def spy(sql, params):
        issued.append(sql)
        return orig(sql, params)

    store._fetch_one = spy  # type: ignore[method-assign]
    try:
        store.count_exported_nodes_scoped(["alpha"])
        store.list_packs(0)
    finally:
        del store._fetch_one
    assert first
    assert not any("typeof(properties)" in s for s in issued)


def test_writes_after_read_are_visible(store):
    """No cache: a write between two calls changes the next answer."""
    store.upsert_node("Item", "w1", {"pack_id": "fresh"})
    assert store.count_exported_nodes_scoped(["fresh"]) == 1
    assert {r["pack_id"]: r["node_count"] for r in store.list_packs(0)}["fresh"] == 1
    store.upsert_node("Item", "w2", {"pack_id": "fresh"})
    assert store.count_exported_nodes_scoped(["fresh"]) == 2
    assert {r["pack_id"]: r["node_count"] for r in store.list_packs(0)}["fresh"] == 2


def _fail_index_only(store: LocalGraphStore, monkeypatch, message: str) -> list[str]:
    """Make every index-only statement raise ``message``; the gate and the
    guarded SQL run normally. Returns the statements that raised. A retry
    that reused an index-only statement would raise again."""
    raised: list[str] = []
    orig_all, orig_one = store._fetch_all, store._fetch_one

    def is_fast(sql: str) -> bool:
        return "INDEXED BY" in sql

    def fetch_all(sql, params):
        if is_fast(sql):
            raised.append(sql)
            raise sqlite3.OperationalError(message)
        return orig_all(sql, params)

    def fetch_one(sql, params):
        if is_fast(sql):
            raised.append(sql)
            raise sqlite3.OperationalError(message)
        return orig_one(sql, params)

    monkeypatch.setattr(store, "_fetch_all", fetch_all)
    monkeypatch.setattr(store, "_fetch_one", fetch_one)
    return raised


def test_malformed_error_on_index_only_path_retries_guarded_sql(store, monkeypatch, caplog):
    """Fault injection: the index stays, the gate is true, and the first
    index-only statement raises the malformed-JSON error."""
    _seed_odd_shapes(store)
    expected_packs = _current(store, monkeypatch, lambda: store.list_packs(0))
    expected_count = _current(store, monkeypatch, lambda: store.count_exported_nodes_scoped(["alpha", ""]))
    with monkeypatch.context() as m:
        raised = _fail_index_only(store, m, "malformed JSON")
        assert store.list_packs(0) == expected_packs
        assert len(raised) == 1 and "WITH RECURSIVE" in raised[0]
    assert "retrying once with the guarded SQL" in caplog.text
    with monkeypatch.context() as m:
        raised = _fail_index_only(store, m, "malformed JSON")
        assert store.count_exported_nodes_scoped(["alpha", ""]) == expected_count
        assert len(raised) == 1 and "COUNT(*)" in raised[0]


def test_other_sqlite_error_on_index_only_path_is_not_swallowed(store, monkeypatch):
    _seed_odd_shapes(store)
    with monkeypatch.context() as m:
        raised = _fail_index_only(store, m, "no such column: nope")
        with pytest.raises(sqlite3.OperationalError, match="no such column"):
            store.list_packs(0)
        assert len(raised) == 1
    with monkeypatch.context() as m:
        raised = _fail_index_only(store, m, "no such column: nope")
        with pytest.raises(sqlite3.OperationalError, match="no such column"):
            store.count_exported_nodes_scoped(["alpha"])
        assert len(raised) == 1
    # The read snapshot is closed after the error.
    assert not store._conn.in_transaction


def test_pack_index_with_another_expression_uses_current_sql(store):
    store._conn.execute("DROP INDEX idx_nodes_pack")
    store._conn.execute("CREATE INDEX idx_nodes_pack ON graph_nodes(json_extract(properties, '$.title'))")
    store._conn.commit()
    assert store._pack_index_reads_exact() is False


def test_legacy_schema_uses_current_sql(monkeypatch):
    """Legacy schema: (node_type, node_id) key, so two anchors can share one
    node_id. The index-only anchor lookup would pick one arbitrarily."""
    from tests.issue80_migration import FixtureHandle

    with FixtureHandle.create() as fixture:
        fixture.create_legacy()
        fixture.seed(nodes=(
            ("Dataset", "dataset:alpha", None, {"pack_id": "alpha", "title": "Real Title", "description": "D2"}),
            ("Alias", "dataset:alpha", None, {"pack_id": "alpha", "title": "Alias", "description": "D1"}),
            ("Item", "m1", None, {"pack_id": "alpha", "source_package_title": "Src"}),
        ))
        legacy = LocalGraphStore(str(fixture.db_path))
        try:
            assert legacy.schema_state == "legacy_migration_required"
            assert legacy._pack_index_reads_exact() is False
            new = legacy.list_packs(0)
            old = _current(legacy, monkeypatch, lambda: legacy.list_packs(0))
            assert new == old
            assert new[0]["node_count"] == 3
            assert legacy.count_exported_nodes_scoped(["alpha"]) == 3
        finally:
            legacy.close()


def test_pack_anchor_texts_equal_the_list_packs_anchor_values(store):
    """#91: the same anchor rule and JSON reads as ``list_packs``. There is no source title fallback."""
    _seed_odd_shapes(store)
    listed = {r["pack_id"]: r for r in store.list_packs(0)}
    texts = store.pack_anchor_texts([*listed, "absent"])
    assert texts["alpha"] == ("Alpha T", "Alpha D")
    assert texts["json5pack"] == ("J5 Anchor", "J5 D")
    assert texts["num_title"] == ("42", "7")
    assert "eps" not in texts  # its dataset: node belongs to another pack
    assert "delta" not in texts and "absent" not in texts
    assert "1" not in texts  # the anchor holds the number 1, which is not the pack "1"
    for pack_id, (title, description) in texts.items():
        if title:
            assert title == str(listed[pack_id]["sample_title"])
            assert description == str(listed[pack_id]["sample_description"])
    assert store.pack_anchor_texts([]) == {}


def test_pack_anchor_texts_cross_the_chunk_size(store):
    from opencrab.stores import _sql_graph_base as base

    ids = [f"p{i:04d}" for i in range(base._NEIGHBOR_CHUNK + 1)]
    for pack_id in ids:
        _insert(store, f"dataset:{pack_id}", _props(pack_id=pack_id, title=f"T {pack_id}"))
    assert store.pack_anchor_texts(ids) == {p: (f"T {p}", "") for p in ids}


def test_pack_anchor_texts_skip_a_malformed_row(store):
    store._conn.execute("DROP INDEX idx_nodes_pack")  # the index expression rejects such a row
    _insert(store, "dataset:good", _props(pack_id="good", title="Good"))
    _insert(store, "dataset:bad", "{not json")
    assert store.pack_anchor_texts(["good", "bad"]) == {"good": ("Good", "")}


def test_pack_anchor_texts_legacy_schema_picks_the_list_packs_value():
    from tests.issue80_migration import FixtureHandle

    for order in (1, -1):
        with FixtureHandle.create() as fixture:
            fixture.create_legacy()
            fixture.seed(nodes=(
                ("Dataset", "dataset:alpha", None, {"pack_id": "alpha", "title": "Real Title", "description": "D2"}),
                ("Alias", "dataset:alpha", None, {"pack_id": "alpha", "title": "Alias", "description": "D1"}),
            )[::order])
            legacy = LocalGraphStore(str(fixture.db_path))
            try:
                row = legacy.list_packs(0)[0]
                assert legacy.pack_anchor_texts(["alpha"]) == {
                    "alpha": (row["sample_title"], row["sample_description"])
                } == {"alpha": ("Real Title", "D2")}
            finally:
                legacy.close()


def test_list_packs_reads_one_snapshot(store, monkeypatch, tmp_path):
    """A write committed by another connection between the group query and
    the anchor lookup must not mix two states in one answer."""
    _insert(store, "m1", _props(pack_id="alpha"))
    _insert(store, "dataset:alpha", _props(pack_id="alpha", title="Old"))
    other = sqlite3.connect(str(tmp_path / "graph.db"))
    orig = store._fetch_all
    done: list[bool] = []

    def fetch_all(sql, params):
        rows = orig(sql, params)
        if "WITH RECURSIVE" in sql and not done:
            done.append(True)
            other.execute(
                "UPDATE graph_nodes SET properties = :p WHERE node_id = 'dataset:alpha'",
                {"p": _props(pack_id="alpha", title="New")},
            )
            other.execute(
                "INSERT INTO graph_nodes VALUES ('Item', 'm2', NULL, :p)", {"p": _props(pack_id="alpha")}
            )
            other.commit()
        return rows

    monkeypatch.setattr(store, "_fetch_all", fetch_all)
    try:
        rows = store.list_packs(0)
    finally:
        other.close()
    assert done
    assert [(r["node_count"], r["sample_title"]) for r in rows] == [(2, "Old")]
    assert not store._conn.in_transaction
    monkeypatch.undo()
    assert [(r["node_count"], r["sample_title"]) for r in store.list_packs(0)] == [(3, "New")]


def test_min_nodes_filter_runs_in_sql(store):
    _seed_odd_shapes(store)
    issued = _issued(store, lambda: store.list_packs(4))
    groups = [p for s, p in issued if "WITH RECURSIVE" in s]
    assert groups == [{"min_nodes": 4}]
    # Only alpha (5 rows) passes, so only its anchor is read.
    anchors = [p for s, p in issued if "node_id = :aid" in s]
    assert anchors == [{"aid": "dataset:alpha", "p": "alpha"}]
