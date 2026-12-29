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


def _import(dep, *, collected=None, **options):
    stores = [dep.graph, dep.docs, dep.sql, dep.vec]
    with principal_scope(dep.principal):
        return script._write_vault(dep.vault, stores, collected, PACK, lambda: write_lock(str(dep.folder)), **options)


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


@pytest.mark.parametrize("zero", [False, True])
def test_a_bad_text_does_not_stop_the_others_with_the_local_model_only(dep, zero):
    """원격이 없으면 풀 건너뜀도 없다(#1443). 글 하나가 실패해도 나머지를 임베딩한다."""
    def embed(texts):
        if not texts[0].startswith("거부"):
            return dep.embedder(texts)
        if zero:
            return [[0.0] * 4 for _ in texts]
        raise RuntimeError("로컬 GGUF 토큰화 실패")

    dep.vec._ef = ResilientEmbeddingFunction([], embed)
    _write(dep.vault, {"a": "거부 글", "b": "받는 글", "c": "또 받는 글"})
    out = _import(dep)
    assert out["notes_without_vector"] == 1, out
    assert [bool(dep.vec.get_by_id(_source(dep, name))) for name in "abc"] == [False, True, True]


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


def _edges(dep):
    return {(row["source_props"]["id"], row["relation"], row["target_props"]["id"])
            for row in dep.graph.export_edges_scoped([PACK], 500)}


def _note(dep, name):
    return script.build_note_record(dep.vault, dep.vault / f"{name}.md")


def _manual_link(dep, note, other, **props):
    with principal_scope(dep.principal):
        result = dep.builder.add_edge("concept", note.note_topic_id, "related_to", "concept", other.note_topic_id,
                                      properties=props, pack_id=PACK)
    assert result["stores"]["graph"] == "ok"


def test_reimport_removes_only_obsolete_edges(dep, monkeypatch):
    """묶음 밖의 링크, 같은 태그를 쓰는 다른 노트와 손으로 이은 관계는 남긴다."""
    monkeypatch.setattr(script, "_BATCH", 1)
    _write(dep.vault, {"a": "#old #keep [[b]] [[stub]]", "b": "#old [[a]]", "c": "셋", "d": "넷"})
    _import(dep)
    a, c, d = (_note(dep, name) for name in ("a", "c", "d"))
    workspace = script.vault_workspace_id(dep.vault)
    _manual_link(dep, a, c, source="manual", workspace_id=workspace, source_path=a.rel_path)
    _manual_link(dep, a, d, source="obsidian", workspace_id=workspace, source_path="other.md")
    before = _edges(dep)
    _write(dep.vault, {"a": "#keep [[b]]"})
    out = _import(dep)
    removed = {(a.note_text_id, "mentions", script.tag_topic_id(workspace, "old")),
               (a.note_topic_id, "related_to", script.unresolved_link_topic_id(workspace, "stub"))}
    assert removed <= before and _edges(dep) == before - removed
    assert out["edges_deleted"] == 2 and _import(dep)["edges_deleted"] == 0


def test_empty_body_drops_old_vectors(dep):
    """원문 벡터만 지운다. 문서와 글 노드는 본문이 없어도 제목을 색인한다."""
    title = "---\ntitle: 회의록\n---\n"
    _write(dep.vault, {"a": title + "옛글", "b": "남는글", "c": title})
    _import(dep)
    note, empty = _note(dep, "a"), _note(dep, "c")
    ids = {note.source_id, note.note_text_id, note.note_doc_id}
    assert ids <= _semantic(dep, "옛글")
    assert dep.vec.get_by_id(empty.source_id) is None
    for node_id in (empty.note_doc_id, empty.note_text_id):
        row = dep.vec.get_by_id(node_id)
        assert row and "회의록" in row["document"]
    _write(dep.vault, {"a": title + "   "})
    assert _counts(_import(dep)) == (0, 0, 0, 0)
    assert note.source_id not in _semantic(dep, "옛글")
    assert dep.vec.get_by_id(note.source_id) is None
    for node_id in (note.note_doc_id, note.note_text_id):
        row = dep.vec.get_by_id(node_id)
        assert row
        text = row["document"]
        assert "회의록" in text and "옛글" not in text
    assert dep.docs.get_source(note.source_id)["text"] == ""
    assert dep.vec.get_by_id(_source(dep, "b"))["document"] == "남는글"


