"""Pack-scoped raw vector export/import contract (issue #200).

The consumer is ``pack_fork`` (#201): export a pack's vectors whole, rewrite
the ids and the ownership tag, import them into a new pack without ever
calling the embedding function. These tests pin the properties that flow
makes load-bearing on every backend. An embedding round-trips exactly, and an
id that already exists is refused.

See ``opencrab/stores/_vector_base.py`` for the contract text and
``docs/vector-backends.md`` for the backend fidelity table.
"""

from __future__ import annotations

import math

import pytest
from _vec_helpers import MockEF, build_vector_store

BACKENDS = ["sqlite-vec", "sqlite-vec-binary", "pg"]

SRC_PACK = "srcpack"
DST_PACK = "dstpack"
OTHER_PACK = "otherpack"


class CountingEF(MockEF):
    """MockEF that records how many times it was asked to embed."""

    def __init__(self, dim: int = 32) -> None:
        super().__init__(dim)
        self.calls = 0
        self.texts = 0

    def __call__(self, input):  # noqa: A002 - EF interface
        self.calls += 1
        self.texts += len(input)
        return super().__call__(input)


def _make(backend: str, tmp_path, *, ef=None, dim: int = 32):
    if backend.startswith("sqlite-vec"):
        # Skip rather than error when the extension is absent, the way the pg
        # branch of build_vector_store already does for a missing DSN. An
        # unavailable backend is an environment fact, not a failure of this
        # contract, and erroring would make every one of these cases show up
        # in a regression diff on machines without the extension.
        pytest.importorskip("sqlite_vec")
        return build_vector_store(
            "sqlite-vec",
            tmp_path,
            dim,
            ef=ef,
            **({"ann": "binary"} if backend.endswith("binary") else {}),
        )
    return build_vector_store(backend, tmp_path, dim, ef=ef)


def _drop_pg(backend: str, store) -> None:
    """Shared *_test DB must not accumulate tables (parity-suite convention)."""
    if backend != "pg":
        return
    try:
        from sqlalchemy import text

        with store._engine.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {store._table}"))
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


@pytest.fixture(params=BACKENDS)
def store(request, tmp_path):
    ef = CountingEF(32)
    s = _make(request.param, tmp_path, ef=ef)
    assert s.available
    s._test_ef = ef
    s._test_backend = request.param
    yield s
    _drop_pg(request.param, s)
    if hasattr(s, "close"):
        s.close()


CORPUS = [
    ("n1", "apple fruit red sweet", {"space": "s1", "node_id": "n1", "kind": "a"}),
    ("n2", "banana fruit yellow soft", {"space": "s1", "node_id": "owner-n2"}),
    ("n3", "car vehicle fast road", {"space": "s2", "char_start": 17}),
    ("n4", "train vehicle rail steel", {"space": "s1", "score": 0.25}),
    ("n5", "python snake reptile green", {"space": "s2"}),
]


def _seed(store, pack: str = SRC_PACK, corpus=None):
    corpus = CORPUS if corpus is None else corpus
    texts = [t for _, t, _ in corpus]
    ids = [i for i, _, _ in corpus]
    metas = [{**m, "pack_id": pack} for _, _, m in corpus]
    store.upsert_texts(texts=texts, metadatas=metas, ids=ids)
    return ids


def _remap(records, dst: str = DST_PACK):
    """What #201 does between export and import: new ids, new ownership tag,
    and the reference keys that name the source pack's id-space."""
    out = []
    for rec in records:
        new_id = f"{rec['id']}@{dst}"
        meta = {**rec["metadata"], "pack_id": dst}
        for key in ("node_id", "source_id", "document_id"):
            if key in meta:
                meta[key] = f"{meta[key]}@{dst}"
        copy = {**rec, "id": new_id, "metadata": meta}
        out.append(copy)
    return out


# ---------------------------------------------------------------------------
# Round-trip: completeness, fidelity, isolation
# ---------------------------------------------------------------------------


