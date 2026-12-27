"""팩을 읽은 시점, ZIP 행, 공개 범위와 실패 뒤의 파일을 확인한다."""

from __future__ import annotations

import errno
import hashlib
import json
import re
import sqlite3
import tracemalloc
import zipfile
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from sqlalchemy import text

from opencrab.auth import create_user, principal_scope
from opencrab.execution._sql import write_connection
from opencrab.locking import held_write_lock_dir, write_lock
from opencrab.pack import assembler, export
from opencrab.pack.ownership import create_pack
from opencrab.versions.admin import AdminError
from tests._pack_dates_env import DatesEnv
from tests._version_env import OTHER, PACK
from tests._version_pg_env import PG_URL
from tests.test_single_file_store import _binding_parts

needs_pg = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
SQLITE = ["single", "five"]
LAYOUTS = [*SQLITE, pytest.param("pg", marks=needs_pg)]
LEFT = {
    "documents_without_node",
    "edges_to_other_packs",
    "edges_without_node",
    "incoming_from_other_packs",
}
NOTES = {
    "nodes_without_document",
    "documents_differ",
    "sources_without_pack_id",
    "source_integrity_differs",
    "local_paths",
}


@contextmanager
def store(tmp_path, monkeypatch, layout="five"):
    root = tmp_path / "store"
    e = DatesEnv(layout, root, monkeypatch)
    try:
        e.cfg = SimpleNamespace(
            local_data_dir=str(root),
            storage_mode="pg" if layout == "pg" else "sqlite",
            single_sqlite_file="",
            vector_backend_resolved="sqlite-vec",
            log_level="INFO",
            embed_dim=4,
            openai_embed_model="toy",
            write_lock_timeout=5.0,
        )
        if layout == "single":
            _, db, ledger, manifest, marker, meta, _ = _binding_parts(root, "authorized")
            for name, data in zip(("ledger", "manifest", "marker"), (ledger, manifest, marker)):
                (root / f"{name}.json").write_text(
                    json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                )
            with closing(sqlite3.connect(db, isolation_level=None)) as conn:
                conn.execute(
                    "INSERT INTO single_file_metadata VALUES (1,?,?,?,?)", tuple(meta.values())
                )
            e.cfg.single_sqlite_file = db
        if layout == "pg":
            e.cfg.postgres_url = e._pg.url
            monkeypatch.setattr(export, "_PG_SCHEMA", e._pg.schema)
            monkeypatch.setattr(export.factory, "_get_pg_engine", lambda url: e._pg.engine)
        yield e
    finally:
        e.close()


def _run(e, path, name=PACK):
    return export.export_pack(e.cfg, name, path)


def _rows(z, name):
    return [json.loads(line) for line in z.open(name)]


def _registry(e, statement, **params):
    with write_connection(e.sql) as conn:
        conn.execute(text(statement), params)


def _node(e, node_id, props):
    with principal_scope(e.principal):
        out = e.builder.add_node("concept", "Entity", node_id, props, pack_id=PACK, origin="server")
        assert out["stores"]["graph"] == "ok"


