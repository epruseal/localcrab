"""글 파일의 바이트, 적재한 원문과 질의에 보이는 출처를 견준다(#236)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from opencrab import cli
from opencrab.auth import principal_scope
from opencrab.common import provenance
from opencrab.common.text import TextFileError, read_text_file
from opencrab.ontology import extractor
from opencrab.pack.source_writer import write_source
from scripts import import_obsidian_vault as vault
from tests._version_env import PACK
from tests._write_entry_env import Deployment
from tests.test_issue1092_provenance import MODES

BOM = b"\xef\xbb\xbf"
BODY = "나사 점검\n기록"
RAW = BOM + BODY.replace("\n", "\r\n").encode()


def _files(folder):
    folder.mkdir()
    (folder / "a.md").write_bytes(BOM + "가MARK".encode() + b"\xff\xfe")
    (folder / "b.md").write_bytes(b"MARK\x00end")
    (folder / "c.md").write_bytes(BOM + b" \n")
    (folder / "d.md").write_bytes(RAW)


def _check_errors(output):
    assert "Invalid UTF-8 at byte 10" in output
    assert "NUL at byte 4" in output
    assert "MARK" not in output and "0xff" not in output


def test_decoder_error_has_no_file_contents(tmp_path):
    path = tmp_path / "sample.md"
    path.write_bytes(b"MARK" + "한글".encode("cp949"))
    with pytest.raises(TextFileError) as caught:
        read_text_file(path)
    assert str(caught.value) == "Invalid UTF-8 at byte 4"
    assert caught.value.__context__ is None


def test_only_the_first_bom_is_removed(tmp_path):
    path = tmp_path / "sample.md"
    raw = BOM + BOM + b"a\rb" + BOM
    path.write_bytes(raw)
    assert read_text_file(path) == ("\ufeffa\nb\ufeff", hashlib.sha256(raw).hexdigest())


@pytest.fixture
def reads(monkeypatch):
    opened = []
    original = Path.open

    def count(path, *args, **kwargs):
        handle = original(path, *args, **kwargs)
        if handle.readable():
            opened.append(path)
        return handle

    monkeypatch.setattr(Path, "open", count)
    return opened


def test_extract_skips_empty_and_rejects_bad_files(tmp_path, monkeypatch, reads):
    folder = tmp_path / "input"
    _files(folder)
    ext = extractor.LLMExtractor(backend="cli")
    sent = Mock(return_value="{}")
    monkeypatch.setattr(ext, "_call_llm", sent)
    monkeypatch.setattr(extractor, "LLMExtractor", lambda **kwargs: ext)
    args = ["extract", str(folder), "--api-key", "sample", "--dry-run"]
    got = CliRunner().invoke(cli.main, args)
    assert got.exit_code == 3 and "errors=2" in got.output
    _check_errors(got.output)
    assert "empty file" in got.output
    sent.assert_called_once()
    assert BODY in sent.call_args.args[0] and "\ufeff" not in sent.call_args.args[0]
    assert all(reads.count(path) == 1 for path in folder.iterdir())
    args[1] = str(folder / "c.md")
    assert CliRunner().invoke(cli.main, args).exit_code == 0
    sent.assert_called_once()


def test_vault_isolates_bad_notes_and_reads_frontmatter(tmp_path, reads, caplog):
    folder = tmp_path / "vault"
    _files(folder)
    (folder / "d.md").write_bytes(BOM + b"---\r\ntitle: Sample\r\n---\r\nbody")
    notes, failures = vault._collect_notes(folder)
    assert [(n.title, n.text) for n in notes] == [("c", ""), ("Sample", "body")]
    assert [f["item"] for f in failures] == ["note:a.md", "note:b.md"]
    _check_errors(str(failures))
    assert "MARK" not in caplog.text
    assert all(reads.count(path) == 1 for path in folder.iterdir())


@pytest.fixture(params=MODES)
def dep(request, tmp_path, monkeypatch):
    made = Deployment(tmp_path / "store", monkeypatch, request.param)
    stores = SimpleNamespace(graph=made.graph, vector=made.vec, doc=made.docs, sql=made.sql)
    monkeypatch.setattr(cli, "_make_stores", lambda *args, **kwargs: stores)
    monkeypatch.setattr("opencrab.ontology.query.HybridQuery", made.make_hybrid)
    monkeypatch.setattr("opencrab.auth.require_local_principal", lambda: made.principal)
    try:
        yield made
    finally:
        made.close()


def _ingest(path):
    return CliRunner().invoke(cli.main, ["ingest", str(path), "--pack-id", PACK])


def test_ingest_counts_only_bad_files(dep, tmp_path, reads):
    folder = tmp_path / "input"
    _files(folder)
    got = _ingest(folder)
    assert got.exit_code == 3 and "Ingested 1/4 files." in got.output, got.output
    _check_errors(got.output)
    assert "empty file" in got.output
    assert all(reads.count(path) == 1 for path in folder.iterdir())
    [row] = dep.docs.list_sources_scoped([PACK])
    assert row["text"] == BODY and row["source_id"] == str((folder / "d.md").resolve())
    assert all("MARK" not in text for group, _ in dep.embedder.calls for text in group)


def test_reingest_replaces_bom_and_folds_by_body(dep, tmp_path):
    """같은 경로의 옛 원문을 바꾼다. 파일 지문이 달라도 본문이 같으면 한 결과로 접는다."""
    path = tmp_path / "a.md"
    path.write_bytes(RAW)
    key = str(path.resolve())
    with principal_scope(dep.principal):
        write_source(dep.sql, dep.hybrid, dep.docs, dep.vec, graph=dep.graph,
                     text="\ufeff" + BODY, source_id=key, pack_id=PACK)
    assert dep.docs.get_source(key)["text"] == "\ufeff" + BODY
    got = _ingest(path)
    assert got.exit_code == 0, got.output
    [row] = dep.docs.list_sources_scoped([PACK])
    assert row["source_id"] == key and row["text"] == BODY
    assert row["metadata"]["source_path"] == str(path)
    assert dep.vec.get_by_id(key)["document"] == BODY
    assert dep.graph.get_node("TextUnit", key)["text"] == BODY
    expected = {"source_version": {"sha256": hashlib.sha256(RAW).hexdigest()}}
    assert provenance.stored(row["metadata"]) == expected
    assert not provenance.problems(expected)

    other = tmp_path / "b.md"
    other.write_bytes(BODY.encode())
    assert _ingest(other).exit_code == 0
    origins = {
        key: expected,
        str(other.resolve()): {"source_version": {"sha256": hashlib.sha256(BODY.encode()).hexdigest()}},
    }
    answer = dep.mcp("ontology_query", question="나사 점검", pack_ids=[PACK], limit=10, use_rerank=False)
    [hit] = [item for item in answer["results"] if item["node_id"] in origins]
    [member] = hit["metadata"]["folded_duplicates"]["members"]
    assert {item["node_id"]: item["metadata"]["provenance"] for item in (hit, member)} == origins
