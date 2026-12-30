from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from opencrab.common.graph_identity import EdgeIdentityConflict, NodeIdentityConflict
from opencrab.common.ids import stable_id
from opencrab.common.text import TextFileError, read_text_file
from opencrab.common.text import slugify as _common_slugify
from opencrab.config import expand_user_path, get_settings
from opencrab.locking import close_quietly, write_lock
from opencrab.observability.error_origin import OperatorActionError
from opencrab.ontology.builder import (
    OntologyBuilder,
    store_failure_pairs,
    store_write_failures,
    store_write_succeeded,
    store_write_succeeded_for,
)
from opencrab.ontology.query import HybridQuery
from opencrab.pack.load import _failure_text, _pack_identities
from opencrab.pack.ownership import assert_writable, record_pack_write
from opencrab.pack.prepared_write import (
    PackReplacedError,
    WritePlan,
    planned_node,
    prepared_write,
    writable_pack,
)
from opencrab.pack.source_writer import source_write_confirmed, write_source
from opencrab.stores import _prepared_embeddings as embeddings
from opencrab.stores.factory import (
    make_doc_store,
    make_graph_store,
    make_sql_store,
    make_vector_store,
    refuse_unready_local_model,
)
from opencrab.versions.owned import version_owned_now

logger = logging.getLogger(__name__)

# write_gate.identity_reject_message() 의 "Fixed wording"(opencrab/pack/write_gate.py,
# CONFLICT_UNVERIFIABLE 케이스 전용 -- #143 invariant 7 로 다른 필드는 못 넣지만
# 이 문구 자체는 안정적으로 고정된 계약이다). 이 문구가 ValueError 메시지에 있으면
# identity probe 자체가 backend 장애로 실패한 것이지 이 노트/엣지의 데이터 문제가
# 아니므로 격리하지 않고 재던진다(#190).
_IDENTITY_UNVERIFIABLE_MARKER = "cannot verify existing ownership on this backend"

# 임베딩과 쓰기를 한 번에 하는 항목(주제나 노트)의 수. 준비한 벡터의 메모리와 write.lock을 쥐는 시간을 묶는다.
_BATCH = 50
# 서버가 확인에는 답해도 임베딩이 이만큼 잇달아 실패하면 남은 글은 임베딩하지 않는다.
_GIVE_UP_AFTER = 10

# 수집할 때는 파일 하나를 열거나 글로 읽지 못한 경우만 격리한다.
_COLLECT_ISOLATE: tuple[type[BaseException], ...] = (OSError, TextFileError)


class NoteConflictError(OperatorActionError):
    """다른 쓰기와 충돌한 노트만 건너뛴다."""


# 쓰기 루프(노트/폴더/태그/미해결링크) 전용 화이트리스트. 같은 OSError 라도
# 여기서는 스토어 자체의 쓰기 불가(디스크 용량 부족 등, 전역 장애)를 뜻할 수
# 있으므로 수집 루프와 공유하지 않는다(#190 설계검증 2차 지적).
_WRITE_ISOLATE: tuple[type[BaseException], ...] = (
    NodeIdentityConflict,
    EdgeIdentityConflict,
    NoteConflictError,
    ValueError,
)


@contextmanager
def _isolate_item_error(
    label: str,
    failures: list[dict[str, str]],
    *,
    isolate: tuple[type[BaseException], ...],
):
    """개별 항목 처리 중 예외를 격리한다.

    ``isolate``에 명시적으로 올린 예외 타입만 이 항목에 국한된 문제로 보고
    ``failures``에 적재한 뒤 계속한다. 그 외 전부는 기본적으로 재던진다
    (fail-closed) -- pack 레지스트리 불가, 손상된 문서 컬렉션, 그래프 백엔드
    자체 불가, identity probe 자체의 backend 장애처럼 "이 프로세스의 나머지
    처리 전부가 같은 이유로 실패한다"는 전역 상태를 항목 실패로 흡수하지
    않기 위함이다. 화이트리스트를 호출부(수집/쓰기)마다 다르게 넘기는 이유는
    같은 예외 타입(``OSError``)이라도 파일 1건을 못 읽는 것과 스토어 자체가
    쓰기 불가인 것은 격리 여부가 반대이기 때문이다(#190 설계검증 2차 지적).
    """
    try:
        yield
    except isolate as exc:
        if isinstance(exc, ValueError) and _IDENTITY_UNVERIFIABLE_MARKER in str(exc):
            raise
        logger.warning("import item isolated after error: %s: %s", label, exc)
        failures.append({"item": label, "error": str(exc)})


@dataclass
class _WriteTally:
    kind: str  # "node" | "edge"
    written: int = 0
    failed: int = 0

    def record(self, receipt: Any, label: str) -> bool:
        stores = receipt.get("stores") if isinstance(receipt, dict) else None
        if not isinstance(stores, dict):  # truthy non-dict 도 여기서 걸러야 한다:
            stores = {}  # store_write_failures() 는 .items() 를 바로 부른다
        if store_write_succeeded_for(stores, self.kind):
            self.written += 1
            return True
        self.failed += 1
        detail = _failure_text(store_failure_pairs(stores)) or "no store confirmed the write"
        logger.warning("%s %s not stored: %s", self.kind, label, detail)
        return False


class _SourceWriter(HybridQuery):
    """원문의 벡터만 쓴다. 가져오기는 질의하지 않으므로 메모리 색인을 만드는 스레드를 시작하지 않는다."""

    def invalidate_bm25_cache(self) -> None:
        pass


