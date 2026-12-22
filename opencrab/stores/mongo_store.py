"""
MongoDB document store adapter.

Stores rich ontology node documents, ingested source records, and
audit logs. Uses pymongo with a connection pool.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, Literal

from opencrab.observability.db_errors import safe_error_text
from opencrab.observability.url_text import redacted_url
from opencrab.stores._source_integrity import (
    SourceCopyState,
    classify_integrity,
    complete_integrity,
    require_original_source,
    source_classification,
    strict_utf8_digest,
    unknown_integrity,
)

_MISSING_STATE = object()

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Ownership predicate fragments (issue #222)
# ---------------------------------------------------------------------------
# MongoDB's ``$in`` and ``$type`` do NOT test an array value as a whole: if the
# field holds an array they test its ELEMENTS ("If ``field`` has an array, the
# ``$in`` operator selects the documents whose ``field`` has an array that
# contains at least one element that matches a value in the specified array";
# "For documents where ``field`` is an array, ``$type`` returns documents in
# which at least one array element matches a type passed to ``$type``"). A
# dotted path traverses an array of embedded documents the same way. The SQL
# canon treats none of those shapes as owning, so mongo used to match rows SQL
# excluded -- a fork copying beyond its pack and a read scope leaking across
# packs. The array exclusion is built HERE, once, and reused by every leg of
# both predicates: the two implementations diverged in the first place because
# each expressed the same meaning in its own words.


def _array() -> dict[str, Any]:
    """``$type: "array"`` -- a FIELD-level test ("Queries for ``$type:
    'array'`` return documents where the field itself is an array"), so
    wrapping it in ``$not`` excludes arrays without the element-traversal
    ambiguity that makes ``$not`` unreliable with comparison operators.

    Returns a fresh dict every call: these fragments end up aliased several
    times inside one query document, and a shared module-level dict would let
    a caller mutating the returned query corrupt every later query.
    """
    return {"$type": "array"}


# Values ``SqlDialect.json_truthy_text`` folds to SQL NULL -- the SQL canon's
# definition of "this row has no pack_id", which is what opens the legacy
# ``source`` fallback. Note ``0`` and ``0.0`` are mutually redundant under
# BSON's by-value numeric comparison; both are kept because this list is
# transcribed from the SQL side, not re-derived.
_FALSY_PACK_VALUES: list[Any] = [None, "", 0, 0.0, False]


def _scalar_string_in(values: list[str]) -> dict[str, Any]:
    """Membership that matches ONLY a scalar BSON string (issue #222).

    Mirrors the SQL canon's ``_json_str_in`` (``opencrab/stores/_sql_doc_base``),
    which requires ``json_type='text'`` / ``jsonb_typeof='string'`` before
    comparing. ``$type: "string"`` is what carries that requirement across;
    it is redundant for scalars while ``values`` is a list of ``str`` (BSON
    equality is type-strict, so a number never matches a bound string), and it
    is the defence that keeps a contract-violating non-string entry in
    ``pack_ids`` failing the same way SQL would.

    CONTRACT -- STRING-ONLY, AND IT DIVERGES FROM ONE SQL PREDICATE ON
    PURPOSE (issue #222; canon decision tracked in issue #226). A non-string
    ``pack_id`` -- number, boolean, array, object -- is NOT owning here. Do
    not "fix" that by widening this predicate: the SQL side is not
    self-consistent, so there is no single behaviour to converge on.
    ``opencrab/pack/load.py``'s ``_json_str_eq`` (what ``delete_pack`` uses on
    both the doc-node and graph axes) is string-strict and its docstring calls
    a non-string ``pack_id`` defined-unsupported;
    ``_SqlDocStoreBase.list_nodes_scoped``'s ``json_truthy_text`` stringifies
    numbers and booleans and so answers differently on the same row. This
    predicate follows the string-strict one -- the policy the repository
    states, and the one ``scripts/migrate_pack_ownership.py``'s
    ``_classify_pack_id`` enforces by classifying such values ``malformed``.

    CONSEQUENCE, ACCEPTED: ``list_nodes_scoped`` itself can answer
    differently on a mongo deployment than on a SQL one, for a node whose
    ``pack_id`` is stored as a non-string. The direction is UNDER-inclusion
    -- mongo sees less, never more -- so it is fail-closed and cannot move
    data across a pack boundary, which is the invariant #222 exists to
    protect. Issue #226 decides the canon (string-only everywhere, or
    promote non-strings) and adds the write-time enforcement that would
    stop such values being stored at all. ``tests/test_mongo_owner_equivalence.py``'s
    ``TestKnownContractGap`` pins the current difference class by class so
    #226 can see in a diff exactly what it changes.

    (Issue #55: ``ontology_list_nodes`` used to be the one caller of this
    method -- via its pack-unspecified branch -- so this consequence used
    to be user-visible through that tool. #55 switched that branch to the
    graph store, so ``list_nodes_scoped`` has no in-repo caller left; the
    contract documented here is now this method's own, not something an
    MCP tool currently exercises.)
    """
    return {"$in": list(values), "$type": "string", "$not": _array()}


def _scalar_falsy() -> dict[str, Any]:
    """"This row has no pack_id" -- the same set ``json_truthy_text(...) IS
    NULL`` picks out on the SQL side, with arrays excluded.

    Mongo's ``$in`` already treats a bound ``None`` as matching both "missing"
    and "null", so no separate ``$exists`` clause is needed. The array
    exclusion matters here on its own: without it ``pack_id: [0]`` or
    ``[None]`` reads as absent (element traversal finds a falsy element) and
    wrongly opens the legacy ``source`` fallback, while SQL sees a non-NULL
    raw JSON text and keeps the row out.
    """
    return {"$in": list(_FALSY_PACK_VALUES), "$not": _array()}


def _non_array(field: str) -> dict[str, Any]:
    """Guard for the metadata/properties CONTAINER itself.

    A dotted path traverses an array of embedded documents, so a row shaped
    ``{"metadata": [{"pack_id": "p"}]}`` matches ``metadata.pack_id`` even
    though the container is not a document. SQL extracts NULL from such a row
    and excludes it. Excluding the array container here closes the same class
    of leak the value-level guards close.

    No ``$type: "object"`` companion: it is redundant (a string/number/missing
    container leaves the dotted path unresolved, which already fails both
    legs) and it has no counterpart on the SQL side, where container exclusion
    falls out of JSON path extraction rather than being written down.
    """
    return {field: {"$not": _array()}}


class MongoStore:
    """MongoDB adapter for document-oriented ontology storage."""

    def __init__(self, uri: str, db_name: str) -> None:
        self._uri = uri
        self._db_name = db_name
        self._client: Any = None
        self._db: Any = None
        self._available = False
        self._connect()

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def _connect(self) -> None:
        try:
            from pymongo import MongoClient  # type: ignore[import]

            self._client = MongoClient(self._uri, serverSelectionTimeoutMS=5000)
            # Force connection check
            self._client.admin.command("ping")
            self._db = self._client[self._db_name]
            self._available = True
            logger.info("MongoDB connected (db=%s)", self._db_name)
            self._ensure_indexes()
        except Exception as exc:
            # #713: a driver message can quote the URI. Log the redacted URI and identifiers only.
            logger.warning("MongoDB unavailable (%s): %s", redacted_url(self._uri), safe_error_text(exc))
            self._available = False

    def _ensure_indexes(self) -> None:
        """Create indexes for common query patterns."""
        try:
            # nodes collection: unique on (space, node_id)
            self._db["nodes"].create_index(
                [("space", 1), ("node_id", 1)], unique=True
            )
            # owner_id lookups (top-level + legacy nested path)
            self._db["nodes"].create_index("owner_id")
            self._db["nodes"].create_index("properties.owner_id")
            # sources collection
            self._db["sources"].create_index("source_id", unique=True)
            self._db["sources"].create_index("user_id")
            self._db["sources"].create_index("metadata.user_id")
            # audit_log: sorted by timestamp; compound for query counters
            self._db["audit_log"].create_index([("timestamp", -1)])
            self._db["audit_log"].create_index([("subject_id", 1), ("event_type", 1)])
            self._db["audit_log"].create_index([("actor", 1), ("event_type", 1)])
        except Exception as exc:
            logger.debug("MongoDB index creation: %s", exc)

    @property
    def available(self) -> bool:
        return self._available

    def _require_available(self) -> None:
        if not self._available:
            raise RuntimeError("MongoDB is not available.")

    def ping(self) -> bool:
        """Return True if MongoDB is reachable."""
        try:
            self._client.admin.command("ping")
            return True
        except Exception:
            return False

    def close(self) -> None:
        if self._client:
            try:
                self._client.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Node document operations
    # ------------------------------------------------------------------

    def upsert_node_doc(
        self,
        space: str,
        node_type: str,
        node_id: str,
        properties: dict[str, Any],
    ) -> str:
        """
        Upsert a node document. Returns the MongoDB _id as string.

        `properties.owner_id` is mirrored to a top-level `owner_id` column so
        ownership counters can use an indexed field instead of a nested path.
        """
        self._require_available()

        doc: dict[str, Any] = {
            "space": space,
            "node_type": node_type,
            "node_id": node_id,
            "properties": properties,
            "updated_at": datetime.now(tz=UTC),
        }
        owner_id = properties.get("owner_id") if isinstance(properties, dict) else None
        if owner_id is not None:
            doc["owner_id"] = owner_id
        result = self._db["nodes"].update_one(
            {"space": space, "node_id": node_id},
            {"$set": doc, "$setOnInsert": {"created_at": datetime.now(tz=UTC)}},
            upsert=True,
        )
        if result.upserted_id:
            return str(result.upserted_id)
        # The $set write above already landed (update_one returned without
        # raising). The find_one below is a best-effort lookup for an id to
        # decorate the caller's status string with, nothing more. If it
        # raises, that must not turn the write we already completed into a
        # reported failure (#375's class of bug: an id-lookup error masking
        # a successful write).
        try:
            existing = self._db["nodes"].find_one(
                {"space": space, "node_id": node_id}, {"_id": 1}
            )
        except Exception as exc:
            logger.warning(
                "upsert_node_doc: id lookup failed after a successful write "
                "for %s/%s: %s", space, node_id, exc,
            )
            return ""
        return str(existing["_id"]) if existing else ""

    def get_node_doc(self, space: str, node_id: str) -> dict[str, Any] | None:
        """Retrieve a node document by space and node_id."""
        self._require_available()

        doc = self._db["nodes"].find_one(
            {"space": space, "node_id": node_id}, {"_id": 0}
        )
        return dict(doc) if doc else None

    def get_node_docs_by_id(self, node_id: str) -> list[dict[str, Any]]:
        """``node_id`` 하나에 대해 현재 존재하는 모든 (space) 문서를 전부
        반환한다 (#317 승격 적용 시점 재확인 -- 진단과 적용 사이의 원본
        소실/space 중복을 한 조회로 함께 감지한다). ``(space, node_id)``
        복합 유니크 인덱스가 ``node_id`` 단독 프리픽스로 맞지 않아
        컬렉션 스캔이다 -- 이 도구가 실제로 승격을 시도하는 행(이상
        사례로 이미 걸러진 소수)에만 호출되므로 이 비용을 받아들인다.
        0건/1건/다건 모두 있는 그대로(빈 리스트 포함) 반환한다.

        SQL 백엔드(``_sql_doc_base.py``)와 달리 방언별 재디코드가 필요
        없다 -- Mongo는 ``properties``를 BSON 문서로 직접 저장하므로
        JSON 문자열 인코딩/디코딩 계층 자체가 없고, 따라서 SQL 쪽
        `_row_to_node()`/`_as_dict()`가 겪는 "비딕셔너리를 `{}`로 치환"
        문제도 원천적으로 발생하지 않는다.
        """
        self._require_available()
        docs = self._db["nodes"].find({"node_id": node_id}, {"_id": 0})
        return [dict(doc) for doc in docs]

    def create_node_doc_if_absent(
        self, space: str, node_type: str, node_id: str, properties: dict[str, Any]
    ) -> Literal["created", "exists"]:
        """Insert-if-absent counterpart to ``upsert_node_doc`` (issue #317
        5-2절): graph-only backfill must not overwrite a row another process
        wrote between diagnosis and this call, which is what ``upsert_node_doc``
        (an unconditional ``$set``) would do. The unique index on
        ``(space, node_id)`` (see ``_ensure_indexes``) turns a plain
        ``insert_one`` into an atomic insert-if-absent: a concurrent winner
        raises ``DuplicateKeyError``, which this method reports as
        ``"exists"`` rather than a write failure.
        """
        self._require_available()
        doc: dict[str, Any] = {
            "space": space,
            "node_type": node_type,
            "node_id": node_id,
            "properties": properties,
            "created_at": datetime.now(tz=UTC),
            "updated_at": datetime.now(tz=UTC),
        }
        owner_id = properties.get("owner_id") if isinstance(properties, dict) else None
        if owner_id is not None:
            doc["owner_id"] = owner_id
        from pymongo.errors import DuplicateKeyError  # type: ignore[import]

        try:
            self._db["nodes"].insert_one(doc)
        except DuplicateKeyError:
            return "exists"
        return "created"

    def iter_node_identities(
        self, space: str | None = None, batch_size: int = 5000
    ) -> Iterator[tuple[str, str, str]]:
        """Stream ``(space, node_id, node_type)`` for every node document,
        unbounded (issue #317 3절/6절). pymongo's ``find()`` cursor is
        already server-side lazy and batched -- simply not calling
        ``.limit()`` gives streaming behaviour for free, so no manual
        pagination is written here (see the SQL sibling in
        ``_sql_doc_base.py`` for why that backend needs one)."""
        self._require_available()
        query: dict[str, Any] = {}
        if space:
            query["space"] = space
        cursor = self._db["nodes"].find(
            query, {"_id": 0, "space": 1, "node_id": 1, "node_type": 1}
        ).batch_size(max(batch_size, 1))
        for doc in cursor:
            yield (doc.get("space", ""), doc["node_id"], doc.get("node_type", ""))

    def list_nodes(
        self, space: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """List node documents, optionally filtered by space.

        ``limit <= 0`` (issue #120 follow-up): returns ``[]`` without
        querying. pymongo's own ``Cursor.limit(0)`` means "no limit" (see
        its docstring), which is the opposite of what a caller passing 0
        rows requested means -- same class of footgun as SQLite mapping a
        bound ``LIMIT -1`` to "no limit" (see ``_sql_doc_base.py``'s
        ``list_nodes``), just triggered by a different value on a different
        engine. This guard makes 0 and negative agree with every other
        backend regardless of which engine is behind the store.
        """
        self._require_available()
        if limit <= 0:
            return []

        query: dict[str, Any] = {}
        if space:
            query["space"] = space
        cursor = self._db["nodes"].find(query, {"_id": 0}).limit(limit)
        return [dict(doc) for doc in cursor]

    def list_nodes_scoped(
        self, pack_ids: list[str], space: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Authorization-scoped counterpart to ``list_nodes`` (issue #147
        §3.5) -- see ``_SqlDocStoreBase.list_nodes_scoped``'s docstring for
        the full rationale (same contract, Mongo query form). No ``.sort()``
        here, matching ``list_nodes``' own lack of one -- this method does
        not add an ordering guarantee ``list_nodes`` never had.

        Empty ``pack_ids`` -> ``[]`` WITHOUT querying. ``limit <= 0`` ->
        ``[]``, same guard ``list_nodes`` uses (issue #120 follow-up).

        SCALAR STRINGS ONLY (issue #222): the bare ``$in`` this used to carry
        matched a row whose ``properties.pack_id`` was an ARRAY containing a
        scoped id, and a row whose whole ``properties`` was an array of
        embedded documents -- SQL excludes both, so the same data landed in
        different scopes depending on the backend. This was a READ scope
        used by ``ontology_list_nodes``'s pack-unspecified branch before
        issue #55 (that branch now reads the graph store instead, see this
        method's own docstring), so the leak this closed was cross-pack
        visibility through that tool, not only a fork range issue. See
        ``_scalar_string_in``/``_non_array`` for the shared exclusion and for
        the documented contract on non-string pack_ids.

        ``space`` stays a plain equality with no array guard: it is a space
        filter rather than an ownership term, ``upsert_node_doc`` types it
        ``str``, and the SQL twin stores it in a TEXT column where an array
        value cannot exist -- so no cross-backend fixture could exercise a
        guard here and it would be a clause no test could kill."""
        self._require_available()
        if not pack_ids or limit <= 0:
            return []

        query: dict[str, Any] = {
            **_non_array("properties"),
            "properties.pack_id": _scalar_string_in(list(pack_ids)),
        }
        if space:
            query["space"] = space
        cursor = self._db["nodes"].find(query, {"_id": 0}).limit(limit)
        return [dict(doc) for doc in cursor]

    def count_nodes_scoped(self, pack_ids: list[str], space: str | None = None) -> int:
        """Exact ``count_documents`` counterpart to ``list_nodes_scoped``,
        same scalar-string-only ``properties.pack_id`` predicate, unbounded
        by any limit. Empty ``pack_ids`` -> ``0`` without querying."""
        self._require_available()
        if not pack_ids:
            return 0

        query: dict[str, Any] = {
            **_non_array("properties"),
            "properties.pack_id": _scalar_string_in(list(pack_ids)),
        }
        if space:
            query["space"] = space
        return int(self._db["nodes"].count_documents(query))

    def delete_node_doc(self, space: str, node_id: str) -> bool:
        """Delete a node document. Returns True if deleted."""
        self._require_available()

        result = self._db["nodes"].delete_one({"space": space, "node_id": node_id})
        return result.deleted_count > 0

    # ------------------------------------------------------------------
    # Source / ingestion records
    # ------------------------------------------------------------------

    def _write_source_state(
        self,
        source_id: str,
        text: str,
        metadata: dict[str, Any],
        source_integrity: dict[str, str | int],
    ) -> str:
        doc: dict[str, Any] = {
            "source_id": source_id,
            "text": text,
            "metadata": metadata,
            "source_integrity": source_integrity,
            "updated_at": datetime.now(tz=UTC),
        }
        user_id = metadata.get("user_id") if isinstance(metadata, dict) else None
        if user_id is not None:
            doc["user_id"] = user_id
        result = self._db["sources"].update_one(
            {"source_id": source_id},
            {"$set": doc, "$setOnInsert": {"created_at": datetime.now(tz=UTC)}},
            upsert=True,
        )
        if result.upserted_id:
            return str(result.upserted_id)
        existing = self._db["sources"].find_one({"source_id": source_id}, {"_id": 1})
        return str(existing["_id"]) if existing else ""

    def write_source_original(
        self, source_id: str, text: str, metadata: dict[str, Any]
    ) -> str:
        self._require_available()
        source_id, text, text_digest = require_original_source(source_id, text)
        return self._write_source_state(source_id, text, metadata, complete_integrity(text_digest))

    def upsert_source(
        self,
        source_id: str,
        text: str,
        metadata: dict[str, Any],
    ) -> str:
        """Store validated original source content and its integrity state."""
        from opencrab.stores._source_integrity import current_source_copy_state

        state = current_source_copy_state()
        if state is None:
            return self.write_source_original(source_id, text, metadata)
        return self.write_source_copy(source_id, text, metadata, state)

    @staticmethod
    def _exact_source_query(source_id: str) -> dict[str, Any]:
        return {
            "$expr": {
                "$and": [
                    {"$eq": [{"$type": "$source_id"}, "string"]},
                    {"$eq": ["$source_id", {"$literal": source_id}]},
                ]
            }
        }

    @staticmethod
    def _raw_state_token(raw_state: Any) -> tuple[Any, ...]:
        if raw_state is _MISSING_STATE:
            return ("missing",)
        if raw_state is None:
            return ("null",)
        if not isinstance(raw_state, dict):
            return (type(raw_state).__name__, raw_state)
        return (
            "object",
            tuple(sorted((key, type(value).__name__, value) for key, value in raw_state.items())),
        )

    @staticmethod
    def _is_rewriteable_state(raw_state: dict[str, Any]) -> bool:
        if set(raw_state) == {"version", "state", "text_digest"}:
            return (
                type(raw_state["version"]) is int
                and raw_state["version"] == 1
                and raw_state["state"] == "complete"
                and isinstance(raw_state["text_digest"], str)
            )
        return (
            set(raw_state) == {"version", "state"}
            and type(raw_state["version"]) is int
            and raw_state["version"] == 1
            and raw_state["state"] == "unknown"
        )

    def read_source_state_exact(self, source_id: str) -> SourceCopyState | None:
        self._require_available()
        if not isinstance(source_id, str):
            return None
        doc = self._db["sources"].find_one(
            self._exact_source_query(source_id),
            {"_id": 0, "source_id": 1, "text": 1, "source_integrity": 1},
        )
        if not isinstance(doc, dict) or doc.get("source_id") != source_id or not isinstance(doc.get("text"), str):
            return None
        raw_state = doc.get("source_integrity", _MISSING_STATE)
        complete, digest = classify_integrity(
            doc["text"], None if raw_state is _MISSING_STATE else raw_state,
            helper_present=raw_state is not _MISSING_STATE,
            legacy_complete=(raw_state is _MISSING_STATE),
        )
        return SourceCopyState(
            "mongo", source_id, doc["text"], digest, complete,
            self._raw_state_token(raw_state),
        )

    def write_source_copy(
        self,
        source_id: str,
        text: str,
        metadata: dict[str, Any],
        source_copy_state: SourceCopyState,
    ) -> str:
        self._require_available()
        source_id, text, text_digest = require_original_source(source_id, text)
        integrity = (
            complete_integrity(text_digest)
            if source_copy_state.complete
            and source_copy_state.text == text
            and source_copy_state.text_digest == text_digest
            else unknown_integrity()
        )
        return self._write_source_state(source_id, text, metadata, integrity)

    def _rewrite_cas_query(
        self, source_id: str, text: str, raw_state: Any
    ) -> dict[str, Any]:
        clauses: list[dict[str, Any]] = [
            {"$eq": [{"$type": "$source_id"}, "string"]},
            {"$eq": ["$source_id", {"$literal": source_id}]},
            {"$eq": [{"$type": "$text"}, "string"]},
            {"$eq": ["$text", {"$literal": text}]},
        ]
        if raw_state is _MISSING_STATE:
            clauses.append({"$eq": [{"$type": "$source_integrity"}, "missing"]})
        elif raw_state is None:
            clauses.append({"$eq": [{"$type": "$source_integrity"}, "null"]})
        else:
            keys = sorted(raw_state)
            nested = [
                {"$setEquals": [
                    {"$map": {
                        "input": {"$objectToArray": "$source_integrity"},
                        "as": "field",
                        "in": "$$field.k",
                    }},
                    {"$literal": keys},
                ]},
            ]
            for key, value in raw_state.items():
                nested.extend([
                    {"$eq": [{"$type": f"$source_integrity.{key}"}, self._bson_type(value)]},
                    {"$eq": [f"$source_integrity.{key}", {"$literal": value}]},
                ])
            clauses.append({
                "$cond": [
                    {"$eq": [{"$type": "$source_integrity"}, "object"]},
                    {"$and": nested},
                    False,
                ]
            })
        return {"$expr": {"$and": clauses}}

    @staticmethod
    def _bson_type(value: Any) -> str:
        if value is None:
            return "null"
        if type(value) is bool:
            return "bool"
        if type(value) is int:
            return "int"
        if type(value) is float:
            return "double"
        if isinstance(value, str):
            return "string"
        if isinstance(value, list):
            return "array"
        if isinstance(value, dict):
            return "object"
        return "missing"

    def rewrite_source_metadata(
        self, source_id: str, metadata: dict[str, Any], source_state: SourceCopyState
    ) -> str:
        self._require_available()
        if (
            source_state.backend_kind != "mongo"
            or source_state.source_id != source_id
            or strict_utf8_digest(source_id) is None
            or strict_utf8_digest(source_state.text) is None
        ):
            raise ValueError("source state changed before metadata rewrite")
        current = self.read_source_state_exact(source_id)
        if current is None or current != source_state:
            raise ValueError("source state changed before metadata rewrite")
        raw_state = self._db["sources"].find_one(
            self._exact_source_query(source_id),
            {"_id": 0, "source_integrity": 1},
        )
        if not isinstance(raw_state, dict):
            raise ValueError("source state changed before metadata rewrite")
        captured_state = raw_state.get("source_integrity", _MISSING_STATE)
        if (
            self._raw_state_token(captured_state) != source_state.raw_state_token
            or (
                captured_state is not _MISSING_STATE
                and captured_state is not None
                and (
                    not isinstance(captured_state, dict)
                    or not self._is_rewriteable_state(captured_state)
                )
            )
        ):
            raise ValueError("source state changed before metadata rewrite")
        result = self._db["sources"].update_one(
            self._rewrite_cas_query(source_id, source_state.text, captured_state),
            {"$set": {"metadata": metadata, "updated_at": datetime.now(tz=UTC)}},
            upsert=False,
        )
        if result.matched_count == 0:
            raise ValueError("source state changed before metadata rewrite")
        return source_id

    def get_source(self, source_id: str) -> dict[str, Any] | None:
        """Retrieve a source document without its private integrity state."""
        self._require_available()

        doc = self._db["sources"].find_one(
            {"source_id": source_id}, {"_id": 0, "source_integrity": 0}
        )
        return dict(doc) if doc else None

    def get_source_scoped_exact(
        self, source_id: str, pack_ids: list[str]
    ) -> dict[str, Any] | None:
        self._require_available()
        if not isinstance(source_id, str) or not pack_ids:
            return None
        query: dict[str, Any] = {
            "$and": [
                self._exact_source_query(source_id),
                _non_array("metadata"),
                {"metadata.pack_id": _scalar_string_in(list(pack_ids))},
            ]
        }
        doc = self._db["sources"].find_one(query, {"_id": 0})
        if not isinstance(doc, dict) or doc.get("source_id") != source_id:
            return None
        raw_state = doc.get("source_integrity", _MISSING_STATE)
        row = dict(doc)
        metadata = row.get("metadata")
        row["_source_classification"] = source_classification(
            source_id,
            row.get("text"),
            metadata.get("pack_id") if isinstance(metadata, dict) else None,
            None if raw_state is _MISSING_STATE else raw_state,
            helper_present=raw_state is not _MISSING_STATE,
            legacy_complete=(raw_state is _MISSING_STATE),
        )
        return row

    def list_sources(self, limit: int = 100) -> list[dict[str, Any]]:
        """List all ingested sources.

        ``limit <= 0``: returns ``[]`` without querying -- same contract as
        ``list_nodes`` above."""
        self._require_available()
        if limit <= 0:
            return []

        cursor = self._db["sources"].find({}, {"_id": 0, "text": 0}).limit(limit)
        rows = []
        for doc in cursor:
            row = dict(doc)
            row.pop("source_integrity", None)
            rows.append(row)
        return rows

    def list_sources_scoped(self, pack_ids: list[str], limit: int = 100) -> list[dict[str, Any]]:
        """Authorization-scoped counterpart to ``list_sources`` (issue #201
        §4-B) -- see ``_SqlDocStoreBase.list_sources_scoped``'s docstring
        for the full rationale (same contract, Mongo query form) and
        ``_doc_owner_pred_scoped`` (same module) for the ownership
        predicate this replicates.

        No Mongo-native canon exists to reuse or diverge from here:
        ``opencrab/pack/load.py``'s ``delete_pack`` never branches for a
        Mongo ``docs`` store (it calls ``docs._dialect`` directly, which
        MongoStore has no equivalent of) -- Mongo is a `docker`-mode-only
        backend with no existing doc_sources ownership logic anywhere in
        the codebase for this method to drift from. This is that logic's
        first appearance for Mongo, expressed in Mongo's own idiom:
        ``pack_id`` matches the scope list (and is a real BSON string, not
        a same-spelled number/bool -- ``$type`` mirrors the SQL side's
        ``json_type='text'`` strictness) OR ``pack_id`` is absent/falsy AND
        ``source`` matches. Mongo's ``$in`` already treats a bound ``None``
        as matching both "missing" and "null" (unlike a bare equality
        check), so the falsy list needs no separate ``$exists`` clause.

        ARRAYS ARE EXCLUDED AT EVERY LEG (issue #222). ``$in`` and ``$type``
        test array ELEMENTS rather than the array, and a dotted path
        traverses an array of embedded documents, so all three legs plus the
        container used to match rows the SQL predicate rejects -- a
        ``pack_id`` of ``["p"]`` read as owned, a ``pack_id`` of ``[0]`` read
        as absent (opening the ``source`` fallback), and a ``metadata`` that
        is itself an array of documents read through. Since this predicate
        decides ``pack_fork``'s copy range, those were rows copied outside
        the fork's pack. The exclusion is built once in
        ``_scalar_string_in``/``_scalar_falsy``/``_non_array`` (module level)
        so the legs cannot drift apart again.

        Empty ``pack_ids`` -> ``[]`` WITHOUT querying. ``limit <= 0`` ->
        ``[]``, same guard ``list_nodes_scoped`` uses (issue #120 follow-up).

        FAIL-CLOSED ON UNAVAILABLE (design §5-1 step 3, issue #201): raises
        via ``_require_available()`` rather than returning ``[]`` -- see the
        SQL sibling's docstring for why a down store must not look like an
        empty pack to ``pack_fork``'s orphan-vector detection.

        Row shape includes ``text`` (design §15-3), matching the SQL
        sibling's `SELECT source_id, text, metadata, ingested_at`: this
        method's only callers are `pack_fork`'s scoped reads, whose step-16
        copy loop needs each row's `text` as the fork copy payload.
        """
        self._require_available()
        if not pack_ids or limit <= 0:
            return []

        ids = list(pack_ids)
        query: dict[str, Any] = {
            **_non_array("metadata"),
            "$or": [
                {"metadata.pack_id": _scalar_string_in(ids)},
                {
                    "$and": [
                        {"metadata.pack_id": _scalar_falsy()},
                        {"metadata.source": _scalar_string_in(ids)},
                    ]
                },
            ],
        }
        cursor = self._db["sources"].find(query, {"_id": 0}).limit(limit)
        rows = []
        for doc in cursor:
            row = dict(doc)
            row.pop("source_integrity", None)
            rows.append(row)
        return rows

    def has_pack_rows(self, pack_id: str) -> bool:
        """True when a node document or a source belongs to ``pack_id`` (#920)."""
        return bool(self.list_nodes_scoped([pack_id], limit=1) or self.list_sources_scoped([pack_id], limit=1))

    def count_sources_scoped(self, pack_ids: list[str]) -> int:
        """Exact ``count_documents`` counterpart to ``list_sources_scoped``,
        same pack_id-priority/source-fallback query, unbounded by any
        limit. Empty ``pack_ids`` -> ``0`` without querying. FAIL-CLOSED ON
        UNAVAILABLE, same reasoning as ``list_sources_scoped``."""
        self._require_available()
        if not pack_ids:
            return 0

        ids = list(pack_ids)
        query: dict[str, Any] = {
            **_non_array("metadata"),
            "$or": [
                {"metadata.pack_id": _scalar_string_in(ids)},
                {
                    "$and": [
                        {"metadata.pack_id": _scalar_falsy()},
                        {"metadata.source": _scalar_string_in(ids)},
                    ]
                },
            ],
        }
        return int(self._db["sources"].count_documents(query))

    # ------------------------------------------------------------------
    # Audit log
    # ------------------------------------------------------------------

    def log_event(
        self,
        event_type: str,
        subject_id: str | None,
        details: dict[str, Any],
    ) -> str:
        """Append an audit log entry. Returns the inserted event id as a string.

        Raises RuntimeError when MongoDB is unavailable, matching the other
        doc store backends (LocalSQLDocStore, PgDocStore), which also return
        an event_id str so callers can correlate audit entries.
        """
        self._require_available()

        result = self._db["audit_log"].insert_one(
            {
                "event_type": event_type,
                "subject_id": subject_id,
                "details": details,
                "timestamp": datetime.now(tz=UTC),
            }
        )
        return str(result.inserted_id)

    def get_audit_log(
        self, limit: int = 100, event_type: str | None = None
    ) -> list[dict[str, Any]]:
        """Retrieve recent audit log entries.

        ``limit <= 0``: returns ``[]`` without querying -- same contract as
        ``list_nodes`` above."""
        self._require_available()
        if limit <= 0:
            return []

        query: dict[str, Any] = {}
        if event_type:
            query["event_type"] = event_type
        cursor = (
            self._db["audit_log"]
            .find(query, {"_id": 0})
            .sort("timestamp", -1)
            .limit(limit)
        )
        return [dict(doc) for doc in cursor]

    # ------------------------------------------------------------------
    # Collection stats
    # ------------------------------------------------------------------

    def collection_stats(self) -> dict[str, int]:
        """Return document counts for all collections."""
        if not self._available:
            return {}

        return {
            "nodes": self._db["nodes"].count_documents({}),
            "sources": self._db["sources"].count_documents({}),
            "audit_log": self._db["audit_log"].count_documents({}),
        }