def test_empty_notes_have_no_missing_vectors(folder):  # noqa: F811
    from opencrab.config import get_settings
    from opencrab.pack.audit import audit_packs

    vault = folder.parent / "vault"
    _write(vault, {"a": "옛글", "b": ""})
    script.import_vault(vault, folder)
    _write(vault, {"a": ""})
    assert _counts(script.import_vault(vault, folder)) == (0, 0, 0, 0)
    report = audit_packs(get_settings(), None)
    assert report["checks"]["vector_missing"]["count"] == 0, report
    assert report["counts"]["nodes_without_vector"] == 0, report


def test_frontmatter_refreshes_vector_metadata(dep):
    for title, tag in [("전", "first"), ("후", "first"), ("후", "next")]:
        _write(dep.vault, {"a": f"---\ntitle: {title}\ntags: [{tag}]\n---\n본문"})
        assert _counts(_import(dep)) == (0, 0, 0, 0)
        meta = dep.vec.get_by_id(_source(dep, "a"))["metadata"]
        assert meta["title"] == title and meta["tags"] in ([tag], str([tag]))
    dep.embedder.calls.clear()
    _import(dep)
    assert dep.embedder.calls == []


def test_missing_note_and_unused_topics_need_prune(dep):
    """옮긴 노트의 앞 경로를 지운다. 폴더와 태그와 미해결 링크도 쓰지 않는 것만 지운다."""
    _write(dep.vault, {"old/sub/a": "#old [[stub]] [[b]]", "b": "#keep"})
    _import(dep)
    a = _note(dep, "old/sub/a")
    before = _imported(dep)
    a.path.unlink()
    _write(dep.vault, {"new/a": "새 글", "b": "#keep [[new/a]]"})
    out = _import(dep)
    assert before <= _imported(dep)
    assert (out["notes_missing"], out["topics_unused"], out["nodes_deleted"]) == (1, 4, 0)
    b = _note(dep, "b")
    gone = before - {b.note_doc_id, b.note_text_id, b.note_topic_id, b.source_id,
                     script.tag_topic_id(script.vault_workspace_id(dep.vault), "keep")}
    live = _imported(dep) - gone
    out = _import(dep, prune=True)
    assert out["nodes_deleted"] == len(gone) and out["sources_deleted"] == 1
    assert _imported(dep) == live and dep.docs.get_source(a.source_id) is None
    assert all(not dep.docs.get_node_docs_by_id(i) and not dep.vec.get_by_id(i) for i in gone)
    assert live <= _semantic(dep, "새 글")
    assert _import(dep, prune=True)["notes_missing"] == 0


def test_prune_preserves_manual_edges_and_unverified_nodes(dep):
    _write(dep.vault, {"a": "없어질 글", "b": "남는 글"})
    _import(dep)
    a, b = _note(dep, "a"), _note(dep, "b")
    _manual_link(dep, b, a, source="manual")
    with principal_scope(dep.principal):
        dep.builder.add_node("resource", "Document", "legacy", {
            "source": "obsidian", "workspace_id": script.vault_workspace_id(dep.vault),
            "obsidian_rel_path": "legacy.md", "source_path": "legacy.md", "title": "옛 자료",
        }, pack_id=PACK, write_vector=False)
    a.path.unlink()
    out = _import(dep, prune=True)
    assert (b.note_topic_id, "related_to", a.note_topic_id) in _edges(dep)
    assert dep.graph.get_nodes_by_id("legacy") and out["unverified_items"] == 1
    assert out["nodes_blocked"] == 1 and dep.graph.get_nodes_by_id(a.note_topic_id)
    assert not dep.graph.get_nodes_by_id(a.note_doc_id)


