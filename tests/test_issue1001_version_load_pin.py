"""A load call keeps one pack incarnation from its first write unit to its last (#1001).

``load_versions`` writes each line in its own transaction. The commands ``ingest`` and ``extract``
release ``write.lock`` between two files. The pack can be deleted and made again under the same name
in between. The rest of the call must not reach the new pack. Synthetic data only.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from click.testing import CliRunner

from opencrab import cli
from opencrab.auth import principal_scope
from opencrab.pack import load as pack_load
from opencrab.pack import load_versions as lv
from opencrab.pack.ownership import create_pack
from opencrab.versions import entry
from tests._version_env import PACK, VersionEnv, law_item
from tests._version_pg_env import PG_URL
from tests.test_versions_write_pg import PgWrites

BUILD = {"id": "build-1", "built_at": "2026-12-01T00:00:00Z"}
IDS = ("law:L:1", "law:L:2", "law:L:3")


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(
    not PG_URL, reason="OPENCRAB_PG_TEST_URL not set"))])
def env(request, tmp_path, monkeypatch):
    if request.param == "sqlite":
        e = VersionEnv(tmp_path / "store", monkeypatch)
        e.names = lambda sql: {row[0] for row in e.conn.execute(sql)}
    else:
        monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
        e = PgWrites(prefix="t1001")
        e.names = lambda sql: {row[0] for row in e.q(sql)}
        try:
            e.prepare(tmp_path)
        except BaseException:
            e.close()
            raise
    yield e
    e.close()


def drop(e) -> None:
    with principal_scope(e.principal):
        pack_load.delete_pack(PACK, e.graph, e.docs, e.vec, sql=e.sql)
    assert not e.names(f"SELECT pack_id FROM packs WHERE pack_id = '{PACK}'")


def remake(e) -> None:
    """A real deletion, then a new pack of the same owner under the same name."""
    before = e.names(f"SELECT incarnation FROM packs WHERE pack_id = '{PACK}'")
    drop(e)
    assert create_pack(e.sql, e.user_id, PACK) == PACK
    assert e.names(f"SELECT incarnation FROM packs WHERE pack_id = '{PACK}'") != before


def versions_file(e, *ids: str, **fields):
    path = e.next_input_path("versions.jsonl")
    path.write_text("".join(json.dumps({"build": BUILD, "items": [law_item(i, body=f"text of {i}", **fields)]}) + "\n"
                            for i in ids), encoding="utf-8")
    return path


def load(e, path, *, pack: str = PACK, **kwargs):
    with principal_scope(e.principal):
        return lv.load_versions(pack, path, graph=e.graph, docs=e.docs, vec=e.vec, sql=e.sql, **kwargs)


def before_call(monkeypatch, number: int, action) -> None:
    """Run ``action`` before the loader's version write call ``number`` (from 1)."""
    real, seen = entry.record, []

    def record(*args, **kwargs):
        seen.append(1)
        if len(seen) == number:
            action()
        return real(*args, **kwargs)

    monkeypatch.setattr(entry, "record", record)


def left(e) -> dict[str, int]:
    """The rows that a version write makes. No other pack of the store has any."""
    tables = ("versions", "content_revisions", "logical_targets", "version_loader_builds", "graph_nodes",
              "doc_nodes", "doc_sources", e.vec._table)
    return {t: next(iter(e.names(f"SELECT COUNT(*) FROM {t}"))) for t in tables}  # noqa: S608


@pytest.mark.parametrize("number", [2, 3])
def test_the_rest_of_the_lines_stays_out_of_the_new_pack(env, monkeypatch, number):
    path = versions_file(env, *IDS)
    before_call(monkeypatch, number, lambda: remake(env))
    report = load(env, path)
    assert report["stopped"] == {"line": number, "kind": "conflict", "error": {
        "error": "pack_write_rejected", "item": None, "version_id": None,
        "detail": "the pack changed during the write; read it again and retry"}}
    assert [batch["line"] for batch in report["batches"]] == list(range(1, number))
    assert set(left(env).values()) == {0}
    monkeypatch.undo()
    monkeypatch.setenv("LOCAL_DATA_DIR", str(env.d))
    again = load(env, path)
    assert again["stopped"] is None and len(again["version_ids"]) == 3
    assert 0 not in left(env).values()