class _Vectors:
    """벡터를 write.lock 밖에서 만들고, 잠금 안에서는 만들어 둔 것만 쓴다(#1212).

    만들지 못한 벡터는 쓰기를 막지 않는다. 그 행은 벡터 없이 저장하고 수를 센다. 다시 가져오면 채워진다.
    글과 제목과 태그가 같으면 다시 만들지 않는다. 잠금을 쥘 때마다 처음에 정한 팩 그대로인지 본다.
    """

    def __init__(self, builder: OntologyBuilder, stores: list[Any], pack_id: str, lock: Callable[[], Any]) -> None:
        from opencrab.auth import current_principal

        self._builder = builder
        self._graph, self._docs, self._sql, self._vector = stores
        self._principal, self._pack_id, self._lock = current_principal(), pack_id, lock
        self._pack = _pack_identities(self._sql, [pack_id])
        self._texts: dict[str, str] = {}
        self._sources: dict[str, NoteRecord] = {}
        self.digests: dict[str, str | None] = {}  # 임베딩하기 전에 읽은 저장된 노드의 지문.
        self._failures = 0
        self._stopped = False

    @contextmanager
    def locked(self, items: Sequence[tuple[list[dict[str, Any]], NoteRecord | None]] = ()) -> Iterator[None]:
        """노드와 원문의 벡터를 만든 뒤 write.lock을 잡고 블록을 실행한다."""
        with prepared_write("vault import", lambda: self._plan(items), self._same_pack):
            yield

    @contextmanager
    def _same_pack(self) -> Iterator[None]:
        with self._lock():
            if _pack_identities(self._sql, [self._pack_id]) != self._pack:
                raise PackReplacedError
            yield

    @contextmanager
    def delete_unit(self) -> Iterator[dict[str, Any]]:
        """쓰기 잠금 안에서 팩을 다시 확인한다. 단일 파일과 PostgreSQL은 삭제를 한 단위로 묶는다."""
        identity = self._pack.get(self._pack_id)
        incarnation = identity[1] if identity else None
        with self._builder._edge_write_unit(self._pack_id, incarnation, safe_log=True):
            if _pack_identities(self._sql, [self._pack_id]) != self._pack:
                raise PackReplacedError
            yield assert_writable(self._sql, self._principal, self._pack_id)

    def _plan(self, items: Sequence[tuple[list[dict[str, Any]], NoteRecord | None]]) -> WritePlan:
        self._texts, self.digests, self._sources = {}, {}, {}
        writable_pack(self._sql, self._principal, self._pack_id)
        for nodes, source in items:
            try:
                for node in nodes:
                    node_id = node["node_id"]
                    with suppress(Exception):  # 읽지 못한 노드는 새 노드로 쓴다. 저장된 것과 다르면 거부된다.
                        digest = self._graph.get_node_digest(node_id, node_type=node["node_type"])
                        if digest is not None:
                            old = self._graph.get_node(node["node_type"], node_id)
                            if old and _vault_node(old, node["node_type"], node_id, node["properties"]["workspace_id"]):
                                self.digests[node_id] = digest
                    self._texts[node_id] = planned_node(
                        self._graph, self._principal, self._pack_id, node, docs=self._docs, vector=self._vector,
                        replaces=self.digests.get(node_id) is not None, check_vector_hold=False)[0]
            except (ValueError, NodeIdentityConflict):
                continue  # 쓰기도 여기서 이 항목을 멈추고, 까닭을 적는다.
            if source is not None:
                self._sources[source.source_id] = source
                self._texts[source.source_id] = source.text
        return WritePlan(self._vector, self._groups())

    def _groups(self) -> Iterator[list[str]]:
        for item_id, text in self._texts.items():
            if self._stopped:
                return
            if not text.strip() or self._stored(item_id, text):
                continue
            yield [text]
            if embeddings.ready(self._vector, text):
                self._failures = 0
                continue
            # 임베딩 함수는 한 번 실패한 서버를 한동안 건너뛴다. 서버가 답하면 그 글만 거부한 것이므로 건너뜀을
            # 풀고 다음 글을 보낸다.
            self._failures += 1
            check = getattr(self._vector._ef, "force_check", None)
            self._stopped = self._failures >= _GIVE_UP_AFTER or (check is not None and not check())

    def _stored(self, item_id: str, text: str) -> bool:
        if not self._vector.available:
            return False
        row = self._vector.get_by_id(item_id)
        if not row or row["document"] != text:
            return False
        meta = row["metadata"] or {}
        note = self._sources.get(item_id)
        # SQLite는 목록을 문자열로 저장한다. PostgreSQL은 목록을 그대로 둔다.
        return meta.get("pack_id") == self._pack_id and (
            note is None or (meta.get("title") == note.title and meta.get("tags") in (note.tags, str(note.tags))))

    def write(self, item_id: str, put: Callable[[bool], dict[str, Any]], *,
              source: tuple[str, str] | None = None) -> tuple[dict[str, Any], bool]:
        """``put(벡터도 쓸지)``의 영수증과, 쓴 뒤에 그 행의 벡터가 없는지를 낸다."""
        text = self._texts.get(item_id)
        if text is not None and not text.strip():
            with self.delete_unit() as pack:
                receipt = put(False)
                stores = receipt.get("stores", {})
                saved = source_write_confirmed(stores) if source else store_write_succeeded_for(stores, "node")
                if saved and self._vector.available:
                    row = self._vector.get_by_id(item_id)
                    if row and _owned_vector(row, self._pack_id, item_id, source):
                        self._vector.delete([item_id], pack_id=self._pack_id)
                        record_pack_write(self._sql, self._pack_id, ingested=False, row=pack)
            return receipt, saved and not self._vector.available
        if text is not None and self._stored(item_id, text):
            return put(False), False
        receipt = put(text is not None and embeddings.ready(self._vector, text))
        return receipt, not store_write_succeeded(receipt.get("stores"), "vector")


WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
TAG_RE = re.compile(r"(?<!\w)#([A-Za-z0-9_가-힣\-/]+)")
FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n?", re.DOTALL)