def test_unreadable_note_protects_both_directions(dep):
    _write(dep.vault, {"a": "[[b]]", "b": "[[a]] #keep"})
    _import(dep)
    before = _edges(dep)
    b = _note(dep, "b")
    b.path.write_bytes(b"\x00")
    out = _import(dep, prune=True)
    assert out["skipped_links"] == out["notes_failed"] == 1 and out["notes_missing"] == 0
    assert _edges(dep) == before and dep.docs.get_source(b.source_id)["text"] == b.text
    assert dep.vec.get_by_id(b.source_id)["document"] == b.text
    _write(dep.vault, {"a": "수정", "b": b.text})
    _import(dep)
    assert _edges(dep) == before - {(_note(dep, "a").note_topic_id, "related_to", b.note_topic_id)}


def test_empty_scan_never_prunes(dep):
    _write(dep.vault, {"a": "#old [[stub]]"})
    _import(dep)
    before = _imported(dep), _edges(dep)
    (dep.vault / "a.md").unlink()
    out = _import(dep, prune=True)
    assert out["notes_missing"] == 1 and out["cleanup_skipped"]
    assert (_imported(dep), _edges(dep)) == before and dep.docs.get_source(_source(dep, "a"))


def test_interrupted_cleanup_resumes(dep, monkeypatch):
    _write(dep.vault, {"a": "#old [[b]]", "b": "남는 글"})
    _import(dep)
    a = _note(dep, "a")
    a.path.unlink()
    delete = dep.graph.delete_node

    def stop(kind, node_id):
        if node_id == a.note_doc_id:
            raise RuntimeError("중단")
        return delete(kind, node_id)

    with monkeypatch.context() as patch:
        patch.setattr(dep.graph, "delete_node", stop)
        with pytest.raises(RuntimeError, match="중단"):
            _import(dep, prune=True)
    assert dep.graph.get_nodes_by_id(a.note_doc_id)
    _import(dep, prune=True)
    assert not dep.docs.get_source(a.source_id)
    for i in (a.note_doc_id, a.note_text_id, a.note_topic_id, a.source_id):
        assert not dep.graph.get_nodes_by_id(i) and not dep.docs.get_node_docs_by_id(i) and not dep.vec.get_by_id(i)


def test_failed_node_receipt_keeps_old_edges(dep, monkeypatch):
    _write(dep.vault, {"a": "#old [[b]]", "b": "본문"})
    _import(dep)
    before = _edges(dep)
    _write(dep.vault, {"a": "수정"})
    doc_id = _note(dep, "a").note_doc_id
    add = script.OntologyBuilder.add_node

    def fail(builder, *args, **kwargs):
        if kwargs.get("node_id") == doc_id:
            return {"stores": {"graph": "unavailable"}}
        return add(builder, *args, **kwargs)

    monkeypatch.setattr(script.OntologyBuilder, "add_node", fail)
    assert _import(dep)["node_write_failures"] == 1 and _edges(dep) == before


def test_same_pack_collisions_do_not_transfer_ownership(dep):
    """노트 id나 원문 경로를 먼저 쓴 다른 도구의 행을 가져오기가 차지하지 않는다."""
    _write(dep.vault, {"a": "첫 글", "b": "둘째 글", "c": "남는 글"})
    a, b = _note(dep, "a"), _note(dep, "b")
    with principal_scope(dep.principal):
        dep.builder.add_node("resource", "Document", a.note_doc_id, {"title": "수동"}, pack_id=PACK, write_vector=False)
        write_source(dep.sql, dep.hybrid, dep.docs, dep.vec, graph=dep.graph, text="외부 원문",
                     source_id=b.source_id, metadata={"source": "manual"}, pack_id=PACK, write_vector=False)
    out = _import(dep)
    assert out["notes_failed"] == 2
    error = next(item["error"] for item in out["failed_notes"] if item["item"] == "note:b.md")
    assert "opencrab ingest" in error and "another pack" in error
    a.path.unlink()
    b.path.unlink()
    _import(dep, prune=True)
    assert dep.graph.get_node("Document", a.note_doc_id)["title"] == "수동"
    assert dep.docs.get_source(b.source_id)["text"] == "외부 원문"


