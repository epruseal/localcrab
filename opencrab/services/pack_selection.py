"""Shared pack-selection logic for the MCP and CLI query paths.

Both ``ontology_query`` (MCP) and the ``query`` CLI command derive the effective
pack filter from the same ``resolve_packs`` logic. Auto_pack's candidate pool
is the SQL ``packs`` table (``list_packs_for``, #397); ``load_pack_registry``
(the on-disk manifest scan) only enriches fields that have no SQL equivalent
(``source_label``/``keywords``/``tags``) and empty titles or descriptions. The
graph anchor node fills what is still empty (``load_candidates``, #91).
Previously each caller re-implemented the ~5 lines around it with its own warning
wording, delivery channel (MCP appends to a ``pack_filter.warnings`` list; CLI
echoes to stderr) and error policy (MCP swallows exceptions and degrades; CLI
lets them propagate).

This module centralises the *decision* and emits interface-neutral warning
*codes*. Each caller maps codes to its own wording/channel via the helper
functions below, so the observable behaviour of each interface is unchanged.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from opencrab.observability.search_trace import observed

logger = logging.getLogger(__name__)

# Interface-neutral warning codes. Callers map these to their own wording.
PACK_IDS_OVERRIDE_AUTO = "pack_ids_override_auto"
AUTO_PACK_BELOW_THRESHOLD = "auto_pack_below_threshold"
AUTO_PACK_FAILED = "auto_pack_failed"
INCLUDE_UNPACKAGED_NOOP = "include_unpackaged_noop"
# #147: one or more requested pack_ids are outside the caller's read scope.
# The wording each interface maps this to must stay generic: "no such pack"
# and "someone else's private pack" arrive here through the SAME branch and
# must stay indistinguishable in the response (#143 invariant 7).
PACK_IDS_OUT_OF_SCOPE = "pack_ids_out_of_scope"
# #541: the auto_pack content probe ran on a BM25 index that reported a
# coverage gap (pending changes, unavailable index, or a partial memory window).
AUTO_PACK_PROBE_COVERAGE = "auto_pack_probe_coverage"
# #569: the probe ran past its latency budget. This code is separate from the
# coverage code: the index was complete, and ``scripts/search_faults.py`` excuses
# a wrong pack only for incomplete coverage. #827: the wording names no cause,
# because the cause (common terms) was judged from the whole index.
AUTO_PACK_PROBE_SLOW = "auto_pack_probe_slow"
# The warning text of ``_node_bm25_sqlite.SLOW_WARNING`` starts with this prefix.
PROBE_LATENCY_PREFIX = "BM25 latency over budget"
# #1128: the content probe could not search some packs. The detail has counts only.
AUTO_PACK_PROBE_FAILED = "auto_pack_probe_failed"
# #585: the caller named a pack family and auto_pack is ignored.
PACK_FAMILY_OVERRIDE_AUTO = "pack_family_override_auto"
# #585: the named family has no pack the caller can read. Members come from the
# read scope only, so this reads the same whether or not someone else's private
# pack uses the prefix (#143 invariant 7).
PACK_FAMILY_EMPTY = "pack_family_empty"
# #585: a family member is the family name itself or the name followed by one of
# these characters. Without a boundary, "proj" would also take "project-x".
PACK_FAMILY_SEPARATORS = ("-", ".", "_")


@dataclass(frozen=True)
class PackWarning:
    code: str
    # #168: for AUTO_PACK_FAILED this is the exception's TYPE NAME only
    # (e.g. "OSError"), never str(exc) -- it reaches the caller directly
    # via mcp_warning_text/cli_warning_text.
    detail: str = ""


@dataclass
class PackSelection:
    # #147: never None. "The caller named no pack" resolves to their whole
    # readable scope, and an empty list means "nothing readable" -- it is
    # NOT a synonym for "unfiltered". No value of this field can express
    # "search the whole store" (#143 invariant 3).
    effective_pack_ids: list[str]
    selected_packs: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[PackWarning] = field(default_factory=list)
    # auto_pack flag *after* the pack_ids override (what MCP reports as
    # ``pack_filter.auto_pack``).
    auto_pack_active: bool = False
    # #147: always False. Kept as a field so each interface reports what
    # actually happened from one place instead of hardcoding False in three
    # response builders.
    include_unpackaged_effective: bool = False
    # #585: the validated pack_family the caller gave, or None.
    pack_family: str | None = None
    # #585: True when pack_family was given and no readable pack belongs to it,
    # whatever pack_ids added. REST skips its whole-scope keyword fallback then:
    # the caller named a family to narrow the search, not to widen it.
    family_matched_nothing: bool = False
    # #1068: True when nothing chose packs, so ``effective_pack_ids`` is the whole
    # read scope. The MCP response then gives its size, not the list.
    whole_scope: bool = False


def validate_pack_family(value: Any) -> str | None:
    """Return ``value`` when it is a usable pack family name, or None for "not given".

    ``None`` (omitted or explicit JSON null) means "not given". Any other value
    must be a non-empty string whose last character is not a separator. There is
    no pack id format check: ids made from titles may hold non-ASCII letters, and
    a name that matches no id simply has no members. The message names only the
    input rule, never a pack.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError("pack_family must be a non-empty string")
    if value.endswith(PACK_FAMILY_SEPARATORS):
        raise ValueError("pack_family must not end with '-', '.' or '_'")
    return value


