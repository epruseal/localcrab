"""
ChromaDB vector store adapter.

LocalCrab uses ChromaDB PersistentClient by default, so no Chroma server is
required. HttpClient remains available for direct adapter use, but the
LocalCrab factory always selects persistent local mode.
"""

from __future__ import annotations

import logging
import math
import os
import threading
from typing import Any

from opencrab.locking import close_quietly
from opencrab.observability.db_errors import safe_error_text
from opencrab.observability.url_text import redacted_host
from opencrab.stores._vector_base import (
    generate_add_ids,
    generate_upsert_ids,
    reject_batch_pack_conflicts,
    reject_foreign_slot_writes,
    validate_import_records,
)

logger = logging.getLogger(__name__)


class ChromaLockTimeoutError(TimeoutError):
    """Raised when a local ChromaStore cannot take the shared ``chroma.lock``.

    Deliberately NOT swallowed into ``available=False`` by ``_connect``: a
    timeout means another process holds the lock right now, which is a
    transient, actionable startup condition, not a permanently broken vector
    layer. Degrading it would leave the layer dead for the rest of the process
    lifetime even after the lock is released (issue #140).

    Subclasses ``TimeoutError`` because that is what ``opencrab.locking``
    raises for the same condition.
    """


_COLLECTION_LOCKS: dict[str, threading.Lock] = {}
_COLLECTION_LOCKS_GUARD = threading.Lock()


def _collection_lock(key: str) -> threading.Lock:
    """One lock per (client target, collection name), shared by every
    ChromaStore in this process that points at the same collection.

    Per-instance locking is not enough: nothing guarantees a single store
    instance per collection — ``opencrab/mcp/tools/__init__.py:_get_context()``
    memoises its stores but does not guard the initialisation itself, so two
    concurrent first calls each build their own (localcrab#192). Mirrors the per-path registry
    in ``opencrab/locking.py:_process_lock``, including its no-eviction
    property (bounded by the collections this process opens).

    The key deliberately excludes ``embedding_function``: instances over one
    collection may legitimately carry different EFs, and sharing a *lock*
    between them is harmless where sharing state would not be.
    """
    with _COLLECTION_LOCKS_GUARD:
        return _COLLECTION_LOCKS.setdefault(key, threading.Lock())


