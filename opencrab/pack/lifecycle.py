"""Registry lifecycle: anchor probing and stale-row repair (#170, execution 5b of #143).

The ``packs`` registry (``opencrab/pack/ownership.py``) and the stores that
hold a pack's content are not one transaction. A failure between them used to
leave two equally wrong outcomes: delete the registry row and risk erasing the
row of a pack whose content DID land (which makes
``read_scope.assert_registry_covers_graph`` refuse the next process start), or
keep it and let an incomplete pack look exactly like a complete one.

``packs.status`` closes that by making the in-between state representable.
This module owns the two things built on top of it:

- :func:`probe_anchor` / :func:`anchor_verdict` -- "did this pack's anchor
  actually land?", asked of the stores directly. ``pack_create`` uses it to
  re-read after an ambiguous commit (``store_write_succeeded`` is fail-closed,
  so a commit followed by a dropped connection reads as "not landed" even when
  it landed); the repair pass below uses it to decide a stale row's fate.
- :func:`repair_incomplete_packs` -- the offline pass over rows that never
  reached ``ready``.

ONE RULE GOVERNS THIS MODULE, and it is why none of the above has to prove a
completeness lemma: **nothing here deletes a registry row.** A creating call
(``pack_create``, ``pack_ingest(create_if_missing=True)``, ``pack_fork``)
deletes only the row that it reserved itself, and only when it fails BEFORE the
content writer is ever called, where "no content exists" follows from control
flow rather than from a probe. Once the writer has run, no failure deletes the
row: it stays ``creating`` or is demoted to ``partial``. The operator function
``opencrab.pack.load.delete_pack`` removes a whole pack and is separate.

"Finalised" is narrower than "everything went well", and the two ``status``
fields in play make that easy to misread. A pack becomes ``ready`` when its
graph anchor is confirmed and its first content load ended (#939). Failures of
single items -- an optional store (docs/vector) that rejects the anchor, or
nodes and edges that fail in that load -- do not keep it from ``ready``. The
*response*'s own ``status`` field reports them as ``"partial"``. That response
field and this module's registry status are different things that happen to
share a word. A process that ends during the load leaves the row ``creating``.

That rule is not fastidiousness. It was reached by trying the alternative:
an earlier draft deleted on probe evidence and justified it with "the write
gate lets nothing but the anchor into a pack that is not ready", which was
false at the time -- ``opencrab/pack/load.py``'s chunk loader wrote to the doc
and vector stores outside ``write_gate.authorize``. #205 has since closed that
particular hole (the loader now authorizes on entry), but the rule stays,
because the reason that outlives it is the one probing cannot fix: any
emptiness check is a statement about ONE INSTANT, and a slow remote commit
landing a moment later invalidates it. Restoring a probe-based delete would
mean re-proving completeness against every writer that exists at that moment,
and then still being wrong about the next millisecond. Demotion needs no such
proof.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

from opencrab.common.pack_anchor import CREATOR, FORK_CREATOR

# Per-store probe outcomes. `unknown` is deliberately NOT `absent`: a store we
# could not ask must never read as a store that answered "no" (fail-closed).
PROBE_PRESENT = "present"
PROBE_ABSENT = "absent"
PROBE_UNKNOWN = "unknown"

# Composite verdicts over the three per-store outcomes.
ANCHOR_GRAPH = "graph"
ANCHOR_OPTIONAL_ONLY = "optional-only"
ANCHOR_ABSENT = "absent"
ANCHOR_UNVERIFIABLE = "unverifiable"

_ANCHOR_SPACE = "resource"
_ANCHOR_NODE_TYPE = "Dataset"

# The one verdict the sweep reports without touching the registry. It is a
# constant because two paths have to agree on it: the row that produced it, and
# the dry-run caller that decides whether to tally a skip. Written twice as a
# literal, those two drift apart silently -- the tally would stop counting a
# verdict that still gets reported.
_UNVERIFIABLE = "skipped (unverifiable)"


def _probe_one(store: Any, method_name: str, args: tuple[Any, ...],
               path: tuple[str, ...], pack_id: str) -> str:
    """One store's answer about the anchor, as PRESENT/ABSENT/UNKNOWN.

    Mirrors ``write_gate._check_probes``' handling of malformed and missing
    stores, but answers a different question: that one asks "is this slot
    someone else's", this one asks "is this pack's own anchor here".

    Only two answers are ever positive knowledge, and both require having
    actually READ a non-empty string attribution:

    - it equals ``pack_id`` -> ``present``, this is our anchor
    - it is some other pack's -> ``absent``, our anchor is not in this slot

    Everything else is ``unknown``, including the case that looks most like
    an answer: a row that exists but carries no ``pack_id`` (a missing key,
    ``None``, ``""``). That is an UNATTRIBUTED row sitting at our anchor's
    identity, and whether it is ours is exactly what cannot be told. This is
    where the contrast with ``_check_probes`` matters -- that function reads
    the same falsy attribution as "unattributed legacy data, no conflict,
    let the write through", which is the fail-closed answer to ITS question
    and the fail-OPEN answer to this one. Reading it as ``absent`` here
    would demote a pack whose anchor may well have landed, and since
    promotion requires ``present``, nothing would ever bring it back.

    A truthy value that is not a string (``123``, a dict, a list) is a shape
    error, not evidence of another pack, so it lands in ``unknown`` too.

    ``result is None`` -- the store answering "no such row" rather than
    handing back a row -- is the one ``absent`` that needs no attribution
    read. Every graph backend returns exactly that on a miss, which is what
    keeps a genuinely empty ``creating`` pack resolvable by the repair pass.
    """
    if store is None or not getattr(store, "available", False):
        return PROBE_UNKNOWN
    method = getattr(store, method_name, None)
    if method is None:
        return PROBE_UNKNOWN
    try:
        result = method(*args)
    except Exception:  # noqa: BLE001 -- any failure is "cannot tell"
        return PROBE_UNKNOWN
    if result is None:
        return PROBE_ABSENT
    if not isinstance(result, Mapping):
        return PROBE_UNKNOWN
    value: Any = result
    for key in path:
        if not isinstance(value, Mapping):
            return PROBE_UNKNOWN
        value = value.get(key)
    if not isinstance(value, str) or not value:
        return PROBE_UNKNOWN
    return PROBE_PRESENT if value == pack_id else PROBE_ABSENT


def probe_anchor(graph: Any, docs: Any, vector: Any, pack_id: str) -> dict[str, str]:
    """Ask every store whether ``pack_id``'s anchor node is there.

    Returns ``{"graph": ..., "docs": ..., "vector": ...}`` with one of
    PROBE_PRESENT / PROBE_ABSENT / PROBE_UNKNOWN each. The per-store detail is
    returned rather than only the composite verdict because the repair pass
    reports it as its evidence -- an operator deciding what to do with a
    ``partial`` row needs to see which store holds what, not just a summary.

    The probe methods and their result shapes are the same three
    ``write_gate``'s identity guard uses, so a backend that satisfies one
    satisfies the other.
    """
    from opencrab.pack.ownership import anchor_node_id

    node_id = anchor_node_id(pack_id)
    return {
        "graph": _probe_one(
            graph, "get_node", (_ANCHOR_NODE_TYPE, node_id), ("pack_id",), pack_id
        ),
        "docs": _probe_one(
            docs, "get_node_doc", (_ANCHOR_SPACE, node_id),
            ("properties", "pack_id"), pack_id,
        ),
        "vector": _probe_one(
            vector, "get_by_id", (node_id,), ("metadata", "pack_id"), pack_id
        ),
    }


def anchor_verdict(probes: Mapping[str, str]) -> str:
    """Collapse :func:`probe_anchor`'s per-store answers into one verdict.

    - ``graph`` -- the graph store holds the anchor. The graph is the system
      of record ("anchor missing = no pack"), so this is the only verdict that
      means the pack really exists.
    - ``unverifiable`` -- the graph could not be asked. Fail-closed: not
      knowing must never read as either "landed" or "did not land".
    - ``optional-only`` -- the graph positively does not hold it but a doc or
      vector row does. ``OntologyBuilder.add_node`` writes the optional
      stores after a graph failure only when the graph holds that exact
      write (#495, see its docstring). This verdict stays reachable through
      rows written before #495, a graph row removed later, or a race
      between the builder's digest read and this probe.
    - ``absent`` -- every store that answered said no, and none of the
      remaining ones could hold it either.

    Callers must not read ``absent`` as licence to delete the registry row;
    see this module's docstring.
    """
    graph = probes.get("graph")
    if graph == PROBE_PRESENT:
        return ANCHOR_GRAPH
    if graph != PROBE_ABSENT:
        return ANCHOR_UNVERIFIABLE
    optional = (probes.get("docs"), probes.get("vector"))
    if PROBE_PRESENT in optional:
        return ANCHOR_OPTIONAL_ONLY
    if PROBE_UNKNOWN in optional:
        return ANCHOR_UNVERIFIABLE
    return ANCHOR_ABSENT


def _parse_updated_at(value: Any) -> datetime | None:
    """Parse a registry row's ``updated_at`` into an aware UTC ``datetime``,
    or ``None`` if it cannot be judged.

    ``None`` covers three cases the caller must treat identically -- absent,
    unparseable, and (checked by the caller, not here) in the future --
    because a repair pass must never let a bad timestamp read as "old
    enough to act on". ``list_incomplete_packs`` -> ``_row_to_dict`` always
    hands this a ``str`` (SQLite's ``TEXT`` timestamps and PostgreSQL's
    ``TIMESTAMPTZ`` are both stringified there), but a bare ``datetime`` is
    accepted too so this stays usable if a caller ever passes a raw row.

    A naive result (SQLite's ``datetime('now')`` has no offset) is assumed
    UTC -- ``now_expr`` never writes anything else. An aware result (PG's
    ``TIMESTAMPTZ``, rendered with a ``+00:00`` offset) is left as-is.
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _creating_row_verdict(
    graph: Any, docs: Any, vector: Any, *,
    pack_id: str, row: Mapping[str, Any], found: dict[str, Any],
) -> str:
    """Decide what a `creating` row deserves, and record what the decision saw.

    Both callers reach a verdict the same way because they call the same
    function: the dry run passes the row it scanned, the locked path passes the
    row it re-read. That the two agree is what #224 promises operators -- a plan
    that predicts its own apply -- and it now holds by construction rather than
    by two branches being edited in step.

    Writes nothing. `found` collects the observation (probes, action, and the
    reason when nothing could be concluded) in the order a report needs it; the
    caller owns the registry write and the tally.
    """
    probes = probe_anchor(graph, docs, vector, pack_id)
    found["probes"] = probes
    graph_probe = probes.get("graph")
    if row.get("forked_from"):
        # #201 §4-F fix 1. This row was reserved by `pack_fork`. It
        # demotes on age ALONE, independent of the probe outcome.
        action = "demote"
    elif graph_probe in (PROBE_PRESENT, PROBE_ABSENT):
        # #939: this row was reserved by `pack_create`, or by `pack_ingest`
        # with `create_if_missing`. Like a fork, both write the anchor FIRST
        # and the content after it. So a present anchor is evidence of the
        # first write, never of a complete pack, and this pass never
        # promotes. Only the call that loads the content promotes its row.
        # The probe stays in the report for the operator.
        action = "demote"
    else:
        action = _UNVERIFIABLE
        reason = (
            "graph store probe was inconclusive (store unavailable, "
            "probe method missing, the call raised, or a row was "
            "returned whose pack_id could not be read) -- fail-closed, "
            "no action taken"
        )

    found["action"] = action
    if action == _UNVERIFIABLE:
        found["reason"] = reason
    return action


def _repair_creating_row_under_lock(
    sql: Any, graph: Any, docs: Any, vector: Any, *,
    pack_id: str,
    snapshot: Mapping[str, Any] | None,
    now: datetime,
    older_than_seconds: int,
    mark_pack_partial: Callable[..., bool],
    status_creating: str,
    status_partial: str,
) -> dict[str, Any]:
    """Judge one `creating` row on what the lock re-read, and nothing else.

    #227 found the same defect eight times in this span, always the same shape:
    a value read before the lock reaching a decision or a report made under it.
    Naming those values `scanned_*` made each new instance visible, but a
    convention is something the next editor has to keep. Here they are simply
    not in scope -- the caller re-reads, hands the snapshot and the clock in,
    and there is no other row and no other clock to reach for.

    Takes the writers and the status constants as arguments rather than
    importing them, because the caller binds them once per pass; re-importing
    per row would change behaviour when a test swaps a module attribute
    mid-sweep.

    Returns what it learned. It does not touch the caller's entry, counts, or
    results -- reporting and tallying belong to the caller, and keeping them out
    of here is what makes the pre-lock names unreachable rather than merely
    unused.
    """
    # Stamp before anything can return. Several gates below make claims about
    # time, so a row whose only timestamp is the pre-query stamp cannot be
    # reconciled against its own `updated_at` after a long wait. First
    # statement, so there is no gate that can return before the row has it.
    found: dict[str, Any] = {"checked_at": now.isoformat()}

    # Adopt first, gate second. A slug freed and re-reserved during the lock
    # wait comes back under a different owner, so the report has to describe
    # the row that is actually there before anything decides to return.
    # `snapshot is None` adopts nothing on purpose: there is no row to describe.
    if snapshot is not None:
        found["owner_id"] = snapshot["owner_id"]
        found["status"] = snapshot["status"]

    if snapshot is None or snapshot["status"] != status_creating:
        found["action"] = "skipped (row moved before the lock)"
        found["reason"] = (
            "no longer present"
            if snapshot is None
            else f"status is now {snapshot['status']!r}"
        )
        found["gone"] = snapshot is None
        found["bucket"] = "skipped"
        return found

    # Still `creating` is not the same as still the same row. Re-run the age
    # gate on what was actually read: acting on a re-reserved slug with the
    # previous row's timestamp would demote a pack seconds old.
    dt = _parse_updated_at(snapshot.get("updated_at"))
    if dt is None or dt > now:
        found["action"] = "skipped (unknown age)"
        found["reason"] = (
            "updated_at is missing, unparseable, or in the "
            "future when re-read under the lock"
        )
        found["bucket"] = "skipped"
        return found
    age = (now - dt).total_seconds()
    if age < older_than_seconds:
        found["action"] = "skipped (too recent)"
        found["reason"] = (
            f"age {age:.0f}s < threshold "
            f"{older_than_seconds}s when re-read under the lock"
        )
        found["bucket"] = "skipped"
        return found

    owner_id = snapshot["owner_id"]
    action = _creating_row_verdict(
        graph, docs, vector,
        pack_id=pack_id, row=snapshot, found=found,
    )
    if action == "demote":
        applied = mark_pack_partial(sql, pack_id, owner_id)
        found["applied"] = applied
        if applied:
            found["final_status"] = status_partial
            found["bucket"] = "demoted"
    else:
        found["bucket"] = "skipped"
    return found


def _merge_window_findings(
    entry: dict[str, Any], counts: dict[str, int], found: Mapping[str, Any], *,
    scanned_status: str,
) -> None:
    """Fold what the window found into the row's report and the pass's tally.

    Reporting is where four of #227's eight defects lived, and leaving it in the
    loop body would have left them in a scope where every pre-lock value is
    still in reach -- the window would be closed and the report still open. Here
    the only pre-lock value is the scan-time status, and it arrives as a named
    argument rather than being read off `entry`, so the same fact is not read
    through two paths that can disagree.

    Key order is the point of this function, not a side effect: the report is
    read by operators top to bottom, and the sequence below is the one the
    pre-refactor code produced.

    Writes into `entry` and `counts` in place; returns nothing.
    """
    entry["checked_at"] = found["checked_at"]
    if "status" in found:
        # The status tally was taken from the pre-lock scan. If the row moved,
        # move the count with it, or the summary says `creating: 1` about a row
        # this same report describes as `partial`.
        if found["status"] != scanned_status:
            if scanned_status in counts:
                counts[scanned_status] -= 1
            if found["status"] in counts:
                counts[found["status"]] += 1
        entry["owner_id"] = found["owner_id"]
        entry["status"] = found["status"]
    if "probes" in found:
        entry["probes"] = found["probes"]
    entry["action"] = found["action"]
    if "reason" in found:
        entry["reason"] = found["reason"]
    if found.get("gone"):
        # Nothing current to describe, so say that outright rather than leaving
        # scan-time fields to read as present facts. Reviewers split on whether
        # those fields were stale or simply describing the row that was
        # examined; marking them settles it without inventing a row.
        entry["row_gone"] = True
        entry["scanned_status"] = entry.pop("status")
        entry["scanned_owner_id"] = entry.pop("owner_id")
        # And take it back out of the status tally: that bucket counts rows the
        # registry holds, and this one is gone. `rows_examined` still counts it,
        # because it was examined.
        if entry["scanned_status"] in counts:
            counts[entry["scanned_status"]] -= 1
    if "applied" in found:
        entry["applied"] = found["applied"]
    if "final_status" in found:
        entry["status"] = found["final_status"]
    if "bucket" in found:
        counts[found["bucket"]] += 1


def repair_incomplete_packs(
    sql: Any,
    graph: Any,
    docs: Any,
    vector: Any,
    *,
    older_than_seconds: int = 3600,
    apply: bool = False,
    promote: str | None = None,
    data_dir: str | None = None,
) -> dict[str, Any]:
    """Offline repair pass over ``packs`` rows that never reached ``ready``
    (#170) -- the engine behind ``opencrab packs
    repair-registry``.

    **This function never deletes a registry row, in any branch, under any
    argument combination.** It does not import ``delete_pack_row``. A
    creating call deletes its own reserved row only BEFORE the content
    writer is ever called (see this
    module's docstring) -- a control-flow guarantee this
    function has no access to, since every row it looks at is, by
    definition, one where SOME attempt already ran. The only outcomes here
    are demotion (``partial``), an operator-named promotion (``ready``), and
    reporting.

    **This pass never makes a ``creating`` row ``ready`` (#939).** Each
    creation writes its graph anchor first and its content after it, so the
    anchor does not prove that the content is complete. Only the creating call
    promotes its own row. A ``creating`` row of ``pack_create`` or
    ``pack_ingest(create_if_missing=True)`` in SQLite continues when its owner
    sends the same request again (``ownership.find_interrupted_creation``). This pass
    ends that possibility: a ``partial`` row does not continue.

    **The per-row lock window is a function, not a block (#231).** What
    happens under the lock lives in ``_repair_creating_row_under_lock``,
    which takes the re-read snapshot and the clock as arguments and has no
    name in scope for the row this pass scanned, the time it started, the
    report, or the tally. #227 found the same defect here eight times --
    always a value read before the lock reaching a decision or a report made
    under it -- and naming those values ``scanned_*`` made each new instance
    visible without making it impossible. Now the window cannot reach them:
    they are not in its scope. The verdict itself is
    ``_creating_row_verdict``, shared by this function's dry run and its
    locked path so that a plan predicts its own apply (#224) by
    construction; the reporting merge is ``_merge_window_findings``, which
    reads no globals at all. What that does NOT buy is written down in the
    gates that guard it: the allow-list limits which NAMES the window can
    resolve, not where a local got its value, and not what an object handed
    in can be asked for. Those belong to
    ``test_every_row_the_lock_touched_is_judged_and_written_by_what_it_re_read``,
    which runs a pass and reads the result.

    **Age is judged in Python, not SQL.** ``updated_at`` is SQLite ``TEXT``
    (``datetime('now')``, UTC, naive) on one backend and PostgreSQL
    ``TIMESTAMPTZ`` on the other; a SQL-side age comparison would have to
    branch on dialect the way ``now_expr`` already does for writes, and the
    candidate-row count is structurally tiny (a healthy deployment holds a
    handful of ``creating``/``partial`` rows at most -- see
    ``list_incomplete_packs``), so fetching everything and filtering here
    costs nothing and avoids a second dialect branch. Rows whose
    ``updated_at`` is ``None``, fails to parse, or names a time in the
    future are left untouched and reported as ``skipped (unknown age)`` --
    guessing an age for those would risk acting on a row that is not
    actually stale.

    **Clock skew's blast radius is bounded by the no-delete rule.** A clock
    that runs fast or slow shifts the age threshold, so a row could be acted
    on a little earlier or later than ``older_than_seconds`` strictly
    implies. That is tolerable here specifically because every action this
    function can take is non-destructive: the worst outcome of an early
    judgment is a ``creating`` row demoted to ``partial`` a bit sooner than
    it "should" have been, which an operator can still promote with
    ``--promote``. There is no action a bad clock can trigger that loses data.

    **``partial`` rows get no automatic remediation.** Reaching ``partial``
    already means something (the anchor-landed check, a prior repair pass,
    or the original ``pack_create`` call) decided this attempt did not
    complete -- automatically flipping it back to ``ready`` from a repair
    pass would be exactly the "second-guess the row that gave up on itself"
    move that ``pack_create``'s own reconciliation branch does not make
    either. A ``partial`` row is reported with its anchor-probe evidence
    (which store, if any, holds something under this pack_id) so an
    operator can decide; explicit promotion is available only through
    ``--promote``, which still requires a positive graph-anchor probe before
    acting. Removing a ``partial`` row entirely is out of scope -- that is
    ``pack_delete`` (a separate, not-yet-built tool; see this module's and
    ``delete_pack_row``'s docstrings).

    **A ``creating`` row with ``forked_from`` set is demoted on age ALONE
    (#201 §4-F)**, also when the graph store cannot be asked. Other
    ``creating`` rows are left alone in that case. The row appears in ``rows``
    either way.

    **Recovery for a failed fork is NOT promotion.** A ``partial`` row with
    ``forked_from`` set is refused by ``--promote`` -- and by
    ``promote_partial_pack`` directly -- with the explicit reason
    ``opencrab.pack.ownership.FORKED_PARTIAL_PROMOTE_REFUSAL`` names,
    because there is no anchor-probe (or any other) evidence available here
    that would make flipping it to ``ready`` sound: an incomplete fork copy
    and a complete one are indistinguishable by the anchor alone, and
    re-running the fork's own post-copy verification would need the source
    pack and the id-remap salt, neither of which outlives the ``pack_fork``
    call that generated them. The actual recovery procedure is ops
    ``delete_pack`` (frees the copied content) followed by the caller
    re-forking. Two limits on that procedure, precisely:

    - ``delete_pack`` (``opencrab/pack/load.py``) takes a required ``sql``
      handle to check that the caller owns the pack (#434) and to compare
      the pack identity on resume. 지원 단일 SQLite는 등록부와 팩 세대도 함께 삭제한다.
      다섯 파일과 PG는 등록부를 보존한다. 그 경우 미완성 행은 남아 같은 이름을 차지한다.
      The remaining row occupies the preferred slug (``{src}-fork``
      by default). A re-fork requesting that same slug does not fail on
      this; it relies on ``begin_pack_creation``'s existing collision
      negotiation to land on a suffixed id instead, exactly as any other
      slug collision would.
    - ``older_than_seconds`` must be set larger than the longest fork this
      deployment expects to run. The same holds for the longest
      ``pack_create`` of another host on a shared PostgreSQL registry: on one
      data directory this pass waits for the write lock that a creation holds.
      A healthy, still-copying fork whose row
      crosses that age threshold gets demoted mid-flight by this very pass
      (the rule two paragraphs up does not distinguish "still running" from
      "died") -- and if the retry takes just as long, it crosses the same
      threshold and gets demoted again, so the fork never converges to
      ``ready`` under a threshold shorter than its own runtime. Raising the
      threshold above the expected fork duration is what keeps an
      in-progress row under the age gate long enough to finish.

    Returns a JSON-serializable dict:

    - ``older_than_seconds``, ``apply``, ``checked_at`` -- the run's inputs
      and the wall-clock time the pass started from. Rows re-read under the
      lock carry their own ``checked_at``: the clock that actually judged
      them, read inside the window. Prefer the row's when reconciling a
      single decision, since a lock wait can put it well after this one.
    - ``counts`` -- ``rows_examined``, ``creating``, ``partial``,
      ``demoted``, ``skipped`` (all over the age-filtered pass;
      ``promote``'s single-pack action is reported in ``promote_result``).
    - ``rows`` -- one entry per incomplete row:
      ``{pack_id, owner_id, status, action, reason?, probes?, applied?,
      checked_at?}``. ``status`` reflects the row's status AFTER this call
      when ``apply`` is true and the transition actually happened; otherwise
      it is the status the row had going in. ``checked_at`` appears on rows
      re-read under the lock and is the clock that judged them -- prefer it
      over the top-level one when reconciling a single decision.

      **One shape is different.** A row that disappeared while this pass
      waited for its lock carries ``row_gone: true`` and reports its
      scan-time values as ``scanned_status`` / ``scanned_owner_id``
      INSTEAD OF ``status`` / ``owner_id``, which are absent. There is no
      current row to describe, and leaving the old values under the usual
      keys let two readers disagree about whether they were present facts.
      Such a row is counted in ``rows_examined`` but not in the status
      buckets, which count what the registry still holds.
    - ``promote_result`` -- ``None`` unless ``promote`` was given, else the
      single-pack outcome of that targeted promotion (see below).

    ``promote="<pack_id>"`` acts on exactly that pack, independent of the
    age threshold (an operator named it explicitly, so "is it old enough"
    does not apply). It only calls ``promote_partial_pack`` -- which only
    transitions ``partial`` -> ``ready`` -- and only when
    ``probe_anchor(...)["graph"] == PROBE_PRESENT`` for that pack_id;
    anything else (absent, unknown/unverifiable, or no such pack) is
    rejected with a reason and no write happens. This is deliberate even
    though ``promote_partial_pack``'s own WHERE clause already refuses to
    touch anything but a ``partial`` row: skipping the anchor check here
    would let an operator flip ``status`` to ``ready`` without the anchor
    that status is supposed to mean actually existing. ``apply=False``
    (the default) reports the plan without calling it.
    """
    if older_than_seconds < 0:
        # Not a wider window -- no window. Every row not dated in the future
        # compares as older than a negative threshold, so the pass would act
        # on a `creating` row a pack_create is holding right now and demote a
        # pack mid-creation. The age gate is the only thing keeping this pass
        # off in-flight rows. Checked here as well as in the CLI because the
        # CLI is not the only caller this function can ever have.
        raise ValueError(
            f"older_than_seconds must be >= 0, got {older_than_seconds}"
        )

    from contextlib import ExitStack

    from opencrab.locking import write_lock
    from opencrab.pack.ownership import (
        FORKED_PARTIAL_PROMOTE_REFUSAL,
        PACK_STATUS_CREATING,
        PACK_STATUS_PARTIAL,
        PACK_STATUS_READY,
        continues_creations,
        get_pack,
        list_incomplete_packs,
        mark_pack_partial,
        promote_partial_pack,
    )

    # Named for when it was taken, not for what it is. Eight defects on this
    # function came from pre-lock values reaching in-lock decisions, so the
    # scan-time clock and the scan-time row now say so in their names: inside
    # a `write_lock` block, reading either one is visibly wrong rather than
    # merely wrong.
    scan_started_at = datetime.now(UTC)
    rows = list_incomplete_packs(sql)

    counts = {
        "rows_examined": len(rows),
        "creating": 0,
        "partial": 0,
        "demoted": 0,
        "skipped": 0,
    }
    results: list[dict[str, Any]] = []

    for scanned_row in rows:
        # There is no `row` alias any more. It existed so the apply path could
        # rebind it from the in-lock re-read while the dry run kept the scanned
        # one; now the re-read lives inside the window function and never comes
        # back out under a name this loop can reach. `scanned_row` keeps its own
        # name so that reaching for it from inside a window still reads as
        # reaching past that re-read -- which is what the gates look for.
        pack_id = scanned_row["pack_id"]
        owner_id = scanned_row["owner_id"]
        status = scanned_row["status"]
        entry: dict[str, Any] = {
            "pack_id": pack_id,
            "owner_id": owner_id,
            "status": status,
        }
        if status == PACK_STATUS_CREATING:
            counts["creating"] += 1
        elif status == PACK_STATUS_PARTIAL:
            counts["partial"] += 1

        dt = _parse_updated_at(scanned_row.get("updated_at"))
        if dt is None or dt > scan_started_at:
            entry["action"] = "skipped (unknown age)"
            entry["reason"] = "updated_at is missing, unparseable, or in the future"
            counts["skipped"] += 1
            results.append(entry)
            continue

        age_seconds = (scan_started_at - dt).total_seconds()
        if age_seconds < older_than_seconds:
            entry["action"] = "skipped (too recent)"
            entry["reason"] = f"age {age_seconds:.0f}s < threshold {older_than_seconds}s"
            counts["skipped"] += 1
            results.append(entry)
            continue

        if status == PACK_STATUS_CREATING:
            with ExitStack() as _row_lock:
                if apply:
                    # #223: the probe and the CAS transition it decides are one
                    # unit, so the window is per row rather than around the
                    # sweep. Holding one exclusive lock for a whole operator
                    # pass would stall every writer for its full duration --
                    # worse than the gap it closes. A dry run takes nothing.
                    _row_lock.enter_context(write_lock(data_dir))

                    # The re-read and the clock are evaluated here, in argument
                    # position, so "re-read, then look at the clock" is fixed by
                    # the call syntax: Python evaluates left to right and no
                    # statement can be slipped between them. Everything the
                    # window decides on arrives through these arguments, which
                    # is what keeps the pre-lock names out of its scope.
                    found = _repair_creating_row_under_lock(
                        sql, graph, docs, vector,
                        pack_id=pack_id,
                        snapshot=get_pack(sql, pack_id),
                        now=datetime.now(UTC),
                        older_than_seconds=older_than_seconds,
                        mark_pack_partial=mark_pack_partial,
                        status_creating=PACK_STATUS_CREATING,
                        status_partial=PACK_STATUS_PARTIAL,
                    )

                    _merge_window_findings(
                        entry, counts, found, scanned_status=entry["status"],
                    )
                else:
                    # The dry run has no lock and so nothing fresher than the
                    # row it scanned; that is the definition of a dry run, not a
                    # stale read. It reaches the same verdict through the same
                    # function, which is what makes the plan predict the apply.
                    if _creating_row_verdict(
                        graph, docs, vector,
                        pack_id=pack_id, row=scanned_row, found=entry,
                    ) == _UNVERIFIABLE:
                        counts["skipped"] += 1
        else:
            # PACK_STATUS_PARTIAL (the only other value list_incomplete_packs
            # can hand back, since it selects status <> 'ready'). No
            # automatic action -- see docstring.
            probes = probe_anchor(graph, docs, vector, pack_id)
            entry["probes"] = probes
            entry["action"] = "report only (no automatic remediation)"
            entry["reason"] = (
                "'opencrab packs delete' removes this row in a single SQLite "
                "file; explicit promotion is available via --promote, "
                "which still requires a positive graph anchor probe"
            )

        results.append(entry)

    promote_result: dict[str, Any] | None = None
    if promote is not None:
        with ExitStack() as _promote_lock:
            if apply:
                # Same window rule as the loop above, and it starts at the
                # `get_pack` below rather than at the probe: this block
                # branches on `target["status"]` and `target["forked_from"]`,
                # so a re-read left outside the lock decides nothing.
                _promote_lock.enter_context(write_lock(data_dir))
            target = get_pack(sql, promote)
            probes = probe_anchor(graph, docs, vector, promote)
            promote_result = {"pack_id": promote, "probes": probes}
            if target is None:
                promote_result["action"] = "rejected (no such pack)"
                # The other three rejections all carry one, and the docstring
                # promises a reason for "no such pack" too. An operator who
                # gets back only an action has to guess whether the slug was
                # wrong or the row vanished under the lock.
                promote_result["reason"] = (
                    f"no registry row for {promote!r} when read under the lock"
                )
            elif any(
                r["pack_id"] == promote and r["action"] == "demote" and r.get("applied")
                for r in results
            ):
                # #939: the dry run rejects this target, because it reads the
                # row as `creating`. Without this branch, `--apply` would
                # demote the row above and publish it here in one command.
                promote_result["action"] = "rejected (demoted by this run)"
                promote_result["reason"] = (
                    "this run found the pack as an unfinished creation and demoted it; "
                    "examine its content, then run --promote again"
                )
            elif target["status"] != PACK_STATUS_PARTIAL:
                # Checked BEFORE planning, in both modes, because the plan a
                # dry-run prints has to be the operation an --apply would perform.
                # `promote_partial_pack`'s WHERE only matches `partial`, so
                # announcing "promote" for a `ready` or `creating` target would
                # advertise something that could never happen -- and in apply mode
                # the operator would get `applied: false` after being told the
                # opposite. A `creating` target is not a near-miss to nudge along
                # either: in SQLite its owner can still continue it with the same
                # request (#939), and `--promote` is for rows that nobody continues.
                promote_result["action"] = "rejected (not a partial pack)"
                promote_result["reason"] = (
                    f"--promote only promotes a {PACK_STATUS_PARTIAL!r} row; this "
                    f"one is {target['status']!r}"
                    + (
                        (" -- its owner can continue it with the same creation "
                         "request, or this pass can demote it first"
                         if continues_creations(sql) else " -- this pass can demote it first")
                        if target["status"] == PACK_STATUS_CREATING
                        else ""
                    )
                )
            elif target.get("forked_from"):
                # #201 §4-F fix 3. Checked BEFORE the anchor-probe branch below,
                # and BEFORE `apply` is consulted, for the same "plan == apply"
                # reason as the status check above: `promote_partial_pack`
                # itself refuses a forked `partial` row outright (raises
                # `ValueError`, see its docstring) because the anchor-probe
                # gate that licenses every OTHER promotion here is vacuous for
                # a fork -- `pack_fork` writes its anchor before copying any
                # content, so an incomplete copy's anchor probes PRESENT just
                # as reliably as a complete one's does. If this rejection lived
                # only inside `promote_partial_pack`, a dry-run (`apply=False`)
                # would still walk past this `elif` chain into the `else`
                # branch and print action "promote" -- a plan `--apply` could
                # never actually perform, since the very next call would raise.
                # `get_pack`'s `_SELECT_COLS` already includes `forked_from`
                # (see `ownership.py`), so `target` (fetched once, above) has
                # what is needed here without a second query.
                #
                # Reason string is imported from `ownership.py`, not
                # re-spelled here, so this planning-time rejection and
                # `promote_partial_pack`'s own runtime rejection can never say
                # two different things about the same refusal.
                promote_result["action"] = "rejected (forked partial row)"
                promote_result["reason"] = FORKED_PARTIAL_PROMOTE_REFUSAL
            elif probes.get("graph") != PROBE_PRESENT:
                promote_result["action"] = "rejected (graph anchor not confirmed present)"
                promote_result["reason"] = (
                    f"graph probe returned {probes.get('graph')!r}, not "
                    f"{PROBE_PRESENT!r} -- refusing to flip status without proof "
                    "the anchor exists"
                )
            else:
                promote_result["action"] = "promote"
                promote_result["note"] = (
                    "the anchor does not prove that the content is complete; the owner "
                    "must send the content again with pack_ingest after this promotion"
                )
                promote_result["owner_id"] = target["owner_id"]
                if apply:
                    applied = promote_partial_pack(sql, promote, target["owner_id"])
                    promote_result["applied"] = applied
                    if applied:
                        promote_result["status"] = PACK_STATUS_READY
                    else:
                        # promote_partial_pack's WHERE pins both `partial` and the
                        # owner, so False means one of those did not hold. Which
                        # one is not knowable from the return value, and the row
                        # may have moved again since -- so report the status read
                        # BEFORE the update and the status now, separately
                        # labelled, instead of asserting a cause. A fixed "it was
                        # not partial" would be a claim never checked, and quoting
                        # only the earlier read would misdescribe a row that has
                        # since changed.
                        current = get_pack(sql, promote)
                        promote_result["reason"] = (
                            f"no row transitioned: --promote requires a "
                            f"{PACK_STATUS_PARTIAL!r} row owned by the same owner. "
                            f"Status read before the update: {target['status']!r}; "
                            f"status now: "
                            f"{(current or {}).get('status', '<row gone>')!r}"
                        )

    return {
        "older_than_seconds": older_than_seconds,
        "apply": apply,
        "checked_at": scan_started_at.isoformat(),
        "counts": counts,
        "rows": results,
        "promote_result": promote_result,
    }


def anchor_properties(pack_id: str, title: str, description: str, *, is_fork: bool = False) -> dict[str, Any]:
    """The properties of a pack's anchor node. The one shape for a creation, a fork and a repair.

    The anchor of a fork does not name the source pack (#1171): the source can be private
    while the fork is public. The registry row has the name.
    """
    return {
        "pack_id": pack_id,
        "title": title,
        "description": description,
        CREATOR: FORK_CREATOR if is_fork else "localcrab-mcp",
    }


def _registry_anchor_properties(
    pack: dict[str, Any], title: str | None = None, description: str | None = None
) -> dict[str, Any]:
    """The anchor that a repair writes for this registry row (#194).

    The anchor of a fork says that it is a fork. Only ``pack.fork`` records
    ``forked_from`` in the registry row. Title and
    description come from the registry too: they show what the pack is called now,
    not what it was called when it was forked.
    """
    return anchor_properties(
        pack["pack_id"],
        title if title is not None else (pack.get("title") or pack["pack_id"]),
        description if description is not None else (pack.get("description") or ""),
        is_fork=bool(pack.get("forked_from")),
    )


def _anchor_principal(sql: Any, pack: dict[str, Any], principal: Any | None) -> Any:
    """The given principal, else the request's, else the pack owner.

    The last one is only for an offline repair, which has no request principal. The
    ownership of the pack still authorizes the write.
    """
    from opencrab.auth import Principal, current_principal

    if principal is not None:
        return principal
    try:
        return current_principal()
    except LookupError:
        pass
    try:
        from sqlalchemy import text

        with sql._engine.connect() as conn:
            row = conn.execute(
                text("SELECT is_local FROM users WHERE user_id = :uid"), {"uid": pack["owner_id"]},
            ).fetchone()
        is_local = bool(row[0]) if row else False
    except Exception:
        is_local = False
    return Principal(user_id=pack["owner_id"], is_local=is_local, disabled=False)


def lost_anchor_texts(sql: Any, builder: Any, pack_id: str) -> Iterator[list[str]]:
    """What ``ensure_anchor(apply=True)`` embeds now, as groups for a ``WritePlan`` (#331)."""
    from opencrab.pack.ownership import get_pack
    from opencrab.pack.prepared_write import anchor_texts

    pack = get_pack(sql, pack_id)
    if pack is None or ensure_anchor(
        sql, builder, None, None, None, pack_id, apply=False
    )["action"] != "would_create":
        return
    yield from anchor_texts(
        builder._graph, _anchor_principal(sql, pack, None), pack_id, _registry_anchor_properties(pack),
        docs=builder._docs, vector=builder._vec,
    )


def ensure_anchor(
    sql: Any,
    builder: Any,
    graph: Any,
    docs: Any,
    vector: Any,
    pack_id: str,
    *,
    title: str | None = None,
    description: str | None = None,
    principal: Any | None = None,
    apply: bool = True,
    data_dir: str | None = None,
) -> dict[str, Any]:
    """Ensure ``pack_id``'s anchor node exists, creating it if missing (#194).

    For ``ready`` packs that have lost their anchor (legacy migration, manual
    deletion, or a dump that never contained ``dataset:{pack_id}``). Idempotent:
    a present anchor is a no-op. Only ``ready`` packs are considered; other
    statuses are handled by :func:`repair_incomplete_packs`.

    When ``apply`` is False, reports what would be done without writing.
    Returns ``{"action": "already_present"|"would_create"|"created"|"blocked"
    |"skipped"|"failed", ...}`` with ``probes`` for observability. ``graph``
    is the system of record; a graph probe that cannot be answered at all
    still ends the call as ``skipped`` (fail-closed). An identity slot that
    cannot be verified is different -- that is ``blocked`` with reason
    ``"unverifiable"``, because the write would refuse it too.

    ``"blocked"`` (#224) means the anchor's slot is not available to this
    pack -- the identity guard would refuse the write. It is NOT a failure
    and NOT something a retry fixes on its own; the accompanying ``reason``
    says which case it is (``"foreign"``: another pack holds the slot;
    ``"unverifiable"``: a store that claims to be available could not answer).
    The planning and applying paths reach this verdict through the SAME
    predicate, so a dry run that says ``blocked`` is a true prediction of
    what ``apply`` does rather than a guess that ``apply`` later contradicts.

    ``apply=True`` holds the shared ``write.lock`` for the whole window from
    the registry read to the write (#223); a dry run takes no lock, because a
    read-only inspection that blocks every writer is its own defect.
    ``data_dir`` selects which data directory's lock that is, defaulting to
    the configured one -- pass it when the stores handed in do not belong to
    the configured directory.

    **Only the graph leg decides success.** The optional doc and vector legs
    are reported in ``stores`` and never make this call fail. That is a
    weaker bar than ``pack.fork``'s ``_fork_leg_ok("anchor")``, which
    requires all three legs, and the difference is deliberate: fork's
    preflight has already established that every store is available before
    it writes, so a failing leg there means something broke mid-call and the
    half-built pack is better demoted. This function repairs a pack that is
    already ``ready``, under whatever deployment shape it finds. Demanding
    all three legs would make a pack permanently unrepairable whenever the
    vector store is down, and restoring the graph anchor is strictly better
    than restoring nothing. Nothing is promoted either way -- this call
    never touches the registry row's status.
    """
    from contextlib import ExitStack

    from opencrab.auth import principal_scope
    from opencrab.locking import write_lock
    from opencrab.pack.ownership import anchor_node_id, get_pack
    from opencrab.pack.write_gate import node_identity_conflict

    with ExitStack() as stack:
        if apply:
            # #223: the whole window from the registry read to the write.
            #
            # Two races close here. The probe one is obvious -- a writer that
            # lands the anchor between "absent" and `add_node` would have its
            # anchor overwritten with registry-derived properties. The other
            # is the status re-check below: `repair_missing_anchors` picks
            # candidates with an unlocked SELECT and delegates re-checking
            # here, so a pack demoted after that SELECT would still be written
            # to unless the re-check is inside the window too. That is why the
            # lock opens at `get_pack` rather than at the probe.
            #
            # A dry run takes nothing -- it writes nothing, and a read-only
            # inspection that blocks every writer is its own defect. Same
            # split `backfill_pack_ids` makes, for the same reason. Locking
            # here rather than in the CLI follows that precedent too: the CLI
            # is one of three callers.
            #
            # Re-acquiring is safe for callers already holding this lock
            # (`pack_ingest` under the MCP write lock, `cli ingest` under
            # `write_lock`): `file_lock` is re-entrant within a thread and
            # names that pattern as its purpose. It is NOT re-entrant across
            # threads, so a future caller on a worker thread must not nest it.
            stack.enter_context(write_lock(data_dir))

        pack = get_pack(sql, pack_id)
        if pack is None:
            return {"action": "skipped", "reason": "no such pack", "pack_id": pack_id}
        if pack["status"] != "ready":
            return {
                "action": "skipped",
                "reason": f"pack status is {pack['status']!r}, not 'ready'",
                "pack_id": pack_id,
                "status": pack["status"],
            }

        # #224: the planning path and the applying path must look at the SAME
        # stores, or they can disagree about a slot for no better reason than
        # which handles they were given. `add_node` writes through the
        # builder's stores, so when a builder is usable those are the ones
        # that count -- for the probe, for the identity predicate, and for the
        # post-write re-probe alike. The `_graph` test is the same one the
        # availability check below uses; if the two differed, a builder whose
        # graph is None would leave "which stores?" undefined.
        _has_builder = builder is not None and getattr(builder, "_graph", None)
        if _has_builder:
            graph, docs, vector = builder._graph, builder._docs, builder._vec

        probes = probe_anchor(graph, docs, vector, pack_id)
        if probes.get("graph") == PROBE_PRESENT:
            return {"action": "already_present", "pack_id": pack_id, "probes": probes}
        if probes.get("graph") != PROBE_ABSENT:
            # Includes PROBE_UNKNOWN / PROBE_ABSENT for optional-only is still
            # "absent" at graph level; but UNKNOWN means we cannot tell.
            # optional-only is still "graph absent", so we should create.
            # Only UNKNOWN is skipped.
            if probes.get("graph") == PROBE_UNKNOWN:
                return {
                    "action": "skipped",
                    "reason": "graph probe unverifiable",
                    "pack_id": pack_id,
                    "probes": probes,
                }
            # For optional-only, graph is absent, so we fall through to create.
            # The check above already handled UNKNOWN, so remaining is ABSENT or
            # optional-only (which is graph absent).
            pass

        # At this point graph is absent (including optional-only case).
        # Resolve title/description from explicit args or registry fallback.
        props = _registry_anchor_properties(pack, title, description)

        # Checked BEFORE the dry-run return (#224): without a usable builder
        # this call cannot write whatever it is asked to do, and that verdict
        # is already decisive. Returning `would_create` here would be a plan
        # that `--apply` could never carry out -- exactly the misprediction
        # this issue is about. The CLI builds its builder regardless of
        # `--apply` so that both modes reach this check with the same answer.
        if not _has_builder:
            return {
                "action": "skipped",
                "reason": "builder or graph store unavailable",
                "pack_id": pack_id,
                "probes": probes,
            }

        anchor_id = anchor_node_id(pack_id)

        # #224: one predicate, consulted by both paths. `add_node` refuses on
        # any reason it returns, so a plan that ignored `unverifiable` would
        # promise a write that apply then refuses. Reported as `blocked` --
        # not `failed`, because nothing was attempted and nothing broke -- and
        # the reason rides along, since `foreign` and `unverifiable` call for
        # different operator responses.
        conflict = node_identity_conflict(
            graph, docs, vector,
            space=_ANCHOR_SPACE, node_type=_ANCHOR_NODE_TYPE,
            node_id=anchor_id, pack_id=pack_id,
        )
        if conflict:
            return {
                "action": "blocked",
                "reason": conflict,
                "pack_id": pack_id,
                "probes": probes,
            }

        if not apply:
            return {
                "action": "would_create",
                "pack_id": pack_id,
                "probes": probes,
                "title": props["title"],
            }

        # Need a principal that owns the pack. Use explicit one if given,
        # otherwise try current_principal, otherwise synthesize from owner.
        use_principal = _anchor_principal(sql, pack, principal)

        try:
            with principal_scope(use_principal):
                result = builder.add_node(
                    space=_ANCHOR_SPACE,
                    node_type=_ANCHOR_NODE_TYPE,
                    node_id=anchor_id,
                    properties=props,
                    pack_id=pack_id,
                    origin="server",
                    pack_anchor=True,
                    _allow_ready_anchor=True,
                )
        except Exception as exc:  # noqa: BLE001
            # `packs repair-anchors` prints this reason. A PostgreSQL error
            # text carries row values, so it gives identifiers only (#897).
            from opencrab.observability.db_errors import log_safe_text

            return {
                "action": "failed",
                "reason": f"anchor write raised: {log_safe_text(exc)}",
                "pack_id": pack_id,
                "probes": probes,
            }

        # pack_create's post-write verdict: graph must land.
        stores = result.get("stores") or {}
        graph_status = stores.get("graph")
        if graph_status == "ok" or (isinstance(graph_status, str) and graph_status.startswith("ok (")):
            return {"action": "created", "pack_id": pack_id, "probes": probes, "stores": stores}
        # If graph didn't land but probe now says present (e.g., commit succeeded
        # but acknowledgement dropped), treat as created as well (same as pack_create).
        try:
            reprobe = probe_anchor(graph, docs, vector, pack_id)
            if reprobe.get("graph") == PROBE_PRESENT:
                return {
                    "action": "created",
                    "pack_id": pack_id,
                    "probes": probes,
                    "reprobe": reprobe,
                    "stores": stores,
                }
        except Exception:
            pass
        return {
            "action": "failed",
            "reason": f"graph store did not land: {graph_status}",
            "pack_id": pack_id,
            "probes": probes,
            "stores": stores,
        }


def repair_missing_anchors(
    sql: Any,
    graph: Any,
    docs: Any,
    vector: Any,
    builder: Any | None = None,
    *,
    apply: bool = False,
    pack_ids: list[str] | None = None,
    data_dir: str | None = None,
) -> dict[str, Any]:
    """Offline repair for ``ready`` packs missing their graph anchor (#194).

    Enumerates ``ready`` packs (or a given ``pack_ids`` subset) and ensures
    each has a ``dataset:{pack_id}`` anchor. Unlike :func:`repair_incomplete_packs`
    which handles ``creating``/``partial``, this handles drift in ``ready``
    packs.

    Returns ``{"apply": bool, "counts": {...}, "rows": [...], "checked_at":
    str}``. The per-pack tallies live under ``counts`` -- ``checked``,
    ``already_present``, ``would_create``, ``created``, ``blocked``,
    ``skipped``, ``failed`` -- not at the top level; an earlier version of
    this line promised them flat and callers reading it wrote
    ``summary["checked"]`` against a dict that never had that key.
    ``apply=False`` is dry-run.

    ``blocked`` counts packs whose anchor slot the identity guard will not let
    this command take (#224). It is not a failure bucket -- see
    :func:`ensure_anchor` for what the two reasons mean. ``data_dir`` is
    passed straight through to :func:`ensure_anchor`, which is what makes it
    possible to lock the directory the given stores actually live in rather
    than the configured one.

    The candidate query is an operator view: every ``ready`` row, with no
    owner filter. Authorization is not skipped, it just happens per pack
    inside :func:`ensure_anchor`, which authorizes as that pack's OWNER --
    so this pass writes each pack's anchor under that pack's own ownership,
    never as some ambient superuser. That holds only while no request
    principal is in scope, which is the case for the one caller today (the
    ``packs repair-anchors`` CLI command opens no ``principal_scope``).
    Call this from inside a scope and every pack is instead authorized as
    that one identity, so other owners' packs come back ``failed`` rather
    than repaired.
    """
    from opencrab.locking import write_lock
    from opencrab.pack.prepared_write import WritePlan, prepared_write

    # Determine candidate pack_ids: either explicit list or all ready packs
    # visible to any owner (operator view). Use direct SQL for operator view
    # to avoid needing a principal.
    candidates: list[str]
    if pack_ids is not None:
        candidates = list(pack_ids)
    else:
        # Operator view: all ready packs regardless of owner/visibility
        from sqlalchemy import text

        with sql._engine.connect() as conn:
            rows = conn.execute(text("SELECT pack_id FROM packs WHERE status = 'ready'")).fetchall()
        candidates = [r[0] for r in rows]

    counts = {
        "checked": 0,
        "already_present": 0,
        "would_create": 0,
        "created": 0,
        "blocked": 0,
        "skipped": 0,
        "failed": 0,
    }
    rows_out: list[dict[str, Any]] = []

    for pid in candidates:
        counts["checked"] += 1
        # Route every candidate through the same registry/status checks in
        # ensure_anchor. In particular, an explicit target whose graph anchor
        # happens to be present must still be rejected when the registry row is
        # missing or is not ready.
        with prepared_write(
            "repair: anchor",
            lambda pid=pid: (
                WritePlan(builder._vec, lost_anchor_texts(sql, builder, pid)) if apply and builder else None
            ),
            lambda: write_lock(data_dir) if apply else nullcontext(),
        ):
            result = ensure_anchor(
                sql, builder, graph, docs, vector, pid, apply=apply, data_dir=data_dir
            )
        action = result.get("action")
        if action == "already_present":
            counts["already_present"] += 1
        elif action == "would_create":
            counts["would_create"] += 1
        elif action == "created":
            counts["created"] += 1
        elif action == "blocked":
            # Its own bucket, not `skipped`: the else-branch below means "this
            # pass did not look at it", while `blocked` means it looked and
            # found the slot unavailable. Folding them would hide the one an
            # operator has to act on.
            counts["blocked"] += 1
        elif action == "failed":
            counts["failed"] += 1
        else:
            counts["skipped"] += 1
        rows_out.append(result)

    return {
        "apply": apply,
        "counts": counts,
        "rows": rows_out,
        "checked_at": __import__("datetime").datetime.now(__import__("datetime").UTC).isoformat(),
    }
