"""팩 적재의 임베딩을 write.lock 앞에서 끝내는 ``prepared_load``(#1058).

- 저장된 행, 벡터, 반환한 수가 준비 없는 적재와 같다.
- 저장소와 입력이 그대로면 잠금 안에서 임베딩하지 않는다. 바뀌었으면 빗나간 글만 잠금 안에서 임베딩한다.
- 준비하는 동안 대상 팩이 다시 만들어지면 아무것도 쓰지 않는다.

같은 자료를 새 저장소 둘에 준비 없이 한 번, 준비하고 한 번 적재해 견준다. 합성 자료만 쓴다.
"""

from __future__ import annotations

import contextvars
import logging
import sys
import uuid
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from opencrab.auth import principal_scope
from opencrab.locking import write_lock
from opencrab.pack import load as pack_load
from opencrab.pack.jsonl_io import count_jsonl, seal_jsonl
from opencrab.pack.load import LoadInput, prepared_load
from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError, create_pack, get_pack
from opencrab.pack.prepared_write import PackReplacedError
from opencrab.stores import _prepared_embeddings as embeddings
from opencrab.stores.sql_store import shared_write_unit
from tests._version_env import DIM, PACK
from tests._version_pg_env import PG_URL
from tests._write_entry_env import Deployment
from tests.test_single_incremental_load import _chunk, _edge, _node, _write_jsonl