class TestRoundTrip:
    def test_export_returns_the_whole_pack_and_nothing_else(self, store):
        _seed(store)
        _seed(store, OTHER_PACK, corpus=[("z1", "unrelated text", {})])

        records = store.export_pack_vectors(SRC_PACK)

        assert {r["id"] for r in records} == {i for i, _, _ in CORPUS}
        assert all(r["metadata"]["pack_id"] == SRC_PACK for r in records)

    def test_export_embedding_is_a_list_of_python_floats(self, store):
        """The contract says list[float], not a numpy array or numpy scalars.

        ``isinstance`` would not catch it -- ``isinstance(np.float64(0.1),
        float)`` is True -- so the type is compared exactly.
        """
        _seed(store)

        for record in store.export_pack_vectors(SRC_PACK):
            assert type(record["embedding"]) is list
            assert all(type(x) is float for x in record["embedding"])

    def test_embedding_survives_the_round_trip(self, store):
        _seed(store)
        source = {r["id"]: r for r in store.export_pack_vectors(SRC_PACK)}

        store.import_vectors(_remap(source.values()), pack_id=DST_PACK)

        copied = {r["id"]: r for r in store.export_pack_vectors(DST_PACK)}
        assert len(copied) == len(source)
        for src_id, src in source.items():
            dst = copied[f"{src_id}@{DST_PACK}"]
            assert dst["embedding"] == src["embedding"]

    def test_document_and_unrewritten_metadata_survive_the_round_trip(self, store):
        _seed(store)
        source = {r["id"]: r for r in store.export_pack_vectors(SRC_PACK)}

        store.import_vectors(_remap(source.values()), pack_id=DST_PACK)

        copied = {r["id"]: r for r in store.export_pack_vectors(DST_PACK)}
        for src_id, src in source.items():
            dst = copied[f"{src_id}@{DST_PACK}"]
            assert dst["document"] == src["document"]
            untouched = {"pack_id", "node_id", "source_id", "document_id"}
            for key, value in src["metadata"].items():
                if key not in untouched:
                    assert dst["metadata"][key] == value

    def test_import_never_calls_the_embedding_function(self, store):
        _seed(store)
        records = _remap(store.export_pack_vectors(SRC_PACK))
        before = store._test_ef.calls

        store.import_vectors(records, pack_id=DST_PACK)

        assert store._test_ef.calls == before

    def test_the_copy_is_searchable_in_its_new_pack(self, store):
        _seed(store)
        store.import_vectors(
            _remap(store.export_pack_vectors(SRC_PACK)), pack_id=DST_PACK
        )

        src_hits = store.query("apple fruit red sweet", 3, {"pack_id": SRC_PACK})
        dst_hits = store.query("apple fruit red sweet", 3, {"pack_id": DST_PACK})

        assert [h["id"] for h in dst_hits] == [
            f"{h['id']}@{DST_PACK}" for h in src_hits
        ]

    def test_importing_does_not_disturb_the_source_pack(self, store):
        _seed(store)
        before = {r["id"]: r for r in store.export_pack_vectors(SRC_PACK)}

        store.import_vectors(_remap(before.values()), pack_id=DST_PACK)

        after = {r["id"]: r for r in store.export_pack_vectors(SRC_PACK)}
        assert set(after) == set(before)
        for node_id, record in before.items():
            assert after[node_id]["embedding"] == record["embedding"]
            assert after[node_id]["metadata"] == record["metadata"]
        assert not [
            h for h in store.query("apple fruit", 10, {"pack_id": SRC_PACK})
            if h["id"].endswith(f"@{DST_PACK}")
        ]

    def test_export_of_an_unknown_pack_is_empty(self, store):
        _seed(store)

        assert store.export_pack_vectors("no-such-pack") == []

    def test_importing_nothing_is_a_no_op(self, store):
        _seed(store)
        before = store.count()

        assert store.import_vectors([], pack_id=DST_PACK) == []
        assert store.count() == before

    def test_import_returns_the_landed_ids_in_order(self, store):
        _seed(store)
        records = _remap(store.export_pack_vectors(SRC_PACK))

        landed = store.import_vectors(records, pack_id=DST_PACK)

        assert landed == [r["id"] for r in records]