@pytest.mark.parametrize("layout", LAYOUTS)
def test_pack_rows(tmp_path, monkeypatch, layout):
    """문서 키의 순서와 관리 키의 자리, 원문과 노드의 독립성을 보존한다."""
    first, again = tmp_path / "first.zip", tmp_path / "again.zip"
    with store(tmp_path, monkeypatch, layout) as e:
        other = create_user(e.sql, "second")
        _registry(e, "UPDATE packs SET title=NULL, description='' WHERE pack_id=:p", p=PACK)
        _node(
            e,
            "fern",
            {
                "name": "고사리",
                "type": "Plant",
                "entity_type": "other",
                "id": "fern",
                "space": "concept",
                "evidence_ids": ["leaf"],
            },
        )
        e.raw(
            lambda: e.docs.upsert_source(
                "loose", "", {"pack_id": PACK, "owner_id": other, "user_id": e.user_id}
            )
        )
        original = e.docs.get_node_doc("concept", "fern")["properties"]
        result = _run(e, first)
        assert result == {
            "status": "ok",
            "pack_id": PACK,
            "nodes": 4,
            "edges": 1,
            "sources": 2,
            "left_out": dict.fromkeys(LEFT, 0),
            "notes": dict.fromkeys(NOTES, 0),
            "bytes": first.stat().st_size,
            "sha256": hashlib.sha256(first.read_bytes()).hexdigest(),
        }
        assert first.stat().st_mode & 0o777 == 0o600
        _run(e, again)
        with zipfile.ZipFile(first) as z, zipfile.ZipFile(again) as z2:
            assert z.namelist()[-1] == "manifest.json"
            manifest = json.loads(z.read("manifest.json"))
            ext = manifest["transfer"]
            assert ext["version"] == 1 and ext["requires"] == ["sources"]
            assert ext["title"] is None and manifest["title"] == PACK
            assert manifest["description"] == ""
            assert ext["embedding"] == {"model": "toy", "dimension": 4}
            assert ext["files"] == json.loads(z2.read("manifest.json"))["transfer"]["files"]
            assert len(ext["files"]) == 11
            assert set(ext["files"]) == set(z.namelist()) - {"manifest.json"}
            for item in z.infolist():
                name = item.filename
                data = z.read(name)
                assert item.date_time == (1980, 1, 1, 0, 0, 0)
                assert item.compress_type == zipfile.ZIP_DEFLATED
                for uid in (e.user_id, other):
                    assert uid.encode() not in data and uid.encode() not in first.read_bytes()
                if name in ext["files"]:
                    info = ext["files"][name]
                    assert info["sha256"] == hashlib.sha256(data).hexdigest()
                    assert info["bytes"] == len(data)
                    if name.endswith(".jsonl"):
                        assert info["rows"] == data.count(b"\n")
            loose, shared = _rows(z, "sources/index.jsonl")
            assert loose == {
                "id": "loose",
                "text": "",
                "complete": True,
                "text_sha256": hashlib.sha256(b"").hexdigest(),
                "metadata": {"owner_id": None, "user_id": None, "pack_id": PACK},
            }
            assert shared["id"] == "s1" and shared["text"] == "source text"
            assert shared["metadata"]["user_id"] is None
            assert "owner_id" not in shared["metadata"]
            z.extractall(tmp_path / "v1")
        nodes, edges, evidence, _, ingest = assembler._load_graph_data(tmp_path / "v1")
        assert not evidence
        assert [r["id"] for r in nodes] == ["a", "b", "fern", "s1"]
        assert [r["payload"] for r in ingest] == nodes + edges
        assert "id" not in nodes[0]["properties"] and "space" not in nodes[0]["properties"]
        assert nodes[2] == {
            "id": "fern",
            "space": "concept",
            "node_type": "Entity",
            "label": "고사리",
            "properties": original | {"owner_id": None},
            "evidence_refs": ["leaf"],
            "quality": {},
        }
        assert list(nodes[2]["properties"]) == list(original)
        assert edges[0]["relation"] == "cites" and edges[0]["from_id"] == "a"
        assert edges[0]["from_type"] == edges[0]["to_type"] == "Document"
        assert "owner_id" not in edges[0]["properties"]
        assert manifest["quality"] == assembler._quality_report(nodes, edges, [])["summary"]
        _registry(e, "UPDATE packs SET title='', description=NULL WHERE pack_id=:p", p=PACK)
        e.cfg.openai_embed_model = "https://example.invalid/toy"
        empty = tmp_path / "empty.zip"
        _run(e, empty)
        with zipfile.ZipFile(empty) as z:
            m = json.loads(z.read("manifest.json"))
            assert m["description"] is None and m["transfer"]["title"] == m["title"] == ""
            assert m["transfer"]["embedding"]["model"] is None


