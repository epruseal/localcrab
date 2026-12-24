"""#168 (Fix G) regression: which ``ValueError`` from a graph write reaches the caller.

A bare ``ValueError`` raised DURING the graph write is not this codebase's
own rejection. Its text can carry low-level driver detail, so
``OntologyBuilder.add_node``/``add_edge`` record it through
``_safe_store_status(exc)`` (the exception's type name only) and do not
re-raise it to ``opencrab/mcp/tools/graph.py``'s handler-level
``except ValueError as exc: return {"error": str(exc), ...}``.

``GraphPropertyValidationError(ValueError)`` is the marker that this
codebase's own property and identity validation raises
(``opencrab/common/graph_identity.py``). It stays in the re-raise tuple, so a
caller-data-shape rejection keeps its own safe message instead of an opaque
``"error: ValueError"`` per-store failure.

Reverse mutation: put bare ``ValueError`` back into the re-raise tuple and the
first two tests go RED; remove ``GraphPropertyValidationError`` and the last
two go RED.
"""

from __future__ import annotations

import pytest

from opencrab.common.graph_identity import (
    GraphPropertyValidationError,
    normalize_edge_properties,
    normalize_node_properties,
)
from opencrab.ontology.builder import OntologyBuilder
from opencrab.pack.ownership import create_pack
from opencrab.stores.sql_store import SQLStore
from tests._pack_fixtures import ensure_test_user


class _BareValueErrorGraphStub:
    """Graph store stub whose write calls raise a bare ``ValueError``.

    The identity-guard probe methods (``get_node``/``get_nodes_by_id``/
    ``get_edge``/``lookup_node_type``) answer "this id is free" / "resolves
    to a fixed type", so the write call below is actually reached instead of
    being refused earlier by the identity guard.
    """

    available = True

    def get_node(self, node_type, node_id):  # noqa: ARG002
        return None

    def get_nodes_by_id(self, node_id):  # noqa: ARG002
        return []

    def get_edge(self, *args):  # noqa: ARG002
        return None

    def lookup_node_type(self, node_id):  # noqa: ARG002
        return "StubType"

    def upsert_node(self, **kwargs):  # noqa: ARG002
        raise ValueError("low-level driver detail")

    def upsert_edge(self, *args, **kwargs):  # noqa: ARG002
        raise ValueError("low-level driver detail")


def _make_builder() -> tuple[OntologyBuilder, str]:
    from unittest.mock import MagicMock

    sql = SQLStore("sqlite:///:memory:")
    ensure_test_user(sql, "test-user")
    pack_id = create_pack(sql, "test-user", "issue168-valueerror-test-pack")
    docs = MagicMock(available=False)
    builder = OntologyBuilder(graph=_BareValueErrorGraphStub(), docs=docs, sql=sql)
    return builder, pack_id


@pytest.mark.usefixtures("bind_test_principal")
class TestBareValueErrorIsNotReraisedOrLeaked:
    def test_add_node_bare_valueerror_is_caught_not_reraised(self):
        builder, pack_id = _make_builder()

        # Must NOT raise -- add_node/add_edge never propagate a per-store
        # write failure to the caller (see builder.py's module docstring).
        # Before Fix G, ValueError sat in the re-raise tuple and this call
        # would raise ValueError("low-level driver detail") instead of
        # returning a dict.
        result = builder.add_node(
            "subject", "User", "u-issue168",
            properties={"name": "Issue168 Test User", "email": "u-issue168@example.com", "role": "admin"},
            pack_id=pack_id,
        )

        # The driver's own decode-error text must never reach the caller --
        # only the exception's type name, same shape as every other
        # per-store failure in this module (_safe_store_status).
        assert result["stores"]["graph"] == "error: ValueError"

    def test_add_edge_bare_valueerror_is_caught_not_reraised(self):
        builder, pack_id = _make_builder()
        builder.add_node(
            "subject", "User", "u-issue168-from",
            properties={"name": "Issue168 From", "email": "from@example.com", "role": "admin"},
            pack_id=pack_id,
        )
        builder.add_node(
            "resource", "Dataset", "d-issue168-to",
            properties={"name": "Issue168 Dataset"},
            pack_id=pack_id,
        )

        result = builder.add_edge(
            "subject", "u-issue168-from", "owns", "resource", "d-issue168-to",
            pack_id=pack_id,
        )

        assert result["stores"]["graph"] == "error: ValueError"


class _GraphPropertyValidationGraphStub:
    """Graph store stub whose write calls raise ``GraphPropertyValidationError``
    with the message the real validation helpers use
    (``normalize_node_properties``/``normalize_edge_properties``).
    """

    available = True

    def get_node(self, node_type, node_id):  # noqa: ARG002
        return None

    def get_nodes_by_id(self, node_id):  # noqa: ARG002
        return []

    def get_edge(self, *args):  # noqa: ARG002
        return None

    def lookup_node_type(self, node_id):  # noqa: ARG002
        return "StubType"

    def upsert_node(self, **kwargs):  # noqa: ARG002
        raise GraphPropertyValidationError("reserved graph property")

    def upsert_edge(self, *args, **kwargs):  # noqa: ARG002
        raise GraphPropertyValidationError("reserved graph property")


