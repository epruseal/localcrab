"""Check a transfer archive once and keep its rows in a private SQLite file."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import zipfile
import zlib
from contextlib import closing, contextmanager, suppress

from opencrab.common.graph_identity import parse_properties_object
from opencrab.pack import export, ownership
from opencrab.pack import fork_remap as remap
from opencrab.versions.admin import AdminError
from opencrab.versions.owned import is_reserved

FILES = {"nodes": "graph/nodes.jsonl", "edges": "graph/edges.jsonl",
         "sources": "sources/index.jsonl"}
MANIFEST = "manifest.json"


def check(ok, error="invalid_archive"):
    if not ok:
        raise AdminError(error)


def _lines(archive, name, size):
    info = archive.getinfo(name)
    check(info.file_size == size)
    with archive.open(info) as stream:
        while True:
            data = stream.readline(min(export.MAX_LINE + 1, size + 1))
            if not data:
                break
            size -= len(data)
            check(size >= 0)
            check(len(data) <= export.MAX_LINE, "archive_limit")
            yield data
        check(size == 0)


def _manifest(archive, pack):
    entries = archive.infolist()
    check(len(entries) <= 64, "archive_limit")
    check(sum(e.file_size for e in entries) <= export.MAX_TOTAL, "archive_limit")
    for entry in entries:
        check(entry.file_size <= export.MAX_FILE, "archive_limit")
        check(entry.orig_filename == entry.filename and not entry.flag_bits & 0x41)
        check(entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED))
    for name in (MANIFEST, *FILES.values()):
        check(archive.namelist().count(name) == 1)
    size = archive.getinfo(MANIFEST).file_size
    check(size <= 1 << 20, "archive_limit")
    m = parse_properties_object(b"".join(_lines(archive, MANIFEST, size)))
    t = m.get("transfer")
    check(m.get("format_version") == "opencrab-pack-v1" and isinstance(t, dict)
          and type(t.get("version")) is int and t["version"] == 1
          and isinstance(t.get("requires"), list)
          and all(name == "sources" for name in t["requires"]),
          "unsupported_format")
    src = m["pack_id"]
    if not (isinstance(src, str) and src.strip()):
        raise AdminError("invalid_pack_id", "the archive has no pack_id")
    if reason := ownership.validate_pack_id_format(
        src if pack is None else pack, max_len=ownership.PACK_ID_COLUMN_LIMIT
    ):
        raise AdminError("invalid_pack_id", f"{reason}; set another name with --pack-id")
    check(isinstance(m["title"], str) and isinstance(t["files"], dict))
    for field in (t["title"], m["description"]):
        check(field is None or isinstance(field, str))
    return m


def _id(value, node=True):
    # As in a fork, only the id of a node has a length limit.
    check(isinstance(value, str) and value.strip() and "\x00" not in value
          and not (node and len(value) > remap.NODE_ID_COLUMN_LIMIT) and not is_reserved(value), "invalid_id")


def _store(db, axis, row, data):
    # The links table enforces edge identity. Display ids can repeat in older archives.
    key = None if axis == "edges" else row["id"]
    if axis != "edges":
        _id(key, axis == "nodes")
    props = row["metadata" if axis == "sources" else "properties"]
    check(isinstance(props, dict) and all(props.get(k) is None for k in remap.OWNER_KEYS))
    if axis == "sources":
        check(isinstance(row["text"], str) and type(row["complete"]) in (bool, type(None)))
        check(hashlib.sha256(row["text"].encode()).hexdigest() == row["text_sha256"])
    elif axis == "nodes":
        check(isinstance(row["node_type"], str) and row["node_type"])
        check(row["space"] is None or isinstance(row["space"], str) and row["space"])
    else:
        for end in ("from_id", "to_id"):
            _id(row[end])
        for field in ("from_space", "to_space"):
            check(row[field] is None or isinstance(row[field], str) and row[field])
        check(all(isinstance(row[k], str) and row[k] for k in ("from_type", "to_type", "relation")))
        db.execute("INSERT INTO links VALUES(?,?,?,?,?,?,?)",
                   tuple(row[k] for k in ("from_id", "relation", "to_id", "from_space",
                                          "to_space", "from_type", "to_type")))
    db.execute("INSERT INTO items VALUES(?,?,?,?,?)",
               (axis, key, row["space"] if axis == "nodes" else None,
                row["node_type"] if axis == "nodes" else None, data))


def _read(db, file, pack):
    # Bound the directory before ZipFile allocates an object per member.
    end = zipfile._EndRecData(file)
    check(end)
    check(end[zipfile._ECD_ENTRIES_TOTAL] <= 64 and end[zipfile._ECD_SIZE] <= 13 << 20,
          "archive_limit")
    with zipfile.ZipFile(file) as archive:
        m = _manifest(archive, pack)
        for axis, name in FILES.items():
            spec = m["transfer"]["files"][name]
            size = spec["bytes"]
            check(type(size) is int and size >= 0 and type(spec["rows"]) is int)
            check(size <= export.MAX_FILE, "archive_limit")
            digest, rows = hashlib.sha256(), 0
            for data in _lines(archive, name, size):
                check(data.endswith(b"\n") and not data.endswith(b"\r\n"))
                digest.update(data)
                _store(db, axis, parse_properties_object(data), data)
                rows += 1
            count = m["counts"]["chunks" if axis == "sources" else axis]
            check(type(count) is int and rows == spec["rows"] == count)
            check(digest.hexdigest() == spec["sha256"])
    for end in ("a", "b"):
        check(not db.execute(f"SELECT 1 FROM links l LEFT JOIN items n ON n.axis='nodes' "
                             f"AND n.old=l.{end} WHERE n.old IS NULL "
                             f"OR (n.space IS NOT NULL AND n.space IS NOT l.{end}space) "
                             f"OR n.kind!=l.{end}t LIMIT 1").fetchone(), "invalid_endpoint")
    return m


class Mapping:
    """Look up only references present in the current row."""

    def __init__(self, db, predicate="1"):
        self.db, self.predicate = db, predicate

    def __contains__(self, key):
        return self[key] is not None

    def __getitem__(self, key):
        row = self.db.execute(f"SELECT new FROM ids WHERE old=? AND {self.predicate}", (key,))
        return next(row, (None,))[0]


def _names(db, src, dst, fresh):
    anchor = ownership.anchor_node_id(src)
    salt = remap.new_salt() if fresh else None
    for old, space, kind, source in db.execute(
        "SELECT old, max(space), max(kind), max(axis='sources') FROM items "
        "WHERE axis!='edges' GROUP BY old"
    ):
        if fresh or src != dst:
            check(old not in (src, dst), "ambiguous_id")
            if old == anchor:
                check(not source and space in (None, "resource") and kind == "Dataset",
                      "invalid_anchor")
        root = remap.own_text_root(old, src)
        db.execute("INSERT INTO ids VALUES(?,?,?,?,?,?,?)",
                   (old, None, kind is not None, source, root, kind and kind != "TextUnit",
                    remap.own_text_root(old, dst)))
    if src != dst:
        # A property can name the anchor that the archive lacks. This row is neither a node nor a source.
        db.execute("INSERT OR IGNORE INTO ids(old,node,source) VALUES(?,0,0)", (anchor,))
    for old, root, node in db.execute("SELECT old, root, node FROM ids"):
        new = old
        if old == anchor:
            new = ownership.anchor_node_id(dst)
        elif fresh:
            new = remap.remap_id(old, salt)
            if root and not db.execute(
                "SELECT 1 FROM ids WHERE root=? AND keep", (root,)
            ).fetchone():
                others = {k: k for k, in db.execute(
                    "SELECT old FROM ids WHERE target=? LIMIT 1", (root,)) if src != dst}
                check(not remap.rename_own_texts(others, [old], salt=salt, src_pack=src,
                                                 dst_pack=dst), "duplicate_id")
                new = others[old]
        _id(new, node)
        db.execute("UPDATE ids SET new=? WHERE old=?", (new, old))


@contextmanager
def _temporary_db(directory):
    name = None
    try:
        with export._delay_stop():
            fd, name = tempfile.mkstemp(dir=directory)
            os.close(fd)
        with closing(sqlite3.connect(name)) as db:
            try:
                os.unlink(name)
            except PermissionError:
                pass  # Some platforms require a closed file.
            else:
                name = None
            yield db
    finally:
        if name is not None:
            with suppress(FileNotFoundError):  # A stop can come between the unlink and None.
                os.unlink(name)


@contextmanager
def staged(cfg, path, pack, fresh):
    with _temporary_db(os.getenv("TMPDIR") or cfg.local_data_dir) as db:
        db.executescript("""
            PRAGMA journal_mode=OFF;
            CREATE TABLE items(axis,old,space,kind,data,PRIMARY KEY(axis,old));
            CREATE INDEX by_old ON items(old) WHERE axis!='edges';
            CREATE TABLE links(a,r,b,aspace,bspace,at,bt,PRIMARY KEY(a,r,b));
            CREATE TABLE ids(old PRIMARY KEY,new UNIQUE,node,source,root,keep,target);
            CREATE INDEX roots ON ids(root,keep);
            CREATE INDEX targets ON ids(target);
        """)
        try:
            with path.open("rb") as file:
                m = _read(db, file, pack)
            src = m["pack_id"]
            _names(db, src, pack or src, fresh)
        except sqlite3.IntegrityError:
            raise AdminError("duplicate_id") from None
        except (ValueError, TypeError, KeyError, RecursionError, EOFError, zipfile.BadZipFile,
                NotImplementedError, zlib.error):
            raise AdminError("invalid_archive") from None
        yield db, m, pack or src