def test_differences(tmp_path, monkeypatch):
    """어긋난 행은 정본을 택하고 빠진 행과 함께 센다."""
    with store(tmp_path, monkeypatch) as e:
        g, d = e.graph._conn, e.docs._conn
        e.cross_edge("o1", "a")
        tag = json.dumps({"pack_id": PACK})
        for key in ("missing", "o2"):
            g.execute(
                "INSERT INTO graph_edges VALUES ('Document','b','links','Document',?,?)", (key, tag)
            )
        props = {"pack_id": PACK, "edge_id": "A", "owner_id": e.user_id, "degree": 7}
        g.execute(
            "INSERT INTO graph_edges VALUES ('Document','b','LINK','Document','a',?)",
            (json.dumps(props),),
        )
        g.commit()
        e.docs.upsert_node_doc("resource", "Entity", "a", {"pack_id": PACK, "name": "문서"})
        e.docs.upsert_node_doc("resource", "Entity", "lost", {"pack_id": PACK})
        e.docs.upsert_source("o1", "옛 행", {"source": PACK, "paths": ["/fern", "D:/leaf"]})
        e.docs.upsert_source("unmarked", "plain", {"pack_id": PACK})
        d.execute("DELETE FROM doc_nodes WHERE node_id='b'")
        d.execute("DELETE FROM doc_source_integrity WHERE source_id='unmarked'")
        d.execute("UPDATE doc_sources SET text='stale' WHERE source_id='s1'")
        d.execute(
            "UPDATE doc_source_integrity SET source_integrity=? WHERE source_id='o1'",
            (json.dumps({"version": 1, "state": "unknown"}),),
        )
        d.commit()
        path = tmp_path / "old.zip"
        result = _run(e, path)
        assert result["notes"] == dict.fromkeys(NOTES, 1)
        assert result["left_out"] == dict.fromkeys(LEFT, 1)
        with zipfile.ZipFile(path) as z:
            a, b, _ = _rows(z, "graph/nodes.jsonl")
            assert a["properties"] == {"pack_id": PACK, "name": "문서"}
            assert a["node_type"] == "Document"
            assert b["properties"] == {"title": "b", "pack_id": PACK, "owner_id": None}
            edge, _ = _rows(z, "graph/edges.jsonl")
            assert edge["relation"] == "LINK" and edge["id"] == "A"
            assert edge["properties"] == props | {"owner_id": None}
            old, stale, absent = _rows(z, "sources/index.jsonl")
            assert old["complete"] is False and old["metadata"]["source"] == PACK
            assert stale["complete"] is absent["complete"] is None
            assert stale["text_sha256"] == hashlib.sha256(b"stale").hexdigest()


@pytest.mark.parametrize("layout", SQLITE)
def test_snapshot(tmp_path, monkeypatch, layout):
    """고정 직후 두 번째 연결로 그래프, 문서와 등록부를 바꾼다."""
    with store(tmp_path, monkeypatch, layout) as e:
        path = tmp_path / "before.zip"
        original = export._archive

        def change(*args):
            assert held_write_lock_dir() is None
            with write_lock():
                for role, sql in (
                    ("graph", "DELETE FROM graph_nodes WHERE node_id='a'"),
                    ("doc", "UPDATE doc_sources SET text='later'"),
                    ("registry", "UPDATE packs SET title='later'"),
                ):
                    with closing(sqlite3.connect(e._base.paths[role], isolation_level=None)) as db:
                        db.execute(sql)
            return original(*args)

        monkeypatch.setattr(export, "_archive", change)
        assert _run(e, path)["nodes"] == 3
        with zipfile.ZipFile(path) as z:
            assert json.loads(z.read("manifest.json"))["title"] != "later"
            assert _rows(z, "sources/index.jsonl")[0]["text"] == "source text"
        monkeypatch.setattr(export, "_archive", original)
        assert _run(e, tmp_path / "after.zip")["nodes"] == 2


def test_refusals(tmp_path, monkeypatch):
    """거부와 중단 뒤에는 원래 있던 파일만 남는다."""
    with store(tmp_path, monkeypatch) as e:
        path = tmp_path / "refused.zip"

        def refused(reason, name=PACK):
            with pytest.raises(AdminError) as caught:
                _run(e, path, name)
            assert caught.value.error == reason
            assert not path.exists()
            return caught.value.payload()

        path.write_bytes(b"keep")
        with pytest.raises(AdminError, match="output_exists"):
            _run(e, path)
        assert path.read_bytes() == b"keep"
        path.unlink()
        for key in ("MAX_LINE", "MAX_FILE", "MAX_TOTAL"):
            with monkeypatch.context() as scoped:
                scoped.setattr(export, key, 8)
                assert refused("archive_limit")["detail"] == "graph/nodes.jsonl"
        with monkeypatch.context() as scoped:

            def cancel(*args):
                raise KeyboardInterrupt

            scoped.setattr(export, "_write", cancel)
            with pytest.raises(KeyboardInterrupt):
                _run(e, path)
            assert not path.exists()
        private = create_user(e.sql, "private")
        _registry(e, "UPDATE packs SET owner_id=:uid WHERE pack_id=:p", uid=private, p=PACK)
        assert refused("pack_not_found") == refused("pack_not_found", "missing")
        _registry(
            e, "UPDATE packs SET visibility='public', status='creating' WHERE pack_id=:p", p=PACK
        )
        refused("pack_not_found")
        _registry(e, "UPDATE packs SET status='ready'")
        assert _run(e, tmp_path / "public.zip")["nodes"] == 3
        g = e.graph._conn
        g.execute("CREATE TABLE logical_targets(pack_id TEXT)")
        g.execute("INSERT INTO logical_targets VALUES (?)", (PACK,))
        g.commit()
        refused("versioned_pack")
        _registry(e, "UPDATE users SET disabled=1 WHERE is_local")
        refused("local_principal_disabled")
        _registry(e, "UPDATE users SET is_local=0 WHERE is_local")
        refused("local_principal_required")


