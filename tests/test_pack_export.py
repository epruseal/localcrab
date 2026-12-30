"""팩을 읽은 시점, ZIP 행, 공개 범위와 실패 뒤의 파일을 확인한다."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tracemalloc
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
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
from tests._pack_dates_env import DatesEnv, store_edge
from tests._version_env import OTHER, PACK
from tests._version_pg_env import PG_URL
from tests.test_single_file_store import _binding_parts

needs_pg = pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
SQLITE = ["single", "five"]
LAYOUTS = [*SQLITE, pytest.param("pg", marks=needs_pg)]
LEFT = {
    "rows_unreadable",
    "documents_without_node",
    "edges_to_other_packs",
    "edges_without_node",
    "incoming_from_other_packs",
}
NOTES = {
    "documents_unreadable",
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
        assert result["notes"] == dict.fromkeys(NOTES, 1) | {"documents_unreadable": 0}
        assert result["left_out"] == dict.fromkeys(LEFT, 1) | {"rows_unreadable": 0}
        with zipfile.ZipFile(path) as z:
            a, b, _ = _rows(z, "graph/nodes.jsonl")
            assert a["properties"] == {"pack_id": PACK, "name": "문서"}
            assert a["node_type"] == "Document"
            assert b["properties"] == {"title": "b", "pack_id": PACK, "owner_id": None}
            _, edge = _rows(z, "graph/edges.jsonl")
            assert edge["relation"] == "LINK" and edge["id"] == "edge:1:b4:LINKa"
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


def test_legacy_and_rollback(tmp_path, monkeypatch):
    """복합 키를 쓰는 그래프는 거부한다. 현행 키를 쓰는 롤백 저널은 읽는다."""
    from opencrab.cli import main

    with store(tmp_path, monkeypatch) as e:
        g = e.graph._conn
        g.executescript("""
            ALTER TABLE graph_nodes RENAME TO old_nodes;
            ALTER TABLE graph_edges RENAME TO old_edges;
            CREATE TABLE graph_nodes(node_type TEXT NOT NULL, node_id TEXT NOT NULL,
                space_id TEXT, properties TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY(node_type,node_id));
            CREATE TABLE graph_edges(from_type TEXT NOT NULL, from_id TEXT NOT NULL,
                relation TEXT NOT NULL, to_type TEXT NOT NULL, to_id TEXT NOT NULL,
                properties TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY(from_type,from_id,relation,to_type,to_id));
            INSERT INTO graph_nodes SELECT * FROM old_nodes;
            INSERT INTO graph_edges SELECT * FROM old_edges;
            INSERT INTO graph_nodes VALUES ('Entity','a','concept','{"pack_id":"p2"}');
        """)
        path = tmp_path / "old.zip"
        monkeypatch.setattr("opencrab.config.get_settings", lambda: e.cfg)
        result = CliRunner().invoke(main, ["packs", "export", PACK, "-o", str(path)])
        assert result.exit_code == 1 and not path.exists()
        assert json.loads(result.stdout) == {
            "error": "legacy_graph_layout",
            "detail": "Migrate the graph first (docs/migrations.md section 2, or section 5 for single.db).",
        }
        for table in ("nodes", "edges"):
            g.execute(f"DROP TABLE graph_{table}")
            g.execute(f"ALTER TABLE old_{table} RENAME TO graph_{table}")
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
        assert invoke(PACK, path, 1) == {"error": "io_error", "detail": "EACCES"}


def test_io_detail(tmp_path, monkeypatch):
    """실패한 ZIP을 지운다. 예외 문장과 파일명은 공개하지 않는다."""
    with store(tmp_path, monkeypatch) as e:
        path = tmp_path / "failed.zip"
        for failure, reason, detail in (
            (OSError(errno.ENOSPC, "private", str(path)), "io_error", "ENOSPC"),
            (sqlite3.OperationalError(str(path)), "snapshot_unavailable", "OperationalError"),
        ):

            def fail(*args):
                raise failure

            monkeypatch.setattr(export, "_write", fail)
            with pytest.raises(AdminError) as caught:
                _run(e, path)
            assert caught.value.payload() == {"error": reason, "detail": detail}
            assert not path.exists() and not _pending(path)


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
        assert sum(sql == "BEGIN" for sql, _ in calls) == (1 if layout == "single" else 4)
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
    """수와 글을 구별한다. 두 끝이 닿는 외부 엣지도, 속성이 객체가 아닌 엣지도 한 번만 센다."""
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
        for a, b, tag_value in (("leaf", "bud", "[1]"), ("other", "leaf", "3"), ("other", "other", "[2]")):
            _registry(
                e,
                f"INSERT INTO graph_edges VALUES ('Document',:a,'reads','Document',:b,{tag})",
                a=a,
                b=b,
                tag=tag_value,
            )
        path = tmp_path / "number.zip"
        result = _run(e, path, "5")
        assert result["nodes"] == 2 and result["edges"] == 1
        assert result["left_out"] == dict.fromkeys(LEFT, 0) | {
            "incoming_from_other_packs": 4,
            "edges_to_other_packs": 1,
            "rows_unreadable": 2,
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


@pytest.mark.parametrize("layout", LAYOUTS)
def test_display_and_privacy(tmp_path, monkeypatch, layout):
    """표시용 값은 형을 확인한다. 관리 키와 옛 포크의 출처는 호환 파일에서도 가린다."""
    with store(tmp_path, monkeypatch, layout) as e:
        tag = {"pack_id": PACK, "owner_id": e.user_id, "user_id": create_user(e.sql, "peer")}
        props = {
            "a": {
                "created_by": "localcrab-mcp:pack_fork",
                "forked_from": "hidden-origin",
                "evidence_refs": 3,
                "quality": True,
            },
            "b": {"evidence_refs": [], "evidence_ids": ["leaf"], "forked_from": "ordinary"},
        }
        for key, extra in props.items():
            e.raw(lambda: e.docs.upsert_node_doc("resource", "Document", key, tag | extra))
        for rel, refs in (("links", True), ("names", {"leaf": 3}), ("reads", "leaf")):
            store_edge(
                e,
                ("Document", "a"),
                rel,
                ("Document", "b"),
                tag | {"evidence_ids": refs, "confidence": refs},
            )
        e.raw(
            lambda: e.docs.upsert_source(
                "outside",
                "foreign-body",
                {
                    "source": PACK,
                    "pack_id": OTHER,
                },
            ),
            pack=OTHER,
        )
        path = tmp_path / "display.zip"
        # 다른 팩의 원문은 `source`에 이 팩의 이름이 있어도 이 팩의 행이 아니다.
        assert _run(e, path)["left_out"]["rows_unreadable"] == 0
        with zipfile.ZipFile(path) as z:
            payload = b"".join(z.read(name) for name in z.namelist())
            for value in (e.user_id, tag["user_id"], "hidden-origin", "foreign-body"):
                assert value.encode() not in payload
            a, b, _ = _rows(z, "graph/nodes.jsonl")
            assert a["properties"]["evidence_refs"] == 3 and a["properties"]["quality"] is True
            assert a["evidence_refs"] == [] and a["quality"] == {}
            assert b["evidence_refs"] == ["leaf"] and b["properties"]["forked_from"] == "ordinary"
            _, *edges = _rows(z, "graph/edges.jsonl")
            assert [r["properties"]["evidence_ids"] for r in edges] == [True, {"leaf": 3}, "leaf"]
            for row in [a, b, *edges]:
                assert row["properties"]["user_id"] is row["properties"]["owner_id"] is None
            assert all(r["evidence_refs"] == [] and r["confidence"] is None for r in edges)
            assert json.loads(z.read("quality/report.json"))["counts"]["missing_evidence_refs"] == 1


@pytest.mark.parametrize("layout", SQLITE)
def test_bad_rows(tmp_path, monkeypatch, layout):
    """중복 키와 유한하지 않은 수는 걸러 낸다. 짝 없는 서로게이트는 보존한다."""
    from opencrab.common.graph_identity import parse_properties_object

    with store(tmp_path, monkeypatch, layout) as e:
        duplicate = '{"pack_id":"p1","pack_id":"p2","title":"private-node"}'
        bad = '{"pack_id":"p1","bad":1e999}'
        escaped = r'{"pack_id":"p1","name":"\ud800","\udc00":["\ud800"]}'
        with pytest.raises(ValueError):
            parse_properties_object(escaped)
        with closing(sqlite3.connect(e._base.paths["graph"])) as db:
            db.execute("UPDATE graph_nodes SET properties=? WHERE node_id='a'", (duplicate,))
            db.execute("UPDATE graph_nodes SET properties=? WHERE node_id='s1'", (escaped,))
            db.execute(
                "INSERT INTO graph_edges VALUES ('Document','b','r','Document','s1',?)", (bad,)
            )
            db.commit()
        with closing(sqlite3.connect(e._base.paths["doc"])) as db:
            db.execute("UPDATE doc_nodes SET properties=? WHERE node_id='s1'", (escaped,))
            db.execute(
                "UPDATE doc_nodes SET properties=? WHERE node_id='b'",
                ('{"pack_id":"p1","title":"private-doc","title":"bad"}',),
            )
            db.execute(
                "UPDATE doc_sources SET metadata=?,text='private-source' WHERE source_id='s1'",
                ('{"pack_id":"p2","source":"p1","pack_id":"p1"}',),
            )
            db.execute(
                "INSERT INTO doc_sources VALUES ('empty','',?,CURRENT_TIMESTAMP)", (escaped,)
            )
            db.commit()
        path = tmp_path / "broken.zip"
        result = _run(e, path)
        assert result["left_out"] == dict.fromkeys(LEFT, 0) | {
            "rows_unreadable": 3,
            "edges_without_node": 1,
        }
        assert result["notes"] == dict.fromkeys(NOTES, 0) | {"documents_unreadable": 1}
        with zipfile.ZipFile(path) as z:
            assert b"private-" not in b"".join(z.read(name) for name in z.namelist())
            b, s = _rows(z, "graph/nodes.jsonl")
            assert b["properties"]["title"] == "b"
            assert s["properties"] == json.loads(escaped)
            assert _rows(z, "sources/index.jsonl")[0]["metadata"] == json.loads(escaped)
            assert _rows(z, "graph/edges.jsonl") == []
            assert [r["payload"] for r in _rows(z, "neo4j/opencrab_ingest.jsonl")] == [b, s]
            assert json.loads(z.read("quality/report.json"))["counts"]["orphan_nodes"] == 2


def test_unindexed(tmp_path, monkeypatch):
    """팩 색인이 없고 다른 팩의 행이 깨져도 같은 파일을 만든다."""
    with store(tmp_path, monkeypatch, "single") as e:

        def read(name):
            path = tmp_path / name
            result = _run(e, path)
            with zipfile.ZipFile(path) as z:
                return (
                    result["left_out"],
                    result["notes"],
                    json.loads(z.read("manifest.json"))["transfer"]["files"],
                )

        expected = read("before.zip")
        with closing(sqlite3.connect(e.cfg.single_sqlite_file)) as db:
            for table in ("graph_nodes", "graph_edges", "doc_nodes", "doc_sources"):
                indexes = db.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=? "
                    "AND lower(sql) LIKE '%json_%'",
                    (table,),
                ).fetchall()
                for (name,) in indexes:
                    db.execute(f'DROP INDEX "{name}"')
            db.execute("UPDATE graph_nodes SET properties='bad' WHERE node_id='o1'")
            db.execute("UPDATE doc_nodes SET properties='bad' WHERE node_id='o1'")
            db.execute("INSERT INTO graph_edges VALUES ('Document','o1','r','Document','a','bad')")
            db.execute("INSERT INTO doc_sources VALUES ('bad','outside','bad',CURRENT_TIMESTAMP)")
            db.commit()
        left, *rest = read("after.zip")
        assert rest == list(expected[1:])
        # 깨진 엣지가 이 팩의 노드에 닿아 있다.
        assert left == expected[0] | {"rows_unreadable": expected[0]["rows_unreadable"] + 1}


def test_registry_change(tmp_path, monkeypatch):
    """다섯 파일에서 첫 인가 뒤에 등록부가 바뀌면 출력을 남기지 않는다."""
    with store(tmp_path, monkeypatch) as e:
        original = export._open

        def change(path):
            if path.name == "graph.db":
                assert held_write_lock_dir()
                _registry(e, "UPDATE packs SET visibility='public-read' WHERE pack_id=:p", p=PACK)
            return original(path)

        monkeypatch.setattr(export, "_open", change)
        path = tmp_path / "changed.zip"
        with pytest.raises(AdminError, match="snapshot_unavailable"):
            _run(e, path)
        assert not path.exists()


def test_sigterm(tmp_path, monkeypatch):
    """SIGTERM을 받으면 파일을 지우고 처리기를 복구한다. JSON은 쓰지 않는다."""
    from opencrab.cli import main

    with store(tmp_path, monkeypatch) as e:
        path = tmp_path / "interrupted.zip"

        def interrupt(*args):
            assert not path.exists() and _pending(path)
            signal.raise_signal(signal.SIGTERM)

        monkeypatch.setattr("opencrab.config.get_settings", lambda: e.cfg)
        monkeypatch.setattr(export, "_write", interrupt)
        previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            result = CliRunner().invoke(main, ["packs", "export", PACK, "-o", str(path)])
            assert result.exit_code == 143 and result.stdout == ""
            assert not path.exists() and not _pending(path)
            assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
        finally:
            signal.signal(signal.SIGTERM, previous)


@pytest.mark.parametrize(("point", "swap"), [("exists", False), ("created", False), ("created", True)])
@pytest.mark.parametrize(("number", "code"), [(signal.SIGINT, 1), (signal.SIGTERM, 143)])
def test_interrupted_creation(tmp_path, monkeypatch, number, code, point, swap):
    """파일을 만드는 동안 첫 중단 신호가 와도 이 실행이 만든 파일만 지운다."""
    from opencrab.cli import main

    with store(tmp_path, monkeypatch) as e:
        path, other = tmp_path / "stopped.zip", tmp_path / "other"
        other.write_bytes(b"keep")
        if point == "exists":
            os.replace(other, path)
        create, stat = os.open, os.fstat
        made, sent = {}, []

        def stop(now):
            if now == point:
                sent.append(now)
                if swap:
                    os.replace(other, path)
                signal.raise_signal(number)

        lstat = type(path).lstat

        def checking(target):
            if target == path:
                stop("exists")
            return lstat(target)

        def opening(target, *args, **kw):
            if not _is_pending(target, path):
                return create(target, *args, **kw)
            fd = create(target, *args, **kw)
            made[fd] = stat(fd)
            stop("created")
            return fd

        monkeypatch.setattr("opencrab.config.get_settings", lambda: e.cfg)
        command = ["packs", "export", PACK, "-o", str(path)]
        handlers = {signal.SIGINT: signal.default_int_handler, signal.SIGTERM: signal.SIG_IGN}
        previous = {n: signal.signal(n, h) for n, h in handlers.items()}
        try:
            with monkeypatch.context() as scoped:
                scoped.setattr(os, "open", opening)
                scoped.setattr(type(path), "lstat", checking)
                result = CliRunner().invoke(main, command)
            assert sent == [point]
            assert (result.exit_code, result.stdout) == (code, "")
            assert {n: signal.getsignal(n) for n in handlers} == handlers
        finally:
            for n, h in previous.items():
                signal.signal(n, h)
        if swap or point == "exists":
            assert path.read_bytes() == b"keep"
            path.unlink()
        assert not path.exists() and not _pending(path)
        for fd, info in made.items():
            with suppress(OSError):
                assert not os.path.samestat(stat(fd), info)
        result = CliRunner().invoke(main, command)
        assert result.exit_code == 0 and json.loads(result.stdout)["nodes"] == 3
        with zipfile.ZipFile(path) as z:
            assert z.testzip() is None and len(_rows(z, "graph/nodes.jsonl")) == 3


@contextmanager
def _handlers(interrupt, terminate):
    """두 신호의 처리기를 바꾼다. 확인이 끝나면 되돌린다."""
    wanted = {signal.SIGINT: interrupt, signal.SIGTERM: terminate}
    previous = {n: signal.signal(n, h) for n, h in wanted.items()}
    try:
        yield
        assert {n: signal.getsignal(n) for n in wanted} == wanted
    finally:
        for n, h in previous.items():
            signal.signal(n, h)


def _terminate(*args):
    raise SystemExit(143)


def test_delay_stop():
    """미룬 신호는 온 차례대로 원래 처리기에 간다. 무시하던 신호가 다른 신호를 가리지 않는다."""
    both, seen = (signal.SIGINT, signal.SIGTERM), []

    def note(number, _):
        seen.append(number)

    with _handlers(note, note), export._delay_stop():
        for n in both:
            signal.raise_signal(n)
        assert seen == []
    assert seen == list(both)
    with _handlers(signal.SIG_IGN, _terminate), pytest.raises(SystemExit):
        with export._delay_stop():
            for n in both:
                signal.raise_signal(n)
            seen.append("registered")
    assert seen[2:] == ["registered"]
    # 구간 안의 오류보다 중단이 먼저다.
    with _handlers(signal.default_int_handler, _terminate), pytest.raises(KeyboardInterrupt):
        with export._delay_stop():
            signal.raise_signal(signal.SIGINT)
            raise AdminError("output_exists")


@pytest.mark.parametrize("waiting", [False, True])
@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize("call", range(1, 5))
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_delay_stop_change(monkeypatch, number, call, moment, waiting):
    """처리기를 바꾸거나 되돌리는 도중에 신호가 와도 멈추고, 다음 신호도 원래 처리기에 간다."""
    change, send, calls, sent = signal.signal, signal.raise_signal, [], []
    stops = {signal.SIGINT: KeyboardInterrupt, signal.SIGTERM: SystemExit}

    def changing(n, handler):
        calls.append(n)
        now = len(calls) == call
        if now and moment == "before":
            send(number)
        previous = change(n, handler)
        if now and moment == "after":
            send(number)
        return previous

    def resending(n):
        sent.append(n)
        assert len(sent) < 9, "미룬 신호를 끝없이 다시 보낸다"
        send(n)

    with _handlers(signal.default_int_handler, _terminate):
        with monkeypatch.context() as scoped:
            scoped.setattr(signal, "signal", changing)
            scoped.setattr(signal, "raise_signal", resending)
            with pytest.raises(tuple(stops.values())) as caught:
                with export._delay_stop():
                    if waiting:
                        send(signal.SIGTERM)
        assert caught.type is stops[number] or waiting
        if call < 3 or moment == "after":  # 되돌리는 호출이 끊긴 때만 처리기가 다음 신호까지 남는다.
            assert signal.getsignal(signal.SIGTERM) is _terminate
            assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
        for n, stop in stops.items():
            with pytest.raises(stop):
                send(n)


def test_two_stops(tmp_path, monkeypatch):
    """미룬 SIGTERM이 있을 때 처리기를 되돌리는 도중에 SIGINT가 와도 끝나고 파일을 지운다."""
    from opencrab.cli import main

    with store(tmp_path, monkeypatch) as e:
        path, sent = tmp_path / "twice.zip", []
        create, change, send = os.open, signal.signal, signal.raise_signal

        def opening(target, *args, **kw):
            fd = create(target, *args, **kw)
            if _is_pending(target, path):
                sent.append(signal.SIGTERM)
                send(signal.SIGTERM)
            return fd

        def changing(n, handler):
            back = signal.getsignal(signal.SIGINT) is signal.default_int_handler
            if len(sent) == 1 and n == signal.SIGTERM and back:
                sent.append(signal.SIGINT)
                send(signal.SIGINT)
            return change(n, handler)

        def resending(n):
            sent.append(n)
            assert len(sent) < 9, "미룬 신호를 끝없이 다시 보낸다"
            send(n)

        monkeypatch.setattr("opencrab.config.get_settings", lambda: e.cfg)
        with _handlers(signal.default_int_handler, signal.SIG_IGN), monkeypatch.context() as scoped:
            scoped.setattr(os, "open", opening)
            scoped.setattr(signal, "signal", changing)
            scoped.setattr(signal, "raise_signal", resending)
            result = CliRunner().invoke(main, ["packs", "export", PACK, "-o", str(path)])
        assert sent[:2] == [signal.SIGTERM, signal.SIGINT]
        assert (result.exit_code, result.stdout) == (143, "")
        assert not path.exists() and not _pending(path)
        assert _run(e, path)["nodes"] == 3


@pytest.mark.parametrize("cause", [signal.SIGINT, signal.SIGTERM, None])
def test_open_member(tmp_path, monkeypatch, cause):
    """ZIP 항목을 연 직후에 멈추면 닫기 오류가 중단을 덮지 않는다. 중단이 없으면 오류로 끝난다."""
    from opencrab.cli import main

    with store(tmp_path, monkeypatch) as e:
        path, opening = tmp_path / "member.zip", zipfile.ZipFile.open

        def stop(*args, **kw):
            member = opening(*args, **kw)
            if cause is None:
                raise ValueError("private")
            signal.raise_signal(cause)
            return member

        monkeypatch.setattr("opencrab.config.get_settings", lambda: e.cfg)
        monkeypatch.setattr(logging.getLogger(export.__name__), "propagate", False)
        with monkeypatch.context() as scoped, _handlers(signal.default_int_handler, signal.SIG_IGN):
            scoped.setattr(zipfile.ZipFile, "open", stop)
            result = CliRunner().invoke(main, ["packs", "export", PACK, "-o", str(path)])
        phases = [json.loads(x)["phase"] for x in result.stderr.splitlines() if x.startswith("{")]
        assert phases[-1] == ("cancelled" if cause else "failed")
        if cause is None:
            assert result.exit_code == 1
            assert json.loads(result.stdout) == {"error": "snapshot_unavailable", "detail": "ValueError"}
        else:
            assert (result.exit_code, result.stdout) == ({signal.SIGINT: 1, signal.SIGTERM: 143}[cause], "")
        assert not path.exists() and not _pending(path)
        assert _run(e, path)["nodes"] == 3


def test_export_in_thread(tmp_path, monkeypatch):
    """처리기를 바꿀 수 없는 스레드에서도 내보낸다."""
    with store(tmp_path, monkeypatch) as e, ThreadPoolExecutor(1) as pool:
        assert pool.submit(_run, e, tmp_path / "thread.zip").result()["nodes"] == 3


@pytest.mark.parametrize("layout", LAYOUTS)
def test_edge_ids(tmp_path, monkeypatch, layout):
    """속성의 id가 서로 겹치거나 다른 엣지의 id와 같아도 원래 값을 보존한다."""
    with store(tmp_path, monkeypatch, layout) as e:
        stored = {
            "first": {"id": "same"},
            "last": {"edge_id": "same"},
            "other": {"uuid": "edge:1:a5:citesb"},
        }
        for rel, props in stored.items():
            store_edge(e, ("Document", "a"), rel, ("Document", "b"), {"pack_id": PACK} | props)
        path = tmp_path / "edges.zip"
        _run(e, path)
        with zipfile.ZipFile(path) as z:
            edges = _rows(z, "graph/edges.jsonl")
            assert len(edges) == len({row["id"] for row in edges}) == 4
            for row in edges:
                rel = row["relation"]
                assert row["id"] == f"edge:1:a{len(rel)}:{rel}b"
                assert stored.get(rel, {}).items() <= row["properties"].items()
            ingest = _rows(z, "neo4j/opencrab_ingest.jsonl")
            assert [r["payload"] for r in ingest if r["kind"] == "edge"] == edges


def _is_pending(target, path):
    return isinstance(target, str) and os.path.dirname(target) == str(path.parent) and bool(
        re.fullmatch(r"\.opencrab-\w+\.tmp", os.path.basename(target)))


def _pending(path):
    return [name for name in map(str, path.parent.iterdir()) if _is_pending(name, path)]


def _no_links(*args):
    raise OSError(errno.EPERM, "private")


@pytest.mark.parametrize("links", [True, False])
@pytest.mark.parametrize("cause", ["ok", "race", "disk", "replace", "close"])
def test_publish(tmp_path, monkeypatch, cause, links):
    """완성한 ZIP만 최종 이름을 얻는다. 하드 링크가 없는 폴더에서도 같고, 남의 파일을 덮거나 지우지 않는다."""
    with store(tmp_path, monkeypatch) as e:
        path = tmp_path / "garden.zip"
        write, digest, seen = export._write, hashlib.file_digest, []

        def writing(*args):
            if not seen:
                seen.append("write")
                assert not path.exists()
                (pending,) = _pending(path)
                assert os.stat(pending).st_mode & 0o777 == 0o600
                if cause in ("race", "disk"):
                    path.write_bytes(b"keep")
                if cause == "disk":
                    raise OSError(errno.ENOSPC, "full")
            return write(*args)

        def hashing(*args):
            seen.append("digest")
            assert path.exists() == (cause == "race")
            return digest(*args)

        def replacing(*args):
            raise OSError(errno.EIO, "private")

        create, close, reserved = os.open, os.close, []

        def opening(target, *args, **kw):
            fd = create(target, *args, **kw)
            if target == path:
                reserved.append(fd)
            return fd

        def closing_(fd):
            close(fd)
            if fd in reserved:
                raise OSError(errno.EIO, "private")

        monkeypatch.setattr(export, "_write", writing)
        monkeypatch.setattr(hashlib, "file_digest", hashing)
        if not links:
            monkeypatch.setattr(os, "link", _no_links)
        if cause == "replace":
            monkeypatch.setattr(os, "replace", replacing)
        if cause == "close":
            monkeypatch.setattr(os, "open", opening)
            monkeypatch.setattr(os, "close", closing_)
        umask = os.umask(0)
        try:
            if cause == "ok" or cause in ("replace", "close") and links:
                result = _run(e, path)
                assert seen == ["write", "digest"]
                assert result["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
                assert path.stat().st_mode & 0o777 == 0o600
                with zipfile.ZipFile(path) as archive:
                    assert result["sources"] == len(_rows(archive, "sources/index.jsonl")) > 0
            else:
                with pytest.raises(AdminError) as caught:
                    _run(e, path)
                assert caught.value.payload() == {
                    "race": {"error": "output_exists", "detail": ""},
                    "disk": {"error": "io_error", "detail": "ENOSPC"},
                }.get(cause, {"error": "io_error", "detail": "EIO"})
                assert path.exists() == (cause in ("race", "disk"))
                assert not path.exists() or path.read_bytes() == b"keep"
        finally:
            os.umask(umask)
        assert not _pending(path)


def test_folder_through_link(tmp_path, monkeypatch):
    """임시 파일은 최종 이름과 같은 폴더에 둔다. 링크 뒤의 ``..``은 링크가 가리킨 폴더의 위다."""
    with store(tmp_path, monkeypatch) as e:
        inner = tmp_path / "disk" / "inner"
        inner.mkdir(parents=True)
        (tmp_path / "usb").symlink_to(inner)
        write, seen = export._write, []

        def writing(*args):
            seen.append(len(_pending(tmp_path / "disk" / "garden.zip")))
            return write(*args)

        monkeypatch.setattr(export, "_write", writing)
        _run(e, tmp_path / "usb" / ".." / "garden.zip")
        assert set(seen) == {1} and [p.name for p in inner.parent.iterdir() if p != inner] == ["garden.zip"]


def test_long_name(tmp_path, monkeypatch):
    """폴더가 받지 못하는 긴 이름은 쓰기 전에 거절한다."""
    with store(tmp_path, monkeypatch) as e:
        monkeypatch.setattr(export, "_write", lambda *args: pytest.fail("쓰기"))
        with pytest.raises(AdminError) as caught:
            _run(e, tmp_path / ("봄" * 300 + ".zip"))
        assert caught.value.payload() == {"error": "io_error", "detail": "ENAMETOOLONG"}


@pytest.mark.parametrize("cause", ["exists", "disk"])
def test_exit_context(tmp_path, monkeypatch, cause):
    """프로그램이 끝나는 중에 부른 내보내기가 실패해도 종료 코드 1과 JSON으로 알린다."""
    from opencrab.cli import main

    with store(tmp_path, monkeypatch) as e:
        path = tmp_path / "garden.zip"
        monkeypatch.setattr("opencrab.config.get_settings", lambda: e.cfg)
        if cause == "exists":
            path.write_bytes(b"keep")
        else:
            def full(*args):
                raise OSError(errno.ENOSPC, "private")

            monkeypatch.setattr(export, "_write", full)
        with pytest.raises(SystemExit) as outer:
            try:
                raise SystemExit(0)
            finally:
                result = CliRunner().invoke(main, ["packs", "export", PACK, "-o", str(path)])
        assert outer.value.code == 0 and result.exit_code == 1
        assert json.loads(result.stdout) == (
            {"error": "output_exists", "detail": ""} if cause == "exists"
            else {"error": "io_error", "detail": "ENOSPC"})
        assert path.exists() == (cause == "exists") and not _pending(path)


@pytest.mark.parametrize("links", [True, False])
@pytest.mark.parametrize("point", ["digest", "publish"])
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_stop_finishing(tmp_path, monkeypatch, number, point, links):
    """이름을 붙이기 전에 멈추면 최종 이름이 없다. 붙이는 도중이면 완성본이 남는다."""
    with store(tmp_path, monkeypatch) as e:
        path = tmp_path / "garden.zip"
        owner, name = (hashlib, "file_digest") if point == "digest" else (os, "link" if links else "replace")
        work = getattr(owner, name)

        def stop(*args):
            assert len(_pending(path)) == 1
            signal.raise_signal(number)
            return work(*args)

        if not links:
            monkeypatch.setattr(os, "link", _no_links)
        monkeypatch.setattr(owner, name, stop)
        with _handlers(signal.default_int_handler, _terminate):
            with pytest.raises(KeyboardInterrupt if number == signal.SIGINT else SystemExit):
                _run(e, path)
        assert not _pending(path) and path.exists() == (point == "publish")
        if point == "publish":
            with zipfile.ZipFile(path) as archive:
                assert archive.testzip() is None and len(_rows(archive, "graph/nodes.jsonl")) == 3


_WORKER = """
import json, os, signal, sys, threading, time
from pathlib import Path
from types import SimpleNamespace
from opencrab.pack import export

