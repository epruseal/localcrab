"""pack_create's two-phase registry lifecycle (#170, design v4 §3.5).

pack_create now reserves its registry row status='creating' BEFORE writing
any content, and every failure past the first content-writer call
(``builder.add_node``) ends in a ``partial`` demotion -- never a delete. The
only delete left anywhere in this function is the anchor-identity-conflict
branch, which runs BEFORE ``builder.add_node`` is ever called (see
``opencrab/pack/ownership.py``'s ``delete_pack_row`` docstring and
``opencrab/pack/lifecycle.py``'s module docstring for the "why" this file
pins the "what" of).

Conventions follow tests/test_packs_registry.py's MCP-tool-level section: a
real in-memory SQLite ``SQLStore`` wired into ``ctx["sql"]`` (
``mark_pack_ready``/``mark_pack_partial``/``delete_pack_row`` all do
``result.rowcount > 0`` internally, which a bare ``MagicMock`` cannot
satisfy -- it raises ``TypeError`` on the comparison), and
``opencrab.mcp.tools._get_context`` patched at the PACKAGE level (see
``opencrab/mcp/tools/pack.py``'s module docstring for why a submodule-level
patch would not be observed). Principals are literal ``Principal(user_id=...)``
values, same as ``test_packs_registry.py``'s ``TestPackCreateCollision``/
``TestPackPublish`` sections. SQLite enforces ``packs.owner_id`` FK now
(#181), so the ``sql`` fixture below plants each literal owner this file
uses ("alice", "mallory", "someone-else") as a ``users`` row via
``tests._pack_fixtures.ensure_test_user``.
"""

from __future__ import annotations

from unicodedata import normalize
from unittest.mock import MagicMock, patch

import pytest

from opencrab.auth import Principal, principal_scope
from opencrab.pack.ownership import (
    PACK_STATUS_CREATING,
    PACK_STATUS_PARTIAL,
    PACK_STATUS_READY,
    begin_pack_creation,
    delete_pack_row,
    get_pack,
)
from opencrab.pack.read_scope import assert_registry_covers_graph


@pytest.fixture
def sql():
    from opencrab.stores.sql_store import SQLStore
    from tests._pack_fixtures import ensure_test_user

    store = SQLStore("sqlite:///:memory:")
    ensure_test_user(store, "alice")
    # "mallory" is this file's stand-in for a second, adversarial owner
    # (see _steal_owner and the *_squat_then_* helpers below) -- plant it
    # here too so every test gets it for free, the same as "alice".
    ensure_test_user(store, "mallory")
    # "someone-else" is a third literal owner used by the retained-pack
    # tests below (begin_pack_creation(sql, "someone-else", ...)).
    ensure_test_user(store, "someone-else")
    return store


def _base_ctx(sql, **overrides):
    """Same shape as tests/test_packs_registry.py's ``_base_ctx`` -- see
    there for why each of these defaults is what it is."""
    builder = MagicMock()
    builder.add_node.return_value = {"stores": {"graph": "ok"}}
    ctx = {
        "graph": MagicMock(),
        "vector": MagicMock(),
        "docs": MagicMock(),
        "sql": sql,
        "builder": builder,
        "impact": MagicMock(),
        "hybrid": MagicMock(),
        "billing": MagicMock(),
    }
    for name in ("graph", "docs", "vector"):
        ctx[name].has_pack_rows.return_value = False
    ctx["graph"].get_node.return_value = None
    ctx["graph"].get_node_by_id.return_value = None
    ctx["graph"].get_nodes_by_id.return_value = []
    ctx["graph"].get_edge.return_value = None
    ctx["graph"].lookup_node_type.return_value = "Entity"
    ctx["docs"].get_node_doc.return_value = None
    ctx["docs"].get_source.return_value = None
    ctx["vector"].get_by_id.return_value = None
    ctx.update(overrides)
    return ctx


def _create(ctx, **kwargs):
    from opencrab.mcp.tools import pack_create

    with patch("opencrab.mcp.tools._get_context", return_value=ctx):
        with principal_scope(Principal(user_id="alice", is_local=True, disabled=False)):
            return pack_create(**kwargs)


def _steal_owner(sql_, pack_id, owner_id):
    """A ``mark_pack_ready`` stand-in simulating another process changing
    the row's owner between ``begin_pack_creation`` and the finalize check --
    then reporting False, same as the real function would for a row it no
    longer matches."""
    from sqlalchemy import text

    with sql_._engine.begin() as conn:
        conn.execute(
            text("UPDATE packs SET owner_id = :o WHERE pack_id = :p"),
            {"o": "mallory", "p": pack_id},
        )
    return False


