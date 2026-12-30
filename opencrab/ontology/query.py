"""
Hybrid Query Engine.

Combines vector similarity search with graph traversal
to answer natural language questions about the ontology.

Query pipeline:
  1. Embed the question and perform a vector similarity search.
  2. Extract node IDs from the top vector hits.
  3. Use those IDs as anchors for a graph neighbourhood expansion.
  4. Merge, deduplicate, and rank results.
  5. Return a unified result list.
"""

from __future__ import annotations

import ctypes
import dataclasses
import functools
import itertools
import logging
import math
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import chain, zip_longest
from typing import Any

from opencrab.common import provenance as _provenance
from opencrab.common.pack_anchor import without_fork_source
from opencrab.common.pack_tags import canonicalize_pack_alias
from opencrab.grammar.manifest import SPACES, node_space
from opencrab.observability.db_errors import redacted_chain_text
from opencrab.observability.error_origin import type_or_action
from opencrab.observability.search_trace import observed, span
from opencrab.ontology import article_refs as _article_refs
from opencrab.ontology import bm25 as _bm25_mod
from opencrab.ontology import claim_status as _claim_status
from opencrab.ontology import leg_failure as _leg_failure
from opencrab.ontology import result_text as _result_text
from opencrab.ontology.builder import node_vector_metadata
from opencrab.ontology.code_spell import as_asked
from opencrab.ontology.impact import node_name
from opencrab.ontology.leg_failure import LegFailedError
from opencrab.ontology.pack_provenance import in_pack_scope, scope_pack_id
from opencrab.ontology.rerank_server import RerankFailedError, RerankServer
from opencrab.ontology.reranker import (
    _RRF_K,
    by_similarity,
    mix_similarity,
    raise_named,
    raise_sure,
)
from opencrab.ontology.text_cues import QUERY_MULTIHOP_CUES as _MULTIHOP_QUERY_CUES
from opencrab.ontology.text_cues import (
    RARE_NAME,
    SURE_NAME_HITS,
    SURE_NAMES,
    WordCounts,
    WordHits,
    found_cues,
    join_jamo,
    name_finder,
    query_terms,
    tokenize,
)
from opencrab.ontology.text_cues import RELATION_CUES as _RELATION_QUERY_CUES
from opencrab.pack.fork_remap import DERIVABLE_SOURCE_TYPES, derive_text_id, text_id_source
from opencrab.pack.write_gate import public_properties
from opencrab.services.result_caps import CUT_PROOFS, QUERY_FIELD_CHAR_LIMIT, ROW_DOCUMENT_ID
from opencrab.stores import _prepared_embeddings
from opencrab.stores._graph_protocol import GraphStoreExtended
from opencrab.stores._source_integrity import PackScope, validate_source_row_payload
from opencrab.stores._vector_base import InvalidEmbeddingError
from opencrab.stores.resilient_embedding import fallback_trace
from opencrab.versions.coords import ReadError
from opencrab.versions.search import DEGRADED_WARNING as _VERSION_DEGRADED_WARNING
from opencrab.versions.search import PREFIX as _REVISION_PREFIX
from opencrab.versions.search import VersionEpochMismatchError, is_revision

logger = logging.getLogger(__name__)

# #709: the local fallback model embeds a text slightly differently from the
# remote embedding server, so vector scores and close ranks can change. The text
# names no endpoint and no error detail.
_EMBED_FALLBACK_WARNING = (
    "embedding: the local fallback model embedded this question, so vector "
    "scores and close ranks can differ slightly from the primary embedding server"
)

_IN_PREFERRED_PACK = "in the preferred pack: "
# #1205: this many first results choose the pack of ``prefer_pack``.
_VOTERS = 10
_KEPT_PER_RESULT = 4  # A query with reranking keeps so many ranked results for each asked one.
# #1485: A query for up to so many results searches as far as one for ``_VOTERS``, which keeps this many.
# So a larger ``limit`` keeps the first results. Above it each search reads the most rows that it may.
_SAME_SEARCH = _KEPT_PER_RESULT * _VOTERS
_PREFERRED_PACK_FAILED = (
    "auto_pack: the search in the preferred pack failed, so the results are in the order of all packs"
)

# #663: the rerank server reads the first results and the start of each text. The answer keeps the whole text.
_MODEL_READS = 20
_MODEL_CHARS = 1000
_MODEL_FAILED = "rerank: the rerank server gave no scores, so the results are in the order without it"
_LOW_RELEVANCE = (
    "rerank: the relevance of every result is below RERANK_MIN_RELEVANCE; the searched packs may not have an answer"
)
_REFERENCE_MISSING = "question: no returned result contains {}; the searched packs may not have it"
_REFERENCE_NOT_SEARCHED = "question: the search did not look for {}; use a larger limit or ask for fewer articles at a time"
_ARTICLE_HITS = 20  # The ``limit`` of such a search. Many texts can cite the number of the article.
_ARTICLE_SEARCHES = 10  # One question looks for so many articles at most (#1458).
_REFERENCES_NAMED = 5  # The line names so many numbers. It goes into the budget of the answer.

# Edge-type weights for graph expansion scoring
_EDGE_WEIGHTS: dict[str, float] = {
    "SUPPORTS": 0.7,
    "DEPENDS_ON": 0.7,
    "RELATED_TO": 0.6,
    "CONTAINS": 0.65,
    "INFLUENCES": 0.65,
    # #1221: each says more than RELATED_TO. PART_OF is CONTAINS in the other direction.
    "PART_OF": 0.65,
    "SUBCLASS_OF": 0.65,
    "CONTRADICTS": 0.5,
}
_DEFAULT_EDGE_SCORE: float = 0.5
# #1151: a result shows this many relations of its node, but not when the node is a source.
_RELATIONS_SHOWN = 5
_SOURCE_SPACES = frozenset({"evidence", "resource"})
_BM25_NODE_LIMIT = int(os.getenv("OPENCRAB_BM25_NODE_LIMIT", "50000"))

# #506: OPENCRAB_BM25_CHAR_BUDGET ends the window once the running stored length
# of the kept nodes reaches it. OPENCRAB_BM25_MAX_NODE_CHARS cuts the text that
# is tokenised for each node. A value of 0 or less turns the rule off. Both are
# read per build (docs/issue-506-bm25-memory.md).
_BM25_MAX_NODE_CHARS_DEFAULT = _bm25_mod._MAX_NODE_CHARS_DEFAULT
_BM25_CHAR_BUDGET_DEFAULT = 200_000_000

# #506: after a build the worker waits this many times the build's duration
# before the next one, so a write burst cannot keep it rebuilding back to back.
_BM25_REST_FACTOR = 2.0


def _bm25_window_limits() -> tuple[int | None, int | None]:
    """Return ``(char_budget, max_text_chars)``; ``None`` means the rule is off."""
    budget = int(
        os.getenv("OPENCRAB_BM25_CHAR_BUDGET", str(_BM25_CHAR_BUDGET_DEFAULT))
    )
    return (budget if budget > 0 else None, _bm25_mod.max_text_chars_setting())


_libc: Any = None


def _return_freed_memory() -> None:
    """Ask glibc to give freed heap pages back to the OS (#506).

    A rebuild frees the superseded index, but glibc keeps the pages in its
    arenas and the resident size stays at the rebuild's peak. This call only
    returns memory that is already free. It is a no-op without ``malloc_trim``.
    """
    global _libc
    try:
        if _libc is None:
            libc = ctypes.CDLL("libc.so.6")
            libc.malloc_trim.argtypes = [ctypes.c_size_t]
            libc.malloc_trim.restype = ctypes.c_int
            _libc = libc
        _libc.malloc_trim(0)
    except (OSError, AttributeError):
        pass

# Lazily imported Phase 4 modules to avoid circular deps at module load
_BM25Index: Any = None
_Reranker: Any = None


def _get_bm25():
    global _BM25Index
    if _BM25Index is None:
        from opencrab.ontology.bm25 import BM25Index
        _BM25Index = BM25Index
    return _BM25Index


def _get_reranker():
    global _Reranker
    if _Reranker is None:
        from opencrab.ontology.reranker import Reranker
        _Reranker = Reranker
    return _Reranker


@dataclass
class QueryResult:
    """A single result item from a hybrid query."""

    source: str          # "vector", "graph", or "hybrid"
    node_id: str | None
    score: float
    text: str | None
    metadata: dict[str, Any] = field(default_factory=dict)
    graph_context: dict[str, Any] | None = None
    # #61: the pre-normalization score as the store returned it, kept so a
    # caller comparing results from different query() calls (rerank on vs.
    # off) can tell a normalized 0.0-1.0 score from a leg's native scale.
    # None for a reranked result -- the reranker does not preserve a single
    # per-leg raw score once it has cross-encoded every candidate together.
    raw_score: float | None = None
    # #482: the number of results folded into this one (see
    # docs/ARCHITECTURE.md, "질의 결과의 동일 본문 접기"). Not in to_dict():
    # the serialized form carries the fold in metadata["folded_duplicates"]
    # and keeps its top-level keys. Callers use this field to tell a fold
    # block from a caller-written metadata key of the same name.
    folded_count: int = 0
    # Private evidence is kept outside public metadata. It crosses the query
    # pipeline only through ``to_cap_item`` and never through ``to_dict``.
    provenance: dict[str, str] | None = field(default=None, repr=False)
    cut_proofs: list[dict[str, str] | None] = field(default_factory=list, repr=False)
    # The node could not be read, so ``text`` does not have its content.
    node_unread: bool = field(default=False, repr=False)
    folded_members: list[QueryResult] = field(default_factory=list, repr=False)
    source_id: str | None = field(default=None, repr=False)
    # #1068: ontology_get_node returns what a cut of ``text`` takes away.
    node_has_rest: bool = field(default=False, repr=False)
    # #1150, #1357: the first visible row can name a document that the other rows do not share.
    row_document_id: Any = field(default=None, repr=False)
    # #810 HS1: the version block of a revision result (design 8.2) and the arrival
    # interpretations of a node that a revision anchor reached (design 6.5). Both stay
    # None outside a version store, and to_dict() then has the same keys as before.
    version: dict[str, Any] | None = None
    arrivals: list[dict[str, Any]] | None = None
    # #663: the score of the rerank server for this question and this text. Servers use different ranges.
    # None, and no key in to_dict(), when no model read the result.
    relevance: float | None = None
    # #1151: the stored relations of the node (``_add_relations``). None, and no key in to_dict(), without one.
    relations: list[dict[str, Any]] | None = None
    more_relations: bool = False
    # #1323: the result that this one is folded into shows this ``text``, so an answer does not give it
    # again. The object keeps it, because the article check (#664) reads it.
    text_repeated: bool = field(default=False, repr=False)

    def to_dict(self) -> dict[str, Any]:
        out = {
            "source": self.source,
            "node_id": self.node_id,
            "score": self.score,
            "text": self.text,
            "metadata": self.metadata,
            "graph_context": self.graph_context,
            "raw_score": self.raw_score,
        }
        if self.text_repeated:
            del out["text"]
        if self.version is not None:
            out["version"] = self.version
        if self.arrivals is not None:
            out["arrivals"] = self.arrivals
        if self.relevance is not None:
            out["relevance"] = self.relevance
        if self.relations:
            out["relations"] = self.relations
        if self.more_relations:
            out["more_relations"] = True
        return out

    def to_cap_item(self) -> dict[str, Any]:
        """Build the private item consumed by the result cap.

        No transport caller may serialize this value before ``cap_query_item``
        removes its reserved fields.
        """
        item = self.to_dict()
        if self.folded_members:
            metadata = dict(item["metadata"])
            block = dict(metadata.get(_FOLD_METADATA_KEY) or {})
            block["members"] = [member.to_cap_item() for member in self.folded_members]
            metadata[_FOLD_METADATA_KEY] = block
            item["metadata"] = metadata
        if self.row_document_id:
            item[ROW_DOCUMENT_ID] = self.row_document_id
        if self.text_repeated:
            return item  # The rest tells about the text.
        if self.provenance is not None:
            item[_PRIVATE_PROVENANCE] = dict(self.provenance)
        if self.cut_proofs:
            item[CUT_PROOFS] = self.cut_proofs
        if self.node_unread:
            item[_PRIVATE_NODE_UNREAD] = True
        if self.node_has_rest:
            item[_PRIVATE_NODE_HAS_REST] = True
        return item


def _repeats(member: QueryResult, home: QueryResult) -> bool:
    """Tell if the answer shows the text of ``member`` in ``home``, the result that it is folded into (#1323).

    The lines must be whole, because "pressure: 10" is a part of "pressure: 100" and says another thing.
    When the answer cuts the text of ``member``, ``home`` must tell where the rest is. A node that could not
    be read has an empty text.
    """
    if not member.text or not home.text:
        return False
    at = f"\n{home.text}\n".find(f"\n{member.text}\n")
    if at < 0 or at + min(len(member.text), QUERY_FIELD_CHAR_LIMIT) > QUERY_FIELD_CHAR_LIMIT:
        return False
    readable = home.node_has_rest or home.provenance is not None
    readable = readable or (bool(home.cut_proofs) and None not in home.cut_proofs)
    return readable or len(member.text) <= QUERY_FIELD_CHAR_LIMIT


@dataclass
class QueryOutcome:
    """Return value of :meth:`HybridQuery.query`.

    #51: warnings must travel in the return value, not instance state —
    ``HybridQuery`` is a process-lifetime singleton (see ``_get_context()``)
    served from a threadpool (sync MCP/HTTP handlers), so an instance
    attribute like the old ``self._last_warnings`` is shared and clobbered
    across concurrent requests (same defect class as ``PackSelection``
    in pack_selection.py was built to avoid — a local list returned per call).

    Delegates ``__iter__``/``__len__``/``__getitem__`` to ``results`` so
    existing call sites that treat the return value as ``list[QueryResult]``
    (``for r in results``, ``len(results)``, ``results[0]``) keep working
    unchanged; only code that wants the warnings needs to know
    about this type.
    """

    results: list[QueryResult]
    warnings: list[str] = field(default_factory=list)
    # #1205: the pack that ``prefer_pack`` chose, as ``{"pack_id", "score"}``, or nothing.
    selected_packs: list[dict[str, Any]] = field(default_factory=list)
    # #1372: the ids whose node or source row could not be read, and the ones that another line tells already.
    _unread: set[str] = field(default_factory=set, init=False, repr=False)
    _told: set[str] = field(default_factory=set, repr=False)

    def tell_unread(self, ids: Collection[str]) -> None:
        """Tell in one line of ``warnings`` how many ids could not be read. An entry can add its own reads."""
        old = _leg_failure.rows_unread(len(self._unread))
        self._unread |= set(ids) - self._told
        if self._unread:
            self.warnings[:] = [*(line for line in self.warnings if line != old), _leg_failure.rows_unread(len(self._unread))]

    def __iter__(self):
        return iter(self.results)

    def __len__(self) -> int:
        return len(self.results)

    def __getitem__(self, idx):
        return self.results[idx]


@dataclass(frozen=True)
class _QueryProfile:
    """Adaptive retrieval settings for the current question."""

    vector_limit: int
    bm25_limit: int
    graph_limit: int
    graph_depth: int
    anchor_limit: int
    rerank_limit: int
    max_expand_anchors: int

@dataclass(frozen=True)
class ProbeResult:
    """Fingerprint probe result for one BM25 build candidate."""

    fingerprint: tuple[int, str] | None
    total_rows: int | None
    failed: bool


@dataclass(frozen=True)
class Observation:
    """Rows and coverage data for one BM25 build candidate."""

    probe: ProbeResult
    nodes: list[dict[str, Any]]
    covered_pack_ids: frozenset[str]
    indexed_rows: int
    max_text_chars: int | None = None


@dataclass(frozen=True)
class Bm25CacheState:
    """One immutable BM25 index and its coverage observation."""

    index: Any
    probe_fingerprint: tuple[int, str] | None
    indexed_rows: int
    total_rows: int | None
    covered_pack_ids: frozenset[str]
    generation: int
    # #541 design 4.8: the epoch read before the observation behind this
    # state. None keeps the pre-#541 skip rule (states built by tests).
    observed_epoch: int | None = None



# These constants set the vector request size (#53). The profile clamps
# ``vector_limit`` to the maximum. The request reads the same constant, so the
# profile clamp and the request clamp share one value. An overfetch (post
# filter or error fallback) multiplies once and stays bounded. PG has
# no clamp of its own, so these two caps are the only ones.
_VECTOR_LIMIT_MAX = 80
_VECTOR_OVERFETCH = 4
_VECTOR_FETCH_MAX = _VECTOR_LIMIT_MAX * _VECTOR_OVERFETCH
MAX_GRAPH_DEPTH = 4


def _memory_exclusion(version: Any) -> dict[str, Any]:
    """#810 HS1: the memory BM25 index drops revision hits before the cut in a version store."""
    return {"exclude_prefix": _REVISION_PREFIX} if version is not None else {}


def _degraded(version: Any) -> list[str]:
    """#810 HS1 (H-04a): the leg degraded warning when the scope has versions."""
    return [_VERSION_DEGRADED_WARNING] if version is not None and version.present else []


# A step never takes these for its own failure (#147 3.4(c), #810): they end the query.
_ENDS_THE_QUERY = (MemoryError, RecursionError, VersionEpochMismatchError)


def _merge_keys(version: Any, hits: list[dict[str, Any]]) -> Any:
    """#810 HS1 (design 7.1): the merge key function of one leg result.

    A missing or non-text node id falls back to the source id. In a
    version store a revision source row maps to its revision id through
    ``content_sources``, and any other row whose metadata ``node_id`` has a
    reserved prefix keeps its own row id.
    """
    content = version.content_ids(h.get("source_id") for h in hits) if version is not None else {}

    def key(hit: dict[str, Any]) -> Any:
        row, name = hit.get("source_id"), hit.get("node_id")
        if not isinstance(name, str) or not name:
            name = row
        return version.merge_key(row, name, content) if version is not None else name

    return key


def _vector_row_node(version: Any, rows: list[dict[str, Any]]) -> Callable[[dict[str, Any]], str | None]:
    """The node id that a row of the vector store stands for, for the rows of one read."""
    key = _merge_keys(version, [{"source_id": row.get("id")} for row in rows] if version is not None else [])

    def node_of(row: dict[str, Any]) -> str | None:
        node_id = (row.get("metadata") or {}).get("node_id")
        return key({"source_id": row.get("id"), "node_id": node_id})

    return node_of


def _vector_request_size(limit: int, *, overfetch: bool) -> int:
    base = min(limit, _VECTOR_LIMIT_MAX)
    if not overfetch:
        return base
    # Because base is at most _VECTOR_LIMIT_MAX, the product stays within
    # _VECTOR_FETCH_MAX.
    return max(base * _VECTOR_OVERFETCH, 20)


def _profile_for_query(question: str, limit: int, graph_depth: int) -> _QueryProfile:
    """Use higher recall for relationship and multi-hop questions."""
    relation_intent = bool(found_cues(question, _RELATION_QUERY_CUES))
    multihop_intent = bool(found_cues(question, _MULTIHOP_QUERY_CUES))
    depth = min(graph_depth, MAX_GRAPH_DEPTH)
    if relation_intent:
        depth = max(depth, 2)
    if multihop_intent:
        depth = max(depth, 3)

    multiplier = 8 if relation_intent or multihop_intent else 4
    return _QueryProfile(
        vector_limit=min(max(limit * multiplier, 24), _VECTOR_LIMIT_MAX),
        bm25_limit=min(max(limit * (multiplier + 2), 40), 180),
        graph_limit=min(max(limit * (multiplier + 2), 50), 220),
        graph_depth=depth,
        anchor_limit=12 if relation_intent or multihop_intent else 6,
        rerank_limit=min(max(limit * _KEPT_PER_RESULT, 20), 80),
        # The budget follows the final depth, not the question type, because
        # callers may pass a depth of 2 or more for a plain question (#59).
        max_expand_anchors=3 if depth > 1 else 5,
    )


def _ordered_unique(values: list[str | None], limit: int) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        output.append(value)
        if len(output) >= limit:
            break
    return output