# ---------------------------------------------------------------------------
# Ownership: what the contract enforces, and what it deliberately does not
# ---------------------------------------------------------------------------


class TestOwnership:
    def test_a_record_still_tagged_with_the_source_pack_is_rejected(self, store):
        """The failure #201 is most likely to make: rewrite the id, forget the
        ownership tag. Nothing in the storage layer would catch it -- the ids
        do not collide -- and the copies would land back in the source pack.
        """
        _seed(store)
        records = store.export_pack_vectors(SRC_PACK)
        for record in records:
            record["id"] = f"{record['id']}@{DST_PACK}"  # id only, tag left alone
        before = store.count()

        with pytest.raises(ValueError, match="disagrees with the declared target"):
            store.import_vectors(records, pack_id=DST_PACK)

        assert store.count() == before

    def test_metadata_without_a_pack_tag_is_stamped(self, store):
        store.import_vectors(
            [{"id": "fresh", "embedding": [0.1] * 32, "document": "d",
              "metadata": {"space": "s1"}}],
            pack_id=DST_PACK,
        )

        exported = store.export_pack_vectors(DST_PACK)
        assert [r["metadata"]["pack_id"] for r in exported] == [DST_PACK]

    def test_a_reference_key_pointing_elsewhere_is_allowed(self, store):
        """``metadata["node_id"]`` may legitimately differ from the record id --
        a chunk vector names its OWNING node. An earlier revision enforced
        equality here and that rejected normal packs, so this pins the
        non-enforcement.
        """
        store.import_vectors(
            [{"id": "chunk-1", "embedding": [0.2] * 32, "document": "c",
              "metadata": {"node_id": "some-other-node"}}],
            pack_id=DST_PACK,
        )

        exported = store.export_pack_vectors(DST_PACK)
        assert exported[0]["metadata"]["node_id"] == "some-other-node"

    def test_the_retired_pack_alias_is_dropped(self, store):
        """Legacy rows can carry ``pack`` alongside ``pack_id`` (#159/#171).
        Carrying it into the new pack would plant the source pack's name there.
        """
        store.import_vectors(
            [{"id": "legacy", "embedding": [0.3] * 32, "document": "l",
              "metadata": {"pack": "an-older-name", "space": "s1"}}],
            pack_id=DST_PACK,
        )

        metadata = store.export_pack_vectors(DST_PACK)[0]["metadata"]
        assert "pack" not in metadata
        assert metadata["pack_id"] == DST_PACK
        assert metadata["space"] == "s1"

    def test_an_id_that_already_exists_is_refused(self, store):
        """Slot identity is node_id alone and global, so an existing id means
        another pack's row.
        """
        _seed(store)
        taken = CORPUS[0][0]
        before = {r["id"]: r for r in store.export_pack_vectors(SRC_PACK)}

        with pytest.raises(Exception):
            store.import_vectors(
                [{"id": taken, "embedding": [0.4] * 32, "document": "intruder",
                  "metadata": {"space": "s9"}}],
                pack_id=DST_PACK,
            )

        after = {r["id"]: r for r in store.export_pack_vectors(SRC_PACK)}
        assert after[taken]["document"] == before[taken]["document"]
        assert after[taken]["metadata"] == before[taken]["metadata"]
        assert store.export_pack_vectors(DST_PACK) == []


# ---------------------------------------------------------------------------
# Input validation -- all of it before any store is touched
# ---------------------------------------------------------------------------


def _one(**over):
    base = {"id": "v1", "embedding": [0.1] * 32, "document": "d", "metadata": {}}
    base.update(over)
    return base