def test_expected_values_of_the_old_pack_do_not_reach_the_new_pack(env, monkeypatch):
    """``fill_expected`` reads every line first. The change comes before the first write."""
    path = versions_file(env, *IDS)
    before_call(monkeypatch, 4, lambda: remake(env))
    report = load(env, path, fill_expected=True)
    assert (report["stopped"]["line"], report["stopped"]["kind"]) == (1, "conflict")
    assert report["filled"] == 3 and report["batches"] == []
    assert set(left(env).values()) == {0}


@pytest.mark.parametrize("kwargs", [{}, {"fill_expected": True}, {"dry_run": True}])
def test_a_pack_made_again_while_the_input_is_read_gets_nothing(env, monkeypatch, kwargs):
    path, real = versions_file(env, *IDS), lv._read_lines

    def read_lines(source):
        remake(env)
        return real(source)

    monkeypatch.setattr(lv, "_read_lines", read_lines)
    report = load(env, path, **kwargs)
    assert (report["stopped"]["line"], report["stopped"]["kind"]) == (1, "conflict")
    assert report["batches"] == [] and set(left(env).values()) == {0}


def test_a_pack_made_after_the_start_gets_nothing(env, monkeypatch):
    """The pack does not exist when the call starts."""
    path, real = versions_file(env, *IDS), lv._read_lines
    drop(env)

    def read_lines(source):
        assert create_pack(env.sql, env.user_id, PACK) == PACK
        return real(source)

    monkeypatch.setattr(lv, "_read_lines", read_lines)
    report = load(env, path)
    assert (report["stopped"]["line"], report["stopped"]["kind"]) == (1, "conflict")
    assert set(left(env).values()) == {0}


def test_the_second_preview_of_a_line_also_compares(env, monkeypatch):
    """``fill_expected`` with ``dry_run`` reads a line again after it fills the values."""
    path = versions_file(env, *IDS)
    before_call(monkeypatch, 2, lambda: remake(env))
    report = load(env, path, fill_expected=True, dry_run=True)
    assert (report["stopped"]["line"], report["stopped"]["kind"]) == (1, "conflict")
    assert report["filled"] == 1 and report["batches"] == []


def test_a_dry_run_answers_for_one_pack(env, monkeypatch):
    path = versions_file(env, *IDS)
    before_call(monkeypatch, 2, lambda: remake(env))
    report = load(env, path, dry_run=True)
    assert (report["stopped"]["line"], report["stopped"]["kind"]) == (2, "conflict")


def test_a_deleted_pack_is_not_found(env, monkeypatch):
    path = versions_file(env, *IDS)
    before_call(monkeypatch, 2, lambda: drop(env))
    report = load(env, path)
    assert (report["stopped"]["line"], report["stopped"]["kind"]) == (2, "not_found")


def test_the_first_refusal_keeps_its_order(env):
    """A bad item is refused before the pack is read, and a missing pack at the first line."""
    bad = load(env, versions_file(env, IDS[0], unknown_field=1), pack="absent")
    assert bad["stopped"]["kind"] == "input"
    missing = load(env, versions_file(env, IDS[0]), pack="absent")
    assert (missing["stopped"]["line"], missing["stopped"]["kind"]) == (1, "not_found")


# --- CLI: 파일마다 잠금을 놓는 두 명령 ----------------------------------------------------------------


@pytest.fixture
def single(tmp_path, monkeypatch):
    e = VersionEnv(tmp_path / "store", monkeypatch)
    e.names = lambda sql: {row[0] for row in e.conn.execute(sql)}
    yield e
    e.close()


def command(e, monkeypatch, folder, *args: str):
    folder.mkdir()
    for name in ("a", "b", "c"):
        (folder / f"{name}.md").write_text(f"text of {name}", encoding="utf-8")
    stores = SimpleNamespace(graph=e.graph, vector=e.vec, doc=e.docs, sql=e.sql)
    monkeypatch.setattr(cli, "_make_stores", lambda *a, **kw: stores)
    monkeypatch.setattr("opencrab.auth.require_local_principal", lambda: e.principal)
    return CliRunner().invoke(cli.main, [args[0], str(folder), "-e", ".md", "--pack-id", PACK, *args[1:]])