def test_prune_stays_in_the_current_vault(dep, monkeypatch):
    _write(dep.vault, {"a": "첫 글 [[stub]]"})
    _import(dep)
    before = _imported(dep)
    get_node = dep.graph.get_node

    def read(kind, node_id):
        assert node_id not in before
        return get_node(kind, node_id)

    monkeypatch.setattr(dep.graph, "get_node", read)
    dep.vault = dep.folder.parent / "other"
    _write(dep.vault, {"a": "둘째 글"})
    out = _import(dep, prune=True)
    assert out["notes_missing"] == out["topics_unused"] == out["unverified_items"] == 0
    assert before <= _imported(dep)


def test_unreadable_folder_keeps_old_links_and_imports_other_notes(dep, monkeypatch):
    """읽지 못한 폴더 아래의 노트는 남긴다. 읽은 노트 사이의 새 링크는 저장한다."""
    _write(dep.vault, {"sub/deep/a": "본문 #keep", "b": "[[a]] [[old]]", "sub2/gone": "옛글"})
    _import(dep)
    before = _imported(dep)
    old_edges = _edges(dep)
    (dep.vault / "sub/deep/a.md").unlink()  # 폴더를 읽을 수 없으면 파일이 보이지 않아도 남긴다.
    (dep.vault / "sub2/gone.md").unlink()
    _write(dep.vault, {"b": "수정 [[a]] [[missing]] [[c]] [[other/d]]", "c": "셋", "other/d": "넷"})
    scan = os.scandir

    def deny(path):
        if path == str(dep.vault / "sub"):
            raise PermissionError(13, "denied", path)
        return scan(path)

    monkeypatch.setattr(os, "scandir", deny)
    out = _import(dep, prune=True)
    assert [item["item"] for item in out["failed_notes"]] == ["folder:sub"]
    assert out["notes"] == 3 and out["notes_failed"] == out["notes_missing"] == 1
    assert out["cleanup_skipped"] and before <= _imported(dep)
    assert out["skipped_links"] == 2 and out["unresolved_link_topics"] == 0
    b = _note(dep, "b")
    assert dep.docs.get_source(b.source_id)["text"] == b.text
    links = {(b.note_topic_id, "related_to", _note(dep, name).note_topic_id) for name in ("c", "other/d")}
    assert old_edges | links <= _edges(dep)


def test_prune_rechecks_files_after_collection(dep):
    """목록을 읽은 뒤 다른 실행이 저장한 노트는 지우지 않는다."""
    _write(dep.vault, {"a": "처음"})
    notes, _ = script._collect_notes(dep.vault)
    _write(dep.vault, {"late": "나중 #새글"})
    _import(dep)
    before = _imported(dep), _edges(dep)
    out = _import(dep, collected=notes, prune=True)
    assert out["notes_missing"] == 0
    assert (_imported(dep), _edges(dep)) == before
    assert dep.docs.get_source(_source(dep, "late"))["text"] == "나중 #새글"


def test_prune_keeps_notes_under_linked_folder(dep):
    _write(dep.vault, {"sub/a": "원래 글", "b": "남는 글"})
    _import(dep)
    before = _imported(dep), _edges(dep)
    sub = dep.vault / "sub"
    moved = sub.rename(dep.vault.parent / "moved")
    sub.symlink_to(moved, target_is_directory=True)
    assert _import(dep)["notes_missing"] == 0
    out = _import(dep, prune=True)
    assert out["notes"] == 1 and out["notes_missing"] == 0
    assert (_imported(dep), _edges(dep)) == before


