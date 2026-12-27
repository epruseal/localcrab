"""Obsidian에서 가져온 노트가 의미 검색에 나오고, 임베딩은 write.lock 밖에서 한다(#1212)."""

from __future__ import annotations

import os
import threading
from contextlib import nullcontext

import pytest

from opencrab.auth import principal_scope
from opencrab.locking import write_lock
from opencrab.pack.fork import _node_id
from opencrab.pack.ownership import PackNotFoundError
from opencrab.pack.prepared_write import PackReplacedError
from opencrab.pack.source_writer import write_source
from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction
from scripts import import_obsidian_vault as script
from tests._version_env import PACK
from tests._write_entry_env import Deployment
from tests.test_factory_single_file import _fresh_single_registry as single_registry  # noqa: F401
from tests.test_issue973_new_install import new  # noqa: F401
from tests.test_issue1092_provenance import MODES
from tests.test_issue1159_vault_links import folder  # noqa: F401 -- fixture

NOTES = {"a": "가나다 [[sub/b]] #꼬리표", "sub/b": "라마바 [[없는 노트]]"}
# 폴더, 꼬리표, 없는 링크의 주제와 노트마다 셋이다.
NODES = 3 + 2 * 3


@pytest.fixture(params=MODES)
def dep(request, tmp_path, monkeypatch):
    made = Deployment(tmp_path / "store", monkeypatch, request.param)
    made.vault = tmp_path / "vault"
    try:
        yield made
    finally:
        made.close()


def _write(vault, notes):
    for name, text in notes.items():
        path = vault / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _import(dep, *, collected=None):
    notes = collected or script._collect_notes(dep.vault)[0]
    stores = [dep.graph, dep.docs, dep.sql, dep.vec]
    with principal_scope(dep.principal):
        return script._write_vault(dep.vault, stores, notes, PACK, lambda: write_lock(str(dep.folder)))


def _source(dep, name):
    return str((dep.vault / f"{name}.md").resolve())


def _counts(out):
    return out["notes_without_vector"], out["nodes_without_vector"], out["node_write_failures"], out["notes_failed"]


def _imported(dep):
    """가져온 노드의 id. 원문이 만든 노드도 들어 있다."""
    return {_node_id(row) for row in dep.graph.export_nodes_scoped([PACK], 500) if row["props"].get("source") == "obsidian"}


def _semantic(dep, question):
    """벡터 검색만으로 찾은 id."""
    return {hit["id"] for hit in dep.vec.query(question, 100, {"pack_id": PACK})}


def test_a_note_and_its_nodes_have_vectors_made_outside_the_lock(dep):
    _write(dep.vault, NOTES)
    out = _import(dep)
    assert _counts(out) == (0, 0, 0, 0) and out["nodes_written"] == NODES, out
    dep.embedder.assert_outside(NODES + 2)
    found = _semantic(dep, "겹치는 낱말이 하나도 있지 않은 물음")
    ids = _imported(dep)
    assert len(ids) == NODES + 2 and {_source(dep, "a"), _source(dep, "sub/b")} <= ids <= found
    assert dep.vec.get_by_id(_source(dep, "a"))["document"] == NOTES["a"]

    dep.embedder.calls.clear()
    again = _import(dep)
    assert _counts(again) == (0, 0, 0, 0) and dep.embedder.calls == []


def _real_function(dep):
    """운영의 임베딩 함수에 가짜 서버 하나를 물린다. 폴백은 없다. 실패한 서버를 한동안 건너뛴다."""

    class Server:
        up = True

        def __call__(self, texts):
            return dep.embedder(texts)

        def ping(self):
            return self.up

    def no_fallback(texts):
        raise RuntimeError("no local model")

    server = Server()
    dep.vec._ef = ResilientEmbeddingFunction(server, no_fallback)
    return server