def _make_property_validation_builder() -> tuple[OntologyBuilder, str]:
    from unittest.mock import MagicMock

    sql = SQLStore("sqlite:///:memory:")
    ensure_test_user(sql, "test-user")
    pack_id = create_pack(sql, "test-user", "issue168-graphpropvalidation-test-pack")
    docs = MagicMock(available=False)
    builder = OntologyBuilder(graph=_GraphPropertyValidationGraphStub(), docs=docs, sql=sql)
    return builder, pack_id


class _GraphPropertyValidationEdgeOnlyGraphStub(_GraphPropertyValidationGraphStub):
    """Same as ``_GraphPropertyValidationGraphStub``, except ``upsert_node``
    succeeds -- so an ``add_edge`` test can set up its two endpoint nodes
    first, then trigger the ``GraphPropertyValidationError`` only on the
    edge write itself.
    """

    def upsert_node(self, **kwargs):
        return dict(kwargs.get("properties") or {})


def _make_property_validation_edge_builder() -> tuple[OntologyBuilder, str]:
    from unittest.mock import MagicMock

    sql = SQLStore("sqlite:///:memory:")
    ensure_test_user(sql, "test-user")
    pack_id = create_pack(sql, "test-user", "issue168-graphpropvalidation-edge-test-pack")
    docs = MagicMock(available=False)
    builder = OntologyBuilder(graph=_GraphPropertyValidationEdgeOnlyGraphStub(), docs=docs, sql=sql)
    return builder, pack_id


@pytest.mark.usefixtures("bind_test_principal")
class TestGraphPropertyValidationErrorIsReraisedNotAbsorbed:
    """Counterexample this issue's dual adversarial verification round 1
    raised against the first version of this fix: a ``ValueError`` this
    codebase's own property/identity validation raises INSIDE the graph
    write try block (not the driver's own bare ``ValueError``) must keep
    stopping the whole write and keep its own safe message -- not get
    silently absorbed into ``_safe_store_status(exc) == "error: ValueError"``
    the way the two tests above prove a genuine driver decode error should
    be.
    """

    def test_add_node_property_validation_error_reraises_with_safe_message(self):
        builder, pack_id = _make_property_validation_builder()

        # Must raise -- unlike the driver's own bare ValueError (see the two
        # tests above), a GraphPropertyValidationError is this codebase's
        # own input-shape rejection and must stop the whole write, the same
        # way NodeIdentityConflict/EdgeIdentityConflict/
        # GraphSchemaMigrationRequired/GraphWriteUnavailable already do.
        with pytest.raises(GraphPropertyValidationError) as excinfo:
            builder.add_node(
                "subject", "User", "u-issue168-propval",
                properties={"name": "Issue168 Prop Validation User", "email": "u@example.com", "role": "admin"},
                pack_id=pack_id,
            )

        # The exact safe, fixed-string message must survive unconverted --
        # not be replaced by a type-name-only receipt.
        assert str(excinfo.value) == "reserved graph property"

    def test_add_edge_property_validation_error_reraises_with_safe_message(self):
        builder, pack_id = _make_property_validation_edge_builder()
        builder.add_node(
            "subject", "User", "u-issue168-propval-from",
            properties={"name": "Issue168 From", "email": "from@example.com", "role": "admin"},
            pack_id=pack_id,
        )
        builder.add_node(
            "resource", "Dataset", "d-issue168-propval-to",
            properties={"name": "Issue168 Dataset"},
            pack_id=pack_id,
        )

        with pytest.raises(GraphPropertyValidationError) as excinfo:
            builder.add_edge(
                "subject", "u-issue168-propval-from", "owns", "resource", "d-issue168-propval-to",
                pack_id=pack_id,
            )

        assert str(excinfo.value) == "reserved graph property"


class TestGraphIdentityLoneSurrogateIsGraphPropertyValidationError:
    """Dual adversarial verification round 1 (design v2) counterexample:
    ``_validate_json()``'s ``.encode("utf-8")`` calls used to run unwrapped,
    so a lone UTF-16 surrogate in a property value or object key raised a
    raw built-in ``UnicodeEncodeError`` -- a ``ValueError`` subclass, but
    NOT a ``GraphPropertyValidationError`` instance, so it would have
    bypassed the re-raise tuple above and fallen back to the opaque
    ``"error: ValueError"`` path despite being this codebase's own grammar
    check, same as every other raise in this module. This proves the fix
    (wrapping those two calls) closes that gap, and that the safe message
    never repeats the offending surrogate code point.
    """

    def test_lone_surrogate_property_value_raises_graph_property_validation_error(self):
        with pytest.raises(GraphPropertyValidationError) as excinfo:
            normalize_node_properties("n1", {"name": "bad\udcff surrogate"})

        assert str(excinfo.value) == "graph properties must not contain lone surrogate code points"
        assert "\udcff" not in str(excinfo.value)

    def test_lone_surrogate_property_key_raises_graph_property_validation_error(self):
        with pytest.raises(GraphPropertyValidationError) as excinfo:
            normalize_node_properties("n1", {"bad\udcff key": "value"})

        assert str(excinfo.value) == "graph properties object keys must not contain lone surrogate code points"
        assert "\udcff" not in str(excinfo.value)

    def test_reserved_edge_property_raises_graph_property_validation_error(self):
        with pytest.raises(GraphPropertyValidationError) as excinfo:
            normalize_edge_properties("a", "owns", "b", {"edge_key": "forged"})

        assert str(excinfo.value) == (
            "reserved graph property 'edge_key': the graph writes it, so put your value under another name")
        assert "forged" not in str(excinfo.value)