def test_duplicate_and_rollback(tmp_path, monkeypatch):
    """중복 id는 거부한다. 중복을 없앤 뒤 롤백 저널 방식의 파일도 내보낸다."""
    with store(tmp_path, monkeypatch) as e:
        g = e.graph._conn
        g.execute("ALTER TABLE graph_nodes RENAME TO old_nodes")
        g.execute("CREATE TABLE graph_nodes AS SELECT * FROM old_nodes")
        g.execute("INSERT INTO graph_nodes SELECT * FROM old_nodes WHERE node_id='a'")
        g.commit()
        path = tmp_path / "old.zip"
        with pytest.raises(AdminError, match="duplicate_id"):
            _run(e, path)
        assert not path.exists()
        g.execute("DROP TABLE graph_nodes")
        g.execute("ALTER TABLE old_nodes RENAME TO graph_nodes")
        g.commit()
        e.graph.close()
        with closing(sqlite3.connect(e._base.paths["graph"])) as db:
            assert db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        assert _run(e, path)["nodes"] == 3
        with zipfile.ZipFile(path) as z:
            assert len(_rows(z, "graph/edges.jsonl")) == 1


def test_single_rollback(tmp_path, monkeypatch):
    """복원한 단일 파일의 저널 방식을 바꾸지 않고 읽는다."""
    with store(tmp_path, monkeypatch, "single") as e:
        cfg = e.cfg
    with closing(sqlite3.connect(cfg.single_sqlite_file)) as db:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        result = export.export_pack(cfg, PACK, tmp_path / "restored.zip")
        assert result["nodes"] == 3
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_cli(tmp_path, monkeypatch):
    """표준 출력에는 JSON 한 줄만 쓰고 오류와 로그에서 입력값을 감춘다."""
    from opencrab.cli import main

    with store(tmp_path, monkeypatch) as e:
        path = tmp_path / "private-name.zip"
        monkeypatch.setattr("opencrab.config.get_settings", lambda: e.cfg)

        def invoke(name, dest, code):
            r = CliRunner().invoke(main, ["packs", "export", name, "-o", str(dest)])
            assert r.exit_code == code, (r.stdout, r.exception)
            assert len(r.stdout.splitlines()) == 1
            assert e.user_id not in r.stderr and "source text" not in r.stderr
            assert str(path) not in r.output and "absent-pack" not in r.output
            return json.loads(r.stdout)

        assert invoke(PACK, path, 0)["status"] == "ok"
        assert invoke(PACK, path, 1)["error"] == "output_exists"
        assert invoke("absent-pack", path, 1)["error"] == "pack_not_found"
        assert invoke(PACK, tmp_path / "missing" / path.name, 1) == {
            "error": "io_error",
            "detail": "ENOENT",
        }

        def fail(*args):
            raise ValueError("absent-pack")

        monkeypatch.setattr(export, "_open", fail)
        expected = {"error": "snapshot_unavailable", "detail": "ValueError"}
        assert invoke(PACK, path, 1) == expected
        monkeypatch.setattr("opencrab.config.get_settings", fail)
        assert invoke(PACK, path, 1) == expected

        def denied():
            raise PermissionError(errno.EACCES, "absent-pack", str(path))

        monkeypatch.setattr("opencrab.config.get_settings", denied)
        assert invoke(PACK, path, 1) == {"error": "snapshot_unavailable", "detail": "EACCES"}


def test_io_detail(tmp_path, monkeypatch):
    """실패한 ZIP을 지운다. 예외 문장과 파일명은 공개하지 않는다."""
    with store(tmp_path, monkeypatch) as e:
        path = tmp_path / "failed.zip"
        for failure, detail in (
            (OSError(errno.ENOSPC, "private", str(path)), "ENOSPC"),
            (RuntimeError(str(path)), "RuntimeError"),
        ):

            def fail(*args):
                raise failure

            monkeypatch.setattr(export, "_write", fail)
            with pytest.raises(AdminError) as caught:
                _run(e, path)
            assert caught.value.payload() == {"error": "io_error", "detail": detail}
            assert not path.exists()