def test_prune_counts_case_only_rename(dep, monkeypatch):
    """옛 이름으로도 파일이 열리는 파일 시스템을 흉내 낸다."""
    _write(dep.vault, {"old": "글"})
    _import(dep)
    old = _note(dep, "old")
    old.path.rename(dep.vault / "Old.md")
    exists = os.path.lexists
    monkeypatch.setattr(os.path, "lexists", lambda path: path == old.path or exists(path))
    assert _import(dep, prune=True)["notes_missing"] == 1
    assert not dep.graph.get_nodes_by_id(old.note_doc_id)
    assert dep.docs.get_source(_source(dep, "Old"))["text"] == "글"


def test_prune_retries_blocked_source(dep):
    """원문에 닿은 수동 엣지를 없앤 뒤 원문과 벡터까지 지운다."""
    _write(dep.vault, {"a": "옛 글", "b": "남는 글"})
    _import(dep)
    a, b = _note(dep, "a"), _note(dep, "b")
    with principal_scope(dep.principal):
        dep.builder.add_edge("evidence", a.source_id, "mentions", "concept", b.note_topic_id,
                             {"source": "manual"}, pack_id=PACK)
    a.path.unlink()
    for _ in range(2):
        out = _import(dep, prune=True)
        assert out["nodes_blocked"] == out["notes_missing"] == 1
        assert dep.graph.get_nodes_by_id(a.note_doc_id) and dep.docs.get_source(a.source_id)
        assert a.source_id in _semantic(dep, a.text)
    with principal_scope(dep.principal):
        stores = [dep.graph, dep.docs, dep.sql, dep.vec]
        with script._Vectors(dep.builder, stores, PACK, nullcontext).delete_unit():
            assert dep.graph.delete_edge(a.source_id, "mentions", b.note_topic_id, owner_pack_id=PACK)
    out = _import(dep, prune=True)
    assert out["notes_missing"] == out["sources_deleted"] == 1
    assert not dep.docs.get_source(a.source_id) and a.source_id not in _semantic(dep, a.text)
    for key in (a.note_doc_id, a.source_id):
        assert not dep.graph.get_nodes_by_id(key) and not dep.docs.get_node_docs_by_id(key) and not dep.vec.get_by_id(key)
    assert _import(dep, prune=True)["notes_missing"] == 0


def test_source_node_from_another_vault_blocks_import(dep, caplog):
    _write(dep.vault, {"a": "새 글"})
    a = _note(dep, "a")
    with principal_scope(dep.principal):
        dep.builder.add_node("evidence", "TextUnit", a.source_id, {
            "source": "obsidian", "workspace_id": "other", "text": "다른 글",
        }, pack_id=PACK, write_vector=False)
    out = _import(dep)
    assert out["notes_failed"] == 1 and not dep.docs.get_source(a.source_id)
    assert "Import into another pack" in caplog.text
    assert dep.graph.get_node("TextUnit", a.source_id)["text"] == "다른 글"


def test_foreign_source_vectors_survive_prune_and_empty_body(dep):
    """벡터에 다른 폴더나 경로가 적혀 있으면 남긴다. 다음 실행도 그 노트를 찾는다."""
    _write(dep.vault, {"a": "첫 글", "b": "둘째 글", "c": "셋째 글"})
    _import(dep)
    a, b, c = (_note(dep, name) for name in ("a", "b", "c"))
    vectors = dep.embedder([a.text, b.text, c.text])
    with principal_scope(dep.principal):
        stores = [dep.graph, dep.docs, dep.sql, dep.vec]
        with script._Vectors(dep.builder, stores, PACK, nullcontext).delete_unit():
            keys = ("workspace_id", "relative_path", "workspace_id")
            for note, key, vector in zip((a, b, c), keys, vectors, strict=True):
                meta = dep.vec.get_by_id(note.source_id)["metadata"]
                meta[key] = "other"
                dep.vec.upsert_precomputed([note.text], [meta], [note.source_id], [vector])
    a.path.unlink()
    b.path.unlink()
    _write(dep.vault, {"c": ""})
    for _ in range(2):
        out = _import(dep, prune=True)
        assert out["notes_missing"] == 2 and out["unverified_items"] >= 2
        for note in (a, b, c):
            assert dep.vec.get_by_id(note.source_id)["document"] == note.text
            assert dep.graph.get_nodes_by_id(note.note_doc_id)


