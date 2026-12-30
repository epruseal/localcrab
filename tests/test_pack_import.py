"""팩 불러오기의 왕복, 확인, 예약과 복구를 시험한다."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import closing, contextmanager
from types import SimpleNamespace
from unicodedata import normalize

import pytest
from click.testing import CliRunner

from opencrab import cli
from opencrab.auth import create_user, principal_scope
from opencrab.locking import held_write_lock_dir
from opencrab.pack import delete_plan, export, import_archive, importer, lifecycle, ownership
from opencrab.pack.fork_remap import own_text_id
from opencrab.pack.import_archive import FILES, MANIFEST
from opencrab.pack.read_scope import read_scope
from opencrab.stores import factory
from opencrab.versions.admin import AdminError
from tests.test_pack_export import (
    LAYOUTS,
    PACK,
    SQLITE,
    _handlers,
    _registry,
    _terminate,
    needs_pg,
    store,
)

GARDEN = "garden"
TOOL = own_text_id(GARDEN, "123456789abc")
ANCHOR = ownership.anchor_node_id(GARDEN)


def _embed(texts):
    return [[b / 255 for b in hashlib.sha256(t.encode()).digest()[:4]] for t in texts]


@contextmanager
def _target(root, monkeypatch, layout="five"):
    root.mkdir(exist_ok=True)
    with store(root, monkeypatch, layout) as e:
        cfg = e.cfg
        cfg.is_local = layout != "pg"
        cfg.openai_api_bases = ["remote"]
        cfg.vector_collection = cfg.embed_collection = e.vec._table
        cfg.vector_db_file = "vectors.db"
        cfg.vector_ann, cfg.vector_ann_coarse_k = "", 0
        cfg.sqlite_url = f"sqlite:///{e.d / 'opencrab.db'}"
        if layout in SQLITE:
            e.vec._ef = _embed
            from opencrab.stores.sql_store import SQLStore

            SQLStore(f"sqlite:///{e.d / 'billing.db'}", allow_single_root=True).close()
        if layout == "pg":
            cfg.vector_backend_resolved = "pgvector"
            monkeypatch.setattr(cli, "_make_stores", lambda *a, **kw: _opened(e))
        monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda cfg: _embed)
        yield e


def _opened(e):
    return SimpleNamespace(graph=e.graph, doc=e.docs, sql=e.sql, vector=e.vec, close=lambda: None)


def _seed(e, path):
    ownership.create_pack(e.sql, e.user_id, GARDEN)
    _registry(e, "UPDATE packs SET title=NULL,description='' WHERE pack_id=:p", p=GARDEN)
    with principal_scope(e.principal):
        for space, kind, key, props in (
            ("resource", "Dataset", ANCHOR, {"name": "flower", "title": "flower"}),
            ("resource", "Document", "leaf", {"title": "violet", "source_id": TOOL}),
            ("resource", "Document", "seed", {"title": "seed", "document_id": ANCHOR}),
            (
                "concept",
                "Entity",
                "bud",
                {
                    "name": "bud",
                    "entity_type": "other",
                    "id": "bud",
                    "space": "concept",
                    "extra": ["leaf"],
                },
            ),
            ("claim", "Claim", "idea", {"statement": "violet", "status": "promoted"}),
        ):
            r = e.builder.add_node(space, kind, key, props, pack_id=GARDEN, origin="server")
            assert r["stores"]["graph"] == "ok"
        e.edge("leaf", "seed", pack=GARDEN)
        e.source(TOOL, "violet garden", pack=GARDEN, metadata={"source": "pack_create"})
        meta = {"pack_id": GARDEN, "user_id": e.user_id, "space": "evidence"}

        def loose():
            e.docs.write_source_original("empty", "", meta)
            e.vec.upsert_texts([""], [meta], ["empty"])

        e.raw(loose, pack=GARDEN)
    export.export_pack(e.cfg, GARDEN, path)


def _answer(e, pack):
    return [r.node_id for r in e._hybrid.query("violet", pack_ids=[pack], use_rerank=False)]


def _rows(path):
    with zipfile.ZipFile(path) as z:
        return {axis: [json.loads(line) for line in z.open(name)] for axis, name in FILES.items()}


@pytest.mark.parametrize("source", LAYOUTS)
@pytest.mark.parametrize("target", LAYOUTS)
def test_roundtrip(tmp_path, monkeypatch, source, target):
    """세 배치 사이에서 저장한 행과 열린 서버의 답을 대조한다."""
    path, again = tmp_path / "pack.zip", tmp_path / "again.zip"
    with monkeypatch.context() as m, _target(tmp_path / "first", m, source) as e:
        _seed(e, path)
        rows = _rows(path)
        keys = {r["id"] for axis in ("sources", "nodes") for r in rows[axis]}
        if source in SQLITE:
            texts = {key: e.vec.get_by_id(key)["document"] for key in keys}
            answer = _answer(e, GARDEN)
            assert answer
    with _target(tmp_path / "second", monkeypatch, target) as e:
        assert GARDEN not in read_scope(e.sql, e.principal)
        if target in SQLITE:
            _answer(e, PACK)
        plan = importer.import_pack(e.cfg, path)
        assert plan["status"] == "checked" and plan["embed"] == len(keys) == 7
        assert plan["notes"] == {"promoted_claims": 1, "leftover_ids": 0}
        assert importer.import_pack(e.cfg, path, apply=True) == dict(plan, status="ready")
        assert GARDEN in read_scope(e.sql, e.principal)
        record = ownership.get_pack(e.sql, GARDEN)
        assert record["forked_from"] is None and record["owner_id"] == e.user_id
        assert record["visibility"] == "private" and record["title"] is None
        assert record["description"] == ""
        export.export_pack(e.cfg, GARDEN, again)
        assert _rows(again) == rows
        if source in SQLITE and target in SQLITE:
            assert (actual := _answer(e, GARDEN)) == answer, (actual, answer)
            assert {key: e.vec.get_by_id(key)["document"] for key in keys} == texts
            assert e.vec.get_by_id(TOOL)["document"] == "violet garden"
            assert e.vec.get_by_id("empty")["document"] == ""


def test_remap(tmp_path, monkeypatch):
    """이름만 바꾸거나 모든 id를 바꿔도 참조와 본문의 쌍을 지킨다."""
    path = tmp_path / "pack.zip"
    with _target(tmp_path / "first", monkeypatch) as e:
        _seed(e, path)
    with _target(tmp_path / "second", monkeypatch) as e:
        other = create_user(e.sql, "second")
        _registry(e, "UPDATE users SET is_local=FALSE WHERE is_local=TRUE")
        _registry(e, "UPDATE users SET is_local=TRUE WHERE user_id=:u", u=other)
        for dst, fresh in (("pond", False), (GARDEN, True), ("grove", True)):
            name = None if dst == GARDEN else dst
            r = importer.import_pack(e.cfg, path, name, new_ids=fresh, apply=True)
            assert r["status"] == "ready" and r["notes"]["leftover_ids"] == int(fresh)
            assert ownership.get_pack(e.sql, dst)["owner_id"] == other
            again = tmp_path / (dst + ".zip")
            export.export_pack(e.cfg, dst, again)
            rows = _rows(again)
            nodes = {row["id"]: row["properties"] for row in rows["nodes"]}
            (edge,) = rows["edges"]
            tag = edge["from_id"].removeprefix("leaf")
            assert bool(tag) == fresh and edge["to_id"] == "seed" + tag
            assert nodes["seed" + tag]["document_id"] == "dataset:" + dst
            tool = TOOL.replace(GARDEN, dst) + tag if fresh else TOOL
            assert nodes["leaf" + tag]["source_id"] == tool
            assert nodes[tool]["source"] == "pack_create"
            assert e.docs.get_source(tool)["metadata"]["user_id"] == other
            assert e.graph.get_node("Document", "leaf" + tag)["owner_id"] == other


def _dump(e):
    out = []
    for path in set(e._base.paths.values()):
        with export._open(path) as conn:
            for name, stmt in conn.execute("SELECT name,sql FROM sqlite_master WHERE type='table'"):
                if "VIRTUAL TABLE" not in stmt:
                    out.append((name, conn.execute(f'SELECT * FROM "{name}"').fetchall()))
    return out


def _zip(path, parts, *, fix=True):
    m = json.loads(parts[MANIFEST])
    with zipfile.ZipFile(path, "w") as z:
        for axis, name in FILES.items():
            data = parts[name]
            if fix:
                rows = len(data.splitlines())
                m["transfer"]["files"][name].update(
                    rows=rows, bytes=len(data), sha256=hashlib.sha256(data).hexdigest()
                )
                m["counts"]["chunks" if axis == "sources" else axis] = rows
            z.writestr(name, data)
        z.writestr(MANIFEST, json.dumps(m))


def _parts(e, path):
    export.export_pack(e.cfg, PACK, path)
    with zipfile.ZipFile(path) as z:
        return {n: z.read(n) for n in (MANIFEST, *FILES.values())}


def test_archive(tmp_path, monkeypatch):
    """손상과 형식 위반을 쓰기 전에 거부한다. 임시 파일도 지운다."""
    path = tmp_path / "pack.zip"
    temp = tmp_path / "scratch"
    temp.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp))
    with _target(tmp_path, monkeypatch) as e:
        parts = _parts(e, path)
        before = _dump(e)
        monkeypatch.setattr(cli, "_make_stores", lambda *a, **kw: pytest.fail("쓰기"))

        def reject(reason="invalid_archive"):
            with pytest.raises(AdminError) as err:
                importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True)
            assert err.value.error == reason
            assert not list(temp.iterdir())

        path.write_bytes(path.read_bytes()[:-10])
        reject()
        _zip(path, parts)
        path.write_bytes(path.read_bytes().replace(b"source text", b"source TEXT", 1))
        reject()
        _zip(path, parts)
        with pytest.warns(UserWarning), zipfile.ZipFile(path, "a") as z:
            z.writestr(MANIFEST, b"{}")
        reject()
        node, edge, src = FILES.values()
        for name, old, new, reason in (
            (node, b'"id": "a"', b'"id": "ver:hidden"', "invalid_id"),
            (node, b'"id": "a"', b'"id": "a", "id":"a"', "invalid_archive"),
            (node, b'"owner_id": null', b'"owner_id":"hidden"', "invalid_archive"),
            (src, b'"user_id": null', b'"user_id":"hidden"', "invalid_archive"),
            (src, b"source text", b"other", "invalid_archive"),
            (node, b'"a"', b'"' + b"z" * 257 + b'"', "invalid_id"),
            (edge, b'"from_id": "a"', b'"from_id": "absent"', "invalid_endpoint"),
            (edge, b'"from_space": "resource"', b'"from_space":"claim"', "invalid_endpoint"),
        ):
            assert old in parts[name]
            _zip(path, parts | {name: parts[name].replace(old, new, 1)})
            reject(reason)
        for token in (b"NaN", b"1e999", b"Infinity", b'"\\ud800"'):
            _zip(path, parts | {node: parts[node].replace(b'"quality": {}', b'"quality":' + token)})
            reject()
        for data in (parts[node][:-1], parts[node] + b"\n", b"\xff\n"):
            _zip(path, parts | {node: data})
            reject()
        _zip(path, parts | {node: parts[node] * 2})
        reject("duplicate_id")
        _zip(path, parts | {n: parts[n].replace(b'"s1"', b'"' + b"j" * 250 + b'"') for n in (node, src)})
        reject("invalid_id")
        _zip(path, parts | {src: parts[src].replace(b'"s1"', b'"p1"')})
        reject("ambiguous_id")
        _zip(path, parts | {src: parts[src].replace(b'"s1"', b'"dataset:p1"')})
        reject("invalid_anchor")
        for field, value in (("bytes", 0), ("sha256", "0" * 64), ("rows", 200)):
            m = json.loads(parts[MANIFEST])
            m["transfer"]["files"][node][field] = value
            _zip(path, parts | {MANIFEST: json.dumps(m)}, fix=False)
            reject()
        for field, value in (
            ("format_version", "other"),
            ("transfer", None),
            ("version", 2),
            ("requires", ["unknown"]),
        ):
            m = json.loads(parts[MANIFEST])
            if field in ("version", "requires"):
                m["transfer"][field] = value
            else:
                m[field] = value
            _zip(path, parts | {MANIFEST: json.dumps(m)}, fix=False)
            reject("unsupported_format")
        _zip(path, parts)
        with zipfile.ZipFile(path, "a") as z:
            for i in range(61):
                z.writestr(str(i), "")
        reject("archive_limit")
        _zip(path, parts)
        monkeypatch.setattr(export, "MAX_LINE", 10)
        reject("archive_limit")
        assert _dump(e) == before


@pytest.mark.parametrize("layout", SQLITE)
def test_check(tmp_path, monkeypatch, layout):
    """거부하면 모든 표가 그대로다. 충돌과 문법 위반을 함께 알린다."""
    path = tmp_path / "pack.zip"
    with _target(tmp_path, monkeypatch, layout) as e:
        parts = _parts(e, path)
        before = _dump(e)
        files = set(e.d.iterdir())
        monkeypatch.setattr(cli, "_make_stores", lambda *a, **kw: pytest.fail("쓰기"))
        assert importer.import_pack(e.cfg, path, "copy", new_ids=True) == dict(
            status="checked",
            nodes=3,
            edges=1,
            sources=1,
            embed=3,
            blockers={},
            notes={"promoted_claims": 0, "leftover_ids": 0},
        )
        result = importer.import_pack(e.cfg, path, apply=True)
        assert result.get("error") == "pack_taken" and result["detail"] == "--pack-id --new-ids"
        assert result["blockers"] == {
            "pack_taken": 1,
            "id_conflict": {"nodes": 3, "documents": 3, "sources": 1, "vectors": 3},
        }
        assert importer.import_pack(e.cfg, path, "copy")["error"] == "id_conflict"
        node, edge, _ = FILES.values()
        parts[node] = parts[node].replace(b'"title"', b'"note"').replace(b"TextUnit", b"Mystery")
        parts[edge] = parts[edge].replace(b"cites", b"missing")
        _zip(path, parts)
        result = importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True)
        assert result.get("error") == "grammar_mismatch"
        assert {r["type"]: r["count"] for r in result["blockers"]["grammar_mismatch"]} == {
            "Document": 2,
            "Mystery": 1,
            "missing": 1,
        }
        assert _dump(e) == before
        assert set(e.d.iterdir()) - files <= {e.d / "write.lock"}


def test_cli(tmp_path, monkeypatch):
    """한 줄로 답한다. 네 파일만 한 번씩 연다."""
    with _target(tmp_path, monkeypatch) as e:
        path = tmp_path / "pack.zip"
        _parts(e, path)
        monkeypatch.setattr("opencrab.config.get_settings", lambda: e.cfg)
        monkeypatch.setattr(logging.getLogger(importer.__name__), "propagate", False)
        opened = []
        original = zipfile.ZipFile.open

        def track(z, name, *args, **kwargs):
            opened.append(name.filename)
            return original(z, name, *args, **kwargs)

        monkeypatch.setattr(zipfile.ZipFile, "open", track)
        for opts, code, status in (
            ([], 1, "refused"),
            (["--new-ids", "--pack-id", "copy"], 0, "checked"),
            (["--new-ids", "--pack-id", "copy", "--apply"], 0, "ready"),
        ):
            opened.clear()
            r = CliRunner().invoke(cli.main, ["packs", "import", str(path), *opts])
            assert r.exit_code == code, (r.output, r.exception)
            assert len(r.stdout.splitlines()) == 1 and json.loads(r.stdout)["status"] == status
            assert opened == [MANIFEST, *FILES.values()]
            assert e.user_id not in r.output and str(path) not in r.output
            events = [json.loads(line) for line in r.stderr.splitlines()]
            assert len({item["run_id"] for item in events}) == 1
            assert all(item["event"] == "pack_import" and item["elapsed"] >= 0 for item in events)
            assert "copy" not in r.stderr and "source text" not in r.stderr
            phases = ["started", "staged", "checked"]
            if status == "ready":
                phases += ["reserved", "sources", "nodes", "edges", "verified"]
                assert [item["rows"] for item in events[4:7]] == [1, 3, 1]
            assert [item["phase"] for item in events] == phases + ["failed" if code else "completed"]


def test_embedding(tmp_path, monkeypatch):
    """잠금 밖의 준비를 두 번 다시 한다. 남는 실패는 숨긴다."""
    with _target(tmp_path, monkeypatch) as e:
        path = tmp_path / "pack.zip"
        _parts(e, path)
        attempts = []

        def embed(texts):
            assert held_write_lock_dir() is None
            attempts.append(texts)
            if len(attempts) < 3 or len(attempts) > 4:
                raise ValueError("private")
            return _embed(texts)

        monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda cfg: embed)
        result = importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True)
        assert result["status"] == "ready"
        assert attempts[:3] == [["source text"]] * 3 and len(attempts[3]) == 2
        r = importer.import_pack(e.cfg, path, "other", new_ids=True, apply=True)
        assert r["status"] == "partial" and r["error"] == "embedding_failed"
        assert r["detail"] == "ValueError"
        assert len(attempts) == 7 and "private" not in str(r)
        assert "--new-ids" in r["retry"]


def test_backfill_after_verify(tmp_path, monkeypatch):
    """대조와 공개 사이에 실제 보충 명령을 실행해도 새 팩의 행 수는 바뀌지 않는다."""
    with _target(tmp_path, monkeypatch) as e:
        path = tmp_path / "pack.zip"
        _parts(e, path)
        monkeypatch.setattr("opencrab.config.get_settings", lambda: e.cfg)
        verify = importer._verify
        outcomes = []

        def loose(key, pack):
            e.graph.upsert_node("Document", key, {"title": key, "source_path": f"/packs/{pack}/input"},
                                space_id="resource")

        def interleave(*args):
            assert held_write_lock_dir() is None
            verify(*args)
            assert ownership.get_pack(e.sql, "copy")["status"] == "creating"
            assert "copy" not in read_scope(e.sql, e.principal)
            result = CliRunner().invoke(cli.main, ["packs", "backfill-pack-id", "--apply"])
            outcomes.append((result.exit_code, "incomplete_import" in result.output))
            try:
                verify(*args)
            except AdminError as exc:
                outcomes.append(exc.error)

        loose("older", "copy")
        loose("unrelated", PACK)
        monkeypatch.setattr(importer, "_verify", interleave)
        result = importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True)
        assert result["status"] == "ready" and "copy" in read_scope(e.sql, e.principal)
        actual = export.export_pack(e.cfg, "copy", tmp_path / "again.zip")["nodes"]
        assert (actual, outcomes) == (result["nodes"], [(1, True)])
        assert not e.graph.get_node("Document", "older").get("pack_id")
        assert not e.graph.get_node("Document", "unrelated").get("pack_id")


@pytest.mark.parametrize("status", ["creating", "partial"])
def test_backfill_targets_only_changes(tmp_path, monkeypatch, status):
    """미완료 팩의 기존 행은 다른 팩의 보충을 막지 않는다. 엣지만 받는 경우도 보호한다."""
    with _target(tmp_path, monkeypatch) as e:
        monkeypatch.setattr("opencrab.config.get_settings", lambda: e.cfg)
        ownership.create_pack(e.sql, e.user_id, "pending")
        e.node("existing", pack="pending")
        _registry(e, "UPDATE packs SET status=:s, forked_from=:tag WHERE pack_id='pending'",
                  s=status, tag=ownership.IMPORT_PREFIX + "a" * 32)
        e.graph.upsert_node("Document", "older", {"title": "old"}, space_id="resource")
        command = ["packs", "backfill-pack-id", "--apply", "--assume-pack-id"]
        runner = CliRunner()
        assert runner.invoke(cli.main, [*command, PACK]).exit_code == 0
        assert e.graph.get_node("Document", "older")["pack_id"] == PACK
        conn = e.graph._conn
        conn.execute("UPDATE graph_nodes SET properties=json_set(properties,'$.pack','pending') "
                     "WHERE node_id='existing'")
        conn.commit()
        refused = runner.invoke(cli.main, [*command, PACK])
        assert refused.exit_code == 1 and "incomplete_import" in refused.output
        assert e.graph.get_node("Document", "existing")["pack"] == "pending"
        conn.execute("UPDATE graph_nodes SET properties=json_remove(properties,'$.pack') WHERE node_id='existing'")
        conn.commit()
        e.graph.upsert_edge("Document", "older", "cites", "Document", "a", {})
        refused = runner.invoke(cli.main, [*command, "pending"])
        assert refused.exit_code == 1 and "incomplete_import" in refused.output
        assert not e.graph.get_edge("Document", "older", "cites", "Document", "a").get("pack_id")
        _registry(e, "UPDATE packs SET forked_from=':import:legacy' WHERE pack_id='pending'")
        assert runner.invoke(cli.main, [*command, "pending"]).exit_code == 0


def test_concurrent(tmp_path, monkeypatch):
    """다른 연결이 원문을 선점하거나 예약을 바꾸면 멈춘다."""
    with _target(tmp_path, monkeypatch) as e:
        path = tmp_path / "pack.zip"
        _parts(e, path)
        monkeypatch.setattr(importer.remap, "new_salt", lambda: "a" * 12)
        key = "a~" + "a" * 12

        def take(axis, rows):
            if axis == "sources":
                e.docs.upsert_source(key, "other", {"source": PACK})

        r = importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True, progress=take)
        assert r.get("error") == "reservation_lost" and r["status"] == "partial", r
        assert e.graph.get_node("Document", key) is None
        for op in ("DELETE FROM packs", "UPDATE packs SET forked_from='other'"):
            monkeypatch.setattr(importer.remap, "new_salt", lambda: "b" * 12)

            def lose(texts):
                _registry(e, op + " WHERE pack_id='other'")
                return _embed(texts)

            monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda cfg: lose)
            r = importer.import_pack(e.cfg, path, "other", new_ids=True, apply=True)
            assert r.get("error") == "reservation_lost" and r["status"] == "reservation_lost"
            assert not e.docs.get_source("s1~" + "b" * 12)


def test_ready_fork_source_matches_import_tag(tmp_path, monkeypatch):
    """불러오기 표식과 같은 옛 이름을 등록하고 복제해도 소유자와 삭제 계획은 출처를 안다."""
    from opencrab.locking import write_lock
    from opencrab.pack import fork, register
    from opencrab.stores.sql_store import shared_write_unit

    with _target(tmp_path, monkeypatch, "single") as e:
        name = ":import:" + "a1" * 16
        with principal_scope(e.principal), write_lock(e.cfg.local_data_dir):
            with shared_write_unit(e.sql) as conn:
                conn.execute(
                    "INSERT INTO doc_sources(source_id,text,metadata,ingested_at) VALUES(?,?,?,CURRENT_TIMESTAMP)",
                    ("older", "text", json.dumps({"pack_id": name})),
                )
            assert register.register(_opened(e), e.principal, name, data_dir=e.cfg.local_data_dir,
                                     apply=True)["registered"]
            result = fork.fork_pack(e.sql, e.graph, e.docs, e.vec, e._hybrid, e.builder,
                                    principal=e.principal, src_pack_id=name, new_pack_id="copy")
            assert result["status"] == "ok"
        row = ownership.get_pack(e.sql, "copy")
        assert row["status"] == "ready" and row["forked_from"] == name
        assert "forked_from" not in ownership.origin_fields(row, "other")
        origin = ownership.origin_fields(row, e.user_id).get("forked_from")
        plan = delete_plan.plan(e.cfg, e.principal, "copy")
        assert (origin, plan.public()["pack"]["is_fork"]) == (name, True)


@pytest.mark.parametrize("axis", ["sources", "nodes"])
def test_recovery(tmp_path, monkeypatch, axis):
    """강제 종료와 처리한 실패 뒤에 수리, 백업, 삭제와 재시도를 마친다."""
    with _target(tmp_path, monkeypatch, "single") as e:
        path = tmp_path / "pack.zip"
        _parts(e, path)

        class Crash(BaseException):
            pass

        def stop(phase, count):
            assert held_write_lock_dir() is None
            assert "copy" not in read_scope(e.sql, e.principal)
            if phase == axis:
                if axis == "sources":
                    raise Crash
                raise KeyboardInterrupt

        def apply(progress):
            return importer.import_pack(
                e.cfg, path, "copy", new_ids=True, apply=True, progress=progress
            )

        if axis == "sources":
            with pytest.raises(Crash):
                apply(stop)
            assert ownership.get_pack(e.sql, "copy")["status"] == "creating"
        else:
            r = apply(stop)
            assert r["status"] == "partial" and r["retry"] == "packs delete, packs import"
        assert "copy" not in read_scope(e.sql, e.principal)
        assert "copy" not in {p["pack_id"] for p in ownership.list_packs_for(e.sql, e.principal)}
        scope = list(read_scope(e.sql, e.principal))
        assert all(
            r["metadata"]["pack_id"] != "copy"
            for r in e.vec.query("source", where={"pack_id": {"$in": scope}})
        )
        row = ownership.get_pack(e.sql, "copy")
        assert "forked_from" not in ownership.origin_fields(row, e.user_id)
        old = dict(row, forked_from=":import:legacy")  # A real pack can have this name.
        assert ownership.origin_fields(old, e.user_id)["forked_from"] == ":import:legacy"
        _registry(e, "UPDATE packs SET updated_at='2001-02-03 04:05:06' WHERE pack_id='copy'")
        for promote in (None, "copy"):
            lifecycle.repair_incomplete_packs(
                e.sql, e.graph, e.docs, e.vec, apply=True, older_than_seconds=1, promote=promote
            )
            assert ownership.get_pack(e.sql, "copy")["status"] == "partial"
        plan = delete_plan.plan(e.cfg, e.principal, "copy")
        assert not plan.public()["pack"]["is_fork"]
        backups = tmp_path / "backups"
        backups.mkdir()
        result = delete_plan.apply(
            e.cfg, _opened(e), plan, plan_sha256=plan.sha256, backup_to=str(backups)
        )
        assert result["ok"] and not ownership.get_pack(e.sql, "copy")
        assert apply(lambda *_: None)["status"] == "ready"


def test_verify(tmp_path, monkeypatch):
    """같은 수의 다른 행과 읽을 수 없는 벡터를 공개하지 않는다."""
    with _target(tmp_path, monkeypatch) as e:
        path = tmp_path / "pack.zip"
        _parts(e, path)

        def corrupt(phase, count):
            if phase == "edges":
                e.docs._conn.execute(
                    "UPDATE doc_sources SET metadata=json_set(metadata,'$.note',1) "
                    "WHERE source_id LIKE 's1~%'"
                )
                e.docs._conn.commit()

        r = importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True, progress=corrupt)
        assert r.get("error") == "verification_failed" and r["status"] == "partial", r

        def corrupt_vec(phase, count):
            if phase == "edges":
                conn = e.vec._conn
                from opencrab.stores.sqlite_vec_store import replace_vector_metadata

                table = e.vec._table
                key = conn.execute(f"SELECT node_id FROM {table} WHERE pack_id='bad'").fetchone()[0]
                assert replace_vector_metadata(conn, table, key, "bad", "invalid")
                conn.commit()

        r = importer.import_pack(e.cfg, path, "bad", new_ids=True, apply=True, progress=corrupt_vec)
        assert r.get("error") == "verification_failed" and r["status"] == "partial", r
        assert not {"copy", "bad"} & read_scope(e.sql, e.principal)

        def drop(phase, count):
            if phase == "edges":
                conn = e.vec._conn
                key = conn.execute(
                    f"SELECT node_id FROM {e.vec._table} WHERE pack_id='lost'"
                ).fetchone()[0]
                e.vec.delete([key], pack_id="lost")

        # 지문 합이 같아도 벡터 수가 다르면 공개하지 않는다.
        with monkeypatch.context() as patch:
            patch.setattr(importer, "_digest", lambda _: 0)
            r = importer.import_pack(e.cfg, path, "lost", new_ids=True, apply=True, progress=drop)
        assert r.get("error") == "verification_failed" and r["status"] == "partial", r

        def own(store, table, field):
            column = field.split(".")[0]
            store._conn.execute(
                f"UPDATE {table} SET {column}=json_set({column},'$.{field.split('.')[1]}','other') "
                f"WHERE json_extract({column},'$.pack_id')=?",
                (name,),
            )
            store._conn.commit()

        def text():
            key, meta = e.vec._conn.execute(
                f"SELECT node_id,metadata FROM {e.vec._table} WHERE pack_id=?", (name,)
            ).fetchone()
            e.vec.upsert_texts(["other"], [json.loads(meta)], [key])

        for name, change in (
            ("graph", lambda: own(e.graph, "graph_nodes", "properties.owner_id")),
            ("docs", lambda: own(e.docs, "doc_nodes", "properties.owner_id")),
            ("texts", lambda: own(e.docs, "doc_sources", "metadata.user_id")),
            ("words", text),
        ):
            r = importer.import_pack(
                e.cfg, path, name, new_ids=True, apply=True,
                progress=lambda phase, _, change=change: phase == "edges" and change(),
            )
            assert r.get("error") == "verification_failed" and r["status"] == "partial", (name, r)
        r = importer.import_pack(e.cfg, path, "fresh", new_ids=True, apply=True)
        assert r["status"] == "ready"


def test_batches(tmp_path, monkeypatch):
    """겹치는 id는 한 번만 임베딩한다. 온전함을 모르면 unknown으로 쓴다."""
    with _target(tmp_path, monkeypatch) as e:
        path = tmp_path / "pack.zip"
        parts = _parts(e, path)
        name = FILES["sources"]
        source = json.loads(parts[name])
        source["complete"] = None
        parts[name] = b"".join(
            (json.dumps(dict(source, id=f"loose{i}")) + "\n").encode() for i in range(257)
        )
        _zip(path, parts)
        sizes = []
        original = importer._slots

        def slots(g, d, v, table, keys, *args, **kw):
            if held_write_lock_dir() is None:
                sizes.append(len(keys))
            return original(g, d, v, table, keys, *args, **kw)

        monkeypatch.setattr(importer, "_slots", slots)
        progress = []
        r = importer.import_pack(
            e.cfg,
            path,
            "copy",
            new_ids=True,
            apply=True,
            progress=lambda axis, n: progress.append((axis, n)),
        )
        assert r["status"] == "ready" and sizes == [1, 256, 4]  # 처음은 앵커다.
        assert progress[:9] == [("sources", min(n * 32, 257)) for n in range(1, 10)]
        again = tmp_path / "again.zip"
        export.export_pack(e.cfg, "copy", again)
        assert all(row["complete"] is False for row in _rows(again)["sources"])


def test_generation(tmp_path, monkeypatch):
    """새 세대의 상태와 내용을 건드리지 않는다."""
    with _target(tmp_path, monkeypatch, "single") as e:
        path = tmp_path / "pack.zip"
        _parts(e, path)

        def change(texts):
            _registry(
                e,
                "INSERT OR REPLACE INTO packs(pack_id,owner_id,status,forked_from) "
                "SELECT pack_id,owner_id,status,forked_from FROM packs WHERE pack_id='copy'",
            )
            return _embed(texts)

        monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda cfg: change)
        r = importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True)
        assert r.get("error") == "reservation_lost", r
        assert ownership.get_pack(e.sql, "copy")["status"] == "creating"
        assert not e.docs.list_sources_scoped(["copy"])


def test_identity(tmp_path, monkeypatch):
    """숨긴 팩과 로컬 사용자 부재를 확인한다."""
    with _target(tmp_path, monkeypatch) as e:
        path = tmp_path / "pack.zip"
        _parts(e, path)
        other = create_user(e.sql, "second")
        ownership.create_pack(e.sql, other, "hidden")
        assert "hidden" not in read_scope(e.sql, e.principal)
        r = importer.import_pack(e.cfg, path, "hidden", new_ids=True)
        assert r.get("error") == "pack_taken" and r["detail"] == "--pack-id"
        for change, reason in (("disabled=TRUE", "disabled"), ("is_local=FALSE", "required")):
            _registry(e, f"UPDATE users SET {change} WHERE is_local=TRUE")
            with pytest.raises(AdminError) as exc:
                importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True)
            assert exc.value.error == "local_principal_" + reason


def test_directory(tmp_path, monkeypatch):
    """중앙 디렉터리의 CRC가 틀리면 거부한다."""
    with _target(tmp_path, monkeypatch) as e:
        path = tmp_path / "pack.zip"
        _parts(e, path)
        raw = bytearray(path.read_bytes())
        offset = raw.index(FILES["sources"].encode(), raw.index(b"PK\x01\x02")) - 46
        assert raw[offset : offset + 4] == b"PK\x01\x02"
        raw[offset + 16] ^= 1
        path.write_bytes(raw)
        with pytest.raises(AdminError, match="invalid_archive"):
            importer.import_pack(e.cfg, path)


def test_display_fields(tmp_path, monkeypatch):
    """옛 표시 필드와 중복 표시 id를 무시한다. 다른 팩의 출처는 대조에서 뺀다."""
    with _target(tmp_path, monkeypatch) as e:
        path = tmp_path / "archive.zip"
        parts = _parts(e, path)
        nodes = _rows(path)["nodes"]
        nodes[0].update(label=42, quality="good", evidence_refs=True)
        nodes[1].pop("quality")
        nodes[0]["properties"]["evidence_refs"] = 3
        edge = json.loads(parts[FILES["edges"]])
        edge.update(id="same", confidence="maybe", evidence_refs=1)
        reverse = dict(edge, from_id="b", to_id="a", properties={"pack_id": PACK})
        for axis, rows in (("nodes", nodes), ("edges", [edge, reverse])):
            parts[FILES[axis]] = b"".join((json.dumps(row) + "\n").encode() for row in rows)
        _zip(path, parts)
        e.docs.upsert_source("outside", "other", {"pack_id": PACK, "source": "copy"})
        result = importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True)
        assert result["status"] == "ready" and result["edges"] == 2
        again = tmp_path / "again.zip"
        export.export_pack(e.cfg, "copy", again)
        rows = _rows(again)
        assert len({row["id"] for row in rows["edges"]}) == 2
        assert rows["nodes"][0]["properties"]["evidence_refs"] == 3
        assert all(r["text"] != "other" for r in rows["sources"])


def test_missing_space(tmp_path, monkeypatch):
    """공간이 없는 노드는 유형과 사유별로 센다. 유형이 없으면 파일을 거부한다."""
    with _target(tmp_path, monkeypatch) as e:
        path = tmp_path / "missing.zip"
        parts = _parts(e, path)
        name = FILES["nodes"]
        rows = _rows(path)["nodes"]
        for row in rows[:2]:
            row["space"] = None
        parts[name] = b"".join((json.dumps(row) + "\n").encode() for row in rows)
        edge = json.loads(parts[FILES["edges"]])
        edge.update(from_space=None, to_space=None)
        parts[FILES["edges"]] = (json.dumps(edge) + "\n").encode()
        _zip(path, parts)
        result = importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True)
        assert result["error"] == "grammar_mismatch"
        assert {"type": "Document", "reason": ["node", "space", "known"], "count": 2} in (
            result["blockers"]["grammar_mismatch"]
        )
        assert ownership.get_pack(e.sql, "copy") is None
        parts[name] = parts[name].replace(b'"node_type": "Document"', b'"node_type": null', 1)
        _zip(path, parts)
        with pytest.raises(AdminError, match="invalid_archive"):
            importer.import_pack(e.cfg, path)


@pytest.mark.parametrize("fallback", ["unlink", "close"])
def test_staging(tmp_path, monkeypatch, fallback):
    """임시 파일은 소유자만 쓴다. 열자마자 지울 수 없으면 닫고 지운다."""
    import stat
    from pathlib import Path

    with _target(tmp_path, monkeypatch) as e:
        path = tmp_path / "pack.zip"
        _parts(e, path)
        monkeypatch.delenv("TMPDIR", raising=False)
        unlink = os.unlink
        seen = []

        def remove(name, **kw):
            if Path(name).parent == e.d:
                seen.append(Path(name))
                if os.name == "posix":
                    assert stat.S_IMODE(seen[-1].stat().st_mode) == 0o600
                if fallback == "close" and len(seen) == 1:
                    raise PermissionError
            unlink(name, **kw)

        monkeypatch.setattr(os, "unlink", remove)
        with import_archive.staged(e.cfg, path, "copy", True) as (db, _, _):
            assert db.execute("SELECT count(*) FROM items").fetchone()[0] == 5
            assert len(seen) == 1
            if os.name == "posix":
                assert seen[0].exists() == (fallback == "close")
        assert not seen[0].exists()


@pytest.mark.parametrize("point", ["created", "removed"])
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_interrupted_staging(tmp_path, monkeypatch, number, point):
    """임시 파일을 만들거나 지운 직후에 중단해도 파일이 남지 않고 중단이 그대로 나온다."""
    create, unlink, made = tempfile.mkstemp, os.unlink, []

    def creating(*args, **kw):
        made.append(create(*args, **kw)[0])
        if point == "created":
            signal.raise_signal(number)
        return made[0], str(next(tmp_path.iterdir()))

    def removing(name, **kw):
        unlink(name, **kw)
        if point == "removed":
            signal.raise_signal(number)

    monkeypatch.setattr(tempfile, "mkstemp", creating)
    with _handlers(signal.default_int_handler, _terminate), monkeypatch.context() as scoped:
        scoped.setattr(os, "unlink", removing)
        with pytest.raises((KeyboardInterrupt, SystemExit)) as caught:
            with import_archive._temporary_db(tmp_path):
                pytest.fail("중단하지 않았다")
    assert caught.type is (KeyboardInterrupt if number == signal.SIGINT else SystemExit)
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(OSError):
        os.fstat(made[0])


def test_sigterm(tmp_path, monkeypatch):
    """중단 신호를 두 번 받아도 예약을 비공개 부분 상태로 남긴다."""
    with _target(tmp_path, monkeypatch, "single") as e:
        path = tmp_path / "stop.zip"
        _parts(e, path)
        monkeypatch.setattr("opencrab.config.get_settings", lambda: e.cfg)
        monkeypatch.setattr(logging.getLogger(importer.__name__), "propagate", False)
        prepare, change = importer._prepare, importer._change
        signals = []

        def interrupt(*args):
            if args[1] == "nodes":
                signals.append("nodes")
                signal.raise_signal(signal.SIGTERM)
            return prepare(*args)

        def again(*args):
            if args[-1] == "partial":
                signals.append("partial")
                signal.raise_signal(signal.SIGTERM)
            return change(*args)

        monkeypatch.setattr(importer, "_prepare", interrupt)
        monkeypatch.setattr(importer, "_change", again)
        previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            result = CliRunner().invoke(
                cli.main,
                ["packs", "import", str(path), "--pack-id", "copy", "--new-ids", "--apply"],
            )
            assert result.exit_code == 143 and result.stdout == ""
            assert json.loads(result.stderr.splitlines()[-1])["phase"] == "cancelled"
            assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
        finally:
            signal.signal(signal.SIGTERM, previous)
        assert signals == ["nodes", "partial"]
        assert ownership.get_pack(e.sql, "copy")["status"] == "partial"
        assert "copy" not in read_scope(e.sql, e.principal)


def _lines(rows):
    return b"".join((json.dumps(row, ensure_ascii=False) + "\n").encode() for row in rows)


def _empty_sqlite(root, monkeypatch, layout):
    from opencrab.auth import bootstrap_local_user
    from opencrab.config import Settings
    from opencrab.stores import single_create

    root.mkdir()
    monkeypatch.setenv("LOCAL_DATA_DIR", str(root))
    cfg = Settings(
        _env_file=None, LOCAL_DATA_DIR=str(root), STORAGE_MODE="sqlite", VECTOR_BACKEND="sqlite-vec",
        VECTOR_DB_FILE="vectors.db", SINGLE_SQLITE_FILE="", EMBED_DIM=4,
    )
    if layout == "single":
        single_create.create_root(cfg, issue_token=False)
    else:
        sql = factory.make_sql_store(cfg)
        bootstrap_local_user(sql, issue_token=False)
        sql.close()
        assert not list(root.glob("graph.db*"))
    return cfg


@pytest.mark.parametrize("layout", SQLITE)
def test_first_import_dimension(tmp_path, monkeypatch, layout):
    """차원이 다르면 표와 예약을 만들지 않는다. 설정을 고치면 같은 ZIP을 넣을 수 있다."""
    path = tmp_path / "pack.zip"
    with _target(tmp_path / "first", monkeypatch) as e:
        parts = _parts(e, path)
    root = tmp_path / "second"
    cfg = _empty_sqlite(root, monkeypatch, layout)
    cfg.openai_api_base = ""
    cfg.embed_dim = 3
    model = tmp_path / "toy.gguf"
    model.touch()
    cfg.local_gguf_path = str(model)
    metadata = {"general.architecture": "bert", "bert.embedding_length": "4"}
    llama = SimpleNamespace(metadata=metadata, close=lambda: None)
    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=lambda **kw: llama))
    assert importer.import_pack(cfg, path)["status"] == "checked"
    with pytest.raises(factory.LocalModelNotReadyError, match="EMBED_DIM"):
        importer.import_pack(cfg, path, apply=True)
    monkeypatch.setattr("opencrab.config.get_settings", lambda: cfg)
    args = ["packs", "import", str(path), "--apply"]
    refused = CliRunner().invoke(cli.main, args)
    assert refused.exit_code == 1 and json.loads(refused.stdout)["detail"] == "LocalModelNotReadyError"
    with closing(sqlite3.connect(cfg.single_sqlite_file or root / "opencrab.db")) as db:
        assert not db.execute("SELECT 1 FROM packs WHERE pack_id=?", (PACK,)).fetchone()
        if layout == "single":
            assert db.execute("SELECT name FROM sqlite_master WHERE name IN (?,?)",
                              ("vector_table_pending", cfg.vector_collection)).fetchall() == [("vector_table_pending",)]
        else:
            assert not (root / cfg.vector_db_file).exists()
    cfg.embed_dim = 4
    retried = CliRunner().invoke(cli.main, args)
    assert retried.exit_code == 0 and json.loads(retried.stdout)["status"] == "ready"
    model.unlink()
    cfg.openai_embed_model = "toy"
    _zip(path, parts | {name: b"" for name in FILES.values()})
    empty = importer.import_pack(cfg, path, "empty", apply=True)
    assert (empty["status"], empty["embed"]) == ("ready", 0)
    cfg.openai_api_base = "remote"
    _zip(path, parts)
    assert importer.import_pack(cfg, path, "copy", new_ids=True, apply=True)["status"] == "ready"


@pytest.mark.parametrize("layout", SQLITE)
def test_new_installation(tmp_path, monkeypatch, layout):
    """init만 한 폴더에 처음 불러온다. 내용이 있는데 벡터 표가 없으면 거부한다."""
    from opencrab.stores._data_folder import MissingStoreFileError

    path = tmp_path / "pack.zip"
    with _target(tmp_path / "first", monkeypatch) as e:
        _parts(e, path)
    root = tmp_path / "second"
    cfg = _empty_sqlite(root, monkeypatch, layout)
    assert importer.import_pack(cfg, path)["status"] == "checked"
    assert importer.import_pack(cfg, path, apply=True)["status"] == "ready"
    assert importer.import_pack(cfg, path)["blockers"]["id_conflict"]["vectors"] == 3
    if layout == "single":
        cfg.vector_collection = "other"
    else:
        for file in root.glob("vectors.db*"):
            file.unlink()
    with pytest.raises(AdminError, match="store_table_missing"):
        importer.import_pack(cfg, path, "copy", new_ids=True)
    if layout == "five":
        for file in (*root.glob("graph.db*"), *root.glob("doc_store.db*")):
            file.unlink()
        with pytest.raises(MissingStoreFileError):
            importer.import_pack(cfg, path, "copy", new_ids=True)


@needs_pg
def test_storage_form_pg(tmp_path, monkeypatch):
    """JSONB에 저장되는 수로 대조하고, 저장할 수 없는 글은 예약 전에 행마다 한 번 센다."""
    path = tmp_path / "pack.zip"
    with _target(tmp_path, monkeypatch, "pg") as e:
        parts = _parts(e, path)
        rows = _rows(path)
        props = [rows[axis][0][field] for axis, field in (
            ("nodes", "properties"), ("edges", "properties"), ("sources", "metadata")
        )]
        for fields in props:
            fields["extra"] = [1e23, -0.0]

        def write():
            _zip(path, parts | {FILES[axis]: _lines(items) for axis, items in rows.items()})

        write()
        assert importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True)["status"] == "ready"
        props[0]["extra"] = [{"key\x00": "x\x00"}]
        props[1]["extra"] = "value\x00"
        body = "text\x00"
        rows["sources"][0].update(text=body, text_sha256=hashlib.sha256(body.encode()).hexdigest())
        m = json.loads(parts[MANIFEST])
        m["description"] = "description\x00"
        parts[MANIFEST] = json.dumps(m)
        write()
        for apply in (False, True):
            result = importer.import_pack(e.cfg, path, "next", new_ids=True, apply=apply)
            assert result["error"] == "unsupported_nul" and result["blockers"] == {"unsupported_nul": 4}
            assert ownership.get_pack(e.sql, "next") is None


@needs_pg
def test_change_checks_data_directory(tmp_path, monkeypatch):
    """대조 직후 데이터 폴더의 결속을 잃으면 공개와 정리를 모두 멈춘다."""
    from opencrab.stores import _pg_data_dir

    path = tmp_path / "pack.zip"
    with _target(tmp_path, monkeypatch, "pg") as e:
        _parts(e, path)
        verify = importer._verify

        def mismatch(conn, names):
            raise _pg_data_dir.DataDirMismatchError

        def lose_binding(*args):
            verify(*args)
            monkeypatch.setattr(_pg_data_dir, "_compare", mismatch)

        monkeypatch.setattr(importer, "_verify", lose_binding)
        result = importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True)
        assert result["status"] == "creating"
        assert result["detail"] == result["cleanup_error"] == "DataDirMismatchError"
        assert ownership.get_pack(e.sql, "copy")["status"] == "creating"


@needs_pg
def test_schema_and_title_pg(tmp_path, monkeypatch):
    """확인과 쓰기가 같은 스키마의 표를 본다. 긴 제목은 확인에서 거부한다."""
    path = tmp_path / "pack.zip"
    with _target(tmp_path / "pg", monkeypatch, "pg") as e:
        parts = _parts(e, path)
        m = json.loads(parts[MANIFEST])
        m["transfer"]["title"] = "t" * 513
        _zip(path, parts | {MANIFEST: json.dumps(m)})
        with pytest.raises(AdminError, match="title_too_long"):
            importer.import_pack(e.cfg, path, "copy", new_ids=True)
        _zip(path, parts)
        e.cfg.embed_collection = other = "t1396_" + e._pg.schema
        e._pg.q(f"CREATE TABLE public.{other} (node_id TEXT, pack_id TEXT)")
        try:
            with pytest.raises(ValueError, match="layout mismatch"):
                importer.import_pack(e.cfg, path, "copy", new_ids=True)
        finally:
            e._pg.q(f"DROP TABLE public.{other}")
        with pytest.raises(AdminError, match="store_table_missing"):
            importer.import_pack(e.cfg, path, "copy", new_ids=True)


@contextmanager
def _empty_pg(root, monkeypatch):
    import uuid

    from sqlalchemy import create_engine, text

    from opencrab.auth import bootstrap_local_user
    from opencrab.stores._pg_url import normalize_pg_url, pg_connect_args
    from opencrab.stores.pg_doc_store import PgDocStore
    from opencrab.stores.pg_graph_store import PGGraphStore
    from tests._version_pg_env import admin_engine, scoped_url

    schema = "t1396_" + uuid.uuid4().hex[:10]
    root.mkdir()
    monkeypatch.setenv("LOCAL_DATA_DIR", str(root))
    url = scoped_url(schema)
    cfg = SimpleNamespace(storage_mode="pg", single_sqlite_file="", is_local=False, postgres_url=url,
                          local_data_dir=str(root), vector_backend_resolved="pgvector", embed_collection="v_" + schema,
                          embed_dim=4, openai_embed_model="toy", openai_api_bases=["remote"],
                          pg_ef_search=40, write_lock_timeout=5.0)
    admin = admin_engine()
    engine = create_engine(normalize_pg_url(url), connect_args=pg_connect_args(url))
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    try:
        monkeypatch.setattr(export, "_PG_SCHEMA", schema)
        monkeypatch.setattr(factory, "_get_pg_engine", lambda _: engine)
        monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda _: _embed)
        monkeypatch.setattr(factory, "make_graph_store", lambda _: PGGraphStore(engine, schema=schema))
        monkeypatch.setattr(factory, "make_doc_store", lambda _: PgDocStore(engine, schema=schema))
        with closing(factory.make_sql_store(cfg)) as sql:
            bootstrap_local_user(sql, issue_token=False)

        def tables():
            with engine.connect() as conn:
                query = text("SELECT tablename FROM pg_tables WHERE schemaname=current_schema()")
                return set(conn.execute(query).scalars())

        yield cfg, tables
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@needs_pg
def test_new_installation_pg(tmp_path, monkeypatch):
    """등록부만 초기화한 새 스키마에서 확인은 표를 만들지 않고 적용은 새 팩을 완성한다."""
    path = tmp_path / "pack.zip"
    with monkeypatch.context() as m, _target(tmp_path / "sender", m) as e:
        _parts(e, path)
    with _empty_pg(tmp_path / "receiver", monkeypatch) as (cfg, tables):
        before = tables()
        content = {"graph_nodes", "graph_edges", "doc_nodes", "doc_sources", cfg.embed_collection}
        assert {"users", "packs"} <= before and not content & before
        plan = importer.import_pack(cfg, path, "copy")
        assert plan["status"] == "checked" and tables() == before
        assert importer.import_pack(cfg, path, "copy", apply=True) == dict(plan, status="ready")
        assert content <= tables()
        assert export.export_pack(cfg, "copy", tmp_path / "again.zip")["nodes"] == plan["nodes"]


@needs_pg
@pytest.mark.parametrize("apply", [False, True])
def test_lost_content_pg(tmp_path, monkeypatch, apply):
    """적재 시각이 남았으면 내용 표가 모두 없어도 새 설치가 아니다."""
    path = tmp_path / "pack.zip"
    with _target(tmp_path, monkeypatch, "pg") as e:
        _parts(e, path)
        pg = e._pg
        assert pg.q("SELECT 1 FROM packs WHERE ingested_at IS NOT NULL")
        pg.q(f"DROP TABLE graph_nodes,graph_edges,doc_nodes,doc_sources,{e.cfg.embed_collection} CASCADE")

        def snapshot():
            return (pg.q("SELECT tablename FROM pg_tables WHERE schemaname=current_schema() ORDER BY 1"),
                    pg.q("SELECT * FROM packs ORDER BY pack_id"))

        before = snapshot()
        monkeypatch.setattr(cli, "_make_stores", lambda *a, **kw: pytest.fail("저장소 생성을 시도했다"))
        with pytest.raises(AdminError, match="store_table_missing"):
            importer.import_pack(e.cfg, path, "copy", apply=apply)
        assert snapshot() == before


@pytest.mark.parametrize("layout", LAYOUTS)
def test_source_vector_user(tmp_path, monkeypatch, layout):
    """원문 벡터의 사용자만 바뀐 팩은 공개하지 않는다."""
    path = tmp_path / "pack.zip"
    with _target(tmp_path, monkeypatch, layout) as e:
        _parts(e, path)
        changed = []

        def change(axis, count):
            if axis != "edges":
                return
            table = e.vec._table
            if layout == "pg":
                rows = e._pg.q(f"UPDATE {table} SET metadata=jsonb_set(metadata,'{{user_id}}',to_jsonb('other'::text)) "
                               "WHERE pack_id='copy' AND metadata ? 'user_id' RETURNING node_id")
                changed.extend(rows)
            else:
                from opencrab.stores.sqlite_vec_store import replace_vector_metadata

                conn = e.vec._conn
                rows = conn.execute(f"SELECT node_id,metadata FROM {table} WHERE pack_id='copy'").fetchall()
                for key, raw in rows:
                    meta = json.loads(raw)
                    if "user_id" in meta:
                        meta["user_id"] = "other"
                        assert replace_vector_metadata(conn, table, key, "copy", json.dumps(meta))
                        changed.append(key)
                conn.commit()

        result = importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True, progress=change)
        assert len(changed) == 1
        assert result["status"] == "partial" and result["error"] == "verification_failed"
        assert "copy" not in read_scope(e.sql, e.principal)


def test_fork_rules(tmp_path, monkeypatch):
    """옛 별칭과 신원 필드, 긴 원문 id와 이름의 충돌을 복제와 같이 다룬다."""
    path, again = tmp_path / "pack.zip", tmp_path / "again.zip"
    old, long = "옛 팩", "j" * 300
    with _target(tmp_path, monkeypatch) as e:
        parts = _parts(e, path)
        rows = _rows(path)
        m = json.loads(parts[MANIFEST])
        m["pack_id"] = old
        for row in rows["nodes"] + rows["edges"]:
            row["properties"].update(pack_id=old, pack=old)
        rows["nodes"][0]["properties"].update(node_type="Document", document_id="dataset:" + old)
        rows["edges"][0]["properties"].update(from_type="Document", user_id=None)
        source = rows["sources"][0]
        source["metadata"].update(pack_id=old, pack=old)
        rows["sources"].append(dict(source, id=long, metadata={"source": old, "pack": "other"}))

        def write():
            data = {FILES[axis]: _lines(items) for axis, items in rows.items()}
            _zip(path, data | {MANIFEST: json.dumps(m)})

        write()
        with pytest.raises(AdminError, match="invalid_pack_id"):
            importer.import_pack(e.cfg, path)
        for fresh in (False, True):
            with pytest.raises(AdminError, match="ambiguous_id"):
                importer.import_pack(e.cfg, path, "a", new_ids=fresh)
        result = importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True)
        assert result["status"] == "ready" and result["notes"]["leftover_ids"] == 0, result
        export.export_pack(e.cfg, "copy", again)
        done = _rows(again)
        assert any(row["id"].startswith(long) for row in done["sources"])
        for axis, items in done.items():
            for row in items:
                props = row["metadata" if axis == "sources" else "properties"]
                assert props["pack_id"] == "copy"
                assert not {"pack", "node_type", "from_type"} & props.keys()
        rows["nodes"][0]["properties"]["pack"] = "other"
        rows["edges"][0]["properties"]["pack"] = "other"
        source["metadata"]["pack"] = "other"
        write()
        result = importer.import_pack(e.cfg, path, "next", new_ids=True)
        assert {
            (r["type"], *r["reason"], r["count"]) for r in result["blockers"]["grammar_mismatch"]
        } == {(kind, "pack", 1) for kind in ("Document", "cites", "source")}


@pytest.mark.parametrize("fresh", [False, True])
@pytest.mark.parametrize("layout", LAYOUTS)
def test_absent_anchor(tmp_path, monkeypatch, layout, fresh):
    """앵커 노드가 없는 팩도 이름을 바꾸면 참조가 새 앵커를 가리킨다. 복제한 결과와 같다."""
    from opencrab.pack import fork

    path, again = tmp_path / "pack.zip", tmp_path / "again.zip"

    def refs(rows):
        # 이름을 바꾸거나 복제해도 id의 앞은 그대로다.
        found = {(axis, row["id"].partition("~")[0], (row.get("metadata") or row["properties"]).get("document_id"))
                 for axis in ("nodes", "sources") for row in rows[axis]}
        return {ref for ref in found if ref[2]}

    with monkeypatch.context() as m, _target(tmp_path / "first", m, layout) as e:
        ownership.create_pack(e.sql, e.user_id, GARDEN)
        with principal_scope(e.principal):
            props = {"title": "leaf", "document_id": ANCHOR, "extra": [ANCHOR]}
            e.builder.add_node("resource", "Document", "leaf", props, pack_id=GARDEN)
            e.source("note", "violet", pack=GARDEN, metadata={"document_id": ANCHOR})
            export.export_pack(e.cfg, GARDEN, path)
            copied = fork.fork_pack(e.sql, e.graph, e.docs, e.vec, e._hybrid, e.builder,
                                    principal=e.principal, src_pack_id=GARDEN, new_pack_id="pond")
            assert copied["status"] == "ok", copied
        export.export_pack(e.cfg, "pond", again)
        wanted = refs(_rows(again))
    assert {ref for *_, ref in wanted} == {"dataset:pond"} and ("sources", "note", "dataset:pond") in wanted
    rows = _rows(path)
    assert ANCHOR not in {row["id"] for row in rows["nodes"]}
    again.unlink()
    with _target(tmp_path / "second", monkeypatch, layout) as e:
        ownership.create_pack(e.sql, e.user_id, GARDEN)
        with principal_scope(e.principal):
            e.builder.add_node("resource", "Dataset", ANCHOR, {"name": "other"}, pack_id=GARDEN)
        other = tmp_path / "other.zip"
        export.export_pack(e.cfg, GARDEN, other)
        before = _rows(other)
        other.unlink()
        result = importer.import_pack(e.cfg, path, "pond", new_ids=fresh, apply=True)
        assert result["status"] == "ready", result
        assert result["nodes"] == len(rows["nodes"]) and result["sources"] == 1
        assert result["embed"] == len({row["id"] for axis in ("nodes", "sources") for row in rows[axis]})
        assert result["notes"]["leftover_ids"] == 1  # 중첩된 값은 바꾸지 않고 센다.
        export.export_pack(e.cfg, "pond", again)
        assert refs(_rows(again)) == wanted
        export.export_pack(e.cfg, GARDEN, other)
        assert _rows(other) == before


@pytest.mark.parametrize("fresh", [False, True])
def test_absent_anchor_same_name(tmp_path, monkeypatch, fresh):
    """이름을 바꾸지 않으면 앵커 참조는 그대로고, 파생 본문의 출처는 제 id를 따른다."""
    path, again = tmp_path / "pack.zip", tmp_path / "again.zip"
    with monkeypatch.context() as m, _target(tmp_path / "first", m) as e:
        ownership.create_pack(e.sql, e.user_id, GARDEN)
        with principal_scope(e.principal):
            for space, kind, key, props in (
                ("resource", "Document", "leaf", {"title": "leaf", "document_id": ANCHOR}),
                ("evidence", "TextUnit", ANCHOR + "#text", {"text": "violet", "source_id": ANCHOR}),
            ):
                e.builder.add_node(space, kind, key, props, pack_id=GARDEN)
        assert export.export_pack(e.cfg, GARDEN, path)["nodes"] == 2
    with _target(tmp_path / "second", monkeypatch) as e:
        result = importer.import_pack(e.cfg, path, new_ids=fresh, apply=True)
        assert (result["status"], result["embed"], result["notes"]["leftover_ids"]) == ("ready", 2, 0), result
        export.export_pack(e.cfg, GARDEN, again)
        if not fresh:
            assert _rows(again) == _rows(path)
        text, leaf = _rows(again)["nodes"]
        tail = leaf["id"].removeprefix("leaf")
        assert bool(tail) == fresh and leaf["properties"]["document_id"] == ANCHOR
        assert (text["id"], text["properties"]["source_id"]) == (ANCHOR + "#text" + tail, ANCHOR + tail)


def test_reimport_own_anchor(tmp_path, monkeypatch):
    """지운 팩을 같은 이름으로 넣을 때 방금 쓴 자기 앵커는 충돌하지 않는다."""
    path, backups = tmp_path / "pack.zip", tmp_path / "backups"
    backups.mkdir()
    with _target(tmp_path, monkeypatch, "single") as e:
        _seed(e, path)
        plan = delete_plan.plan(e.cfg, e.principal, GARDEN)
        assert delete_plan.apply(e.cfg, _opened(e), plan, plan_sha256=plan.sha256, backup_to=str(backups))["ok"]
        assert importer.import_pack(e.cfg, path, apply=True)["status"] == "ready"
        assert e.graph.get_node("Dataset", ANCHOR)["pack_id"] == GARDEN


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("rename", [False, True])
def test_anchor_owner(tmp_path, monkeypatch, layout, rename):
    """대조 뒤에 다른 팩이 원문의 앵커 자리를 쓰면 잠금 안에서 확인하고 미완료로 남긴다."""
    path = tmp_path / "pack.zip"
    with _target(tmp_path, monkeypatch, layout) as e:
        parts = _parts(e, path)
        source = _rows(path)["sources"][0]
        manifest = json.loads(parts[MANIFEST])
        manifest["pack_id"] = GARDEN
        source["metadata"].update(pack_id=GARDEN, document_id=ANCHOR)
        _zip(path, {MANIFEST: json.dumps(manifest), FILES["nodes"]: b"", FILES["edges"]: b"",
                    FILES["sources"]: _lines([source])})
        dst = "pond" if rename else GARDEN
        key = ownership.anchor_node_id(dst)
        verify, slots = importer._verify, importer._slots
        checks = []

        def inspect(graph, docs, vec, table, keys, *args, **kw):
            if key in keys:
                checks.append(held_write_lock_dir() is not None)
            return slots(graph, docs, vec, table, keys, *args, **kw)

        def occupy(*args):
            verify(*args)
            assert held_write_lock_dir() is None
            assert e.node(key)["stores"]["graph"] == "ok"

        monkeypatch.setattr(importer, "_verify", occupy)
        monkeypatch.setattr(importer, "_slots", inspect)
        result = importer.import_pack(e.cfg, path, dst, new_ids=True, apply=True)
        assert (result["status"], result.get("error")) == ("partial", "reservation_lost")
        assert checks == [False, True]
        assert ownership.get_pack(e.sql, dst)["status"] == "partial"
        assert dst not in read_scope(e.sql, e.principal)


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("fresh", [False, True])
def test_same_anchor_conflict(tmp_path, monkeypatch, layout, fresh):
    """같은 이름도 최상위 참조가 있으면 남의 앵커를 거부한다. 중첩 값만 있으면 넣는다."""
    path = tmp_path / "pack.zip"
    with monkeypatch.context() as m, _target(tmp_path / "first", m) as e:
        ownership.create_pack(e.sql, e.user_id, GARDEN)
        with principal_scope(e.principal):
            props = {"title": "leaf", "document_id": ANCHOR, "extra": [ANCHOR]}
            e.builder.add_node("resource", "Document", "leaf", props, pack_id=GARDEN)
        export.export_pack(e.cfg, GARDEN, path)
    with _target(tmp_path / "second", monkeypatch, layout) as e:
        assert e.node(ANCHOR)["stores"]["graph"] == "ok"
        for apply in (False, True):
            result = importer.import_pack(e.cfg, path, new_ids=fresh, apply=apply)
            assert (result.get("error"), result.get("detail")) == ("id_conflict", "--pack-id"), result
            assert result["blockers"]["id_conflict"]["nodes"] == 1
            assert ownership.get_pack(e.sql, GARDEN) is None
        with zipfile.ZipFile(path) as z:
            parts = {name: z.read(name) for name in (MANIFEST, *FILES.values())}
        rows = _rows(path)["nodes"]
        del rows[0]["properties"]["document_id"]
        _zip(path, parts | {FILES["nodes"]: _lines(rows)})
        renamed = importer.import_pack(e.cfg, path, "pond", new_ids=fresh)
        assert renamed["status"] == "checked" and renamed["notes"]["leftover_ids"] == 1
        result = importer.import_pack(e.cfg, path, new_ids=fresh, apply=True)
        assert (result["status"], result["embed"]) == ("ready", 1)


def test_derived_text_with_taken_anchor(tmp_path, monkeypatch):
    """파생 본문의 출처가 새 id를 따르면 남이 앵커 자리를 써도 넣는다. 그대로면 남의 노드를 가리키므로 거절한다."""
    path, again = tmp_path / "pack.zip", tmp_path / "again.zip"
    with monkeypatch.context() as m, _target(tmp_path / "first", m) as e:
        ownership.create_pack(e.sql, e.user_id, GARDEN)
        with principal_scope(e.principal):
            e.builder.add_node("evidence", "TextUnit", ANCHOR + "#text", {"text": "violet", "source_id": ANCHOR},
                               pack_id=GARDEN)
        export.export_pack(e.cfg, GARDEN, path)
    with _target(tmp_path / "second", monkeypatch) as e:
        assert e.node(ANCHOR)["stores"]["graph"] == "ok"
        assert importer.import_pack(e.cfg, path)["error"] == "id_conflict"
        result = importer.import_pack(e.cfg, path, new_ids=True, apply=True)
        assert result["status"] == "ready", result
        export.export_pack(e.cfg, GARDEN, again)
        text, = _rows(again)["nodes"]
        assert text["properties"]["source_id"] == text["id"].replace("#text", "") != ANCHOR


def test_conflict_hints(tmp_path, monkeypatch):
    """앵커가 충돌하면 새 이름을, 다른 id가 충돌하면 새 id를 권한다. 권한 것을 함께 주면 된다."""
    path = tmp_path / "pack.zip"
    with monkeypatch.context() as m, _target(tmp_path / "first", m) as e:
        ownership.create_pack(e.sql, e.user_id, GARDEN)
        with principal_scope(e.principal):
            for kind, key, props in (("Dataset", ANCHOR, {"name": "flower"}),
                                     ("Document", "leaf", {"title": "leaf", "document_id": ANCHOR})):
                e.builder.add_node("resource", kind, key, props, pack_id=GARDEN)
        export.export_pack(e.cfg, GARDEN, path)
    rows = _rows(path)["nodes"]
    with zipfile.ZipFile(path) as z:
        parts = {name: z.read(name) for name in (MANIFEST, *FILES.values())}
    with _target(tmp_path / "second", monkeypatch) as e:
        e.node(ANCHOR)
        assert importer.import_pack(e.cfg, path)["detail"] == "--pack-id"  # ZIP에 앵커가 있다.
        e.node("leaf")
        for kept in (rows, [row for row in rows if row["id"] == "leaf"]):
            _zip(path, parts | {FILES["nodes"]: _lines(kept)})
            result = importer.import_pack(e.cfg, path)
            assert (result["error"], result["detail"]) == ("id_conflict", "--new-ids --pack-id"), result
            assert result["blockers"]["id_conflict"] == {"nodes": 2, "documents": 2, "sources": 0, "vectors": 2}
            assert importer.import_pack(e.cfg, path, "pond", new_ids=True)["status"] == "checked"


def test_new_name_with_own_anchor_id(tmp_path, monkeypatch):
    """참조가 없어도 ZIP의 다른 노드가 새 앵커의 id를 쓰면 거절한다. 넣으면 그 팩을 복제할 수 없다."""
    path = tmp_path / "pack.zip"
    with monkeypatch.context() as m, _target(tmp_path / "first", m) as e:
        ownership.create_pack(e.sql, e.user_id, GARDEN)
        with principal_scope(e.principal):
            e.builder.add_node("resource", "Document", "dataset:pond", {"title": "leaf"}, pack_id=GARDEN)
        export.export_pack(e.cfg, GARDEN, path)
    with _target(tmp_path / "second", monkeypatch) as e:
        with pytest.raises(AdminError, match="duplicate_id"):
            importer.import_pack(e.cfg, path, "pond")
        assert importer.import_pack(e.cfg, path, "pond", new_ids=True)["status"] == "checked"


def test_taken_anchor(tmp_path, monkeypatch):
    """이름을 바꿔도 참조가 있을 때만 없는 앵커의 자리를 검사한다."""
    path = tmp_path / "pack.zip"
    with _target(tmp_path, monkeypatch) as e:
        parts = _parts(e, path)
        rows = _rows(path)
        assert "dataset:" + PACK not in {row["id"] for row in rows["nodes"]}
        e.node("dataset:taken")
        e.node("dataset:free")
        assert importer.import_pack(e.cfg, path, "taken", new_ids=True)["status"] == "checked"
        rows["edges"][0]["properties"]["node_id"] = ownership.anchor_node_id(PACK)
        _zip(path, parts | {FILES["edges"]: _lines(rows["edges"])})
        result = importer.import_pack(e.cfg, path, "taken", new_ids=True)
        assert (result.get("error"), result.get("detail")) == ("id_conflict", "--pack-id"), result
        assert result["blockers"]["id_conflict"]["nodes"] == 1
        # 없는 앵커의 길이는 이름을 막지 않는다.
        longest = "봄" * ownership.PACK_ID_COLUMN_LIMIT
        assert importer.import_pack(e.cfg, path, longest, new_ids=True)["status"] == "checked"
        assert importer.import_pack(e.cfg, path, "pond", new_ids=True)["status"] == "checked"
        m = json.loads(parts[MANIFEST])
        m["pack_id"] = "free"
        for axis in ("nodes", "edges"):
            for row in rows[axis]:
                row["properties"]["pack_id"] = "free"
        for row in rows["sources"]:
            row["metadata"]["pack_id"] = "free"
        _zip(path, {FILES[axis]: _lines(items) for axis, items in rows.items()} | {MANIFEST: json.dumps(m)})
        assert importer.import_pack(e.cfg, path, new_ids=True)["status"] == "checked"
        rows["edges"][0]["properties"]["node_id"] = "dataset:free"
        rows["nodes"].append(dict(rows["nodes"][0], id="dataset:pond"))
        _zip(path, {FILES[axis]: _lines(items) for axis, items in rows.items()} | {MANIFEST: json.dumps(m)})
        with pytest.raises(AdminError, match="duplicate_id"):
            importer.import_pack(e.cfg, path, "pond")
        assert importer.import_pack(e.cfg, path, "pond", new_ids=True)["status"] == "checked"


@pytest.mark.parametrize("holder", ["journal", "delete", "loader"])
def test_held_name(tmp_path, monkeypatch, holder):
    """등록 행이 없어도 삭제나 적재 기록이 쥔 이름은 확인에서 거부한다."""
    path = tmp_path / "pack.zip"
    with _target(tmp_path, monkeypatch, "five" if holder == "journal" else "single") as e:
        _parts(e, path)
        if holder == "journal":
            from opencrab.pack.delete_journal import journal_path

            journal = journal_path(e.d, "held")
            journal.parent.mkdir()
            journal.write_text("{}")
        else:
            conn = e.graph._conn
            if holder == "delete":
                conn.execute(
                    "INSERT INTO pack_delete_operations VALUES('1','held',?,NULL,'pending',NULL,NULL)", ("0" * 32,)
                )
                conn.execute(
                    "INSERT INTO pack_delete_operations VALUES('2','ended',?,NULL,'committed','{}','{}')",
                    ("1" * 32,),
                )
            else:
                conn.execute("CREATE TABLE version_loader_builds(pack_id)")
                conn.execute("INSERT INTO version_loader_builds VALUES('held')")
            conn.commit()
        result = importer.import_pack(e.cfg, path, "held", new_ids=True)
        assert result.get("error") == "pack_taken" and result["detail"] == "--pack-id"
        assert importer.import_pack(e.cfg, path, "ended", new_ids=True)["status"] == "checked"


def test_limits(tmp_path, monkeypatch):
    """묶음은 UTF-8 바이트로 센다. 문법 오류는 100가지까지만 나눈다."""
    path = tmp_path / "pack.zip"
    with _target(tmp_path, monkeypatch) as e:
        parts = _parts(e, path)
        rows = _rows(path)
        body = "가" * 200_000
        digest = hashlib.sha256(body.encode()).hexdigest()
        sources = [dict(rows["sources"][0], id=f"k{i}", text=body, text_sha256=digest) for i in range(3)]
        _zip(path, parts | {FILES["sources"]: _lines(sources)})
        steps = []
        result = importer.import_pack(
            e.cfg, path, "copy", new_ids=True, apply=True, progress=lambda *step: steps.append(step)
        )
        assert result["status"] == "ready"
        assert steps[:3] == [("sources", n) for n in (1, 2, 3)]
        nodes = [dict(rows["nodes"][0], id=f"n{i}", node_type=f"Kind{i}") for i in range(103)]
        _zip(path, parts | {FILES["nodes"]: _lines(nodes), FILES["edges"]: b""})
        kinds = importer.import_pack(e.cfg, path, "next", new_ids=True)["blockers"]["grammar_mismatch"]
        assert len(kinds) == 101 and kinds[-1] == {"type": None, "reason": ["more"], "count": 3}


@contextmanager
def _empty(root, monkeypatch, layout):
    """빈 설치와 같은 임베딩 함수를 준비한다."""
    import uuid

    # 노드의 검색 글에 소유자 id가 들어가므로 두 설치에서 같은 시험 사용자를 만든다.
    monkeypatch.setattr("opencrab.auth.uuid", SimpleNamespace(uuid4=lambda: uuid.UUID(int=1)))
    monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda cfg: _embed)
    if layout == "pg":
        with _empty_pg(root, monkeypatch) as (cfg, _):
            yield cfg
    else:
        yield _empty_sqlite(root, monkeypatch, layout)


@contextmanager
def _tools(cfg, monkeypatch):
    from unittest.mock import MagicMock

    from opencrab.auth import get_local_user
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.ontology.query import HybridQuery

    with closing(cli._make_stores(cfg, sql=True, graph=True, doc=True, vector=True)) as st:
        st.hybrid = HybridQuery(st.vector, st.graph, doc_store=st.doc)
        builder = OntologyBuilder(st.graph, st.doc, st.sql, vec=st.vector)
        ctx = dict(sql=st.sql, graph=st.graph, docs=st.doc, vector=st.vector, hybrid=st.hybrid,
                   builder=builder, billing=MagicMock(), impact=MagicMock())
        monkeypatch.setattr("opencrab.mcp.tools._get_context", lambda: ctx)
        with principal_scope(get_local_user(st.sql)):
            yield SimpleNamespace(_hybrid=st.hybrid, builder=builder, sql=st.sql)


@pytest.mark.parametrize("layout", LAYOUTS)
def test_hangul_roundtrip(tmp_path, monkeypatch, layout):
    """한글 제목으로 만든 팩을 빈 설치에 옮겨 행과 검색 결과를 대조한다."""
    from opencrab.mcp.tools import pack_create

    pack = "봄-정원"
    path, again = tmp_path / "garden.zip", tmp_path / "again.zip"

    def scores(e):
        found = {r.node_id: r.score for r in e._hybrid.query("violet", pack_ids=[pack], use_rerank=False)}
        assert len(found) == 4
        if layout == "pg":
            # JSONB가 키의 차례를 바꾸므로 속성이 여럿인 앵커는 임베딩한 글이 원본과 다르다.
            del found["dataset:" + pack]
        return pytest.approx(found)

    with monkeypatch.context() as m, _empty(tmp_path / "first", m, layout) as cfg:
        with _tools(cfg, m) as e:
            made = pack_create(title="봄 정원", text="violet garden", text_as_node=False)
            assert made["pack_id"] == pack, made
            for key in ("violet", "leaf"):
                e.builder.add_node("resource", "Document", key, {"title": key}, pack_id=pack)
            e.builder.add_edge("resource", "violet", "cites", "resource", "leaf", pack_id=pack)
            answer = scores(e)
        original = export.export_pack(cfg, pack, path)
        assert original["nodes"] >= 3 and original["edges"] and original["sources"]
    with _empty(tmp_path / "second", monkeypatch, layout) as cfg:
        plan = importer.import_pack(cfg, path)
        assert plan["status"] == "checked"
        assert importer.import_pack(cfg, path, apply=True) == dict(plan, status="ready")
        restored = export.export_pack(cfg, pack, again)
        for axis in FILES:
            assert original[axis] == plan[axis] == restored[axis]
        assert _rows(path) == _rows(again)
        with _tools(cfg, monkeypatch) as e:
            assert ownership.get_pack(e.sql, pack)["title"] == "봄 정원"
            assert scores(e).expected == answer


@pytest.mark.parametrize("layout", LAYOUTS)
def test_hangul_creation(tmp_path, monkeypatch, layout):
    """직접 지정한 한글 이름으로 만들고 갈래내고 적재한다. 갈래도 옮길 수 있다."""
    from opencrab.mcp.tools import pack_create, pack_fork, pack_ingest

    path = tmp_path / "fork.zip"
    with _empty(tmp_path / "new", monkeypatch, layout) as cfg:
        with _tools(cfg, monkeypatch):
            assert pack_create(title="정원", pack_id="정원1")["pack_id"] == "정원1"
            assert "error" not in pack_ingest(pack_id="정원1", text="violet")
            for name, wanted in (("갈래", "갈래"), (None, "정원1-fork")):
                forked = pack_fork("정원1", new_pack_id=name)
                assert (forked.get("status"), forked.get("pack_id")) == ("ok", wanted), forked
            assert pack_ingest(pack_id="새팩", create_if_missing=True, text="violet")["created"]
        assert export.export_pack(cfg, "갈래", path)["nodes"] == 2
        assert importer.import_pack(cfg, path)["error"] == "pack_taken"
        assert importer.import_pack(cfg, path, "옮긴-갈래", new_ids=True, apply=True)["status"] == "ready"


@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("bad", [
    normalize("NFD", "비공개"), "비공개/꽃", "비공개..꽃", "비공개 꽃", "비공개\n", "비공개" * 86,
])
def test_import_id_detail(tmp_path, monkeypatch, override, bad):
    """거절한 답은 규칙과 바꾸는 방법을 알리고 받은 이름을 되풀이하지 않는다."""
    path = tmp_path / "pack.zip"
    with _target(tmp_path, monkeypatch) as e:
        parts = _parts(e, path)
        args = ["--pack-id", bad] if override else []
        if not override:
            parts[MANIFEST] = json.dumps(dict(json.loads(parts[MANIFEST]), pack_id=bad))
            _zip(path, parts)
        monkeypatch.setattr("opencrab.config.get_settings", lambda: e.cfg)
        result = CliRunner().invoke(cli.main, ["packs", "import", str(path), *args])
        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload["error"] == "invalid_pack_id"
        for word in ("--pack-id", "256" if len(bad) > 256 else "NFC"):
            assert word in payload["detail"]
        assert "비공개" not in normalize("NFC", result.output)
        parts[MANIFEST] = json.dumps(dict(json.loads(parts[MANIFEST]), pack_id=" "))
        _zip(path, parts)
        with pytest.raises(AdminError) as caught:
            importer.import_pack(e.cfg, path, "copy")
        assert caught.value.payload() == {"error": "invalid_pack_id", "detail": "the archive has no pack_id"}


@pytest.mark.parametrize("layout", LAYOUTS)
def test_legacy_pack_name(tmp_path, monkeypatch, layout):
    """규칙보다 먼저 만든 이름의 팩도 내보내고, 이름을 주면 옮기고, 지울 수 있다."""
    from opencrab.pack import fork

    old = normalize("NFD", "옛정원")
    path = tmp_path / "old.zip"
    with _target(tmp_path, monkeypatch, layout) as e:
        ownership.create_pack(e.sql, e.user_id, old)
        e.node("leaf", pack=old)
        assert fork._requested_slug(old, None) == old + "-fork"
        assert export.export_pack(e.cfg, old, path)["nodes"] == 1
        with pytest.raises(AdminError, match="invalid_pack_id"):
            importer.import_pack(e.cfg, path)
        e.delete(old)
        assert not e.graph.get_nodes_by_id("leaf")
        assert importer.import_pack(e.cfg, path, "새정원", apply=True)["status"] == "ready"


@pytest.mark.parametrize("layout", LAYOUTS)
def test_an_import_with_new_ids_keeps_a_node_id_property(tmp_path, monkeypatch, layout):
    """#1462: 원본에 적힌 것만 새 id로 바꿔 싣는다."""
    path = tmp_path / "garden.zip"
    with _target(tmp_path, monkeypatch, layout) as e:
        with principal_scope(e.principal):
            for key, extra in (("tree", {"node_id": "tree"}), ("leaf", {})):
                assert e.builder.add_node("concept", "Concept", key, {"name": key, **extra}, pack_id=PACK)["stores"]["graph"] == "ok"
        export.export_pack(e.cfg, PACK, path)
        assert importer.import_pack(e.cfg, path, "copy", new_ids=True, apply=True)["status"] == "ready"
        made = {row["props"].get("name"): row["props"] for row in e.graph.export_nodes_scoped(["copy"], 100)}
        assert made["tree"]["node_id"] == made["tree"]["id"] != "tree" and "node_id" not in made["leaf"]
