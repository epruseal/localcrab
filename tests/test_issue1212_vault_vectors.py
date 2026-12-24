"""Obsidian에서 가져온 노트가 의미 검색에 나오고, 임베딩은 write.lock 밖에서 한다(#1212)."""

from __future__ import annotations

import pytest

from opencrab.auth import principal_scope
from opencrab.locking import write_lock
from opencrab.pack.fork import _node_id
from opencrab.pack.prepared_write import PackReplacedError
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
    monkeypatch.setattr(script, "HybridQuery", made.make_hybrid)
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


def test_a_vault_that_has_no_vectors_gets_them_from_another_import(dep):
    """임베딩이 되지 않으면 저장하고 수를 알린다. 서버가 멈췄으면 네 번만 묻는다."""
    _write(dep.vault, NOTES)

    def down(texts):
        raise ConnectionError("no server")

    dep.embedder.before = down
    out = _import(dep)
    assert _counts(out) == (2, NODES, 0, 0) and out["nodes_written"] == NODES, out
    dep.embedder.assert_outside(4)
    assert not any(map(dep.vec.get_by_id, _imported(dep))) and dep.docs.get_source(_source(dep, "a"))["text"] == NOTES["a"]

    dep.embedder.before = lambda texts: None
    dep.embedder.calls.clear()
    assert _counts(_import(dep)) == (0, 0, 0, 0)
    dep.embedder.assert_outside(NODES + 2)
    assert _source(dep, "a") in _semantic(dep, "물음")


def test_a_text_that_the_server_refuses_does_not_stop_the_other_texts(dep):
    """잇달아 거부된 글이 있어도 서버가 답하면 나머지를 임베딩한다."""
    _write(dep.vault, {**{f"n{i}": f"거부 {i}" for i in range(4)}, "z": "받는 글"})

    def refuse(texts):
        if any(text.startswith("거부") for text in texts):
            raise ValueError("too long")

    dep.embedder.before = refuse
    out = _import(dep)
    assert _counts(out) == (4, 0, 0, 0), out
    assert dep.vec.get_by_id(_source(dep, "z")) and not dep.vec.get_by_id(_source(dep, "n0"))
    assert all(held is False for _, held in dep.embedder.calls)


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


def test_a_pack_made_again_in_the_meantime_gets_no_notes(tmp_path, monkeypatch):
    dep = Deployment(tmp_path / "store", monkeypatch, "single")
    dep.vault = tmp_path / "vault"
    try:
        _write(dep.vault, {"a": "가나다"})

        def again(texts):
            dep.embedder.before = lambda texts: None
            dep.recreate_pack()

        dep.embedder.before = again
        with pytest.raises(PackReplacedError):
            _import(dep)
        assert _imported(dep) == set()
    finally:
        dep.close()


def test_a_note_removed_after_it_was_read_is_stored(dep):
    """쓰는 동안에는 파일을 다시 보지 않는다(#342)."""
    _write(dep.vault, {"a": "가나다"})
    notes = script._collect_notes(dep.vault)[0]
    source_id = _source(dep, "a")
    (dep.vault / "a.md").unlink()
    out = _import(dep, collected=notes)
    assert _counts(out) == (0, 0, 0, 0) and dep.docs.get_source(source_id)["text"] == "가나다"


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