@dataclass(frozen=True)
class NoteRecord:
    path: Path
    rel_path: str
    title: str
    note_doc_id: str
    note_text_id: str
    note_topic_id: str
    text: str
    frontmatter: dict[str, Any]
    tags: list[str]
    wikilinks: list[str]
    folders: list[str]
    modified_at: int
    source_id: str


def sha_id(prefix: str, value: str) -> str:
    # Canonical stable-id form (SHA-256, sorted-JSON, ``prefix:digest``), shared
    # with the rest of the codebase. Previously this used SHA-1 + dash + raw
    # string; the change only affects newly-derived obsidian ids (no obsidian
    # data is currently persisted, so no migration is required).
    return stable_id(prefix, value)


def slugify(value: str) -> str:
    return _common_slugify(value, allow_hangul=True, fallback="node")


def parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    match = FRONTMATTER_RE.match(raw)
    if not match:
        return {}, raw

    frontmatter: dict[str, Any] = {}
    block = match.group(1)
    current_key: str | None = None

    for line in block.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("- ") and current_key:
            frontmatter.setdefault(current_key, [])
            frontmatter[current_key].append(stripped[2:].strip().strip("'\""))
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        current_key = key
        if not value:
            frontmatter[key] = []
            continue
        if value.startswith("[") and value.endswith("]"):
            items = [item.strip().strip("'\"") for item in value[1:-1].split(",") if item.strip()]
            frontmatter[key] = items
        else:
            frontmatter[key] = value.strip("'\"")

    return frontmatter, raw[match.end():]


def normalize_wikilink(link: str) -> str:
    core = link.split("|", 1)[0].split("#", 1)[0].strip()
    core = core.replace("\\", "/")
    if core.endswith(".md"):
        core = core[:-3]
    return core


_NOTE_PREFIX = {"Document": "doc-obsidian", "TextUnit": "text-obsidian", "Topic": "topic-note"}


def _note_id(workspace: str, path: str, kind: str) -> str:
    return sha_id(_NOTE_PREFIX[kind], f"{workspace}::{path}")


def build_note_record(root: Path, path: Path) -> NoteRecord:
    raw, _ = read_text_file(path)
    modified_at = int(path.stat().st_mtime)  # 쓰는 동안에는 파일을 다시 보지 않는다(#342).
    frontmatter, body = parse_frontmatter(raw)
    rel_path = path.relative_to(root).as_posix()
    title = str(frontmatter.get("title") or path.stem)
    workspace_id = vault_workspace_id(root)

    inline_tags = TAG_RE.findall(body)
    fm_tags = frontmatter.get("tags") or []
    if isinstance(fm_tags, str):
        fm_tags = [fm_tags]
    tags = sorted({tag.strip("#") for tag in [*fm_tags, *inline_tags] if tag})

    wikilinks = [normalize_wikilink(match) for match in WIKILINK_RE.findall(body)]
    folders = rel_path.split("/")[:-1]

    return NoteRecord(
        path=path,
        rel_path=rel_path,
        title=title,
        note_doc_id=_note_id(workspace_id, rel_path, "Document"),
        note_text_id=_note_id(workspace_id, rel_path, "TextUnit"),
        note_topic_id=_note_id(workspace_id, rel_path, "Topic"),
        text=body.strip(),
        frontmatter=frontmatter,
        tags=tags,
        wikilinks=[link for link in wikilinks if link],
        folders=folders,
        modified_at=modified_at,
        source_id=str(path.resolve()),
    )


def folder_topic_id(workspace_id: str, folder_path: str) -> str:
    return sha_id("topic-folder", f"{workspace_id}::{folder_path}")


def tag_topic_id(workspace_id: str, tag: str) -> str:
    return sha_id("topic-tag", f"{workspace_id}::{tag.lower()}")


def unresolved_link_topic_id(workspace_id: str, link: str) -> str:
    return sha_id("topic-link", f"{workspace_id}::{link.lower()}")


def vault_workspace_id(vault_root: Path) -> str:
    digest = hashlib.sha1(str(vault_root.resolve()).encode("utf-8")).hexdigest()[:8]
    return f"obsidian-{slugify(vault_root.name)}-{digest}"


def note_theme(note: NoteRecord) -> str:
    haystack = " ".join([note.rel_path, note.title, *note.tags]).lower()
    if any(term in haystack for term in ["조경", "landscape", "garden", "tree", "plant", "정원"]):
        return "landscape"
    if any(term in haystack for term in ["alex", "alexai"]):
        return "alex"
    if any(term in haystack for term in ["ai", "agent", "llm", "rag", "ontology", "neo4j", "opencrab"]):
        return "ai"
    return "default"


def topic_theme(name: str) -> str:
    haystack = name.lower()
    if any(term in haystack for term in ["조경", "landscape", "garden", "tree", "plant", "정원"]):
        return "landscape"
    if any(term in haystack for term in ["alex", "alexai"]):
        return "alex"
    if any(term in haystack for term in ["ai", "agent", "llm", "rag", "ontology", "neo4j", "opencrab"]):
        return "ai"
    return "default"


def theme_color(theme: str) -> str:
    palette = {
        "landscape": "#5ea85b",
        "ai": "#e38b2c",
        "alex": "#d97ab5",
        "default": "#7f8c8d",
    }
    return palette.get(theme, palette["default"])


def excerpt(text: str, limit: int = 1200) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    return compact[:limit]


class _VaultRootError(ValueError):
    pass


