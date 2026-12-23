"""Focused store controls for issue #516 source integrity."""

from __future__ import annotations

import json

import pytest


@pytest.fixture
def sql_store(tmp_path):
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    return LocalSQLDocStore(str(tmp_path / "docs.db"))


def test_sql_write_hides_integrity_and_exact_scope_is_strict(sql_store):
    sql_store.upsert_source("source", "full text", {"pack_id": "pack"})

    source = sql_store.get_source("source")
    assert source["text"] == "full text"
    assert "source_integrity" not in source
    scoped = sql_store.get_source_scoped_exact("source", ["pack"])
    assert scoped["source_id"] == "source"
    assert scoped["source_integrity"]["state"] == "complete"
    assert sql_store.get_source_scoped_exact("source", ["other"]) is None


def test_sql_explicit_unknown_is_sticky_and_public_shape_omits_it(sql_store):
    sql_store._exec_write(
        "INSERT INTO doc_sources(source_id, text, metadata, ingested_at) "
        "VALUES (:source_id, :text, :metadata, :ingested_at)",
        {
            "source_id": "source",
            "text": "text",
            "metadata": json.dumps({"pack_id": "pack"}),
            "ingested_at": "2026-01-01T00:00:00+00:00",
        },
    )
    sql_store._exec_write(
        "INSERT INTO doc_source_integrity(source_id, source_integrity) "
        "VALUES (:source_id, :source_integrity)",
        {
            "source_id": "source",
            "source_integrity": json.dumps({"version": 1, "state": "unknown"}),
        },
    )

    state = sql_store.read_source_state_exact("source")
    assert state is not None and state.complete is False
    sql_store.rewrite_source_metadata("source", {"pack_id": "pack"}, state)
    assert sql_store.read_source_state_exact("source").complete is False
    assert "source_integrity" not in sql_store.get_source("source")


def test_sql_legacy_positional_row_has_no_helper_state(sql_store):
    sql_store._exec_write(
        "INSERT INTO doc_sources VALUES ('legacy', 'text', '{}', '2026-01-01')", {}
    )

    state = sql_store.read_source_state_exact("legacy")
    assert state is not None and state.complete is True


@pytest.mark.parametrize(
    ("case", "record_change", "scope", "expected_id", "expected_text"),
    [
        ("complete", {}, {"pack"}, "source", "text"),
        ("legacy", {"_source_classification": {"state_kind": "legacy_absent"}}, {"pack"}, "source", "text"),
        ("row-id", {"source_id": "other"}, {"pack"}, "source", "text"),
        ("classification-id", {"_source_classification": {"source_id": "other"}}, {"pack"}, "source", "text"),
        ("expected-id", {}, {"pack"}, "other", "text"),
        ("row-text", {"text": "other"}, {"pack"}, "source", "text"),
        ("classification-text", {"_source_classification": {"text": "other"}}, {"pack"}, "source", "text"),
        ("expected-text", {}, {"pack"}, "source", "other"),
        ("metadata-pack", {"metadata": {"pack_id": "other"}}, {"pack"}, "source", "text"),
        ("classification-pack", {"_source_classification": {"pack_id": "other"}}, {"pack"}, "source", "text"),
        ("scope-out", {}, {"other"}, "source", "text"),
        ("scope-string", {}, "pack", "source", "text"),
        ("scope-mapping", {}, {"pack": True}, "source", "text"),
        ("scope-nonstring", {}, {1}, "source", "text"),
        ("digest", {"_source_classification": {"text_digest": "0" * 64}}, {"pack"}, "source", "text"),
        ("complete-equals", {"_source_classification": {"complete": 1}}, {"pack"}, "source", "text"),
        ("unknown", {"_source_classification": {"complete": True, "state_kind": "unknown"}}, {"pack"}, "source", "text"),
        ("malformed", {"_source_classification": {"complete": True, "state_kind": "malformed"}}, {"pack"}, "source", "text"),
        ("unsupported", {"_source_classification": {"complete": True, "state_kind": "unsupported_version"}}, {"pack"}, "source", "text"),
        ("present-null", {"_source_classification": {"complete": True, "state_kind": "present_null"}}, {"pack"}, "source", "text"),
        ("absent", {"_source_classification": {"complete": True, "state_kind": "absent"}}, {"pack"}, "source", "text"),
        ("state-kind-list", {"_source_classification": {"state_kind": []}}, {"pack"}, "source", "text"),
        ("state-kind-mapping", {"_source_classification": {"state_kind": {}}}, {"pack"}, "source", "text"),
    ],
)
def test_validate_source_row_payload(case, record_change, scope, expected_id, expected_text):
    from opencrab.stores._source_integrity import (
        strict_utf8_digest,
        validate_source_row_payload,
    )

    text = "text"
    digest = strict_utf8_digest(text)
    assert digest is not None
    record = {
        "source_id": "source",
        "text": text,
        "metadata": {"pack_id": "pack"},
        "_source_classification": {
            "source_id": "source",
            "text": text,
            "pack_id": "pack",
            "text_digest": digest,
            "complete": True,
            "state_kind": "complete",
        },
    }
    for key, value in record_change.items():
        if key == "_source_classification":
            record[key].update(value)
        else:
            record[key] = value

    result = validate_source_row_payload(
        record,
        permitted_packs=scope,
        expected_source_id=expected_id,
        expected_text=expected_text,
    )
    if case in {"complete", "legacy"}:
        assert result == ("source", "pack", text, digest)
    else:
        assert result is None, case


