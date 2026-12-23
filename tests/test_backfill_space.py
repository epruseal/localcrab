"""scripts/backfill_space.py (#110 part A).

Every store is built under a pytest tmp_path with real SqliteVecStore,
LocalSQLDocStore and a SQLite graph.db. The live data directory is never opened.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

import backfill_space as bf  # noqa: E402

from tests._document_indexes import drop_document_indexes  # noqa: E402
from tests._vec_helpers import MockEF  # noqa: E402

COLL = "vectors_kure"
PACK = "pk"
_EMB = struct.pack("32f", *([0.1] * 32))


@pytest.mark.parametrize("alias", ["direct", "symlink", "hardlink"])
def test_write_open_rejects_unified_db_without_setting(tmp_path, monkeypatch, alias):
    monkeypatch.delenv("SINGLE_SQLITE_FILE", raising=False)
    db = tmp_path / "external.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE pack_delete_operations (id TEXT)")
    target = db
    if alias == "symlink":
        target = tmp_path / "alias.db"
        target.symlink_to(db)
    elif alias == "hardlink":
        target = tmp_path / "alias.db"
        os.link(db, target)
    with pytest.raises((RuntimeError, ValueError)):
        bf._open(target, "rw", False)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM pack_delete_operations").fetchone()[0] == 0


def test_write_open_holds_lifetime_lock_until_close(tmp_path):
    from opencrab.locking import acquire_file_lock, release_file_lock

    db = tmp_path / "external.db"
    sqlite3.connect(db).close()
    conn = bf._open(db, "rw", False)
    try:
        with pytest.raises(RuntimeError, match="upgrade"):
            acquire_file_lock("external.db.lifetime.lock", str(tmp_path), timeout=0)
    finally:
        conn.close()
    lock = acquire_file_lock("external.db.lifetime.lock", str(tmp_path), timeout=0)
    release_file_lock(lock)


def test_write_connection_close_failure_preserves_lifetime_after_stack(tmp_path, monkeypatch):
    from contextlib import ExitStack

    from opencrab.stores._single_file import SharedSqliteFile

    db = tmp_path / "external.db"
    sqlite3.connect(db).close()
    shared = SharedSqliteFile(str(db), checked=True)
    stack = ExitStack()
    stack.callback(shared.close)
    conn = bf._open(db, "rw", False, shared=shared)
    real_close = bf._CheckedWriteConnection.close
    failure = True

    def close(connection):
        if failure:
            raise OSError("close failure")
        return real_close(connection)

    monkeypatch.setattr(bf._CheckedWriteConnection, "close", close)
    with pytest.raises(OSError, match="close failure"):
        conn.close()
    with pytest.raises(RuntimeError, match="close"):
        stack.close()
    assert shared.all_conns == [conn]
    script = tmp_path / "exclusive.py"
    script.write_text(
        "import sys\nfrom opencrab.locking import acquire_file_lock\n"
        "acquire_file_lock('external.db.lifetime.lock', sys.argv[1], timeout=0)\n"
    )
    result = subprocess.run([sys.executable, str(script), str(tmp_path)], capture_output=True, text=True, timeout=10)
    assert result.returncode != 0 and "TimeoutError" in result.stderr
    failure = False
    shared.close()
    result = subprocess.run([sys.executable, str(script), str(tmp_path)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0


def test_run_apply_close_failure_retains_owner_after_gc(world, tmp_path, monkeypatch, capsys):
    import gc

    from opencrab.stores._single_file import failed_shared_file

    _failure_world(world)
    dest = tmp_path / "bk"
    dest.mkdir()
    real_close = bf._CheckedWriteConnection.close
    failures = True

    def close(connection):
        if failures:
            raise OSError("close failure")
        return real_close(connection)

    monkeypatch.setattr(bf._CheckedWriteConnection, "close", close)
    with pytest.raises(RuntimeError, match="close"):
        bf.main(["--apply", "--backup-to", str(dest)])
    capsys.readouterr()
    gc.collect()
    path = world.root / "doc_store.db"
    owner = failed_shared_file(str(path))
    assert owner is not None and owner.all_conns and owner._lifetime_lock is not None
    with pytest.raises(RuntimeError, match="closed"):
        owner.acquire(object(), None)
    from opencrab.stores._single_file import SharedSqliteFile

    with pytest.raises(RuntimeError, match="requires close retry"):
        SharedSqliteFile(str(path), checked=True)
    script = tmp_path / "exclusive_run.py"
    script.write_text(
        "import sys\nfrom opencrab.locking import acquire_file_lock\n"
        "acquire_file_lock('doc_store.db.lifetime.lock', sys.argv[1], timeout=0)\n"
    )
    result = subprocess.run([sys.executable, str(script), str(world.root)], capture_output=True, text=True, timeout=10)
    assert result.returncode != 0 and "TimeoutError" in result.stderr
    failures = False
    for file in (world.root / "doc_store.db", world.vpath):
        pending = failed_shared_file(str(file))
        if pending is not None:
            pending.close()
            assert failed_shared_file(str(file)) is None
    result = subprocess.run([sys.executable, str(script), str(world.root)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0


def test_write_connection_body_and_close_failure_keeps_context(tmp_path, monkeypatch):
    from contextlib import ExitStack

    from opencrab.stores._single_file import SharedSqliteFile

    db = tmp_path / "external.db"
    sqlite3.connect(db).close()
    shared = SharedSqliteFile(str(db), checked=True)
    conn = bf._open(db, "rw", False, shared=shared)
    real_close = bf._CheckedWriteConnection.close
    failure = True

    def close(connection):
        if failure:
            raise OSError("close failure")
        return real_close(connection)

    monkeypatch.setattr(bf._CheckedWriteConnection, "close", close)
    with pytest.raises(RuntimeError, match="close") as caught:
        with ExitStack() as stack:
            stack.callback(shared.close)
            raise ValueError("body failure")
    assert isinstance(caught.value.__context__, ValueError)
    assert shared.all_conns == [conn] and shared._lifetime_lock is not None
    failure = False
    shared.close()


def test_write_open_connect_failure_releases_lifetime(tmp_path, monkeypatch):
    from opencrab.locking import acquire_file_lock, release_file_lock

    db = tmp_path / "external.db"
    sqlite3.connect(db).close()
    monkeypatch.setattr(bf.sqlite3, "connect", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("open failure")))
    with pytest.raises(OSError, match="open failure"):
        bf._open(db, "rw", False)
    lock = acquire_file_lock("external.db.lifetime.lock", str(tmp_path), timeout=0)
    release_file_lock(lock)


def test_write_batches_closes_first_connection_if_second_open_fails(tmp_path, monkeypatch):
    first = sqlite3.connect(tmp_path / "doc_store.db")
    paths = bf.Paths(tmp_path, "missing.db", "vectors")
    monkeypatch.setattr(bf, "_open", lambda *_args, **_kwargs: first if _args[0] == paths.doc else (_ for _ in ()).throw(OSError("second open")))
    state = sqlite3.connect(":memory:")
    try:
        with pytest.raises(OSError, match="second open"):
            bf._write_state_batches(paths, state, 1, None, False, None)
    finally:
        state.close()
    with pytest.raises(sqlite3.ProgrammingError):
        first.execute("SELECT 1")


def test_write_open_rejects_unchecked_lifetime_owner(tmp_path):
    from opencrab.stores._single_file import SharedSqliteFile

    db = tmp_path / "external.db"
    sqlite3.connect(db).close()
    shared = SharedSqliteFile(str(db))
    try:
        with pytest.raises(ValueError, match="lifetime owner"):
            bf._open(db, "rw", False, shared=shared)
    finally:
        shared.close()


def test_write_open_detects_replacement_before_marker(tmp_path, monkeypatch):
    db = tmp_path / "original.db"
    replacement = tmp_path / "replacement.db"
    sqlite3.connect(db).close()
    with sqlite3.connect(replacement) as conn:
        conn.execute("CREATE TABLE pack_delete_operations (id TEXT)")
    original_connect = bf.sqlite3.connect

    def replace_then_connect(*args, **kwargs):
        os.replace(replacement, db)
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(bf.sqlite3, "connect", replace_then_connect)
    with pytest.raises(ValueError, match="identity changed|one link"):
        bf._open(db, "rw", False)


class World:
    """A local data directory with graph.db, doc_store.db and vectors.db."""

    def __init__(
        self, root: Path, legacy_graph: bool = False, vector_path: Path | None = None
    ) -> None:
        self.root = root
        self.vpath = vector_path or root / "vectors.db"
        self.vpath.parent.mkdir(parents=True, exist_ok=True)
        from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
        from opencrab.stores.sqlite_vec_store import SqliteVecStore

        self.docs = LocalSQLDocStore(str(root / "doc_store.db"))
        self.vec = SqliteVecStore(
            db_path=str(self.vpath), embedding_function=MockEF(32), dim=32, collection_name=COLL
        )
        g = sqlite3.connect(root / "graph.db")
        pk = "PRIMARY KEY (node_type, node_id)" if legacy_graph else "PRIMARY KEY (node_id)"
        g.execute(
            "CREATE TABLE graph_nodes (node_type TEXT NOT NULL, node_id TEXT NOT NULL, "
            f"space_id TEXT, properties TEXT NOT NULL DEFAULT '{{}}', {pk})"
        )
        g.commit()
        g.close()

    def graph(self, nid, space_id, props, node_type="Entity"):
        g = sqlite3.connect(self.root / "graph.db")
        text = props if isinstance(props, str) else json.dumps(props)
        g.execute("INSERT INTO graph_nodes VALUES (?,?,?,?)", (node_type, nid, space_id, text))
        g.commit()
        g.close()

    def doc(self, sid, meta, text="본문"):
        """Insert one doc row; a str meta is stored as the exact JSON text."""
        self.docs.upsert_source(sid, text, meta if isinstance(meta, dict) else {})
        if isinstance(meta, str):
            d = sqlite3.connect(self.root / "doc_store.db")
            d.execute("UPDATE doc_sources SET metadata=? WHERE source_id=?", (meta, sid))
            d.commit()
            d.close()

    def vector(self, vid, meta, partition="__same__", document="doc text"):
        """Insert one vector row; metadata is written as the exact JSON given."""
        if partition == "__same__":
            partition = meta.get("pack_id", PACK) if isinstance(meta, dict) else PACK
        conn = bf._open(self.vpath, "rw", True)
        text = (
            meta if isinstance(meta, str) or meta is None else json.dumps(meta, ensure_ascii=False)
        )
        conn.execute(
            f"INSERT INTO {COLL}(node_id, pack_id, embedding, document, metadata) VALUES (?,?,?,?,?)",
            (vid, partition, _EMB, document, text),
        )
        conn.close()

    def dump(self):
        out = {}
        d = sqlite3.connect(self.root / "doc_store.db")
        out["doc"] = dict(d.execute("SELECT source_id, metadata FROM doc_sources"))
        d.close()
        v = bf._open(self.vpath, "ro", True)
        out["vec"] = {
            r[0]: (r[1], r[2], r[3], r[4])
            for r in v.execute(
                f"SELECT node_id, pack_id, metadata, document, embedding FROM {COLL}"
            )
        }
        v.close()
        g = sqlite3.connect(self.root / "graph.db")
        out["graph"] = g.execute(
            "SELECT node_type, node_id, space_id, properties FROM graph_nodes"
        ).fetchall()
        g.close()
        return out

    def stat(self):
        """Size and mtime of the three main files (the dry run must not change them)."""
        return {
            n: (p.stat().st_size, p.stat().st_mtime_ns)
            for n in ("graph.db", "doc_store.db", "vectors.db")
            for p in [self.root / n]
        }

    def space(self, store, rid):
        rows = self.dump()["doc" if store == "doc" else "vec"]
        raw = rows[rid] if store == "doc" else rows[rid][1]
        return json.loads(raw).get("space") if raw else None


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("LOCAL_DATA_DIR", str(root))
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    monkeypatch.delenv("VECTOR_BACKEND", raising=False)
    from opencrab.config import get_settings

    get_settings.cache_clear()
    yield root
    get_settings.cache_clear()


@pytest.fixture
def world(env):
    return World(env)


def _run(capsys, *argv, **kw):
    if "--apply" not in argv and "--dry-run-scratch" not in argv:
        scratch = kw.pop("dry_run_scratch", None)
        if scratch is None:
            scratch = Path(os.environ["LOCAL_DATA_DIR"]).parent
        argv = (*argv, "--dry-run-scratch", str(scratch))
    code = bf.main(list(argv), **kw)
    out = capsys.readouterr().out
    return code, (json.loads(out) if out.strip().startswith("{") else out)


def _apply(capsys, world, tmp_path, *extra, **kw):
    dest = tmp_path / "bk"
    dest.mkdir(parents=True, exist_ok=True)
    return _run(capsys, "--apply", "--backup-to", str(dest), *extra, **kw)


def _mixed(world):
    """One record of most classes."""
    world.graph("n1", "concept", {"pack_id": PACK})
    world.graph("n2", "resource", {"pack_id": PACK, "space": "resource"})
    world.graph("n-other", "concept", {"pack_id": "other"})
    world.graph("n-nopack", "concept", {})
    world.doc("n1", {"pack_id": PACK})
    world.doc("d-unmapped", {"pack_id": PACK})
    world.doc("d-valid", {"pack_id": PACK, "space": "claim"})
    world.vector("n1", {"pack_id": PACK})
    world.vector("n2", {"pack_id": PACK, "space": ""})
    world.vector("v-orphan", {"pack_id": PACK})
    world.vector("v-src", {"pack_id": PACK, "source_id": "x"})
    world.vector("d-unmapped", {"pack_id": PACK})
    world.vector("n-other", {"pack_id": PACK})


# ---------------------------------------------------------------------------
# pure functions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, kind",
    [
        (None, "null"),
        ("", "empty"),
        (5, "non_string"),
        (True, "non_string"),
        ([], "non_string"),
        ({"a": 1}, "non_string"),
        ("[]", "container"),
        (" {}", "container"),
        ('["x"]', "container"),
        ("concept", "valid"),
    ],
)
def test_value_kind(value, kind):
    space, k = bf.value_kind(value)
    assert k == kind
    assert (space is not None) == (kind == "valid")


def _g(space="concept", pack=PACK, ambiguous=False, props_bad=False):
    return {"space": space, "pack": pack, "ambiguous": ambiguous, "props_bad": props_bad}


@pytest.mark.parametrize(
    "store, meta, part, graph, docs, allow, expect",
    [
        ("doc", None, None, {}, {}, False, ("hold_bad_meta", None)),
        ("doc", {"space": "claim"}, None, {"i": _g("concept")}, {}, False, ("skip_valid", "claim")),
        ("doc", {"pack_id": PACK}, None, {"i": _g()}, {}, False, ("apply_graph", "concept")),
        (
            "doc",
            {"pack_id": PACK},
            None,
            {"i": _g(pack="o")},
            {},
            False,
            ("hold_pack_disagrees", None),
        ),
        ("doc", {}, None, {"i": _g()}, {}, False, ("hold_pack_missing", None)),
        ("doc", {}, None, {"i": _g()}, {}, True, ("apply_graph", "concept")),
        (
            "doc",
            {"pack_id": PACK},
            None,
            {"i": _g(pack=None)},
            {},
            False,
            ("hold_pack_missing", None),
        ),
        (
            "doc",
            {"pack_id": PACK},
            None,
            {"i": _g(ambiguous=True)},
            {},
            True,
            ("hold_graph_ambiguous", None),
        ),
        (
            "doc",
            {"pack_id": PACK},
            None,
            {"i": _g(props_bad=True)},
            {},
            True,
            ("hold_graph_props_bad", None),
        ),
        (
            "doc",
            {"pack_id": PACK},
            None,
            {"i": _g(space=None)},
            {},
            True,
            ("hold_graph_space_missing", None),
        ),
        ("doc", {"pack_id": PACK}, None, {}, {}, False, ("apply_source_default", "evidence")),
        ("vector", {"pack_id": "p"}, "q", {}, {}, False, ("hold_pack_partition_mismatch", None)),
        ("vector", {}, None, {}, {}, False, ("hold_orphan", None)),
        ("vector", {"source_id": "s"}, None, {}, {}, False, ("apply_source_default", "evidence")),
        (
            "vector",
            {"pack_id": PACK},
            PACK,
            {},
            {"i": (PACK, "concept")},
            False,
            ("apply_source_default", "concept"),
        ),
        (
            "vector",
            {"pack_id": PACK},
            PACK,
            {},
            {"i": ("x", "concept")},
            False,
            ("hold_doc_pair_pack_differs", None),
        ),
        (
            "vector",
            {"pack_id": PACK},
            PACK,
            {},
            {"i": (PACK, None)},
            False,
            ("hold_doc_pair_held", None),
        ),
        (
            "vector",
            {"pack_id": PACK},
            PACK,
            {"i": _g("resource")},
            {"i": (PACK, "concept")},
            False,
            ("apply_graph", "resource"),
        ),
    ],
)
def test_decide(store, meta, part, graph, docs, allow, expect):
    assert bf.decide(store, "i", meta, part, graph, docs, allow) == expect


# ---------------------------------------------------------------------------
# dry run and CLI contract
# ---------------------------------------------------------------------------


def test_dry_run_changes_no_content_and_reports(world, capsys, monkeypatch):
    _mixed(world)
    before, stat_before = world.dump(), world.stat()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("dry-run must not use legacy full-memory scan")

    monkeypatch.setattr(bf, "scan", forbidden)
    monkeypatch.setattr(bf, "report_of", forbidden)
    code, rep = _run(capsys)
    assert code == 0 and rep["mode"] == "dry-run"
    assert world.dump() == before  # includes the graph rows
    assert world.stat() == stat_before
    assert rep["doc"]["classes"]["apply_graph"] == 1
    assert rep["vector"]["classes"]["hold_pack_disagrees"] == 1
    assert rep["vector"]["classes"]["hold_orphan"] == 1
    assert rep["vector"]["planned_space_distribution"]


def test_dry_run_default_scratch_stays_under_pytest_tmp_path(world, capsys, tmp_path, monkeypatch):
    created = []
    cwd_children = set(Path.cwd().glob("backfill-space-*"))
    mkdir = Path.mkdir

    def track(self, *args, **kwargs):
        result = mkdir(self, *args, **kwargs)
        if self.name.startswith("backfill-space-"):
            created.append(self)
        return result

    monkeypatch.setattr(Path, "mkdir", track)
    code, _ = _run(capsys)
    assert code == 0
    assert len(created) == 1 and created[0].parent == tmp_path
    assert set(Path.cwd().glob("backfill-space-*")) == cwd_children


@pytest.mark.parametrize(
    "doc_meta, expected",
    [
        ({"pack_id": []}, "hold_doc_pair_pack_differs"),
        ({"pack_id": [], "space": "concept"}, "hold_doc_pair_pack_differs"),
        ("[]", "hold_doc_pair_pack_differs"),
        ({"pack_id": "", "space": "concept"}, "apply_source_default"),
    ],
)
def test_dry_run_restores_invalid_doc_pack_for_vector_pair(world, capsys, doc_meta, expected):
    world.doc("pair", doc_meta)
    world.vector("pair", {"pack_id": ""}, partition="")
    legacy = bf.scan(bf.Paths(world.root, "vectors.db", COLL), False)
    code, report = _run(capsys)
    assert code == 0
    assert legacy["classes"]["vector"] == {expected: 1}
    assert report["vector"]["classes"] == {expected: 1}


def test_dry_run_mapped_empty_pack_keeps_graph_hold(world, capsys):
    world.graph("mapped", None, {"pack_id": PACK})
    world.doc("mapped", {"pack_id": ""})
    world.vector("mapped", {"pack_id": ""}, partition="")
    legacy = bf.scan(bf.Paths(world.root, "vectors.db", COLL), False)
    code, report = _run(capsys)
    assert code == 0
    assert legacy["classes"]["vector"] == {"hold_graph_space_missing": 1}
    assert report["vector"]["classes"] == {"hold_graph_space_missing": 1}
    assert bf.decide("vector", "held", {"pack_id": ""}, "", {}, {"held": ("", None)}) == (
        "hold_doc_pair_held",
        None,
    )


def test_docstring_states_required_dry_run_scratch():
    assert "backfill_space.py --dry-run-scratch DIR" in bf.__doc__
    assert "Success removes that child and keeps the root." in bf.__doc__
    assert "A failure keeps the child" in bf.__doc__


class _FailingOutput(io.StringIO):
    def __init__(self, fail_at):
        super().__init__()
        self.fail_at = fail_at
        self.calls = []

    def write(self, value):
        self.calls.append("write")
        if self.fail_at == "write":
            raise OSError("injected body failure")
        return super().write(value)

    def flush(self):
        self.calls.append("flush")
        if self.fail_at == "flush":
            raise BrokenPipeError("injected flush failure")
        return super().flush()


def test_run_dry_run_keeps_child_when_flush_fails(world, tmp_path, monkeypatch, capsys):
    output = _FailingOutput("flush")
    monkeypatch.setattr(bf.sys, "stdout", output)
    args = SimpleNamespace(dry_run_scratch=tmp_path, list_ids=False, allow_pack_missing=False)
    code = bf._run_dry_run(bf.Paths(world.root, "vectors.db", COLL), args)
    err = capsys.readouterr().err
    children = list(tmp_path.glob("backfill-space-*"))
    assert code == 1
    assert output.calls[-1] == "flush"
    assert len(children) == 1 and children[0].is_dir()
    assert str(children[0]) in err
    assert tmp_path.is_dir()


def test_dry_run_does_not_wait_for_write_lock(world, env, capsys):
    _mixed(world)
    holder = _hold_lock(env)
    try:
        code, _ = _run(capsys)
    finally:
        holder.kill()
        holder.wait()
    assert code == 0


def test_apply_requires_backup(world, capsys):
    _mixed(world)
    before = world.dump()
    assert bf.main(["--apply"]) == 2
    assert bf.main(["--backup-to", "x"]) == 2
    capsys.readouterr()
    assert world.dump() == before


def test_single_sqlite_mode_is_refused_before_store_access(world, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("SINGLE_SQLITE_FILE", str(tmp_path / "single.db"))
    before = world.dump()
    assert bf.main(["--dry-run-scratch", str(tmp_path)]) == 2
    assert "single SQLite mode" in capsys.readouterr().err
    assert world.dump() == before


def test_unsupported_mode_exits_2(world, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("STORAGE_MODE", "pg")
    assert bf.main(["--dry-run-scratch", str(tmp_path)]) == 2
    assert capsys.readouterr().err == (
        "only STORAGE_MODE=sqlite with the sqlite-vec vector backend is supported\n"
    )


def _hold_lock(data_dir: Path):
    code = textwrap.dedent(f"""
        import sys, time
        from opencrab.locking import write_lock
        with write_lock({str(data_dir)!r}):
            print("held", flush=True)
            time.sleep(120)
    """)
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "held"
    return p


def test_apply_exits_3_when_lock_busy_and_writes_nothing(world, env, tmp_path, capsys):
    _mixed(world)
    before = world.dump()
    holder = _hold_lock(env)
    try:
        code, out = _apply(capsys, world, tmp_path, "--lock-timeout", "0.5")
    finally:
        holder.kill()
        holder.wait()
    assert code == 3
    assert world.dump() == before
    assert not list((tmp_path / "bk").iterdir())


# ---------------------------------------------------------------------------
# apply end to end
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("list_ids", [False, True])
@pytest.mark.parametrize("legacy_graph", [False, True])
def test_apply_before_report_matches_legacy_scan(env, tmp_path, capsys, list_ids, legacy_graph):
    world = World(env, legacy_graph=legacy_graph)
    _mixed(world)
    paths = bf.Paths(world.root, "vectors.db", COLL)
    legacy = bf.report_of(bf.scan(paths, False), list_ids)
    extra = ("--list-ids",) if list_ids else ()
    code, report = _apply(capsys, world, tmp_path, *extra)
    assert code == 0
    assert report["before"] == legacy


def test_apply_report_cursor_consumes_only_the_cap(monkeypatch):
    state = sqlite3.connect(":memory:")
    state.execute(
        "CREATE TABLE plan(row_id INTEGER PRIMARY KEY, store TEXT, raw_type TEXT, raw_value BLOB)"
    )
    state.execute("CREATE TABLE outcome(plan_row_id INTEGER PRIMARY KEY, kind TEXT, space TEXT)")
    state.executemany(
        "INSERT INTO plan(store, raw_type, raw_value) VALUES ('doc', 'text', ?)",
        ((f"n{index:08d}".encode(),) for index in range(bf.LIST_CAP + 1)),
    )
    state.executemany(
        "INSERT INTO outcome VALUES (?, 'skipped_changed', NULL)",
        ((index + 1,) for index in range(bf.LIST_CAP + 1)),
    )
    seen = []

    class CountingCursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def __iter__(self):
            for row in self.cursor:
                seen.append(row)
                yield row

    monkeypatch.setattr(bf, "_cursor_observer", CountingCursor)
    ids = list(bf._limited_state_ids(state, "doc", "skipped_changed", bf.LIST_CAP))
    assert len(ids) == bf.LIST_CAP
    assert len(seen) == bf.LIST_CAP
    state.close()


def test_apply_before_report_caps_held_ids_in_cursor(world, tmp_path, capsys):
    for index in range(bf.LIST_CAP + 1):
        world.vector(f"orphan-{index:04d}", {"pack_id": PACK})
    paths = bf.Paths(world.root, "vectors.db", COLL)
    legacy = bf.report_of(bf.scan(paths, False), True)
    code, report = _apply(capsys, world, tmp_path, "--list-ids")
    assert code == 0
    assert report["before"] == legacy
    assert len(report["before"]["vector"]["held_ids"]["hold_orphan"]) == bf.LIST_CAP


def test_apply_integer_id_preserves_type_and_updates_like_legacy(env, tmp_path, capsys):
    world = World(env)
    root = world.root
    graph = sqlite3.connect(root / "graph.db")
    graph.execute("INSERT INTO graph_nodes VALUES ('Entity', 1, 'concept', '{\"pack_id\":\"pk\"}')")
    graph.commit()
    graph.close()
    docs = sqlite3.connect(root / "doc_store.db")
    docs.execute("INSERT INTO doc_sources VALUES (1, 'text', '{\"pack_id\":\"pk\"}', 'stamp')")
    docs.execute("INSERT INTO doc_sources_fts VALUES (1, 'text')")
    docs.commit()
    docs.close()
    # No vector row is needed: the doc candidate exercises physical typed plan re-read.
    code, report = _apply(capsys, world, tmp_path)
    assert code == 0 and report["reconcile"]["ok"]
    docs = sqlite3.connect(root / "doc_store.db")
    row = docs.execute(
        "SELECT typeof(source_id), metadata FROM doc_sources WHERE source_id=1"
    ).fetchone()
    docs.close()
    # The production doc schema has TEXT affinity, so SQLite preserves its current text storage.
    assert row[0] == "text" and json.loads(row[1])["space"] == "concept"


def test_apply_end_to_end(world, tmp_path, capsys):
    _mixed(world)
    before = world.dump()
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0, rep
    assert rep["reconcile"]["ok"], rep["reconcile"]
    assert world.space("doc", "n1") == "concept"  # mapped to graph
    assert world.space("doc", "d-unmapped") == "evidence"  # source default
    assert world.space("doc", "d-valid") == "claim"  # valid kept
    assert world.space("vec", "n1") == "concept"
    assert world.space("vec", "n2") == "resource"  # empty replaced
    assert world.space("vec", "v-src") == "evidence"
    assert world.space("vec", "d-unmapped") == "evidence"  # follows its doc row
    after = world.dump()
    # held records are byte-identical, text and embeddings untouched everywhere
    for held in ("v-orphan", "n-other"):
        assert after["vec"][held] == before["vec"][held]
    for rid, (part, _meta, document, emb) in before["vec"].items():
        assert emb == _EMB  # the dump really carries the embedding
        assert (after["vec"][rid][0], after["vec"][rid][2], after["vec"][rid][3]) == (
            part,
            document,
            emb,
        )
    # a second dry run has only held records left
    code, rep2 = _run(capsys)
    assert code == 0
    for store in ("doc", "vector"):
        assert not [c for c in rep2[store]["classes"] if c.startswith("apply")]


def test_queries_with_spaces_find_backfilled_records(world, tmp_path, capsys):
    world.graph("n1", "concept", {"pack_id": PACK})
    world.doc("n1", {"pack_id": PACK}, text="사과 본문")
    world.vector("n1", {"pack_id": PACK})
    assert world.docs.keyword_search("사과", pack_ids=[PACK], spaces=["concept"]) == []
    assert world.vec.query("x", 5, where={"space": {"$in": ["concept"]}}) == []
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0, rep
    assert [
        h["source_id"] if "source_id" in h else h.get("id")
        for h in world.docs.keyword_search("사과", pack_ids=[PACK], spaces=["concept"])
    ] == ["n1"]
    assert [h["id"] for h in world.vec.query("x", 5, where={"space": {"$in": ["concept"]}})] == [
        "n1"
    ]


def test_valid_space_is_kept_even_when_graph_differs(world, tmp_path, capsys):
    world.graph("n1", "concept", {"pack_id": PACK})
    world.doc("n1", {"pack_id": PACK, "space": "claim"})
    world.vector("n1", {"pack_id": PACK, "space": "claim"})
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0
    assert rep["before"]["space_differs_from_graph"] == {"doc": 1, "vector": 1}
    assert world.space("doc", "n1") == "claim" and world.space("vec", "n1") == "claim"


@pytest.mark.parametrize("bad", ['"[]"', '"{}"', "5", "null", '""', "true", '["x"]', '{"a":1}'])
def test_invalid_values_are_replaced(world, tmp_path, capsys, bad):
    world.graph("n1", "concept", {"pack_id": PACK})
    world.doc("n1", {"pack_id": PACK})
    world.vector("n1", f'{{"pack_id": "{PACK}", "space": {bad}}}')
    d = sqlite3.connect(world.root / "doc_store.db")
    d.execute(
        "UPDATE doc_sources SET metadata=? WHERE source_id='n1'",
        (f'{{"pack_id": "{PACK}", "space": {bad}}}',),
    )
    d.commit()
    d.close()
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0, rep
    assert world.space("doc", "n1") == "concept" and world.space("vec", "n1") == "concept"
    assert sum(rep["before"]["vector"]["invalid_kinds"].values()) == 1


def test_graph_container_space_falls_back_to_column(world, tmp_path, capsys):
    world.graph("n1", "resource", {"pack_id": PACK, "space": "[]"})
    world.doc("n1", {"pack_id": PACK})
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0 and rep["before"]["graph"]["graph_space_container_like"] == 1
    assert world.space("doc", "n1") == "resource"
    code, rep2 = _run(capsys)
    assert not [c for c in rep2["doc"]["classes"] if c.startswith("apply")]  # no oscillation


def test_graph_without_usable_space_is_held(world, tmp_path, capsys):
    world.graph("n1", None, {"pack_id": PACK, "space": "[]"})
    world.doc("n1", {"pack_id": PACK})
    before = world.dump()
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0 and rep["before"]["doc"]["classes"]["hold_graph_space_missing"] == 1
    assert world.dump() == before


def test_graph_properties_bad_never_relaxed(world, tmp_path, capsys):
    world.graph("n1", "concept", "not json")
    world.doc("n1", {"pack_id": PACK})
    before = world.dump()
    code, rep = _apply(capsys, world, tmp_path, "--allow-pack-missing")
    assert code == 0 and rep["before"]["doc"]["classes"]["hold_graph_props_bad"] == 1
    assert world.dump() == before


def test_pack_missing_held_then_allowed(world, tmp_path, capsys):
    world.graph("n1", "concept", {"pack_id": PACK})
    world.doc("n1", {})
    before = world.dump()
    code, rep = _apply(capsys, world, tmp_path)
    assert rep["before"]["doc"]["classes"]["hold_pack_missing"] == 1
    assert world.dump() == before
    code, rep = _apply(capsys, world, tmp_path, "--allow-pack-missing")
    assert code == 0 and world.space("doc", "n1") == "concept"


def test_duplicate_graph_ids_in_legacy_schema(env, tmp_path, capsys):
    w = World(env, legacy_graph=True)
    w.graph("n1", "concept", {"pack_id": PACK}, node_type="A")
    w.graph("n1", "resource", {"pack_id": PACK}, node_type="B")
    w.graph("n2", "concept", {"pack_id": PACK}, node_type="A")
    w.graph("n2", "concept", {"pack_id": PACK}, node_type="B")
    w.doc("n1", {"pack_id": PACK})
    w.doc("n2", {"pack_id": PACK})
    code, rep = _apply(capsys, w, tmp_path)
    assert code == 0
    assert rep["before"]["doc"]["classes"]["hold_graph_ambiguous"] == 1
    assert w.space("doc", "n1") is None and w.space("doc", "n2") == "concept"


def test_vector_partition_mismatch_is_held(world, tmp_path, capsys):
    world.graph("n1", "concept", {"pack_id": PACK})
    world.vector("n1", {"pack_id": PACK}, partition="q")
    before = world.dump()
    code, rep = _apply(capsys, world, tmp_path)
    assert rep["before"]["vector"]["classes"]["hold_pack_partition_mismatch"] == 1
    assert world.dump() == before


def test_unmapped_vector_follows_doc_space_and_pair_rules(world, tmp_path, capsys):
    world.doc("a", {"pack_id": PACK, "space": "concept"})
    world.vector("a", {"pack_id": PACK})
    world.doc("b", {"pack_id": "other", "space": "concept"})
    world.vector("b", {"pack_id": PACK})
    world.graph("h", "concept", {"pack_id": "zzz"})
    world.doc("h", {"pack_id": PACK})  # held doc (graph pack disagrees)
    world.vector("h-twin", {"pack_id": PACK, "source_id": "h"})
    world.doc("c", {"pack_id": PACK})
    world.vector("c", {"pack_id": PACK})
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0, rep
    assert world.space("vec", "a") == "concept"
    assert world.space("vec", "b") is None
    assert rep["before"]["vector"]["classes"]["hold_doc_pair_pack_differs"] == 1
    assert world.space("vec", "c") == "evidence"


def test_null_partition_vector_is_updated(world, tmp_path, capsys):
    world.graph("n1", "concept", {})
    world.vector("n1", {}, partition=None)
    code, rep = _apply(capsys, world, tmp_path, "--allow-pack-missing")
    assert code == 0, rep
    assert world.space("vec", "n1") == "concept"
    assert world.dump()["vec"]["n1"][0] is None


# ---------------------------------------------------------------------------
# batches, failure, resume, restore
# ---------------------------------------------------------------------------


def _many(world, n=7):
    for i in range(n):
        world.graph(f"n{i}", "concept", {"pack_id": PACK})
        world.doc(f"n{i}", {"pack_id": PACK})
        world.vector(f"n{i}", {"pack_id": PACK})


def test_batch_failure_rolls_back_that_batch_and_rerun_converges(env, tmp_path, capsys):
    ref = World(env)
    _many(ref)
    ref_dump = None
    # single clean run for the reference state
    code, _ = _apply(capsys, ref, tmp_path / "a", "--batch-size", "3")
    assert code == 0
    ref_dump = ref.dump()
    # fresh world, failure at the second batch, then rerun
    shutil.rmtree(env)
    env.mkdir()
    from opencrab.config import get_settings

    get_settings.cache_clear()
    w = World(env)
    _many(w)

    def boom(store, idx):
        if idx == 1:
            raise RuntimeError("injected")

    code, rep = _apply(capsys, w, tmp_path / "b", "--batch-size", "3", before_commit=boom)
    assert code == 1 and "injected" in rep["error"]
    mid = w.dump()
    assert (
        sum(1 for m in mid["doc"].values() if json.loads(m).get("space")) == 3
    )  # first batch kept
    code, rep = _apply(capsys, w, tmp_path / "b", "--batch-size", "3")
    assert code == 0 and rep["reconcile"]["ok"]
    assert w.dump() == ref_dump


def test_max_batches_then_rerun(world, tmp_path, capsys):
    _many(world)
    code, rep = _apply(capsys, world, tmp_path, "--batch-size", "2", "--max-batches", "1")
    assert code == 0 and rep["write"]["batches"] == 1
    assert rep["write"]["remaining"]["doc"] > 0 and rep["reconcile"]["ok"]
    for _ in range(10):
        code, rep = _apply(capsys, world, tmp_path, "--batch-size", "2", "--max-batches", "1")
        if rep["write"]["batches"] == 0:
            break
    dump = world.dump()
    assert all(json.loads(m).get("space") for m in dump["doc"].values())
    assert all(json.loads(v[1]).get("space") for v in dump["vec"].values())


def test_changed_row_is_skipped_by_reread(world, tmp_path, capsys):
    _many(world, 2)

    # A row that gains a valid space between plan and write is not overwritten.
    orig = bf._write_state_one_batch

    def wrapped(conn, store, batch, paths, res, allow, stats):
        if store == "doc":
            conn.execute(
                "UPDATE doc_sources SET metadata=? WHERE source_id='n0'",
                (json.dumps({"pack_id": PACK, "space": "claim"}),),
            )
        return orig(conn, store, batch, paths, res, allow, stats)

    bf._write_state_one_batch = wrapped
    try:
        code, rep = _apply(capsys, world, tmp_path)
    finally:
        bf._write_state_one_batch = orig
    assert world.space("doc", "n0") == "claim"
    assert rep["write"]["skipped_changed"] == 1
    assert code == 1  # reconcile sees the foreign write as a mismatch


def test_backup_restore_with_documented_procedure(world, env, tmp_path, capsys):
    _many(world)
    before = world.dump()
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0
    assert world.dump() != before
    backup = Path(rep["backup_set"])
    world.docs.close()  # the documented procedure stops every process that opens the files
    world.vec.close()
    for name in ("doc_store.db", "vectors.db"):
        for side in ("-wal", "-shm"):
            (env / (name + side)).unlink(missing_ok=True)
        shutil.copyfile(backup / name, env / name)
    assert world.dump() == before


def test_apply_text_and_fts_untouched(world, tmp_path, capsys):
    world.graph("n1", "concept", {"pack_id": PACK})
    world.doc("n1", {"pack_id": PACK}, text="바나나 본문")
    d = sqlite3.connect(world.root / "doc_store.db")
    fts_before = d.execute("SELECT source_id, text FROM doc_sources_fts").fetchall()
    d.close()
    code, _ = _apply(capsys, world, tmp_path)
    assert code == 0
    d = sqlite3.connect(world.root / "doc_store.db")
    assert (
        d.execute("SELECT text FROM doc_sources WHERE source_id='n1'").fetchone()[0]
        == "바나나 본문"
    )
    assert d.execute("SELECT source_id, text FROM doc_sources_fts").fetchall() == fts_before
    d.close()


def test_reconcile_detects_a_held_record_changing_class(world, tmp_path, capsys):
    _many(world, 1)
    world.graph("h", "concept", {"pack_id": "zzz"})
    world.doc("h", {"pack_id": PACK})  # hold_pack_disagrees
    orig = bf._write_state_one_batch

    def wrapped(conn, store, batch, paths, res, allow, stats):
        done = orig(conn, store, batch, paths, res, allow, stats)
        if store == "doc":
            conn.execute("UPDATE doc_sources SET metadata=? WHERE source_id='h'", ('{"x": 1}',))
        return done

    bf._write_state_one_batch = wrapped
    try:
        code, rep = _apply(capsys, world, tmp_path)
    finally:
        bf._write_state_one_batch = orig
    assert code == 1
    assert any("hold class counts changed" in p for p in rep["reconcile"]["problems"])


def test_reconcile_detects_two_held_records_swapping_class(world, tmp_path, capsys):
    _many(world, 1)
    world.graph("h1", "concept", {"pack_id": "zzz"})
    world.graph("h2", "concept", {"pack_id": "zzz"})
    world.doc("h1", {"pack_id": PACK})  # hold_pack_disagrees
    world.doc("h2", {})  # hold_pack_missing
    orig = bf._write_state_one_batch

    def wrapped(conn, store, batch, paths, res, allow, stats):
        done = orig(conn, store, batch, paths, res, allow, stats)
        if store == "doc":
            conn.execute("UPDATE doc_sources SET metadata='{}' WHERE source_id='h1'")
            conn.execute(
                "UPDATE doc_sources SET metadata=? WHERE source_id='h2'", ('{"pack_id": "pk"}',)
            )
        return done

    bf._write_state_one_batch = wrapped
    try:
        code, rep = _apply(capsys, world, tmp_path)
    finally:
        bf._write_state_one_batch = orig
    assert code == 1
    assert any("held id changed class" in p for p in rep["reconcile"]["problems"])


_NON_OBJECT_TEXTS = ["null", "5", "[]", "true", '"s"', "not json"]


@pytest.mark.parametrize("text", _NON_OBJECT_TEXTS)
def test_non_object_metadata_is_held_unchanged(world, tmp_path, capsys, text):
    world.graph("n1", "concept", {"pack_id": PACK})
    world.doc("n1", {"pack_id": PACK})
    drop_document_indexes(world.root / "doc_store.db")
    world.vector("n1", text, partition=PACK)
    d = sqlite3.connect(world.root / "doc_store.db")
    d.execute("UPDATE doc_sources SET metadata=? WHERE source_id='n1'", (text,))
    d.commit()
    d.close()
    before = world.dump()
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0, rep
    assert rep["before"]["doc"]["classes"]["hold_bad_meta"] == 1
    assert rep["before"]["vector"]["classes"]["hold_bad_meta"] == 1
    assert world.dump() == before


def test_missing_metadata_text_reads_as_empty_object(world, tmp_path, capsys):
    world.graph("n1", "concept", {"pack_id": PACK})
    world.vector("n1", None, partition="")  # SQL NULL metadata
    code, rep = _apply(capsys, world, tmp_path, "--allow-pack-missing")
    assert code == 0, rep
    assert world.space("vec", "n1") == "concept"


@pytest.mark.parametrize("props", ["", "null", "5", "[]", "not json"])
def test_graph_properties_non_object_is_corrupt_and_never_relaxed(world, tmp_path, capsys, props):
    world.graph("n1", "concept", props)
    world.doc("n1", {"pack_id": PACK})
    before = world.dump()
    code, rep = _apply(capsys, world, tmp_path, "--allow-pack-missing")
    assert code == 0
    assert rep["before"]["doc"]["classes"]["hold_graph_props_bad"] == 1
    assert world.dump() == before


@pytest.mark.parametrize("bad", ["0", "false", "[]", '{"a": 1}'])
def test_non_string_pack_id_is_held(world, tmp_path, capsys, bad):
    world.graph("n1", "concept", {"pack_id": PACK})
    world.doc("n1", f'{{"pack_id": {bad}}}')
    world.doc("u1", f'{{"pack_id": {bad}}}')  # unmapped doc
    world.vector("n1", f'{{"pack_id": {bad}}}', partition="")
    before = world.dump()
    code, rep = _apply(capsys, world, tmp_path, "--allow-pack-missing")
    assert code == 0, rep
    assert rep["before"]["doc"]["classes"]["hold_pack_invalid"] == 2
    assert rep["before"]["vector"]["classes"]["hold_pack_invalid"] == 1
    assert world.dump() == before


def test_null_pack_id_still_reads_as_empty(world, tmp_path, capsys):
    world.graph("n1", "concept", {"pack_id": PACK})
    world.doc("n1", '{"pack_id": null}')
    code, rep = _apply(capsys, world, tmp_path)
    assert rep["before"]["doc"]["classes"]["hold_pack_missing"] == 1


@pytest.mark.parametrize("bad", ["0", "false", "[]", '{"a": 1}'])
def test_doc_with_valid_space_and_invalid_pack_does_not_pair(world, tmp_path, capsys, bad):
    world.doc("a", f'{{"pack_id": {bad}, "space": "concept"}}')
    world.vector("a", {}, partition="")
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0, rep
    assert rep["before"]["vector"]["classes"]["hold_doc_pair_pack_differs"] == 1
    assert world.space("vec", "a") is None


@pytest.mark.parametrize(
    "props",
    [
        '{"pack_id": "other", "pack_id": "pk", "space": "claim", "space": "concept"}',
        '{"pack_id": "pk", "space": NaN}',
        '{"pack_id": "pk", "x": Infinity}',
    ],
)
def test_graph_properties_with_duplicate_keys_or_nan_are_corrupt(world, tmp_path, capsys, props):
    world.graph("n1", "concept", props)
    world.doc("n1", {"pack_id": PACK})
    world.vector("n1", {"pack_id": PACK})
    before = world.dump()
    code, rep = _apply(capsys, world, tmp_path, "--allow-pack-missing")
    assert code == 0, rep
    assert rep["before"]["doc"]["classes"]["hold_graph_props_bad"] == 1
    assert rep["before"]["vector"]["classes"]["hold_graph_props_bad"] == 1
    assert world.dump() == before


def test_space_not_in_grammar_is_reported_and_kept(world, tmp_path, capsys):
    world.doc("a", {"pack_id": PACK, "space": "outside_grammar"})
    world.vector("a", {"pack_id": PACK, "space": "outside_grammar"})
    world.doc("b", {"pack_id": PACK, "space": "concept"})
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0, rep
    assert rep["before"]["doc"]["space_not_in_grammar"] == {"outside_grammar": 1}
    assert rep["before"]["vector"]["space_not_in_grammar"] == {"outside_grammar": 1}
    assert (
        world.space("doc", "a") == "outside_grammar"
        and world.space("vec", "a") == "outside_grammar"
    )


_STRICT_METADATA = [
    '{"pack_id": "pk", "x": NaN}',
    '{"pack_id": "pk", "x": Infinity}',
    '{"pack_id": "pk", "x": -Infinity}',
    '{"pack_id": "first", "pack_id": "pk"}',
    '{"pack_id": "pk", "space": "claim", "space": "concept"}',
]


@pytest.mark.parametrize("text", _STRICT_METADATA)
def test_json5_and_duplicate_metadata_is_held(world, tmp_path, capsys, text):
    world.graph("n1", "concept", {"pack_id": PACK})
    world.doc("n1", {"pack_id": PACK})
    world.vector("n1", text, partition=PACK)
    d = sqlite3.connect(world.root / "doc_store.db")
    d.execute("UPDATE doc_sources SET metadata=? WHERE source_id='n1'", (text,))
    d.commit()
    d.close()
    before = world.dump()
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0, rep
    assert rep["before"]["doc"]["classes"]["hold_bad_meta"] == 1
    assert rep["before"]["vector"]["classes"]["hold_bad_meta"] == 1
    assert world.dump() == before


def _deep_json_that_recurses():
    from opencrab.common.graph_identity import parse_properties_object

    text = "{}"
    while True:
        text = '{"x":' + text + "}"
        try:
            parse_properties_object(text)
        except RecursionError:
            return text


def test_deep_json_is_held_not_raised(world, tmp_path, capsys):
    text = _deep_json_that_recurses()
    assert (
        sqlite3.connect(":memory:").execute("SELECT json_valid(?, 3)", (text,)).fetchone()[0] == 1
    )
    world.doc("d", text)
    world.vector("v", text, partition=PACK)
    world.graph("g", "concept", text)
    world.doc("g", {"pack_id": PACK})
    before = world.dump()
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0, rep
    assert rep["before"]["doc"]["classes"]["hold_bad_meta"] == 1
    assert rep["before"]["vector"]["classes"]["hold_bad_meta"] == 1
    assert rep["before"]["doc"]["classes"]["hold_graph_props_bad"] == 1
    assert world.dump() == before


def test_graph_property_space_wins_over_column(world, tmp_path, capsys):
    world.graph("n", "resource", {"pack_id": PACK, "space": "concept"})
    world.doc("n", {"pack_id": PACK})
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0, rep
    assert world.space("doc", "n") == "concept"


def test_legacy_same_space_different_pack_is_ambiguous(env, tmp_path, capsys):
    w = World(env, legacy_graph=True)
    w.graph("n", "concept", {"pack_id": PACK}, node_type="A")
    w.graph("n", "concept", {"pack_id": "other"}, node_type="B")
    w.doc("n", {"pack_id": PACK})
    code, rep = _apply(capsys, w, tmp_path)
    assert code == 0, rep
    assert rep["before"]["doc"]["classes"]["hold_graph_ambiguous"] == 1


def test_reconcile_detects_committed_space_change(world, tmp_path, capsys):
    _many(world, 2)
    orig = bf._write_state_one_batch

    def wrapped(conn, store, batch, paths, res, allow, stats):
        done = orig(conn, store, batch, paths, res, allow, stats)
        if store == "vector":
            d = sqlite3.connect(world.root / "doc_store.db")
            d.execute(
                "UPDATE doc_sources SET metadata=? WHERE source_id='n0'",
                ('{"pack_id":"pk","space":"claim"}',),
            )
            d.commit()
            d.close()
        return done

    bf._write_state_one_batch = wrapped
    try:
        code, rep = _apply(capsys, world, tmp_path, "--batch-size", "1")
    finally:
        bf._write_state_one_batch = orig
    assert code == 1
    assert any("does not hold concept" in x for x in rep["reconcile"]["problems"])


def test_reconcile_detects_extra_valid_row(world, tmp_path, capsys):
    _many(world, 1)
    orig = bf._write_state_one_batch

    def wrapped(conn, store, batch, paths, res, allow, stats):
        done = orig(conn, store, batch, paths, res, allow, stats)
        if store == "vector":
            world.doc("extra", {"pack_id": PACK, "space": "concept"})
        return done

    bf._write_state_one_batch = wrapped
    try:
        code, rep = _apply(capsys, world, tmp_path)
    finally:
        bf._write_state_one_batch = orig
    assert code == 1
    assert any("total rows changed" in x for x in rep["reconcile"]["problems"])


def test_unserializable_row_does_not_block_its_batch(world, tmp_path, capsys, monkeypatch):
    _many(world, 2)
    real = bf._new_meta_text

    def fail_one(meta, space):
        if meta.get("marker") == "bad":
            raise ValueError("injected serialization failure")
        return real(meta, space)

    d = sqlite3.connect(world.root / "doc_store.db")
    d.execute(
        "UPDATE doc_sources SET metadata=? WHERE source_id='n0'",
        ('{"pack_id":"pk","marker":"bad"}',),
    )
    d.commit()
    d.close()
    monkeypatch.setattr(bf, "_new_meta_text", fail_one)
    code, rep = _apply(capsys, world, tmp_path, "--batch-size", "2", "--list-ids")
    assert code == 1
    assert rep["write"]["committed"]["doc"] == 1
    assert rep["write"]["skipped_unserializable"] == {"doc": 1, "vector": 0}
    assert rep["skipped_unserializable_ids"]["doc"] == ["n0"]
    assert rep["reconcile"]["ok"]
    assert world.space("doc", "n0") is None and world.space("doc", "n1") == "concept"
    # Not clean (exit 1) although reconcile is ok: the resolver state stays and is named.
    kept = Path(rep["reconcile"]["resolver_state"])
    assert kept.parent == Path(rep["backup_set"]) and (kept / "apply-state.db").is_file()


def test_lone_surrogate_metadata_is_held(world, tmp_path, capsys):
    world.graph("n", "concept", {"pack_id": PACK})
    world.doc("n", '{"pack_id":"pk","title":"x\\ud800"}')
    before = world.dump()
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0, rep
    assert rep["before"]["doc"]["classes"]["hold_bad_meta"] == 1
    assert world.dump() == before


def test_apply_holds_lock_during_doc_and_vector_writes(world, env, tmp_path, capsys):
    _many(world, 1)
    attempts = []

    def probe_lock(store, _idx):
        code = textwrap.dedent(f"""
            from opencrab.locking import write_lock
            try:
                with write_lock({str(env)!r}, timeout=0.1):
                    print('acquired')
            except TimeoutError:
                print('busy')
        """)
        got = subprocess.check_output([sys.executable, "-c", code], text=True).strip()
        attempts.append((store, got))

    code, rep = _apply(capsys, world, tmp_path, before_commit=probe_lock)
    assert code == 0, rep
    assert attempts == [("doc", "busy"), ("vector", "busy")]


def test_dry_run_compares_full_doc_content_and_file_bytes(world, capsys, monkeypatch):
    world.graph("n", "concept", {"pack_id": PACK})
    world.doc("n", {"pack_id": PACK}, text="original")
    d = sqlite3.connect(world.root / "doc_store.db")
    d.execute("UPDATE doc_sources SET ingested_at='earlier' WHERE source_id='n'")
    d.commit()
    d.close()
    original = bf._write_report_json

    def corrupt(report, list_ids, out):
        d = sqlite3.connect(world.root / "doc_store.db")
        d.execute("UPDATE doc_sources SET text='changed' WHERE source_id='n'")
        d.commit()
        d.close()
        return original(report, list_ids, out)

    monkeypatch.setattr(bf, "_write_report_json", corrupt)
    code, _ = _run(capsys)
    assert code == 1
    assert (
        sqlite3.connect(world.root / "doc_store.db")
        .execute("SELECT text FROM doc_sources WHERE source_id='n'")
        .fetchone()[0]
        == "changed"
    )


# ---------------------------------------------------------------------------
# vector file location, failure report, docstring
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["nested", "absolute"])
def test_dry_run_snapshots_the_configured_vector_file(tmp_path, monkeypatch, capsys, kind):
    root = tmp_path / "data"
    root.mkdir()
    vpath = (
        root / "nested" / "v.sqlite" if kind == "nested" else tmp_path / "elsewhere" / "v.sqlite"
    )
    value = "nested/v.sqlite" if kind == "nested" else str(vpath)
    monkeypatch.setenv("LOCAL_DATA_DIR", str(root))
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    monkeypatch.setenv("VECTOR_DB_FILE", value)
    monkeypatch.delenv("VECTOR_BACKEND", raising=False)
    from opencrab.config import get_settings

    get_settings.cache_clear()
    w = World(root, vector_path=vpath)
    w.graph("n", "concept", {"pack_id": PACK})
    w.vector("n", {"pack_id": PACK})
    code, rep = _run(capsys)
    assert code == 0, rep
    assert rep["vector"]["classes"]["apply_graph"] == 1
    # the logical digest reads the configured file: a write before report serialization is detected
    original = bf._write_report_json

    def corrupt(report, list_ids, out):
        conn = bf._open(vpath, "rw", True)
        conn.execute(f"UPDATE {COLL} SET document='changed' WHERE node_id='n'")
        conn.close()
        return original(report, list_ids, out)

    monkeypatch.setattr(bf, "_write_report_json", corrupt)
    assert _run(capsys)[0] == 1
    capsys.readouterr()
    get_settings.cache_clear()


def _assert_backup_files(report):
    backup = Path(report["backup_set"])
    for name in ("apply-state.db", "doc_store.db", "vectors.db", "graph.db"):
        assert (backup / name).is_file(), name


def _db_counts(world):
    d = world.dump()
    return {
        "doc": (
            sum(1 for m in d["doc"].values() if json.loads(m).get("space")),
            sum(1 for m in d["doc"].values() if not json.loads(m).get("space")),
        ),
        "vector": (
            sum(1 for v in d["vec"].values() if json.loads(v[1]).get("space")),
            sum(1 for v in d["vec"].values() if not json.loads(v[1]).get("space")),
        ),
    }


def _failure_world(world, n=6):
    _many(world, n)


def _run_failing(capsys, world, tmp_path, exc_type):
    def hook(store, idx):
        if store == "doc" and idx == 1:
            raise exc_type("injected")

    dest = tmp_path / "bk"
    dest.mkdir(parents=True, exist_ok=True)
    args = ["--apply", "--backup-to", str(dest), "--batch-size", "2"]
    try:
        code = bf.main(args, before_commit=hook)
        raised = None
    except BaseException as exc:  # noqa: BLE001 - the test inspects the interrupt
        code, raised = None, exc
    out = capsys.readouterr().out
    return code, raised, json.loads(out)


@pytest.mark.parametrize("exc_type", [RuntimeError, KeyboardInterrupt])
def test_failure_report_comes_from_a_rescan_and_rerun_finishes(world, tmp_path, capsys, exc_type):
    _failure_world(world)
    code, raised, rep = _run_failing(capsys, world, tmp_path, exc_type)
    if exc_type is KeyboardInterrupt:
        assert isinstance(raised, KeyboardInterrupt) and code is None
    else:
        assert code == 1 and raised is None
    assert rep["error_type"] == exc_type.__name__ and rep["commit_state_unknown"] is True
    rescan = Path(rep["rescan_state"])
    assert rescan.parent == Path(rep["backup_set"]) and (rescan / "apply-state.db").is_file()
    _assert_backup_files(rep)
    counts = _db_counts(world)
    assert (rep["rescan"]["doc"]["valid_space"], rep["rescan"]["doc"]["no_valid_space"]) == counts[
        "doc"
    ]
    assert (
        rep["rescan"]["vector"]["valid_space"],
        rep["rescan"]["vector"]["no_valid_space"],
    ) == counts["vector"]
    for key in ("write", "reconcile", "committed", "remaining", "batches"):
        assert key not in rep
    assert counts["doc"][0] == 2  # the first batch stayed committed
    code, rep2 = _apply(capsys, world, tmp_path, "--batch-size", "2")
    assert code == 0 and rep2["reconcile"]["ok"]
    assert _db_counts(world) == {"doc": (6, 0), "vector": (6, 0)}


def test_failure_rescan_uses_current_graph_resolver(world, tmp_path, capsys):
    _many(world, 1)
    world.graph("h", "concept", {"pack_id": "pk"})
    world.doc("h", {"pack_id": "pk"})

    def mutate_then_fail(store, index):
        if store == "doc":
            graph = sqlite3.connect(world.root / "graph.db")
            graph.execute(
                "UPDATE graph_nodes SET properties=? WHERE node_id='h'", ('{"pack_id":"other"}',)
            )
            graph.commit()
            graph.close()
            raise RuntimeError("injected")

    dest = tmp_path / "bk"
    dest.mkdir()
    code = bf.main(["--apply", "--backup-to", str(dest)], before_commit=mutate_then_fail)
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["rescan"]["doc"]["classes"]["hold_pack_disagrees"] == 1


def test_failure_report_records_a_rescan_failure(world, tmp_path, capsys, monkeypatch):
    _failure_world(world)

    def flaky(paths, state, allow, fresh_dir):
        raise OSError("rescan broke")

    monkeypatch.setattr(bf, "_state_rescan_summary", flaky)
    code, raised, rep = _run_failing(capsys, world, tmp_path, RuntimeError)
    assert code == 1 and rep["error_type"] == "RuntimeError"
    rescan = Path(rep["rescan_state"])
    assert rescan.parent == Path(rep["backup_set"]) and rescan.is_dir()
    _assert_backup_files(rep)
    assert "rescan" not in rep and "OSError" in rep["rescan_error"]


def test_failure_report_names_rescan_state_when_mkdir_interrupts_after_creation(
    world, tmp_path, capsys, monkeypatch
):
    _failure_world(world)
    mkdir = Path.mkdir

    def interrupt_after_mkdir(self, *args, **kwargs):
        mkdir(self, *args, **kwargs)
        if self.name.startswith("failure-rescan-"):
            raise KeyboardInterrupt

    monkeypatch.setattr(Path, "mkdir", interrupt_after_mkdir)
    code, raised, rep = _run_failing(capsys, world, tmp_path, RuntimeError)
    assert code == 1 and raised is None and "KeyboardInterrupt" in rep["rescan_error"]
    rescan = Path(rep["rescan_state"])
    assert rescan.parent == Path(rep["backup_set"]) and rescan.is_dir()
    _assert_backup_files(rep)


@pytest.mark.parametrize("exc_type", [RuntimeError, KeyboardInterrupt])
def test_state_failure_after_source_commit_preserves_durable_write(
    world, tmp_path, capsys, monkeypatch, exc_type
):
    _many(world, 2)
    original = bf._state_after_commit
    calls = {"n": 0}

    def fail_once(state):
        calls["n"] += 1
        if calls["n"] == 1:
            raise exc_type("state persistence failed")
        return original(state)

    monkeypatch.setattr(bf, "_state_after_commit", fail_once)
    dest = tmp_path / "bk"
    dest.mkdir()
    try:
        code = bf.main(["--apply", "--backup-to", str(dest), "--batch-size", "2"])
        raised = None
    except BaseException as exc:  # noqa: BLE001
        code, raised = None, exc
    report = json.loads(capsys.readouterr().out)
    if exc_type is KeyboardInterrupt:
        assert code is None and isinstance(raised, KeyboardInterrupt)
        assert report["reraised"] == "KeyboardInterrupt"
    else:
        assert code == 1 and raised is None
    assert report["commit_state_unknown"] is True
    assert any(dest.iterdir())
    assert _db_counts(world)["doc"][0] == 2
    code, rerun = _apply(capsys, world, tmp_path, "--batch-size", "2")
    assert code == 0 and rerun["reconcile"]["ok"]
    assert _db_counts(world) == {"doc": (2, 0), "vector": (2, 0)}


def test_failure_after_commit_is_not_reported_as_rolled_back(world, tmp_path, capsys, monkeypatch):
    _failure_world(world)
    real_open = bf._open

    class Wrapped:
        def __init__(self, conn):
            self._c = conn
            self.commits = 0

        def execute(self, sql, *a):
            cur = self._c.execute(sql, *a)
            if sql == "COMMIT":
                self.commits += 1
                if self.commits == 2:
                    raise RuntimeError("interrupted right after COMMIT")
            return cur

        def __getattr__(self, name):
            return getattr(self._c, name)

    def opener(path, mode, vec, **kwargs):
        conn = real_open(path, mode, vec, **kwargs)
        return Wrapped(conn) if mode == "rw" and path.name == "doc_store.db" else conn

    monkeypatch.setattr(bf, "_open", opener)
    dest = tmp_path / "bk"
    dest.mkdir()
    code = bf.main(["--apply", "--backup-to", str(dest), "--batch-size", "2"])
    rep = json.loads(capsys.readouterr().out)
    assert code == 1 and "rolled back" not in json.dumps(rep)
    counts = _db_counts(world)
    assert counts["doc"][0] == 4  # two batches are durable
    assert (rep["rescan"]["doc"]["valid_space"], rep["rescan"]["doc"]["no_valid_space"]) == counts[
        "doc"
    ]


def test_skipped_ids_are_listed_for_every_kind(world, tmp_path, capsys):
    _many(world, 2)
    orig = bf._write_state_one_batch

    def wrapped(conn, store, batch, paths, res, allow, stats):
        if store == "doc":
            conn.execute(
                "UPDATE doc_sources SET metadata=? WHERE source_id='n0'",
                ('{"pack_id":"pk","space":"claim"}',),
            )
        return orig(conn, store, batch, paths, res, allow, stats)

    bf._write_state_one_batch = wrapped
    try:
        code, rep = _apply(capsys, world, tmp_path, "--list-ids")
    finally:
        bf._write_state_one_batch = orig
    assert rep["skipped_changed_ids"]["doc"] == ["n0"]
    assert "skipped_nomatch_ids" not in rep and "skipped_nomatch" not in rep["write"]
    assert rep["skipped_unserializable_ids"] == {"doc": [], "vector": []}


def test_docstring_states_no_common_read_rule():
    doc = bf.__doc__
    first = "A vector or doc_sources record without a valid space is a backfill candidate."
    second = (
        "A spaces-filtered reader treats malformed values differently per backend, "
        "so this tool does not claim one common read rule."
    )
    assert first in doc and second in doc and doc.index(first) < doc.index(second)
    assert "Spaces-filtered queries drop every record whose metadata has no valid space." not in doc
    assert "drop every record" not in doc


def test_failed_rollback_does_not_hide_the_original_error(world, tmp_path, capsys, monkeypatch):
    _failure_world(world)
    real_open = bf._open

    class Wrapped:
        def __init__(self, conn):
            self._c = conn

        def execute(self, sql, *a):
            if sql == "ROLLBACK":
                raise OSError("rollback broke")
            return self._c.execute(sql, *a)

        def __getattr__(self, name):
            return getattr(self._c, name)

    def opener(path, mode, vec, **kwargs):
        conn = real_open(path, mode, vec, **kwargs)
        return Wrapped(conn) if mode == "rw" and path.name == "doc_store.db" else conn

    monkeypatch.setattr(bf, "_open", opener)
    code, raised, rep = _run_failing(capsys, world, tmp_path, RuntimeError)
    assert code == 1
    assert rep["error_type"] == "RuntimeError" and "injected" in rep["error_text"]
    assert "rollback broke" in rep["rollback_error"]


# ---------------------------------------------------------------------------
# dry-run protections one at a time, interrupt table, report hygiene
# ---------------------------------------------------------------------------

_ROW_CASES = {
    "graph": (
        "graph",
        "UPDATE graph_nodes SET properties=? WHERE node_id='n'",
        ('{"pack_id":"pk","extra":"changed"}',),
    ),
    "doc_text": ("doc", "UPDATE doc_sources SET text='changed' WHERE source_id='n'", ()),
    "ingested_at": ("doc", "UPDATE doc_sources SET ingested_at='changed' WHERE source_id='n'", ()),
    "fts": ("doc", "UPDATE doc_sources_fts SET text='changed' WHERE source_id='n'", ()),
    "document": ("vector", f"UPDATE {COLL} SET document='changed' WHERE node_id='n'", ()),
    "embedding": (
        "vector",
        f"UPDATE {COLL} SET embedding=? WHERE node_id='n'",
        (struct.pack("32f", *([0.2] * 32)),),
    ),
}


@pytest.mark.parametrize("case", list(_ROW_CASES))
def test_dry_run_row_comparison_detects_a_wal_only_change(world, capsys, monkeypatch, case):
    """The main file bytes stay fixed (a WAL commit, no checkpoint) and the byte part is
    replaced by a constant, so only the row comparison can see the change."""
    world.graph("n", "concept", {"pack_id": PACK})
    world.doc("n", {"pack_id": PACK}, text="original")
    world.vector("n", {"pack_id": PACK})
    paths = bf.Paths(world.root, "vectors.db", COLL)
    key, sql, args = _ROW_CASES[case]
    writer = bf._open(getattr(paths, key), "rw", key == "vector")
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        original = bf._write_report_json

        def corrupt(report, list_ids, out):
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(sql, args)
            writer.execute("COMMIT")
            return original(report, list_ids, out)

        monkeypatch.setattr(bf, "_write_report_json", corrupt)
        assert _run(capsys)[0] == 1
        capsys.readouterr()
    finally:
        writer.close()


def _configured_world(tmp_path, monkeypatch, kind):
    root = tmp_path / "data"
    root.mkdir()
    vpath = {
        "plain": root / "vectors.db",
        "nested": root / "nested" / "v.sqlite",
        "absolute": tmp_path / "elsewhere" / "v.sqlite",
    }[kind]
    value = {"plain": "vectors.db", "nested": "nested/v.sqlite", "absolute": str(vpath)}[kind]
    monkeypatch.setenv("LOCAL_DATA_DIR", str(root))
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    monkeypatch.setenv("VECTOR_DB_FILE", value)
    monkeypatch.delenv("VECTOR_BACKEND", raising=False)
    from opencrab.config import get_settings

    get_settings.cache_clear()
    w = World(root, vector_path=vpath)
    w.graph("n", "concept", {"pack_id": PACK})
    w.doc("n", {"pack_id": PACK}, text="original")
    w.vector("n", {"pack_id": PACK})
    return w, bf.Paths(root, value, COLL)


@pytest.mark.parametrize(
    "key, kind",
    [
        ("graph", "plain"),
        ("doc", "plain"),
        ("vector", "plain"),
        ("vector", "nested"),
        ("vector", "absolute"),
    ],
)
def test_dry_run_byte_comparison_detects_a_bytes_only_change(
    tmp_path, monkeypatch, capsys, key, kind
):
    """No logical row changes. Only the bytes of one main file change."""
    w, paths = _configured_world(tmp_path, monkeypatch, kind)
    w.docs.close()  # closing checkpoints the WAL now, so the main file bytes are fixed afterwards
    w.vec.close()
    original = bf._write_report_json

    def corrupt(report, list_ids, out):
        conn = bf._open(getattr(paths, key), "rw", key == "vector")
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            conn.execute(f"PRAGMA user_version={version + 1}")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        return original(report, list_ids, out)

    monkeypatch.setattr(bf, "_write_report_json", corrupt)
    assert _run(capsys)[0] == 1
    capsys.readouterr()
    from opencrab.config import get_settings

    get_settings.cache_clear()


_INTERRUPT_TABLE = [
    (orig, sec, place)
    for orig in (RuntimeError, KeyboardInterrupt)
    for sec in (KeyboardInterrupt, SystemExit)
    for place in ("rollback", "rescan")
]


@pytest.mark.parametrize("orig, sec, place", _INTERRUPT_TABLE)
def test_secondary_interrupts_never_hide_the_original_error(
    world, env, tmp_path, capsys, monkeypatch, orig, sec, place
):
    _failure_world(world)
    real_open, real_rescan = bf._open, bf._state_rescan_summary

    class Wrapped:
        def __init__(self, conn):
            self._c = conn

        def execute(self, sql, *a):
            if sql == "ROLLBACK":
                raise sec(3) if sec is SystemExit else sec()
            return self._c.execute(sql, *a)

        def __getattr__(self, name):
            return getattr(self._c, name)

    def opener(path, mode, vec, **kwargs):
        conn = real_open(path, mode, vec, **kwargs)
        return (
            Wrapped(conn)
            if place == "rollback" and mode == "rw" and path.name == "doc_store.db"
            else conn
        )

    calls = {"n": 0}

    def scanner(paths, state, allow, fresh_dir):
        calls["n"] += 1
        if place == "rescan":
            raise sec(3) if sec is SystemExit else sec()
        return real_rescan(paths, state, allow, fresh_dir)

    monkeypatch.setattr(bf, "_open", opener)
    monkeypatch.setattr(bf, "_state_rescan_summary", scanner)
    code, raised, rep = _run_failing(capsys, world, tmp_path, orig)
    if orig is KeyboardInterrupt:
        assert code is None and type(raised) is KeyboardInterrupt
        assert "exit" not in rep and rep["reraised"] == "KeyboardInterrupt"
    else:
        assert code == 1 and raised is None and rep["exit"] == 1
    assert rep["error_type"] == orig.__name__
    note = rep["rollback_error"] if place == "rollback" else rep["rescan_error"]
    assert sec.__name__ in note
    probe = textwrap.dedent(f"""
        from opencrab.locking import write_lock
        with write_lock({str(env)!r}, timeout=0.5):
            print('acquired')
    """)
    assert subprocess.check_output([sys.executable, "-c", probe], text=True).strip() == "acquired"
    monkeypatch.setattr(bf, "_open", real_open)
    monkeypatch.setattr(bf, "_state_rescan_summary", real_rescan)
    assert _db_counts(world)["doc"][0] == 2
    code, rep2 = _apply(capsys, world, tmp_path, "--batch-size", "2")
    assert code == 0 and rep2["reconcile"]["ok"]


def test_systemexit_zero_during_write_keeps_its_status_and_prints_no_exit(world, tmp_path, capsys):
    _failure_world(world)

    def hook(store, idx):
        if store == "doc" and idx == 1:
            raise SystemExit(0)

    dest = tmp_path / "bk"
    dest.mkdir()
    with pytest.raises(SystemExit) as info:
        bf.main(["--apply", "--backup-to", str(dest), "--batch-size", "2"], before_commit=hook)
    assert info.value.code == 0
    rep = json.loads(capsys.readouterr().out)
    assert "exit" not in rep and rep["reraised"] == "SystemExit"


def _walk(node, path=""):
    if isinstance(node, dict):
        for k, v in node.items():
            yield f"{path}/{k}", v
            yield from _walk(v, f"{path}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk(v, f"{path}[{i}]")


def test_failure_report_makes_no_rollback_claim(world, tmp_path, capsys):
    _failure_world(world)
    code, raised, rep = _run_failing(capsys, world, tmp_path, RuntimeError)
    for path, value in _walk(rep):
        key = path.rsplit("/", 1)[-1]
        assert not (
            "rolled" in key.lower() or ("rollback" in key.lower() and key != "rollback_error")
        ), path
        if isinstance(value, str):
            assert "rolled back" not in value.lower(), path


def test_rescan_runs_under_the_write_lock(world, env, tmp_path, capsys, monkeypatch):
    _failure_world(world)
    real_rescan = bf._state_rescan_summary
    seen = []

    def scanner(paths, state, allow, fresh_dir):
        probe = textwrap.dedent(f"""
            from opencrab.locking import write_lock
            try:
                with write_lock({str(env)!r}, timeout=0.2):
                    print('acquired')
            except TimeoutError:
                print('busy')
        """)
        seen.append(subprocess.check_output([sys.executable, "-c", probe], text=True).strip())
        return real_rescan(paths, state, allow, fresh_dir)

    monkeypatch.setattr(bf, "_state_rescan_summary", scanner)
    code, raised, rep = _run_failing(capsys, world, tmp_path, RuntimeError)
    assert code == 1 and seen == ["busy"]


def test_a_row_count_mismatch_fails_loudly_and_rolls_back(world, tmp_path, capsys, monkeypatch):
    _many(world, 1)
    real_open = bf._open

    class Wrapped:
        def __init__(self, conn):
            self._c = conn

        def execute(self, sql, *a):
            cur = self._c.execute(sql, *a)
            if sql.startswith("UPDATE doc_sources"):

                class Fake:
                    rowcount = 0

                return Fake()
            return cur

        def __getattr__(self, name):
            return getattr(self._c, name)

    monkeypatch.setattr(
        bf,
        "_open",
        lambda path, mode, vec, **kwargs: (
            Wrapped(real_open(path, mode, vec, **kwargs))
            if mode == "rw" and path.name == "doc_store.db"
            else real_open(path, mode, vec, **kwargs)
        ),
    )
    dest = tmp_path / "bk"
    dest.mkdir()
    code = bf.main(["--apply", "--backup-to", str(dest)])
    rep = json.loads(capsys.readouterr().out)
    assert code == 1 and rep["error_type"] == "AssertionError"
    assert world.space("doc", "n0") is None


# ---------------------------------------------------------------------------
# #481: the reconcile resolver state inside the backup set
# ---------------------------------------------------------------------------

_RESOLVER = "current-resolver-"


def _resolver_dirs(set_dir: Path) -> list[Path]:
    return sorted(p for p in set_dir.iterdir() if p.name.startswith(_RESOLVER))


def _apply_catching(capsys, tmp_path):
    dest = tmp_path / "bk"
    dest.mkdir(parents=True, exist_ok=True)
    try:
        code = bf.main(["--apply", "--backup-to", str(dest)])
        raised = None
    except BaseException as exc:  # noqa: BLE001 - the test inspects the interrupt
        code, raised = None, exc
    out = capsys.readouterr().out
    return code, raised, json.loads(out)


def _assert_lock_free(env):
    probe = textwrap.dedent(f"""
        from opencrab.locking import write_lock
        with write_lock({str(env)!r}, timeout=0.5):
            print('acquired')
    """)
    assert subprocess.check_output([sys.executable, "-c", probe], text=True).strip() == "acquired"


def _assert_kept_report(code, raised, rep, exc_type):
    if exc_type is RuntimeError:
        assert code == 1 and raised is None and rep["exit"] == 1
    else:
        assert type(raised) is exc_type and "exit" not in rep
        assert rep["reraised"] == exc_type.__name__
        if exc_type is SystemExit:
            assert raised.code == 0
    assert exc_type.__name__ in rep["reconcile_error"]
    kept = Path(rep["resolver_state"])
    assert kept.parent == Path(rep["backup_set"]) and kept.name.startswith(_RESOLVER)
    assert rep["resolver_state_present"] is True and kept.is_dir()
    assert "resolver_state_preexisting" not in rep
    return kept


def _raise(exc_type):
    return exc_type(0) if exc_type is SystemExit else exc_type("injected")


def test_clean_apply_removes_only_the_resolver_state(world, tmp_path, capsys):
    _many(world, 3)
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0 and rep["reconcile"]["ok"], rep
    set_dir = Path(rep["backup_set"])
    assert _resolver_dirs(set_dir) == []
    assert "resolver_state" not in rep["reconcile"]
    for name in ("apply-state.db", "doc_store.db", "vectors.db", "graph.db"):
        assert (set_dir / name).is_file(), name


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_reconcile_mismatch_keeps_resolver_state_and_a_rerun_leaves_it(
    world, tmp_path, capsys, monkeypatch
):
    _many(world, 1)
    world.graph("h", "concept", {"pack_id": "zzz"})
    world.doc("h", {"pack_id": PACK})  # hold_pack_disagrees
    orig = bf._write_state_one_batch

    def wrapped(conn, store, batch, paths, res, allow, stats):
        done = orig(conn, store, batch, paths, res, allow, stats)
        if store == "doc":
            conn.execute("UPDATE doc_sources SET metadata=? WHERE source_id='h'", ('{"x": 1}',))
        return done

    monkeypatch.setattr(bf, "_write_state_one_batch", wrapped)
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 1 and not rep["reconcile"]["ok"]
    first_set = Path(rep["backup_set"])
    kept = Path(rep["reconcile"]["resolver_state"])
    assert kept.parent == first_set and (kept / "apply-state.db").is_file()
    assert _resolver_dirs(first_set) == [kept]
    _assert_backup_files(rep)
    before = _tree(first_set)
    monkeypatch.setattr(bf, "_write_state_one_batch", orig)
    code, rep2 = _apply(capsys, world, tmp_path)
    assert code == 0 and rep2["reconcile"]["ok"], rep2
    assert Path(rep2["backup_set"]) != first_set
    assert _resolver_dirs(Path(rep2["backup_set"])) == []
    assert _tree(first_set) == before


@pytest.mark.parametrize("exc_type", [RuntimeError, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("place", ["classify", "digest"])
def test_error_after_the_write_phase_keeps_and_names_resolver_state(
    world, env, tmp_path, capsys, monkeypatch, place, exc_type
):
    _many(world, 2)
    if place == "classify":

        def stream(*a, **k):
            raise _raise(exc_type)

        monkeypatch.setattr(bf, "_stream_apply_state", stream)
    else:
        real_digest, calls = bf._vector_bit_digest, {"n": 0}

        def digest(paths):
            calls["n"] += 1
            if calls["n"] == 2:  # the check after reconcile
                raise _raise(exc_type)
            return real_digest(paths)

        monkeypatch.setattr(bf, "_vector_bit_digest", digest)
    code, raised, rep = _apply_catching(capsys, tmp_path)
    kept = _assert_kept_report(code, raised, rep, exc_type)
    assert (kept / "apply-state.db").is_file()
    assert "reconcile" not in rep and rep["write"]["committed"]["doc"] == 2
    _assert_lock_free(env)


def _track_resolver_connections(monkeypatch):
    real, seen = bf._apply_state_db, []

    def tracked(backup_dir):
        conn = real(backup_dir)
        if Path(backup_dir).name.startswith(_RESOLVER):
            seen.append(conn)
        return conn

    monkeypatch.setattr(bf, "_apply_state_db", tracked)
    return seen


def _assert_all_closed(conns):
    assert conns
    for conn in conns:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


@pytest.mark.parametrize("exc_type", [RuntimeError, KeyboardInterrupt, SystemExit])
def test_resolver_connection_closes_when_its_scan_fails(
    world, tmp_path, capsys, monkeypatch, exc_type
):
    _many(world, 2)
    seen = _track_resolver_connections(monkeypatch)
    real_scan = bf._scan_apply_state

    def scan(paths, state, allow):
        if seen and state is seen[-1]:
            raise _raise(exc_type)
        return real_scan(paths, state, allow)

    monkeypatch.setattr(bf, "_scan_apply_state", scan)
    code, raised, rep = _apply_catching(capsys, tmp_path)
    _assert_kept_report(code, raised, rep, exc_type)
    _assert_all_closed(seen)


def test_digest_change_keeps_resolver_state(world, tmp_path, capsys, monkeypatch):
    _many(world, 2)
    real_digest, calls = bf._vector_bit_digest, {"n": 0}

    def digest(paths):
        calls["n"] += 1
        value = real_digest(paths)
        return value if calls["n"] == 1 else f"changed-{value}"

    monkeypatch.setattr(bf, "_vector_bit_digest", digest)
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 1 and not rep["reconcile"]["ok"]
    assert "embedding_bit changed during apply" in rep["reconcile"]["problems"]
    kept = Path(rep["reconcile"]["resolver_state"])
    assert kept.parent == Path(rep["backup_set"]) and kept.is_dir()


def test_resolver_connection_closes_when_reconcile_fails(world, tmp_path, capsys, monkeypatch):
    _many(world, 2)
    seen = _track_resolver_connections(monkeypatch)

    def stream(*a, **k):
        raise RuntimeError("injected classification failure")

    monkeypatch.setattr(bf, "_stream_apply_state", stream)
    code, raised, rep = _apply_catching(capsys, tmp_path)
    assert code == 1 and raised is None and "classification" in rep["reconcile_error"]
    _assert_all_closed(seen)


def test_resolver_name_collision_fails_before_reconcile_and_deletes_nothing(
    world, tmp_path, capsys, monkeypatch
):
    _many(world, 2)
    fixed = "00000000-0000-4000-8000-000000000481"
    monkeypatch.setattr(bf, "uuid", SimpleNamespace(uuid4=lambda: fixed))
    real_write = bf._write_state_batches

    def write(paths, state, *a, **kwargs):
        stats = real_write(paths, state, *a, **kwargs)
        set_dir = Path(state.execute("PRAGMA database_list").fetchone()[2]).parent
        (set_dir / f"{_RESOLVER}{fixed}").mkdir()
        (set_dir / f"{_RESOLVER}{fixed}" / "sentinel").write_text("keep")
        return stats

    monkeypatch.setattr(bf, "_write_state_batches", write)
    called = []
    monkeypatch.setattr(bf, "reconcile_state", lambda *a: called.append(a))
    code, raised, rep = _apply_catching(capsys, tmp_path)
    assert code == 1 and raised is None and called == []
    assert "FileExistsError" in rep["reconcile_error"] and "reconcile" not in rep
    other = Path(rep["backup_set"]) / f"{_RESOLVER}{fixed}"
    assert rep["resolver_state"] == str(other)
    assert rep["resolver_state_present"] is True and rep["resolver_state_preexisting"] is True
    assert (other / "sentinel").read_text() == "keep"


def test_resolver_removal_failure_keeps_exit_zero_and_names_it(
    world, tmp_path, capsys, monkeypatch
):
    _many(world, 2)

    def rmtree(path):
        raise OSError("injected removal failure")

    monkeypatch.setattr(bf, "shutil", SimpleNamespace(rmtree=rmtree))
    code, rep = _apply(capsys, world, tmp_path)
    assert code == 0 and rep["reconcile"]["ok"]
    kept = Path(rep["reconcile"]["resolver_state"])
    assert kept.parent == Path(rep["backup_set"]) and kept.is_dir()
    assert "OSError" in rep["reconcile"]["resolver_cleanup_error"]


@pytest.mark.parametrize("exc_type", [KeyboardInterrupt, SystemExit])
def test_interrupt_during_resolver_removal_reraises_and_names_it(
    world, env, tmp_path, capsys, monkeypatch, exc_type
):
    _many(world, 2)

    def rmtree(path):
        raise _raise(exc_type)

    monkeypatch.setattr(bf, "shutil", SimpleNamespace(rmtree=rmtree))
    code, raised, rep = _apply_catching(capsys, tmp_path)
    _assert_kept_report(code, raised, rep, exc_type)
    _assert_lock_free(env)


def test_interrupt_right_after_resolver_creation_names_it(
    world, env, tmp_path, capsys, monkeypatch
):
    _many(world, 2)
    real_mkdir = Path.mkdir

    def mkdir(self, *a, **k):
        real_mkdir(self, *a, **k)
        if self.name.startswith(_RESOLVER):
            raise KeyboardInterrupt

    monkeypatch.setattr(Path, "mkdir", mkdir)
    code, raised, rep = _apply_catching(capsys, tmp_path)
    kept = _assert_kept_report(code, raised, rep, KeyboardInterrupt)
    assert list(kept.iterdir()) == []
    _assert_lock_free(env)
