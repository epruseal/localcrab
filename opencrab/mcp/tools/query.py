"""Query and analysis tools: hybrid search, impact analysis, lever simulation.

See graph.py's module docstring for why ``_get_context`` is imported at
function scope inside each handler rather than at module level (required for
``patch("opencrab.mcp.tools._get_context")`` to keep taking effect).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from opencrab.common import provenance
from opencrab.common.error_name import ErrorName
from opencrab.common.json_transport import serialize_tool_result
from opencrab.grammar.manifest import SPACES
from opencrab.ontology.impact import CHANGE_TYPES, LEVER_DIRECTIONS
from opencrab.ontology.result_text import node_origin
from opencrab.services import result_caps
from opencrab.services.pack_selection import AUTO_PACK_DEFAULT
from opencrab.services.result_caps import _SOURCE_LOCATOR_VERSION
from opencrab.stores._source_integrity import _character_start, source_range_from_record

from ._registry import AccessTier, client_error_text, safe_tool_error, tool

logger = logging.getLogger(__name__)


@tool(
    "ontology_query",
    {
        "description": (
            "Search the packs that you can read with hybrid vector, BM25 and graph search, "
            "ranked by relevance. When results_truncated is true, continue from next_offset. If "
            "the response has as_of, send its known_seq, epoch and valid_window in place of "
            "valid_at and known_at. Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Natural language query."},
                "spaces": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(SPACES)},
                    "description": "Filter results and related nodes.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Result limit.",
                    "default": 10,
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Position within limit. Keep limit fixed across pages.",
                    "default": 0,
                },
                "use_bm25": {
                    "type": "boolean",
                    "description": "Include BM25 results.",
                    "default": True,
                },
                "use_fts": {
                    "type": "boolean",
                    "description": "Search document text with FTS5 if available.",
                    "default": True,
                },
                "use_rerank": {
                    "type": "boolean",
                    "description": "Rerank by RRF, BM25 and similarity.",
                    "default": True,
                },
                "pack_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Filter by pack IDs. Overrides auto_pack.",
                },
                "pack_family": {
                    # null is the same as omission (#585).
                    "type": ["string", "null"],
                    "description": "Match this ID and IDs starting with it plus '-', '.' or '_'. Omit the separator.",
                },
                "auto_pack": {
                    "type": "boolean",
                    "description": "Mix in results from the best pack. On by default without a pack filter.",
                    "default": AUTO_PACK_DEFAULT,
                },
                "include_unpackaged": {
                    "type": "boolean",
                    "description": "IGNORED. Only readable packs qualify.",
                    "default": False,
                },
                "include_pack_provenance": {
                    "type": "boolean",
                    "description": "Embed selected_packs and pack_filter in the response.",
                    "default": True,
                },
                "include_canonical_ids": {
                    "type": "boolean",
                    "description": "Attach canonical graph IDs.",
                    "default": True,
                },
                "valid_at": {
                    "type": "string",
                    "description": (
                        "Validity time (#810). A date-time needs an offset; a date uses the "
                        "time zone of each result unit. Not with valid_window."
                    ),
                },
                "known_at": {
                    "type": "string",
                    "description": (
                        "Record time with an offset (#810): what the store knew then. Not with "
                        "known_seq."
                    ),
                },
                "known_seq": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "as_of.known_seq of an earlier response. Give it with epoch (#810).",
                },
                "epoch": {
                    "type": "string",
                    "description": "as_of.epoch of an earlier response. Give it with known_seq (#810).",
                },
                "valid_window": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "object",
                        "properties": {"from": {"type": "string"}, "to": {"type": "string"}},
                        "required": ["from", "to"],
                    },
                    "description": "as_of.valid_window of an earlier response. Not with valid_at (#810).",
                },
            },
            "required": ["question"],
        },
    },
    details=(
        "Hybrid vector + BM25 + graph search with RRF reranking. "
        "A question finds the texts in its own language best, and no warning tells about the "
        "others. When the answer can be in a text of another language, ask again in that "
        "language. (#1324) "
        "A code with letters and digits also finds the texts that write it in another form: \"QX-1400\", "
        "\"QX 1400\" and \"QX1400\" are one code. A PostgreSQL source search finds only the written form. (#1332) "
        "The text of a node result is its body properties, then its other properties as "
        "name: value lines. Stored source text comes first and is not changed. (#1068) "
        "Visible source rows supply metadata. For several rows, metadata.parts lists source_id (the row id) and the values that differ "
        "in text order for up to five rows. more_parts indicates further rows. "
        "If the joined rows exceed 4000 characters, the first keyword hit comes first. "
        "With reranking off, a node hit can include the first matching source row. "
        "The dates and times that the node tells about itself are in the metadata of the "
        "result, with the property names of the pack. canonical.document_dates holds those of "
        "its document. A newer record does not rank higher for them. (#1295) "
        "A string inside a result's text, metadata, graph_context or relations is cut only "
        "when it is longer than 4000 characters; a `truncation` key with the cut "
        "paths and original lengths appears only on a result with a cut, or "
        "whose node could not be read. Identifier places (a result's "
        "node_id and canonical, graph_context anchor_id, edge_endpoints and edge, relations from_id and to_id) "
        "and object keys are not cut. A cut source result has a source locator only "
        "when its current scoped source row proves that it retains the full text. "
        "Use ontology_get_source_range to read that source by UTF-8 byte range. "
        "For multiple rows, truncation.source_locators lists up to five proven rows that do not fit in full. "
        "Pass each locator to the same tool. more_source_locators indicates further locators. "
        "When node text is cut and the node can be read, truncation.full_text_tool is "
        "ontology_get_node: with the node_id of the result it gives the properties "
        "that are stored now. "
        "full_text_unavailable appears only on a result whose text is cut, or whose node "
        "could not be read, and that names no full_text_tool. "
        "When the response would pass its size budget, "
        "results are dropped from the tail: `total` is the number of results "
        "returned, `results_truncated` is true, `omitted_results` is the number "
        "dropped, and `next_offset` resumes the same query window. If no result can be "
        "returned within the budget, the response is "
        "{\"error\": \"response_too_large\", \"message\": ...}. (#511) "
        "pack_family names a family of packs with one value: the packs you can read "
        "whose id equals it or starts with it followed by '-', '.' or '_' "
        "(\"conv\" takes \"conv-a\", not \"convx\"). Packs you cannot read never join. "
        "It is joined with pack_ids. A family with no readable pack returns empty "
        "results and a warning; it never widens to all your packs. (#585) "
        "When nothing chose a pack, pack_filter has pack_ids null, scope all_readable "
        "and pack_count, the number of packs searched. (#1068) "
        "A search step that failed adds its line to warnings, and the other steps still "
        "answer. When every search step failed, the response is {\"error\": \"search_failed\", "
        "...}: it does not mean that nothing matches, so send the request again later. (#1128) "
        "graph_context holds one stored edge of the result: the edge that led to it, or an edge "
        "to another result of this query. more_edges counts its other edges to results of this "
        "query. null means that no edge to another result was found. It does not mean that the "
        "node has no relations: read them with ontology_list_edges and node_id. A version result (vrev:) "
        "takes no part in this. (#1151) "
        "A result that is not evidence or a resource has relations: up to 5 stored relations of its "
        "node inside pack_ids and spaces. name is the name of the other node, or null. more_relations "
        "is true when there are more: ontology_list_edges with node_id lists them all. No relations key means that "
        "no relation was found there. (#1151) "
        "Results with one body take one place, and metadata.folded_duplicates.members has the "
        "others. A member without a text key has a text that is in the text of the result. (#1323) "
        "A session record without a text (LogEntry) gives its place to the stored text of the "
        "session. node_id is then the text node, the score is the one of the record, and the "
        "record is in metadata.folded_duplicates.versions. graph_context can still name the "
        "record, because its edge led to the result. (#1217) "
        "A result whose node is a Claim has metadata.status when the claim is validated, "
        "promoted or rejected. A Claim without it is a candidate. When only the source text of "
        "a claim matched, the result has no status: read the node. The status does not change "
        "the rank. (#1090) "
        "In a store with version writes, every leg returns only the versions that are "
        "valid in their period at valid_at (default: now) as the store knew them at "
        "known_at (default: now). The response then has an as_of block, and a revision "
        "result has a version block. To read the next window of the same versions, drop "
        "valid_at and known_at and give as_of.known_seq, as_of.epoch and "
        "as_of.valid_window with the new offset. An offset alone resolves new "
        "coordinates and can see versions recorded since. A store without version writes "
        "answers time arguments with version_read_unavailable. (#810)"
    ),
    argument_details={
        "use_bm25": "Include BM25 keyword results by default.",
        "use_fts": "Include FTS5 keyword results from document bodies by default when the store supports FTS5.",
        "use_rerank": "Rerank by RRF, BM25 and similarity by default.",
        "pack_ids": "Restrict retrieval to one or more pack IDs. This filter overrides auto_pack.",
        "spaces": (
            "Optional list of spaces to filter results. The relation search also stays inside "
            "these spaces (#52): to see relations between two spaces, give both."
        ),
        "limit": (
            "Maximum number of results (default 10). A query with reranking returns at most 80; "
            "a warning tells when a larger limit reaches that number. (#1148) "
            "Up to 40, a larger limit usually only adds results after the same first ones, and the "
            "selected pack stays. Above 40 the searches read more rows, and both can change. (#1485) "
            "With or without reranking, each search reads a limited number of rows, and the rows of "
            "one node give one result. A `limit:` warning tells when a search stopped there "
            "with fewer results than limit, so more can match. (#1365)"
        ),
        "offset": (
            "Position inside the window of the first `limit` results (default 0). Keep the same "
            "limit for the next page. An offset that is not less than limit gives no results and "
            "a warning, also when more results match. Only a larger limit can show them. (#1148)"
        ),
        "pack_family": (
            "Search a family of packs with one value. Members are the packs "
            "you can read whose id equals this value or starts with it "
            "followed by '-', '.' or '_' (\"conv\" takes \"conv-a\", not "
            "\"convx\"). Packs you cannot read never join. Joined with "
            "pack_ids (union). Wins over auto_pack. A family with no readable "
            "pack returns empty results and a warning; it never widens to all "
            "your packs. Null is the same as omission. Must not end with '-', "
            "'.' or '_'. (#585)"
        ),
        "auto_pack": (
            "Also search in the one pack that best fits the question, and give its results in turn "
            "with the results of all packs. The first results over all packs choose the pack, and "
            "results of other packs stay. On by default when no pack is named; false searches once "
            "and is faster. (#1205)"
        ),
        "include_unpackaged": (
            "IGNORED (#147). Reads are always scoped to the packs you can read, and data belonging to no pack is outside every scope. Passing true returns a warning, not unpackaged rows."
        ),
        "include_canonical_ids": "Resolve each result against the graph (exact lookup) and attach canonical pack_id/node_id/node_type/space/document_id, plus canonical source/relation/target for graph edges. Unresolvable ids are reported as unresolved, never substituted. The reason lookup_failed means that the read failed: the node can exist. A warnings line tells how many ids could not be read. (#1372)",
    },
    order=3,
    # #150: WRITE, not READ, despite the read-shaped name and writes=False
    # (no cross-process lock needed -- see the `writes` field docstring in
    # _registry.py). This handler INSERTs a billing_events row via
    # ctx["billing"].on_query() (see WRITE_TOOLS's docstring in
    # __init__.py), so it is not the side-effect-free read its schema
    # description implies; #150's registry test pins this.
    access=AccessTier.WRITE,
    embeds_query=True,
)
def ontology_query(
    question: str,
    spaces: list[str] | None = None,
    limit: int = 10,
    offset: int = 0,
    use_bm25: bool = True,
    use_rerank: bool = True,
    use_fts: bool = True,
    pack_ids: list[str] | None = None,
    auto_pack: bool | None = None,
    include_unpackaged: bool = False,
    include_pack_provenance: bool = True,
    include_canonical_ids: bool = True,
    pack_family: str | None = None,
    valid_at: Any = None,
    known_at: Any = None,
    known_seq: Any = None,
    epoch: Any = None,
    valid_window: Any = None,
) -> dict[str, Any]:
    """
    Run a hybrid vector + BM25 + graph query against the ontology.

    Pipeline: vector similarity → BM25 keyword → graph expansion → RRF
    reranking. Results with the same stored bodies, also in different packs, and
    versions of one session's text can be folded into one result;
    ``metadata.folded_duplicates`` keeps the others. A session record without
    a text shows the text of its session (#1217). The rules and the
    exceptions are in docs/ARCHITECTURE.md, "질의 결과의 동일 본문 접기". The
    caller's readable packs limit the results. No other access filter runs (#1083).

    With a rerank server (#663) the first results get a new order, and ``relevance`` is its score for
    a result. A ``question:`` warning names an article number (#664) or a name like "QX1400R" (#1302) of
    the question that no result has: the results are then neighbours. docs/issue-663-rerank.md.

    ``offset`` starts a page inside the fixed ``limit`` result window. Reuse the
    same query input and limit with ``next_offset`` to resume an over-budget page.

    Response size (#511): the cap cuts a string inside a result's ``text``,
    ``metadata``, ``graph_context`` or ``relations`` (and inside ``selected_packs``) only when
    it is longer than ``QUERY_FIELD_CHAR_LIMIT``. An item's ``truncation`` key
    appears only when a string was cut or the node of the item could not be read.
    Identifier places (a result's ``node_id`` and ``canonical``,
    the ``graph_context`` keys ``anchor_id``, ``edge_endpoints`` and ``edge``, the
    ``relations`` keys ``from_id`` and ``to_id``,
    ``selected_packs[i].pack_id``) and object keys are not cut.
    ``truncation.source_locator`` appears only when the ``text`` is cut and
    the text before the cut is one proven source text. Read the whole source with
    ``ontology_get_source_range(source_locator, offset_bytes, length_bytes)``.
    For multiple source rows, pass each entry of ``truncation.source_locators`` to that tool.
    The list holds up to five locators. ``more_source_locators`` indicates further locators.
    ``truncation.full_text_unavailable`` appears only on an item whose ``text``
    is cut, or whose node could not be read, and that names no ``full_text_tool``.
    ``ontology_get_node(node_id)`` is that tool when the cut part is node text
    (#1068). It is not the way to read the source text.

    Response budget (#546): ``result_caps.apply_response_budget`` gives one of
    three responses. A response within ``QUERY_RESPONSE_CHAR_BUDGET`` is not
    changed. In a version store the ``as_of`` block counts toward the budget.
    When the response is over the budget and at least one of two or more
    results fits, results are dropped from the tail: ``total`` is the number
    of results returned, and the response carries
    ``results_truncated``, ``omitted_results`` and ``next_offset``. When no
    result fits, the response is only ``{"error": "response_too_large",
    "message": ...}``. That is the case when the first result alone is over the
    budget, when an over-budget response has one result or none, and when the
    fields outside ``results`` are over it. Contract: docs/ARCHITECTURE.md,
    "질의 응답 크기 처리 (#511)".

    Parameters
    ----------
    question:
        Natural language question or keyword query.
    spaces:
        Optional list of space IDs to restrict the search.
    limit:
        Maximum number of results.
    use_bm25:
        Include BM25 keyword results (default True).
    use_rerank:
        Apply RRF + BM25 cross-score reranking, mix in the similarity to the question, place the
        Korean texts by it when the question has no Hangul (#1314), and raise the
        result whose name is nearly the question (#1292) and the ones with a rare identifier of
        it (#1322). The default is True.
    pack_ids:
        Optional list of pack_ids to scope retrieval. Takes precedence over
        auto_pack.
    auto_pack:
        When True or omitted (and no pack is named), also search in the one pack that the
        first results point to, and give the results of the two searches in
        turn (#1205). Results of the other packs stay.
    pack_family:
        Optional family name (#585). Its members are the readable packs whose
        id is the name or starts with the name and a separator; they join
        ``pack_ids``. See ``pack_selection.resolve_packs``. An invalid value
        returns ``{"error": ...}`` before any search or billing event.
    include_unpackaged:
        IGNORED (#147). Kept as an argument so existing callers do not
        break, but it is never honoured: data belonging to no pack is
        outside every read scope (#143 invariant 5), so the only thing this
        could still do is widen a scope past what the principal may read.
        Passing True adds a warning to the response instead.
    include_pack_provenance:
        Embed ``selected_packs`` and ``pack_filter`` in
        the response (default True). Set to False for the bare legacy shape.
    include_canonical_ids:
        Resolve every result against the graph with an exact ``node_id``
        lookup and attach a ``canonical`` block (plus ``graph_context.edge``
        for graph hits). Costs at most one indexed single-row lookup per
        distinct node id and declared document id in the returned page; set
        False to skip it entirely.
    valid_at, known_at, known_seq, epoch, valid_window:
        Version coordinates (#810, docs/issue-810-versioned-search.md). They
        are checked before the selection, the search and the billing event.
        The call resolves them once; every leg uses the same values. An
        error returns ``{"error": name, "detail": ...}``.

    #826: packs that leave the read scope while the query runs take their rows
    with them (``services/settled_scope.py``). ``read_scope_changed`` means that
    the scope shrank during every computation; the caller can send the query again.
    """
    from opencrab.auth import current_principal
    from opencrab.mcp.tools import _current_read_scope, _get_context
    from opencrab.services.canonical_ids import enrich as enrich_canonical
    from opencrab.services.pack_selection import (
        mcp_warning_text,
        resolve_packs,
        validate_pack_family,
    )
    from opencrab.services.settled_scope import settle
    from opencrab.versions import search as vsearch
    from opencrab.versions.coords import ReadError

    if isinstance(limit, float) and limit.is_integer():
        limit = int(limit)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return {"error": "limit must be an integer >= 1"}

    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return {"error": "offset must be an integer >= 0"}
    if not question.strip():
        return {"error": "question must have text"}

    # #585: checked before the selection and the search, so a rejected value
    # never reaches the billing event below.
    try:
        pack_family = validate_pack_family(pack_family)
    except ValueError as exc:
        return {"error": str(exc)}
    # #810 HS1 (design 13): the same place as the pack_family check.
    try:
        version_args = vsearch.normalize_args({
            "valid_at": valid_at, "known_at": known_at, "known_seq": known_seq, "epoch": epoch,
            "valid_window": valid_window,
        })
    except ReadError as exc:
        return exc.payload()

    ctx = _get_context()
    principal = current_principal()
    tenant_id = "default"

    def compute(scope: frozenset[str]) -> dict[str, Any]:
        """The answer for one read scope, or an error payload. #826: it can run again.

        A ``ReadError`` passes through, so ``settle`` sees it as an error.
        """
        # #810 HS1 (design 5.1): one resolution per computation, before the selection and the legs.
        version = vsearch.resolve(
            graph=ctx.get("graph"), docs=ctx.get("docs"), vec=ctx.get("vector"), sql=ctx.get("sql"),
            full_scope=scope, args=version_args,
        )
        vkw: dict[str, Any] = {"version": version} if version is not None else {}
        selection = resolve_packs(
            list(pack_ids) if pack_ids else None, auto_pack, include_unpackaged, scope=scope, pack_family=pack_family
        )

        try:
            outcome = ctx["hybrid"].query(
                question=question,
                spaces=spaces,
                limit=limit,
                use_bm25=use_bm25,
                use_rerank=use_rerank,
                use_fts=use_fts,
                pack_ids=selection.effective_pack_ids,
                prefer_pack=selection.auto_pack_active,
                full_scope=scope,
                canonical_ids=include_canonical_ids,
                **vkw,
            )
            results = outcome.results[offset:limit]
            result_dicts = [r.to_cap_item() for r in results]
            if include_canonical_ids:
                # .get: a context without a graph store (test doubles, degraded
                # deployments) must not turn a good query into an error.
                # #147: the FULL readable scope, not effective_pack_ids. See
                # enrich()'s docstring -- canonical identity must not change
                # depending on which packs a particular query searched.
                # #482: folded members get the same enrichment. folded_count,
                # not the metadata key, marks a fold, so a caller-written
                # "folded_duplicates" value is never touched.
                members = [
                    member
                    for result, result_dict in zip(results, result_dicts)
                    if result.folded_count
                    for member in result_dict["metadata"]["folded_duplicates"]["members"]
                ]
                unread: set[str] = set()
                enrich_canonical(
                    ctx.get("graph"), result_dicts + members, pack_ids=sorted(scope), failed=unread
                )
                if unread:
                    outcome.tell_unread(unread)
        except ReadError:
            raise
        except Exception as exc:
            logger.error("ontology_query failed: %s", exc)
            return {"error": safe_tool_error("ontology_query", exc)}
        return {"version": version, "selection": selection, "outcome": outcome,
                "results": results, "result_dicts": result_dicts}

    # #826: a pack that leaves the caller's scope during the search takes its rows with it.
    try:
        found = settle(lambda: _current_read_scope(ctx), compute)
    except ReadError as exc:
        return exc.payload()
    if "error" in found:
        return found
    version, selection, outcome = found["version"], found["selection"], found["outcome"]
    results, result_dicts = found["results"], found["result_dicts"]

    auto_pack = selection.auto_pack_active
    pack_filter_warnings = [mcp_warning_text(w) for w in selection.warnings]

    try:
        # This is a store write (billing_events INSERT), but ontology_query stays
        # writes=False. NOT because the insert is idempotent (issue #105: it
        # isn't -- BillingHooks.emit mints a fresh UUID per call, so
        # UNIQUE(event_id) + INSERT OR IGNORE / ON CONFLICT DO NOTHING only
        # dedupes a literal double-send, never resurrects a failed one), and
        # NOT because losing this event would be an acceptable performance
        # trade (protecting it IS the correctness goal #105 exists for).
        # writes=False is safe here because billing_events lives in its own
        # SQLite file (issue #105: opencrab.billing.hooks module docstring +
        # opencrab.stores.factory.make_billing_sql_store) separate from the
        # write.lock'd tables' file -- a billing insert here never contends
        # with an unrelated writer no matter how long that writer holds
        # write.lock, so forcing writes=True would only cost every query --
        # a high-frequency, read-shaped path -- lock contention for no
        # correctness gain. Decided in #65's review against #68 (E-4 lock
        # ownership map); see `writes` field docstring in
        # _registry.py#tool for the general rule.
        billing_result = ctx["billing"].on_query(tenant_id, principal.user_id, question)
        if not billing_result.get("ok"):
            # #105: emit() is fire-and-forget by design and never raises, but a
            # failed persist must not vanish with only BillingHooks' own internal
            # log line -- surface it here too. Does not fail the query: the
            # query already succeeded above.
            logger.warning(
                "on_query billing event failed to persist (tenant=%s, subject=%s): %s",
                tenant_id, principal.user_id, billing_result.get("error_summary", "billing_write_failed"),
            )
        # #511: cut long strings after the enrichment, so a folded member
        # keeps its canonical block and identifier places stay whole.
        result_dicts = [
            result_caps.cap_query_item(
                result_dict,
                limit=result_caps.QUERY_FIELD_CHAR_LIMIT,
                folded=bool(result.folded_count),
            )
            for result, result_dict in zip(results, result_dicts)
        ]
        response: dict[str, Any] = {
            "question": question,
            "spaces_filter": spaces,
            "subject_id": principal.user_id,
            "tenant_id": tenant_id,
            "pipeline": {"bm25": use_bm25, "rerank": use_rerank, "fts": use_fts},
            "total": len(results),
            "results": result_dicts,
        }
        # 질의의 경고는 spaces 필터 밖의 것(BM25 커버리지, 지연)도 싣는다. 내용에 맞는 이름은
        # `warnings`이고, 기존 소비자를 위해 질의의 경고는 옛 키에도 남긴다(#667).
        if warnings := [*outcome.warnings, *result_caps.window_warnings(offset, limit)]:
            response["spaces_filter_warnings"] = warnings
            response["warnings"] = list(warnings)
        # #1299: the reason for an empty answer stays when the caller leaves pack_filter out.
        if pack_filter_warnings:
            response["warnings"] = [*pack_filter_warnings, *warnings]
        if include_pack_provenance:
            response["selected_packs"] = [
                result_caps.cap_selected_pack(
                    pack, limit=result_caps.QUERY_FIELD_CHAR_LIMIT
                )
                for pack in outcome.selected_packs
            ]
            response["pack_filter"] = {
                # #1068: a call that named no pack did not ask for the list of all packs.
                **selection.packs_searched(outcome.selected_packs, brief=True),
                "auto_pack": bool(auto_pack),
                "include_unpackaged": selection.include_unpackaged_effective,
            }
            if selection.pack_family is not None:
                response["pack_filter"]["pack_family"] = selection.pack_family
            if pack_filter_warnings:
                response["pack_filter"]["warnings"] = pack_filter_warnings
        # #511: drop results from the tail when the response is over budget.
        # #810 HS1 (design 8.1): a version store reserves the as_of block first.
        return result_caps.apply_response_budget(
            response, budget=result_caps.QUERY_RESPONSE_CHAR_BUDGET, offset=offset,
            **({"reserve": ("as_of", version.as_of(), version.always_as_of())} if version is not None else {}),
        )
    except ReadError as exc:
        return exc.payload()
    except Exception as exc:
        logger.error("ontology_query failed: %s", exc)
        return {"error": safe_tool_error("ontology_query", exc)}


@tool(
    "ontology_impact",
    {
        "description": (
            "Analyse the I1–I7 impact of a change to a node: affected neighbours, spaces and "
            "impact categories. The lists are capped. Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node_id": {"type": "string", "description": "ID of the node being changed."},
                "change_type": {
                    "type": "string",
                    "enum": list(CHANGE_TYPES),
                    "description": "Type of change (default update).",
                    "default": "update",
                },
            },
            "required": ["node_id"],
        },
    },
    details=(
        "Analyse the I1–I7 impact of a change to a node. found is false when no node that "
        "you can read has this id; then there are no impacts. "
        "affected_nodes lists at most 20 "
        "neighbours; affected_nodes_truncated is true when more exist: read all the edges with "
        "ontology_list_edges and node_id. affected_spaces and "
        "the triggered impacts come from the first 50 neighbours, so a space can come from "
        "a neighbour that is not listed; affected_spaces_truncated is true when more than "
        "50 exist. graph_error means that the graph could not be read, so empty lists do "
        "not mean that nothing is affected; found is null when the node itself could not "
        "be read."
    ),
    order=7,
    access=AccessTier.READ,
)
def ontology_impact(
    node_id: str,
    change_type: str = "update",
) -> dict[str, Any]:
    """
    Analyse the impact of a change to a specific node.

    Returns which impact categories (I1–I7) are triggered,
    which neighbouring nodes are affected, and a human-readable summary.

    Parameters
    ----------
    node_id:
        ID of the node being changed.
    change_type:
        Nature of the change, one of ``CHANGE_TYPES``. None and an empty text mean the default.
    """
    from opencrab.mcp.tools import _current_read_scope, _get_context
    from opencrab.services.settled_scope import settle
    from opencrab.versions.coords import ReadError

    ctx = _get_context()
    try:
        # #1072: several reads without a lock, so a pack can leave the scope between them.
        return settle(lambda: _current_read_scope(ctx), lambda scope: ctx["impact"].analyse(
            node_id=node_id, change_type=change_type or "update", pack_ids=sorted(scope),
        )).to_dict()
    except ReadError as exc:
        return exc.payload()
    except Exception as exc:
        logger.error("ontology_impact failed: %s", exc)
        return {"error": safe_tool_error("ontology_impact", exc)}


@tool(
    "ontology_lever_simulate",
    {
        "description": (
            "Simulate which outcomes and concepts change when a lever moves. The lists are "
            "capped. Details: tool_search."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "lever_id": {"type": "string", "description": "ID of the Lever node."},
                "direction": {
                    "type": "string",
                    "enum": list(LEVER_DIRECTIONS),
                    "description": "Direction of the lever movement.",
                },
                "magnitude": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 1,
                    "description": "Strength of the lever movement (0.0–1.0).",
                },
            },
            "required": ["lever_id", "direction", "magnitude"],
        },
    },
    details=(
        "Simulate downstream outcome changes from a lever movement. found is false when no "
        "node that you can read has this id. is_lever is false when the node is not a "
        "lever; node_type tells what it is. Both have no prediction. predicted_delta "
        "multiplies magnitude by a fixed factor of the direction and one of the relation "
        "(raises 1, lowers -1, optimizes 0.8, stabilizes 0): it gives a direction and a "
        "relative size, not a measured value. name is null when a node has no name, title or label. "
        "affected_outcomes lists the outcomes that the lever affects in a direction that is "
        "not known, so they have no predicted_delta. Lists at most 20 outcome "
        "relations, 20 affected outcomes and 10 concepts, ordered by relation and node id; "
        "predicted_outcome_changes_truncated, affected_outcomes_truncated and "
        "affected_concepts_truncated are true when "
        "more exist. graph_error means that the graph could not be read; found is null when "
        "the lever itself could not be read. An item has the method and the evidence_ids that its "
        "edge gives. basis_missing names those that the edge does not give, so that prediction "
        "has no stated basis."
    ),
    order=8,
    access=AccessTier.READ,
)
def ontology_lever_simulate(
    lever_id: str,
    direction: str,
    magnitude: float,
) -> dict[str, Any]:
    """
    Simulate the downstream effects of moving a lever.

    Predicts changes to connected Outcome nodes and affected Concepts
    based on the current graph structure.

    Parameters
    ----------
    lever_id:
        ID of the Lever node.
    direction:
        One of ``LEVER_DIRECTIONS``.
    magnitude:
        Strength of the lever movement (0.0–1.0).
    """
    from opencrab.mcp.tools import _current_read_scope, _get_context
    from opencrab.services.settled_scope import settle
    from opencrab.versions.coords import ReadError

    ctx = _get_context()
    try:
        # #1072: see ontology_impact.
        return settle(lambda: _current_read_scope(ctx), lambda scope: ctx["impact"].lever_simulate(
            lever_id=lever_id, direction=direction, magnitude=float(magnitude), pack_ids=sorted(scope),
        ))
    except ReadError as exc:
        return exc.payload()
    except ValueError as exc:
        return {"error": client_error_text("ontology_lever_simulate", exc)}
    except Exception as exc:
        logger.error("ontology_lever_simulate failed: %s", exc)
        return {"error": safe_tool_error("ontology_lever_simulate", exc)}


_RANGE_INVALID_LOCATOR = {"error": ErrorName("invalid_source_locator")}
_RANGE_NOT_FOUND = {"error": ErrorName("source_not_found")}
_RANGE_UNAVAILABLE = {"error": ErrorName("full_text_unavailable")}
_RANGE_INVALID = {"error": ErrorName("invalid_source_range")}


def _strict_utf8(value: Any) -> bytes | None:
    if not isinstance(value, str):
        return None
    try:
        return value.encode("utf-8", "strict")
    except UnicodeEncodeError:
        return None


def _valid_locator(locator: Any) -> dict[str, str] | None:
    """Validate locator fields without MCP's surrogate-replacement helper."""
    if not isinstance(locator, Mapping) or set(locator) != {
        "version", "source_id", "pack_id", "source_digest"
    }:
        return None
    values = {key: locator[key] for key in locator}
    if values["version"] != _SOURCE_LOCATOR_VERSION:
        return None
    if any(_strict_utf8(value) is None for value in values.values()):
        return None
    try:
        wire = serialize_tool_result({"source_locator": values})
        if json.loads(wire) != {"source_locator": values}:
            return None
    except (TypeError, ValueError, UnicodeError):
        return None
    return values


_RANGE_TOO_LARGE_MESSAGE = (
    "The range response is larger than the response budget. "
    "Lower length_bytes and call again with the same offset_bytes."
)


def _range_response(value: dict[str, Any]) -> dict[str, Any]:
    if result_caps._wire_length(value) > result_caps.QUERY_RESPONSE_CHAR_BUDGET:
        return {"error": ErrorName("response_too_large"), "message": _RANGE_TOO_LARGE_MESSAGE}
    return value


def _aligned_range(record: Any, offset: int, length: int) -> tuple[int, int]:
    """The offset and the length with both ends moved back to the start of their characters (#1274).

    An empty range, or a start after the text, gets the same error as the range that the caller sent.
    """
    raw = _strict_utf8(record.get("text")) if isinstance(record, Mapping) else None
    if raw is None:
        return offset, length
    start = _character_start(raw, offset)
    return start, _character_start(raw, min(offset + length, len(raw))) - start


def _node_origin(ctx: Mapping[str, Any], source_id: str, node_id: Any, pack_id: str) -> dict[str, Any] | None:
    """The origin on the node of a source row that tells no address (#1120, #1149).

    It is the node that a query result of this row has as its ``node_id``.
    """
    from opencrab.versions import read, search

    try:
        found = read.node_of_source(source_id, [pack_id], graph=ctx.get("graph"), docs=ctx.get("docs"),
                                    vec=ctx.get("vector"), sql=ctx.get("sql"))
        if found is None:
            owner = node_id if isinstance(node_id, str) and node_id and not search.is_revision(node_id) else source_id
            node = ctx["graph"].get_node_by_id_scoped(owner, [pack_id])
            if not node and owner != source_id:
                owner = source_id
                node = ctx["graph"].get_node_by_id_scoped(owner, [pack_id])
            found = (owner, node) if node else None
    except Exception as exc:  # The origin must not stop the read of the text.
        logger.warning("Node read for the origin of a source range failed: %s", type(exc).__name__)
        return None
    if found is None or found[1].get("property_decode_error"):
        return None
    return node_origin(*found, pack_id)


@tool(
    "ontology_get_source_range",
    {
        "description": (
            "Read a UTF-8 byte range from an exact scoped source locator. "
            "The tool rounds both ends down to character boundaries."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_locator": {
                    "type": "object",
                    "properties": {
                        "version": {
                            "type": "string",
                            "const": _SOURCE_LOCATOR_VERSION,
                        },
                        "source_id": {"type": "string"},
                        "pack_id": {"type": "string"},
                        "source_digest": {"type": "string"},
                    },
                    "required": [
                        "version",
                        "source_id",
                        "pack_id",
                        "source_digest",
                    ],
                    "additionalProperties": False,
                },
                "offset_bytes": {"type": "integer", "minimum": 0},
                "length_bytes": {"type": "integer", "minimum": 1},
            },
            "required": ["source_locator", "offset_bytes", "length_bytes"],
        },
    },
    order=20,
    access=AccessTier.READ,
)
def ontology_get_source_range(
    source_locator: Any,
    offset_bytes: Any,
    length_bytes: Any,
) -> dict[str, Any]:
    """Read one valid UTF-8 byte range from the current exact source row.

    Only this tool rounds the requested start and exclusive end down.
    ``opencrab versions verify`` still checks the exact range.

    It returns one of: a range (``source_id``, ``offset_bytes``,
    ``length_bytes``, ``total_bytes``, ``source_digest``, ``text`` and
    ``next_offset_bytes`` when more bytes follow, ``provenance`` when the source tells one), or an error object whose
    ``error`` is ``invalid_source_locator``, ``invalid_source_range``,
    ``source_not_found``, ``full_text_unavailable``, ``stale_source_locator``
    or ``response_too_large``. An ``invalid_source_range`` about the text also has
    ``message`` and ``total_bytes``, and for a text that is not empty the nearest
    ``offset_bytes`` and ``length_bytes`` on character boundaries. That range can still be larger than the response budget.
    """
    from opencrab.mcp.tools import _current_read_scope, _get_context

    locator = _valid_locator(source_locator)
    if locator is None:
        return dict(_RANGE_INVALID_LOCATOR)
    if (
        isinstance(offset_bytes, bool)
        or not isinstance(offset_bytes, int)
        or offset_bytes < 0
        or isinstance(length_bytes, bool)
        or not isinstance(length_bytes, int)
        or length_bytes <= 0
    ):
        return dict(_RANGE_INVALID)

    ctx = _get_context()
    reader = getattr(ctx.get("docs"), "get_source_scoped_exact", None)
    if not callable(reader):
        return dict(_RANGE_UNAVAILABLE)
    scope = _current_read_scope(ctx)
    try:
        record = reader(locator["source_id"], sorted(scope))
    except Exception:  # Store errors must not disclose source identifiers.
        logger.exception("exact source range lookup failed")
        return dict(_RANGE_NOT_FOUND)
    offset_bytes, length_bytes = _aligned_range(record, offset_bytes, length_bytes)
    response = source_range_from_record(record, locator, scope, offset_bytes, length_bytes)
    if "error" in response:
        return response
    # #1092: the same shape as ``metadata.provenance`` of a query result.
    source_id, pack_id = locator["source_id"], locator["pack_id"]
    origin = provenance.read(record["metadata"], pack_id, source_id)
    if not provenance.tells_address([origin]):
        node = _node_origin(ctx, source_id, record["metadata"].get("node_id"), pack_id)
        origin = provenance.with_node([origin], node)
    if origin and "error" not in _range_response({**response, provenance.KEY: origin}):
        response[provenance.KEY] = origin  # An origin larger than the budget must not stop the read of the text.
    return _range_response(response)