def _demote_underneath(sql_, pack_id, owner_id):
    """A ``mark_pack_ready`` stand-in simulating a concurrent repair-pass
    demotion racing in first."""
    from sqlalchemy import text

    with sql_._engine.begin() as conn:
        conn.execute(
            text("UPDATE packs SET status = 'partial' WHERE pack_id = :p"),
            {"p": pack_id},
        )
    return False


def _promote_underneath(sql_, pack_id, owner_id):
    """A ``mark_pack_ready`` stand-in simulating a concurrent repair-pass
    (or operator ``--promote``) already promoting the row first."""
    from sqlalchemy import text

    with sql_._engine.begin() as conn:
        conn.execute(
            text("UPDATE packs SET status = 'ready' WHERE pack_id = :p"),
            {"p": pack_id},
        )
    return False


def _vanish_row(sql_, pack_id, owner_id):
    """A ``mark_pack_ready`` stand-in simulating an operator's manual
    ``DELETE FROM packs`` racing in first -- the only way ``get_pack`` can
    return ``None`` here, since no branch of ``pack_create`` itself deletes
    a row past the anchor write (see this module's docstring)."""
    delete_pack_row(sql_, pack_id, owner_id)
    return False


# ---------------------------------------------------------------------------
# 1. normal path
# ---------------------------------------------------------------------------


class TestNormalPath:
    @pytest.mark.parametrize("title, expected", [
        ("여름 정원", "여름-정원"),
        (normalize("NFD", "여름 정원"), "여름-정원"),
        (normalize("NFD", "가을 정원 2027"), "가을-정원-2027"),
        (normalize("NFD", "Café 정원"), "cafe-정원"),
        ("Café garden", "caf-garden"),
        ("Garden Notes", "garden-notes"),
        ("2027", "2027"),
        ("\u1113\u1161", "pack"),
    ])
    def test_auto_id_joins_only_hangul(self, sql, title, expected):
        """id에서만 한글 자모를 합친다. 등록부에는 받은 제목을 그대로 쓴다."""
        result = _create(_base_ctx(sql), title=title)
        assert "error" not in result, result
        assert result["pack_id"] == expected
        assert get_pack(sql, expected)["title"] == title

    def test_normal_creates_ready_pack_and_ingests(self, sql):
        ctx = _base_ctx(sql)
        result = _create(ctx, title="My Pack", pack_id="my-pack")

        assert "error" not in result
        assert result["pack_id"] == "my-pack"
        assert result["status"] == "ok"
        row = get_pack(sql, "my-pack")
        assert row is not None
        assert row["status"] == PACK_STATUS_READY
        assert row["owner_id"] == "alice"
        ctx["builder"].add_node.assert_called_once()
        _, call_kwargs = ctx["builder"].add_node.call_args
        assert call_kwargs["pack_anchor"] is True


# ---------------------------------------------------------------------------
# 2 & 3. anchor identity conflict -- the ONLY delete branch (§3.0), and its
# delete-fails-so-demote-instead fallback
# ---------------------------------------------------------------------------


class TestIdentityConflictDeletion:
    def test_conflict_before_writer_deletes_the_row_and_never_calls_add_node(self, sql):
        ctx = _base_ctx(sql)
        # the anchor slot is already claimed by a DIFFERENT pack_id
        ctx["graph"].get_node.return_value = {"pack_id": "someone-elses-pack"}

        result = _create(ctx, title="My Pack", pack_id="taken-anchor")

        assert "error" in result
        assert get_pack(sql, "taken-anchor") is None, (
            "the identity-conflict branch is the ONLY delete point (§3.0) -- "
            "the row must be gone, not merely demoted"
        )
        ctx["builder"].add_node.assert_not_called()

    def test_conflict_when_delete_fails_demotes_to_partial_instead(self, sql):
        ctx = _base_ctx(sql)
        ctx["graph"].get_node.return_value = {"pack_id": "someone-elses-pack"}

        with patch("opencrab.pack.ownership.delete_pack_row", return_value=False):
            result = _create(ctx, title="My Pack", pack_id="taken-anchor-2")

        assert "error" in result
        row = get_pack(sql, "taken-anchor-2")
        assert row is not None, "a failed delete must never silently vanish the row"
        assert row["status"] == PACK_STATUS_PARTIAL
        ctx["builder"].add_node.assert_not_called()