class ChromaStore:
    """ChromaDB adapter — persistent local by default, HttpClient optional."""

    def __init__(
        self,
        host: str,
        port: int,
        collection_name: str,
        local_mode: bool = False,
        local_path: str = "./opencrab_data/chroma",
        embedding_function: Any = None,
        lock_timeout: float | None = None,
        # lock_timeout: chroma.lock 공유 잠금 획득 대기 상한(초). None 이면
        # 설정값(CHROMA_LOCK_TIMEOUT)을 쓴다. local_mode 에서만 의미가 있다.
        # embedding_function: ChromaDB EmbeddingFunction 인스턴스.
        # None 이면 ChromaDB 기본 EF(all-MiniLM-L6-v2 ONNX, 384d) 사용 — 기존 동작.
        # ResilientEmbeddingFunction(KURE-v1) 을 주입하면 KURE 로 전환.
        # 변경 이유: 임베딩 모델을 외부에서 주입받아 교체 가능하게 함.
    ) -> None:
        self._host = host
        self._port = port
        self._collection_name = collection_name
        self._local_mode = local_mode
        self._local_path = local_path
        self._embedding_function = embedding_function
        self._client: Any = None
        self._collection: Any = None
        self._available = False
        # Shared chroma.lock handle, held for as long as this instance owns a
        # local PersistentClient (#140). None in HttpClient mode: chroma's
        # single-process constraint applies to the persist directory, not to a
        # server. See _acquire_local_lock for why this is per-instance.
        self._lock_fh: Any = None
        self._owns_lock_registration = False
        self._lock_timeout = lock_timeout
        # Chroma 자체는 개별 호출 단위로만 스레드 안전하다(공식 System Constraints).
        # 이 락의 용도는 두 가지다. (1) 앱 레벨 공유 상태인 self._collection 핸들 교체
        # (reset_collection)를 원자화하고 읽기/쓰기가 교체 도중의 핸들을 보지 않도록
        # 짧게 스냅샷한다. (2) upsert_texts 의 get→delete/add 는 한 슬롯에 대한
        # read-modify-write 라 호출 단위 안전성만으로는 부족하므로 그 구간 전체를
        # 직렬화한다(#175 리뷰 P2). 같은 컬렉션을 가리키는 인스턴스끼리 공유한다.
        self._lock = _collection_lock(
            f"{os.path.abspath(local_path) if local_mode else f'{host}:{port}'}"
            f"\x00{collection_name}"
        )
        self._connect()

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def _acquire_local_lock(self) -> None:
        """Take the shared ``chroma.lock`` covering this instance's persist path.

        Ownership sits on the INSTANCE, not on a module global and not on a
        refcount (#140). Three properties follow, and each one answers a
        requirement the issue spelled out:

        * ``acquire_file_lock`` opens the file afresh, and POSIX ``flock`` is
          scoped to the open file description, so several shared holders in one
          process never block each other. That is what lets a REST app which
          embeds the MCP router open more than one local client.
        * No refcount is involved, so no failure path can forget to decrement
          one and wedge an exclusive migration until the process exits.
        * The handle dies with the instance, so an owner dropped without an
          explicit ``close()`` still releases the lock through CPython
          refcounting -- the same property #70 measured on the previous
          module-global design, preserved rather than regressed.

        The acquisition sits OUTSIDE ``_connect``'s ``except Exception`` on
        purpose; see ChromaLockTimeoutError.
        """
        from opencrab.locking import (
            acquire_chroma_lock,
            chroma_lock_busy_message,
            chroma_lock_dir,
        )

        timeout = self._lock_timeout
        if timeout is None:
            from opencrab.config import get_settings

            timeout = get_settings().chroma_lock_timeout

        lock_dir = chroma_lock_dir(self._local_path)
        try:
            self._lock_fh, self._owns_lock_registration = acquire_chroma_lock(
                "chroma.lock", lock_dir, timeout=timeout
            )
        except TimeoutError as exc:
            # Shared message with the migrations: it must NOT claim the blocker
            # is an exclusive holder. On Windows every logical shared request is
            # an exclusive byte-range lock, so an ordinary chroma-backed server
            # can be what blocks this -- and naming the wrong holder type sends
            # the operator to the wrong process.
            raise ChromaLockTimeoutError(
                chroma_lock_busy_message(
                    os.path.join(lock_dir, "chroma.lock"), timeout
                )
            ) from exc

    def _release_local_lock(self, *, initialisation_failed: bool = False) -> None:
        """Release this instance's chroma.lock handle, if it holds one.

        On Windows a successful registration is process-wide and survives this
        call; only the owner's failed initialisation retracts it. See
        opencrab/locking.py:release_chroma_lock.
        """
        from opencrab.locking import chroma_lock_dir, release_chroma_lock

        fh, self._lock_fh = self._lock_fh, None
        owns, self._owns_lock_registration = self._owns_lock_registration, False
        if fh is None:
            return
        release_chroma_lock(
            fh,
            "chroma.lock",
            chroma_lock_dir(self._local_path),
            owns_registration=owns,
            initialisation_failed=initialisation_failed,
        )

    def _connect(self) -> None:
        if not self._local_mode:
            self._connect_body()
            return
        from opencrab.locking import chroma_init_guard, chroma_lock_dir

        # The guard spans acquisition AND the client init, so a second instance
        # in this process never observes a half-settled registration (#140).
        # No-op off Windows.
        with chroma_init_guard(
            os.path.join(chroma_lock_dir(self._local_path), "chroma.lock")
        ):
            # The acquisition sits INSIDE the try, not before it. Outside, an
            # asynchronous KeyboardInterrupt landing between the acquisition
            # returning and this try being entered would strand the lock -- the
            # same hazard the handler below exists for, one statement earlier.
            # This closes the window at THIS level. A narrower one remains
            # inside _acquire_local_lock, between the OS acquisition and the
            # assignment that records the handle; Python offers no way to make
            # those two atomic, so it is bounded rather than removed.
            # A lock timeout still propagates rather than degrading to
            # available=False: the handler re-raises, and its cleanup is a
            # no-op when there is no handle and no client yet.
            try:
                self._acquire_local_lock()
                self._connect_body()
            except BaseException:
                # BaseException, not Exception: _connect_body degrades ordinary
                # failures to available=False and cleans up itself, but a
                # KeyboardInterrupt or SystemExit raised inside PersistentClient
                # construction goes straight past that handler. Without this the
                # lock would survive an interrupted startup with no owner and no
                # client, and the context builders above cannot release it --
                # the store they would have closed was never returned.
                self._available = False
                client, self._client = self._client, None
                self._collection = None
                try:
                    close_quietly(client, "ChromaDB client (interrupted init)", log=logger)
                finally:
                    client = None
                    self._release_local_lock(initialisation_failed=True)
                raise

    def _connect_body(self) -> None:
        try:
            import chromadb  # type: ignore[import]

            if self._local_mode:
                import os
                os.makedirs(self._local_path, exist_ok=True)
                self._client = chromadb.PersistentClient(path=self._local_path)
                logger.info("ChromaDB local mode at %s", self._local_path)
            else:
                self._client = chromadb.HttpClient(host=self._host, port=self._port)
                self._client.heartbeat()
                logger.info("ChromaDB connected at %s:%s", redacted_host(self._host), self._port)

            self._collection = self._client.get_or_create_collection(
                name=self._collection_name,
                metadata={"hnsw:space": "cosine"},
                # embedding_function=None 이면 Chroma 기본 EF(minilm) 적용.
                # ResilientEF(KURE) 주입 시 해당 EF 로 add/query 자동 수행.
                embedding_function=self._embedding_function,
            )
            self._available = True
        except Exception as exc:
            if self._local_mode:
                # #906: 문장은 저장 경로를 담을 수 있다. #713과 같이 식별자만 싣는다.
                logger.warning("ChromaDB local init failed: %s", safe_error_text(exc))
            else:
                # #713: the host setting can be a URL with userinfo, and the client quotes it.
                logger.warning(
                    "ChromaDB unavailable (%s:%s): %s", redacted_host(self._host), self._port,
                    safe_error_text(exc),
                )
            self._available = False
            # A PersistentClient built before the failing step is still live and
            # still owns the persist directory, so tear it down BEFORE dropping
            # the lock. Releasing first would leave an exclusive migration free
            # to run against a client that is very much still there -- the
            # defect this whole change exists to remove, recreated on the
            # failure path.
            if self._local_mode:
                client, self._client = self._client, None
                self._collection = None
                try:
                    close_quietly(client, "ChromaDB client (init cleanup)", log=logger)
                finally:
                    # Clear this frame's own reference before the lock goes:
                    # the frame is still alive at release time.
                    client = None
                    self._release_local_lock(initialisation_failed=True)

    @property
    def available(self) -> bool:
        return self._available

    def ping(self) -> bool:
        """Return True if ChromaDB is reachable."""
        try:
            self._client.heartbeat()
            return True
        except Exception:
            return False

    def close(self) -> None:
        """Release the Chroma client, its native handles, and chroma.lock.

        The client's ``close()`` is PROPAGATED: a caller that asked to close is
        entitled to learn it failed. The lock release sits in a ``finally`` so
        that propagation cannot skip it.

        VERSION DEPENDENCE: the release is only as good as the client's
        ``close()``. On the chromadb this repository resolves to, that call
        decrements ``SharedSystemClient``'s refcount and stops the native
        System on the last holder -- measured: the shared-system table returns
        to its prior size after close. The declared floor (``chromadb>=0.5``)
        is old enough to predate that method, and there ``close_quietly`` is a
        no-op, so the store falls back to refcount and process exit. That is
        the pre-#140 behaviour rather than a regression -- nothing closed the
        client at all before -- but it is why the guarantee below is worded as
        an ATTEMPT.

        LIMIT (#140): releasing on a failed close means chroma resources can
        outlive the lock. Holding it instead would need process-lifetime handle
        ownership, which #140 measured and rejected -- it converts a bounded
        stall into a lock nothing ever reclaims, the failure mode the issue
        calls strictly worse. So the guarantee here is "an explicit close is
        attempted before the lock is released", not "the client is gone".
        ``close_quietly`` keeps the client out of this frame so a propagating
        error does not pin it via the traceback.
        """
        client = self._client
        self._client = None
        self._collection = None
        self._available = False
        try:
            close_quietly(client, "ChromaDB client", log=logger, reraise=True)
        finally:
            client = None
            self._release_local_lock()

    def _collection_handle(self) -> Any:
        """Return the current collection handle, snapshotted under the lock so a
        concurrent reset_collection() swap is never observed half-applied."""
        with self._lock:
            return self._collection

    def _require_available(self) -> None:
        if not self._available:
            raise RuntimeError("ChromaDB is not available.")

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def add_texts(
        self,
        texts: list[str],
        metadatas: list[dict[str, Any]] | None = None,
        ids: list[str] | None = None,
    ) -> list[str]:
        """
        Add text chunks to the vector store.

        Parameters
        ----------
        texts:
            List of text strings to embed and store.
        metadatas:
            Parallel list of metadata dicts for each text.
        ids:
            Optional stable IDs; auto-generated from content hash if omitted.

        Returns
        -------
        list[str]
            The IDs of the inserted documents.
        """
        self._require_available()

        if ids is None:
            ids = generate_add_ids(texts)

        if metadatas is None:
            metadatas = [{} for _ in texts]

        # Sanitize metadata — ChromaDB requires string/int/float/bool values
        clean_meta = [_sanitize_metadata(m) for m in metadatas]

        # Under the store lock like every other writer here, so this cannot
        # land inside another thread's replace window. Snapshot the handle
        # inside the block -- _collection_handle() takes this same
        # non-reentrant lock.
        with self._lock:
            self._collection.add(documents=texts, metadatas=clean_meta, ids=ids)
        logger.debug("ChromaDB: added %d documents", len(texts))
        return ids

    def upsert_texts(
        self,
        texts: list[str],
        metadatas: list[dict[str, Any]] | None = None,
        ids: list[str] | None = None,
    ) -> list[str]:
        """Upsert (add or update) text chunks — full replace semantics, with
        one exception carved out for uri-bearing records.

        [#175] Default contract: full REPLACE. chromadb's native
        ``collection.upsert()``/``update()`` MERGE metadata into any existing
        record (verified empirically against chromadb 1.5.7/1.5.9) — a stale
        key dropped by the caller's canonical metadata transform would
        survive forever under a plain ``upsert()``. sqlite-vec
        (DELETE-then-INSERT) and pgvector (``ON CONFLICT ... DO UPDATE SET
        metadata = EXCLUDED.metadata``) both give full-replace semantics, so
        this store replaces too, via delete()-then-add(). delete() on ids that
        don't exist yet is a no-op (verified), so that is safe for the
        add-or-update case as well.

        Which ids actually need it: only those that would LOSE a metadata key.
        A merge and a replace differ solely in what happens to keys the caller
        no longer passes, so when the existing metadata's keys are a subset of
        the new one's, native ``upsert()`` lands exactly the caller's metadata
        (measured: seeding ``{'a','b'}`` then upserting ``{'a','b','c'}`` reads
        back as exactly the new dict, document and embedding replaced). Those
        ids — including every brand-new id, which has no existing keys at all
        — take the single atomic call, which cannot expose a delete window to
        a concurrent reader and has no half-applied state to roll back. Every
        caller in this repository passes the complete canonical metadata dict
        on every call (see ``opencrab/stores/_vector_base.py``), so this is
        the path that normally runs; delete()+add() is reserved for a genuine
        key drop.

        EXCEPTION — uri-bearing records: this store never produces a uri of
        its own (the only ``add(uris=...)`` here is ``_rollback`` replaying
        uris it just read back), so any id that already carries one was
        written by something external. Silently
        replacing it would drop the uri, and there is no safe way to carry it
        over through delete()+add(): ``add(uris=...)`` raises ValueError
        without an accompanying embedding on a collection with no
        ``data_loader`` (verified against chromadb 1.5.9), and reusing the
        record's *old* embedding while the document text changes would leave
        the embedding out of sync with the new document. So ids that already
        carry a uri are routed through native ``upsert()`` instead — merge
        semantics (document and embedding are recomputed from the new text;
        metadata is merged, so stale keys on these records can persist).
        This is not a regression: it is the same fallback contract
        ``opencrab/pack/load.py``'s ``_vec_meta_update`` already documents for
        its own chroma/uri branch ("URI 레코드는 치환하지 않고 upsert 병합으로
        우회") — this method now honors that contract directly instead of
        clobbering it.

        Empty metadata is rejected before anything is touched: chromadb
        refuses an empty dict in ``add()`` exactly as it does in ``upsert()``,
        so the replace path would otherwise delete the old record and only
        then fail. Omitting ``metadatas`` altogether is the call shape that
        hits this — it becomes ``[{}, ...]`` here.

        Concurrency: the routing read and the writes it selects run under the
        store's lock — shared by every ChromaStore in this process that
        targets the same collection, and the same lock ``reset_collection()``
        takes — so same-id concurrent upserts inside one process cannot
        interleave into a lost update.

        Readers and the replace path: between its delete() and add() the
        record does not exist, and a reader that snapshotted the collection
        handle just before the write started can read in that gap.
        ``get_by_id`` re-checks a miss under the lock and so never reports a
        live record as absent; ``query`` does not, deliberately — closing it
        means holding this lock across every search, parking searches behind
        an in-flight ingest's embedding computation, and a search cannot even
        tell that an n+1-th hit was momentarily missing. Note this window is
        only reachable for an upsert that actually drops a metadata key; the
        ordinary full-dict upsert takes the atomic path above.

        That remaining window is an accepted limit, not an oversight: chroma
        offers no primitive that replaces a record's metadata wholesale in one
        operation, so dropping a key costs a delete and an add. UPGRADE PATH:
        if chroma ever gains such a primitive (a replace/put that does not
        merge, or a transaction around the pair), route the key-dropping ids
        through it and delete this branch along with ``_rollback`` — both
        exist only to make the two-step safe.

        What that lock does NOT cover, stated so callers do not over-trust it:

        - Other processes. This class enforces nothing across them: writes are
          serialised only where the *caller* itself holds
          ``opencrab/locking.py``'s ``write.lock``, and nothing here can check
          that it did. Most write paths (MCP tools, the CLI, the REST app's
          write endpoints) do take it, but treat that as caller discipline to
          verify at the call site rather than a property of this store — an
          enumeration here goes stale the moment a new writer lands, and one
          already has. ``chroma.lock`` is no substitute either: it is a SHARED
          lock, and the shared claim this store takes coexists with every
          other shared claim (issue #140 moved that lock to this store's
          lifetime, so it is no longer MCP-only -- but a shared claim still
          serialises nothing against another shared claim).
        - The collection handle. Only the lock is shared between instances;
          each keeps its own handle, so a ``reset_collection()`` on one
          instance leaves another's handle pointing at the deleted collection
          (chroma then raises NotFoundError — loud, not silent). Pre-existing
          behavior, unchanged here.

        Failure rollback: chroma embeds inside add(), so an embedding backend
        that is down makes add() raise *after* the replace path has already
        deleted the old records. The parent implementation's native upsert()
        left them intact on such a failure, so this method takes a snapshot
        (documents, metadata, embeddings, uris) in the same get() that probes
        for uris, and on any exception from the mutation it deletes the batch
        and re-adds that snapshot — pre-call state, whole batch, merge branch
        included. Replaying stored embeddings means the rollback never calls
        the embedding function, so it works precisely when the embedding
        backend is the thing that failed. Note the guarantee is about
        PRE-SUBMIT failures (embedding, validation); a failure after chroma
        has begun applying a call carries no such promise here or in the
        native upsert() this replaced, which is why the rollback deletes
        before it re-adds. COST: every upsert now also reads the existing
        records' documents, metadata and vectors.

        Non-atomicity (replace path only): if the process dies between
        delete() and add(), the row is lost until the same chunk id reappears
        in a later incremental load and gets re-added via the
        ``_live_vec_ids`` diff; if it never reappears, the row stays lost.
        The merge (upsert) path has no such window — it's a single native
        call.
        """
        self._require_available()

        if ids is None:
            ids = generate_upsert_ids(texts)
        if metadatas is None:
            metadatas = [{} for _ in texts]

        # Validate the batch shape BEFORE touching the store (review P1):
        # the replace path deletes matching records first, so a mismatched
        # batch must be rejected here -- native upsert() used to reject it
        # without erasing anything, and delete-then-crash would lose rows.
        if len(ids) != len(texts) or len(metadatas) != len(texts):
            raise ValueError(
                f"upsert_texts: mismatched batch -- texts={len(texts)}, "
                f"ids={len(ids)}, metadatas={len(metadatas)}"
            )

        # Ownership, batch-internal half [#197]: this MUST run before the
        # get() below, not with the existing-row half. chromadb raises
        # DuplicateIDError on a duplicate id inside get(), so a conflict
        # between two records for one id would never reach the gate -- and an
        # existing-row check could not see it anyway, since on an empty slot
        # both records read back as absent. See _vector_base.py.
        reject_batch_pack_conflicts(ids, metadatas)

        clean_meta = [_sanitize_metadata(m) for m in metadatas]

        # Reject empty metadata BEFORE any mutation (review P1): chromadb
        # rejects an empty dict in add() just as it does in upsert(), so a
        # batch carrying one would fail only AFTER the replace path had
        # deleted the old record -- erasing it for good. The parent commit's
        # native upsert() rejected the same input without deleting anything;
        # this keeps that non-destructive contract. Note metadatas=None became
        # [{} ...] above, so the documented "omit metadatas" call shape lands
        # here rather than in the store. _sanitize_metadata never drops keys,
        # so checking clean_meta is equivalent to checking the caller's dicts.
        empty_pos = [i for i, meta in enumerate(clean_meta) if not meta]
        if empty_pos:
            raise ValueError(
                "upsert_texts: chromadb rejects empty metadata dicts "
                f"(positions {empty_pos}, ids {[ids[i] for i in empty_pos]}); "
                "pass at least one metadata key per text"
            )

        # Serialise the whole check-then-act (review P2): the uri probe and
        # the delete/add it selects are one read-modify-write on a shared
        # slot, while chroma only makes each individual call thread-safe and
        # the native upsert() this path replaced was a single operation.
        # Unserialised, two threads upserting the same id both pass get(),
        # both delete(), and then the second add() is SILENTLY IGNORED
        # (verified on chromadb 1.5.9: add() on an existing id neither raises
        # nor overwrites -- the first record wins), so the later writer's
        # document is lost while it reports success.
        # COST: chroma embeds inside add()/upsert(), so concurrent upserts on
        # one collection now serialise on that too. Accepted for correctness;
        # shard into per-id locks if it ever shows up as a bottleneck (the
        # invariant only needs same-id mutual exclusion).
        with self._lock:
            # Snapshot the handle directly -- _collection_handle() takes this
            # same non-reentrant lock and would deadlock here.
            handle = self._collection

            # One read serves three purposes: it finds which ids carry a uri,
            # it says which ids would lose a metadata key (the only reason to
            # replace rather than merge — see docstring), and it is the
            # rollback snapshot for the mutation below.
            existing = handle.get(
                ids=ids, include=["uris", "documents", "metadatas", "embeddings"]
            )
            uri_ids = {
                doc_id
                for doc_id, uri in zip(existing["ids"], existing.get("uris") or [])
                if uri is not None
            }
            existing_meta = dict(zip(existing["ids"], existing["metadatas"]))

            # Ownership, existing-row half [#197]: an owned slot may only be
            # rewritten by its owner. This costs no extra read -- the get()
            # above already carries the metadata, because the rollback
            # snapshot needs it. Raising here happens before any mutation, so
            # a rejected batch leaves nothing behind; that matters more on
            # this backend than on the SQL two, which have a transaction to
            # roll back. This store has no layer-2 equivalent (no conditional
            # write, no transaction), so a cross-process race remains the
            # caller's write.lock discipline -- the same boundary this method
            # already documents below.
            reject_foreign_slot_writes(
                ids,
                clean_meta,
                {doc_id: (meta or {}).get("pack_id") for doc_id, meta in existing_meta.items()},
            )

            def _is_atomic(pos: int) -> bool:
                doc_id = ids[pos]
                if doc_id in uri_ids:
                    return True
                # No existing key can go stale => native upsert()'s merge lands
                # exactly the caller's metadata, so the atomic call is a full
                # replace and there is no delete window to expose.
                return set(existing_meta.get(doc_id) or {}).issubset(clean_meta[pos])

            merge_pos = [i for i in range(len(ids)) if _is_atomic(i)]
            replace_pos = [i for i in range(len(ids)) if not _is_atomic(i)]

            try:
                if merge_pos:
                    handle.upsert(
                        documents=[texts[i] for i in merge_pos],
                        metadatas=[clean_meta[i] for i in merge_pos],
                        ids=[ids[i] for i in merge_pos],
                    )
                    merged_uri = [ids[i] for i in merge_pos if ids[i] in uri_ids]
                    if merged_uri:
                        logger.warning(
                            "ChromaDB: %d uri-bearing record(s) upserted via merge "
                            "(uri preserved, stale metadata keys may persist): %s",
                            len(merged_uri), merged_uri,
                        )
                if replace_pos:
                    replace_ids = [ids[i] for i in replace_pos]
                    handle.delete(ids=replace_ids)
                    handle.add(
                        documents=[texts[i] for i in replace_pos],
                        metadatas=[clean_meta[i] for i in replace_pos],
                        ids=replace_ids,
                    )
            except Exception:
                # The mutation may be partially applied at this point -- some
                # ids deleted, some rewritten, some never touched (a uri-only
                # batch can die inside upsert() before any delete runs) --
                # which is exactly why the rollback clears the whole batch
                # before replaying the snapshot, rather than trusting which
                # step got that far (review round 4).
                try:
                    _rollback(handle, ids, existing)
                except Exception as rollback_exc:  # noqa: BLE001
                    logger.error(
                        "ChromaDB: rollback after a failed upsert also failed "
                        "(%s) -- these ids may now be missing: %s",
                        rollback_exc, ids,
                    )
                raise

        logger.debug(
            "ChromaDB: upserted %d documents (%d replaced, %d merged atomically)",
            len(ids), len(replace_pos), len(merge_pos),
        )
        return ids

    # ------------------------------------------------------------------
    # Query operations
    # ------------------------------------------------------------------

    def query(
        self,
        query_text: str,
        n_results: int = 10,
        where: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Semantic similarity search.

        Parameters
        ----------
        query_text:
            Natural language query string.
        n_results:
            Maximum number of results to return.
        where:
            Optional metadata filter (ChromaDB `where` clause).

        Returns
        -------
        list of dicts with keys: id, document, metadata, distance.
        """
        self._require_available()

        kwargs: dict[str, Any] = {
            "query_texts": [query_text],
            "n_results": n_results,
        }
        if where:
            kwargs["where"] = where

        result = self._collection_handle().query(**kwargs)

        hits: list[dict[str, Any]] = []
        if result["ids"]:
            for idx in range(len(result["ids"][0])):
                hits.append(
                    {
                        "id": result["ids"][0][idx],
                        "document": result["documents"][0][idx],
                        "metadata": result["metadatas"][0][idx] if result["metadatas"] else {},
                        "distance": result["distances"][0][idx] if result.get("distances") else None,
                    }
                )
        return hits

    def get_by_id(self, doc_id: str) -> dict[str, Any] | None:
        """Retrieve a document by its ID.

        A miss is re-checked under the store lock. A key-dropping upsert
        replaces via delete()+add(), and a reader that snapshotted the handle
        just before that write started can land between the two and see an
        existing record as absent. Callers act on that absence: the identity
        probe behind ``pack_create``/``pack_ingest``
        (``opencrab/mcp/tools/pack.py:_foreign_pack``) reads None as "no
        conflict" in an otherwise fail-closed check, so a transient miss would
        let a foreign pack's slot be overwritten. The re-check costs one lock
        acquisition on the miss path and blocks only while some thread is
        mid-write on this collection.
        """
        self._require_available()

        hit = _read_one(self._collection_handle(), doc_id)
        if hit is not None:
            return hit
        with self._lock:
            return _read_one(self._collection, doc_id)

    # ------------------------------------------------------------------
    # Pack-scoped raw export/import (#200)
    # ------------------------------------------------------------------

    def export_pack_vectors(self, pack_id: str) -> list[dict[str, Any]]:
        """Every vector this pack owns, embeddings included. See
        ``_vector_base.py``'s "pack-scoped raw vector export/import" contract.

        The pack predicate is ``where={"pack_id": ...}`` -- the same one
        ``pack/load.py``'s ``_live_vec_ids`` and ``pack_live_counts`` use.
        No ``limit`` is passed, so this is the whole match set.

        Three shapes chroma hands back that the record contract does not
        allow, all normalised here: ``embeddings`` is an ndarray of float64
        ndarrays (not ``list[float]``), a record's ``metadatas`` entry is
        ``None`` when it was added without any, and ``documents`` entries are
        ``None`` for embedding-only records. The parallel arrays of a single
        ``get()`` do line up with each other, so they are zipped by position
        here; it is a SEPARATE result being compared against a request that
        must be matched by id instead (see ``_assert_landed``).

        WARNING for callers comparing round-trips: on a ``hnsw:space=cosine``
        collection -- the only kind this store creates -- an embedding read
        back is NOT bit-identical to the one written. It differs by at most
        one float32 ULP per component (deterministic, stable across reopen,
        and KNN order is preserved); ``l2``/``ip`` collections are exact.
        Compare with a per-element ULP tolerance, not a hash.
        """
        self._require_available()
        got = self._collection_handle().get(
            where={"pack_id": pack_id},
            include=["embeddings", "documents", "metadatas", "uris"],
        )
        ids = got["ids"]
        # Every parallel array is indexed by position within THIS result, so
        # they are zipped with ids rather than looked up by id.
        embeddings = got["embeddings"]
        documents = got["documents"] or [None] * len(ids)
        metadatas = got["metadatas"] or [None] * len(ids)
        uris = got.get("uris") or [None] * len(ids)
        records: list[dict[str, Any]] = []
        for pos, doc_id in enumerate(ids):
            records.append(
                {
                    "id": doc_id,
                    "embedding": [float(x) for x in embeddings[pos]],
                    "document": documents[pos],
                    "metadata": dict(metadatas[pos]) if metadatas[pos] else {},
                    "uris": uris[pos],
                }
            )
        return records

    def import_vectors(
        self, records: list[dict[str, Any]], *, pack_id: str
    ) -> list[str]:
        """Add exported records to ``pack_id`` without re-embedding.

        Passing ``embeddings=`` explicitly is what keeps the embedding
        function out of this path entirely (measured: zero calls), so a fork
        works even while the embedding backend is down.

        ADD semantics, enforced HERE rather than by chroma: ``add()`` on an id
        that already exists neither raises nor overwrites -- the existing
        record simply wins and the caller is told nothing (verified on 1.5.9).
        Every other backend rejects that at the storage layer, so this store
        pre-checks the ids under the collection lock and refuses the whole
        batch if any exist. Without it chroma would be the one backend where a
        fork silently drops vectors.

        Chunking is required, not an optimisation: a single ``add()`` larger
        than the client's ``get_max_batch_size()`` (5461 here) is rejected
        outright, and a fork of a large pack exceeds that easily.

        The write is followed by a read-back that checks every id is present
        and that its metadata, document and uri are what we submitted. The
        pre-check cannot close the window on its own -- it only serialises
        against this class's own writers in this process (``pack/load.py``
        mutates the raw handle outside this lock, and other processes are the
        caller's ``write.lock`` discipline) -- and counting rows would prove
        nothing, because an id another writer took is still an id that exists.
        Comparing payloads is what turns a silent loss into an exception.
        Embeddings are deliberately not compared: it would mean re-reading
        every vector on every import, and the cosine-space ULP drift above
        means the comparison would need a tolerance anyway. So a writer that
        wins the race with identical metadata, document and uri but a
        different embedding still goes undetected.

        Not atomic. Chroma has no transaction and this chunks, so a failure
        partway leaves earlier chunks in place. Compensation belongs to the
        caller (``pack_fork``), which is already tracking the ids it inserted
        in order to unwind a partial fork; duplicating it here would mean two
        layers trying to undo the same write.
        """
        self._require_available()
        clean = validate_import_records(
            records, pack_id=pack_id, allow_uris=True
        )
        if not clean:
            return []

        ids = [record["id"] for record in clean]
        embeddings = [record["embedding"] for record in clean]
        documents = [record["document"] for record in clean]
        metadatas = [_sanitize_metadata(record["metadata"]) for record in clean]
        uris = [record["uris"] for record in clean]

        try:
            max_batch = int(self._client.get_max_batch_size())
        except Exception:  # noqa: BLE001 - older clients have no such method
            max_batch = len(ids)
        max_batch = max(1, max_batch)

        with self._lock:
            # Snapshot the handle directly -- _collection_handle() takes this
            # same non-reentrant lock and would deadlock here.
            handle = self._collection

            existing = handle.get(ids=ids)
            if existing["ids"]:
                raise ValueError(
                    "import_vectors: refusing to import, "
                    f"{len(existing['ids'])} id(s) already exist in this "
                    f"collection: {sorted(existing['ids'])[:10]}"
                )

            for start in range(0, len(ids), max_batch):
                stop = start + max_batch
                kwargs: dict[str, Any] = {
                    "ids": ids[start:stop],
                    "embeddings": embeddings[start:stop],
                    "documents": documents[start:stop],
                    "metadatas": metadatas[start:stop],
                }
                chunk_uris = uris[start:stop]
                if any(uri is not None for uri in chunk_uris):
                    kwargs["uris"] = chunk_uris
                handle.add(**kwargs)

            landed = handle.get(
                ids=ids, include=["metadatas", "documents", "uris"]
            )

        _assert_landed(landed, ids, metadatas, documents, uris)
        logger.debug(
            "ChromaDB: imported %d vectors into pack %s (%d chunk(s))",
            len(ids), pack_id, (len(ids) + max_batch - 1) // max_batch,
        )
        return ids

    def delete(self, ids: list[str]) -> None:
        """Delete documents by their IDs.

        Held under the store lock so it cannot land between a concurrent
        replace's delete() and add() — where its removal would simply be
        undone by that add, or by the rollback replaying the snapshot.
        Note ``opencrab/pack/load.py`` mutates the raw chroma handle directly
        in places and so stays outside this lock; that is tracked separately.
        """
        self._require_available()
        with self._lock:
            self._collection.delete(ids=ids)

    def has_pack_rows(self, pack_id: str) -> bool:
        """True when a vector of this collection belongs to ``pack_id`` (#920)."""
        self._require_available()
        return bool(pack_id) and bool(
            self._collection_handle().get(where={"pack_id": pack_id}, limit=1, include=[])["ids"]
        )

    def count(self) -> int:
        """Return the number of documents in the collection."""
        if not self._available:
            return 0
        return self._collection_handle().count()

    def reset_collection(self) -> None:
        """Delete and recreate the collection (destructive)."""
        self._require_available()
        # delete→재생성으로 self._collection 핸들을 교체하므로 락으로 직렬화한다.
        # 락이 없으면 동시 reset 시 두 스레드가 같은 컬렉션을 delete 하여 '이미 삭제됨'
        # 에러가 나거나, 읽기가 삭제된 컬렉션을 가리키는 손상 핸들을 볼 수 있다.
        with self._lock:
            self._client.delete_collection(self._collection_name)
            self._collection = self._client.get_or_create_collection(
                name=self._collection_name,
                metadata={"hnsw:space": "cosine"},
                embedding_function=self._embedding_function,
            )
        logger.info("ChromaDB: collection '%s' reset.", self._collection_name)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _read_one(handle: Any, doc_id: str) -> dict[str, Any] | None:
    """Point lookup shaped for this store's callers, or None when absent."""
    result = handle.get(ids=[doc_id])
    if not result["ids"]:
        return None
    return {
        "id": result["ids"][0],
        "document": result["documents"][0],
        "metadata": result["metadatas"][0] if result["metadatas"] else {},
    }


def _rollback(handle: Any, batch_ids: list[str], snapshot: dict[str, Any]) -> None:
    """Put the collection back the way it was before a failed upsert batch.

    Deletes every id in the batch, then re-adds the records that existed
    beforehand — brand-new ids therefore end up absent, which IS their
    pre-call state. Deleting first is required: add() on an id that already
    exists is a silent no-op in chroma, so a partially applied add would
    otherwise survive the rollback untouched.

    Everything is replayed from the snapshot, so the re-add passes embeddings
    explicitly and chroma never calls the embedding function — the rollback
    still works when a dead embedding backend is what caused the failure
    (measured: zero EF calls, embedding restored exactly). uris ride along in
    mixed and all-None shapes alike.

    Membership is read off ``snapshot["ids"]`` only. ``snapshot["embeddings"]``
    is a NumPy array, and testing an array for truthiness raises.

    Records already in the store may carry no metadata at all — chroma hands
    those back as ``None`` (added without a ``metadatas`` argument) or as
    ``{}`` (an externally written uri record) — and replaying either verbatim
    would make this very add() fail on chroma's non-empty-dict rule, losing
    the records the rollback exists to save. Both spellings are normalised to
    ``None``, chroma's own "no metadata here" value, per record so that a
    mixed batch still goes back in one call. ``None`` itself is accepted at
    both ends of the supported range: 0.5.0's ``validate_metadata`` returns
    early for it and only rejects an empty dict, and 1.5.9 does the same.

    A record can equally carry no document (embedding-only, or an externally
    written uri record), so the replayed ``documents`` list can hold ``None``
    too. That is legal because this call always supplies ``embeddings`` from
    the snapshot: chroma validates documents with ``nullable=(embeddings is
    not None)``, and 0.5.0 does not validate document elements at all. Keep
    the embeddings argument if this is ever refactored — dropping it would
    turn every documentless record into a rollback failure.
    """
    handle.delete(ids=batch_ids)
    if not snapshot["ids"]:
        return
    handle.add(
        ids=snapshot["ids"],
        embeddings=snapshot["embeddings"],
        documents=snapshot["documents"],
        metadatas=[meta if meta else None for meta in snapshot["metadatas"]],
        uris=snapshot.get("uris"),
    )


def _assert_landed(
    landed: dict[str, Any],
    ids: list[str],
    metadatas: list[dict[str, Any]],
    documents: list[str | None],
    uris: list[str | None],
) -> None:
    """Raise unless every submitted id came back carrying what we submitted.

    Two distinct failures are checked, and both are reachable: an id can be
    MISSING (another writer deleted it, or a chunk never applied), or it can
    be present but hold someone else's payload (another writer took the id
    between the pre-check and the add, making our add a silent no-op). A
    count would catch neither -- the foreign record occupies the id just as
    ours would have.

    Results are matched by id, never by position: chroma does not promise the
    returned order matches the requested one.
    """
    by_id = {
        doc_id: pos for pos, doc_id in enumerate(landed["ids"])
    }
    missing = [doc_id for doc_id in ids if doc_id not in by_id]
    if missing:
        raise RuntimeError(
            f"import_vectors: {len(missing)} id(s) are missing after the "
            f"write, so this import did not fully land: {missing[:10]}"
        )
    got_meta = landed["metadatas"] or [None] * len(landed["ids"])
    got_docs = landed["documents"] or [None] * len(landed["ids"])
    got_uris = landed.get("uris") or [None] * len(landed["ids"])
    mismatched: list[str] = []
    for pos, doc_id in enumerate(ids):
        at = by_id[doc_id]
        stored_meta = dict(got_meta[at]) if got_meta[at] else {}
        if (
            stored_meta != metadatas[pos]
            or got_docs[at] != documents[pos]
            or got_uris[at] != uris[pos]
        ):
            mismatched.append(doc_id)
    if mismatched:
        raise RuntimeError(
            f"import_vectors: {len(mismatched)} id(s) hold a different "
            "payload than the one submitted, so a concurrent writer owns "
            f"them: {mismatched[:10]}"
        )


def _sanitize_metadata(meta: dict[str, Any]) -> dict[str, Any]:
    """Convert metadata values to ChromaDB-compatible types.

    Rejects non-finite floats (NaN/Infinity) outright instead of passing them
    through: both ``chroma_store.py`` and ``sqlite_vec_store.py`` route their
    writes through this one function, so a ``ValueError`` here closes the gap
    for both backends at once (localcrab#82's vector-store sibling of the
    doc-store finding -- see ``opencrab.stores._json.dump_props`` for the
    SQL-JSON-column choke point used by the doc/graph/PG-vector stores).
    """
    clean: dict[str, Any] = {}
    for k, v in meta.items():
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError(f"metadata[{k!r}] must be a finite number, got {v!r}")
        if isinstance(v, (str, int, float, bool)):
            clean[k] = v
        elif v is None:
            clean[k] = ""
        else:
            clean[k] = str(v)
    return clean
