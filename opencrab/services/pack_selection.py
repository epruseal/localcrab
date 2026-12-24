"""Shared pack-selection logic for the MCP, REST and CLI query paths.

All three derive the packs to search from ``resolve_packs``, and the words of their
``pack_filter`` from ``PackSelection.packs_searched``. ``auto_pack`` does not limit the
packs: the search itself chooses the pack whose results come first (#1205,
``HybridQuery.query(prefer_pack=True)``).

This module emits interface-neutral warning *codes*. Each caller maps codes to its own
wording and channel via the helper functions below (MCP and REST append to a
``pack_filter.warnings`` list; the CLI echoes to stderr).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from opencrab.observability.search_trace import observed

# #1205: what a call that does not say ``auto_pack`` gets, in MCP, REST and the CLI.
AUTO_PACK_DEFAULT = False

# Interface-neutral warning codes. Callers map these to their own wording.
PACK_IDS_OVERRIDE_AUTO = "pack_ids_override_auto"
INCLUDE_UNPACKAGED_NOOP = "include_unpackaged_noop"
# #147: one or more requested pack_ids are outside the caller's read scope.
# The wording each interface maps this to must stay generic: "no such pack"
# and "someone else's private pack" arrive here through the SAME branch and
# must stay indistinguishable in the response (#143 invariant 7).
PACK_IDS_OUT_OF_SCOPE = "pack_ids_out_of_scope"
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


@dataclass
class PackSelection:
    # #147: never None. "The caller named no pack" resolves to their whole
    # readable scope, and an empty list means "nothing readable" -- it is
    # NOT a synonym for "unfiltered". No value of this field can express
    # "search the whole store" (#143 invariant 3).
    effective_pack_ids: list[str]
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
    # #1068: True when the caller named no pack, so ``effective_pack_ids`` is the whole
    # read scope. The MCP response then gives its size, not the list.
    whole_scope: bool = False

    def packs_searched(self, chosen: list[dict[str, Any]], *, brief: bool) -> dict[str, Any]:
        """The first keys of a response's ``pack_filter``: which packs were searched.

        ``chosen`` is ``selected_packs`` of the query outcome. The choice of auto_pack does
        not limit the search (#1205). So the answer gives the scope and its size, not a list
        that reads as a filter. ``brief`` gives the same form for a call that named no pack (#1068).
        """
        if not chosen and not (brief and self.whole_scope):
            return {"pack_ids": self.effective_pack_ids}
        return {
            "pack_ids": None, "pack_count": len(self.effective_pack_ids), "scope": "all_readable",
            **({"preferred_pack": chosen[0]["pack_id"]} if chosen else {}),
        }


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
    pack_ids: list[str] | None,
    auto_pack: bool | None,
    include_unpackaged: bool,
    *,
    scope: frozenset[str],
    pack_family: str | None = None,
) -> PackSelection:
    """Resolve the packs that the MCP/REST/CLI query paths search.

    ``scope`` is the caller's readable pack set (``opencrab.pack.read_scope``)
    and is a REQUIRED keyword argument. There is no default, because a
    default would be a way to spell "unfiltered" -- the state #143
    invariant 3 requires to be unrepresentable. Every result is bounded by
    it: an explicit ``pack_ids`` is intersected with it.

    ``auto_pack`` changes no pack here (#1205). ``auto_pack_active`` tells the
    caller to pass ``prefer_pack`` to the search. None is ``AUTO_PACK_DEFAULT``.
    A caller that named packs gets those packs and auto_pack is off, with a
    warning when the caller asked for it.

    ``pack_family`` (#585) names a family of packs (see ``family_members``).
    Its members join ``pack_ids`` before the scope intersection, so the
    result equals a query that lists the same members in ``pack_ids``. A
    named family counts as an explicit choice even with no member: auto_pack
    stays off, and when nothing else is named the effective list is empty
    (search nothing), not the whole scope. An invalid value raises
    ``ValueError``; callers validate first with ``validate_pack_family`` to
    answer with their own error shape.
    """
    # Whether the CALLER named packs, kept separate from what survived the
    # intersection. Gating auto_pack on the narrowed list instead would
    # resurrect auto_pack exactly when every requested id fell outside the
    # scope -- silently answering a different question than the one asked,
    # out of packs the caller did not name.
    family = validate_pack_family(pack_family)
    requested_explicit = bool(pack_ids) or family is not None

    effective, members, warnings = narrow_to_named(scope, pack_ids, family)

    if requested_explicit and auto_pack:
        if pack_ids:
            warnings.append(PackWarning(PACK_IDS_OVERRIDE_AUTO))
        if family is not None:
            warnings.append(PackWarning(PACK_FAMILY_OVERRIDE_AUTO))
    wanted = AUTO_PACK_DEFAULT if auto_pack is None else auto_pack

    # #147: honoured nowhere anymore. Data outside every pack is outside
    # every read scope (#143 invariant 5), so this flag can only widen a
    # scope past what the principal may read. Warned on whenever it is
    # asked for -- silently ignoring it would let a caller believe legacy
    # rows were included.
    if include_unpackaged:
        warnings.append(PackWarning(INCLUDE_UNPACKAGED_NOOP))

    return PackSelection(
        effective, warnings, wanted and not requested_explicit, False, family,
        family is not None and not members,
        whole_scope=not requested_explicit,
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
    INCLUDE_UNPACKAGED_NOOP: (
        "include_unpackaged is not honoured: reads are always scoped to the "
        "packs you can read"
    ),
    PACK_IDS_OUT_OF_SCOPE: "one or more requested pack_ids are unavailable",
    PACK_FAMILY_OVERRIDE_AUTO: "pack_family provided; ignoring auto_pack",
    PACK_FAMILY_EMPTY: "pack_family matched no packs you can read",
}

_CLI_WARNINGS = {
    PACK_IDS_OVERRIDE_AUTO: "warning: --pack-id provided; ignoring --auto-pack.",
    INCLUDE_UNPACKAGED_NOOP: (
        "warning: --include-unpackaged is not honoured; reads are always scoped "
        "to the packs you can read."
    ),
    PACK_IDS_OUT_OF_SCOPE: "warning: one or more --pack-id values are unavailable.",
    PACK_FAMILY_OVERRIDE_AUTO: "warning: --pack-family provided; ignoring --auto-pack.",
    PACK_FAMILY_EMPTY: "warning: --pack-family matched no packs you can read.",
}


def mcp_warning_text(warning: PackWarning) -> str:
    """MCP wording for a warning code (appended to ``pack_filter.warnings``)."""
    return _MCP_WARNINGS[warning.code]


def cli_warning_text(warning: PackWarning) -> str:
    """CLI wording for a warning code (echoed to stderr)."""
    return _CLI_WARNINGS[warning.code]