def _collect_notes(vault_root: Path) -> tuple[list[NoteRecord], list[dict[str, str]]]:
    """Read and parse the vault without holding the shared write lock.

    읽지 못한 파일과 하위 폴더는 건너뛴다. 루트 폴더를 열지 못하면 중단한다.
    """
    def fail_scan(error: OSError) -> None:
        folder = Path(error.filename) if error.filename else vault_root
        if folder == vault_root:
            raise _VaultRootError("--vault-root must be a readable directory") from error
        rel = folder.relative_to(vault_root).as_posix()
        failed.append({"item": f"folder:{rel}", "error": type(error).__name__})

    notes: list[NoteRecord] = []
    failed: list[dict[str, str]] = []
    paths = (Path(folder) / name for folder, _, names in os.walk(vault_root, onerror=fail_scan)
             for name in names if name.endswith(".md"))
    for path in sorted(paths):
        rel = path.relative_to(vault_root).as_posix()
        with _isolate_item_error(f"note:{rel}", failed, isolate=_COLLECT_ISOLATE):
            notes.append(build_note_record(vault_root, path))
    return notes, failed


def _import_vault_unlocked(
    vault_root: Path, local_data_dir: Path, notes: list[NoteRecord] | None = None, pack_id: str | None = None,
    lock: Callable[[], Any] = nullcontext, collect_failures: Sequence[dict[str, str]] = (),
    *, prune: bool = False,
) -> dict[str, Any]:
    """저장소를 열고 가져온다. 쓰는 동안에만 ``lock``을 잡는다. 주지 않으면 호출자가 잠금을 맡는다."""
    settings = get_settings().at_folder(local_data_dir)
    stores: list[Any] = []
    try:
        for make in (make_graph_store, make_doc_store, make_sql_store, make_vector_store):
            stores.append(make(settings))
        return _write_vault(vault_root, stores, notes, pack_id, lock, collect_failures, prune=prune)
    finally:
        for store in reversed(stores):  # #985: 거부와 실패로 끝나도 닫는다.
            close_quietly(store, "vault import store")


def _topic(node_id: str, name: str, vault_root: Path, theme: str, **properties: Any) -> dict[str, Any]:
    return {
        "space": "concept",
        "node_type": "Topic",
        "node_id": node_id,
        "properties": {
            "name": name,
            "source": "obsidian",
            "workspace_id": vault_workspace_id(vault_root),
            "workspace_label": vault_root.name,
            **properties,
            "viz_theme": theme,
            "viz_color": theme_color(theme),
        },
    }


def _note_nodes(note: NoteRecord, vault_root: Path) -> list[dict[str, Any]]:
    """노트 하나의 문서, 글, 주제 노드."""
    theme = note_theme(note)
    text_excerpt = excerpt(note.text)
    common = {
        "source": "obsidian",
        "source_path": note.rel_path,
        "workspace_label": vault_root.name,
        "workspace_id": vault_workspace_id(vault_root),
        "obsidian_rel_path": note.rel_path,
        "viz_theme": theme,
        "viz_color": theme_color(theme),
    }
    return [
        {
            "space": "resource",
            "node_type": "Document",
            "node_id": note.note_doc_id,
            "properties": {
                "name": note.title,
                "title": note.title,
                "summary": text_excerpt[:400],
                "obsidian_theme": theme,
                **common,
            },
        },
        {
            "space": "evidence",
            "node_type": "TextUnit",
            "node_id": note.note_text_id,
            "properties": {
                "title": note.title,
                "text": text_excerpt,
                "char_count": len(note.text),
                "modified_at": note.modified_at,
                **common,
            },
        },
        _topic(
            note.note_topic_id, note.title, vault_root, theme,
            obsidian_kind="note", obsidian_rel_path=note.rel_path,
        ),
    ]


def _vault_node(props: dict[str, Any], kind: str, node_id: str, workspace: str) -> str | None:
    """표지와 경로에서 다시 만든 id가 모두 맞으면 노트의 경로나 주제의 이름을 낸다."""
    if props.get("source") != "obsidian" or props.get("workspace_id") != workspace:
        return None
    rel = props.get("obsidian_rel_path")
    if isinstance(rel, str) and rel.endswith(".md") and not Path(rel).is_absolute() and ".." not in Path(rel).parts:
        if kind == "Topic":
            if props.get("obsidian_kind") != "note":
                return None
        elif props.get("source_path") != rel:
            return None
        if kind in _NOTE_PREFIX and node_id == _note_id(workspace, rel, kind):
            return rel
    if kind == "Topic":
        if props.get("obsidian_kind") == "tag":
            value, make_id = props.get("name"), tag_topic_id
        elif props.get("obsidian_kind") == "wikilink_stub":
            value, make_id = props.get("obsidian_target"), unresolved_link_topic_id
        else:
            value, make_id = props.get("obsidian_path"), folder_topic_id
        if isinstance(value, str) and value and node_id == make_id(workspace, value):
            return value
    return None


def _owned_vector(row: dict[str, Any], pack_id: str, item_id: str, source: tuple[str, str] | None) -> bool:
    meta = row["metadata"] or {}
    if meta.get("pack_id") != pack_id:
        return False
    if source:
        workspace, rel = source
        return (meta.get("source") == "obsidian" and meta.get("source_id") == item_id
                and meta.get("workspace_id", workspace) == workspace and meta.get("relative_path", rel) == rel)
    return meta.get("node_id") == item_id and meta.get("source") == pack_id