def family_members(scope: frozenset[str], family: str) -> list[str]:
    """The packs in ``scope`` that belong to ``family``, sorted.

    A pack belongs when its id equals ``family`` or starts with ``family``
    followed by a separator. Only ``scope`` is read, so a pack outside the
    caller's read scope can never become a member.
    """
    return sorted(
        pack_id
        for pack_id in scope
        if pack_id == family
        or (pack_id.startswith(family) and pack_id[len(family)] in PACK_FAMILY_SEPARATORS)
    )


def narrow_to_named(
    scope: frozenset[str], pack_ids: list[str] | None, family: str | None
) -> tuple[list[str], list[str], list[PackWarning]]:
    """The packs of ``scope`` that ``pack_ids`` and ``family`` name together.

    Returns (effective packs, family members, warnings). ``family`` is a value of
    ``validate_pack_family``. With neither named, the result is the whole scope.
    """
    from opencrab.pack.read_scope import narrow

    members = family_members(scope, family) if family is not None else []
    requested = list(pack_ids or []) + members
    if family is not None and not requested:
        # #585: an empty family searches nothing. narrow() reads an empty
        # request as "the whole scope", which is the meaning of pack_ids=[]
        # and must not leak into a family that matched nothing.
        effective: list[str] = []
        dropped_any = False
    else:
        effective, dropped_any = narrow(scope, requested)
    warnings: list[PackWarning] = []
    if dropped_any:
        warnings.append(PackWarning(PACK_IDS_OUT_OF_SCOPE))
    if family is not None and not members:
        warnings.append(PackWarning(PACK_FAMILY_EMPTY))
    return effective, members, warnings