def stop(*args):
    os.kill(os.getpid(), int(sys.argv[4]))
    time.sleep(60)

signal.signal(signal.SIGINT, signal.default_int_handler)
export._write = stop
args = (SimpleNamespace(**json.loads(sys.argv[1])), sys.argv[2], Path(sys.argv[3]))
threading.Thread(target=export.export_pack, args=args, daemon=True).start()
time.sleep(60)
"""


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_worker_stop(tmp_path, monkeypatch, number):
    """작업 스레드가 쓰는 동안 신호로 프로세스가 끝나면 임시 파일만 남는다."""
    with store(tmp_path, monkeypatch) as e:
        path = tmp_path / "worker.zip"
        args = [json.dumps(vars(e.cfg)), PACK, str(path), str(int(number))]
        done = subprocess.run([sys.executable, "-c", _WORKER, *args], timeout=50, capture_output=True)
        assert done.returncode in (-number, 128 + number), done
        assert not path.exists() and len(_pending(path)) == 1
        assert _run(e, path)["nodes"] == 3


@pytest.mark.parametrize("layout", SQLITE)
@pytest.mark.parametrize("cause", [errno.EIO, errno.ENOSPC, errno.EACCES, errno.EEXIST])
def test_link_failure(tmp_path, monkeypatch, layout, cause):
    """링크 오류 뒤에는 최종 이름을 예약하지 않는다. 그 사이에 생긴 파일도 그대로 둔다."""
    path = tmp_path / "garden.zip"
    raced = cause == errno.EIO and layout == "single"
    with store(tmp_path, monkeypatch, layout) as e:
        create = os.open
        reserved = []

        def opening(target, *args, **kw):
            if target == path:
                reserved.append(target)
            return create(target, *args, **kw)

        def fail(*args):
            if raced:
                path.write_bytes(b"keep")
            raise OSError(cause, "private")

        monkeypatch.setattr(os, "open", opening)
        monkeypatch.setattr(os, "link", fail)
        with pytest.raises(AdminError) as caught:
            _run(e, path)
        assert not reserved and not _pending(path)
        if cause == errno.EEXIST:
            assert caught.value.error == "output_exists"
        else:
            assert caught.value.payload() == {"error": "io_error", "detail": errno.errorcode[cause]}
        if raced:
            assert path.read_bytes() == b"keep"
        else:
            assert not path.exists()


@pytest.mark.parametrize("cause", [errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS, errno.EXDEV, errno.EMLINK,
                                   errno.EINVAL])
def test_link_unavailable(tmp_path, monkeypatch, cause):
    """하드 링크를 만들 수 없는 폴더에서는 빈 파일을 예약해 교체한다."""
    pending, output = tmp_path / "pending", tmp_path / "out"
    pending.write_bytes(b"done")

    def fail(*args):
        raise OSError(cause, "private")

    monkeypatch.setattr(os, "link", fail)
    export._publish(pending, output)
    assert output.read_bytes() == b"done" and not pending.exists()