class TestValidation:
    @pytest.mark.parametrize(
        "records, expected",
        [
            ("not-a-sequence", "records must be a sequence"),
            ([["not", "a", "dict"]], "must be a dict"),
            ([{"embedding": [0.1] * 32}], "missing"),
            ([_one(id="")], "non-empty str"),
            ([_one(id=7)], "non-empty str"),
            ([_one(metadata="nope")], "metadata must be a dict"),
            ([_one(embedding=[])], "embedding is empty"),
            ([_one(embedding="0.1")], "must be a sequence of numbers"),
            ([_one(extra="surprise")], "unknown key"),
            ([_one(id="dup"), _one(id="dup")], "duplicate id"),
            ([_one(embedding=[0.1] * 8)], "!= table dim"),
            ([_one(id="a"), _one(id="b", embedding=[0.1] * 31)], "dimensionally uniform"),
            ([_one(embedding=[1e40] + [0.1] * 31)], "finite float32"),
            ([_one(document=7)], "document must be str or None"),
            ([_one(metadata={7: "x"})], "non-str key"),
            ([_one(embedding=[True] * 32)], "finite float32"),
            ([_one(metadata={"pack_id": ""})], "disagrees with the declared target"),
            ([_one(metadata={"pack_id": None})], "disagrees with the declared target"),
            ([_one(uris="file:///a.png")], "unknown key"),
        ],
    )
    def test_a_bad_batch_is_refused_without_touching_the_store(
        self, store, records, expected
    ):
        _seed(store)
        before = {r["id"]: r for r in store.export_pack_vectors(SRC_PACK)}

        with pytest.raises(ValueError, match=expected):
            store.import_vectors(records, pack_id=DST_PACK)

        assert {
            r["id"]: r for r in store.export_pack_vectors(SRC_PACK)
        } == before
        assert store.export_pack_vectors(DST_PACK) == []

    @pytest.mark.parametrize("pack_id", ["", 1, None])
    def test_a_bad_target_pack_is_refused(self, store, pack_id):
        """The record metadata deliberately carries no ``pack_id``: with one,
        the per-record mismatch check would fire first and hide whether the
        argument itself is validated at all.
        """
        _seed(store)
        before = store.count()

        with pytest.raises(ValueError, match="pack_id must be a non-empty str"):
            store.import_vectors([_one()], pack_id=pack_id)

        assert store.count() == before

    def test_an_empty_batch_still_validates_the_target_pack(self, store):
        with pytest.raises(ValueError, match="pack_id must be a non-empty str"):
            store.import_vectors([], pack_id="")

    def test_the_callers_records_are_not_mutated(self, store):
        records = [{"id": "keep", "embedding": [0.1] * 32, "document": "d",
                    "metadata": {"space": "s1"}},
                   {"id": "bad", "embedding": [0.1] * 4, "metadata": {}}]

        with pytest.raises(ValueError):
            store.import_vectors(records, pack_id=DST_PACK)

        assert records[0]["metadata"] == {"space": "s1"}

    def test_validation_runs_before_the_store_is_reached(self, store):
        """A rejected batch must fail in validation, not on the way into the
        backend -- otherwise the error depends on the backend and a partly
        applied write becomes possible.

        The store is left ``available`` but pointed at storage that cannot
        work, so reaching it would raise something other than the
        ``ValueError`` asserted here. Making it unavailable instead would
        trip the RuntimeError guard first and prove nothing.
        """
        records = [_one(embedding=[0.1] * 8)]
        original = store._table
        store._table = "no_such_table_for_import"
        try:
            assert store.available
            with pytest.raises(ValueError):
                store.import_vectors(records, pack_id=DST_PACK)
        finally:
            store._table = original


class TestAvailability:
    def test_both_methods_refuse_an_unavailable_store(self, store):
        store._available = False
        try:
            with pytest.raises(RuntimeError):
                store.export_pack_vectors(SRC_PACK)
            with pytest.raises(RuntimeError):
                store.import_vectors([_one()], pack_id=DST_PACK)
        finally:
            store._available = True