def test_sql_scoped_exact_rejects_decoded_metadata_without_owned_pack(sql_store):
    sql_store.upsert_source("source", "text", {"pack_id": "pack"})
    sql_store._exec_write(
        "UPDATE doc_sources SET metadata=:metadata WHERE source_id=:source_id",
        {"source_id": "source", "metadata": '{"pack_id":"pack","pack_id":"pack"}'},
    )

    assert sql_store.get_source_scoped_exact("source", ["pack"]) is None


def test_local_sql_delete_reuse_has_no_stale_helper(sql_store):
    sql_store.upsert_source("source", "first", {"pack_id": "pack"})
    assert sql_store.delete_sources_with_state(["source"]) == 1
    assert sql_store._fetch_one(
        "SELECT source_id FROM doc_source_integrity WHERE source_id=:source_id",
        {"source_id": "source"},
    ) is None

    sql_store._exec_write(
        "INSERT INTO doc_sources VALUES ('source', 'legacy', '{}', '2026-01-01')", {}
    )
    state = sql_store.read_source_state_exact("source")
    assert state is not None and state.complete is True


def test_sql_integrity_write_rolls_back_with_fts(sql_store):
    if not sql_store._fts_ok:
        pytest.skip("SQLite FTS5 is unavailable")
    real_conn = sql_store._conn

    class FailFts:
        def __init__(self, conn):
            self.conn = conn

        @property
        def in_transaction(self):
            return self.conn.in_transaction

        def execute(self, sql, params=None):
            if "INSERT INTO doc_sources_fts" in sql:
                raise RuntimeError("forced FTS failure")
            return self.conn.execute(sql) if params is None else self.conn.execute(sql, params)

        def commit(self):
            return self.conn.commit()

        def rollback(self):
            return self.conn.rollback()

    sql_store._local.conn = FailFts(real_conn)
    try:
        with pytest.raises(RuntimeError, match="forced FTS failure"):
            sql_store.upsert_source("source", "text", {"pack_id": "pack"})
    finally:
        sql_store._local.conn = real_conn
    assert sql_store.get_source("source") is None

_VALID_HELPER = '{"version": 1, "state": "complete", "text_digest": "DIGEST"}'