def test_a_vault_that_has_no_vectors_gets_them_from_another_import(dep):
    """임베딩이 되지 않으면 저장하고 수를 알린다. 서버가 멈췄으면 남은 글을 보내지 않는다."""
    _write(dep.vault, NOTES)
    server = _real_function(dep)

    def down(texts):
        raise ConnectionError("no server")

    dep.embedder.before, server.up = down, False
    out = _import(dep)
    assert _counts(out) == (2, NODES, 0, 0) and out["nodes_written"] == NODES, out
    dep.embedder.assert_outside(1)
    assert not any(map(dep.vec.get_by_id, _imported(dep))) and dep.docs.get_source(_source(dep, "a"))["text"] == NOTES["a"]

    dep.embedder.before = lambda texts: None
    dep.embedder.calls.clear()
    _real_function(dep)
    assert _counts(_import(dep)) == (0, 0, 0, 0)
    dep.embedder.assert_outside(NODES + 2)
    assert _source(dep, "a") in _semantic(dep, "물음")


def test_a_text_that_the_server_refuses_does_not_stop_the_other_texts(dep, monkeypatch):
    """거부된 글이 여럿이어도 서버가 답하면 나머지를 임베딩한다. 그만두는 셈은 잇달아 실패한 것만 센다."""
    monkeypatch.setattr(script, "_GIVE_UP_AFTER", 2)
    _real_function(dep)
    _write(dep.vault, {**{f"n{i}": f"거부 {i}" for i in range(4)}, "z": "받는 글"})

    def refuse(texts):
        if any(text.startswith("거부") for text in texts):
            raise ValueError("too long")

    dep.embedder.before = refuse
    out = _import(dep)
    assert _counts(out) == (4, 0, 0, 0), out
    assert dep.vec.get_by_id(_source(dep, "z")) and not dep.vec.get_by_id(_source(dep, "n0"))
    assert all(held is False for _, held in dep.embedder.calls)


def test_a_server_that_answers_but_does_not_embed_is_given_up(dep, monkeypatch):
    monkeypatch.setattr(script, "_GIVE_UP_AFTER", 3)
    _real_function(dep)
    _write(dep.vault, NOTES)

    def broken(texts):
        raise TimeoutError

    dep.embedder.before = broken
    assert _counts(_import(dep)) == (2, NODES, 0, 0)
    dep.embedder.assert_outside(3)


def test_a_vector_is_not_written_for_a_node_that_changed_in_the_meantime(dep):
    _write(dep.vault, {"a": "가나다"})
    notes = script._collect_notes(dep.vault)[0]
    node = script._note_nodes(notes[0], dep.vault)[0]

    def change(texts):
        dep.embedder.before = lambda texts: None
        node["properties"]["summary"] = "다른 사람이 쓴 요약"
        with principal_scope(dep.principal):
            dep.builder.add_node(**node, pack_id=PACK, write_vector=False)

    dep.embedder.before = change
    out = _import(dep, collected=notes)
    assert [item["item"] for item in out["failed_notes"]] == ["note:a.md"], out
    assert dep.vec.get_by_id(node["node_id"]) is None
    [stored] = dep.graph.get_nodes_by_id(node["node_id"])
    assert stored["summary"] == "다른 사람이 쓴 요약"


def test_an_edited_text_gets_a_new_vector(dep):
    """발췌문 뒤만 고친 노트다. 노드는 같고 원문의 글만 다르다."""
    long = "가" * 1300
    _write(dep.vault, {"a": long + "나"})
    notes = script._collect_notes(dep.vault)[0]
    _import(dep, collected=notes)
    dep.embedder.calls.clear()
    object.__setattr__(notes[0], "text", long + "다")
    assert _counts(_import(dep, collected=notes)) == (0, 0, 0, 0)
    assert [texts for texts, _ in dep.embedder.calls] == [[long + "다"]]
    assert dep.vec.get_by_id(_source(dep, "a"))["document"] == long + "다"


def test_batches_keep_the_links_and_an_empty_note_needs_no_vector(dep, monkeypatch):
    monkeypatch.setattr(script, "_BATCH", 2)
    _write(dep.vault, {"a": "[[e]] [[b]]", "b": "[[a]]", "c": "", "d": "글", "e": "글 [[x]] [[y]] [[z]]"})
    out = _import(dep)
    assert _counts(out) == (0, 0, 0, 0) and out["edge_write_failures"] == 0 and out["failed_items"] == [], out
    dep.embedder.assert_outside(len(dep.embedder.calls))
    assert dep.vec.get_by_id(_source(dep, "c")) is None and dep.docs.get_source(_source(dep, "c"))["text"] == ""