# #482: internal item keys of the duplicate-body fold. They never reach a
# QueryResult. The contract is in docs/ARCHITECTURE.md, "질의 결과의 동일
# 본문 접기".
_FOLD_BODIES = "_fold_bodies"
_FOLDED_MEMBERS = "_folded_members"
# #1152: the session that a version of its text belongs to, and the versions a result folds.
_FOLD_SESSION = "_fold_session"
_FOLDED_VERSIONS = "_folded_versions"
# #1217: what the place in the ranking gave to an item. It stays when the text of a session takes the place.
_PLACE_KEYS = frozenset({"source", "score", "rerank_score", "raw_score", _FOLDED_MEMBERS})
# #1217: the item of the session record whose place the text took.
_RECORD = "_session_record"
# #663: the score that the rerank server gave to the text that the item shows.
_RELEVANCE = "_model_relevance"
# #571: This constant sets how many hits of each lexical leg (BM25, FTS) the
# query passes to _reserve_leg_tops as candidates. The contract is in
# docs/ARCHITECTURE.md, "결합 결과의 레그 상위".
_LEXICAL_TOP_DEPTH = 2
_FUSION_WARNING = "fusion: {} top keyword hit(s) fall outside the returned results"
_LARGER_LIMIT = "; a larger limit can show them"
# #1365: a search reads a fixed number of rows, and rows of one node join into one result.
_RERANK_LIMIT = "limit: a query with reranking returns at most {} results; more can match"
_ROWS_LIMIT = "limit: the search stopped before it had {} results; "
_FIND_MORE = {
    True: f"a narrower question or a limit above {_SAME_SEARCH} can find more", False: "more can match, so ask a narrower question"}
_FOLD_METADATA_KEY = "folded_duplicates"
_PRIVATE_PROVENANCE = "_query_provenance"
_PRIVATE_NODE_UNREAD = "_query_node_unread"
_PRIVATE_NODE_HAS_REST = "_query_node_has_rest"
# #1068: marks a vector hit whose document is the index text of a node.
_NODE_DOCUMENT = "_node_document"
# #1092: the id of the source row that a vector hit holds. A keyword hit has ``source_id``.
_ROW_ID = "_source_row_id"
# #1092: the metadata of the stored source row that proves the text of a hit.
_ROW_METADATA = "_source_row_metadata"


class _SourceTargets:
    """Resolve source names once for both rankings of a query (#1343).

    Check ownership in all readable packs. Only nodes in the searched packs can supply text.
    """

    def __init__(self, graph: GraphStoreExtended, docs: Any, pack_ids: list[str], full_scope: set[str] | None) -> None:
        self.graph, self.pack_ids = graph, set(pack_ids)
        self.scope = sorted(full_scope) if full_scope is not None else pack_ids
        self.read_sources = getattr(docs, "get_sources_scoped_exact", None)
        self.nodes: dict[str, dict[str, Any] | None] = {}
        self.node_packs: dict[str, str] = {}
        self.row_packs: dict[str, str] = {}
        self.groups: dict[str, dict[str, str]] = {}
        self.failed: set[str] = set()

    def _read(self, names: set[str]) -> None:
        unread = names - self.node_packs.keys() - self.nodes.keys()
        if not unread or self.graph is None or not self.graph.available:
            return
        try:
            found = self.graph.read_nodes_scoped(sorted(unread), self.scope)
            for name in unread:
                props = found.get(name)
                self.nodes[name] = None
                if props and props.get("pack_id"):
                    owner = self.node_packs[name] = str(props["pack_id"])
                    if owner in self.pack_ids and not props.get("property_decode_error"):
                        self.nodes[name] = props
            unread = unread - self.node_packs.keys() - self.row_packs.keys()
            if unread and callable(self.read_sources):
                for name, row in self.read_sources(sorted(unread), self.scope).items():
                    if pack := scope_pack_id(row):
                        self.row_packs[name] = pack
        except _ENDS_THE_QUERY:
            raise
        except Exception as exc:
            logger.debug("Source target read failed: %s", type(exc).__name__)
            self.failed.update(unread)
            self.nodes.update(dict.fromkeys(unread))

    def resolve(
        self, vectors: list[QueryResult], keywords: list[dict[str, Any]], nodes: list[dict[str, Any]], version: Any,
    ) -> dict[tuple[str, str, str], str]:
        """Set the result ids before graph expansion. Keep the same choices for later vector reads."""
        aliases: list[tuple[QueryResult | dict[str, Any], str, str, str]] = []
        hits: Iterable[QueryResult | dict[str, Any]] = chain(vectors, keywords)
        for hit in hits:
            if isinstance(hit, QueryResult):
                row, name, pack = hit.source_id, hit.node_id, scope_pack_id({"metadata": hit.metadata})
            else:
                row, name, pack = hit.get("source_id"), hit.get("node_id"), scope_pack_id(hit)
            if not row or not isinstance(name, str) or not name or not pack:
                continue
            self.row_packs[row] = pack
            if row != name and (version is None or not is_revision(row)):
                aliases.append((hit, row, name, pack))
                self.groups.setdefault(name, {}).setdefault(pack, row)
        for node in nodes:
            if (name := node.get("node_id")) and (pack := scope_pack_id(node)):
                self.node_packs[name] = pack
        if not aliases:
            return {}
        # One row in another pack takes its own id either way. For two, only a real node splits them.
        self._read({
            name for _, row, name, pack in aliases
            if name not in self.row_packs or (self.row_packs[name] != pack and self.groups[name][pack] != row)
        })

        changed = {}
        for hit, row, name, pack in aliases:
            owner = self.node_packs.get(name)
            source_pack = self.row_packs.get(name)
            if name in self.failed or (owner is not None and owner != pack):
                result_id = row
            elif owner is None and source_pack != pack and (source_pack is not None or len(self.groups[name]) > 1):
                # With no node, keep the chunks of one pack together under their first source id.
                result_id = self.groups[name][pack]
            else:
                continue
            changed[row, name, pack] = result_id
            if isinstance(hit, QueryResult):
                hit.node_id = result_id
            else:
                hit["node_id"] = result_id
        return changed


class _SourceRows:
    """The exact source rows of one query. The store gives each row once, also when the read failed (#1149).

    Each caller asks with the same packs.
    """

    def __init__(self, doc_store: Any, unread: set[str] | None = None) -> None:
        self._unread = set() if unread is None else unread  # Gets the ids whose read failed (#1372).
        self._read = getattr(doc_store, "get_source_scoped_exact", None)
        self._read_many = getattr(doc_store, "get_sources_scoped_exact", None)
        self._rows: dict[str, Any] = {}

    def forget_changed(self, hits: Iterable[tuple[Any, Any]]) -> None:
        """Forget each row that an earlier search read and whose text a hit ``(source id, text)`` does not have (#1371)."""
        for source_id, text in hits:
            row = self._rows.get(source_id)
            if isinstance(row, Mapping) and row.get("text") != text:
                del self._rows[source_id]

    def read_ahead(self, source_ids: Iterable[str], pack_ids: Collection[str]) -> None:
        """Read the rows that were not asked for yet in one statement (#1301)."""
        new = [source_id for source_id in source_ids if source_id not in self._rows]
        if new and callable(self._read_many):
            rows = self._read_many(new, pack_ids)
            self._rows.update((source_id, rows.get(source_id)) for source_id in new)

    def get_source_scoped_exact(self, source_id: str, pack_ids: Collection[str]) -> Any:
        if source_id not in self._rows:
            self._rows[source_id] = None
            if callable(self._read):
                try:
                    self._rows[source_id] = self._read(source_id, pack_ids)
                except Exception:
                    self._unread.add(source_id)
                    raise
        return self._rows[source_id]


def _proven_source(
    doc_store: Any, source_id: Any, permitted_packs: Collection[str]
) -> tuple[dict[str, str], Mapping[str, Any]] | None:
    """Read one scoped source row. Return its private proof and the row, or None when the row proves nothing.

    The row-payload judgment is one shared G1 function. This function only
    reads the scoped row and shapes the proof. A query passes one ``PackScope`` for all its rows.
    """
    scope = PackScope(permitted_packs)
    if not isinstance(source_id, str) or not scope:
        return None
    read_exact = getattr(doc_store, "get_source_scoped_exact", None)
    if not callable(read_exact):
        return None
    try:
        row = read_exact(source_id, scope)
    except Exception:
        logger.debug("Exact source proof read failed", exc_info=True)
        return None
    validated = validate_source_row_payload(
        row,
        permitted_packs=scope,
        expected_source_id=source_id,
    )
    if validated is None:
        return None
    proof_source_id, pack_id, _text, digest = validated
    return {"source_id": proof_source_id, "pack_id": pack_id, "source_digest": digest}, row


def _with_row(
    item: dict[str, Any], source_rows: _SourceRows, source_id: Any, permitted_packs: PackScope,
    spaces: list[str] | None, renew: bool,
) -> dict[str, Any] | None:
    """The hit of a source row with its private proof, or None when the row left ``spaces`` (#1371).

    The legs read the store at different times, and a write can be between them. With ``renew`` the hit
    gets the space, the text and the metadata that the stored row has now, so all legs tell one state.
    The rank is the one of the old text. The id of the result stays too: the graph and the other legs
    use it already. Without a stored row the hit stays as it is, without a proof.
    """
    renew = renew and not is_revision(source_id)
    found = _proven_source(source_rows, source_id, permitted_packs)
    if found is None:
        return item
    proof, row = found
    if renew and spaces and row["metadata"].get("space") not in spaces:
        return None
    out = {**item, _PRIVATE_PROVENANCE: proof, _ROW_METADATA: row["metadata"]}
    if row["text"] != item.get("text"):
        if not renew:
            return item
        old = item.get("metadata") or {}
        out["text"] = row["text"]
        out["metadata"] = {**row["metadata"], **({"node_id": old["node_id"]} if old.get("node_id") else {})}
    return out


def _row_origin(item: dict[str, Any]) -> dict[str, Any] | None:
    """Where the text of one source row came from (#1092). A merge must not mix the rows.

    A vector row can hold other metadata than the stored row, so the row that proves the text comes first.
    """
    metadata = item.get(_ROW_METADATA) or item.get("metadata") or {}
    return _provenance.read(metadata, scope_pack_id(item), item.get(_ROW_ID) or item.get("source_id"))


def _collect_parts(
    result_lists: list[list[dict[str, Any]]], *, first_only: bool
) -> dict[str, _result_text.ResultParts]:
    """Keep the source bodies and the node of each result apart (#1068).

    The merge joins their texts for the ranking, and the parts cannot be told
    apart after it. ``first_only`` follows the merge without reranking, which
    keeps the first hit of a node. A later source can supply its missing body (#1364).
    """
    collected: dict[str, _result_text.ResultParts] = {}
    for items in result_lists:
        for item in items:
            node_id = item.get("node_id")
            if not node_id:
                continue
            text = item.get("text")
            source = item.get("source")
            is_row = source == "keyword" or (source == "vector" and not item.get(_NODE_DOCUMENT))
            if first_only and node_id in collected:
                kept = collected[node_id]
                if not is_row or not kept.from_node or kept.bodies:
                    continue
                if kept.node_metadata.get("pack_id") and kept.node_metadata["pack_id"] != scope_pack_id(item):
                    continue
            parts = collected.setdefault(node_id, _result_text.ResultParts())
            if is_row:
                if isinstance(text, str) and text:
                    proof = item.get(_PRIVATE_PROVENANCE)
                    if proof and proof.get("pack_id") != scope_pack_id(item):
                        proof = None
                    parts.bodies.append((text, proof))
                    # Two legs can find one row.
                    row = (item.get(_ROW_ID) or item.get("source_id") or node_id, text)
                    stored = item.get(_ROW_METADATA) if proof else None
                    parts.rows.setdefault(row, stored or item.get("metadata") or {})
                    if source == "keyword" and parts.keyword_row is None:
                        parts.keyword_row = row
                continue
            parts.from_node = True
            for name, value in (item.get("metadata") or {}).items():
                if value or not parts.node_metadata.get(name):  # An empty value hides no value (#57).
                    parts.node_metadata[name] = value
            if pack_id := scope_pack_id(item):
                parts.node_metadata["pack_id"] = pack_id
            # A source row with the same id can have another space.
            parts.space = parts.space or (item.get("metadata") or {}).get("space") or item.get("space")
            # A graph hit carries the node's properties as its metadata.
            props = item.get("metadata" if source == "graph" else "properties")
            if parts.props is None and props:
                parts.props = props
            labels = (item.get("graph_context") or {}).get("labels") or [None]
            parts.node_type = parts.node_type or item.get("node_type") or labels[0]
    return collected


def _with_own_source(
    node_id: str,
    parts: _result_text.ResultParts,
    metadata: dict[str, Any],
    read_node: Callable[[], dict[str, Any] | None],
    source_rows: _SourceRows,
    permitted_packs: PackScope,
    *,
    spaces: list[str] | None,
    revision: bool,
) -> _result_text.ResultParts:
    """``parts`` with the stored body of a node that no source leg found (#1149).

    The body of an evidence node or a revision is the source row with the id of the node
    and the same pack. The row passes the check that a found row passes, and it must name
    a space in ``spaces``, as the source search asks.
    """
    space = parts.space or (parts.props or {}).get("space")
    if not (revision or (space or (read_node() or {}).get("space")) == "evidence"):
        return parts
    found = _proven_source(source_rows, node_id, permitted_packs)
    if found is None:
        return parts
    proof, row = found
    text, row_metadata = row["text"], row["metadata"]
    if (
        not text or proof["pack_id"] != metadata.get("pack_id")
        or (spaces and row_metadata.get("space") not in spaces)
    ):
        return parts
    return replace(parts, bodies=[(text, proof)], rows={(node_id, text): row_metadata}, node_metadata=metadata)


def _with_current_node(
    node_id: str, parts: _result_text.ResultParts, read_node: Callable[[], dict[str, Any] | None],
) -> _result_text.ResultParts:
    """``parts`` with the properties that the node has now (#1371).

    The word search reads a node before the question has its vector, and a write can come before the
    source rows are read. A node can have a text other than its source row, and then both stay. But a
    text that changed since the search, or that cannot be read again, stays only when it is the one of
    the row with the id of the node.
    """
    if parts.props is None:
        return parts
    old, now = parts.props, read_node()
    props = old if now is None else now
    own = next((body for body, proof in parts.bodies if proof and proof["source_id"] == node_id), None)
    if own is not None and props.get("text") != own and (now is None or now.get("text") != old.get("text")):
        # The row can be older than ``now``. The node of the search then belongs to it.
        props = old if old.get("text") == own else {name: value for name, value in props.items() if name != "text"}
    return replace(parts, props=props)