@pytest.mark.parametrize(
    ("helper", "text_length", "state_kind", "complete"),
    [
        pytest.param('{"version": 1, "state": "unknown"}', 100, "unknown", False, id="sql-unknown-valid"),
        pytest.param("null", 100, "present_null", False, id="sql-present-null"),
        pytest.param(_VALID_HELPER.replace('"version": 1', '"version": true'), 100, "malformed", False, id="sql-version-bool"),
        pytest.param(_VALID_HELPER.replace('"version": 1', '"version": 1.0'), 100, "malformed", False, id="sql-version-float"),
        pytest.param(_VALID_HELPER.replace('"version": 1', '"version": 1e0'), 100, "malformed", False, id="sql-version-1e0"),
        pytest.param(_VALID_HELPER.replace('"version": 1', '"version": 2'), 100, "unsupported_version", False, id="sql-version-unsupported"),
        pytest.param(_VALID_HELPER.replace("}", ', "extra": 1}'), 100, "malformed", False, id="sql-keyset-complete-extra"),
        pytest.param('{"version": 1, "state": "unknown", "extra": 1}', 100, "malformed", False, id="sql-keyset-unknown-extra"),
        pytest.param('{"version": 1, "state": "complete"}', 100, "malformed", False, id="sql-keyset-missing-digest"),
        pytest.param(_VALID_HELPER.replace("DIGEST", "DIGESTUPPER"), 100, "complete", False, id="sql-digest-uppercase"),
        pytest.param(_VALID_HELPER.replace("DIGEST", "DIGESTPREFIX"), 100, "complete", False, id="sql-digest-prefix"),
        pytest.param(_VALID_HELPER.replace("DIGEST", "DIGESTOTHER"), 100, "complete", False, id="sql-digest-mismatch"),
        pytest.param(_VALID_HELPER, 100, "complete", True, id="sql-complete-valid"),
        pytest.param('{"version":0,"version":1,"state":"complete","text_digest":"DIGEST"}', 100, "unknown", False, id="sql-duplicate-version"),
        pytest.param("{not json", 100, "malformed", False, id="sql-bad-json"),
        pytest.param('"complete"', 100, "malformed", False, id="sql-json-string-scalar"),
        pytest.param('{"version":1,"state":"complete","text_digest":NaN}', 100, "unknown", False, id="sql-nonfinite"),
        pytest.param(None, 100, "legacy_absent", True, id="sql-helper-absent-legacy"),
    ],
)
def test_strict_integrity_decoder_matrix(tmp_path, helper, text_length, state_kind, complete):
    from opencrab.stores._source_integrity import strict_utf8_digest

    text = "x" * text_length
    digest = strict_utf8_digest(text)
    other_digest = strict_utf8_digest("other text")
    assert digest is not None and other_digest is not None
    if helper is not None:
        helper = (
            helper.replace("DIGESTUPPER", digest.upper())
            .replace("DIGESTPREFIX", digest[:8])
            .replace("DIGESTOTHER", other_digest)
            .replace("DIGEST", digest)
        )
    normal_digest = strict_utf8_digest("normal")

    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    store = LocalSQLDocStore(str(tmp_path / "docs.db"))
    for source_id, source_text, source_helper in (
        ("target", text, helper),
        ("normal", "normal", json.dumps(
            {"version": 1, "state": "complete", "text_digest": normal_digest}
        )),
    ):
        store._exec_write(
            "INSERT INTO doc_sources(source_id, text, metadata, ingested_at) "
            "VALUES (:source_id, :text, :metadata, :ingested_at)",
            {
                "source_id": source_id,
                "text": source_text,
                "metadata": json.dumps({"pack_id": "pack"}),
                "ingested_at": "2026-01-01T00:00:00+00:00",
            },
        )
        if source_helper is not None:
            store._exec_write(
                "INSERT INTO doc_source_integrity(source_id, source_integrity) "
                "VALUES (:source_id, :source_integrity)",
                {"source_id": source_id, "source_integrity": source_helper},
            )

    state = store.read_source_state_exact("target")
    assert state is not None
    assert state.complete is complete
    assert state.text_digest == digest
    scoped = store.get_source_scoped_exact("target", ["pack"])
    assert scoped is not None
    classification = scoped["_source_classification"]
    assert classification["state_kind"] == state_kind
    assert classification["complete"] is complete
    assert classification["text_digest"] == digest
    assert store.read_source_state_exact("normal").complete is True


def test_source_copy_context_resets_after_error(sql_store):
    """#516 G1 ledger row: a failing write inside the copy context leaves no bound state."""
    from opencrab.stores._source_integrity import (
        SourceCopyState,
        current_source_copy_state,
        source_copy_context,
        strict_utf8_digest,
    )

    state = SourceCopyState("sqlite", "source", "body", strict_utf8_digest("body"), False)
    seen = []
    real_upsert = sql_store.upsert_source

    def failing_upsert(source_id, text, metadata):
        seen.append(current_source_copy_state())
        raise RuntimeError("forced write failure")

    sql_store.upsert_source = failing_upsert  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="forced write failure"):
        with source_copy_context(state):
            sql_store.upsert_source("source", "body", {"pack_id": "pack"})

    assert seen == [state], "the state was bound while the write ran"
    assert current_source_copy_state() is None
    sql_store.upsert_source = real_upsert  # type: ignore[method-assign]
    sql_store.upsert_source("source", "body", {"pack_id": "pack"})
    assert sql_store.read_source_state_exact("source").complete is True, "no state leaked into the next write"
