"""OntologyBuilder가 문서 저장소의 쓰기와 감사 기록 결과를 영수증에 따로 적는 계약(#168, #375)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest


class _AvailableGraphStub:
    """쓸 수 있는 그래프 저장소. 노드와 엣지 쓰기가 성공한다."""

    # #148: the identity guard probes these before any write. A stub that
    # lacks them is "cannot verify", which is fail-closed and refuses the
    # write -- so the docs branch under test would never be reached. Empty
    # answers = "this id is free", which is what this class assumes.
    def get_node(self, node_type, node_id):  # noqa: ARG002
        return None

    def get_nodes_by_id(self, node_id):  # noqa: ARG002
        return []

    def get_edge(self, *args):  # noqa: ARG002
        return None

    def upsert_node(self, node_type, node_id, properties, space_id):  # noqa: ARG002
        return dict(properties)

    def upsert_edge(self, *args, **kwargs):  # noqa: ARG002
        return True

    def lookup_node_type(self, node_id):  # noqa: ARG002
        return "StubType"

    available = True


def _make_builder(docs: MagicMock) -> tuple:
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.pack.ownership import create_pack
    from opencrab.stores.sql_store import SQLStore
    from tests._pack_fixtures import ensure_test_user

    sql = SQLStore("sqlite:///:memory:")
    ensure_test_user(sql, "test-user")
    pack_id = create_pack(sql, "test-user", "audit-test-pack")
    builder = OntologyBuilder(graph=_AvailableGraphStub(), docs=docs, sql=sql)
    return builder, pack_id


class TestDocsAndAuditMarkers:
    # #148: add_node/add_edge now call current_principal() internally --
    # bind a fixed test principal for every test in this class (see
    # conftest.py's bind_test_principal; scoped to this class only, not the
    # whole module, since the rest of this file doesn't need it).
    pytestmark = pytest.mark.usefixtures("bind_test_principal")

    def test_add_edge_docs_marker_unchanged_on_success(self):
        # Success-path marker stays the literal "audited" — pinned as a
        # public API shape by test_service_paths_characterization.py's
        # TestNodeEdgeWriteMCP/HTTP::test_add_edge_success_shape. Only the
        # error path changes in this fix.
        docs = MagicMock(available=True)
        # #148: the identity guard probes the doc slot; a bare MagicMock
        # answers with another MagicMock, which is fail-closed.
        docs.get_node_doc.return_value = None
        docs.get_source.return_value = None
        docs.log_event.return_value = "ev-1"
        builder, pack_id = _make_builder(docs)

        result = builder.add_edge("subject", "u1", "owns", "resource", "p1", pack_id=pack_id)

        assert result["stores"]["docs"] == "audited"

    def test_add_edge_docs_marker_is_error_when_log_event_raises(self):
        # Red before the fix: this raised RuntimeError out of add_edge
        # entirely instead of degrading gracefully like every other store
        # branch (graph/sql) and like add_node's docs block.
        docs = MagicMock(available=True)
        # #148: the identity guard probes the doc slot; a bare MagicMock
        # answers with another MagicMock, which is fail-closed.
        docs.get_node_doc.return_value = None
        docs.get_source.return_value = None
        docs.log_event.side_effect = RuntimeError("insert failed")
        builder, pack_id = _make_builder(docs)

        result = builder.add_edge("subject", "u1", "owns", "resource", "p1", pack_id=pack_id)

        # #168: the caller-facing marker now carries only the exception's
        # type name, never the raw backend message ("insert failed").
        assert result["stores"]["docs"] == "error: RuntimeError"

    def test_add_edge_docs_marker_unavailable_when_docs_unavailable(self):
        docs = MagicMock(available=False)
        builder, pack_id = _make_builder(docs)

        result = builder.add_edge("subject", "u1", "owns", "resource", "p1", pack_id=pack_id)

        assert result["stores"]["docs"] == "unavailable"
        docs.log_event.assert_not_called()

    def test_add_node_docs_marker_symmetric_success_case(self):
        # Symmetric normal-path check: add_node's docs block (already
        # try/except-protected) continues to report "ok (id=<doc_id>)"
        # now that log_event returns a str instead of None. #375: also
        # pins that a fully successful write now gets its own "audit": "ok"
        # marker, separate from "docs".
        docs = MagicMock(available=True)
        # #148: the identity guard probes the doc slot; a bare MagicMock
        # answers with another MagicMock, which is fail-closed.
        docs.get_node_doc.return_value = None
        docs.get_source.return_value = None
        docs.upsert_node_doc.return_value = "node-doc-1"
        docs.log_event.return_value = "ev-2"
        builder, pack_id = _make_builder(docs)

        result = builder.add_node(
            "subject", "User", "u1",
            {"name": "Alice", "email": "a@ex.com", "role": "admin"},
            pack_id=pack_id,
        )

        assert result["stores"]["docs"] == "ok (id=node-doc-1)"
        assert result["stores"]["audit"] == "ok"
        docs.log_event.assert_called_once()

    def test_add_node_audit_marker_is_error_when_log_event_raises_after_doc_write_succeeds(self):
        # #375 RED before the fix: a log_event-only failure used to
        # overwrite the already-successful doc write's status to "error",
        # corrupting downstream err aggregation and same/chg convergence
        # judgments that read stores["docs"]. The doc write itself must
        # keep reporting success; only "audit" carries the failure.
        docs = MagicMock(available=True)
        docs.get_node_doc.return_value = None
        docs.get_source.return_value = None
        docs.upsert_node_doc.return_value = "node-doc-2"
        docs.log_event.side_effect = RuntimeError("audit_log insert failed")
        builder, pack_id = _make_builder(docs)

        result = builder.add_node(
            "subject", "User", "u2",
            {"name": "Bob", "email": "b@ex.com", "role": "admin"},
            pack_id=pack_id,
        )

        assert result["stores"]["docs"] == "ok (id=node-doc-2)"
        assert result["stores"]["audit"] == "error: RuntimeError"

    def test_add_node_audit_marker_skipped_when_doc_write_itself_fails(self):
        # #375, control-flow-unchanged half of the fix (§3-1): when the doc
        # write itself fails, log_event must still not be attempted (same
        # behavior as before this fix), and "audit" must not silently read
        # as "unavailable" or "ok" -- it gets its own skip marker distinct
        # from a genuine audit failure.
        docs = MagicMock(available=True)
        docs.get_node_doc.return_value = None
        docs.get_source.return_value = None
        docs.upsert_node_doc.side_effect = RuntimeError("nodes collection write failed")
        builder, pack_id = _make_builder(docs)

        result = builder.add_node(
            "subject", "User", "u3",
            {"name": "Carol", "email": "c@ex.com", "role": "admin"},
            pack_id=pack_id,
        )

        assert result["stores"]["docs"] == "error: RuntimeError"
        assert result["stores"]["audit"] == "skipped (doc write failed)"
        docs.log_event.assert_not_called()