@observed("selection")
def resolve_packs(
    question: str,
    pack_ids: list[str] | None,
    auto_pack: bool,
    include_unpackaged: bool,
    local_data_dir: str,
    *,
    scope: frozenset[str],
    raise_on_error: bool,
    sql: Any,
    principal: Any,
    hybrid: Any = None,
    graph: Any = None,
    spaces: list[str] | None = None,
    pack_family: str | None = None,
    version: Any = None,
) -> PackSelection:
    """Resolve the effective pack filter shared by the MCP/REST/CLI query paths.

    ``scope`` is the caller's readable pack set (``opencrab.pack.read_scope``)
    and is a REQUIRED keyword argument. There is no default, because a
    default would be a way to spell "unfiltered" -- the state #143
    invariant 3 requires to be unrepresentable. Every result is bounded by
    it: an explicit ``pack_ids`` is intersected with it, and auto_pack
    chooses only from within it.

    ``raise_on_error=False`` reproduces the MCP behaviour (auto_pack failures are
    swallowed and reported as an ``AUTO_PACK_FAILED`` warning); ``True``
    reproduces the CLI behaviour (the exception propagates).

    ``sql``/``principal`` are REQUIRED keyword arguments (#397). auto_pack's
    candidate pool used to come only from ``load_pack_registry`` -- a
    filesystem manifest scan that, on a live store, covered almost none of
    the SQL-registered packs. The other packs have no manifest and were
    therefore invisible to auto_pack no matter how well they matched the
    question. ``sql``/``principal`` let this function query
    ``opencrab.pack.ownership.list_packs_for`` -- the SQL ``packs`` table,
    the same read-scope authority ``scope`` itself is derived from -- as the
    primary candidate source, with the filesystem manifest kept only as a
    field-enrichment layer (see ``build_candidate_registry``).

    ``graph`` (#91) is OPTIONAL. With it, a pack whose registry row and
    manifest have no title or description is scored with the texts of its
    anchor node, as ``content_pack_list(query=...)`` scores it. Without it, or
    when the read fails, the candidates keep the registry and manifest texts.

    ``hybrid``/``spaces`` (#400) are OPTIONAL. When ``choose_packs`` (the
    title/description/keyword/tag literal-token gate) finds nothing, and a
    ``hybrid`` was supplied, auto_pack probes each candidate pack's actual
    node content (BM25 + FTS) for the question's literal tokens before
    giving up -- a pack whose title says nothing about a proper noun the
    question uses can still be selected if its own data contains that noun.
    Passing ``hybrid=None`` (the default) skips this fallback entirely and
    reproduces the pre-#400 behaviour exactly.

    ``pack_family`` (#585) names a family of packs (see ``family_members``).
    Its members join ``pack_ids`` before the scope intersection, so the
    result equals a query that lists the same members in ``pack_ids``. A
    named family counts as an explicit choice even with no member: auto_pack
    stays off, and when nothing else is named the effective list is empty
    (search nothing), not the whole scope. An invalid value raises
    ``ValueError`` whatever ``raise_on_error`` is; callers validate first with
    ``validate_pack_family`` to answer with their own error shape.

    ``version`` (#810 HS1, design 6.6) is the call's ``VersionScope`` or
    None. The content probe gets it, so a pack that matches only through
    versions outside the coordinates is not chosen. A record line change in
    a probe snapshot (``VersionEpochMismatchError``) always propagates, whatever
    ``raise_on_error`` is: the whole call ends with ``epoch_mismatch``.
    """
    from opencrab.ontology.leg_failure import PROBE_FAILED_PREFIX
    from opencrab.ontology.pack_registry import (
        _choose_by_content_with_warnings,
        choose_packs,
        load_candidates,
    )
    from opencrab.pack.ownership import list_packs_for
    from opencrab.versions.search import VersionEpochMismatchError

    # Whether the CALLER named packs, kept separate from what survived the
    # intersection. Gating auto_pack on the narrowed list instead would
    # resurrect auto_pack exactly when every requested id fell outside the
    # scope -- silently answering a different question than the one asked,
    # out of packs the caller did not name.
    family = validate_pack_family(pack_family)
    requested_explicit = bool(pack_ids) or family is not None

    effective, members, warnings = narrow_to_named(scope, pack_ids, family)
    selected_packs: list[dict[str, Any]] = []

    if requested_explicit and auto_pack:
        if pack_ids:
            warnings.append(PackWarning(PACK_IDS_OVERRIDE_AUTO))
        if family is not None:
            warnings.append(PackWarning(PACK_FAMILY_OVERRIDE_AUTO))
        auto_pack = False

    if auto_pack:
        failed = False
        try:
            sql_rows = list_packs_for(sql, principal)
            # #397/#147: the SQL candidate pool also passes through the
            # scope intersection, even though list_packs_for and
            # readable_pack_ids share the same WHERE predicate. They are
            # separate queries, so the underlying rows can change between
            # the two calls, and ``scope`` handed to this function can be
            # narrower than the principal's full readable set (a caller
            # higher up the stack may have already narrowed it). Skipping
            # the intersection here would let auto_pack silently ignore
            # that narrower boundary.
            sql_rows = [r for r in sql_rows if r["pack_id"] in scope]
        except Exception as exc:  # noqa: BLE001 — degrade gracefully (MCP) or re-raise (CLI)
            if raise_on_error:
                raise
            logger.error("auto_pack SQL candidate lookup failed: %s", exc, exc_info=True)
            warnings.append(PackWarning(AUTO_PACK_FAILED, type(exc).__name__))
            candidates = []
            failed = True
        else:
            try:
                registry = load_candidates(sql_rows, local_data_dir, graph)
                candidates = choose_packs(question, registry, limit=1)
                if not candidates and hybrid is not None:
                    # #400 §4/§5: the literal-token gate found nothing in
                    # any pack's title/description/keywords/tags -- probe
                    # each candidate pack's actual node content (BM25+FTS)
                    # before giving up. Only runs when choose_packs already
                    # came back empty, so it can never displace a lexical
                    # match (#400's stated non-goal: no score comparison
                    # across the two mechanisms).
                    candidates, truncated_packs, probe_warnings = (
                        _choose_by_content_with_warnings(
                            question, registry, hybrid, spaces,
                            **({"version": version} if version is not None else {}),
                        )
                    )
                    lost = [w for w in probe_warnings if w.startswith(PROBE_FAILED_PREFIX)]
                    probe_warnings = [w for w in probe_warnings if w not in lost]
                    if lost:
                        warnings.append(PackWarning(
                            AUTO_PACK_PROBE_FAILED, ", ".join(w.removeprefix(PROBE_FAILED_PREFIX) for w in lost)
                        ))
                    if any(not w.startswith(PROBE_LATENCY_PREFIX) for w in probe_warnings):
                        warnings.append(PackWarning(AUTO_PACK_PROBE_COVERAGE))
                    if any(w.startswith(PROBE_LATENCY_PREFIX) for w in probe_warnings):
                        warnings.append(PackWarning(AUTO_PACK_PROBE_SLOW))
                    if truncated_packs:
                        logger.info(
                            "auto_pack content fallback: probe limit reached for %s",
                            truncated_packs,
                        )
                failed = False
            except VersionEpochMismatchError:
                raise
            except Exception as exc:  # noqa: BLE001 — degrade gracefully (MCP) or re-raise (CLI)
                # load_candidates/choose_packs is the candidate
                # selection step itself. If it fails, auto_pack still
                # produced no candidate even though the SQL lookup
                # succeeded, so this maps to the same policy as a SQL
                # lookup failure -- leaving this try out would let this
                # step's exception fall through both except clauses
                # uncaught.
                if raise_on_error:
                    raise
                logger.error(
                    "auto_pack candidate selection failed: %s", exc, exc_info=True
                )
                warnings.append(PackWarning(AUTO_PACK_FAILED, type(exc).__name__))
                candidates = []
                failed = True
        if candidates:
            pack, score, matched = candidates[0]
            effective = [pack.pack_id]
            selected_packs.append({"pack_id": pack.pack_id, "score": score, "matched": matched})
        elif not failed:
            # Empty registry / below threshold (distinct from an exception).
            warnings.append(PackWarning(AUTO_PACK_BELOW_THRESHOLD))

    # #147: honoured nowhere anymore. Data outside every pack is outside
    # every read scope (#143 invariant 5), so this flag can only widen a
    # scope past what the principal may read. Warned on whenever it is
    # asked for -- silently ignoring it would let a caller believe legacy
    # rows were included.
    if include_unpackaged:
        warnings.append(PackWarning(INCLUDE_UNPACKAGED_NOOP))

    return PackSelection(
        effective, selected_packs, warnings, auto_pack, False, family,
        family is not None and not members,
        whole_scope=not requested_explicit and not selected_packs,
    )