class _Cleanup:
    """현재 노트의 관계를 맞춘다. 사라진 노트와 쓰지 않는 주제는 요청이 있을 때만 지운다."""

    def __init__(self, root: Path, stores: list[Any], pack_id: str) -> None:
        self.root, self.workspace = root.resolve(), vault_workspace_id(root)
        self.graph, self.docs, _, self.vector = stores
        self.pack_id = pack_id
        self.versioned: set[str] = set()
        self.edges = self.nodes = self.sources = self.blocked = self.unverified = 0

    def remove_edges(self, origin: str, relation: str, path: str, keep: set[str | None]) -> None:
        source_path = None if relation == "part_of" else path
        for key, (props, kind, target) in self.graph.related_nodes(origin, [relation], out=True).items():
            other = key[2]
            if other in keep or props.get("pack_id") != self.pack_id:
                continue
            if props.get("source") != "obsidian":
                self.unverified += not props.get("source")
                continue
            name = _vault_node(target, kind, other, self.workspace)
            if (props.get("workspace_id") != self.workspace or props.get("source_path") != source_path
                    or target.get("pack_id") != self.pack_id or not name
                    or not self._matches_target(relation, path, other, name)):
                self.unverified += 1
                continue
            if self.graph.delete_edge(*key, owner_pack_id=self.pack_id):
                self.edges += 1

    def _matches_target(self, relation: str, path: str, other: str, name: str) -> bool:
        if relation == "mentions":
            return other == tag_topic_id(self.workspace, name)
        if relation == "related_to":
            return other in (_note_id(self.workspace, name, "Topic"), unresolved_link_topic_id(self.workspace, name))
        if relation == "contains":
            return other == _note_id(self.workspace, path, "TextUnit")
        if relation == "describes":
            return (other == _note_id(self.workspace, path, "Topic")
                    or (path.startswith(name + "/") and other == folder_topic_id(self.workspace, name)))
        return relation == "part_of" and name == path.rpartition("/")[0] and other == folder_topic_id(self.workspace, name)

    def _remove_node(self, node_id: str, kind: str, space: str, *, source: tuple[str, str] | None = None) -> None:
        # delete_node는 다른 팩의 엣지와 수동 엣지까지 지운다. 양쪽 방향으로 어떤 관계도 남지 않아야 한다.
        if node_id in self.versioned or self.graph._fetch_one(
            f"SELECT 1 FROM {self.graph._table('graph_edges')} WHERE from_id=:id OR to_id=:id LIMIT 1",
            {"id": node_id},
        ):
            self.blocked += 1
            return
        doc = self.docs.get_node_doc(space, node_id)
        if doc:
            props = doc["properties"]
            if (doc["node_type"] != kind or props.get("pack_id") != self.pack_id or props.get("source") != "obsidian"
                    or (not source and not _vault_node(props, kind, node_id, self.workspace))):
                self.unverified += 1
                return
        row = self.vector.get_by_id(node_id)
        if row and row.get("property_decode_error"):
            self.unverified += 1
            return
        if row:
            if _owned_vector(row, self.pack_id, node_id, source):
                self.vector.delete([node_id], pack_id=self.pack_id)
            else:
                self.unverified += 1
        if doc:
            self.docs.delete_node_doc(space, node_id)
        if self.graph.delete_node(kind, node_id):
            self.nodes += 1
        if source:
            self.sources += self.docs.delete_sources_with_state([node_id])

    def source_matches(self, source_id: str, rel: str | None, row: dict[str, Any] | None) -> bool:
        # 같은 파일을 다른 경로로 가져올 수 있다. 지울 때만 원문 행의 폴더와 경로까지 대조한다.
        if row is not None:
            meta = row["metadata"]
            if meta.get("pack_id") != self.pack_id or meta.get("source") != "obsidian":
                return False
            if rel is not None and (meta.get("workspace_id") != self.workspace or meta.get("relative_path") != rel):
                return False
        return all(node.get("node_type") == "TextUnit" and node.get("source") == "obsidian"
                   and node.get("pack_id") == self.pack_id and node.get("space") == "evidence"
                   and node.get("workspace_id", self.workspace) == self.workspace
                   for node in self.graph.get_nodes_by_id(source_id))

    def _remove_source(self, rel: str, live_sources: set[str]) -> bool:
        """이 경로에서 더 지울 원문이 없으면 참을 낸다."""
        source_id = str(self.root / rel)
        if source_id in live_sources:
            return True
        row = self.docs.get_source(source_id)
        if row:
            if not self.source_matches(source_id, rel, row):
                self.unverified += 1
                return False
            self._remove_node(source_id, "TextUnit", "evidence", source=(self.workspace, rel))
            if self.docs.get_source(source_id):
                return False
        if (self.graph.get_nodes_by_id(source_id) or self.docs.get_node_doc("evidence", source_id)
                or self.vector.get_by_id(source_id)):
            self.unverified += not row
            return False
        return True

    def finish(self, notes: list[NoteRecord], unreadable: set[str], unreadable_dirs: tuple[str, ...],
               topics: set[str], *, prune: bool, skipped: bool) -> dict[str, Any]:
        live = topics | {i for n in notes for i in (n.note_doc_id, n.note_text_id, n.note_topic_id)}
        by_path: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        unused: list[tuple[str, str, str]] = []
        folders: dict[str, str] = {}
        keys = self.graph.list_node_keys_scoped([self.pack_id], where={"workspace_id": self.workspace})
        for owner, space, node_id, kind in keys:
            if owner != self.pack_id or node_id in live or (kind == "TextUnit" and Path(node_id).is_absolute()):
                continue
            props = self.graph.get_node(kind, node_id)
            name = _vault_node(props, kind, node_id, self.workspace) if props else None
            if not name or not space or not props:
                self.unverified += 1
            elif props.get("obsidian_rel_path"):
                if name in unreadable or name.startswith(unreadable_dirs):
                    continue
                by_path[name].append((node_id, kind, space))
            else:
                unused.append((node_id, kind, space))
                if props.get("obsidian_path"):
                    folders[node_id] = name

        # 수집 뒤에 생긴 파일과 링크 폴더 안의 파일은 남긴다. 대소문자만 바꾼 옛 이름은 지운다.
        collected = {n.rel_path.casefold() for n in notes}
        missing = {rel: rows for rel, rows in by_path.items()
                   if rel.casefold() in collected or not os.path.lexists(self.root / rel)}
        if prune and not skipped:
            candidates = {node_id for rows in missing.values() for node_id, _, _ in rows}
            candidates.update(str(self.root / rel) for rel in missing)
            candidates.update(node_id for node_id, _, _ in unused)
            self.versioned = version_owned_now(self.graph, candidates)
            # 먼저 이 가져오기가 만든 엣지만 끊는다. 다른 엣지가 남은 노드는 그대로 둔다.
            for rel, rows in missing.items():
                for node_id, kind, _ in rows:
                    for relation in {"Document": ["contains"], "TextUnit": ["describes", "mentions"],
                                     "Topic": ["related_to"]}[kind]:
                        self.remove_edges(node_id, relation, rel, set())
            for node_id, folder in folders.items():
                self.remove_edges(node_id, "part_of", folder, set())
            live_sources = {n.source_id for n in notes}
            for rel, rows in missing.items():
                removed = self._remove_source(rel, live_sources)
                # 다섯 파일은 한꺼번에 되돌릴 수 없다. 재실행에서 경로를 찾도록 문서 노드를 마지막에 지운다.
                for row in sorted(rows, key=lambda item: item[1] == "Document"):
                    if row[1] == "Document" and not removed:
                        continue
                    self._remove_node(*row)
            for row in unused:
                self._remove_node(*row)

        return {
            "notes_missing": len(missing), "topics_unused": len(unused), "cleanup_skipped": skipped,
            "edges_deleted": self.edges, "nodes_deleted": self.nodes, "sources_deleted": self.sources,
            "nodes_blocked": self.blocked, "unverified_items": self.unverified,
        }