def test_a_pack_made_again_in_the_meantime_gets_no_notes(dep, monkeypatch):
    _write(dep.vault, {"a": "가나다"})
    before = script._pack_identities(dep.sql, [PACK])

    def again(texts):
        # 다섯 파일의 등록 시각은 초 단위라 시험에서는 다른 시각을 준다.
        monkeypatch.setattr(script, "_pack_identities", lambda sql, names: {PACK: ("later", before)})

    dep.embedder.before = again
    with pytest.raises(PackReplacedError):
        _import(dep)
    assert _imported(dep) == set()


def test_a_text_that_changed_in_the_meantime_is_not_replaced(dep):
    _write(dep.vault, {"a": "가나다", "b": "라마바"})
    notes = script._collect_notes(dep.vault)[0]
    source_id = _source(dep, "a")

    def change(texts):
        dep.embedder.before = lambda texts: None
        with principal_scope(dep.principal):
            write_source(dep.sql, dep.hybrid, dep.docs, dep.vec, graph=dep.graph, text="새 글", source_id=source_id,
                         pack_id=PACK, write_vector=False)

    dep.embedder.before = change
    out = _import(dep, collected=notes)
    assert [item["item"] for item in out["failed_notes"]] == ["note:a.md"], out
    assert dep.docs.get_source(source_id)["text"] == "새 글" and dep.vec.get_by_id(source_id) is None
    assert dep.vec.get_by_id(_source(dep, "b"))


def test_a_note_that_only_has_another_time_gets_its_vectors(dep):
    _write(dep.vault, {"a": "가나다"})

    def down(texts):
        raise ConnectionError("no server")

    dep.embedder.before = down
    assert _counts(_import(dep)) == (1, 3, 0, 0)
    dep.embedder.before = lambda texts: None
    os.utime(dep.vault / "a.md", (1, 1))
    out = _import(dep)
    assert _counts(out) == (0, 0, 0, 0) and all(map(dep.vec.get_by_id, _imported(dep))), out


def test_an_edited_note_replaces_the_nodes_of_the_last_import(dep):
    _write(dep.vault, {"a": "앞의 글 #Tag"})
    _import(dep)
    (dep.vault / "a.md").write_text("고친 글 #tag", encoding="utf-8")
    note = script._collect_notes(dep.vault)[0][0]
    dep.embedder.calls.clear()
    out = _import(dep)
    assert _counts(out) == (0, 0, 0, 0) and out["failed_items"] == [], out
    # 바뀐 글은 태그, 문서, 글 노드와 원문이다. 노트 주제는 그대로라 다시 임베딩하지 않는다.
    dep.embedder.assert_outside(4)
    [node] = dep.graph.get_nodes_by_id(note.note_text_id)
    assert node["text"] == "고친 글 #tag" and "고친 글" in dep.vec.get_by_id(note.note_text_id)["document"]
    assert dep.docs.get_source(note.source_id)["text"] == "고친 글 #tag"


def test_a_node_that_changed_in_the_meantime_is_not_replaced(dep):
    _write(dep.vault, {"a": "앞의 글"})
    _import(dep)
    (dep.vault / "a.md").write_text("고친 글", encoding="utf-8")
    note = script._collect_notes(dep.vault)[0][0]

    def change(texts):
        dep.embedder.before = lambda texts: None
        with principal_scope(dep.principal):
            dep.builder.add_node(
                "resource", "Document", note.note_doc_id, {"title": "다른 쓰기"}, pack_id=PACK, write_vector=False,
                _expected_current_digest=dep.graph.get_node_digest(note.note_doc_id, node_type="Document"))

    dep.embedder.before = change
    out = _import(dep)
    assert [item["item"] for item in out["failed_notes"]] == ["note:a.md"], out
    assert dep.graph.get_nodes_by_id(note.note_doc_id)[0]["title"] == "다른 쓰기"


def test_names_that_differ_only_in_case_are_one_topic(dep):
    _write(dep.vault, {"a": "글 #Tag #tag [[Link]] [[link]]"})
    out = _import(dep)
    assert _counts(out) == (0, 0, 0, 0) and out["failed_items"] == [] and out["nodes_written"] == 5, out
    dep.embedder.assert_outside(6)


