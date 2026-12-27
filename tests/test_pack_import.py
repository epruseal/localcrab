"""팩 불러오기의 왕복, 확인, 예약과 복구를 시험한다."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
import zipfile
from contextlib import contextmanager
from types import SimpleNamespace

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
from tests.test_pack_export import LAYOUTS, PACK, SQLITE, _registry, store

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
        _zip(path, parts | {src: parts[src].replace(b'"s1"', b'"' + b"j" * 250 + b'"')})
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
            assert r["status"] == "partial" and "packs delete" in r["retry"]
        assert "copy" not in read_scope(e.sql, e.principal)
        assert "copy" not in {p["pack_id"] for p in ownership.list_packs_for(e.sql, e.principal)}
        scope = list(read_scope(e.sql, e.principal))
        assert all(
            r["metadata"]["pack_id"] != "copy"
            for r in e.vec.query("source", where={"pack_id": {"$in": scope}})
        )
        row = ownership.get_pack(e.sql, "copy")
        assert "forked_from" not in ownership.origin_fields(row, e.user_id)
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

        r = importer.import_pack(e.cfg, path, "lost", new_ids=True, apply=True, progress=drop)
        assert r.get("error") == "verification_failed" and r["status"] == "partial", r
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

        def slots(g, d, v, table, keys, *args):
            if held_write_lock_dir() is None:
                sizes.append(len(keys))
            return original(g, d, v, table, keys, *args)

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
        assert r["status"] == "ready" and sizes == [256, 4]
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