def _write_vault(
    vault_root: Path, stores: list[Any], notes: list[NoteRecord] | None, pack_id: str | None, lock: Callable[[], Any],
    collect_failures: Sequence[dict[str, str]] = (), *, prune: bool = False,
) -> dict[str, Any]:
    if notes is None:
        notes, collect_failures = _collect_notes(vault_root)
    failed_notes = list(collect_failures)
    unreadable = {item["item"].removeprefix("note:") for item in collect_failures if item["item"].startswith("note:")}
    unreadable_dirs = tuple(item["item"].removeprefix("folder:") + "/" for item in collect_failures
                            if item["item"].startswith("folder:"))
    unreadable_names = {Path(path).stem for path in unreadable}
    workspace_id = vault_workspace_id(vault_root)

    note_by_rel = {note.rel_path[:-3] if note.rel_path.endswith(".md") else note.rel_path: note for note in notes}
    note_by_basename: dict[str, list[NoteRecord]] = defaultdict(list)
    for note in notes:
        note_by_basename[note.path.stem].append(note)

    graph, docs, sql, vector = stores
    builder = OntologyBuilder(graph, docs, sql, vec=vector)
    hybrid = _SourceWriter(vector, graph, doc_store=docs)

    # #148: builder.add_node/add_edge now require a bound principal + pack_id.
    # The caller (import_vault) opens principal_scope around this call, so
    # current_principal() resolves here -- this function does not bind one
    # itself (its direct callers, e.g. tests, are expected to bind their own).
    from opencrab.auth import current_principal
    from opencrab.pack.ownership import resolve_write_pack

    with lock():
        target_pack_id = resolve_write_pack(sql, current_principal(), pack_id)
        vectors = _Vectors(builder, stores, target_pack_id, lock)
        cleanup = _Cleanup(vault_root, stores, target_pack_id)

    nodes = _WriteTally("node")
    edges = _WriteTally("edge")
    nodes_without_vector = notes_without_vector = 0

    def add_node(node: dict[str, Any], label: str) -> None:
        nonlocal nodes_without_vector
        # 앞서 가져온 노드는 새 내용으로 바꾼다. 임베딩하는 동안 다른 쓰기가 바꾼 노드는 지문이 달라 거부된다.
        receipt, missing = vectors.write(node["node_id"], lambda embed: builder.add_node(
            **node, pack_id=target_pack_id, write_vector=embed,
            _expected_current_digest=vectors.digests.get(node["node_id"])))
        if nodes.record(receipt, label) and missing:
            nodes_without_vector += 1

    failed_items: list[dict[str, str]] = []
    edge_props = {
        "source": "obsidian",
        "workspace_id": workspace_id,
        "workspace_label": vault_root.name,
    }

    folder_paths = set()
    tag_names = set()
    unresolved_links: set[str] = set()
    link_targets: dict[str, str | None] = {}
    skipped_links = 0

    def link_target(link: str) -> str | None:
        """읽은 노트의 경로가 맞으면 그 노트를 쓴다. 읽지 못한 이름은 추측하지 않는다."""
        if link in note_by_rel:
            return note_by_rel[link].note_topic_id
        name = Path(link).name
        if unreadable_dirs or name in unreadable_names:
            return None
        matches = note_by_basename.get(name, [])
        if len(matches) == 1:
            return matches[0].note_topic_id
        unresolved_links.add(link)
        return unresolved_link_topic_id(workspace_id, link)

    for note in notes:
        for depth in range(1, len(note.folders) + 1):
            folder_paths.add("/".join(note.folders[:depth]))
        tag_names.update(note.tags)
        for link in note.wikilinks:
            if link not in link_targets:
                link_targets[link] = link_target(link)

    # 폴더의 부모는 이름 순서로 앞에 있으므로 part_of 엣지의 끝 노드가 먼저 저장된다.
    named: list[tuple[str, str, dict[str, Any], str | None]] = [
        *((f"folder:{path}", path, _topic(
            folder_topic_id(workspace_id, path), path.split("/")[-1], vault_root, topic_theme(path),
            obsidian_path=path,
        ), path.rsplit("/", 1)[0] if "/" in path else None) for path in sorted(folder_paths)),
        *((f"tag:{tag}", tag, _topic(
            tag_topic_id(workspace_id, tag), tag, vault_root, topic_theme(tag), obsidian_kind="tag",
        ), None) for tag in sorted(tag_names)),
        *((f"link:{link}", link, _topic(
            unresolved_link_topic_id(workspace_id, link), Path(link).name, vault_root, topic_theme(link),
            obsidian_kind="wikilink_stub", obsidian_target=link,
        ), None) for link in sorted(unresolved_links)),
    ]
    # 꼬리표와 링크의 id는 대소문자를 가리지 않는다. 대소문자만 다른 이름은 앞의 것 하나로 저장한다.
    unique: dict[str, tuple[str, str, dict[str, Any], str | None]] = {}
    for topic in named:
        unique.setdefault(topic[2]["node_id"], topic)
    topics = list(unique.values())
    for start in range(0, len(topics), _BATCH):
        batch = topics[start:start + _BATCH]
        with vectors.locked([([node], None) for _, _, node, _ in batch]):
            for item, label, node, parent in batch:
                with _isolate_item_error(item, failed_items, isolate=_WRITE_ISOLATE):
                    add_node(node, label)
                    if parent:
                        edges.record(
                            builder.add_edge(
                                "concept",
                                node["node_id"],
                                "part_of",
                                "concept",
                                folder_topic_id(workspace_id, parent),
                                properties=edge_props,
                                pack_id=target_pack_id,
                            ),
                            f"{label}-[part_of]->{parent}",
                        )

    written: list[NoteRecord] = []

    def stored_text(note: NoteRecord, *, check_owner: bool = False) -> str | None:
        row = docs.get_source(note.source_id)
        if check_owner and not cleanup.source_matches(note.source_id, None, row):
            raise NoteConflictError(
                "Another tool such as opencrab ingest already used this source path. "
                "Import into another pack or remove the earlier source and try again."
            )
        return None if row is None else row["text"]

    def write_note(note: NoteRecord, note_nodes: list[dict[str, Any]], before: str | None) -> None:
        nonlocal notes_without_vector
        with _isolate_item_error(f"note:{note.rel_path}", failed_notes, isolate=_WRITE_ISOLATE):
            if stored_text(note, check_owner=True) != before:
                raise NoteConflictError("the stored text changed while the note was embedded; import the vault again")
            failures = nodes.failed, edges.failed
            for node in note_nodes:
                add_node(node, note.rel_path)

            receipt, missing = vectors.write(note.source_id, lambda embed: write_source(
                sql, hybrid, docs, vector, graph=graph, text=note.text, source_id=note.source_id,
                metadata={
                    "source": "obsidian",
                    "workspace_id": workspace_id,
                    "workspace_label": vault_root.name,
                    "relative_path": note.rel_path,
                    "title": note.title,
                    "tags": note.tags,
                    "wikilinks": note.wikilinks,
                },
                pack_id=target_pack_id, write_vector=embed,
            ), source=(workspace_id, note.rel_path))
            if not source_write_confirmed(receipt["stores"]):
                # 저장소가 쓰지 못하는 상태다. 다음 노트도 같으므로 멈춘다(#190).
                raise RuntimeError(f"note text not stored: {'; '.join(store_write_failures(receipt['stores']))}")
            notes_without_vector += missing

            edges.record(
                builder.add_edge(
                    "resource",
                    note.note_doc_id,
                    "contains",
                    "evidence",
                    note.note_text_id,
                    properties={**edge_props, "source_path": note.rel_path},
                    pack_id=target_pack_id,
                ),
                f"{note.rel_path}-[contains]",
            )
            edges.record(
                builder.add_edge(
                    "evidence",
                    note.note_text_id,
                    "describes",
                    "concept",
                    note.note_topic_id,
                    properties={**edge_props, "source_path": note.rel_path},
                    pack_id=target_pack_id,
                ),
                f"{note.rel_path}-[describes]->topic",
            )

            for depth in range(1, len(note.folders) + 1):
                folder_path = "/".join(note.folders[:depth])
                edges.record(
                    builder.add_edge(
                        "evidence",
                        note.note_text_id,
                        "describes",
                        "concept",
                        folder_topic_id(workspace_id, folder_path),
                        properties={**edge_props, "source_path": note.rel_path},
                        pack_id=target_pack_id,
                    ),
                    f"{note.rel_path}-[describes]->{folder_path}",
                )

            for tag in note.tags:
                edges.record(
                    builder.add_edge(
                        "evidence",
                        note.note_text_id,
                        "mentions",
                        "concept",
                        tag_topic_id(workspace_id, tag),
                        properties={**edge_props, "source_path": note.rel_path},
                        pack_id=target_pack_id,
                    ),
                    f"{note.rel_path}-[mentions]->{tag}",
                )

            if failures == (nodes.failed, edges.failed):
                written.append(note)

    for start in range(0, len(notes), _BATCH):
        batch_notes = [(note, _note_nodes(note, vault_root), stored_text(note)) for note in notes[start:start + _BATCH]]
        with vectors.locked([(note_nodes, note) for note, note_nodes, _ in batch_notes]):
            for note, note_nodes, before in batch_notes:
                write_note(note, note_nodes, before)

    # 엣지는 끝 노드가 있어야 저장된다. 뒤에 쓰는 노트로 가는 링크도 있으므로 노트를 모두 쓴 뒤에 쓴다(#1159).
    # 다른 팩이 가진 노트로 가는 링크는 예외가 되므로 링크마다 격리한다.
    with vectors.locked():
        for note in written:
            for link in note.wikilinks:
                target_topic_id = link_targets[link]
                if target_topic_id is None:
                    skipped_links += 1
                    continue
                label = f"{note.rel_path}-[related_to]->{link}"
                with _isolate_item_error(f"link:{label}", failed_items, isolate=_WRITE_ISOLATE):
                    edges.record(
                        builder.add_edge(
                            "concept",
                            note.note_topic_id,
                            "related_to",
                            "concept",
                            target_topic_id,
                            properties={**edge_props, "source_path": note.rel_path},
                            pack_id=target_pack_id,
                        ),
                        label,
                    )

        with vectors.delete_unit() as pack:
            for note in written:
                cleanup.remove_edges(note.note_text_id, "mentions", note.rel_path,
                                     {tag_topic_id(workspace_id, tag) for tag in note.tags})
                # 읽지 못한 이름은 전에 어느 노트나 임시 주제로 풀렸는지 알 수 없다.
                if not collect_failures:
                    cleanup.remove_edges(note.note_topic_id, "related_to", note.rel_path,
                                         {link_targets[link] for link in note.wikilinks})
            skipped = bool(not notes or failed_notes or failed_items or nodes.failed or edges.failed
                           or nodes_without_vector or notes_without_vector or not vector.available)
            result = cleanup.finish(notes, unreadable, unreadable_dirs, set(unique), prune=prune, skipped=skipped)
            if cleanup.edges or cleanup.nodes or cleanup.sources:
                record_pack_write(sql, target_pack_id, ingested=False, row=pack)

    return {
        **result,
        "notes": len(notes),
        "nodes_written": nodes.written,
        "edges_written": edges.written,
        "node_write_failures": nodes.failed,
        "edge_write_failures": edges.failed,
        "notes_without_vector": notes_without_vector,
        "nodes_without_vector": nodes_without_vector,
        "folder_topics": len(folder_paths),
        "tag_topics": len(tag_names),
        "unresolved_link_topics": len(unresolved_links),
        "skipped_links": skipped_links,
        "failed_items": failed_items,
        "failed_notes": failed_notes,
        "notes_failed": len(failed_notes),
    }


