"""#416: duplicate top-level JSON keys -- write rejection, read-only audit, repair SQL."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner

from opencrab.cli import main
from opencrab.stores import owner_key_audit as oka
from opencrab.stores._json import dump_props
from tests.test_cli import _parse_leading_json


class _OddKey(str):
    """A str subclass that never compares equal, so a dict holds it next to the plain key."""

    def __hash__(self) -> int:
        return id(self)

    def __eq__(self, other: object) -> bool:
        return self is other


# ---------------------------------------------------------------------------
# dump_props
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------

_SCHEMA = (
    "CREATE TABLE graph_nodes (node_type TEXT, node_id TEXT, space_id TEXT, properties TEXT,"
    " PRIMARY KEY (node_type, node_id))",
    "CREATE TABLE graph_edges (from_type TEXT, from_id TEXT, relation TEXT, to_type TEXT, to_id TEXT,"
    " properties TEXT, PRIMARY KEY (from_type, from_id, relation, to_type, to_id))",
    "CREATE TABLE doc_nodes (space TEXT, node_type TEXT, node_id TEXT, properties TEXT, updated_at TEXT,"
    " PRIMARY KEY (space, node_id))",
    "CREATE TABLE doc_sources (source_id TEXT PRIMARY KEY, text TEXT, metadata TEXT)",
)


def _db(path: Path, *, graph: bool = True, docs: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    for ddl in _SCHEMA:
        if (graph and ddl.split()[2].startswith("graph")) or (docs and ddl.split()[2].startswith("doc")):
            conn.execute(ddl)
    return conn


def _node(conn, rowid, node_type, node_id, text):
    conn.execute("INSERT INTO graph_nodes (rowid, node_type, node_id, space_id, properties) VALUES (?,?,?,?,?)",
                 (rowid, node_type, node_id, None, text))


def _seed_graph(conn):
    _node(conn, -5, "T", "neg", '{"pack_id":"pa","pack_id":"pb"}')            # negative rowid
    _node(conn, 0, "T", "zero", '{"pack_id":"pa"}')                           # clean
    _node(conn, 1, "A", "same", '{"source_id":"s1","source_id":"s2"}')       # legacy id clash, flagged
    _node(conn, 2, "B", "same", '{"source_id":"s1"}')                         # same node_id, clean
    _node(conn, 3, "T", "esc", '{"pack_id":"pa","pack\\u005fid":"pb"}')       # escaped key
    _node(conn, 4, "T", "json5", "{pack_id:'pa',pack_id:'pb'}")              # JSON5 text
    _node(conn, 5, "T", "nul", '{"pack_id":"pa","pack_id":"pb"}\x00broken')  # SQLite stops at NUL
    _node(conn, 6, "T", "nested", '{"m":{"pack_id":"pa","pack_id":"pb"}}')    # nested: not flagged
    _node(conn, 7, "T", "title", '{"title":"a","title":"b"}')                 # display key: not flagged
    _node(conn, 8, "T", "bad", '{"pack_id": ')                                # unreadable
    for i, key in enumerate(("source", "space", "created_by")):
        _node(conn, 10 + i, "T", key, json.dumps({key: "x"})[:-1] + f', "{key}": "y"}}')
    conn.execute("INSERT INTO graph_edges VALUES ('T','a','r','T','b','{\"pack_id\":\"pa\",\"pack_id\":\"pb\"}')")


def _seed_docs(conn):
    conn.execute("INSERT INTO doc_nodes VALUES ('concept','T','d1','{\"pack_id\":\"pa\",\"pack_id\":\"pb\"}','t')")
    conn.execute("INSERT INTO doc_sources VALUES ('src1','x','{\"pack_id\":\"pa\",\"source\":\"pa\",\"source\":\"pb\"}')")
    conn.execute("INSERT INTO doc_sources VALUES ('src2','x','{\"pack_id\":\"pa\",\"source\":\"pa\"}')")


def test_audit_flags_exactly_the_duplicate_audit_keys(tmp_path):
    conn = _db(tmp_path / "x.db")
    _seed_graph(conn)
    _seed_docs(conn)
    conn.commit()

    report = oka.audit([(conn, ("graph_nodes", "graph_edges", "doc_nodes", "doc_sources"))], batch=3)

    nodes = report["tables"]["graph_nodes"]
    flagged = {(row["key"]["node_type"], row["key"]["node_id"]): row for row in nodes["rows"]}
    assert set(flagged) == {("T", "neg"), ("A", "same"), ("T", "esc"), ("T", "json5"), ("T", "nul"),
                            ("T", "source"), ("T", "space"), ("T", "created_by")}
    assert flagged[("T", "neg")]["rowid"] == -5
    assert flagged[("A", "same")] == {"rowid": 1, "key": {"node_type": "A", "node_id": "same"},
                                      "counts": {"source_id": 2}}
    assert nodes["scanned"] == 13 and nodes["unreadable"] == 1 and nodes["status"] == "found"
    assert report["tables"]["graph_edges"]["duplicates"] == 1
    assert report["tables"]["doc_nodes"]["rows"][0]["key"] == {"space": "concept", "node_id": "d1"}
    assert [r["key"] for r in report["tables"]["doc_sources"]["rows"]] == [{"source_id": "src1"}]
    assert report["status"] == "found"


def test_audit_limit_truncates_rows_but_not_counts(tmp_path):
    conn = _db(tmp_path / "x.db")
    _seed_graph(conn)
    result = oka.scan_table(conn, "graph_nodes", "properties", ("node_type", "node_id"), limit=2)
    assert result["duplicates"] == 8 and len(result["rows"]) == 2 and result["truncated"] is True


def test_audit_status_precedence_keeps_found_counts_when_a_table_fails(tmp_path):
    conn = _db(tmp_path / "x.db", docs=False)
    _seed_graph(conn)
    report = oka.audit([(conn, ("graph_nodes", "doc_nodes")), (None, ("doc_sources",))])
    assert report["tables"]["graph_nodes"]["duplicates"] == 8
    assert (report["tables"]["doc_nodes"]["status"], report["tables"]["doc_nodes"]["reason"]) == (
        "failed", "table_missing")
    assert report["tables"]["doc_sources"] == {"status": "failed", "reason": "unavailable"}
    assert report["tables"]["graph_edges"]["status"] == "not_applicable"
    assert report["status"] == "failed"
    assert oka.audit([])["status"] == "not_applicable"


def test_audit_interrupt_marks_the_run_incomplete(tmp_path, monkeypatch):
    conn = _db(tmp_path / "x.db")
    _seed_graph(conn)

    def stop(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(oka, "_dup_counts", stop)
    report = oka.audit([(conn, ("graph_nodes", "graph_edges"))])
    assert report["tables"]["graph_nodes"]["status"] == "incomplete"
    assert report["tables"]["graph_edges"]["status"] == "incomplete"
    assert report["status"] == "incomplete"


def test_open_read_only_rejects_writes_and_keeps_bytes(tmp_path):
    path = tmp_path / "graph.db"
    conn = _db(path, docs=False)
    _seed_graph(conn)
    conn.commit()
    conn.close()
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    ro = oka.open_read_only(str(path))
    oka.audit([(ro, ("graph_nodes", "graph_edges"))])
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("DELETE FROM graph_nodes")
    ro.close()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert oka.open_read_only(str(tmp_path / "missing.db")) is None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@pytest.fixture()
def cli_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STORAGE_MODE", "local")
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    from opencrab.config import get_settings

    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def _five_files(data: Path, *, dirty: bool):
    graph = _db(data / "graph.db", docs=False)
    if dirty:
        _seed_graph(graph)
    graph.commit()
    graph.close()
    docs = _db(data / "doc_store.db", graph=False)
    _seed_docs(docs) if dirty else None
    docs.commit()
    docs.close()


@pytest.mark.parametrize(("dirty", "code", "status"), [(True, 3, "found"), (False, 0, "ok")])
def test_cli_exit_codes_for_found_and_clean(cli_env, dirty, code, status):
    _five_files(cli_env, dirty=dirty)
    result = CliRunner().invoke(main, ["packs", "owner-key-audit", "--limit", "1"])
    assert result.exit_code == code, result.output
    report = _parse_leading_json(result.output)
    assert report["status"] == status
    if dirty:
        assert len(report["tables"]["graph_nodes"]["rows"]) == 1


def test_cli_exits_1_when_a_file_is_missing_even_with_findings(cli_env):
    _five_files(cli_env, dirty=True)
    (cli_env / "doc_store.db").unlink()
    result = CliRunner().invoke(main, ["packs", "owner-key-audit"])
    assert result.exit_code == 1, result.output
    report = _parse_leading_json(result.output)
    assert report["tables"]["graph_nodes"]["duplicates"] == 8
    assert report["tables"]["doc_sources"]["reason"] == "unavailable"


def test_cli_single_mode_reads_all_tables_through_the_factory_store(cli_env, monkeypatch):
    conn = _db(cli_env / "single.db")
    _seed_graph(conn)
    _seed_docs(conn)
    conn.commit()
    closed = []

    class _Store:
        available = True
        _conn = conn

        def close(self):
            closed.append(True)

    from opencrab.stores import factory

    monkeypatch.setenv("SINGLE_SQLITE_FILE", str(cli_env / "single.db"))
    from opencrab.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setattr(factory, "make_graph_store", lambda _cfg: _Store())
    result = CliRunner().invoke(main, ["packs", "owner-key-audit"])
    assert result.exit_code == 3, result.output
    report = _parse_leading_json(result.output)
    assert {name: t["duplicates"] for name, t in report["tables"].items()} == {
        "graph_nodes": 8, "graph_edges": 1, "doc_nodes": 1, "doc_sources": 1}
    assert closed == [True]


# ---------------------------------------------------------------------------
# repair SQL from docs/issue-416-owner-key-duplicates.md
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("text", "others"), [
    ('{"pack_id":"pa","x":"\\uc624","pack_id":"pb","y":[1,2]}', {"x": "오", "y": [1, 2]}),
    ('{"pack_id":"pa","pack\\u005fid":"pb","x":1}', {"x": 1}),
    ('{"pack_id":"pb","pack_id":"pa","pack_id":"pc","x":1}', {"x": 1}),
    # The guard skips these rows: json_set would change "\v" or drop the tail after NUL.
    ("{pack_id:'pa',pack_id:'pb',x:1}", None),
    ('{"pack_id":"pa","pack_id":"pb","x":"\\v"}', None),
    ('{"pack_id":"pa","pack_id":"pb"}' + chr(0) + "KEEP", None),
])
def test_repair_sql_keeps_the_chosen_value_and_other_keys(tmp_path, text, others):
    conn = _db(tmp_path / "x.db", docs=False)
    _node(conn, 1, "T", "fix", text)
    _node(conn, 2, "T", "other", '{"pack_id":"pa","pack_id":"pb"}')
    other_before = conn.execute("SELECT properties FROM graph_nodes WHERE rowid = 2").fetchone()[0]
    count = conn.execute("SELECT count(*) FROM json_each((SELECT properties FROM graph_nodes WHERE rowid = 1))"
                         " WHERE key = 'pack_id'").fetchone()[0]
    removed = "properties"
    for _ in range(count):
        removed = f"json_remove({removed}, '$.pack_id')"
    updated = conn.execute(f"UPDATE graph_nodes SET properties = json_set({removed}, '$.pack_id', ?)"
                           " WHERE rowid = ? AND node_type = ? AND node_id = ?"
                           " AND json_valid(properties) = 1 AND instr(CAST(properties AS BLOB), x'00') = 0",
                           ("pa", 1, "T", "fix")).rowcount
    raw = conn.execute("SELECT properties FROM graph_nodes WHERE rowid = 1").fetchone()[0]
    assert conn.execute("SELECT properties FROM graph_nodes WHERE rowid = 2").fetchone()[0] == other_before
    result = oka.scan_table(conn, "graph_nodes", "properties", ("node_type", "node_id"))
    if others is None:
        assert (updated, raw) == (0, text)
        assert [row["key"]["node_id"] for row in result["rows"]] == ["fix", "other"]
    else:
        assert updated == 1
        assert json.loads(raw) == {**others, "pack_id": "pa"}
        assert [row["key"]["node_id"] for row in result["rows"]] == ["other"]
    assert conn.execute("SELECT count(*) FROM graph_nodes").fetchone()[0] == 2