class TestFieldsWithNoNaturalFixture:
    """Shapes the seeded corpus cannot produce, but the contract still names."""

    def test_a_document_less_record_round_trips(self, store):
        """``document`` is ``str | None`` in the contract, but nothing that
        goes through ``upsert_texts`` can produce ``None`` -- only an import
        can. Without this the None branch of every export is unexercised.
        """
        store.import_vectors(
            [{"id": "silent", "embedding": [0.7] * 32, "document": None,
              "metadata": {"space": "s1"}}],
            pack_id=DST_PACK,
        )

        assert store.export_pack_vectors(DST_PACK)[0]["document"] is None

    def test_export_is_not_truncated_at_scale(self, store):
        """The seeded corpus is far too small to catch a stray LIMIT that only
        bites past a page boundary.
        """
        count = 250
        store.import_vectors(
            [{"id": f"bulk{i}", "embedding": [(i % 89) / 100.0] * 32,
              "document": f"doc {i}", "metadata": {"seq": i}}
             for i in range(count)],
            pack_id=SRC_PACK,
        )

        assert len(store.export_pack_vectors(SRC_PACK)) == count


# ---------------------------------------------------------------------------
# The export predicate must not drift from pack/load.py's
# ---------------------------------------------------------------------------


class TestPredicateEquivalence:
    def test_export_selects_exactly_what_live_vec_ids_selects(self, store):
        """``pack/load.py`` reaches into the raw handles to enumerate a pack's
        vectors, and ``delete_pack``/``live_pack_state`` act on that set. Two
        implementations of the same predicate drift; this pins them together.
        """
        from opencrab.pack.load import _live_vec_ids

        _seed(store)
        _seed(store, OTHER_PACK, corpus=[("z1", "unrelated", {})])

        exported = {r["id"] for r in store.export_pack_vectors(SRC_PACK)}

        assert exported == _live_vec_ids(store, SRC_PACK)


# ---------------------------------------------------------------------------
# sqlite-vec: the binary shape's derived column
# ---------------------------------------------------------------------------


class TestSqliteVecBinaryShape:
    def test_the_bit_column_is_rederived_identically(self, tmp_path):
        """``embedding_bit`` is written on every insert but only read by the
        migration path -- the ANN cache recomputes sign bits from the floats --
        so a wrong value here would not fail any search-level assertion.
        """
        pytest.importorskip("sqlite_vec")
        store = build_vector_store("sqlite-vec", tmp_path, 32, ann="binary")
        assert store._has_bit_column
        _seed(store)

        store.import_vectors(
            _remap(store.export_pack_vectors(SRC_PACK)), pack_id=DST_PACK
        )

        rows = store._conn.execute(
            f"SELECT node_id, pack_id, embedding_bit FROM {store._table}"
        ).fetchall()
        bits = {(r["pack_id"], r["node_id"]): bytes(r["embedding_bit"]) for r in rows}
        for node_id, _text, _meta in CORPUS:
            assert bits[(DST_PACK, f"{node_id}@{DST_PACK}")] == bits[
                (SRC_PACK, node_id)
            ]
        store.close()


# ---------------------------------------------------------------------------
# pgvector: text round-trip fidelity
# ---------------------------------------------------------------------------