def test_unreadable_folder_blocks_basename_fallback(dep):
    _write(dep.vault, {"a": "[[one/index]] [[index]]", "b": "[[two/index]]", "two/index": "둘"})
    notes, _ = script._collect_notes(dep.vault)
    out = _import(dep, collected=notes, collect_failures=[{"item": "folder:one", "error": "PermissionError"}])
    a, b, two = (_note(dep, name) for name in ("a", "b", "two/index"))
    assert out["skipped_links"] == 2 and out["unresolved_link_topics"] == 0
    assert (a.note_topic_id, "related_to", two.note_topic_id) not in _edges(dep)
    assert (b.note_topic_id, "related_to", two.note_topic_id) in _edges(dep)
    _write(dep.vault, {"one/index": "하나"})
    assert _import(dep)["skipped_links"] == 0
    assert (a.note_topic_id, "related_to", _note(dep, "one/index").note_topic_id) in _edges(dep)


def test_reimport_linked_note(dep):
    _write(dep.vault, {"a": "원문"})
    (dep.vault / "x.md").symlink_to(dep.vault / "a.md")
    _import(dep)
    out = _import(dep)
    assert out["notes"] == 2 and out["notes_failed"] == 0
    assert dep.docs.get_source(_source(dep, "a"))["metadata"]["relative_path"] == "x.md"


def test_reimport_after_removing_note_link(dep):
    """앞선 가져오기가 링크 이름으로 저장한 원문도 고칠 수 있다."""
    _write(dep.vault, {"a": "옛 글 #old"})
    link = dep.vault / "x.md"
    link.symlink_to(dep.vault / "a.md")
    _import(dep, collected=[_note(dep, "x")])
    link.unlink()
    _write(dep.vault, {"a": "새 글"})
    assert _import(dep)["notes_failed"] == 0
    assert dep.docs.get_source(_source(dep, "a"))["text"] == "새 글"


def test_prune_removed_note_link_keeps_real_source(dep):
    _write(dep.vault, {"a": "원문"})
    link = dep.vault / "x.md"
    link.symlink_to(dep.vault / "a.md")
    _import(dep)
    _import(dep)
    x = _note(dep, "x")
    link.unlink()
    out = _import(dep, prune=True)
    assert out["notes_missing"] == 1 and not out["cleanup_skipped"]
    assert not dep.graph.get_nodes_by_id(x.note_doc_id)
    assert dep.docs.get_source(x.source_id)["text"] == "원문"
    assert dep.vec.get_by_id(x.source_id)["document"] == "원문"


def test_reimport_after_vault_alias(dep):
    root = dep.vault
    _write(root, {"a": "첫 글"})
    dep.vault = root.parent / "alias"
    dep.vault.symlink_to(root, target_is_directory=True)
    assert _import(dep)["notes_failed"] == 0
    dep.vault = root
    _write(root, {"a": "새 글"})
    assert _import(dep)["notes_failed"] == 0
    assert dep.docs.get_source(_source(dep, "a"))["text"] == "새 글"


def test_reimport_nested_vault(dep):
    _write(dep.vault, {"sub/a": "첫 글"})
    assert _import(dep)["notes_failed"] == 0
    dep.vault = dep.vault / "sub"
    _write(dep.vault, {"a": "새 글"})
    assert _import(dep)["notes_failed"] == 0
    assert dep.docs.get_source(_source(dep, "a"))["metadata"]["relative_path"] == "a.md"