# ---------------------------------------------------------------------------
# 4. all four anchor_verdict branches, with distinguishable messages, plus
# the startup non-conflict check
# ---------------------------------------------------------------------------


class TestAnchorVerdictBranches:
    def test_ambiguous_commit_that_actually_landed_joins_ready_path(self, sql):
        ctx = _base_ctx(sql)
        ctx["builder"].add_node.return_value = {
            "stores": {"graph": "error: connection dropped after commit"}
        }
        # reprobe finds it under THIS pack_id -- the commit actually landed
        ctx["graph"].get_node.return_value = {"pack_id": "verdict-graph"}

        result = _create(ctx, title="P", pack_id="verdict-graph")

        assert "error" not in result
        row = get_pack(sql, "verdict-graph")
        assert row["status"] == PACK_STATUS_READY

    def test_optional_only_verdict_demotes_with_distinguishing_message(self, sql):
        ctx = _base_ctx(sql)
        ctx["builder"].add_node.return_value = {
            "stores": {"graph": "error: disk I/O", "docs": "ok"}
        }
        ctx["graph"].get_node.return_value = None  # graph: absent
        ctx["docs"].get_node_doc.return_value = {
            "properties": {"pack_id": "verdict-optional"}
        }  # docs: present

        result = _create(ctx, title="P", pack_id="verdict-optional")

        assert "error" in result
        assert "optional store" in result["error"]
        row = get_pack(sql, "verdict-optional")
        assert row is not None
        assert row["status"] == PACK_STATUS_PARTIAL

    def test_absent_verdict_demotes_without_deleting(self, sql):
        ctx = _base_ctx(sql)
        ctx["builder"].add_node.return_value = {"stores": {"graph": "error: disk I/O"}}
        # graph/docs/vector all default to absent already

        result = _create(ctx, title="P", pack_id="verdict-absent")

        assert "error" in result
        assert "no store at all" in result["error"]
        row = get_pack(sql, "verdict-absent")
        assert row is not None, (
            "even ANCHOR_ABSENT never deletes (§3.0) -- a slow remote commit "
            "landing after this check would otherwise orphan the graph"
        )
        assert row["status"] == PACK_STATUS_PARTIAL

    def test_unverifiable_verdict_demotes_without_deleting(self, sql):
        ctx = _base_ctx(sql)
        ctx["builder"].add_node.return_value = {"stores": {"graph": "error: disk I/O"}}
        calls = {"n": 0}

        def _flaky_get_node(*_a, **_kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return None  # pre-write identity probe: no conflict
            raise RuntimeError("graph read boom")  # post-write reprobe: cannot verify

        ctx["graph"].get_node.side_effect = _flaky_get_node

        result = _create(ctx, title="P", pack_id="verdict-unverifiable")

        assert "error" in result
        assert "could not be verified" in result["error"]
        row = get_pack(sql, "verdict-unverifiable")
        assert row is not None
        assert row["status"] == PACK_STATUS_PARTIAL

    def test_optional_absent_unverifiable_messages_are_all_distinguishable(self, sql):
        """Design v4 §3.5 requires the three non-graph verdicts to read
        differently to an operator even though they all take the SAME
        registry action (mark_pack_partial, never delete)."""
        ctx_optional = _base_ctx(sql)
        ctx_optional["builder"].add_node.return_value = {
            "stores": {"graph": "error: x", "docs": "ok"}
        }
        ctx_optional["docs"].get_node_doc.return_value = {
            "properties": {"pack_id": "distinct-optional"}
        }
        msg_optional = _create(ctx_optional, title="P", pack_id="distinct-optional")["error"]

        ctx_absent = _base_ctx(sql)
        ctx_absent["builder"].add_node.return_value = {"stores": {"graph": "error: x"}}
        msg_absent = _create(ctx_absent, title="P", pack_id="distinct-absent")["error"]

        ctx_unverifiable = _base_ctx(sql)
        ctx_unverifiable["builder"].add_node.return_value = {"stores": {"graph": "error: x"}}
        calls = {"n": 0}

        def _flaky(*_a, **_kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            raise RuntimeError("boom")

        ctx_unverifiable["graph"].get_node.side_effect = _flaky
        msg_unverifiable = _create(ctx_unverifiable, title="P", pack_id="distinct-unverifiable")[
            "error"
        ]

        messages = {msg_optional, msg_absent, msg_unverifiable}
        assert len(messages) == 3, (
            f"the three verdicts must produce distinguishable messages, got: {messages}"
        )


class TestStartupNonConflict:
    def test_partial_and_creating_rows_still_cover_graph_pack_ids(self, sql):
        ctx = _base_ctx(sql)
        ctx["builder"].add_node.return_value = {"stores": {"graph": "error: disk I/O"}}
        _create(ctx, title="P", pack_id="startup-partial")
        row = get_pack(sql, "startup-partial")
        assert row["status"] == PACK_STATUS_PARTIAL

        # A row a crashed request left in 'creating' with no write attempted
        # at all.
        begin_pack_creation(sql, "alice", "startup-creating", title="c")

        graph_stub = MagicMock()
        graph_stub.available = True
        graph_stub.list_pack_ids.return_value = {"startup-partial", "startup-creating"}

        # Must NOT raise -- read_scope's registry-covers-graph check is
        # status-agnostic (SELECT pack_id FROM packs, no WHERE status), so
        # partial/creating rows already "cover" their own graph pack_ids on
        # the next boot.
        assert_registry_covers_graph(sql, graph_stub)


# ---------------------------------------------------------------------------
# 5. mark_pack_ready returning False: all five reconciliation sub-cases
# ---------------------------------------------------------------------------


class TestMarkReadyFalseReconciliation:
    """The content load comes before the finalize step (#939), so each case here
    is about the row that the step finds, not about a skipped load."""

    def test_row_vanished_and_anchor_confirmed_reregisters_as_unfinished(self, sql):
        ctx = _base_ctx(sql)
        # matches -- pre-write probe sees no conflict, post-vanish reprobe
        # confirms the graph anchor is really there
        ctx["graph"].get_node.return_value = {"pack_id": "vanished-confirmed"}

        with (
            patch("opencrab.pack.ownership.mark_pack_ready", side_effect=_vanish_row),
            patch("opencrab.mcp.tools.pack._ingest_into_pack", return_value={"status": "ok"}),
        ):
            result = _create(ctx, title="P", pack_id="vanished-confirmed")

        assert "error" in result
        assert "re-registered as unfinished" in result["error"]
        row = get_pack(sql, "vanished-confirmed")
        assert row is not None
        # Writes after the row vanished were refused, so the pack can be incomplete.
        assert row["status"] == PACK_STATUS_CREATING
        assert row["owner_id"] == "alice"

    def test_row_vanished_and_anchor_not_confirmed_does_not_reregister(self, sql):
        ctx = _base_ctx(sql)
        # default get_node -> None: reprobe finds nothing under this pack_id

        with (
            patch("opencrab.pack.ownership.mark_pack_ready", side_effect=_vanish_row),
            patch("opencrab.mcp.tools.pack._ingest_into_pack", return_value={"status": "ok"}),
        ):
            result = _create(ctx, title="P", pack_id="vanished-unconfirmed")

        assert "error" in result
        assert "NOT re-registered" in result["error"]
        assert get_pack(sql, "vanished-unconfirmed") is None

    def test_owner_changed_refuses_without_touching_the_row(self, sql):
        ctx = _base_ctx(sql)

        with (
            patch("opencrab.pack.ownership.mark_pack_ready", side_effect=_steal_owner),
            patch("opencrab.mcp.tools.pack._ingest_into_pack", return_value={"status": "ok"}),
        ):
            result = _create(ctx, title="P", pack_id="owner-changed")

        assert "error" in result
        row = get_pack(sql, "owner-changed")
        assert row["owner_id"] == "mallory", "pack_create must not reassign or demote it"

    def test_concurrent_demotion_confirms_partial(self, sql):
        ctx = _base_ctx(sql)

        with (
            patch("opencrab.pack.ownership.mark_pack_ready", side_effect=_demote_underneath),
            patch("opencrab.mcp.tools.pack._ingest_into_pack", return_value={"status": "ok"}),
        ):
            result = _create(ctx, title="P", pack_id="raced-partial")

        assert "error" in result
        row = get_pack(sql, "raced-partial")
        assert row["status"] == PACK_STATUS_PARTIAL

    def test_concurrent_promotion_joins_success_path(self, sql):
        ctx = _base_ctx(sql)

        with (
            patch("opencrab.pack.ownership.mark_pack_ready", side_effect=_promote_underneath),
            patch(
                "opencrab.mcp.tools.pack._ingest_into_pack",
                return_value={"status": "ok"},
            ) as ingest_mock,
        ):
            result = _create(ctx, title="P", pack_id="raced-ready")

        ingest_mock.assert_called_once()
        assert "error" not in result
        row = get_pack(sql, "raced-ready")
        assert row["status"] == PACK_STATUS_READY


# ---------------------------------------------------------------------------
# 6 & 7. the no-deletion-after-writer invariant, across every post-writer
# failure branch this function has
# ---------------------------------------------------------------------------


class TestNoDeletionAfterWriterInvariant:
    def test_every_post_writer_failure_branch_leaves_the_row_in_place(self, sql):
        """#170 design v4 §3.0: once builder.add_node has been called, no
        branch in pack_create may delete the registry row. This walks every
        failure branch that runs after that call and confirms none of them
        does -- each leaves the row present (status 'partial' or 'ready'
        depending on the branch, owner possibly reassigned by an outside
        actor), never gone. (The one case where the row IS legitimately
        gone -- an outside DELETE racing in -- is exercised separately in
        TestMarkReadyFalseReconciliation's "vanished" tests, which assert
        pack_create's OWN control flow does not cause it.)
        """
        # ANCHOR_OPTIONAL_ONLY
        ctx = _base_ctx(sql)
        ctx["builder"].add_node.return_value = {"stores": {"graph": "error: x", "docs": "ok"}}
        ctx["docs"].get_node_doc.return_value = {"properties": {"pack_id": "inv-optional"}}
        _create(ctx, title="P", pack_id="inv-optional")
        assert get_pack(sql, "inv-optional") is not None

        # ANCHOR_ABSENT
        ctx = _base_ctx(sql)
        ctx["builder"].add_node.return_value = {"stores": {"graph": "error: x"}}
        _create(ctx, title="P", pack_id="inv-absent")
        assert get_pack(sql, "inv-absent") is not None

        # ANCHOR_UNVERIFIABLE
        ctx = _base_ctx(sql)
        ctx["builder"].add_node.return_value = {"stores": {"graph": "error: x"}}
        calls = {"n": 0}

        def _flaky(*_a, **_kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            raise RuntimeError("boom")

        ctx["graph"].get_node.side_effect = _flaky
        _create(ctx, title="P", pack_id="inv-unverifiable")
        assert get_pack(sql, "inv-unverifiable") is not None

        # add_node raises outright (not just a per-store "error: ..." report)
        ctx = _base_ctx(sql)
        ctx["builder"].add_node.side_effect = RuntimeError("graph down mid-write")
        _create(ctx, title="P", pack_id="inv-raised")
        assert get_pack(sql, "inv-raised") is not None

        # mark_pack_ready False + owner changed underneath
        ctx = _base_ctx(sql)
        with patch("opencrab.pack.ownership.mark_pack_ready", side_effect=_steal_owner):
            _create(ctx, title="P", pack_id="inv-owner-changed")
        assert get_pack(sql, "inv-owner-changed") is not None

        # mark_pack_ready False + demoted underneath
        ctx = _base_ctx(sql)
        with patch("opencrab.pack.ownership.mark_pack_ready", side_effect=_demote_underneath):
            _create(ctx, title="P", pack_id="inv-demoted")
        assert get_pack(sql, "inv-demoted") is not None


class TestFailureResponseNamesTheRetainedPack:
    """A failure that keeps the registry row has to say WHICH row (#170 PR
    review, P2).

    The caller cannot work it out. ``create_pack``'s slug negotiation
    silently appends a random suffix when the requested id is taken (#143
    invariant 7 -- an "already exists" error would confirm someone else holds
    that exact slug), so the id that got reserved, demoted, and left behind
    may be nothing the caller ever named. Without it in the response there is
    no way to reach that row again: not to promote it with
    ``packs repair-registry --promote``, not to ingest into it after the
    stores recover, not even to recognise it in a later listing.

    ``registry_status`` comes back as read, not as intended -- the demotion
    these branches attempt can itself match no row."""

    def test_suffixed_slug_is_returned_when_the_anchor_write_fails(self, sql):
        """The case the id actually matters in: the requested slug was taken,
        so what got retained is a suffixed id the caller never supplied."""
        squatter = begin_pack_creation(sql, "someone-else", "coffee")
        assert squatter == "coffee"  # the plain slug is now occupied

        ctx = _base_ctx(sql)
        ctx["builder"].add_node.side_effect = RuntimeError("graph down")
        result = _create(ctx, title="Coffee", pack_id="coffee")

        assigned = result["pack_id"]
        assert assigned != "coffee", "the taken slug cannot have been reused"
        assert assigned.startswith("coffee-")
        assert result["registry_status"] == PACK_STATUS_PARTIAL

        # The id is usable: it resolves to the retained row, and that row is
        # ours rather than the squatter's.
        row = get_pack(sql, assigned)
        assert row is not None
        assert row["owner_id"] == "alice"
        assert row["status"] == PACK_STATUS_PARTIAL
        # ...and the squatter's pack was left exactly as it was.
        assert get_pack(sql, "coffee")["owner_id"] == "someone-else"

    def test_status_is_read_back_not_assumed(self, sql):
        """When the demotion itself fails to apply, the response must report
        what the row IS, not what the branch tried to make it."""
        ctx = _base_ctx(sql)
        ctx["builder"].add_node.side_effect = RuntimeError("graph down")

        import opencrab.pack.ownership as ownership_mod

        with patch.object(
            ownership_mod, "mark_pack_partial", side_effect=RuntimeError("update lost")
        ):
            result = _create(ctx, title="Stuck", pack_id="stuck-pack")

        assert result["pack_id"] == "stuck-pack"
        # The demotion never landed, so the row is still 'creating' -- and
        # that, not 'partial', is what the caller is told.
        assert result["registry_status"] == "creating"
        assert get_pack(sql, "stuck-pack")["status"] == "creating"

    def test_a_foreign_row_yields_its_id_but_not_its_status(self, sql):
        """#143 invariant 7: the id is the caller's own, but another owner's
        lifecycle state is not theirs to see."""
        ctx = _base_ctx(sql)

        import opencrab.pack.ownership as ownership_mod

        with patch.object(
            ownership_mod,
            "mark_pack_ready",
            side_effect=lambda s, p, o: _steal_owner(s, p, o),
        ):
            result = _create(ctx, title="Taken", pack_id="taken-pack")

        assert result["pack_id"] == "taken-pack"
        assert result["registry_status"] is None
        assert get_pack(sql, "taken-pack")["owner_id"] == "mallory"

    def test_a_row_that_became_foreign_during_the_read_back_stays_silent(self, sql):
        """The leak the first version of this response shape had.

        The window is narrow and specific: ``pack_create`` finds its own row
        GONE, and by the time the response reads the registry back to report a
        status, another subject has claimed the slug. The status read there
        belongs to a stranger -- and a ``creating`` one is invisible to every
        read path, so reporting it would confirm exactly what slug negotiation
        exists to hide, that the slug is taken (#143 invariant 7).

        The squat is timed inside the anchor re-probe, which the row-missing
        branch runs between its own ``get_pack`` and the response. That is the
        real window, not a stand-in for it: ``get_pack`` is unscoped by design,
        so the ownership check has to live where the value enters the response.
        """

        def _vanish(sql_, pack_id, owner_id):
            """``mark_pack_ready`` stand-in: the caller's row disappears."""
            delete_pack_row(sql_, pack_id, owner_id)
            return False

        def _squat_then_report_absent(graph, docs, vector, pack_id):
            """``probe_anchor`` stand-in: another subject takes the slug during
            the probe, and the anchor is reported absent so the branch does not
            attempt a re-registration (that path is covered elsewhere)."""
            begin_pack_creation(sql, "mallory", pack_id)
            return {"graph": "absent", "docs": "absent", "vector": "absent"}

        ctx = _base_ctx(sql)

        import opencrab.pack.lifecycle as lifecycle_mod
        import opencrab.pack.ownership as ownership_mod

        with (
            patch.object(ownership_mod, "mark_pack_ready", side_effect=_vanish),
            patch.object(lifecycle_mod, "probe_anchor", side_effect=_squat_then_report_absent),
        ):
            result = _create(ctx, title="Vanish", pack_id="vanish-pack")

        assert result["pack_id"] == "vanish-pack"
        assert result["registry_status"] is None, "a foreign row's status must not be reported"
        # The row really is there and really is mallory's -- so the None above
        # is a withheld value, not an absent row.
        squatted = get_pack(sql, "vanish-pack")
        assert squatted is not None
        assert squatted["owner_id"] == "mallory"
        assert squatted["status"] == "creating"

    def test_a_failed_reregistration_never_says_the_slug_is_taken(self, sql, caplog):
        """The re-registration message may not report occupancy.

        Two things can stop the PK-safe re-insert: another row already holds
        the slug, or the insert raised. Naming the first in the response would
        report that the slug is taken -- the one fact slug negotiation is
        built to keep out of responses (#143 invariant 7) -- and saying it for
        the second would assert a cause nobody checked. The response therefore
        says only that it did not land; the two are separated in the log,
        which the caller never sees."""
        import logging

        def _vanish(sql_, pack_id, owner_id):
            delete_pack_row(sql_, pack_id, owner_id)
            return False

        def _squat_then_confirm_anchor(graph, docs, vector, pack_id):
            """The slug is taken during the window AND the anchor is
            confirmed, so the branch attempts the re-insert and loses."""
            begin_pack_creation(sql, "mallory", pack_id)
            return {"graph": "present", "docs": "absent", "vector": "absent"}

        ctx = _base_ctx(sql)

        import opencrab.pack.lifecycle as lifecycle_mod
        import opencrab.pack.ownership as ownership_mod

        with (
            caplog.at_level(logging.WARNING),
            patch.object(ownership_mod, "mark_pack_ready", side_effect=_vanish),
            patch.object(lifecycle_mod, "probe_anchor", side_effect=_squat_then_confirm_anchor),
        ):
            result = _create(ctx, title="Contested", pack_id="contested-pack")

        error = result["error"]
        assert "not confirmed to land" in error
        for leak in (
            "held by another", "already", "taken", "occupied", "mallory",
            "another row", "exists", "in use", "duplicate", "conflict", "unique",
        ):
            assert leak not in error, f"response discloses occupancy via {leak!r}"
        assert result["registry_status"] is None  # mallory's row, withheld
        # The operator still gets the real cause, server-side.
        assert any("already " in r.message or "already" in str(r.args) for r in caplog.records)

    def test_a_raising_finalize_still_answers_and_leaves_the_row_continuable(self, sql):
        """A registry blip while finalizing must not abandon the response.

        The content is already committed when ``mark_pack_ready`` runs, so a
        locked or briefly unreachable registry raises with the pack half
        made. Letting that propagate would hand the caller an exception
        instead of the assigned id -- which after slug suffixing they cannot
        reconstruct -- and leave the row in ``creating`` with nothing said
        about it.

        The row is deliberately NOT demoted here. It is still ``creating``
        and still ours, so the same request continues it (#939). A
        ``partial`` row waits for a human."""
        ctx = _base_ctx(sql)

        import opencrab.pack.ownership as ownership_mod

        with patch.object(
            ownership_mod, "mark_pack_ready", side_effect=RuntimeError("database is locked")
        ):
            result = _create(ctx, title="Blip", pack_id="blip-pack")

        # Answered, not raised -- and the id is in the answer.
        assert result["pack_id"] == "blip-pack"
        assert result["registry_status"] == "creating"
        assert "same request again" in result["error"]

        # Left continuable rather than demoted.
        assert get_pack(sql, "blip-pack")["status"] == "creating"

    def test_a_finalize_that_raised_after_landing_is_reconciled_as_success(self, sql):
        """The other half of the same unknown: the UPDATE went through and
        the raise came after. The re-read finds 'ready', so the call carries
        on as if the transition had reported success -- which it did."""
        ctx = _base_ctx(sql)

        def _land_then_raise(sql_, pack_id, owner_id):
            from sqlalchemy import text

            with sql_._engine.begin() as conn:
                conn.execute(
                    text("UPDATE packs SET status = 'ready' WHERE pack_id = :p"),
                    {"p": pack_id},
                )
            raise RuntimeError("connection dropped after commit")

        import opencrab.pack.ownership as ownership_mod

        with patch.object(ownership_mod, "mark_pack_ready", side_effect=_land_then_raise):
            result = _create(ctx, title="Landed", pack_id="landed-pack")

        assert "error" not in result, result
        assert result["pack_id"] == "landed-pack"
        assert get_pack(sql, "landed-pack")["status"] == PACK_STATUS_READY


# ---------------------------------------------------------------------------
# explicit pack_id 형식/길이 검증 (#180)
# ---------------------------------------------------------------------------
class TestExplicitPackIdFormatValidation:
    """직접 준 id와 제목에서 만든 id를 등록 전에 검사한다."""

    def test_long_title_gives_a_cut_id(self, sql):
        """제목에서 만든 id도 앵커 노드의 한도 안에 든다. 넘으면 그 팩을 옮길 수 없다."""
        from opencrab.pack.ownership import PACK_ID_BUDGET

        title = "봄" * (PACK_ID_BUDGET + 1)
        result = _create(_base_ctx(sql), title=title)
        assert result.get("pack_id") == "봄" * PACK_ID_BUDGET, result
        assert get_pack(sql, result["pack_id"])["title"] == title

    def test_malformed_explicit_pack_id_is_rejected(self, sql):
        ctx = _base_ctx(sql)
        result = _create(ctx, title="Coffee", pack_id="coffee/shop")

        assert "error" in result, result
        assert "invalid pack_id" in result["error"]
        assert get_pack(sql, "coffee/shop") is None
        assert get_pack(sql, "coffee") is None

    def test_over_budget_explicit_pack_id_is_rejected(self, sql):
        from opencrab.pack.ownership import PACK_ID_BUDGET

        too_long = "a" * (PACK_ID_BUDGET + 1)
        ctx = _base_ctx(sql)
        result = _create(ctx, title="Coffee", pack_id=too_long)

        assert "error" in result, result
        assert f"{PACK_ID_BUDGET}-character" in result["error"]
        assert get_pack(sql, too_long) is None

    def test_rejection_happens_before_any_registry_lookup(self, sql):
        """요구 2(존재 비노출): 형식 판정은 순수 문자열 연산이라 어떤
        레지스트리 조회보다도 먼저 실패한다 -- ``begin_pack_creation``/
        ``get_pack`` 이 단 한 번도 호출되지 않았음을 spy 로 확인한다."""
        import opencrab.pack.ownership as ownership_mod

        ctx = _base_ctx(sql)
        with (
            patch.object(
                ownership_mod, "begin_pack_creation", wraps=ownership_mod.begin_pack_creation
            ) as spy_begin,
            patch.object(ownership_mod, "get_pack", wraps=ownership_mod.get_pack) as spy_get,
        ):
            result = _create(ctx, title="Coffee", pack_id="coffee/shop")

        assert "error" in result, result
        spy_begin.assert_not_called()
        spy_get.assert_not_called()

    def test_rejection_shape_is_identical_regardless_of_prior_occupancy(self, sql):
        """이미 타인이 같은 malformed 이름을 등록해 뒀다고 가정할 수 없는
        경우(형식 위반 자체가 등록 불가라 실제로 선점될 수 없음)에도, 존재
        여부와 무관하게 같은 모양의 에러가 와야 한다 -- 형식 판정이 존재
        조회보다 먼저 실행된다는 요구 2를 다른 각도에서 고정한다."""
        ctx = _base_ctx(sql)
        result_a = _create(ctx, title="Coffee", pack_id="coffee/shop")
        result_b = _create(_base_ctx(sql), title="Coffee", pack_id="coffee/shop")

        assert result_a.keys() == result_b.keys() == {"error"}
        assert result_a["error"] == result_b["error"]

    def test_valid_explicit_pack_id_is_unaffected(self, sql):
        ctx = _base_ctx(sql)
        result = _create(ctx, title="Coffee", pack_id="coffee-shop")

        assert "error" not in result, result
        assert result["pack_id"] == "coffee-shop"

    def test_explicit_empty_string_pack_id_is_rejected_before_slug_derivation(self, sql):
        """``pack_id=""`` 는 "생략" 이 아니라 "명시적으로 무효한 값" 이다
        (형제 진입점 ``fork_pack`` 의 ``new_pack_id=""`` 과 같은 관례).
        제목에서 id를 만들거나 등록부를 조회하지 않는다."""
        import opencrab.pack.ownership as ownership_mod

        ctx = _base_ctx(sql)
        with (
            patch.object(
                ownership_mod, "begin_pack_creation", wraps=ownership_mod.begin_pack_creation
            ) as spy_begin,
            patch.object(ownership_mod, "get_pack", wraps=ownership_mod.get_pack) as spy_get,
        ):
            result = _create(ctx, title="커피숍", pack_id="")

        assert "error" in result, result
        assert "empty string" in result["error"]
        spy_begin.assert_not_called()
        spy_get.assert_not_called()

    def test_omitted_pack_id_still_auto_slugs_hangul_title(self, sql):
        """``pack_id`` 생략(``None``)은 여전히 자동 슬러그 경로다 -- 위
        빈 문자열 거부가 이 경로까지 잠식하지 않았음을 확인한다(한글 제목의
        자동 슬러그 허용은 이 이슈의 범위 밖 기존 동작이며, 이 테스트는 그
        기존 동작이 그대로 보존됨을 고정한다)."""
        ctx = _base_ctx(sql)
        result = _create(ctx, title="커피숍")

        assert "error" not in result, result
        assert "커피숍" in result["pack_id"]