class TestBatchRollback:
    """A collision partway through must leave nothing behind.

    #201's compensation assumes an import either lands whole or not at all.
    Without this the ``_tx()`` / ``engine.begin()`` scope could be narrowed to one record
    at a time and nothing would notice.
    """

    @pytest.mark.parametrize("backend", ["sqlite-vec", "sqlite-vec-binary", "pg"])
    def test_a_collision_partway_through_rolls_the_batch_back(
        self, backend, tmp_path
    ):
        store = _make(backend, tmp_path)
        try:
            store.import_vectors(
                [{"id": "occupied", "embedding": [0.9] * 32, "document": "held",
                  "metadata": {}}],
                pack_id=OTHER_PACK,
            )
            batch = [
                {"id": f"roll{i}", "embedding": [(i + 1) / 10.0] * 32,
                 "document": f"d{i}", "metadata": {}}
                for i in range(5)
            ]
            batch.append({"id": "occupied", "embedding": [0.1] * 32,
                          "document": "clash", "metadata": {}})

            with pytest.raises(Exception):
                store.import_vectors(batch, pack_id=DST_PACK)

            assert store.export_pack_vectors(DST_PACK) == []
        finally:
            _drop_pg(backend, store)
            if hasattr(store, "close"):
                store.close()


class TestPgVectorLiteral:
    def test_negative_zero_keeps_its_sign(self, tmp_path):
        """pgvector renders -0.0 as ``-0``; ``json.loads`` would read that as
        the integer 0 and drop the sign, and pgvector's own ``=`` cannot tell
        the difference either, so nothing else would catch it.
        """
        store = build_vector_store("pg", tmp_path, 32)
        try:
            embedding = [-0.0, 0.0] + [0.5] * 30
            store.import_vectors(
                [{"id": "signed", "embedding": embedding, "document": "d",
                  "metadata": {}}],
                pack_id=DST_PACK,
            )

            got = store.export_pack_vectors(DST_PACK)[0]["embedding"]

            assert math.copysign(1.0, got[0]) == -1.0
            assert math.copysign(1.0, got[1]) == 1.0
        finally:
            _drop_pg("pg", store)
            store.close()

    def test_nested_metadata_round_trips(self, tmp_path):
        """pgvector stores metadata as jsonb with no sanitising, so a pack can
        legitimately hold non-scalar values -- ``/api/ingest`` forwards the
        caller's dict verbatim. Narrowing the contract to scalar values
        would make such a pack impossible to fork, so the round-trip is pinned
        here rather than left to a fixture that happens to use scalars.
        """
        store = build_vector_store("pg", tmp_path, 32)
        try:
            nested = {"tags": ["a", "b"], "extent": {"start": 1, "end": 9}}
            store.import_vectors(
                [{"id": "nested", "embedding": [0.5] * 32, "document": "d",
                  "metadata": dict(nested)}],
                pack_id=SRC_PACK,
            )

            exported = store.export_pack_vectors(SRC_PACK)[0]
            assert exported["metadata"]["tags"] == ["a", "b"]
            assert exported["metadata"]["extent"] == {"start": 1, "end": 9}

            store.import_vectors(_remap(exported for _ in [0]), pack_id=DST_PACK)
            copied = store.export_pack_vectors(DST_PACK)[0]
            assert copied["metadata"]["tags"] == ["a", "b"]
        finally:
            _drop_pg("pg", store)
            store.close()


class TestSqliteVecNullMetadata:
    def test_export_survives_a_null_metadata_column(self, tmp_path):
        """Externally written rows can leave the aux metadata column NULL;
        ``get_by_id`` and the KNN path both guard it, so export must too.
        """
        pytest.importorskip("sqlite_vec")
        store = build_vector_store("sqlite-vec", tmp_path, 32)
        try:
            import sqlite_vec

            with store._tx() as conn:
                conn.execute(
                    f"INSERT INTO {store._table}"
                    "(node_id, pack_id, embedding, document, metadata)"
                    " VALUES (?, ?, ?, ?, NULL)",
                    ("raw", SRC_PACK, sqlite_vec.serialize_float32([0.1] * 32), "d"),
                )

            record = store.export_pack_vectors(SRC_PACK)[0]

            assert record["metadata"] == {}
        finally:
            store.close()

    def test_export_survives_a_json_null_metadata_column(self, tmp_path):
        """Distinct from an SQL NULL: the text ``null`` decodes to ``None``,
        which is not a dict, and every caller spreads this value.
        """
        pytest.importorskip("sqlite_vec")
        store = build_vector_store("sqlite-vec", tmp_path, 32)
        try:
            store.import_vectors(
                [{"id": "jnull", "embedding": [0.1] * 32, "document": "d",
                  "metadata": {}}],
                pack_id=SRC_PACK,
            )
            with store._tx() as conn:
                conn.execute(
                    f"UPDATE {store._table} SET metadata = 'null'"
                    " WHERE node_id = ?",
                    ("jnull",),
                )

            record = store.export_pack_vectors(SRC_PACK)[0]

            assert record["metadata"] == {}
            assert {**record["metadata"], "pack_id": DST_PACK}
        finally:
            store.close()