@pytest.mark.parametrize("dep", ["single"], indirect=True)
def test_prune_preserves_versioned_document(dep):
    """판본이 없는 다른 노트는 함께 사라져도 지운다."""
    from tests._version_env import batch, law_item

    _write(dep.vault, {"a": "규정", "b": "옛 글", "c": "남는 글"})
    _import(dep)
    a, b = _note(dep, "a"), _note(dep, "b")
    result = dep.mcp("ontology_record_versions", batch=batch(law_item(a.note_doc_id, body="고친 규정")))
    assert result["items"][0]["result"] == "recorded", result
    a.path.unlink()
    b.path.unlink()
    out = _import(dep, prune=True)
    assert out["notes_missing"] == 2 and out["nodes_blocked"] == 1
    assert dep.graph.get_nodes_by_id(a.note_doc_id)
    assert not dep.graph.get_nodes_by_id(b.note_doc_id) and not dep.docs.get_source(b.source_id)
    assert b.source_id not in _semantic(dep, b.text)


def test_prune_retries_unverified_source(dep):
    """같은 팩의 원문도 다른 상대 경로로 저장했으면 지우지 않는다."""
    _write(dep.vault, {"a": "첫 글", "b": "남는 글"})
    _import(dep)
    a = _note(dep, "a")
    meta = dep.docs.get_source(a.source_id)["metadata"]
    with principal_scope(dep.principal):
        stores = [dep.graph, dep.docs, dep.sql, dep.vec]
        with script._Vectors(dep.builder, stores, PACK, nullcontext).delete_unit():
            dep.docs.upsert_source(a.source_id, a.text, {**meta, "relative_path": "other.md"})
    a.path.unlink()
    for _ in range(2):
        out = _import(dep, prune=True)
        assert out["notes_missing"] == out["unverified_items"] == 1
        assert dep.docs.get_source(a.source_id) and dep.graph.get_nodes_by_id(a.note_doc_id)


@pytest.mark.parametrize("dep", ["single"], indirect=True)
def test_prune_preserves_versioned_source(dep):
    from tests._version_env import batch, law_item

    _write(dep.vault, {"a": "규정", "b": "남는 글"})
    _import(dep)
    a = _note(dep, "a")
    item = law_item(a.source_id, body="고친 규정")
    item["target"].update(space="evidence", node_type="TextUnit")
    item["content"]["node_type"] = "TextUnit"
    result = dep.mcp("ontology_record_versions", batch=batch(item))
    assert result["items"][0]["result"] == "recorded", result
    a.path.unlink()
    out = _import(dep, prune=True)
    assert out["nodes_blocked"] == 1 and dep.graph.get_nodes_by_id(a.note_doc_id)
    assert dep.docs.get_source(a.source_id) and dep.vec.get_by_id(a.source_id)


@pytest.mark.parametrize("field", ["source_id", "note_text_id"])
def test_prune_keeps_a_node_with_an_unreadable_vector(dep, monkeypatch, field):
    """메타데이터를 읽지 못한 벡터는 누구의 것인지 알 수 없다. 그 글을 남기고, 읽히면 다음 실행이 지운다(#759)."""
    _write(dep.vault, {"a": "없어질 글", "b": "남는 글"})
    _import(dep)
    note = _note(dep, "a")
    broken, real = getattr(note, field), dep.vec.get_by_id
    note.path.unlink()
    with monkeypatch.context() as patch:
        patch.setattr(dep.vec, "get_by_id", lambda item: {**real(item), "metadata": {}, "property_decode_error": True}
                      if item == broken else real(item))
        out = _import(dep, prune=True)
    assert out["unverified_items"] == 1 and out["sources_deleted"] == (field != "source_id")
    assert dep.graph.get_nodes_by_id(broken) and real(broken)
    assert (dep.docs.get_source(note.source_id) is None) == (field != "source_id")
    assert _import(dep, prune=True)["unverified_items"] == 0
    assert not dep.graph.get_nodes_by_id(broken) and not real(broken)