SECOND = "p-second"
_MODES = ["five", "single",
          pytest.param("pg", marks=pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set"))]
_VOLATILE = {"created_at", "updated_at", "ingested_at", "last_seen", "timestamp", "_ts"}


@pytest.fixture(params=_MODES)
def world(request, tmp_path, monkeypatch):
    """저장소를 새로 여는 함수. 소유자 id가 노드의 글에 들어가므로 늘 같은 값을 쓴다."""
    opened = []
    fixed = uuid.UUID("12345678-1234-4234-8234-123456789abc")

    def open_one():
        with monkeypatch.context() as identity:
            identity.setattr("opencrab.auth.uuid", SimpleNamespace(uuid4=lambda: fixed, UUID=uuid.UUID))
            dep = Deployment(tmp_path / f"store{len(opened)}", monkeypatch, request.param)
        opened.append(dep)
        return _Loads(dep)

    try:
        yield open_one
    finally:
        for dep in opened:
            dep.close()


class _Loads:
    """저장소 하나 위의 적재. ``texts``는 마지막 적재가 임베딩한 글과 그때 잠금이 잡혀 있었는지다."""

    def __init__(self, dep) -> None:
        self.dep, self.count = dep, 0
        self.texts: list[tuple[str, bool]] = []

    def file(self, rows):
        self.count += 1
        return _write_jsonl(self.dep.folder / f"in{self.count}.jsonl", rows)

    def lock(self):
        return write_lock(str(self.dep.folder), timeout=5)

    def __call__(self, nodes, chunks, *, prepared, incremental=True, lock=None, pack=PACK, **options):
        """노드와 청크를 적재하고 두 적재기의 반환값을 돌려준다. 입력은 행이거나 이미 만든 파일이다."""
        files = [rows if hasattr(rows, "exists") else self.file(rows) for rows in (nodes, chunks)]
        lock, before = lock or self.lock, len(self.dep.embedder.calls)
        inputs = [LoadInput(pack, *files, incremental=incremental)]
        with principal_scope(self.dep.principal):
            scope = prepared_load(inputs, builder=self.dep.builder, lock=lock, **options) if prepared else lock()
            try:
                with scope:
                    return self.plain(pack, files, incremental)
            finally:
                self.texts = [(text, held) for group, held in self.dep.embedder.calls[before:] for text in group]

    def plain(self, pack, files, incremental):
        dep = self.dep
        if not incremental:
            return (pack_load.load_nodes(pack, files[0], dep.builder, {}),
                    pack_load.load_chunks(pack, files[1], dep.vec, dep.docs, sql=dep.sql))
        live = pack_load.live_pack_state(pack, dep.graph, dep.docs, dep.vec)
        return (tuple(pack_load.load_nodes_incremental(
                    pack, files[0], dep.builder, {}, live["nodes"], dep.graph, dep.docs, live["doc_node_spaces"],
                    vec=dep.vec, sql=dep.sql)),
                pack_load.load_chunks_incremental(
                    pack, files[1], dep.vec, dep.docs, live["chunks"], sql=dep.sql))

    @property
    def held(self) -> list[str]:
        """잠금 안에서 임베딩한 글."""
        return [text for text, held in self.texts if held]

    def rows(self, pack=PACK) -> dict:
        """그래프와 문서의 행, 벡터의 값까지."""
        dep = self.dep
        live = pack_load.live_pack_state(pack, dep.graph, dep.docs, dep.vec)
        vectors = {row["id"]: (row["document"], [round(float(x), 4) for x in row["embedding"]], _plain(row["metadata"]))
                   for row in dep.vec.export_pack_vectors(pack)}
        docs = {(space, node_id): _plain(dep.docs.get_node_doc(space, node_id)["properties"])
                for node_id, spaces in live["doc_node_spaces"].items() for space in spaces}
        return {"nodes": {k: (*v[:2], _plain(v[2])) for k, v in live["nodes"].items()}, "docs": docs,
                "chunks": {k: (v[0], _plain(v[1])) for k, v in live["chunks"].items()}, "vectors": vectors}

    @contextmanager
    def raw(self):
        """적재기를 거치지 않는 쓰기."""
        shared = getattr(self.dep.sql, "shared_file", None)
        with nullcontext() if shared is None else shared_write_unit(self.dep.sql):
            if shared is not None:
                shared.validate_pack_writes({PACK: shared.pack_incarnation(PACK)})
                shared._uow.requested_pack = PACK
            yield self.dep


def _plain(props):
    return {key: value for key, value in (props or {}).items() if key not in _VOLATILE}


def _outside(loads, action):
    """다른 요청의 쓰기. 이 요청의 임베딩 표가 보이지 않는 문맥에서 돌린다."""
    def run():
        with principal_scope(loads.dep.principal):
            return action()
    return contextvars.Context().run(run)


# ───────────────────── 결과가 같고 잠금 안에서 임베딩하지 않는다 ─────────────────────

_FIRST_NODES = [_node(name) for name in ("same", "changed", "moved", "novec", "nodoc", "staledoc", "c9")]
_FIRST_CHUNKS = [_chunk(i) for i in (1, 2, 3, 4, 5, 9)]
_SECOND_NODES = [
    _node("same"), _node("changed", label="바뀐 이름"), _node("moved", node_type="Concept", space="concept"),
    _node("novec"), _node("nodoc"), _node("staledoc"), _node("new"),
    _node("c9", label="청크와 id가 같은 노드"),
    _node("bad", node_type="CrawlRun"),  # 필수 속성이 없어 문법 위반이다.
    _node("ver:reserved"),
    _node("changed", label="다시 바뀐 이름"),
]
_SECOND_CHUNKS = [
    _chunk(1), _chunk(2, "바뀐 본문"), dict(_chunk(3), document_id="other"), _chunk(4),
    dict(_chunk(5), document_id="other"), _chunk(9), _chunk(6), _chunk(6, "같은 id의 둘째 행"),
    {"id": "ver:reserved", "document_id": "n1", "text": "예약 id의 청크"}, _chunk(7),
]


def _spoil(loads) -> None:
    """벡터 셋과 문서 행 하나를 지우고 문서 행 하나를 어긋나게 한다."""
    with loads.raw() as dep:
        dep.vec.delete(["novec", "c4", "c5"], PACK)
        dep.docs.delete_node_doc("resource", "nodoc")
        dep.docs.upsert_node_doc("resource", "Document", "staledoc", {"pack_id": PACK, "title": "stale"})


@pytest.mark.parametrize("incremental", [True, False])
def test_a_prepared_load_stores_the_same_and_embeds_nothing_under_the_lock(world, incremental):
    results = []
    for prepared in (False, True):
        loads = world()
        assert loads(_FIRST_NODES, _FIRST_CHUNKS, prepared=False, incremental=False) == ((7, 0, 0), (6, 0))
        _spoil(loads)
        counts = loads(_SECOND_NODES, _SECOND_CHUNKS, prepared=prepared, incremental=incremental)
        results.append((counts, loads.rows(), sorted(text for text, _held in loads.texts)))
    assert results[0][0] == results[1][0]
    assert results[0][1] == results[1][1]
    assert results[0][2] == results[1][2] and results[1][2], "더 만들거나 빠뜨린 글이 있다"
    assert loads.held == []
    if incremental:
        nodes, chunks = counts
        assert nodes[:5] == (1, 6, 1, 2, 1), "같은 행은 하나이고, 되풀이한 id의 둘째 행은 err다(#1168)"
        assert chunks[:4] == (2, 3, 1, 2)
        # 바뀐 것이 없으면 임베딩하지 않는다. 같은 id를 다르게 되풀이한 마지막 행도 쓰지 않는다.
        for _ in range(2):
            loads(_SECOND_NODES, _SECOND_CHUNKS, prepared=True)
        assert loads.texts == []


def test_a_full_load_accepts_the_zero_degree_of_an_earlier_load(world):
    """전에 적재한 행에는 생산자가 주지 않은 ``degree`` 0이 있다. 같은 파일의 전량 적재는 그 행을 받는다(#1155)."""
    loads = world()
    rows = [_node("a"), _node("b"), _node("c")]
    loads([{**row, "degree": 0} for row in rows], [], prepared=False, incremental=False)
    before = loads.rows()
    rows[2] = _node("c", label="바뀐 이름")  # 다른 까닭으로 다른 노드는 전처럼 거부한다.
    assert loads(rows, [], prepared=True, incremental=False)[0] == (2, 0, 1)
    assert loads.rows() == before and loads.held == []


def test_a_load_that_is_not_prepared_embeds_under_the_lock(world):
    """앞 시험의 대조군. 잠금을 보는 도우미가 실제로 잠금을 본다."""
    loads = world()
    loads([_node("a")], [_chunk(1)], prepared=False)
    assert len(loads.held) == 2


def test_the_order_in_the_document_loads_and_finalizes_two_packs(world):
    """``docs/pack-contract-layer.md`` 6-4절의 예와 같은 순서다."""
    loads = world()
    dep = loads.dep
    loads([_node("a1"), _node("gone")], [_chunk(1), _chunk(2)], prepared=False)
    before = len(dep.embedder.calls)
    packs = [
        SimpleNamespace(name=PACK, nodes=loads.file([_node("a1"), _node("a2")]), chunks=loads.file([_chunk(1)]),
                        edges=loads.file([_edge("e1", "a1", "a2")])),
        SimpleNamespace(name=SECOND, nodes=loads.file([_node("b1"), _node("b2")]), chunks=loads.file([_chunk(3)]),
                        edges=loads.file([_edge("e1", "b1", "b2")])),
    ]
    with principal_scope(dep.principal):
        with loads.lock():
            for p in packs:
                if get_pack(dep.sql, p.name) is None:
                    p.name = create_pack(dep.sql, dep.user_id, p.name)
        inputs = [LoadInput(p.name, p.nodes, p.chunks) for p in packs]
        with prepared_load(inputs, builder=dep.builder, lock=loads.lock):
            for p in packs:
                live = pack_load.live_pack_state(p.name, dep.graph, dep.docs, dep.vec)
                id_map, applied = {}, set()
                nodes = pack_load.load_nodes_incremental(
                    p.name, p.nodes, dep.builder, id_map, live["nodes"], dep.graph, dep.docs,
                    live["doc_node_spaces"], vec=dep.vec, sql=dep.sql)
                pack_load.load_edges(p.name, p.edges, dep.builder, id_map, applied)
                chunks = pack_load.load_chunks_incremental(
                    p.name, p.chunks, dep.vec, dep.docs, live["chunks"], sql=dep.sql)
                # 문서의 예는 삭제 안전핀을 켠 채 둔다. 이 자료는 절반을 지우므로 끈다.
                pack_load.incremental_finalize(
                    p.name, dep.graph, dep.docs, dep.vec, live, nodes[5], chunks[5], applied, True,
                    count_jsonl(p.nodes), count_jsonl(p.chunks), sql=dep.sql)
    assert set(loads.rows()["vectors"]) == {"a1", "a2", "c1"}
    assert set(loads.rows(SECOND)["vectors"]) == {"b1", "b2", "c3"}
    assert ("a1", "cites", "a2") in pack_load.live_pack_state(PACK, dep.graph, dep.docs, dep.vec)["edges"]
    assert [held for _texts, held in dep.embedder.calls[before:]] == [False] * 4


@pytest.mark.parametrize("incremental", [True, False])
def test_a_node_dumped_by_another_owner_is_prepared(world, incremental):
    """적재기는 덤프에 든 소유자를 지금 소유자로 바꿔 저장한다. 준비도 같은 글을 만든다."""
    loads = world()
    nodes = [_node("a", properties={"owner_id": "someone-else"})]
    assert loads(nodes, [], prepared=True, incremental=incremental)[0][0] == 1
    assert (len(loads.texts), loads.held) == (1, [])


@pytest.mark.parametrize("incremental", [True, False])
def test_a_repeated_new_node_with_another_order_of_properties_is_embedded_once(world, incremental):
    """적재기는 id마다 첫 행만 쓴다(#1168). 속성의 순서만 다른 행은 같은 행이다."""
    loads = world()
    nodes = [_node("a", properties={"aa": 1, "bb": 2}), _node("a", properties={"bb": 2, "aa": 1})]
    assert loads(nodes, [], prepared=True, incremental=incremental)[0][0] == 1
    assert (len(loads.texts), loads.held) == (1, [])


@pytest.mark.parametrize("incremental", [True, False])
def test_a_repeated_new_node_with_other_content_is_refused_by_the_loader(world, incremental):
    """적재기는 id마다 첫 행만 쓴다(#1168). 둘째 행의 글은 준비하지도 않는다."""
    results = []
    for prepared in (False, True):
        loads = world()
        results.append((loads([_node("a"), _node("a", label="다른 이름")], [], prepared=prepared,
                              incremental=incremental), loads.rows()))
    assert results[0] == results[1] and results[0][0][0][0] == 1
    assert (len(loads.texts), loads.held) == (1, [])


@pytest.mark.parametrize("limit", [0, -1, None, 1.5])
def test_a_limit_that_is_not_a_positive_integer_is_refused(world, limit):
    loads = world()
    with pytest.raises(ValueError, match="max_bytes"):
        loads([_node("a")], [], prepared=True, max_bytes=limit)
    assert loads.dep.embedder.calls == []


def test_a_full_load_does_not_embed_a_node_that_shares_its_id_with_a_source(world):
    loads = world()
    loads([], [_chunk(9)], prepared=False, incremental=False)
    assert loads([_node("c9")], [], prepared=True, incremental=False)[0] == (1, 0, 0)
    assert (len(loads.texts), loads.held) == (0, [])


def test_a_changed_node_with_a_nested_space_is_prepared(world):
    """맨 위에 공간이 없는 행은 저장된 공간으로 판정하고 쓴다. 준비도 그 공간을 쓴다."""
    loads = world()
    loads([_node("a")], [], prepared=False)
    row = _node("a", label="바뀐 이름", space=None, properties={"space": "resource"})
    assert loads([row], [], prepared=True)[0][1] == 1
    assert (len(loads.texts), loads.held) == (1, [])


def test_the_first_load_of_a_pack_is_prepared_in_the_batches_of_the_loader(world, monkeypatch):
    loads = world()
    chunks = [_chunk(i) for i in range(pack_load.CHUNK_BATCH + 3)]
    assert loads([], chunks, prepared=True, incremental=False) == ((0, 0, 0), (len(chunks), 0))
    assert [len(group) for group, _held in loads.dep.embedder.calls] == [pack_load.CHUNK_BATCH, 3]
    assert loads.held == []


def test_what_the_lock_block_makes_does_not_stay_in_the_table(world):
    loads = world()
    dep, seen = loads.dep, []
    files = [loads.file([_node(f"a{i}") for i in range(5)]), loads.file([_chunk(1)])]
    with principal_scope(dep.principal), prepared_load(
            [LoadInput(PACK, *files)], builder=dep.builder, lock=loads.lock, max_bytes=1):
        table = embeddings._current.get()
        seen.append((len(table.vectors), table.size))
        assert loads.plain(PACK, files, True)[0][:1] == (5,)
        seen.append((len(table.vectors), table.size))
    assert seen[0] == seen[1] and seen[0][0] == 1


# ───────────────────── 준비한 뒤에 바뀐 것 ─────────────────────


def test_a_write_between_the_plan_and_the_lock_costs_only_the_missed_texts(world):
    first = ([_node("a"), _node("b")], [_chunk(1), _chunk(2)])
    other = ([_node("a", label="남이 바꾼 이름"), _node("b")], [_chunk(1, "남이 바꾼 본문"), _chunk(2)])
    results = []
    for prepared in (False, True):
        loads = world()
        loads(*first, prepared=False)

        def lock(loads=loads):
            _outside(loads, lambda: loads.plain(PACK, [loads.file(rows) for rows in other], True))
            return loads.lock()

        counts = loads([*first[0], _node("new")], [*first[1], _chunk(3)], prepared=prepared, lock=lock)
        results.append((counts, loads.rows()))
    assert results[0] == results[1]
    assert counts[0][:3] == (1, 1, 1) and counts[1][:4] == (1, 1, 0, 1)
    assert len(loads.held) == 2, "남이 바꾼 노드 하나와 청크 하나만 다시 만든다"
    assert any(text.startswith("a ") for text in loads.held) and "본문 1" in loads.held


def test_an_input_that_changes_after_the_plan_is_loaded_as_it_is_now(world):
    loads = world()
    nodes, chunks = loads.file([_node("a")]), loads.file([_chunk(1), _chunk(2)])

    def lock():
        _write_jsonl(chunks, [_chunk(1), _chunk(2, "나중 본문")])
        return loads.lock()

    assert loads(nodes, chunks, prepared=True, lock=lock)[1][0] == 2
    assert loads.rows()["chunks"]["c2"][0] == "나중 본문" == loads.rows()["vectors"]["c2"][0]
    assert loads.held == ["나중 본문"]


def _remake(dep, pack):
    """다른 프로세스가 팩을 지우고 다시 만들었다. 등록 시각은 초 단위라 옛 시각으로 바꿔 둔다."""
    dep.recreate_pack(pack)
    if dep.mode != "single":
        dep.rows(f"UPDATE packs SET created_at = '2001-01-01 00:00:00' WHERE pack_id = '{pack}'")


@pytest.mark.parametrize("what", ["remade", "remade while the plan fails", "deleted", "appeared"])
def test_a_pack_that_changed_while_the_load_was_prepared_stops_every_pack(world, monkeypatch, what):
    loads = world()
    dep, entered = loads.dep, []
    if what != "appeared":
        create_pack(dep.sql, dep.user_id, SECOND)
    if what == "remade while the plan fails":
        def broken(*_args):
            _remake(dep, SECOND)
            raise OSError("injected")

        monkeypatch.setattr(pack_load, "_load_texts", broken)

    def change(_texts):
        dep.embedder.before = lambda texts: None
        if what == "remade":
            _remake(dep, SECOND)
        elif what == "deleted":
            dep.rows(f"DELETE FROM packs WHERE pack_id = '{SECOND}'")
        else:
            create_pack(dep.sql, dep.user_id, SECOND)

    dep.embedder.before = change
    inputs = [LoadInput(PACK, loads.file([_node("a")])), LoadInput(SECOND, loads.file([_node("b")]))]
    with principal_scope(dep.principal), pytest.raises(PackReplacedError):
        with prepared_load(inputs, builder=dep.builder, lock=loads.lock):
            entered.append(True)
    assert entered == [] and loads.rows()["nodes"] == {} == loads.rows(SECOND)["nodes"]
    with loads.lock():
        pass  # 잠금을 놓았다.


def test_a_pack_remade_while_the_load_waits_for_the_lock_stops_it(world):
    loads = world()

    def lock():
        _remake(loads.dep, PACK)
        return loads.lock()

    with pytest.raises(PackReplacedError):
        loads([_node("a")], [], prepared=True, lock=lock)
    assert loads.rows()["nodes"] == {}


def test_another_time_zone_of_the_connection_is_not_another_pack(world, monkeypatch):
    """PostgreSQL은 등록 시각을 접속의 시간대로 적어 준다. 준비하는 동안 접속이 바뀔 수 있다."""
    loads = world()
    if loads.dep.mode != "pg":
        pytest.skip("PostgreSQL only")
    seen = []
    real = pack_load.get_pack

    def get(sql, name):
        row = real(sql, name)
        seen.append(row["created_at"])
        return row

    monkeypatch.setattr(pack_load, "get_pack", get)

    def lock():
        monkeypatch.setenv("PGTZ", "Asia/Seoul")  # libpq가 접속할 때 읽는다.
        loads.dep.env.engine.dispose()
        return loads.lock()

    assert loads([_node("a")], [], prepared=True, lock=lock)[0][0] == 1
    assert len(set(seen)) == 2, "두 읽기의 시간대가 같아 아무것도 확인하지 못했다"


# ───────────────────── 임베딩의 실패 ─────────────────────


def _fail(loads, when):
    def before(texts):
        if when(texts, loads.dep.embedder.locked()):
            raise OSError("injected")
    loads.dep.embedder.before = before


def test_a_failure_while_preparing_costs_no_row(world):
    loads = world()
    _fail(loads, lambda _texts, locked: not locked)
    counts = loads([_node("a"), _node("b")], [_chunk(1), _chunk(2)], prepared=True)
    assert counts[0][0] == 2 and counts[0][4] == 0 and counts[1][0] == 2 and counts[1][4] == 0
    assert len(loads.held) == 4


@pytest.mark.parametrize("incremental", [True, False])
def test_a_text_that_always_fails_costs_the_same_rows(world, incremental):
    results = []
    for prepared in (False, True):
        loads = world()
        _fail(loads, lambda texts, _locked: any("독" in text for text in texts))
        counts = loads([_node("a"), _node("p", label="독"), _node("b")], [_chunk(1), _chunk(2, "독"), _chunk(3)],
                       prepared=prepared, incremental=incremental)
        results.append((counts, loads.rows()["chunks"], loads.rows()["vectors"]))
    assert results[0] == results[1]
    failed = counts[1][4 if incremental else 1]
    assert failed == (3 if loads.dep.mode == "single" else 1), "단일 SQLite는 묶음 전체를 센다"


def test_a_node_that_fails_under_the_lock_does_not_fail_a_chunk_with_the_same_text(world):
    """다섯 파일의 노드 쓰기는 첫 커밋 앞에서 임베딩한다. 그 실패가 적재의 표에 남으면 안 된다."""
    loads = world()
    loads([_node("a")], [], prepared=False)
    text = loads.texts[0][0].replace("a ", "z ", 1).replace("노드 a", "노드 z")
    state = {"left": 1}

    def when(texts, locked):
        if not locked:
            return True
        if text in texts and state["left"]:
            state["left"] -= 1
            return True
        return False

    _fail(loads, when)
    counts = loads([_node("a"), _node("z")], [_chunk(1, text)], prepared=True)
    assert state["left"] == 0, "노드의 글이 예상과 다르다"
    assert counts[0][4] == 1 and counts[1][0] == 1 and counts[1][4] == 0
    assert "c1" in loads.rows()["vectors"]


def test_a_failed_node_write_embeds_its_text_only_once(world):
    loads = world()
    _fail(loads, lambda _texts, _locked: True)
    assert loads([_node("a")], [], prepared=True)[0][4] == 1
    assert len(loads.held) == 1


def test_a_stopped_embedding_server_ends_the_preparation(world, caplog):
    results = []
    caplog.set_level(logging.INFO, logger="opencrab.stores._prepared_embeddings")
    for prepared in (False, True):
        loads = world()
        _fail(loads, lambda _texts, _locked: True)
        results.append(loads([_node(f"a{i}") for i in range(6)], [_chunk(1)], prepared=prepared))
    assert results[0] == results[1]
    assert len(loads.texts) - len(loads.held) == 3
    line, = [r.getMessage() for r in caplog.records if r.getMessage().startswith("write embeddings: pack load")]
    assert "texts=3 failed=3" in line and f"under_lock={len(loads.held)} reasons=prepare_failed:" in line


def test_one_success_starts_the_count_of_failures_again(world):
    loads = world()
    _fail(loads, lambda texts, locked: not locked and "good" not in texts[0])
    names = ["a", "b", "good1", "c", "d", "good2"]
    assert loads([_node(name) for name in names], [], prepared=True)[0][0] == 6
    assert len(loads.texts) - len(loads.held) == 6


# ───────────────────── 상한 ─────────────────────


@pytest.mark.parametrize(("spare", "prepared"), [(-1, 2), (0, 3)])
def test_the_preparation_stops_at_the_limit(world, caplog, spare, prepared):
    caplog.set_level(logging.INFO, logger="opencrab.stores._prepared_embeddings")
    nodes = [_node(f"a{i}") for i in range(5)]
    plain = world()
    counts = plain(nodes, [], prepared=False)
    text = plain.texts[0][0].encode().decode()  # 저장하면서 붙은 UTF-8 사본이 크기에 들지 않게 새로 만든다.
    one = sys.getsizeof(text) + DIM_BYTES(plain) + embeddings._ENTRY_BYTES
    loads = world()
    assert loads(nodes, [], prepared=True, max_bytes=2 * one + spare) == counts
    assert loads.rows() == plain.rows()
    assert (len(loads.texts) - len(loads.held), len(loads.held)) == (prepared, 5 - prepared)
    line, = [r.getMessage() for r in caplog.records if r.getMessage().startswith("write embeddings: pack load")]
    assert f"reasons=over_limit:{5 - prepared}" in line


def DIM_BYTES(loads) -> int:  # noqa: N802
    return 8 * getattr(loads.dep.vec, "_dim", DIM)


def test_a_plan_that_is_not_read_to_the_end_is_closed(world):
    loads, closed = world(), []

    def groups():
        try:
            for number in range(9):
                yield [f"글 {number}"]
        finally:
            closed.append(number)

    plan = groups()  # 붙잡아 둔다. 놓으면 참조가 없어져 저절로 닫힌다.
    with embeddings.request_scope("t"):
        embeddings.prepare(loads.dep.vec, plan, max_bytes=0)
    assert closed == [0]


# ───────────────────── 적재기가 내는 오류 ─────────────────────


def test_a_pack_that_cannot_be_written_is_not_embedded_and_the_loader_refuses(world):
    loads = world()
    dep = loads.dep
    with pytest.raises((PackNotFoundError, PackForbiddenError)):
        loads([_node("a")], [_chunk(1)], prepared=True, pack="nowhere")
    assert loads.texts == []
    # 앞 팩을 준비하지 못해도 뒤 팩은 준비한다.
    inputs = [LoadInput("nowhere", loads.file([_node("x")])), LoadInput(PACK, loads.file([_node("a")]))]
    with principal_scope(dep.principal), prepared_load(inputs, builder=dep.builder, lock=loads.lock):
        assert loads.plain(PACK, [inputs[1].nodes_file, loads.file([])], True)[0][0] == 1
    dep.embedder.assert_outside(1)


@pytest.mark.parametrize(("cut", "prepared"), [("nodes", 0), ("chunks", 2)])
def test_a_cut_input_is_not_embedded_and_the_loader_refuses(world, cut, prepared):
    """청크 파일만 잘렸으면 적재기가 저장하는 노드까지는 잠금 앞에서 준비한다."""
    loads = world()
    files = {"nodes": loads.file([_node("a"), _node("b")]), "chunks": loads.file([_chunk(1), _chunk(2)])}
    seal_jsonl(files[cut])
    files[cut].write_text(files[cut].read_text(encoding="utf-8").splitlines(keepends=True)[0], encoding="utf-8")
    with pytest.raises(RuntimeError, match="완결 표지와 파일이 다르다"):
        loads(files["nodes"], files["chunks"], prepared=True)
    assert (len(loads.texts), loads.held) == (prepared, [])
    rows = loads.rows()
    assert (len(rows["nodes"]), rows["chunks"]) == (prepared, {})


def test_nothing_is_written_when_the_lock_is_not_given(world):
    loads = world()

    @contextmanager
    def busy():
        raise TimeoutError("busy")
        yield

    with pytest.raises(TimeoutError, match="busy"):
        loads([_node("a")], [_chunk(1)], prepared=True, lock=busy)
    assert loads.rows()["nodes"] == {} == loads.rows()["chunks"]
    assert embeddings._current.get() is None


def test_a_row_that_the_plan_cannot_judge_leaves_the_others_prepared(world, monkeypatch):
    loads = world()
    real = pack_load.planned_node

    def planned_node(graph, principal, pack_id, node, **kwargs):
        if node["node_id"] == "odd":
            raise OSError("injected")
        return real(graph, principal, pack_id, node, **kwargs)

    monkeypatch.setattr(pack_load, "planned_node", planned_node)
    assert loads([_node("a"), _node("odd"), _node("b")], [_chunk(1)], prepared=True)[0][0] == 3
    assert len(loads.held) == 1 and loads.held[0].startswith("odd ")


def test_a_load_needs_a_bound_principal(world):
    loads = world()
    with pytest.raises(RuntimeError, match="bound principal"):
        with prepared_load([], builder=loads.dep.builder, lock=loads.lock):
            pass