def test_memory(tmp_path, monkeypatch):
    """원문 본문을 늘려도 파이썬이 전체 행을 쌓지 않는다."""
    with store(tmp_path, monkeypatch) as e:

        def peak(n):
            db = e.docs._conn
            db.executemany(
                "INSERT INTO doc_sources VALUES (?,?,?,CURRENT_TIMESTAMP)",
                ((f"body-{n}-{i}", "a" * 4096, json.dumps({"pack_id": PACK})) for i in range(n)),
            )
            db.commit()
            tracemalloc.start()
            try:
                assert _run(e, tmp_path / f"{n}.zip")["sources"] >= n
                return tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()

        small = peak(16)
        assert peak(512) < small + 512 * 1024


@pytest.mark.parametrize("layout", SQLITE)
def test_replay(tmp_path, monkeypatch, layout):
    """두 폴더에서 add_node가 만든 그래프와 문서의 모든 키와 값을 대조한다."""

    def stored(e):
        return [
            [
                tuple(row)
                for row in db._conn.execute(
                    f"SELECT node_id,{space},node_type,properties FROM {table} "
                    "WHERE node_id IN ('fern', 'oak') ORDER BY node_id"
                )
            ]
            for db, table, space in (
                (e.graph, "graph_nodes", "space_id"),
                (e.docs, "doc_nodes", "space"),
            )
        ]

    path = tmp_path / "trees.zip"
    with store(tmp_path, monkeypatch, layout) as e:
        _node(e, "fern", {"name": "fern", "id": "fern", "space": "concept", "entity_type": "other"})
        _node(e, "oak", {"name": "oak", "entity_type": "other"})
        expected = stored(e)
        assert all(len(rows) == 2 for rows in expected)
        _run(e, path)
    other = tmp_path / "other"
    other.mkdir()
    with store(other, monkeypatch, layout) as e, zipfile.ZipFile(path) as z:
        for node in _rows(z, "graph/nodes.jsonl"):
            if node["node_type"] == "Entity":
                _node(e, node["id"], node["properties"])
        assert stored(e) == expected


@pytest.mark.parametrize("layout", SQLITE)
def test_read_only(tmp_path, monkeypatch, layout):
    """모든 연결은 읽기 전용이다. 등록과 첫 읽기만 다섯 파일의 잠금 안에서 한다."""
    with store(tmp_path, monkeypatch, layout) as e, monkeypatch.context() as scoped:
        connect = sqlite3.connect
        calls = []

        def observe(uri, /, **kwargs):
            assert uri.endswith("?mode=ro") and kwargs["uri"]
            assert "billing.db" not in uri and "vectors.db" not in uri
            db = connect(uri, **kwargs)
            db.set_trace_callback(lambda sql: calls.append((sql, held_write_lock_dir())))
            return db

        scoped.setattr(sqlite3, "connect", observe)
        _run(e, tmp_path / "read.zip")
        assert sum(sql == "BEGIN" for sql, _ in calls) == (1 if layout == "single" else 3)
        assert all(sql.startswith(("SELECT", "PRAGMA", "BEGIN", "ROLLBACK")) for sql, _ in calls)
        if layout == "single":
            assert all(not held for _, held in calls)
        else:
            assert sum(bool(held) and "FROM sqlite_master" in sql for sql, held in calls) >= 2
            assert any(held and "FROM packs" in sql for sql, held in calls)
            assert not any(held and "FROM graph_nodes" in sql for sql, held in calls)


def test_exact_limits(tmp_path, monkeypatch):
    """한도에 딱 맞으면 쓴다. LF와 manifest도 크기에 넣는다."""
    with store(tmp_path, monkeypatch) as e:
        instant = assembler.datetime.now(assembler.UTC)
        monkeypatch.setattr(assembler, "datetime", SimpleNamespace(now=lambda zone: instant))
        path = tmp_path / "base.zip"
        _run(e, path)
        with zipfile.ZipFile(path) as z:
            total = sum(info.file_size for info in z.infolist())
            longest = max(
                len(line)
                for name in z.namelist()
                if name.endswith(".jsonl")
                for line in z.open(name)
            )
            largest = max(info.file_size for info in z.infolist())
        monkeypatch.setattr(export, "MAX_LINE", longest)
        monkeypatch.setattr(export, "MAX_FILE", largest)
        monkeypatch.setattr(export, "MAX_TOTAL", total)
        _run(e, tmp_path / "exact.zip")
        for limit, value in (("MAX_LINE", longest), ("MAX_TOTAL", total), ("MAX_FILE", largest)):
            with monkeypatch.context() as scoped:
                scoped.setattr(export, limit, value - 1)
                refused = tmp_path / "long.zip"
                with pytest.raises(AdminError, match="archive_limit") as caught:
                    _run(e, refused)
                if limit == "MAX_TOTAL":
                    assert caught.value.detail == "manifest.json"
                assert not refused.exists()