# --- Interface adapters: code -> wording (channel is the caller's concern) ---

# #147: every wording below had to change or would now be a lie. There is no
# "full-store search" to fall back to (the fallback is the caller's readable
# scope), and include_unpackaged is no longer conditional on pack_ids. A
# response that describes a filter the server did not apply is worse than no
# warning at all. Both maps must define EVERY code -- the lookup below is a
# direct index, so a missing entry turns a warning into a KeyError and takes
# the request down with it.
_MCP_WARNINGS = {
    PACK_IDS_OVERRIDE_AUTO: "pack_ids provided; ignoring auto_pack",
    AUTO_PACK_BELOW_THRESHOLD: (
        "auto_pack could not select a pack above the score threshold; "
        "searching all packs you can read"
    ),
    INCLUDE_UNPACKAGED_NOOP: (
        "include_unpackaged is not honoured: reads are always scoped to the "
        "packs you can read"
    ),
    PACK_IDS_OUT_OF_SCOPE: "one or more requested pack_ids are unavailable",
    AUTO_PACK_PROBE_COVERAGE: (
        "auto_pack chose from a keyword index that reported incomplete coverage; "
        "the choice may differ once the index catches up"
    ),
    AUTO_PACK_PROBE_SLOW: (
        "auto_pack content probe ran past its latency budget; the response may be "
        "slower than the documented limit"
    ),
    PACK_FAMILY_OVERRIDE_AUTO: "pack_family provided; ignoring auto_pack",
    PACK_FAMILY_EMPTY: "pack_family matched no packs you can read",
}