@pytest.mark.parametrize("change", [False, True])
def test_ingest_keeps_the_rest_of_the_files_out_of_the_new_pack(single, monkeypatch, tmp_path, change):
    real, seen = Path.read_text, []

    def read_text(self, *args, **kwargs):
        """The command reads a file before it takes write.lock."""
        if self.parent == tmp_path / "in":
            if change and len(seen) == 1:
                remake(single)
            seen.append(self.name)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    got = command(single, monkeypatch, tmp_path / "in", "ingest")
    stored = single.names("SELECT source_id FROM doc_sources")
    if change:
        assert got.exit_code != 0 and "Ingested 1/3 files." in got.output, got.output
        # The anchor repair does not touch the new pack either.
        assert not single.names("SELECT node_id FROM graph_nodes")
        assert stored == set(), got.output
    else:
        assert got.exit_code == 0 and "Ingested 3/3 files." in got.output, got.output
        assert len(stored) == 3


@pytest.mark.parametrize("name", ["ingest", "extract"])
@pytest.mark.parametrize("before", ["deleted", "partial"])
def test_a_pack_that_the_first_file_could_not_use_stays_refused(single, monkeypatch, tmp_path, name, before):
    """The first file sees no usable pack. Then somebody makes a new pack with the same name."""
    real = pack_load._start_incarnation

    def refused(*args, **kwargs):
        monkeypatch.setattr(pack_load, "_start_incarnation", real)
        if before == "deleted":
            drop(single)
        else:
            single.conn.execute("UPDATE packs SET status = 'partial' WHERE pack_id = ?", (PACK,))
            single.conn.commit()
        try:
            return real(*args, **kwargs)
        finally:
            if before == "partial":
                drop(single)
            create_pack(single.sql, single.user_id, PACK)

    monkeypatch.setattr(pack_load, "_start_incarnation", refused)
    extractor = mock.MagicMock()
    extractor.extract_from_file.side_effect = extraction
    monkeypatch.setattr("opencrab.ontology.extractor.LLMExtractor", lambda **kw: extractor)
    extra = ("--api-key", "test-key") if name == "extract" else ()
    got = command(single, monkeypatch, tmp_path / "in", name, *extra)
    assert got.exit_code == 3 and got.output.count("was refused for an earlier file") == 2, got.output
    assert not single.names("SELECT source_id FROM doc_sources") | single.names("SELECT node_id FROM graph_nodes")


def extraction(path):
    from opencrab.ontology.extractor import ExtractedEdge, ExtractedNode, ExtractionResult

    ends = [f"{path.stem}{i}" for i in (1, 2)]
    return ExtractionResult(
        source_id=str(path),
        nodes=[ExtractedNode(space="resource", node_type="Document", node_id=n, properties={"title": n})
               for n in ends],
        edges=[ExtractedEdge(from_space="resource", from_id=ends[0], relation="cites", to_space="resource",
                             to_id=ends[1], properties={})],
        errors=[])


@pytest.mark.parametrize("during", [None, 0, 1])
def test_extract_keeps_the_rest_of_the_files_out_of_the_new_pack(single, monkeypatch, tmp_path, during):
    """The pack is made again while the extraction of file number ``during`` runs."""
    seen: list[str] = []

    def extract(path):
        if len(seen) == during:
            remake(single)
        seen.append(path.stem)
        return extraction(path)

    extractor = mock.MagicMock()
    extractor.extract_from_file.side_effect = extract
    monkeypatch.setattr("opencrab.ontology.extractor.LLMExtractor", lambda **kw: extractor)
    got = command(single, monkeypatch, tmp_path / "in", "extract", "--api-key", "test-key")
    stored = single.names("SELECT node_id FROM graph_nodes WHERE node_type = 'Document'")
    links = single.names("SELECT from_id FROM graph_edges")
    if during is not None:
        assert got.exit_code != 0 and got.output.count("was deleted and made again") == 3 - during, got.output
        assert (stored, links) == (set(), set()), got.output
    else:
        assert got.exit_code == 0, got.output
        assert (stored, links) == ({f"{f}{i}" for f in "abc" for i in (1, 2)}, {"a1", "b1", "c1"})