@pytest.mark.parametrize("layout", ["single", pytest.param("pg", marks=needs_pg)])
def test_owner_type_and_incoming(tmp_path, monkeypatch, layout):
    """수와 글을 구별한다. 두 끝이 닿는 외부 엣지도 한 번만 센다."""
    with store(tmp_path, monkeypatch, layout) as e:
        assert create_pack(e.sql, e.user_id, "5") == "5"
        tag = "CAST(:tag AS jsonb)" if layout == "pg" else ":tag"
        for key, owner in (("leaf", "5"), ("bud", "5"), ("other", 5)):
            props = json.dumps({"pack_id": owner})
            _registry(
                e,
                f"INSERT INTO graph_nodes VALUES ('Document',:k,'resource',{tag})",
                k=key,
                tag=props,
            )
            _registry(
                e,
                f"INSERT INTO doc_nodes VALUES ('resource',:k,'Document',{tag},CURRENT_TIMESTAMP)",
                k=key,
                tag=props,
            )
        for a, rel, b, owner in (
            ("leaf", "links", "bud", "5"),
            ("leaf", "links", "other", "5"),
            ("leaf", "cites", "bud", 5),
            ("bud", "links", "bud", "outside"),
            ("other", "links", "leaf", "outside"),
            ("bud", "cites", "other", "outside"),
        ):
            _registry(
                e,
                f"INSERT INTO graph_edges VALUES ('Document',:a,:r,'Document',:b,{tag})",
                a=a,
                r=rel,
                b=b,
                tag=json.dumps({"pack_id": owner}),
            )
        path = tmp_path / "number.zip"
        result = _run(e, path, "5")
        assert result["nodes"] == 2 and result["edges"] == 1
        assert result["left_out"] == dict.fromkeys(LEFT, 0) | {
            "incoming_from_other_packs": 4,
            "edges_to_other_packs": 1,
        }
        with zipfile.ZipFile(path) as z:
            assert json.loads(z.read("quality/report.json"))["counts"]["orphan_nodes"] == 0


def test_indexed_reads(tmp_path, monkeypatch):
    """단일 파일에서 실제로 실행한 모든 SELECT의 계획을 확인한다."""
    with store(tmp_path, monkeypatch, "single") as e:
        path = e.cfg.single_sqlite_file
        with closing(sqlite3.connect(path)) as db:
            tag = json.dumps({"pack_id": OTHER})
            for i in range(600):
                key = f"other-{i}"
                db.execute("INSERT INTO graph_nodes VALUES ('Document',?,'resource',?)", (key, tag))
                db.execute(
                    "INSERT INTO graph_edges VALUES ('Document',?,'links','Document','o1',?)",
                    (key, tag),
                )
                db.execute(
                    "INSERT INTO doc_nodes VALUES ('resource',?,'Document',?,CURRENT_TIMESTAMP)",
                    (key, tag),
                )
                db.execute(
                    "INSERT INTO doc_sources VALUES (?,'leaf',?,CURRENT_TIMESTAMP)", (key, tag)
                )
            db.commit()

            statements = []
            connect = sqlite3.connect

            def trace(*args, **kwargs):
                conn = connect(*args, **kwargs)
                conn.set_trace_callback(statements.append)
                return conn

            monkeypatch.setattr(sqlite3, "connect", trace)
            assert _run(e, tmp_path / "small.zip")["nodes"] == 3
            tables = {"graph_nodes", "graph_edges", "doc_nodes", "doc_sources"}
            seen = set()
            for sql in statements:
                if not sql.lstrip().upper().startswith("SELECT"):
                    continue
                plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql)]
                names = tables.copy()
                for table, alias in re.findall(
                    r"\b(?:FROM|JOIN)\s+(\w+)\s+(?:AS\s+)?(\w+)", sql, re.I
                ):
                    if table in tables:
                        seen.add(table)
                        names.add(alias)
                for step in plan:
                    scan = re.match(r"SCAN (?:TABLE )?(\w+)", step)
                    assert not scan or scan[1] not in names, plan
            assert seen == tables