def import_vault(
    vault_root: Path, local_data_dir: Path, pack_id: str | None = None, *, prune: bool = False,
) -> dict[str, Any]:
    """Import a vault. Set prune to remove missing notes and unused topics."""
    from opencrab.auth import principal_scope, require_local_principal
    from opencrab.config import resolve_data_folder
    from opencrab.stores._single_file import reject_single_root
    from opencrab.stores.factory import hold_single_file

    local_data_dir = Path(resolve_data_folder(local_data_dir))  # 저장소와 잠금이 같은 폴더를 본다(#702).
    settings = get_settings().at_folder(local_data_dir)
    if not settings.single_sqlite_file:
        # 열 수 없는 단일 SQLite root는 write.lock과 DB 파일을 만들기 전에 거부한다(B11).
        reject_single_root(str(local_data_dir))

    # 잠금 밖에서 먼저 수집한다(#190) -- vault 파싱은 순수 파일 읽기이므로 다른
    # 프로세스의 쓰기를 그 시간만큼 막을 이유가 없다. 이 순서는 수정 전 코드와
    # 동일하다.
    notes, collect_failures = _collect_notes(vault_root)
    # #148: builder.add_node/add_edge now require a bound principal -- this
    # is a standalone process entry point, so bind the local user here (same
    # as opencrab.cli's write paths) rather than assume one is already bound.
    # The user is the one of the folder that takes the notes (#973).
    principal = require_local_principal(settings)
    refuse_unready_local_model(settings)
    with hold_single_file(settings), principal_scope(principal):
        return _import_vault_unlocked(
            vault_root, local_data_dir, notes, pack_id=pack_id, lock=lambda: write_lock(str(local_data_dir)),
            collect_failures=collect_failures, prune=prune,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Import an Obsidian vault into the OpenCrab ontology.", allow_abbrev=False)
    parser.add_argument("--vault-root", type=expand_user_path, required=True)
    parser.add_argument(
        "--prune", action="store_true",
        help="Delete missing notes and unused topics from this vault. By default, report only their counts.",
    )
    parser.add_argument("--local-data-dir", type=expand_user_path, default=None, help="Defaults to LOCAL_DATA_DIR.")
    parser.add_argument(
        "--pack-id",
        dest="pack_id",
        default=None,
        help="Destination pack_id. Defaults to the local user's default pack.",
    )
    args = parser.parse_args()

    if not args.vault_root:
        parser.exit(1, "--vault-root requires a non-empty directory path\n")
    try:
        result = import_vault(
            vault_root=Path(args.vault_root),
            local_data_dir=Path(args.local_data_dir or get_settings().local_data_dir),
            pack_id=args.pack_id, prune=args.prune,
        )
    except _VaultRootError as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, ensure_ascii=False))
    if result["node_write_failures"] or result["edge_write_failures"]:
        print(
            f"WARNING: {result['node_write_failures']} node and "
            f"{result['edge_write_failures']} edge writes did not reach every required store",
            file=sys.stderr,
        )
    if result["failed_notes"] or result["failed_items"]:
        print(
            f"WARNING: {len(result['failed_notes'])} note(s) and "
            f"{len(result['failed_items'])} folder/tag/link item(s) were skipped -- "
            "see the failure list for causes",
            file=sys.stderr,
        )

    if result["notes_without_vector"] or result["nodes_without_vector"]:
        print(
            f"WARNING: {result['notes_without_vector']} note text(s) and {result['nodes_without_vector']} node(s) "
            "were stored without a vector and are not in semantic search -- "
            "import the vault again when the embedding server or the local model works",
            file=sys.stderr,
        )

    # #189 의 부분 실패 종료 코드 계약을 그대로 재사용한다(opencrab/cli.py).
    from opencrab.cli import _exit_if_partial_failure

    _exit_if_partial_failure(
        bool(
            result["node_write_failures"]
            or result["edge_write_failures"]
            or result["failed_notes"]
            or result["failed_items"]
            or result["notes_without_vector"]
            or result["nodes_without_vector"]
        )
    )


if __name__ == "__main__":
    main()