@pytest.mark.parametrize("ann", ["", "binary"])
def test_sqlite_insert_checks_final_json(tmp_path, ann):
    """두 표 모두 최종 직렬화에서 중복 키를 거부한다."""
    store = build_vector_store("sqlite-vec", tmp_path, ann=ann)
    try:
        with pytest.raises(ValueError, match="duplicate"):
            store._insert_params("bad", "sample", {1: "a", "1": "b"}, [0.1] * 32)
    finally:
        store.close()


@pytest.mark.parametrize("raw", [None, [], [1], "broken"])
def test_pg_vector_decode_marks_every_read(raw, caplog):
    """드라이버가 객체 이외의 값을 주면 모든 읽기가 같은 표식을 단다."""
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    from opencrab.stores.pg_vector_store import PgVectorStore

    row = SimpleNamespace(node_id="bad", metadata=raw, document="sample", distance=0.1, embedding="[1,0]")
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = [row]
    conn.execute.return_value.fetchone.return_value = row
    store = PgVectorStore.__new__(PgVectorStore)
    store._available = True
    store._ef_search = 10
    store._table = "sample"
    store._pg_connection = lambda: nullcontext(conn)
    store._embed = Mock(wraps=MockEF(2))
    warning = "cannot read vector metadata: code=vector_metadata_corrupt rows="
    for hit in (store._hit(row), store.query("sample")[0], store.get_by_id("bad"),
                store.distances_of([1, 0], ["bad"], ["P0"])[0], store.export_pack_vectors("P0")[0]):
        assert hit["metadata"] == {}
        assert hit["property_decode_error"] is True
    assert [msg for msg in caplog.messages if "code=vector_metadata_corrupt" in msg] == [warning + "1"] * 4

    good = SimpleNamespace(node_id="good", metadata={"pack_id": "P0"}, document="sample", distance=0.2)
    other = SimpleNamespace(node_id="other", metadata=raw, document="sample", distance=0.15)
    conn.execute.return_value.fetchall.side_effect = [[row, other], [good]]
    store._embed.reset_mock()
    caplog.clear()
    assert [hit["id"] for hit in store.query("sample", 2, {"pack_id": "P0"})] == ["good"]
    assert [msg for msg in caplog.messages if "code=vector_metadata_corrupt" in msg] == [warning + "2"]
    store._embed.assert_called_once()
    sql = str(conn.execute.call_args.args[0])
    assert "jsonb_typeof(metadata) = 'object'" in sql.split("LIMIT")[0]

    judge = Mock(spaces=[], calls={"exact": 0})
    judge.scope.table.return_value = store._table
    judge.scope.present = False
    judge.scope.pg_snapshot.return_value = nullcontext(conn)
    judge.general_sql.return_value = "TRUE"
    store._iterative = False
    conn.execute.return_value.fetchall.side_effect = [[row], [good]]
    store._embed.reset_mock()
    caplog.clear()
    assert [hit["id"] for hit in store.query("sample", 1, {"pack_id": "P0"}, version=judge)] == ["good"]
    store._embed.assert_called_once()
    assert [msg for msg in caplog.messages if "code=vector_metadata_corrupt" in msg] == [warning + "1"]