_CLI_WARNINGS = {
    PACK_IDS_OVERRIDE_AUTO: "warning: --pack-id provided; ignoring --auto-pack.",
    AUTO_PACK_BELOW_THRESHOLD: (
        "warning: --auto-pack could not select a pack above the score threshold; "
        "searching all packs you can read."
    ),
    INCLUDE_UNPACKAGED_NOOP: (
        "warning: --include-unpackaged is not honoured; reads are always scoped "
        "to the packs you can read."
    ),
    PACK_IDS_OUT_OF_SCOPE: "warning: one or more --pack-id values are unavailable.",
    AUTO_PACK_PROBE_COVERAGE: (
        "warning: --auto-pack chose from a keyword index that reported incomplete "
        "coverage; the choice may differ once the index catches up."
    ),
    AUTO_PACK_PROBE_SLOW: (
        "warning: --auto-pack content probe ran past its latency budget; the "
        "response may be slower than the documented limit."
    ),
    PACK_FAMILY_OVERRIDE_AUTO: "warning: --pack-family provided; ignoring --auto-pack.",
    PACK_FAMILY_EMPTY: "warning: --pack-family matched no packs you can read.",
}


def mcp_warning_text(warning: PackWarning) -> str:
    """MCP wording for a warning code (appended to ``pack_filter.warnings``)."""
    if warning.code == AUTO_PACK_FAILED:
        return f"auto_pack failed: {warning.detail}"
    if warning.code == AUTO_PACK_PROBE_FAILED:
        return f"auto_pack content probe failed: {warning.detail}; the choice can differ"
    return _MCP_WARNINGS[warning.code]


def cli_warning_text(warning: PackWarning) -> str:
    """CLI wording for a warning code (echoed to stderr)."""
    if warning.code == AUTO_PACK_FAILED:  # CLI uses raise_on_error=True, so this is unreachable
        return f"warning: auto-pack failed: {warning.detail}"
    if warning.code == AUTO_PACK_PROBE_FAILED:
        return f"warning: --auto-pack content probe failed: {warning.detail}; the choice can differ."
    return _CLI_WARNINGS[warning.code]