def _tag_fold_bodies(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mark each item of a leg that returns a stored source body (vector, FTS).

    The key is the stored body itself, not the text that a later merge
    builds. The index text of a node is no stored body (#1301), and an item with
    no non-empty str text has none. Such an item can still get a key when a merge joins it with a
    tagged item of the same node_id, or from ``_tag_shown_bodies``.
    """
    for item in items:
        text = item.get("text")
        if isinstance(text, str) and text and not item.get(_NODE_DOCUMENT):
            item[_FOLD_BODIES] = frozenset((text,))
    return items


class _Fold:
    """The places of a ranking. ``add`` gets its items in the order of the ranking."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self._first: dict[tuple[str, Any], int] = {}  # The place of each group's representative.

    def add(self, item: dict[str, Any]) -> None:
        """Fold the item into the first place with one of its keys, or give it a new place."""
        bodies = item.get(_FOLD_BODIES)
        keys = [
            key for key in (("session", item.get(_FOLD_SESSION)), ("bodies", bodies or None)) if key[1] is not None
        ]
        home = next((
            self._first[key] for key in keys
            if key in self._first and _FOLD_METADATA_KEY not in (self.items[self._first[key]].get("metadata") or {})
        ), None)
        if home is None:
            for key in keys:
                self._first.setdefault(key, len(self.items))
            self.items.append(item)
            return
        same = bool(bodies) and self.items[home].get(_FOLD_BODIES) == bodies
        kind = _FOLDED_MEMBERS if same else _FOLDED_VERSIONS
        self.items[home] = {**self.items[home], kind: [*self.items[home].get(kind, ()), item]}

    def stands_for(self, home: int, session: Any) -> None:
        """Another ranking showed that the representative of ``home`` is a version of ``session``."""
        if session is not None:
            self._first.setdefault(("session", session), home)


@observed("fold")
def _fold_identical_bodies(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold results that have the same stored bodies, in any pack (#1303), or are versions of one session.

    ``items`` is in final score order, so the first item of a group is its
    representative. An item with the same set of stored bodies moves,
    unchanged, to the representative's ``_folded_members`` list. Another
    version of the same session (#1152) moves to ``_folded_versions``. A
    folded item represents no group, so its own session or bodies can still
    take one place. A group is not folded when its representative's metadata
    already has ``folded_duplicates``, so a caller-written value is never
    overwritten. Items without a key stay as they are. The input dicts are
    not changed.
    """
    fold = _Fold()
    for item in items:
        fold.add(item)
    return fold.items


@dataclass
class _Found:
    """What ``HybridQuery._search`` ranked, before the results are written out."""

    items: list[dict[str, Any]]
    warnings: list[str]
    parts: dict[str, Any] = field(default_factory=dict)       # node_id -> the stored pieces that the legs found
    arrivals: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    most: int | None = None                                   # the rerank cap
    tops: list[str] = field(default_factory=list)             # the lexical top hits that the window keeps (#1218)
    leg_tops: list[str] = field(default_factory=list)         # the ranked first hits of the lexical legs, for the fusion line
    grows: bool | None = None                                 # a search stopped at its rows: a limit above _SAME_SEARCH reads more, or not (#1365)
    absent_names: frozenset[str] = frozenset()                # the names of the question that both lexical legs counted in no document (#1302)


def _held(item: dict[str, Any]) -> list[dict[str, Any]]:
    """What one ranked item stands for: itself and the items folded into it."""
    return [item, *(item.get(_FOLDED_MEMBERS) or []), *(item.get(_FOLDED_VERSIONS) or [])]


def _held_ids(item: dict[str, Any]) -> set[str]:
    return {node_id for each in _held(item) if (node_id := each.get("node_id"))}


# What can hold the title or the text of an article.
_TITLE_FIELDS = ("name", "label", "title", "heading", "text", "content", "summary", "description", "statement")


def _article_texts(
    item: dict[str, Any], parts_of: Callable[[str], _result_text.ResultParts | None],
    read_node: Callable[[str], dict[str, Any] | None], members: bool = True,
) -> tuple[list[str], list[str]]:
    """The texts and titles of ``item``, and all its values (#1458). The title can be in the node and the text in a source row."""
    bodies: list[str] = []
    values: list[str] = []
    for node_id in _held_ids(item) if members else [item.get("node_id") or ""]:
        if (found := parts_of(node_id)) is None:
            continue
        bodies += [body for body, _proof in found.bodies]
        for fields in (*found.rows.values(), found.props or read_node(node_id) or {}):
            fields = public_properties(dict(fields))
            bodies += [value for name in _TITLE_FIELDS if isinstance(value := fields.get(name), str)]
            values += _article_refs.strings(fields)
    return [*dict.fromkeys(bodies)], values


def _article_fits(refs: list[_article_refs.Reference], item: dict[str, Any], *readers: Callable[[str], Any]) -> list[tuple[float, bool]]:
    """How well ``item`` is each asked article, and whether its own text starts with it."""
    texts, values = _article_texts(item, *readers)
    fits = [ref.fit(texts, values) for ref in refs]
    own = _article_texts(item, *readers, members=False)[0] if max(fits) > 2 else []
    return [(fit, fit > 2 and ref.begins(own)) for ref, fit in zip(refs, fits)]


def _find_article(
    look: Callable[[str, list[str]], _Found], scopes: list[list[str]], ref: _article_refs.Reference, have: float,
    home: str | None, read_node: Callable[[str], dict[str, Any] | None],
) -> tuple[dict[str, Any], _Found] | None:
    """The result that is the asked article itself, when its fit is above ``have`` (#1458).

    A question about one article finds it, so ``look`` asks the two word searches such a question. The
    preferred pack comes first. Of equal fits one that starts with the article wins, then one in the pack ``home``,
    and then the first one. When the results already have one that can be the article, only a sure one is better.
    When nothing is found, or only what looks like another law, ``ref.last`` is one more search.
    """
    best, hit = (max(have, 2) if have >= ref.least(False) else have, True, True), None
    for packs, query in [*itertools.product(scopes, ref.queries), *itertools.product(scopes[-1:], ref.last)]:
        if query in ref.last and best[0] >= 2:
            break
        try:
            found = look(query, packs)
        except ReadError as exc:
            if exc.error != _leg_failure.SEARCH_FAILED:
                raise
            continue
        for item in found.items:
            [(fit, begins)] = _article_fits([ref], item, found.parts.get, lambda _node_id: None)
            if fit == 2:  # The node of a source row can tell the law.
                [(fit, begins)] = _article_fits([ref], item, found.parts.get, read_node)
            fits = fit >= ref.least(len(packs) > 1) or fit == _article_refs.LIKE_ANOTHER
            if fits and (key := (fit, begins, scope_pack_id(item) == home)) > best:
                best, hit = key, (item, found)
        if best[0] >= 4:
            break
    return hit


@observed("query.articles")
def _with_asked_articles(
    question: str,
    items: list[dict[str, Any]],
    found: _Found,
    limit: int,
    several: bool,
    find: Callable[..., tuple[dict[str, Any], _Found] | None],
    parts_of: Callable[[dict[str, Any], str], _result_text.ResultParts | None],
    read_node: Callable[[str], dict[str, Any] | None],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Give a place after the first result to each article of the question that is stored (#1458, #1384).

    A text about many words of the question goes before a short article with one number. This looks for the
    asked articles that are not in ``items``, and they take the place of the last results that are no asked
    article. The second value names the articles that it did not look for. When ``items`` has all of them,
    this reads nothing more, and only their places change. ``found`` gets the parts of the new ones.
    """
    if not (refs := _article_refs.references(question)):
        return items, []
    pool = [*items]
    fits: list[list[tuple[float, bool]]] = [[] for _ref in refs]

    def read(at: int) -> None:
        for row, fit in zip(fits, _article_fits(refs, pool[at], functools.partial(parts_of, pool[at]), read_node)):
            row[at:at + 1] = [fit]

    for at in range(len(pool)):
        read(at)

    def best(i: int) -> tuple[float, bool]:
        return max(fits[i], default=(0, False))

    # The place of the first result, and of the best result for each article.
    places = {-1: 0} if items else {}

    def settle() -> None:
        places.update((i, fits[i].index(best(i))) for i, ref in enumerate(refs) if best(i)[0] >= ref.least(False))

    settle()
    missing = [i for i, ref in enumerate(refs) if best(i)[0] < ref.enough(several)]
    # Here the number is the asked one, and the law can look like another one.
    unsure = {at for row in fits for at, (fit, _begins) in enumerate(row) if fit}
    not_searched: list[str] = []
    searches = 0
    home = scope_pack_id(items[0]) if items else None
    for i in missing:
        ref, have = refs[i], best(i)[0]
        if have >= ref.enough(several):  # A search for another article found it too.
            continue
        # One that does not tell its law gives its place to the asked article.
        taken = {at for each, at in places.items() if each != i or have > 2}
        if len(taken) >= limit or searches >= _ARTICLE_SEARCHES:
            not_searched += [] if have >= ref.least(False) else [ref.written]
            continue
        searches += 1
        if (hit := find(ref, have, home, read_node)) is None:
            continue
        item, extra = hit
        ids = _held_ids(item)
        at = next((at for at, other in enumerate(pool) if ids & _held_ids(other)), len(pool))
        for node_id in ids & extra.parts.keys():
            new, old = extra.parts[node_id], parts_of(pool[at], node_id) if at < len(pool) else None
            # Two articles can be two chunks of one node, and then they share its place.
            found.parts[node_id] = new if old is None else replace(
                old, bodies=old.bodies + [each for each in new.bodies if each not in old.bodies],
                rows={**old.rows, **new.rows}, keyword_row=old.keyword_row or new.keyword_row)
        if at == len(pool):
            pool.append(item)
        read(at)
        settle()
    keep = {*places.values()}
    if len(items) > 1 and len(keep) < 2:
        keep.add(1)  # A found one that looks like another law got no place. It comes in from the third place on.
    others = sorted((at for at in range(len(pool)) if at not in keep), key=lambda at: (at not in unsure, at < len(items)))
    keep.update(others[:limit - len(keep)])
    first = [min(keep)] if keep else []
    for i, (ref, row) in enumerate(zip(refs, fits)):
        # In several packs a number without a law can be of any law, so only a result of the question itself goes up.
        if ref.laws or not several or i not in missing:
            first += sorted((at for at in keep if row[at][0] > 2), key=lambda at: (row[at], -at))[-1:]
    order = [*dict.fromkeys((*first, *sorted(keep)))]

    def score(at: int) -> float:
        return pool[at].get("rerank_score") or pool[at].get("score") or 0.0

    low = min((score(at) for at in keep if at < len(items)), default=1.0)
    scores = [score(at) if at < len(items) else low for at in sorted(keep)]
    if order != sorted(keep):
        scores.sort(reverse=True)
    return [
        pool[at] if at < len(items) and score(at) == place else {**pool[at], "score": place, "rerank_score": place}
        for at, place in zip(order, scores)
    ], not_searched


def _pack_and_id(item: dict[str, Any]) -> tuple[str | None, Any]:
    """A source row can name a node of another pack, so an id alone does not tell whose text a result shows."""
    return scope_pack_id(item), item.get("node_id")


def _fold_session_texts(items: list[dict[str, Any]], texts: dict[str, str]) -> list[dict[str, Any]]:
    """Give one place to each text that took the place of a session record (#1321).

    ``texts`` names the text of a record that another place already holds, in the pack of the record. The two
    join in the earlier place, and the later one goes away. Then a place that shows the text of a record folds
    with the places that have the same bodies. Only the number of places goes down: each result stays, as a
    member or a version, and the edge of the record goes to its text and to no other result of the place.
    """
    if not texts and not any(_RECORD in item for item in items):
        return items
    at = {_pack_and_id(each): i for i, item in enumerate(items) for each in _held(item)}
    places = list(items)
    gone: set[int] = set()
    for i, record in enumerate(items):
        if (text_id := texts.get(record.get("node_id", ""))) is None:
            continue
        home = at[scope_pack_id(record), text_id]
        held, first = places[home], min(i, home)
        group = [held, *held.get(_FOLDED_MEMBERS, ())]
        # A version shows its own id only, so the version that stands for the place gets the record.
        n = next((n for n, text in enumerate(group) if text.get("node_id") == text_id), 0)
        context = record.get("graph_context") or group[n].get("graph_context")
        group[n] = {**group[n], _RECORD: record, "graph_context": context}
        joined = {
            **group[0], _FOLDED_MEMBERS: group[1:],
            _FOLDED_VERSIONS: [*held.get(_FOLDED_VERSIONS, ()), record, *record.get(_FOLDED_VERSIONS, ())],
        }
        if i < home:
            joined |= {key: value for key, value in record.items() if key in _PLACE_KEYS and key != _FOLDED_MEMBERS}
        places[first] = joined
        gone.add(max(i, home))
        at = {key: first if place in (i, home) else place for key, place in at.items()}
    items = [item for place, item in enumerate(places) if place not in gone]
    out: list[dict[str, Any]] = []
    homes: dict[frozenset[str], int] = {}
    for item in items:
        bodies = item.get(_FOLD_BODIES)
        if not bodies or _FOLD_METADATA_KEY in (item.get("metadata") or {}):
            out.append(item)
            continue
        place = homes.setdefault(bodies, len(out))
        if place == len(out) or not (_RECORD in item or _RECORD in out[place]):
            out.append(item)
            continue
        home = out[place]
        # The response has one level of members and versions. Keep both groups flat.
        member = {k: v for k, v in item.items() if k not in (_FOLDED_MEMBERS, _FOLDED_VERSIONS)}
        out[place] = {
            **home,
            _FOLDED_MEMBERS: [*home.get(_FOLDED_MEMBERS, ()), member, *item.get(_FOLDED_MEMBERS, ())],
            _FOLDED_VERSIONS: [*home.get(_FOLDED_VERSIONS, ()), *item.get(_FOLDED_VERSIONS, ())],
        }
    return out


# The text of a node in the word index also has these two properties (``bm25._node_text``). They are no words of the node.
_STAMPS_RE = re.compile(r"\b(?:pack|owner) id \S+")


@observed("vote")
def _vote(items: list[dict[str, Any]], question: str = "") -> dict[str, Any] | None:
    """The pack that the first results point to, or None without results (#1205).

    Each of the first ``_VOTERS`` results gives ``1 / (60 + rank)`` to its pack, and to the
    packs of the results folded into it. If one or more of them have a sure name of ``question``
    in their text or node id, only those vote (#1424). The name of a pack does not count. The pack
    with the highest sum wins, and the first one of equal sums. ``score`` is its share of the votes.
    No pack is searched for this, so the choice costs little and a question that has results always
    has a pack.
    """
    voters = list(enumerate(map(_held, items[:_VOTERS]), 1))
    if (names := name_finder(question)) is not None:
        voters = [
            (rank, held) for rank, held in voters
            if any(names(_STAMPS_RE.sub(" ", each.get("text") or ""), each.get("node_id") or "") for each in held)
        ] or voters
    votes: dict[str, float] = {}
    for rank, held in voters:
        for pack_id in dict.fromkeys(p for each in held if (p := scope_pack_id(each))):
            votes[pack_id] = votes.get(pack_id, 0.0) + 1 / (_RRF_K + rank)
    if not votes:
        return None
    best = max(votes, key=votes.__getitem__)
    return {"pack_id": best, "score": round(votes[best] / sum(votes.values()), 4)}


def _join_arrivals(first: list[dict[str, Any]], second: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The interpretations of ``first``, then those that only ``second`` has."""
    return [*first, *(each for each in second if each not in first)]


@observed("take_turns")
def _take_turns(whole: _Found, own: _Found, limit: int, width: int | None = None) -> _Found:
    """Join the ranking over all packs and the ranking in the preferred pack (#1205).

    The two give one result each in turn, and the ranking over all packs starts. A result
    that is already in the list, also as a folded one, is passed over for the next one of the
    same ranking. So is a result that the rules of ``_fold_identical_bodies`` fold into a listed one
    (#1303). Both rankings are read to their ends before the cut, so what a place holds does not
    depend on ``limit``, and a version (#1152) of a passed-over result can take a place. So the first
    place stays, and the first half of both rankings is in the
    answer, but for the places that the kept hits below take. A sum of ``1 / (60 + rank)`` does not do this: a tenth place in both rankings is
    above a first place in one. The score of a result is the higher one of its two scores,
    and never above the score before it. The first hits of the BM25 and FTS legs over all packs
    that hold a rare name stay in the answer (#1218): they can be in the second half of the
    ranking, because the other words of the question are common. They take the last of the first ``_VOTERS`` places.
    A node keeps the arrivals of both searches (#1249): the second one can reach it from more anchors.
    An empty ``own`` gives the first ranking, cut at ``limit`` by the same rule (#1238).
    ``width`` above ``limit`` gives more results after the same first ones (#663).
    Contract: docs/ARCHITECTURE.md, "앞세운 팩".
    """
    def score(item: dict[str, Any]) -> float:
        return item.get("rerank_score") or item.get("score") or 0.0

    best: dict[str, float] = {}
    for item in (*whole.items, *own.items):
        for each in _held(item):
            if node_id := each.get("node_id"):
                best[node_id] = max(best.get(node_id, 0.0), score(each))

    most, width = (n if whole.most is None else min(n, whole.most) for n in (limit, max(limit, width or 0)))
    # A line of the second search alone does not speak of all the results.
    only_own = [f"{_IN_PREFERRED_PACK}{w}" for w in own.warnings if w not in whole.warnings]
    out = _Found([], [w for w in [*whole.warnings, *only_own] if "fusion: " not in w],
                 arrivals={node_id: _join_arrivals(whole.arrivals.get(node_id, []), own.arrivals.get(node_id, []))
                           for node_id in {**whole.arrivals, **own.arrivals}}, most=whole.most, absent_names=whole.absent_names,
                 grows=whole.grows if own.grows is None else own.grows or bool(whole.grows))
    fold = _Fold()
    seen: set[str] = set()
    shown: dict[str, int] = {}  # The place that the node represents.
    top = math.inf

    def takes_place(item: dict[str, Any], found: _Found) -> bool:
        """Put the nodes of the item that are not in the list yet. Whether one of them took a new place."""
        for each in _held(item):
            if (home := shown.get(each.get("node_id"))) is not None:
                fold.stands_for(home, each.get(_FOLD_SESSION))
        before = len(fold.items)
        for each in _held(item):
            node_id = each.get("node_id")
            if node_id in seen:
                continue
            if node_id:
                seen.add(node_id)
                if node_id in found.parts:
                    out.parts[node_id] = found.parts[node_id]
            place = len(fold.items)
            fold.add({key: value for key, value in each.items() if key not in (_FOLDED_MEMBERS, _FOLDED_VERSIONS)})
            if node_id and len(fold.items) > place:
                shown[node_id] = place
        return len(fold.items) > before

    turns = [(whole, iter(whole.items)), (own, iter(own.items))]
    while turns:
        found, rest = turn = turns.pop(0)
        before = len(fold.items)
        if not any(takes_place(each, found) for each in rest):
            continue
        turns.append(turn)
        for place in range(before, len(fold.items)):
            item = fold.items[place]
            top = min(top, max([score(item), *(best[node_id] for node_id in _held_ids(item))]))
            fold.items[place] = {**item, "score": top, "rerank_score": top}  # the reader of an item takes a zero for a missing score
    out.items = _reserve_leg_tops(fold.items, whole.tops, min(most, _VOTERS))[:width]
    out.warnings += _fusion_line(whole.tops, out.items)
    return out


def _fusion_line(tops: list[str], answer: list[dict[str, Any]]) -> list[str]:
    """The warning about the ``tops`` that ``answer`` does not hold, or nothing (#556, #1275)."""
    lost = {*tops} - {node_id for item in answer for node_id in _held_ids(item)}
    return [_FUSION_WARNING.format(len(lost)) + _LARGER_LIMIT] if lost else []


@observed("reserve")
def _reserve_leg_tops(
    items: list[dict[str, Any]],
    place_ids: list[str],
    window: int,
) -> list[dict[str, Any]]:
    """Keep the lexical leg top hits inside the returned window (#556, #571).

    ``items`` is the folded result list in final score order. ``place_ids``
    are the BM25 and FTS candidate hits in priority order. This function
    walks ``place_ids`` in order and protects the group of each candidate
    that is in ``items``, until it protects ``window // 2`` groups. It fills
    the other places of the first ``window`` items in score order, so an
    unprotected candidate can also be inside.
    This function changes only the order and keeps the same result objects.
    Contract: docs/ARCHITECTURE.md, "결합 결과의 레그 상위".
    """
    position: dict[str, int] = {}
    for index, item in enumerate(items):
        for member in [item, *(item.get(_FOLDED_MEMBERS) or []), *(item.get(_FOLDED_VERSIONS) or [])]:
            node_id = member.get("node_id")
            if node_id and node_id not in position:
                position[node_id] = index

    protected: list[int] = []
    for node_id in place_ids:
        if len(protected) >= window // 2:
            break
        index = position.get(node_id)
        if index is not None and index not in protected:
            protected.append(index)

    chosen = set(protected)
    fill = window - len(chosen)
    for index in range(len(items)):
        if fill <= 0:
            break
        if index not in chosen:
            chosen.add(index)
            fill -= 1

    order = sorted(chosen) + [i for i in range(len(items)) if i not in chosen]
    return [items[i] for i in order]


def _build_where(
    spaces: list[str] | None = None,
    pack_ids: list[str] | None = None,
) -> dict[str, Any] | None:
    """Compose the vector store ``where`` filter from spaces and pack_ids.

    Single-condition queries return a flat ``{field: value-or-$in}`` dict;
    multi-condition queries
    return ``{"$and": [...]}``. When both inputs are empty/None, returns
    ``None`` (caller skips the where clause).
    """
    clauses: list[dict[str, Any]] = []
    if spaces:
        if len(spaces) == 1:
            clauses.append({"space": spaces[0]})
        else:
            clauses.append({"space": {"$in": list(spaces)}})
    if pack_ids:
        if len(pack_ids) == 1:
            clauses.append({"pack_id": pack_ids[0]})
        else:
            clauses.append({"pack_id": {"$in": list(pack_ids)}})
    if not clauses:
        return None
    if len(clauses) == 1:
        return clauses[0]
    return {"$and": clauses}


def _word_counts(bm25_hits: list[dict[str, Any]]) -> WordCounts:
    """The document counts of a node BM25 search, or none for a search that did not tell them (#1305)."""
    return getattr(bm25_hits, "counts", WordHits.counts)


def _without_fork_sources(question: str, hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """BM25 hits without the anchors of old forks that match only by the name of the source pack (#1171).

    The index still has the text of such an anchor as it was written. An anchor that also
    matches another word stays, without the name. What the search counted stays (#1302, #1305).
    """
    terms, _forms = query_terms(question)  # As the index searches.

    def without(hits: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        kept = []
        for hit in hits:
            shown = without_fork_source(hit.get("properties") or {})
            if len(shown) != len(hit.get("properties") or {}):
                text = _bm25_mod._node_text({**hit, "properties": shown})
                if set(terms).isdisjoint(tokenize(as_asked(question, text))):
                    continue
                hit = {**hit, "properties": shown, "text": text}
                hit.pop(RARE_NAME, None)
                hit.pop(SURE_NAMES, None)
            kept.append(hit)
        return kept

    return hits.changed(without) if isinstance(hits, WordHits) else without(hits)


def _with_sure_names(
    bm25_hits: list[dict[str, Any]], fts_hits: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Both word searches with the hits that hold a rare sure name of the question (#1322).

    A name that one of the searches finds in many documents is common, also when the other one
    finds it in few. A search that has fewer than ``SURE_NAME_HITS`` hits with a rare name gets
    more of them at its end. Keep the first such hits of each search until their ids are known.
    See docs/ARCHITECTURE.md, "결합 점수".
    """
    common = getattr(bm25_hits, "common_names", frozenset()) | getattr(fts_hits, "common_names", frozenset())

    def named(hits: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        return [hit for hit in hits if set(hit.get(SURE_NAMES, ())) - common]

    wider, firsts = [], []
    for hits in (bm25_hits, fts_hits):
        held = named(hits)
        added = named(getattr(hits, "more", ()))[:max(0, SURE_NAME_HITS - len(held))]
        wider.append([*hits, *added])
        firsts.append([*held, *added][:SURE_NAME_HITS])
    return wider[0], wider[1], [hit for pair in zip_longest(*firsts) for hit in pair if hit and hit.get("node_id")]


def _property_text(props: dict[str, Any], relation_type: str = "") -> str:
    parts = [relation_type.replace("_", " ")]
    for key in (
        "text",
        "name",
        "title",
        "label",
        "summary",
        "description",
        "reason",
        "rationale",
        "change_reason",
        "revision_reason",
        "evidence",
        "source",
        "heading_path",
    ):
        value = props.get(key)
        if value:
            parts.append(str(value))
    if len(parts) <= 1:
        parts.append(str(_provenance.text_properties(props)))
    return " ".join(parts)[:4000]


class _Bm25CacheWorker:
    """Build and publish immutable BM25 cache states."""

    def __init__(self, doc_store_getter: Any, debounce: float) -> None:
        self._doc_store_getter = doc_store_getter
        self.state: Bm25CacheState | None = None
        self.dirty = True
        self.debounce = debounce
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._epoch = 0
        self._generation = 0
        self.thread: threading.Thread | None = None
        self._cold_build_lock = threading.Lock()
        # #506: monotonic time before which the loop starts no further build.
        # Written and read under ``_lock`` together with ``state``.
        self._next_build_at = 0.0

    @property
    def cache(self) -> Any:
        state = self.state
        return state.index if state is not None else None

    @cache.setter
    def cache(self, value: Any) -> None:
        if value is None:
            self.state = None
            return
        self._generation += 1
        self.state = Bm25CacheState(
            index=value,
            probe_fingerprint=getattr(value, "fingerprint", None),
            indexed_rows=0,
            total_rows=None,
            covered_pack_ids=frozenset(),
            generation=self._generation,
            observed_epoch=self._epoch,
        )

    @property
    def cache_size(self) -> int:
        state = self.state
        return state.indexed_rows if state is not None else 0

    def _native_probe(self, doc_store: Any) -> ProbeResult | None:
        probe = getattr(doc_store, "bm25_fingerprint", None)
        if probe is None:
            return None
        try:
            fingerprint = probe(limit=_BM25_NODE_LIMIT)
        except Exception as exc:
            logger.debug("BM25 fingerprint probe failed: %s", exc)
            return ProbeResult(None, None, True)
        if (
            not isinstance(fingerprint, tuple)
            or len(fingerprint) != 2
            or not isinstance(fingerprint[0], int)
            or not isinstance(fingerprint[1], str)
        ):
            return None
        return ProbeResult(fingerprint, fingerprint[0], False)

    def _observe(
        self,
        doc_store: Any,
        probe: ProbeResult | None = None,
    ) -> Observation:
        """Read a native probe first, or read legacy nodes exactly once.

        The nodes handed to the index follow the #506 window rules. A legacy
        fingerprint is computed from the list before the rules cut it, so it
        stays equal to ``HybridQuery._bm25_probe_fingerprint``.
        """
        max_chars, max_text_chars = _bm25_window_limits()
        if probe is None:
            probe = self._native_probe(doc_store)
        if probe is None:
            listed = doc_store.list_nodes(limit=_BM25_NODE_LIMIT)
            from opencrab.ontology.bm25 import compute_fingerprint
            marker = compute_fingerprint(listed)
            probe = ProbeResult(marker, None, False)
            nodes = self._cut_window(listed, max_chars)
        else:
            nodes = self._read_window(doc_store, max_chars)
        return Observation(
            probe=probe,
            nodes=nodes,
            covered_pack_ids=frozenset(
                pack_id for node in nodes if (pack_id := scope_pack_id(node)) is not None
            ),
            indexed_rows=len(nodes),
            max_text_chars=max_text_chars,
        )

    @staticmethod
    def _cut_window(
        nodes: list[dict[str, Any]],
        max_chars: int | None,
    ) -> list[dict[str, Any]]:
        if max_chars is None:
            return nodes
        from opencrab.ontology.bm25 import trim_to_budget

        kept = trim_to_budget(nodes, max_chars=max_chars)
        return nodes if len(kept) == len(nodes) else kept

    def _read_window(
        self,
        doc_store: Any,
        max_chars: int | None,
    ) -> list[dict[str, Any]]:
        """Read the window with the store's own budgeted query when it has one."""
        if max_chars is None:
            return doc_store.list_nodes(limit=_BM25_NODE_LIMIT)
        budgeted = getattr(doc_store, "list_nodes_within_budget", None)
        if budgeted is not None:
            try:
                nodes = budgeted(limit=_BM25_NODE_LIMIT, max_chars=max_chars)
            except Exception as exc:  # noqa: BLE001 -- e.g. SQLite older than 3.25
                logger.warning(
                    "BM25 budgeted window query failed, reading the window and "
                    "cutting it in Python: %s", exc,
                )
            else:
                if isinstance(nodes, list):
                    return nodes
        return self._cut_window(doc_store.list_nodes(limit=_BM25_NODE_LIMIT), max_chars)

    def _make_state(self, observation: Observation) -> Bm25CacheState:
        index = _get_bm25().build(
            observation.nodes,
            fingerprint=observation.probe.fingerprint,
            max_text_chars=observation.max_text_chars,
        )
        self._generation += 1
        return Bm25CacheState(
            index=index,
            probe_fingerprint=observation.probe.fingerprint,
            indexed_rows=observation.indexed_rows,
            total_rows=observation.probe.total_rows,
            covered_pack_ids=observation.covered_pack_ids,
            generation=self._generation,
        )

    def _set_rest_locked(self, started: float) -> None:
        """Set the next-build deadline from one finished observation or build.

        The caller holds ``_lock`` and calls this in the same critical section
        that publishes or discards the candidate. The loop reads ``state`` and
        the deadline together, so a published state never shows an old deadline.
        """
        now = time.monotonic()
        self._next_build_at = max(
            self._next_build_at, now + _BM25_REST_FACTOR * (now - started)
        )

    def ensure_built(self, doc_store: Any) -> Any:
        """Build one initial state and preserve the index return contract."""
        state = self.state
        if state is not None:
            return state.index
        with self._cold_build_lock:
            state = self.state
            if state is not None:
                return state.index
            with self._lock:
                build_epoch = self._epoch
            started = time.monotonic()
            observation = self._observe(doc_store)
            candidate = dataclasses.replace(
                self._make_state(observation), observed_epoch=build_epoch
            )
            with self._lock:
                self.state = candidate
                self.dirty = False
                self._set_rest_locked(started)
                changed = self._epoch != build_epoch
                if changed:
                    self._wake.set()
            logger.debug("BM25 index cold-built (%d nodes)", candidate.indexed_rows)
            return candidate.index

    def _ensure_worker_awake_locked(self) -> None:
        """Start the rebuild thread if needed and wake it.

        Caller must hold ``self._lock``.
        """
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(
                target=self._rebuild_loop, name="bm25-rebuild", daemon=True
            )
            self.thread.start()
        self._wake.set()

    def invalidate(self) -> None:
        """Atomically mark stale, advance epoch, and wake the worker.

        Call this only when the store actually changed. Advancing the epoch
        is what makes an in-flight rebuild discard a candidate whose
        observation may have been taken before this write and so may have
        missed it (see ``_rebuild_loop``'s epoch comparison).
        """
        if self._doc_store_getter() is None:
            self.dirty = True
            return
        with self._lock:
            self.dirty = True
            self._epoch += 1
            self._ensure_worker_awake_locked()

    def mark_stale(self) -> None:
        """Mark stale and wake the worker, without advancing the epoch.

        Issue #422: the search hot path calls this when it merely re-detects
        staleness that an already-scheduled (or about-to-start) rebuild will
        resolve on its own next observation -- the worker always reads
        current store content, so a redundant re-detection changes nothing
        about the correctness of the candidate it is building. Advancing the
        epoch here, as the old single-path ``invalidate()`` did, meant every
        search that landed during a build window bumped the epoch again with
        no intervening write, so the publish-time epoch comparison in
        ``_rebuild_loop`` almost never matched and the worker discarded an
        otherwise up-to-date candidate indefinitely whenever search traffic
        arrived faster than one build cycle. A real write must still go
        through ``invalidate()`` (unchanged): only a write can make an
        in-flight candidate's already-taken observation miss new content, so
        only a write may legitimately force a discard.
        """
        if self._doc_store_getter() is None:
            self.dirty = True
            return
        with self._lock:
            self.dirty = True
            self._ensure_worker_awake_locked()

    def _await_rest(self) -> tuple[Bm25CacheState | None, int] | None:
        """Wait out the rest deadline, then snapshot ``(state, epoch)`` (#506).

        ``state``, the deadline and the epoch are read together under
        ``_lock`` and the wait happens outside it. A search thread's
        ``ensure_built`` can publish a state and set a new deadline during the
        wait, so the snapshot is taken again after every wait. A snapshot with
        no state returns at once: the first build has no index to protect.
        Returns ``None`` when the worker is told to stop.
        """
        while True:
            with self._lock:
                state = self.state
                epoch = self._epoch
                remaining = self._next_build_at - time.monotonic()
            if state is None or remaining <= 0:
                return state, epoch
            if self._stop.wait(remaining):
                return None

    def _rebuild_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait()
            if self._stop.is_set():
                break
            self._wake.clear()
            self._stop.wait(self.debounce)
            if self._stop.is_set():
                break
            ds = self._doc_store_getter()
            if ds is None:
                continue
            built = False
            failed = False
            started: float | None = None
            try:
                snapshot = self._await_rest()
                if snapshot is None:
                    break
                state, build_epoch = snapshot
                if state is None:
                    # First build. This round ends here and the next round
                    # waits out the rest it set, so the first build cannot
                    # run straight into a second one.
                    self.ensure_built(ds)
                    self._wake.set()
                    continue
                # #541 design 4.8: an equal fingerprint may skip the rebuild
                # only when no invalidate() landed since this state's
                # observation. mark_stale() does not move the epoch (#422).
                unchanged_since_state = (
                    state.observed_epoch is None or state.observed_epoch == build_epoch
                )
                probe = self._native_probe(ds)
                if probe is not None and (
                    probe.failed
                    or (unchanged_since_state and probe.fingerprint == state.probe_fingerprint)
                ):
                    with self._lock:
                        if self._epoch == build_epoch:
                            self.dirty = False
                        else:
                            self._wake.set()
                    continue
                started = time.monotonic()
                built = True
                observation = self._observe(ds, probe)
                if (
                    unchanged_since_state
                    and observation.probe.fingerprint == state.probe_fingerprint
                ):
                    with self._lock:
                        self._set_rest_locked(started)
                        if self._epoch == build_epoch:
                            self.dirty = False
                        else:
                            self._wake.set()
                    continue
                candidate = dataclasses.replace(
                    self._make_state(observation), observed_epoch=build_epoch
                )
                with self._lock:
                    self._set_rest_locked(started)
                    if self._epoch == build_epoch:
                        self.state = candidate
                        self.dirty = False
                        logger.debug(
                            "BM25 index rebuilt in background (%d nodes)",
                            candidate.indexed_rows,
                        )
                    else:
                        logger.debug(
                            "BM25 rebuild discarded: a write landed during the build"
                        )
                        self._wake.set()
            except Exception as exc:
                failed = True
                logger.warning("BM25 background rebuild failed: %s", exc)
                if started is not None:
                    # A failed observation or build still counts as work: the
                    # rest keeps a failing rebuild from repeating during a
                    # write burst. A first build has no `started` and keeps
                    # its pre-#506 retry behaviour.
                    with self._lock:
                        self._set_rest_locked(started)
            finally:
                # #506: drop this round's references before the worker sleeps.
                # The superseded state, a discarded candidate and the node list
                # would otherwise stay alive until the next round reassigns
                # these names.
                snapshot = state = candidate = observation = probe = None
                if built:
                    _return_freed_memory()
                    if not failed:
                        logger.debug("BM25 worker round finished")

    def join(self, timeout: float | None = None) -> None:
        thread = self.thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    def shutdown(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self.thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)


def query_options(settings: Any) -> dict[str, Any]:
    """The options of ``HybridQuery`` that the MCP, REST and CLI entries read from the settings (#663, #664)."""
    base = settings.rerank_api_base.strip()
    server = RerankServer(
        base, model=settings.rerank_model, api_key=settings.rerank_api_key, timeout=settings.rerank_timeout,
    ) if base else None
    return {
        "rerank_server": server,
        "min_relevance": settings.rerank_min_relevance,
        "reference_warning": settings.query_reference_warning,
    }


class HybridQuery:
    """Orchestrates hybrid vector + graph queries."""

    def __init__(
        self,
        vector: Any,
        graph: GraphStoreExtended,
        *,
        doc_store: Any = None,
        rerank_server: RerankServer | None = None,
        min_relevance: float | None = None,
        reference_warning: bool = True,
    ) -> None:
        self._vector = vector
        self._graph = graph
        self._rerank_server = rerank_server
        self._min_relevance = min_relevance
        self._reference_warning = reference_warning
        # The doc store feeds the BM25 leg, the FTS leg and source proofs. Both
        # server contexts (REST _build_context, MCP _assemble_context) pass it
        # here (#568). Without it, query() skips those three steps.
        self._doc_store: Any = doc_store
        # BM25 index cache — rebuilt off the query hot path by a background
        # worker thread (debounced). Queries serve the (possibly slightly
        # stale) cached index immediately; a write or an out-of-band
        # fingerprint mismatch schedules a rebuild that atomically swaps it in.
        debounce = float(os.getenv("OPENCRAB_BM25_DEBOUNCE", "1.5"))
        self._bm25 = _Bm25CacheWorker(lambda: self._doc_store, debounce)
        # #541 design 4.4: set when invalidate_bm25_cache() skipped the memory
        # invalidation because the DB node index served searches. The next
        # memory-path search runs that invalidation first.
        self._bm25_invalidation_skipped = False
        self._bm25_invalidation_lock = threading.Lock()

    def _node_index_store(self) -> Any:
        """Return the doc store when the DB node index serves BM25 (#541).

        The conditions are the search entry conditions of design 4.5: the
        store supports the index, ``OPENCRAB_BM25_DB_INDEX`` is not ``0``, and
        the index is ready in this code's format.
        """
        ds = self._doc_store
        if ds is None or os.getenv("OPENCRAB_BM25_DB_INDEX", "1") == "0":
            return None
        if getattr(ds, "supports_node_bm25", False) is not True:
            return None
        try:
            ready = ds.node_bm25_ready()
        except Exception as exc:  # noqa: BLE001 -- treat as not ready
            logger.debug("node BM25 readiness check failed: %s", exc)
            return None
        return ds if ready is True else None

    def _node_index_search(
        self,
        ds: Any,
        question: str,
        spaces: list[str] | None,
        limit: int,
        pack_ids: list[str],
        version: Any = None,
    ) -> tuple[list[dict[str, Any]], list[str]] | None:
        """Run one DB node index search; ``None`` means use the memory path."""
        try:
            result = ds.node_bm25_search(
                question, pack_ids=pack_ids, spaces=spaces, limit=limit,
                **({"version": version} if version is not None else {}),
            )
        except VersionEpochMismatchError:
            # #810 HS1 (design 13): the whole call ends with epoch_mismatch.
            raise
        except Exception as exc:  # noqa: BLE001 -- reported as a coverage warning
            from opencrab.stores._node_bm25_sqlite import UNAVAILABLE_WARNING, IndexIntegrityError

            reason = "query_failed"
            if isinstance(exc, IndexIntegrityError):
                reason = "integrity_failed"
                if len(exc.args) == 1 and type(exc.args[0]) is str:
                    prefix = "node BM25 index fails a serving check: "
                    conditions = (
                        ("stats row missing", "stats_missing"),
                        (r"index rows -?[0-9]+ differ from stats doc_count -?[0-9]+", "index_rows"),
                        (r"FTS docsize rows -?[0-9]+ differ from stats doc_count -?[0-9]+", "fts_rows"),
                        (r"FTS vocabulary empty while stats total_len is -?[0-9]+", "vocabulary_empty"),
                        (r"doc_nodes rows -?[0-9]+ differ from stats doc_count -?[0-9]+ with no pending rows",
                         "node_rows"),
                    )
                    for pattern, code in conditions:
                        if re.fullmatch(re.escape(prefix) + pattern, exc.args[0]):
                            reason = code
                            break
            logger.warning(
                "node BM25 index search error: reason=%s exception=%s", reason, type(exc).__name__
            )

            return [], [UNAVAILABLE_WARNING]
        if result is None:
            return None
        hits, warnings = result
        for hit in (*hits, *getattr(hits, "more", ())):
            hit["source"] = "bm25"
        return hits, list(warnings)

    def _memory_path_entered(self) -> None:
        """Run the invalidation the DB path skipped (design 4.4)."""
        with self._bm25_invalidation_lock:
            if self._bm25_invalidation_skipped:
                self._bm25.invalidate()
                self._bm25_invalidation_skipped = False

    # -- BM25 cache/worker state, forwarded to the extracted worker so the
    #    public/private surface (and tests pinning it) stays unchanged. --

    @property
    def _bm25_cache(self) -> Any:
        return self._bm25.cache

    @_bm25_cache.setter
    def _bm25_cache(self, value: Any) -> None:
        self._bm25.cache = value

    @property
    def _bm25_cache_size(self) -> int:
        # Read-only: cache_size is derived from the immutable Bm25CacheState
        # (state.indexed_rows), not an independent field. No caller in this
        # repo or its known consumers ever wrote it separately from `cache`
        # (a setter here previously forwarded to a nonexistent worker-level
        # setter and raised AttributeError on every assignment attempt; see
        # PR #418 review finding).
        return self._bm25.cache_size

    @property
    def _bm25_dirty(self) -> bool:
        return self._bm25.dirty

    @_bm25_dirty.setter
    def _bm25_dirty(self, value: bool) -> None:
        self._bm25.dirty = value

    @property
    def _bm25_debounce(self) -> float:
        return self._bm25.debounce

    @_bm25_debounce.setter
    def _bm25_debounce(self, value: float) -> None:
        self._bm25.debounce = value

    @property
    def _bm25_worker(self) -> threading.Thread | None:
        return self._bm25.thread

    def invalidate_bm25_cache(self) -> None:
        """Mark the BM25 index stale and schedule a debounced background rebuild.

        #541: while the DB node index serves searches, its triggers and write
        sync keep it fresh, so the memory invalidation is skipped and remembered.
        """
        from opencrab.stores._single_file import SharedSqliteFile

        shared = getattr(self._doc_store, "shared_file", None)
        pg_uow = getattr(self._doc_store, "_pg_uow", None)
        active = shared if isinstance(shared, SharedSqliteFile) and shared.in_unit_of_work else None
        # `active` 는 실 작업 단위에서 bool 이다. `is True` 는 속성을 흉내만 내는 대체 객체(MagicMock 등)가
        # 진행 중인 작업 단위로 오인되어 무효화가 영영 미뤄지는 일을 막는다.
        if active is None and pg_uow is not None and pg_uow.active is True:
            active = pg_uow
        if active is not None:
            with self._bm25_invalidation_lock:
                self._bm25_invalidation_skipped = True
            active.after_commit(self.invalidate_bm25_cache)
            return
        if self._node_index_store() is not None:
            with self._bm25_invalidation_lock:
                self._bm25_invalidation_skipped = True
            return
        self._bm25.invalidate()

    def _bm25_join(self, timeout: float | None = None) -> None:
        """Wait for any in-flight background rebuild to settle (tests/shutdown)."""
        self._bm25.join(timeout)

    def shutdown_bm25(self, timeout: float = 2.0) -> None:
        """Stop the background worker (called from server shutdown hooks)."""
        self._bm25.shutdown(timeout)

    def stop_bm25_worker(self, timeout: float | None = None) -> bool:
        """Stop the BM25 rebuild worker and wait until it ends (#568, #590).

        A server calls this before it closes the stores. A store that closes
        under a worker in mid-read leaves a thread that uses a closed store. The
        wait ends when the worker finishes its current round. ``timeout`` bounds
        the wait that follows the default wait of ``shutdown_bm25``. ``None``
        means no limit. Returns False when the worker still runs. The caller
        must then leave the stores open.
        """
        self.shutdown_bm25()
        worker = self._bm25_worker
        if worker is not None and worker.is_alive():
            logger.warning("BM25 rebuild worker still running; waiting for it before closing stores")
            self._bm25_join(timeout)
        return worker is None or not worker.is_alive()

    @observed("query")
    def query(
        self,
        question: str,
        *,
        pack_ids: list[str],
        full_scope: set[str] | None = None,
        spaces: list[str] | None = None,
        limit: int = 10,
        graph_depth: int = 1,
        use_bm25: bool = True,
        use_rerank: bool = True,
        use_fts: bool = True,
        version: Any = None,
        canonical_ids: bool = False,
        prefer_pack: bool = False,
    ) -> QueryOutcome:
        """
        Execute a hybrid query: vector + BM25 + graph expansion, then rerank.

        Parameters
        ----------
        question:
            Natural language question or search text.
        spaces:
            Optional list of space IDs to filter results.
        limit:
            Maximum number of results to return. Up to ``_SAME_SEARCH`` it cuts one ranking
            (#1485). The exceptions are in docs/ARCHITECTURE.md, "요청한 수와 순위".
        graph_depth:
            Neighbourhood expansion depth from vector-hit anchors.
        use_bm25:
            Include BM25 keyword results in the merge (default True).
        use_rerank:
            Apply RRF + BM25 cross-score reranking, mix in the similarity
            to the question (#1258) and raise the result whose name is nearly
            the question (#1292). The default is True. With a
            ``rerank_server`` the server then reads the first results and
            half of the rank comes from it (#663, docs/issue-663-rerank.md).
        canonical_ids:
            The caller adds a ``canonical`` block to each result, so the text of a
            node does not repeat its ``document_id`` (#1116).
        pack_ids:
            REQUIRED (#147). The caller's readable pack scope, already
            resolved -- see ``opencrab.pack.read_scope``. There is no
            default and no ``None``: a default would be a way to spell
            "search everything", the state #143 invariant 3 requires to be
            unrepresentable. An EMPTY list means the caller may read
            nothing and is answered with zero results without touching a
            store, which is also what keeps an empty scope from reaching
            the leg filters -- several of them read an empty pack set as
            "no filter, pass everything".

            ``include_unpackaged`` is gone. Rows belonging to no pack are
            outside every read scope (#143 invariant 5), so the only thing
            the parameter could still do was widen a scope past what the
            principal may read. The legs keep their own parameter for
            non-authorization callers; this method passes False.
        full_scope:
            All packs the caller can read. Check source references in these packs.
            If omitted, use only the searched packs.
        prefer_pack:
            Also search in the one pack that the results of ``pack_ids`` point to
            (``_vote``), and give the results of the two searches in turn
            (``_take_turns``) (#1205). ``selected_packs`` of the outcome names the pack.
            Results of other packs stay. The question is embedded once.

        Returns
        -------
        QueryOutcome — ``.results`` (list[QueryResult], descending score) plus
        ``.warnings`` (list[str]). Acts like the old bare list[QueryResult] for
        iteration/len/indexing (see QueryOutcome docstring), so existing callers
        that only care about results are unaffected. Results with the
        same stored bodies, or with versions of one session's text, can be folded
        into one. The rules
        and the exceptions are in docs/ARCHITECTURE.md, "질의 결과의 동일
        본문 접기". A later step can reorder the results to keep some BM25
        and FTS hits in the returned results. That step can also add a
        ``fusion:`` warning. The rules are in docs/ARCHITECTURE.md, "결합
        결과의 레그 상위". A ``question:`` warning names the article numbers (#664)
        and the names like "QX1400R" (#1302) of the question that no result has.

        ``version`` (#810 HS1) is the ``VersionScope`` that the entry resolved
        once for this call, or None outside a version store. Every leg gets the
        same coordinates. Revision results carry a ``version`` block, and nodes
        that a revision anchor reached carry ``arrivals``. A leg snapshot with
        another record line raises ``VersionEpochMismatchError`` for the whole call.
        """
        question = join_jamo(question)
        unread: set[str] = set()
        source_rows = _SourceRows(self._doc_store, unread)

        def read_node(node_id: str, packs: list[str]) -> dict[str, Any] | None:
            try:
                return self._read_node(node_id, packs)
            except Exception as exc:
                logger.debug("Node read for a result failed: %s", type(exc).__name__)
                unread.add(node_id)
                return None

        targets = _SourceTargets(self._graph, self._doc_store, pack_ids, full_scope)
        # A locator is private proof of a source row inside the caller's full
        # readable scope AND the searched packs. An absent full scope leaves
        # the searched packs as the only bound.
        proof_packs = PackScope(set(pack_ids) & (full_scope if full_scope is not None else set(pack_ids)))
        joins = prefer_pack and limit >= 1 and len(set(pack_ids)) > 1
        search = functools.partial(
            self._search, source_rows=source_rows, targets=targets, read_node=read_node,
            proof_packs=proof_packs, spaces=spaces,
            limit=max(limit, _VOTERS) if joins else limit,
            graph_depth=graph_depth, use_bm25=use_bm25, use_rerank=use_rerank, use_fts=use_fts, version=version,
            rare_tops_only=joins,
        )
        width = max(limit, _MODEL_READS)
        asks_model = use_rerank and self._rerank_server is not None and limit >= 1
        # Both searches of a query that joins use one embedding. Any query keeps it for the similarity (#1258).
        with _prepared_embeddings.reused(renew=not joins) as embed_no_more:
            if pack_ids:  # The word legs run while the server answers (#1254).
                _prepared_embeddings.start(self._vector, question)
            found = wide = search(question, pack_ids)
            chosen = _vote(found.items, question) if prefer_pack else None
            if joins:
                own, failed = _Found([], []), []
                if chosen is not None:
                    embed_no_more()
                    try:
                        own = search(question, [chosen["pack_id"]])
                    except ReadError as exc:
                        if exc.error != _leg_failure.SEARCH_FAILED:
                            raise
                        failed = [_PREFERRED_PACK_FAILED]
                # Also without a second ranking: the first search ranked for a wider window than ``limit``.
                if asks_model:
                    wide = _take_turns(found, own, limit, width)
                    wide.warnings += failed
                found = _take_turns(found, own, limit)
                found.warnings += failed
        if not pack_ids:
            return QueryOutcome([], found.warnings)
        show = functools.partial(
            self._shown, question=question, pack_ids=pack_ids, spaces=spaces, limit=limit, version=version,
            canonical_ids=canonical_ids, source_rows=source_rows, proof_packs=proof_packs,
            find_article=functools.partial(
                _find_article, functools.partial(search, limit=_ARTICLE_HITS, words_only=True),
                [[chosen["pack_id"]], pack_ids] if joins and chosen is not None else [pack_ids],
            ),
            # Two steps can need the same node, and so can the answer after a failed model. Each node is read once.
            read_shown=functools.cache(
                lambda key: targets.nodes[key] if key in targets.nodes else read_node(key, pack_ids)
            ),
        )
        outcome = None
        if asks_model:
            # ``_shown`` writes into what it gets, and ``found`` must stay whole for the answer without the model.
            wide = replace(wide, warnings=[*wide.warnings], parts={**wide.parts}, arrivals={**wide.arrivals})
            if not joins:  # ``_take_turns`` counted for this width already.
                wide.warnings = [w for w in wide.warnings if "fusion: " not in w]
                wide.warnings += _fusion_line(wide.leg_tops, wide.items[:width])
            try:
                outcome = show(wide, model=self._rerank_server)
            except RerankFailedError:
                found.warnings.append(_MODEL_FAILED)
        if outcome is None:
            outcome = show(found)
        outcome.selected_packs = [chosen] if chosen is not None else []
        outcome.tell_unread(unread)
        return outcome

    def _search(
        self,
        question: str,
        pack_ids: list[str],
        *,
        source_rows: _SourceRows,
        targets: _SourceTargets,
        read_node: Callable[[str, list[str]], dict[str, Any] | None],
        proof_packs: PackScope,
        spaces: list[str] | None,
        limit: int,
        graph_depth: int,
        use_bm25: bool,
        use_rerank: bool,
        use_fts: bool,
        version: Any,
        rare_tops_only: bool,
        words_only: bool = False,
    ) -> _Found:
        """Search the legs in ``pack_ids`` and rank what they found. See ``query`` for the parameters.

        ``proof_packs`` bounds the source rows that can prove a locator: the
        caller's full readable scope AND the packs of the query. ``rare_tops_only``
        (#1238) keeps a lexical top hit in the window only when it holds a rare name.
        ``words_only`` (#1458) asks neither the vector leg nor the graph, and gives all that the word legs found.
        """
        result_lists: list[list[dict[str, Any]]] = []
        # #810 HS1: pass the scope to a leg only when it exists, so a leg that a
        # test or a caller replaced keeps its old signature outside a version store.
        vkw: dict[str, Any] = {"version": version} if version is not None else {}
        arrivals_by_node: dict[str, list[dict[str, Any]]] = {}
        include_unpackaged = False
        profile = _profile_for_query(question, limit if words_only or limit > _SAME_SEARCH else _VOTERS, graph_depth)

        # #51: the warnings are a local list. This object serves many requests at once, so a
        # list on the instance would mix their warnings.
        warnings: list[str] = []
        if unknown := [name for name in spaces or [] if name not in SPACES]:
            # #1148: the REST and CLI entries have no schema that refuses the name.
            warnings.append(
                f"spaces filter: no space has the name {', '.join(map(repr, unknown))}; "
                f"the spaces are {', '.join(SPACES)}"
            )

        # #147: an empty scope is answered here, before any store call. Two
        # reasons it has to be this early rather than inside each leg:
        # `_build_where` has no way to express "match nothing" (it
        # returns None, i.e. no filter, when it has no clauses), and the
        # graph/BM25 helpers historically read an empty pack set as "no
        # filter". Returning first makes both unreachable with an empty
        # scope instead of relying on each of them to be defensive.
        if not pack_ids:
            return _Found([], warnings)

        # #1128: a leg that could not search adds its line, and the other legs go on. A leg
        # that was not asked for, or that the store does not have, is in neither count.
        searched = failed = 0

        # #1254: the two word legs run first, while the embedding server answers. They need no
        # result of the vector leg. The merge and the warnings keep the order vector, BM25, FTS.
        word_warnings: list[str] = []
        # --- Stage 1: BM25 keyword search ---
        bm25_hits: list[dict[str, Any]] = []
        if use_bm25 and self._doc_store is not None:
            bm25_hits, bm25_warnings = self._bm25_search_with_warnings(
                question, spaces, profile.bm25_limit,
                pack_ids=pack_ids, include_unpackaged=include_unpackaged, **vkw,
            )
            word_warnings.extend(bm25_warnings)
            if _leg_failure.bm25_failure(bm25_warnings):
                failed += 1
            else:
                searched += 1

        # --- Stage 1b: FTS5 keyword search over doc bodies (capability-gated) ---
        fts_hits: list[dict[str, Any]] = []
        if use_fts:
            try:
                fts_hits = self._fts_search(
                    question, spaces, profile.bm25_limit,
                    pack_ids=pack_ids, include_unpackaged=include_unpackaged, **vkw,
                )
                searched += bool(getattr(self._doc_store, "supports_keyword", False))
            except LegFailedError as exc:
                word_warnings.append(exc.warning)
                failed += 1
        # #1302: a leg that did not run, or that cannot tell, gives None.
        counted = [getattr(hits, "absent_names", None) for hits in (bm25_hits, fts_hits)]
        absent = frozenset() if None in counted else counted[0] & counted[1]

        most = _profile_for_query(question, 10**6, graph_depth)
        # #1365: for each search that gave all the rows it may read, whether a limit above _SAME_SEARCH reads more.
        stopped = [profile.bm25_limit < most.bm25_limit for hits in (bm25_hits, fts_hits) if len(hits) >= profile.bm25_limit]

        # Keep the hits until their result ids are known (#1322, #1343).
        word_counts = _word_counts(bm25_hits)
        named_hits: list[dict[str, Any]] = []
        if use_rerank:
            bm25_hits, fts_hits, named_hits = _with_sure_names(bm25_hits, fts_hits)

        # --- Stage 2: Vector similarity search ---
        # #709: the store asks for the vector of the question in this thread, and a vector that
        # another thread made (#1254) is recorded here when the store takes it. So the
        # thread-local trace sees which backend made the query vector. The
        # vector leg retries only after a failed store call, so when it returns
        # hits, the last successful embedding is the one behind them. Without
        # hits there are no vector scores, so there is nothing to warn about.
        vector_hits: list[QueryResult] = []
        vector_searched = False
        with fallback_trace() as embed_trace:
            try:
                if not words_only:
                    vector_hits = self._vector_search(
                        question, spaces, profile.vector_limit,
                        pack_ids=pack_ids, include_unpackaged=include_unpackaged,
                        warnings=warnings, **vkw,
                    )
                    vector_searched = True
                    searched += 1
            except LegFailedError as exc:
                warnings.append(exc.warning)
                failed += 1
                if version is not None:
                    # The word legs read before the wait, and this leg read nothing (#1254).
                    version.check_epoch_now()
        if len(vector_hits) >= profile.vector_limit:
            stopped.append(profile.vector_limit < most.vector_limit)
        grows = any(stopped) if stopped else None
        if vector_hits and embed_trace.last_from_fallback:
            warnings.append(_EMBED_FALLBACK_WARNING)
        changed = targets.resolve(vector_hits, fts_hits, bm25_hits, version)
        named = [hit["node_id"] for hit in named_hits]
        if targets.failed:
            warnings.append("source references: lookup failed, using source ids for the affected rows")

        # #1371: an ordinary row has no history, but a question about a time keeps what the legs found.
        renew = version is None or not version.given
        if renew:
            source_rows.forget_changed(chain(
                ((hit.source_id, hit.text) for hit in vector_hits if not _result_text.is_node_document(hit.source_id, hit.metadata)),
                ((hit.get("source_id"), hit.get("text")) for hit in fts_hits),
            ))
        if vector_hits:
            vector_items = []
            for result in vector_hits:
                item = {**result.to_dict(), _ROW_ID: result.source_id}
                node_row = _result_text.is_node_document(result.source_id, result.metadata)
                # The index text of a node is never the text of a source with its id (#1249).
                found = _with_row(item, source_rows, result.source_id, proof_packs, spaces, renew and not node_row)
                source_space = (found or {}).get(_ROW_METADATA, {}).get("space")
                if node_row and (
                    found is None or _PRIVATE_PROVENANCE not in found
                    # That text can also be the one of a source that the question leaves out.
                    or (spaces and source_space and source_space not in spaces)
                ):
                    found = {**item, _NODE_DOCUMENT: True}
                vector_items.append(found)
            vector_hits = [result for result, item in zip(vector_hits, vector_items) if item is not None]
            result_lists.append(_tag_fold_bodies([item for item in vector_items if item is not None]))

        if bm25_hits:
            result_lists.append(bm25_hits)
        if fts_hits:
            fts_hits = [
                found for hit in fts_hits
                if (found := _with_row(hit, source_rows, hit.get("source_id"), proof_packs, spaces, renew)) is not None
            ]
            result_lists.append(_tag_fold_bodies(fts_hits))
        warnings += word_warnings
        if failed and not searched:
            raise ReadError(_leg_failure.SEARCH_FAILED, _leg_failure.SEARCH_FAILED_DETAIL)

        # --- Stage 3: Graph expansion from vector/BM25/FTS anchor nodes ---
        graph_results: list[QueryResult] = []
        anchor_ids = _ordered_unique(
            [hit.node_id for hit in vector_hits if hit.node_id]
            + [hit.get("node_id") for hit in bm25_hits]
            + [hit.get("node_id") for hit in fts_hits],
            profile.anchor_limit,
        )
        if anchor_ids and not words_only:
            graph_results = self._graph_expand(
                anchor_ids, profile.graph_depth, profile.graph_limit,
                pack_ids=pack_ids, include_unpackaged=include_unpackaged,
                spaces=spaces, max_anchors=profile.max_expand_anchors, warnings=warnings,
                **({"version": version, "arrivals": arrivals_by_node} if version is not None else {}),
            )
            if graph_results:
                result_lists.append([r.to_dict() for r in graph_results])

        parts_by_node = _collect_parts(result_lists, first_only=not use_rerank)

        # --- Stage 4: Rerank ---
        if use_rerank and result_lists:
            reranker = _get_reranker()()
            # #482: no cut here. The rerank cap applies after the fold
            # below, so it counts folded results.
            merged = reranker.rerank(question, result_lists, top_k=None, counts=word_counts)
            if vector_searched:
                similar = self._similarities(
                    question, merged, vector_hits, fts_hits, pack_ids=pack_ids, spaces=spaces, version=version, changed=changed,
                )
                # 드문 식별자를 찾았으면 낮은 유사도가 그 단서를 밀어내지 않게 기존 평균을 쓴다(#1322, #1335).
                has_identifier = bool(named) and any(item["node_id"] in named for item in merged)
                # 유사도로는 제38조와 제138조를 가르지 못하므로, 물은 조문이나 별표를 찾았을 때도 같다(#1432).
                has_identifier = has_identifier or _article_refs.has_own_word(question, (item.get("text") or "" for item in merged))
                cover = 1.0 if has_identifier else merged.cover
                merged = by_similarity(mix_similarity(merged, similar, cover), question, similar)
                if similar and not vector_hits and embed_trace.last_from_fallback:
                    warnings.append(_EMBED_FALLBACK_WARNING)  # #709: without a vector hit the line above is not there.
            merged = raise_named(merged, question, bm25_hits)
            merged = raise_sure(merged, named)
            rerank_cap: int | None = profile.rerank_limit
        else:
            rerank_cap = None
            # Flat merge without reranking. #61: each leg's raw score comes
            # from a different scale (vector similarity, BM25, FTS5 rank,
            # graph edge weight), so sorting the concatenated lists by raw
            # score lets whichever leg happens to produce the largest raw
            # numbers dominate the merge regardless of relevance.
            #
            # This normalization promises leg-to-leg SCALE alignment only.
            # It does not promise relevance: which document ends up
            # relevant is decided upstream, by what each leg found, not by this
            # merge step.
            # Making that split explicit turns two merge-order effects into
            # deterministic rules instead of incidental behaviour:
            # (1) When two or more legs each contribute a top item that
            #     normalizes to 1.0, the tie is broken by leg-merge order
            #     (the list above: vector, bm25, fts, graph -- vector
            #     wins). This is a stated rule, not a side effect, and is
            #     pinned by a dedicated test (see #397 design doc s.6).
            # (2) When the same node_id appears in more than one leg, only
            #     the first leg's (normalized) score is kept and later
            #     occurrences are dropped. This dedup rule predates this
            #     change and is unchanged here.
            #     #482: the dropped occurrence's stored bodies still join the
            #     kept item's fold key (a union), so a node is folded only
            #     with nodes that collected the same set of stored bodies.
            with span("merge.flat"):
                seen: dict[str | None, dict[str, Any]] = {}
                merged = []
                for lst in result_lists:
                    leg_max = max((item.get("score") or 0.0) for item in lst) if lst else 0.0
                    for item in lst:
                        kept = seen.get(item.get("node_id"))
                        if kept is not None:
                            if item.get(_FOLD_BODIES):
                                kept[_FOLD_BODIES] = (
                                    kept.get(_FOLD_BODIES, frozenset()) | item[_FOLD_BODIES]
                                )
                            # Keep the first score. ResultParts supplies the displayed body and its proof.
                            continue
                        seen[item.get("node_id")] = item
                        item["raw_score"] = item.get("score", 0.0)
                        item["score"] = (item["raw_score"] / leg_max) if leg_max > 0 else 0.0
                        merged.append(item)
                merged.sort(key=lambda x: x.get("score", 0.0), reverse=True)

        # --- Stage 5: Fold identical stored bodies (#482) and versions of a session (#1152) ---
        # Contract: docs/ARCHITECTURE.md, "질의 결과의 동일 본문 접기".
        if self._tag_shown_bodies(merged, parts_by_node, pack_ids, source_rows, proof_packs, spaces, version):
            warnings.append(_leg_failure.FOLD_FAILED)
        self._tag_sessions(merged, read_node)
        merged = _fold_identical_bodies(merged)
        if words_only:
            return _Found(merged, warnings, parts_by_node)

        # --- Stage 6: Keep leg top hits in the returned window (#556, #571) ---
        # Contract: docs/ARCHITECTURE.md, "결합 결과의 레그 상위".
        place_ids: list[str] = []
        leg_tops: list[str] = []
        if limit >= 1:
            window = limit if rerank_cap is None else min(limit, rerank_cap)
            # BM25 1st, FTS 1st, BM25 2nd, FTS 2nd: the window cap keeps the
            # first hits before any second hit.
            lexical = chain.from_iterable(zip_longest(*(
                [h.get("node_id") if h.get(RARE_NAME) or not rare_tops_only else None for h in hits[:_LEXICAL_TOP_DEPTH]]
                for hits in (bm25_hits, fts_hits)
            )))
            place_ids = [*dict.fromkeys(node_id for node_id in (*named, *lexical) if node_id)]
            # The first ``_VOTERS`` places choose the pack, so the kept hits do not depend on ``limit`` (#1485).
            merged = _reserve_leg_tops(merged, place_ids, min(window, _VOTERS))
            # #1275: only a first hit of a lexical leg counts. The caller can do nothing about the others.
            ranked = {node_id for item in merged for node_id in _held_ids(item)}
            leg_tops = [node_id for hits in (bm25_hits, fts_hits) if hits and (node_id := hits[0].get("node_id")) in ranked]
            warnings += _fusion_line(leg_tops, merged[:window])
        if rerank_cap is not None:
            # A search leg can stop at the same number, so the full list does not tell whether more match.
            if limit > rerank_cap and len(merged) >= rerank_cap:
                warnings.append(_RERANK_LIMIT.format(rerank_cap))
            merged = merged[:rerank_cap]
        return _Found(merged, warnings, parts_by_node, arrivals_by_node, rerank_cap, place_ids, leg_tops, grows, absent)

    def _shown(
        self,
        found: _Found,
        *,
        question: str,
        pack_ids: list[str],
        spaces: list[str] | None,
        limit: int,
        version: Any,
        canonical_ids: bool,
        source_rows: _SourceRows,
        proof_packs: PackScope,
        read_shown: Callable[[str], dict[str, Any] | None],
        model: RerankServer | None = None,
        find_article: Callable[..., tuple[dict[str, Any], _Found] | None] | None = None,
    ) -> QueryOutcome | None:
        """The first ``limit`` ranked items as results. See ``query`` for the parameters.

        With ``model`` the first ``_MODEL_READS`` items get their order from it before the cut at
        ``limit``. The answer is None when none of them has a text, and ``RerankFailedError``
        passes through: ``found`` then holds changes for the wider window and is of no more use.
        """
        # First of all: the steps below use the id of the shown node.
        merged = self._with_session_texts(
            found, limit, read_shown, source_rows, proof_packs, spaces, _MODEL_READS if model is not None else 0)
        warnings, parts_by_node, arrivals_by_node = found.warnings, found.parts, found.arrivals

        # #810 HS1 (design 8.2): one version block per revision result of the returned
        # window, folded members included. The cost is bound by the returned results.
        blocks: dict[str, dict[str, Any]] = {}
        if version is not None and version.present:
            ids = [item.get("node_id") for item in merged]
            ids += [m.get("node_id") for item in merged for m in (item.get(_FOLDED_MEMBERS) or [])]
            blocks = version.blocks(i for i in ids if is_revision(i))

        unread: set[str] = set()  # The revisions whose node gave no answer about its origin.

        def text_of(
            item: dict[str, Any], canonical: bool, *, ranking: bool = False, current: bool = False,
        ) -> tuple[Any, ...]:
            """The text that a result shows, and what the other fields of the result need from it.

            ``current`` reads the node again (#1371). A result has its node read for its relations anyway.
            """
            metadata = dict(item.get("metadata") or {})
            # #1092: the merged metadata can hold the origin of another row, so the shown rows give it below.
            metadata.pop(_provenance.KEY, None)
            if "pack_id" not in metadata:
                # #147: scope_pack_id, not infer_pack_id. Every result here
                # already passed a strict pack check; reporting an id derived
                # by the looser path-inference rule would surface a value no
                # access decision was made on.
                pid = scope_pack_id(item)
                if pid:
                    metadata["pack_id"] = pid
            # Without a node or the text of a row, the merged text is empty.
            text, provenance = item.get("text"), item.get(_PRIVATE_PROVENANCE)
            node_unread = node_has_rest = False
            cut_proofs: list[dict[str, str] | None] = []
            node_id = item.get("node_id")
            parts = parts_by_node.get(node_id) if node_id else None
            node_props: dict[str, Any] | None = None
            revision = node_id in blocks
            read_node = functools.partial(read_shown, node_id)
            if parts is not None and (parts.from_node or (not ranking and parts.bodies)):
                if not parts.bodies:
                    parts = _with_own_source(
                        node_id, parts, metadata, read_node, source_rows, proof_packs,
                        spaces=None if revision else spaces, revision=revision,
                    )
                if current and not revision and (version is None or not version.given):
                    parts = _with_current_node(node_id, parts, read_node)
                if not ranking:
                    metadata = parts.visible_metadata(metadata, QUERY_FIELD_CHAR_LIMIT)
                # #1068: the ranking text of a node is not for a reader.
                shown_text = _result_text.show(
                    node_id, parts, metadata, read_node, QUERY_FIELD_CHAR_LIMIT, canonical,
                    ranking=ranking,
                )
                text, provenance = shown_text.text, shown_text.proof
                node_unread, node_has_rest = shown_text.incomplete, shown_text.node_has_rest
                cut_proofs = shown_text.cut_proofs
                node_props = shown_text.props
                metadata |= shown_text.dates
            return text, metadata, parts, node_props, provenance, node_unread, node_has_rest, cut_proofs

        relevance: list[float] = []
        if model is not None:
            # Every entry asks with the same text, whatever its ``canonical_ids`` is. The dates stay in it.
            ranked = self._ranked_by_model(model, question, merged, lambda item: text_of(item, True, ranking=True)[0])
            if ranked is None:
                return None
            relevance = [item[_RELEVANCE] for item in ranked if item.get(_RELEVANCE) is not None]
            # A record can stay beside a text that it could not join. The new order can leave that text outside
            # the answer, and then the text takes the place of the record. The model read the record there.
            merged = self._with_session_texts(
                replace(found, items=ranked), limit, read_shown, source_rows, proof_packs, spaces)

        def shown_parts(item: dict[str, Any], node_id: str) -> _result_text.ResultParts | None:
            # The result shows the source row of a node also when no leg found the row.
            if (parts := parts_by_node.get(node_id)) is None or parts.bodies:
                return parts
            revision = node_id in blocks
            return _with_own_source(
                node_id, parts, {**(item.get("metadata") or {}), "pack_id": scope_pack_id(item)},
                functools.partial(read_shown, node_id), source_rows, proof_packs,
                spaces=None if revision else spaces, revision=revision)

        def read_inside(node_id: str) -> dict[str, Any] | None:
            """The node, but nothing when it is not in ``spaces`` now."""
            node = read_shown(node_id)
            space = node_space(node.get("space"), node.get("node_type") or "") if node and spaces else None
            return node if space is None or space in spaces else None

        def inside(item: dict[str, Any], member: bool) -> bool:
            """Whether ``item`` tells something in ``spaces`` (#1486). A member shows the node of its search, if any."""
            node_id = item.get("node_id")
            parts = None if node_id in blocks else parts_by_node.get(node_id)
            if parts is None or not parts.from_node or (member and parts.props is not None) or (
                    read_inside(node_id) is read_shown(node_id)):
                return True
            parts = shown_parts(item, node_id)
            parts_by_node[node_id] = _result_text.ResultParts(bodies=parts.bodies, rows=parts.rows, keyword_row=parts.keyword_row)
            return bool(parts.bodies)

        not_searched: list[str] = []
        if find_article is not None:
            before = merged
            merged, not_searched = _with_asked_articles(
                question, merged, found, limit, len(set(pack_ids)) > 1, find_article, shown_parts, read_inside)
            if merged is not before and version is not None and version.present:
                blocks |= version.blocks(i for item in merged for i in _held_ids(item) if is_revision(i) and i not in blocks)
        ranked_count = len(merged)
        read_told = read_shown
        if spaces and (version is None or not version.given):
            read_told = read_inside
            ranked, merged = merged, []
            for item in ranked:
                held: list[dict[str, Any]] = []
                for each in (item, *(item.get(_FOLDED_MEMBERS) or ())):
                    if inside(each, bool(held)):
                        held.append(each)
                if held:  # A member takes the place of a result that is not in ``spaces``.
                    place = {key: value for key, value in item.items() if key in _PLACE_KEYS or key == _FOLDED_VERSIONS}
                    merged.append({**held[0], **place, _FOLDED_MEMBERS: held[1:]})
        links = self._result_links(merged, pack_ids, spaces, warnings)

        def to_result(item: dict[str, Any], most: float = math.inf, *, member: bool = False) -> QueryResult:
            # The score of a place can go down after the fold (#1205, #663), and what it holds goes with it.
            score = min(most, item.get("rerank_score") or item.get("score", 0.0))
            text, metadata, parts, node_props, provenance, node_unread, node_has_rest, cut_proofs = text_of(
                item, canonical_ids, current=not member)
            node_id = item.get("node_id")
            revision = node_id in blocks
            metadata = public_properties(metadata)
            row_document_id = None
            if parts is None:
                origin = _row_origin(item)
            else:
                if node_props is None and (revision or parts.all_proven()):
                    # The status of a claim comes from here too (#1463). ``origin`` below takes the address of
                    # the node only when the source rows tell none (#1120, #1149).
                    node_props = (read_shown if revision else read_inside)(node_id)
                    # #1295: a result tells the dates of its node, whatever leg found it.
                    metadata |= _result_text.missing_dates(metadata, parts, node_props, QUERY_FIELD_CHAR_LIMIT)
                    if node_props is None and revision and not _provenance.tells_address(
                            parts.visible_origins(QUERY_FIELD_CHAR_LIMIT)):
                        unread.add(node_id)
                pack_id = metadata.get("pack_id")
                rows = parts.visible_rows(QUERY_FIELD_CHAR_LIMIT)
                if rows and parts.of_pack(pack_id):
                    row_document_id = rows[0][1].get("document_id")
                if node_props is not None and not parts.of_pack(node_props.get("pack_id") or pack_id):
                    node_props = None
                origin = _result_text.origin(node_id, parts, node_props, pack_id, QUERY_FIELD_CHAR_LIMIT)
            if origin:
                metadata[_provenance.KEY] = origin
            node_type = (parts.node_type if parts is not None else None) or (node_props or {}).get("node_type")
            _claim_status.show_status(metadata, node_type, node_props)  # #1090
            members = item.get(_FOLDED_MEMBERS) or []
            member_results = [to_result(each, score, member=True) for each in members]
            # #1152: the versions share most of their text, so only the ids are given.
            versions = [
                {"node_id": other["node_id"], "score": min(score, other.get("rerank_score") or other.get("score", 0.0))}
                for other in item.get(_FOLDED_VERSIONS) or []
            ]
            result = QueryResult(
                source=item.get("source", "hybrid"),
                node_id=node_id,
                score=score,
                text=text,
                metadata=metadata,
                graph_context=(
                    links.get((item.get(_RECORD) or {}).get("node_id")) or links.get(node_id) or item.get("graph_context")
                ),
                # #61: only the flat-merge branch sets "raw_score" on the
                # item dict. A reranked item has no single per-leg raw
                # score, so this is None for use_rerank=True results.
                raw_score=item.get("raw_score"),
                folded_count=len(members) + len(versions),
                provenance=dict(provenance) if isinstance(provenance, dict) else None,
                node_unread=node_unread,
                node_has_rest=node_has_rest,
                folded_members=member_results,
                source_id=item.get("source_id"),
                row_document_id=row_document_id,
                cut_proofs=cut_proofs,
                version=blocks.get(item.get("node_id")) if blocks else None,
                arrivals=arrivals_by_node.get(item.get("node_id")) if arrivals_by_node else None,
                relevance=item.get(_RELEVANCE),
            )
            if members or versions:
                for member in member_results:
                    member.text_repeated = _repeats(member, result)
                metadata[_FOLD_METADATA_KEY] = {
                    "count": len(members) + len(versions),
                    "members": [member.to_dict() for member in member_results],
                    **({"versions": versions} if versions else {}),
                }
            return result

        # Convert back to QueryResult
        with span("result_convert"):
            results: list[QueryResult] = []
            for item in merged:  # A kept hit can stand before a higher score (#1485). The scores still go down.
                results.append(to_result(item, results[-1].score if results else math.inf))
        self._add_relations(results, pack_ids, spaces, read_shown, warnings)
        if not self._graph.available:  # A closed store has its own line already.
            unread = set()
        if unread:
            warnings.append(_leg_failure.revisions_unread(len(unread)))
        # The best of all that the model read, so a small ``limit`` changes nothing.
        if self._min_relevance is not None and relevance and max(relevance) < self._min_relevance:
            warnings.append(_LOW_RELEVANCE)
        # An unreadable node can hide a number. _stored_texts checks even the properties we omit from the text.
        if self._reference_warning and limit >= _article_refs.MIN_WINDOW and results and all(
            r.text or (r.node_id and read_shown(r.node_id) is not None) for r in results
        ):
            def read_source(node_id: str) -> tuple[dict[str, str], Mapping[str, Any]] | None:
                """The source row, but nothing when a result cannot show it (``_with_own_source``, #1505)."""
                found = _proven_source(source_rows, node_id, proof_packs)
                outside = found and spaces and node_id not in blocks and found[1]["metadata"].get("space") not in spaces
                return None if outside else found

            def stored(items: list[dict[str, Any]], shown: list[QueryResult]) -> Iterator[str]:
                return self._stored_texts(items, shown, parts_by_node, read_told, read_source)

            absent = _article_refs.missing(
                question, (as_asked(question, text) for text in stored(merged, results)),
                _article_refs.model_names(question, found.absent_names))
            absent += _article_refs.of_other_laws(
                question, (stored([item], [result]) for item, result in zip(merged, results)))
            for line, names in (
                (_REFERENCE_MISSING, [name for name in absent if name not in not_searched]), (_REFERENCE_NOT_SEARCHED, not_searched),
            ):
                if names:
                    named, more = ", ".join(names[:_REFERENCES_NAMED]), len(names) - _REFERENCES_NAMED
                    warnings.append(line.format(f"{named} and {more} more" if more > 0 else named))
        told = _RERANK_LIMIT.partition("{")[0]
        if found.grows is not None and ranked_count < limit and not any(told in w for w in warnings):
            warnings.append(_ROWS_LIMIT.format(limit) + _FIND_MORE[found.grows])
        return QueryOutcome(results=results, warnings=warnings, _told=unread)

    @observed("query.model")
    def _ranked_by_model(
        self, model: RerankServer, question: str, items: list[dict[str, Any]], text_of: Callable[[dict[str, Any]], Any],
    ) -> list[dict[str, Any]] | None:
        """``items`` with the first ``_MODEL_READS`` in the joined order of this ranking and the model (#663).

        The sum of ``1 / (60 + rank)`` in both decides, and this ranking decides an equal sum.
        An item without a text is last for the model. The scores stay with the places, the
        highest first. None when no item has a text.
        """
        head = items[:_MODEL_READS]
        texts = [str(text_of(item) or "")[:_MODEL_CHARS] for item in head]
        asked = [place for place, text in enumerate(texts) if text.strip()]
        if not asked:
            return None
        given = dict(zip(asked, model.scores(question, [texts[place] for place in asked])))
        by_model = sorted(range(len(head)), key=lambda place: (place not in given, -given.get(place, 0.0)))
        share = {place: 1 / (_RRF_K + rank) for rank, place in enumerate(by_model, 1)}
        order = sorted(range(len(head)), key=lambda place: (-(1 / (_RRF_K + place + 1) + share[place]), place))
        # A hit that the window kept (#556) can stand before a higher score.
        scores = sorted((item.get("rerank_score") or item.get("score") or 0.0 for item in head), reverse=True)
        return [
            {**head[place], "score": score, "rerank_score": score, _RELEVANCE: given.get(place)}
            for place, score in zip(order, scores)
        ] + items[_MODEL_READS:]

    @staticmethod
    def _stored_texts(
        items: list[dict[str, Any]],
        results: list[QueryResult],
        parts_by_node: Mapping[str, _result_text.ResultParts],
        read_node: Callable[[str], dict[str, Any] | None],
        read_source: Callable[[str], tuple[dict[str, str], Mapping[str, Any]] | None],
    ) -> Iterator[str]:
        """All that the results say, with the whole stored texts behind them (#664).

        A text that only joins source rows says no more than the rows, so the rows come in its
        place. A folded version shows its id only,
        and its text counts too, also when no leg found it. The node counts because the MCP entry
        adds its document id later.
        """
        def shown(result: QueryResult) -> Iterator[str]:
            fold = _FOLD_METADATA_KEY if result.folded_count else None  # The members come below.
            metadata = {key: value for key, value in result.metadata.items() if key != fold}
            yield from _article_refs.strings([
                result.node_id, metadata, result.graph_context, result.version, result.row_document_id])
            parts = parts_by_node.get(result.node_id) if result.node_id else None
            if parts is None or parts.from_node or not parts.bodies:
                yield from _article_refs.strings(result.text)
            for member in result.folded_members:
                yield from shown(member)

        for result in results:
            yield from shown(result)
        for node_id in dict.fromkeys(node_id for item in items for node_id in _held_ids(item)):
            if (parts := parts_by_node.get(node_id)) is not None:
                yield node_id
                yield from (body for body, _proof in parts.bodies)
                yield from _article_refs.strings([public_properties(dict(row)) for row in parts.rows.values()])
                if not parts.bodies and (source := read_source(node_id)) is not None:
                    yield from _article_refs.strings([source[1]["text"], source[1]["metadata"]])
                yield from _article_refs.strings(public_properties(dict(parts.props or {})))
                yield from _article_refs.strings(public_properties(dict(read_node(node_id) or {})))

    @observed("query.links")
    def _result_links(
        self, shown: list[dict[str, Any]], pack_ids: list[str], spaces: list[str] | None, warnings: list[str]
    ) -> dict[str, dict[str, Any]]:
        """The graph context of each result that has a stored edge to another result (#1151).

        The graph leg drops a neighbour that another leg already found, and its edge too.
        This runs after the rank is final, because the reranker reads ``graph_context``.
        A folded result is a result here. A result without a context gets one edge: an edge
        that no result shows yet comes first, then the heavier relation, then the edge to the
        higher result. A context of the graph leg keeps its values. In both, ``more_edges``
        counts the other edges of the node to results of this query. A session record that gave
        its place to a text (#1217) still stands in that place with its edges.
        """
        items = [each for item in shown for each in (item, *(item.get(_FOLDED_MEMBERS) or []))]
        records = {item["node_id"]: record for item in items if (record := item.get(_RECORD))}
        items.extend(records.values())
        ranks: dict[str, int] = {}
        for item in items:
            node_id = item.get("node_id")
            if isinstance(node_id, str) and node_id and not is_revision(node_id):
                ranks.setdefault(node_id, len(ranks))
        for text_id, record in records.items():
            # An id with the prefix of a revision has no rank and no edge here.
            if text_id in ranks:
                ranks[record["node_id"]] = ranks[text_id]
        if len(ranks) < 2 or not self._graph.available:
            return {}
        try:
            edges = self._graph.edges_among_scoped(list(ranks), pack_ids, spaces)
        except Exception as exc:
            logger.warning("Reading the edges between the results failed: %s", type(exc).__name__)
            warnings.append(_leg_failure.LINKS_FAILED)
            return {}
        by_node: dict[str, list[tuple[tuple[str, str, str], str, str]]] = {}
        for edge in edges:
            key = (edge["from_id"], edge["relation"], edge["to_id"])
            by_node.setdefault(key[0], []).append((key, key[2], edge["from_type"]))
            by_node.setdefault(key[2], []).append((key, key[0], edge["to_type"]))
        given = {
            (ends.get("from_id"), context.get("relation_type"), ends.get("to_id"))
            for item in items if (context := item.get("graph_context")) and (ends := context.get("edge_endpoints"))
        }
        links: dict[str, dict[str, Any]] = {}
        for item in items:
            node_id = item.get("node_id")
            own = by_node.get(node_id)
            if not own:
                continue
            context = item.get("graph_context")
            if context:
                ends = context.get("edge_endpoints") or {}
                key = (ends.get("from_id"), context.get("relation_type"), ends.get("to_id"))
            else:
                key, other, node_type = min(own, key=lambda entry: (
                    entry[0] in given, -_EDGE_WEIGHTS.get(entry[0][1].upper(), _DEFAULT_EDGE_SCORE),
                    ranks[entry[1]], entry[0],
                ))
                given.add(key)
                context = {
                    "anchor_id": other,
                    "labels": [node_type],
                    "relation_type": key[1],
                    "relationship_types": [key[1]],
                    "depth": 1,
                    "edge_endpoints": {"from_id": key[0], "to_id": key[2]},
                }
            more = sum(entry[0] != key for entry in own)
            links[node_id] = {**context, "more_edges": more} if more else context
        return links

    @observed("query.relations")
    def _add_relations(
        self, results: list[QueryResult], pack_ids: list[str], spaces: list[str] | None,
        read_shown: Callable[[str], dict[str, Any] | None], warnings: list[str],
    ) -> None:
        """Give the stored relations of its node to each result that is not a source (#1151).

        A related node seldom comes high enough to be a result, and an answer without it looks as if
        nothing is related. The rank is final here and does not change. The neighbours, their order
        and their scope are those of the graph leg. ``find_neighbors`` gives one edge for a neighbour,
        so the other edges to the same nodes come from a second read, after the first ones.
        """
        tried = failed = 0
        errors: set[str] = set()
        for result in results:
            node_id = result.node_id
            node = read_shown(node_id) if node_id and not is_revision(node_id) else None
            if node is None or node_space(node.get("space"), node.get("node_type") or "") in _SOURCE_SPACES:
                continue
            if (result.metadata.get("pack_id") or node.get("pack_id")) != node.get("pack_id"):
                continue  # The text is of a source row in another pack, so this is not its node (#1343).
            tried += 1
            try:
                near = self._graph.find_neighbors(
                    node_id=node_id, direction="both", depth=1, limit=_RELATIONS_SHOWN + 1,
                    pack_ids=pack_ids, include_unpackaged=False, spaces=spaces,
                )
                keys = [(n["from_id"], n["relation_type"], n["to_id"]) for n in near]
                names = {n["to_id"] if n["from_id"] == node_id else n["from_id"]: node_name(n["properties"]) for n in near}
                if 0 < len(near) <= _RELATIONS_SHOWN:
                    keys += [
                        key for edge in self._graph.edges_among_scoped([node_id, *names], pack_ids, spaces)
                        if (key := (edge["from_id"], edge["relation"], edge["to_id"])) not in keys and node_id in (key[0], key[2])
                    ]
            except Exception as exc:
                failed += 1
                errors.add(type(exc).__name__)
                continue
            result.relations = [
                {"relation": relation, "from_id": from_id, "to_id": to_id, "name": names[to_id if from_id == node_id else from_id]}
                for from_id, relation, to_id in keys[:_RELATIONS_SHOWN]
            ] or None
            result.more_relations = len(keys) > _RELATIONS_SHOWN
        if failed:
            logger.warning("Reading the relations failed for %d of %d results: %s", failed, tried, sorted(errors))
            warnings.append(_leg_failure.relations_failed(failed, tried))

    @observed("query.node_texts")
    def _tag_shown_bodies(
        self, items: list[dict[str, Any]], parts_by_node: Mapping[str, _result_text.ResultParts], pack_ids: list[str],
        source_rows: _SourceRows, proof_packs: PackScope, spaces: list[str] | None, version: Any,
    ) -> bool:
        """Give a result that no source row found the body that the answer shows for it as the fold key (#1301).

        That is the source row of the node (``_with_own_source``), or else the ``text`` of the node, or
        else all the properties that it shows (``result_text.fold_key``, #1325). A node with only a title
        gets no key: two nodes with the same title can be different things, and the index text does not
        tell ``a-1`` from ``a_1``. Neither does a session record without a text. Its place shows the text of
        the session (#1217), and two sessions with one title have different texts. The rows are read in one statement, and so are the nodes that came
        without properties. True when such a read failed, so equal texts can stay in two places (#1395).
        """
        failed = False
        alone = {
            node_id: (item, parts) for item in items
            if not item.get(_FOLD_BODIES) and (parts := parts_by_node.get(node_id := item.get("node_id"))) is not None
        }
        revisions = {node_id for node_id in alone if is_revision(node_id)} if version is not None and version.present else set()
        bodies: dict[str, str | None] = {}
        nodes = {node_id: parts.props for node_id, (_, parts) in alone.items() if parts.props is not None}
        try:
            if (unread := [node_id for node_id in alone if node_id not in nodes]) and self._graph.available:
                nodes |= self._graph.read_nodes_scoped(unread, pack_ids)
            spaces_of = {node_id: parts.space or nodes.get(node_id, {}).get("space") for node_id, (_, parts) in alone.items()}
            source_rows.read_ahead(
                (node_id for node_id in alone if spaces_of[node_id] == "evidence" or node_id in revisions), proof_packs)
            for node_id, (item, parts) in alone.items():
                node, revision = nodes.get(node_id, {}), node_id in revisions
                own = _with_own_source(
                    node_id, replace(parts, space=spaces_of[node_id]), {"pack_id": scope_pack_id(item)}, dict, source_rows,
                    proof_packs, spaces=None if revision else spaces, revision=revision)
                text = own.bodies[0][0] if own.bodies else node.get("text")
                if isinstance(text, str) and text.strip():
                    bodies[node_id] = text
                elif (parts.node_type or node.get("node_type")) != "LogEntry":
                    bodies[node_id] = _result_text.fold_key(node_id, node)
        except Exception as exc:
            logger.debug("Read for the fold failed: %s", type(exc).__name__)
            # A closed store has its own lines already.
            failed = getattr(self._doc_store, "available", True) is not False
        for node_id, body in bodies.items():
            if body:
                alone[node_id][0][_FOLD_BODIES] = frozenset((body,))
        return failed

    def _tag_sessions(
        self, items: list[dict[str, Any]], read_node: Callable[[str, list[str]], dict[str, Any] | None],
    ) -> None:
        """Mark the results that hold versions of one session's text (#1152).

        ``pack_ingest`` stores a later text of ``<id>`` under an id of ``derive_text_id``
        and writes ``<id>`` to its ``source_id``. The id form finds the candidates. The node
        in the pack of the result proves them, because a caller can choose such an id for
        another node. A node that is not a proven version stands for its own id.
        """
        named = [
            (item, node_id, pack_id, text_id_source(node_id)) for item in items
            if isinstance(node_id := item.get("node_id"), str) and (pack_id := scope_pack_id(item))
        ]
        claims = Counter((pack_id, key) for _, node_id, pack_id, source in named for key in (node_id, source) if key)

        def evidence_type(node_id: str, pack_id: str) -> tuple[str | None, dict[str, Any]]:
            node = read_node(node_id, [pack_id]) or {}
            return node.get("node_type") if node.get("space") == "evidence" else None, node

        versions: dict[tuple[str, str], list[dict[str, Any]]] = {}
        sources: dict[tuple[str, str], dict[str, Any]] = {}
        for item, node_id, pack_id, source in named:
            if source is not None and max(claims[pack_id, source], claims[pack_id, node_id]) > 1:
                node_type, node = evidence_type(node_id, pack_id)
                if node_type == "TextUnit" and node.get("source_id") == source:
                    versions.setdefault((pack_id, source), []).append(item)
                    continue
            sources[pack_id, node_id] = item
        for key, group in versions.items():
            if key in sources and evidence_type(key[1], key[0])[0] in DERIVABLE_SOURCE_TYPES:
                group.append(sources[key])
            if len(group) > 1:
                for item in group:
                    item[_FOLD_SESSION] = key

    @observed("query.session_texts")
    def _with_session_texts(
        self,
        found: _Found,
        limit: int,
        read_node: Callable[[str], dict[str, Any] | None],
        source_rows: _SourceRows,
        proof_packs: PackScope,
        spaces: list[str] | None,
        width: int = 0,
    ) -> list[dict[str, Any]]:
        """Show session texts in the first ``limit`` places (#1217). Fold the equal bodies there (#1321).

        A client writes the record of a session as an evidence/LogEntry node ``<id>``. The text
        that it sends with the same id gets its own node (#470). The record has a title and dates
        only, so it is near a question with the name of the project, but it answers nothing. Its
        place shows the folded version with the highest score that has a text, or the node of
        ``derive_text_id``. The rank and the score stay, and the record goes to ``_folded_versions``.
        ``found`` gets the parts and the arrivals of a node that no leg found.

        With ``width`` above ``limit`` the next items follow, up to that many places (#663). They do
        not change the texts of the first ones: an item gives way when its text took the place of a record there.
        """
        shown = found.items[:limit]
        taken = {node_id for item in shown for node_id in _held_ids(item)}
        # The places that can take a record: a value that a caller wrote under the name of the fold stays.
        open_places = {
            _pack_and_id(each) for item in found.items[:max(limit, width)]
            if _FOLD_METADATA_KEY not in (item.get("metadata") or {}) for each in _held(item)
        }
        texts: dict[str, str] = {}

        def stored(node_id: str, pack_id: str, node_type: str) -> tuple[dict[str, Any], str | None] | None:
            """The evidence node of this type in the pack, and the space of the text that a result shows for it.

            The space is None without a text. A source row without a space gives "". A result does not
            show a source row of a space that the question leaves out (``_with_own_source``). A revision
            shows its row in any space, but no text node can have the id that its place would need.
            """
            node = read_node(node_id) or {}
            if (node.get("space"), node.get("node_type"), node.get("pack_id")) != ("evidence", node_type, pack_id):
                return None
            if str(node.get("text") or "").strip():
                return node, "evidence"
            row = _proven_source(source_rows, node_id, proof_packs)
            if row is None or row[0]["pack_id"] != pack_id or not row[1]["text"].strip():
                return node, None
            space = row[1]["metadata"].get("space") or ""
            return node, space if not spaces or space in spaces else None

        def text_node(node_id: str | None, record_id: str, pack_id: str) -> dict[str, Any] | None:
            node, space = (stored(node_id, pack_id, "TextUnit") if node_id else None) or ({}, None)
            shows_text = space is not None and (not spaces or space in spaces)
            return node if shows_text and node.get("source_id") == record_id else None

        def text_item(record_id: str, pack_id: str, versions: list[dict[str, Any]]) -> dict[str, Any] | None:
            for version in versions:  # The highest score is first.
                found_parts = found.parts.get(version["node_id"])
                if (found_parts and found_parts.bodies) or text_node(version["node_id"], record_id, pack_id):
                    return version
            text_id = derive_text_id(record_id)
            # Another result can show this node already. A version here has no text to show.
            if not text_id or text_id in taken:
                return None
            node = text_node(text_id, record_id, pack_id)
            if node is None:
                return None
            found.parts[text_id] = _result_text.ResultParts(
                from_node=True, props=node, node_type="TextUnit", space="evidence")
            metadata = node_vector_metadata("evidence", text_id, pack_id)
            own = _with_own_source(
                text_id, found.parts[text_id], metadata, dict, source_rows, proof_packs, spaces=spaces, revision=False)
            body = own.bodies[0][0] if own.bodies else node.get("text")
            bodies = frozenset((body,)) if isinstance(body, str) and body.strip() else None
            return {"node_id": text_id, "metadata": metadata, _FOLD_BODIES: bodies}

        def with_text(item: dict[str, Any]) -> dict[str, Any]:
            record_id, pack_id = item.get("node_id"), scope_pack_id(item)
            parts = found.parts.get(record_id) if isinstance(record_id, str) else None
            if (
                not pack_id or parts is None or parts.bodies
                or parts.node_type not in (None, "LogEntry") or parts.space not in (None, "evidence")
            ):
                return item
            record = stored(record_id, pack_id, "LogEntry")
            if record is None or record[1] is not None:
                return item
            versions = item.get(_FOLDED_VERSIONS) or []
            text = text_item(record_id, pack_id, versions)
            if text is None:
                text_id = derive_text_id(record_id)
                if (
                    (pack_id, text_id) not in open_places or item.get(_FOLDED_MEMBERS)
                    or _FOLD_METADATA_KEY in (item.get("metadata") or {}) or not text_node(text_id, record_id, pack_id)
                ):
                    return item
                texts[record_id] = text_id
                return item
            if _FOLD_METADATA_KEY in (text.get("metadata") or {}):
                return item
            return {
                **text,
                **{key: value for key, value in item.items() if key in _PLACE_KEYS},
                "graph_context": item.get("graph_context") or text.get("graph_context"),
                _RECORD: item,
                _FOLDED_VERSIONS: [item, *(version for version in versions if version is not text)],
            }

        out = [with_text(item) for item in shown]
        if rest := found.items[limit:width]:
            moved = {node_id for item in out for node_id in _held_ids(item)} - taken
            rest = [item for item in rest if moved.isdisjoint(_held_ids(item))]
            taken |= moved.union(*map(_held_ids, rest))
            out += [with_text(item) for item in rest]
        out = _fold_session_texts(out, texts)
        for text in (each for item in out for each in (item, *(item.get(_FOLDED_MEMBERS) or ()))):
            if (record_id := text.get(_RECORD, {}).get("node_id")) in found.arrivals:
                text_id = text["node_id"]
                found.arrivals[text_id] = _join_arrivals(found.arrivals[record_id], found.arrivals.get(text_id, []))
        return out

    def _read_node(self, node_id: str, pack_ids: list[str]) -> dict[str, Any] | None:
        """The stored properties of a node in ``pack_ids``, or None when there is no such node (#1068)."""
        if not self._graph.available:
            return None
        props = self._graph.get_node_by_id_scoped(node_id, pack_ids)
        return props if isinstance(props, dict) and not props.get("property_decode_error") else None

    def _bm25_probe_fingerprint(self) -> tuple[int, str] | None:
        """Return a native fingerprint or a legacy capped-input marker."""
        ds = self._doc_store
        if ds is None:
            return None
        probe = self._bm25._native_probe(ds)
        if probe is not None:
            return probe.fingerprint if not probe.failed else None
        try:
            from opencrab.ontology.bm25 import compute_fingerprint
            return compute_fingerprint(ds.list_nodes(limit=_BM25_NODE_LIMIT))
        except Exception as exc:
            logger.debug("BM25 fingerprint probe failed: %s", exc)
            return None

    @staticmethod
    def _coverage_warnings(
        state: Bm25CacheState,
        pack_ids: list[str],
    ) -> list[str]:
        warnings: list[str] = []
        # scan_is_complete=True means covered_pack_ids is an exhaustive
        # listing of every pack_id with any row in the whole store, so a
        # requested but absent pack_id is a genuine zero-rows fact, not an
        # indexing gap. This can still race: a bulk insert between the
        # total_rows probe and the node scan can make indexed_rows>=total_rows
        # true against a stale total, hiding a real cap truncation. The next
        # query's fingerprint probe detects the row-count change and
        # rebuilds, so the window is one query wide, not persistent.
        scan_is_complete = (
            state.total_rows is not None and state.indexed_rows >= state.total_rows
        )
        missing = sorted(set(pack_ids) - state.covered_pack_ids)
        if missing and not scan_is_complete:
            warnings.append(
                "BM25 coverage missing requested pack ids: " + ", ".join(missing)
            )
        if state.total_rows is None:
            warnings.append("BM25 coverage total unknown")
        elif state.indexed_rows < state.total_rows:
            warnings.append(
                "BM25 coverage partial rows: indexed rows are below the store total"
            )
        return warnings

    def _bm25_acquire_state(self) -> Bm25CacheState | None:
        """Cold-build or probe once, then return the current cache state.

        It owns the cold build, the fingerprint probe and ``mark_stale``. Raises when the cold build raises; callers decide the
        containment.
        """
        state = self._bm25.state
        if state is None:
            self._bm25.ensure_built(self._doc_store)
        else:
            # Local containment: a probe (native) or fallback marker
            # (legacy) failure here must not abort the search that follows.
            # On failure we skip only the mark_stale attempt. The caller
            # captures one state reference right after this call and uses
            # that single reference for both the search and its coverage
            # warnings. A concurrent worker publish during this attempt may
            # make that reference newer than the one read at entry --
            # harmless, since each state bundles its index and metadata
            # atomically.
            try:
                current_fingerprint = self._bm25_probe_fingerprint()
            except Exception as exc:
                logger.debug("BM25 hot-path probe/marker failed: %s", exc)
                current_fingerprint = None
            if (
                current_fingerprint is not None
                and current_fingerprint != state.probe_fingerprint
            ):
                # #422: this is a redundant re-detection of staleness that
                # an already-scheduled (or about-to-start) rebuild will
                # resolve on its own next observation. Use mark_stale()
                # (no epoch bump) instead of invalidate() so that search
                # traffic during a build window cannot make the
                # publish-time epoch comparison discard an otherwise
                # up-to-date candidate. A real write still goes through
                # invalidate() at its own call sites.
                self._bm25.mark_stale()
        return self._bm25.state

    def _current_bm25_hits(self, hits: list[dict[str, Any]], pack_ids: list[str]) -> list[dict[str, Any]]:
        """Keep the memory index scores, but read the current owners and content once (#1027).

        A store with ``list_nodes`` only (#398) cannot read them, so its hits stay as the index has them.
        """
        keys = {(h["space"], h["node_id"]) for h in chain(hits, getattr(hits, "more", ()))}
        read = getattr(self._doc_store, "get_node_docs", None)
        if not keys or read is None:
            for hit in chain(hits, getattr(hits, "more", ())):
                hit["source"] = "bm25"
            return hits
        rows = read(keys)
        allowed = set(pack_ids)

        def current(batch: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
            kept = []
            for hit in batch:
                node = rows.get((hit["space"], hit["node_id"]))
                if not in_pack_scope(node, allowed):
                    continue
                text = _bm25_mod._node_text(node)
                if text != hit.get("text"):
                    hit.pop(RARE_NAME, None)
                    hit.pop(SURE_NAMES, None)
                hit.update(source="bm25", text=text, pack_id=scope_pack_id(node),
                           node_type=node["node_type"], properties=node["properties"])
                kept.append(hit)
            return kept

        return hits.changed(current) if isinstance(hits, WordHits) else current(hits)

    def _bm25_search_state(
        self,
        question: str,
        spaces: list[str] | None,
        limit: int,
        *,
        pack_ids: list[str],
        include_unpackaged: bool = False,
        version: Any = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Search and diagnose one captured immutable BM25 state.

        #810 HS1 (design 6.3, H-04a): with a version scope the memory path drops
        every revision hit before the cut, and with versions in the scope it adds
        one leg degraded warning. The DB node index applies the acceptance
        condition itself.
        """
        if not pack_ids:
            return [], []
        ds = self._node_index_store()
        if ds is not None:
            found = self._node_index_search(ds, question, spaces, limit, pack_ids, version)
            if found is not None:
                return found
        self._memory_path_entered()
        exclude = _memory_exclusion(version)
        degraded = _degraded(version)
        try:
            state = self._bm25_acquire_state()
            if state is None:
                return [], degraded
            hits = state.index.search(
                question,
                spaces=spaces,
                limit=limit,
                pack_ids=pack_ids,
                include_unpackaged=include_unpackaged,
                **exclude,
            )
            hits = self._current_bm25_hits(hits, pack_ids)
            if state.total_rows is None or state.indexed_rows < state.total_rows:
                # The rows of other packs decide which nodes the index window holds, so the
                # counts of a cut window must not reach the scores (#781, #1305).
                hits = [{key: value for key, value in hit.items() if key != SURE_NAMES} for hit in hits]
            return hits, self._coverage_warnings(state, pack_ids) + degraded
        except Exception as exc:
            logger.warning("BM25 search error: %s", exc)
            return [], [_leg_failure.BM25_FAILED]

    @observed("query.bm25")
    def _bm25_search_with_warnings(
        self,
        question: str,
        spaces: list[str] | None,
        limit: int,
        *,
        pack_ids: list[str],
        include_unpackaged: bool = False,
        version: Any = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Return BM25 hits and coverage warnings for one cache generation."""
        override = self.__dict__.get("_bm25_search")
        if override is not None:
            return override(
                question,
                spaces,
                limit,
                pack_ids=pack_ids,
                include_unpackaged=include_unpackaged,
            ), []
        hits, warnings = self._bm25_search_state(
            question,
            spaces,
            limit,
            pack_ids=pack_ids,
            include_unpackaged=include_unpackaged,
            version=version,
        )
        return _without_fork_sources(question, hits), warnings

    def _bm25_search(
        self,
        question: str,
        spaces: list[str] | None,
        limit: int,
        *,
        pack_ids: list[str],
        include_unpackaged: bool = False,
        version: Any = None,
    ) -> list[dict[str, Any]]:
        """Return BM25 hits only. A search that failed raises ``LegFailedError`` (#1128)."""
        hits, warnings = self._bm25_search_state(
            question,
            spaces,
            limit,
            pack_ids=pack_ids,
            include_unpackaged=include_unpackaged,
            version=version,
        )
        if line := _leg_failure.bm25_failure(warnings):
            raise LegFailedError(line)
        return hits

    @observed("query.fts")
    def _fts_search(
        self,
        question: str,
        spaces: list[str] | None,
        limit: int,
        *,
        pack_ids: list[str],
        include_unpackaged: bool = False,
        version: Any = None,
    ) -> list[dict[str, Any]]:
        """FTS5 키워드 검색 레그(본문 다중어/약어/표준번호 정확매칭).

        백엔드-중립: doc store가 ``supports_keyword`` capability를 노출할 때만 사용.
        미지원이면 빈 리스트다. 저장소를 쓸 수 없거나 조회가 실패하면 ``LegFailedError``다(#1128).

        issue #52: ``spaces`` was accepted here but never forwarded to
        ``keyword_search`` — this leg silently ignored the caller's space
        filter. Now forwarded straight through; the doc store pushes it into
        its own SQL WHERE clause (see ``LocalSQLDocStore.keyword_search``).
        """
        ds = self._doc_store
        if ds is None or not pack_ids:
            return []
        # A store that did not open also says that it has no keyword search.
        if getattr(ds, "available", True) is False:
            raise LegFailedError(_leg_failure.FTS_FAILED)
        if not getattr(ds, "supports_keyword", False):
            return []
        try:
            hits = ds.keyword_search(
                question,
                pack_ids=pack_ids,
                include_unpackaged=include_unpackaged,
                limit=limit,
                spaces=spaces,
                **({"version": version} if version is not None else {}),
            )
            key = _merge_keys(version, [*hits, *getattr(hits, "more", ())])
        except _ENDS_THE_QUERY:
            raise
        except Exception as exc:
            logger.warning("FTS keyword search error: %s", exc)
            raise LegFailedError(_leg_failure.FTS_FAILED) from None

        def items(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
            return [{
                "source": "keyword",
                "source_id": h.get("source_id"),
                "node_id": key(h),
                "score": h.get("score", 0.0),
                "text": h.get("text"),
                "metadata": h.get("metadata") or {},
                **{mark: h[mark] for mark in (RARE_NAME, SURE_NAMES) if h.get(mark)},
            } for h in rows]

        return hits.changed(items) if isinstance(hits, WordHits) else items(hits)

    @observed("query.vector")
    def _vector_search(
        self,
        question: str,
        spaces: list[str] | None,
        limit: int,
        *,
        pack_ids: list[str],
        include_unpackaged: bool = False,
        warnings: list[str] | None = None,
        version: Any = None,
    ) -> list[QueryResult]:
        """벡터 검색을 실행하고 예외 재시도에서도 팩 조건을 유지한다.

        재시도는 팩 조건만 저장소에 전달하고 팩과 space를 사후 검사한다.
        첫 조회가 실패하면 요청별 warnings에 불완전 가능성을 남긴다.
        include_unpackaged의 기존 사후 필터 경로는 그대로 둔다.

        #810 HS1: ``version``이 있으면 space 조건을 ``where``에서 빼고 판본 판정과 함께
        저장소 인자로 넘긴다. 재시도 조회도 같은 좌표의 판정을 받는다. 재시도의 메타데이터
        ``space`` 사후 필터는 개정본이 아닌 행에만 건다(6.1절).
        """
        if not pack_ids:
            return []
        if not self._vector.available:
            logger.debug("Vector store unavailable, skipping vector search.")
            raise LegFailedError(_leg_failure.VECTOR_FAILED)

        def store_kw() -> dict[str, Any]:
            if version is None:
                return {}
            return {"version": version.source_judge(pack_ids, spaces)}

        try:
            use_post_filter = bool(pack_ids) and include_unpackaged
            where_spaces = None if version is not None else spaces
            if use_post_filter:
                where = _build_where(spaces=where_spaces, pack_ids=None)
                effective_pack_filter: list[str] | None = list(pack_ids) if pack_ids else None
            else:
                where = _build_where(spaces=where_spaces, pack_ids=pack_ids)
                effective_pack_filter = None

            fallback_spaces: set[str] | None = None
            retried = False
            n_results = _vector_request_size(limit, overfetch=use_post_filter)
            try:
                hits = self._vector.query(
                    query_text=question,
                    n_results=n_results,
                    where=where,
                    **store_kw(),
                )
            except (VersionEpochMismatchError, InvalidEmbeddingError):
                raise
            except Exception as exc:
                # 제한 창 뒤의 사후 필터는 정답을 놓칠 수 있으므로 팩 조건은 유지한다.
                logger.warning("Vector search failed (%s); using scoped fallback.", exc)
                fallback_where = _build_where(pack_ids=pack_ids)
                fallback_spaces = set(spaces) if spaces else None
                hits = self._vector.query(
                    query_text=question,
                    # This request starts from the limit, not from n_results,
                    # because the post filter request is already overfetched (#53).
                    n_results=_vector_request_size(limit, overfetch=True),
                    where=fallback_where,
                    **store_kw(),
                )
                retried = True
                effective_pack_filter = list(pack_ids) if pack_ids else None

            node_of = _vector_row_node(version, hits)
            results: list[QueryResult] = []
            for hit in hits:
                if hit.get("property_decode_error"):
                    continue
                meta = hit.get("metadata") or {}
                if fallback_spaces is not None and not (version is not None and is_revision(hit.get("id"))):
                    space = meta.get("space")
                    if not isinstance(space, str) or space not in fallback_spaces:
                        continue
                if effective_pack_filter is not None:
                    # #147: in_pack_scope, not infer_pack_id. The latter
                    # will read a pack id out of source_path/source_id when
                    # pack_id is absent, and those are caller-written — an
                    # authorization predicate must not be forgeable by the
                    # data it judges. Same defect class as the 3-way OR in
                    # _export_nodes_where (#143).
                    if not in_pack_scope(
                        {"metadata": meta, **hit}, set(effective_pack_filter)
                    ):
                        continue
                # Convert cosine distance to similarity score (1 - distance)
                distance = hit.get("distance") or 0.0
                score = max(0.0, 1.0 - float(distance))
                results.append(
                    QueryResult(
                        source="vector",
                        node_id=node_of(hit),
                        score=score,
                        text=hit.get("document"),
                        metadata=meta,
                        source_id=hit.get("id"),
                    )
                )
            if retried and warnings is not None:
                warnings.append(_leg_failure.VECTOR_FALLBACK)
            return results
        except _ENDS_THE_QUERY:
            # #147 §3.4(c): a scope-sized blow-up must not be absorbed as
            # "no results". The vector leg receives the caller's whole
            # readable scope now, so an oversized query fails loudly rather
            # than looking like an empty corpus. Two doc-store docstrings
            # cite this leg as having the swallow closed; it is closed here.
            raise
        except Exception as exc:
            logger.warning("Vector search error: %s", exc)
            raise LegFailedError(_leg_failure.VECTOR_FAILED) from None

    @observed("query.similarity")
    def _similarities(
        self,
        question: str,
        items: list[dict[str, Any]],
        vector_hits: list[QueryResult],
        fts_hits: list[dict[str, Any]],
        *,
        pack_ids: list[str],
        spaces: list[str] | None,
        version: Any,
        changed: dict[tuple[str, str, str], str] | None = None,
    ) -> dict[str, float]:
        """The cosine similarity of each candidate to the question, by node id (#1258).

        A hit of the vector leg keeps the score that it has. For the others the store reads the row
        with the id of the node and the source rows that the FTS leg found. A hit or a row must
        match both the result id and the pack of the candidate. A row must also be in ``spaces``, as a hit is. The legs
        judged the candidate itself, so a row of a revision needs no other test. The nearest one
        counts. A candidate without one is not in the answer. The answer is empty, and the ranking then stays as
        it is, when the store cannot read the rows or the read fails. This embeds nothing: it uses
        the vector that the vector leg asked for. ``changed`` maps the original row, target and pack
        to the result id that the source search chose.
        """
        read = getattr(self._vector, "distances_of", None)
        vector = _prepared_embeddings.known(self._vector, question) if callable(read) else None
        if vector is None:
            return {}
        packs = {item["node_id"]: scope_pack_id(item) for item in items}
        found: dict[str, float] = {}
        for hit in vector_hits:
            if hit.node_id in packs and scope_pack_id({"metadata": hit.metadata}) == packs[hit.node_id]:
                found[hit.node_id] = max(found.get(hit.node_id, 0.0), hit.score)
        left = {node_id for node_id in packs if node_id not in found and isinstance(node_id, str)}
        wanted = {*left, *(hit["source_id"] for hit in fts_hits if hit.get("source_id") and hit.get("node_id") in left)}
        if not wanted:
            return found
        try:
            rows = read(vector, sorted(wanted), pack_ids, version=version)
            node_of = _vector_row_node(version, rows)
        except _ENDS_THE_QUERY:
            raise
        except Exception as exc:  # noqa: BLE001 -- the ranking without the similarity is an answer
            logger.warning("The similarity of the candidates could not be read: %s", type(exc).__name__)
            return {}
        for row in rows:
            node_id, metadata = node_of(row), row["metadata"]
            # Metadata can hold any JSON value.
            if not isinstance(node_id, str):
                continue
            pack = scope_pack_id(row)
            if changed and pack:
                node_id = changed.get((row["id"], node_id, pack), node_id)
            if node_id not in left or pack != packs[node_id]:
                continue
            if spaces and metadata.get("space") not in spaces and not (version is not None and is_revision(row["id"])):
                continue
            # As the vector leg converts a distance.
            found[node_id] = max(found.get(node_id, 0.0), 1.0 - row["distance"])
        return found

    @observed("query.graph")
    def _graph_expand(
        self,
        anchor_ids: list[str],
        depth: int,
        limit: int,
        *,
        pack_ids: list[str],
        include_unpackaged: bool = False,
        spaces: list[str] | None = None,
        max_anchors: int | None = None,
        version: Any = None,
        arrivals: dict[str, list[dict[str, Any]]] | None = None,
        warnings: list[str] | None = None,
    ) -> list[QueryResult]:
        """Expand graph neighbourhood from anchor node IDs.

        #810 HS1 (design 6.5): with ``version``, a revision anchor expands one
        step over its content edges with the call's coordinates. A pinned
        revision arrival must pass the acceptance condition. The arrival
        interpretations go to ``arrivals`` (keyed by node id) for every arrival,
        separately from the ``seen`` rule.

        The method expands at most ``max_anchors`` anchors. The default is 3
        for depth > 1 (multi-hop) and 5 otherwise, which keeps result sets
        manageable. The query pipeline passes the profile's budget (#59).
        Edge-type weights adjust the baseline score. A per-hop decay of 0.85
        reduces scores for deeper neighbours.

        issue #52: this method previously had no ``spaces`` parameter at
        all — the graph leg silently ignored the caller's space filter and
        mixed in neighbours from every space. Now pushed straight into
        ``find_neighbors`` (real ``space``/``space_id`` column or property
        on every backend, so no post-filter-after-LIMIT class of bug — see
        each store's ``find_neighbors`` docstring).

        #1128: a failure adds one line to ``warnings``. The leg starts from the hits of the
        other legs, so it never makes the query fail.
        """
        if warnings is None:
            warnings = []
        if not self._graph.available:
            logger.warning("Graph store unavailable, skipping graph expansion.")
            warnings.append(_leg_failure.GRAPH_UNAVAILABLE)
            return []
        # #147: an empty scope means nothing is readable, and find_neighbors
        # would have to be trusted to agree. Answer it here instead.
        if not pack_ids:
            return []

        expanded: list[QueryResult] = []
        seen: set[str] = set(anchor_ids)
        if max_anchors is None:
            max_anchors = 3 if depth > 1 else 5
        hop_decay = 0.85 ** (depth - 1)

        revision_anchors: list[str] = []
        tried = failed = 0
        errors: set[str] = set()
        for anchor_id in anchor_ids[:max_anchors]:
            if version is not None and is_revision(anchor_id):
                revision_anchors.append(anchor_id)
                continue
            tried += 1
            try:
                # pack_ids/include_unpackaged stay conditional (pre-existing
                # pattern, out of #52's scope — see #54 for why conditional
                # kwarg-forwarding on an unsupported *active* filter is a
                # smell, not a feature: it lets a filter silently vanish
                # instead of failing loud). spaces is forwarded
                # unconditionally: every find_neighbors implementation in
                # this tree now has the parameter (see _sql_graph_base.py),
                # so there is no
                # "older stub" left to protect — a stub that still lacks it
                # is a test double that should be fixed, not accommodated.
                # #147: forwarded UNCONDITIONALLY. The old `if pack_ids:`
                # guard is exactly the shape the comment above warns about
                # — with a required scope, skipping the kwarg would hand
                # find_neighbors its `pack_ids=None` default, which means
                # "no filter" and would drop the caller's scope on the floor.
                extra: dict[str, Any] = {
                    "spaces": spaces,
                    "pack_ids": pack_ids,
                    "include_unpackaged": include_unpackaged,
                }
                neighbours = self._graph.find_neighbors(
                    node_id=anchor_id,
                    direction="both",
                    depth=depth,
                    limit=limit,
                    **extra,
                )
                for n in neighbours:
                    props = n.get("properties", {})
                    nid = props.get("id")
                    if nid and nid not in seen:
                        seen.add(nid)
                        rel_type = n.get("relation_type") or n.get("relationship_type") or ""
                        rel_key = str(rel_type).upper()
                        base_score = _EDGE_WEIGHTS.get(rel_key, _DEFAULT_EDGE_SCORE) * hop_decay
                        context: dict[str, Any] = {
                            "anchor_id": anchor_id,
                            "labels": n.get("labels", []),
                            "relation_type": rel_type,
                            "relationship_types": n.get("relationship_types"),
                            "depth": n.get("depth") or depth,
                        }
                        # anchor_id is the BFS root, NOT the traversed edge's
                        # source (they differ at every depth > 1, and even at
                        # depth 1 the direction is unknown for direction="both").
                        # Carry the store's real endpoints when it reports them.
                        if n.get("from_id") and n.get("to_id"):
                            context["edge_endpoints"] = {
                                "from_id": n["from_id"],
                                "to_id": n["to_id"],
                            }
                        expanded.append(
                            QueryResult(
                                source="graph",
                                node_id=nid,
                                score=base_score,
                                text=_property_text(props, rel_type),
                                metadata=props,
                                graph_context=context,
                            )
                        )
            except Exception as exc:
                failed += 1
                errors.add(type(exc).__name__)

        if revision_anchors:
            tried += len(revision_anchors)
            found, table = [], {}
            try:
                found, table = version.expand(revision_anchors, packs=list(pack_ids), spaces=spaces, limit=limit)
            except _ENDS_THE_QUERY:
                raise
            except Exception as exc:  # One read for all the revisions, so they fail together.
                failed += len(revision_anchors)
                errors.add(type(exc).__name__)
            if arrivals is not None:
                for node_id, rows in table.items():
                    arrivals.setdefault(node_id, []).extend(rows)
            for entry in found:
                edge = entry["edge"]
                nid = edge["to_id"]
                if nid in seen:
                    continue
                seen.add(nid)
                rel_type = edge["relation"]
                context = {
                    "anchor_id": entry["anchor_id"],
                    "labels": [entry["node_type"]],
                    "relation_type": rel_type,
                    "relationship_types": None,
                    "depth": 1,
                    "edge_endpoints": {"from_id": edge["content_id"], "to_id": nid},
                }
                if edge["arrival"] == "revision":
                    context.update({k: edge[k] for k in ("pinned", "version_ref", "in_period",
                                                          "in_period_reason", "content_current")})
                expanded.append(
                    QueryResult(
                        source="graph",
                        node_id=nid,
                        score=_EDGE_WEIGHTS.get(str(rel_type).upper(), _DEFAULT_EDGE_SCORE),
                        text=_property_text(entry["props"], rel_type),
                        metadata=entry["props"],
                        graph_context=context,
                    )
                )

        if failed:
            logger.warning("Graph expansion failed for %d of %d anchors: %s", failed, tried, sorted(errors))
            warnings.append(_leg_failure.graph_failed(failed, tried))
        return expanded

    def ingest(
        self,
        text: str,
        source_id: str,
        metadata: dict[str, Any] | None = None,
        *,
        _precomputed_vectors: Any = None,
    ) -> dict[str, Any]:
        """
        Ingest a text chunk into the vector store.

        Parameters
        ----------
        text:
            The text to embed and store.
        source_id:
            Stable identifier for this source (used as the document ID).
        metadata:
            Additional metadata attached to the vector (e.g. space, node_id).

        Returns
        -------
        dict with ingestion status.
        """
        meta = metadata or {}
        meta["source_id"] = source_id
        # Ownership-tag invariant (#171). Deliberately ABOVE both the
        # unavailable-store early return and the broad try below: inside the try
        # the ValueError would be swallowed into a store-status string, and after
        # the early return the check would silently switch off on deployments
        # with no vector store.
        canonicalize_pack_alias(meta)

        result: dict[str, Any] = {"source_id": source_id, "stores": {}}

        if not self._vector.available:
            result["stores"]["vector"] = "unavailable"
            return result

        try:
            if _precomputed_vectors is None:
                ids = self._vector.upsert_texts(
                    texts=[text], metadatas=[meta], ids=[source_id],
                )
            else:
                ids = self._vector.upsert_precomputed(
                    [text], [meta], [source_id], _precomputed_vectors,
                )
            # opencrab.ontology.builder.store_write_succeeded() only
            # recognizes exactly "ok" or the "ok (...)" shape (status ==
            # "ok" or status.startswith("ok (")) as success — keep the
            # literal "ok (" (space + open-paren included) if this format
            # ever changes, or this status silently stops being billed.
            result["stores"]["vector"] = f"ok (id={ids[0]})"
            result["vector_id"] = ids[0]
        except Exception as exc:
            # #168: this receipt's stores map flows straight into an MCP
            # response (pack.py's legacy ingest path, via write_source) --
            # str(exc) here would put a vector backend's own error text
            # there. The caller gets only the exception's type name.
            # #906: 이 쓰기가 임베딩을 하므로 운영 기록에도 정제한 연쇄만
            # 싣고 추적은 싣지 않는다.
            logger.warning("Vector write failed: %s", redacted_chain_text(exc))
            result["stores"]["vector"] = f"error: {type_or_action(exc)}"

        # Doc-store mutations happen outside ingest() today, but vector
        # additions still warrant a BM25 rebuild on the next query because
        # the doc store may have been written alongside this call.
        self.invalidate_bm25_cache()
        return result

    def keyword_search(
        self,
        keyword: str,
        *,
        pack_ids: list[str],
        spaces: list[str] | None = None,
        limit: int = 10,
        version: Any = None,
    ) -> list[dict[str, Any]]:
        """
        Simple keyword search over the graph nodes.

        ``version`` (#810 HS1, design 6.7) applies the call's acceptance
        condition to revision nodes before ``LIMIT``.

        Parameters
        ----------
        keyword:
            Search term.
        pack_ids:
            REQUIRED (#147). The caller's readable pack scope. This leg used
            to have no pack parameter at all -- it was the "no pack predicate
            anywhere" row of the read-path audit -- so a keyword fallback
            returned matches from every user's data. Empty means nothing is
            readable and short-circuits.
        spaces:
            Optional list of spaces to filter.
        limit:
            Max results.
        """
        if not pack_ids:
            return []
        if not self._graph.available:
            raise LegFailedError(_leg_failure.FALLBACK_FAILED)

        # The store applies the keyword and space filters in its SQL WHERE ahead
        # of LIMIT (issue #86). Reading a capped export page and filtering it in
        # Python would hide every match past the cap.
        try:
            rows = self._graph.search_nodes(
                join_jamo(keyword), pack_ids=pack_ids, spaces=spaces, limit=limit,
                **({"version": version} if version is not None else {}),
            )
        except _ENDS_THE_QUERY:
            raise
        except Exception as exc:
            logger.warning("Graph keyword search failed (%s)", type(exc).__name__)
            raise LegFailedError(_leg_failure.FALLBACK_FAILED) from None
        return [
            {
                "node": row.get("props", {}),
                # ``node_type`` is the graph identity.  ``labels`` is
                # retained only for rows produced by a pre-issue80
                # compatibility implementation.
                "label": row.get("node_type") or (row.get("labels") or [""])[0],
            }
            for row in rows
        ]