def test_an_import_starts_no_index_thread(dep, monkeypatch):
    """색인을 만드는 스레드가 남으면 닫힌 저장소를 다시 연다."""
    monkeypatch.setenv("OPENCRAB_BM25_DB_INDEX", "0")
    before = set(threading.enumerate())
    _write(dep.vault, {"a": "가나다"})
    _import(dep)
    assert not [thread for thread in set(threading.enumerate()) - before if thread.name == "bm25-rebuild"]


def test_a_pack_that_cannot_be_written_embeds_nothing(dep):
    _write(dep.vault, {"a": "가나다"})
    notes = script._collect_notes(dep.vault)[0]
    with principal_scope(dep.principal), pytest.raises(PackNotFoundError):
        script._write_vault(dep.vault, [dep.graph, dep.docs, dep.sql, dep.vec], notes, "absent", nullcontext)
    assert dep.embedder.calls == []


def test_a_note_removed_after_it_was_read_is_stored(dep):
    """쓰는 동안에는 파일을 다시 보지 않는다(#342)."""
    _write(dep.vault, {"a": "가나다"})
    notes = script._collect_notes(dep.vault)[0]
    source_id = _source(dep, "a")
    (dep.vault / "a.md").unlink()
    out = _import(dep, collected=notes)
    assert _counts(out) == (0, 0, 0, 0) and dep.docs.get_source(source_id)["text"] == "가나다"


def test_write_vault_counts_errors_when_it_collects_notes(dep):
    dep.vault.mkdir()
    (dep.vault / "bad.md").write_bytes(b"a\x00b")
    with principal_scope(dep.principal):
        out = script._write_vault(dep.vault, [dep.graph, dep.docs, dep.sql, dep.vec], None, PACK, nullcontext)
    assert out["notes_failed"] == 1 and out["notes"] == 0
    assert out["failed_notes"] == [{"item": "note:bad.md", "error": "NUL at byte 1"}]


def test_the_script_counts_unreadable_notes(folder, monkeypatch, capsys):  # noqa: F811
    vault = folder.parent / "vault"
    _write(vault, {"a": "본문"})
    bad = vault / "b.md"
    bad.write_bytes(b"MARK\xff")
    monkeypatch.setattr("sys.argv", ["import", "--vault-root", str(vault), "--local-data-dir", str(folder)])
    with pytest.raises(SystemExit) as stopped:
        script.main()
    assert stopped.value.code == 3
    output = capsys.readouterr()
    assert "note:b.md" in output.out and "UTF-8 at byte 4" in output.out
    assert "MARK" not in output.out + output.err
    bad.write_text("고친 글", encoding="utf-8")
    script.main()
    assert "WARNING" not in capsys.readouterr().err


def test_the_script_tells_what_has_no_vector(folder, monkeypatch, capsys):  # noqa: F811
    """명령 전체를 다섯 파일과 단일 파일에서 실행한다. 고친 뒤의 진단에는 빈칸이 없다."""
    from opencrab.config import get_settings
    from opencrab.pack.audit import audit_packs
    from opencrab.stores import factory
    from tests._version_env import embed

    down = True

    def make(texts):
        if down:
            raise ConnectionError("no server")
        return embed(texts)

    monkeypatch.setattr(factory, "_make_kure_embedding_function", lambda settings: make)
    vault = folder.parent / "vault"
    _write(vault, NOTES)
    monkeypatch.setattr("sys.argv", ["import", "--vault-root", str(vault), "--local-data-dir", str(folder)])
    with pytest.raises(SystemExit) as stopped:
        script.main()
    assert stopped.value.code == 3
    assert f"2 note text(s) and {NODES} node(s) were stored without a vector" in capsys.readouterr().err
    assert audit_packs(get_settings(), None)["checks"]["vector_missing"]["count"] == 2

    down = False
    script.main()
    assert "WARNING" not in capsys.readouterr().err
    report = audit_packs(get_settings(), None)
    assert report["checks"]["vector_missing"]["count"] == 0 and report["counts"]["nodes_without_vector"] == 0, report
