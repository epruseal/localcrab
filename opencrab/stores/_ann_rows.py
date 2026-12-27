"""Row storage of the binary ANN cache, in memory or in a file next to the DB (#820, #956).

A row is what the two ANN stages read of one vector: the sign bits, the int8 values and their
scale. ``SqliteVecStore`` owns the cache. This module owns the arrays and the file format, and it
does no database access.

``AnnBuffer`` holds rows in slots. A slot is written once: ``used`` only grows, and no cache
refers to a slot at or after ``used``. So an update can add rows while a query reads the others.

The file (docs/issue-956-ann-cold-start.md) is derived data. Deleting it costs one full build.

- A writer fills a temporary file with plain writes and renames it. A full disk is an ``OSError``,
  not a SIGBUS.
- The header holds a CRC of every region. A reader checks all of them, so a file that lost data in
  a crash or was damaged later is refused.
- A reader maps the file copy-on-write. Processes share the unchanged pages, and the kernel can
  drop them without swap. Rows added later stay private to the process. Nothing here changes a
  published file.
- The header also names the DB state that the rows come from (``AnnLineage``). The store decides
  whether the current DB continues that state.
"""

from __future__ import annotations

import contextlib
import mmap
import os
import secrets
import shutil
import stat
import struct
import time
import zlib
from collections.abc import Callable
from typing import Any, NamedTuple

_MAGIC = b"OCANNROW"
_VERSION = 1
# magic, version, dimension, rows, capacity, lineage (inode, sequence, schema), one CRC per region.
# The CRC of these bytes follows. Native byte order: a file of the other byte order fails the version
# check.
_HEADER = struct.Struct("=8sIIQQQQQ4I")
_HEADER_CRC = struct.Struct("=I")
_REGIONS = ("rowids", "scale", "bits", "q8")
_READ_BYTES = 1024 * 1024
# Region alignment. It is a multiple of the page sizes in use (4, 16 and 64 KiB).
_ALIGN = 65536
# Spare rows (#820): a sixteenth of the rows, at least this many.
_SPARE_MIN = 256
# Free space that a new file must leave on the volume. The DB lives there too.
_MIN_FREE_BYTES = 1024**3
# A temporary file older than this belongs to a dead writer.
_STALE_TMP_SECONDS = 3600.0
_TMP_MARK = ".tmp-"


def _capacity(rows: int) -> int:
    return rows + max(rows // 16, _SPARE_MIN)


class AnnLineage(NamedTuple):
    """The DB state behind a row file: the inode of the DB file, the AUTOINCREMENT sequence of
    ``{table}_rowids``, and ``PRAGMA main.schema_version``. The sequence never decreases within one
    history of the table. SQLite changes the schema version at each CREATE and DROP, so an equal
    value shows that the table is not a new one."""

    inode: int
    sequence: int
    schema: int


def _widths(dim: int) -> dict[str, int]:
    """Bytes per row of each region."""
    return {"rowids": 8, "scale": 4, "bits": dim // 8, "q8": dim}


def _regions(capacity: int, dim: int) -> tuple[dict[str, int], int]:
    """Byte offset of each region, and the file size."""
    offsets: dict[str, int] = {}
    end = _ALIGN
    for name, width in _widths(dim).items():
        offsets[name] = end
        end += -(-capacity * width // _ALIGN) * _ALIGN
    return offsets, end


class AnnBuffer:
    """Slots of quantized rows. ``on_file`` tells whether the arrays map a published file."""

    __slots__ = ("bits", "q8", "scale", "used", "on_file")

    def __init__(self, bits: Any, q8: Any, scale: Any, *, used: int = 0, on_file: bool = False) -> None:
        self.bits = bits
        self.q8 = q8
        self.scale = scale
        self.used = used
        self.on_file = on_file

    @classmethod
    def in_memory(cls, rows: int, dim: int) -> AnnBuffer:
        import numpy as np

        capacity = _capacity(rows)
        return cls(
            np.empty((capacity, dim // 8), dtype=np.uint8),
            np.empty((capacity, dim), dtype=np.int8),
            np.empty(capacity, dtype=np.float32),
        )

    @property
    def capacity(self) -> int:
        return len(self.scale)

    def append(self, rowids: Any, bits: Any, q8: Any, scale: Any) -> int:
        """Write rows into the next free slots and return the first slot. ``rowids`` is unused
        here: only a file records them."""
        start, end = self.used, self.used + len(scale)
        if end > self.capacity:
            raise RuntimeError("ANN cache: no free slot")
        self.bits[start:end] = bits
        self.q8[start:end] = q8
        self.scale[start:end] = scale
        self.used = end
        return start

    def views(self) -> tuple[Any, Any, Any]:
        """The used slots as ``(bits, q8, scale)``. The bit rows are viewed as uint64 when the
        row width allows it: XOR+popcount is ~8x faster."""
        import numpy as np

        bits = self.bits[: self.used]
        if bits.shape[1] % 8 == 0:
            bits = bits.view(np.uint64)
        return bits, self.q8[: self.used], self.scale[: self.used]


class AnnFileWriter:
    """Writes one ANN row file. ``append`` has the signature of ``AnnBuffer.append``.

    ``finish`` publishes the file under ``path`` and returns it as a buffer. ``close`` removes the
    temporary file when ``finish`` did not publish it. Every failure is an ``OSError``.
    """

    def __init__(self, path: str, rows: int, dim: int, *, mode: int, lineage: AnnLineage) -> None:
        self.path = path
        self._lineage = lineage
        self._crc = dict.fromkeys(_REGIONS, 0)
        self._dim = dim
        self._capacity = _capacity(rows)
        self._offsets, self._size = _regions(self._capacity, dim)
        self._rows = 0
        self._fd = -1
        self._tmp = f"{path}{_TMP_MARK}{os.getpid()}-{secrets.token_hex(4)}"
        remove_stale_tmp(path)
        free = shutil.disk_usage(os.path.dirname(path)).free
        if free < self._size + _MIN_FREE_BYTES:
            raise OSError("not enough free space for the ANN row file")
        self._fd = os.open(self._tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0), 0o600)
        try:
            os.fchmod(self._fd, mode)
            os.ftruncate(self._fd, self._size)
        except BaseException:
            self.close()
            raise

    def append(self, rowids: Any, bits: Any, q8: Any, scale: Any) -> int:
        import numpy as np

        start = self._rows
        if len(scale) == 0:
            return start
        if start + len(scale) > self._capacity:
            raise RuntimeError("ANN cache: no free slot")
        widths = _widths(self._dim)
        for name, values, dtype in (
            ("rowids", rowids, np.int64), ("scale", scale, np.float32), ("bits", bits, np.uint8), ("q8", q8, np.int8),
        ):
            block = memoryview(np.ascontiguousarray(values, dtype=dtype)).cast("B")
            self._crc[name] = zlib.crc32(block, self._crc[name])
            self._write(block, self._offsets[name] + start * widths[name])
        self._rows = start + len(scale)
        return start

    def _write(self, block: bytes | memoryview, offset: int) -> None:
        view = memoryview(block)
        while len(view):
            done = os.pwrite(self._fd, view, offset)
            view, offset = view[done:], offset + done

    def finish(self) -> AnnBuffer:
        header = _HEADER.pack(
            _MAGIC, _VERSION, self._dim, self._rows, self._capacity, *self._lineage,
            *(self._crc[name] for name in _REGIONS),
        )
        # No fsync: a file that a power loss cut short fails its CRC, and the cost is one full build.
        self._write(header + _HEADER_CRC.pack(zlib.crc32(header)), 0)
        buffer = _map(self._fd, self._dim, self._rows, self._capacity)[0]
        os.replace(self._tmp, self.path)
        self._tmp = ""
        return buffer

    def close(self) -> None:
        if self._fd >= 0:
            # Some file systems report a lost write here. The CRC finds it at the next start.
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._fd = -1
        if self._tmp:
            with contextlib.suppress(OSError):
                os.unlink(self._tmp)
            self._tmp = ""


def discard_ann_file(path: str) -> bool:
    """Make sure that no process reads ``path`` again. Returns False when that fails.

    When the folder refuses the removal, the magic number is cleared in place. Processes that map
    the file do not read the header, so their rows stay as they are.
    """
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        pass
    try:
        fd = os.open(path, os.O_WRONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            return os.pwrite(fd, bytes(len(_MAGIC)), 0) == len(_MAGIC)
        finally:
            os.close(fd)
    except OSError:
        return False


def remove_stale_tmp(path: str) -> None:
    """Remove temporary files of writers that died. A live writer changes its file all the time.
    Raises ``OSError`` when the folder cannot be listed."""
    prefix = os.path.basename(path) + _TMP_MARK
    limit = time.time() - _STALE_TMP_SECONDS
    with os.scandir(os.path.dirname(path)) as entries:
        for entry in entries:
            if entry.name.startswith(prefix):
                with contextlib.suppress(OSError):
                    if entry.stat(follow_symlinks=False).st_mtime < limit:
                        os.unlink(entry.path)


def _map(fd: int, dim: int, rows: int, capacity: int) -> tuple[AnnBuffer, Any]:
    """Map an open row file copy-on-write as ``(buffer, rowids)``."""
    import numpy as np

    offsets, size = _regions(capacity, dim)
    mapped = mmap.mmap(fd, size, access=mmap.ACCESS_COPY)

    def region(name: str, dtype: Any, width: int, count: int) -> Any:
        return np.frombuffer(mapped, dtype=dtype, count=count * width, offset=offsets[name])

    buffer = AnnBuffer(
        region("bits", np.uint8, dim // 8, capacity).reshape(capacity, dim // 8),
        region("q8", np.int8, dim, capacity).reshape(capacity, dim),
        region("scale", np.float32, 1, capacity),
        used=rows,
        on_file=True,
    )
    return buffer, region("rowids", np.int64, 1, rows)


def _open(path: str) -> int | None:
    try:
        return os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None


class AnnFileError(ValueError):
    """Use a fixed reason for a rejected row file."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _read_header(fd: int) -> tuple[int, int, int, AnnLineage, dict[str, int]]:
    """``(dimension, rows, capacity, lineage, CRC per region)`` of an open file."""
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise AnnFileError("not_regular")
    head = os.pread(fd, _HEADER.size + _HEADER_CRC.size, 0)
    if len(head) < _HEADER.size + _HEADER_CRC.size:
        raise AnnFileError("short_header")
    magic, version, dim, rows, capacity, inode, sequence, schema, *crc = _HEADER.unpack_from(head)
    if magic != _MAGIC or version != _VERSION:
        raise AnnFileError("format")
    if _HEADER_CRC.unpack_from(head, _HEADER.size)[0] != zlib.crc32(head[: _HEADER.size]):
        raise AnnFileError("header_crc")
    return dim, rows, capacity, AnnLineage(inode, sequence, schema), dict(zip(_REGIONS, crc, strict=True))


def _region_crc(fd: int, offset: int, length: int) -> int:
    """CRC of a byte range. It reads through a small buffer, not through the mapping, so the pages
    do not count as resident memory of the process."""
    crc = 0
    while length:
        block = os.pread(fd, min(length, _READ_BYTES), offset)
        if not block:
            raise AnnFileError("size")
        crc = zlib.crc32(block, crc)
        offset, length = offset + len(block), length - len(block)
    return crc


def ann_file_lineage(path: str) -> AnnLineage | None:
    """The lineage in the header of ``path``, or None when there is no file.

    Raises ``AnnFileError`` with a fixed reason for a file that is not a row file of this version.
    """
    fd = _open(path)
    if fd is None:
        return None
    try:
        return _read_header(fd)[3]
    finally:
        os.close(fd)


def open_ann_file(
    path: str, dim: int, continues: Callable[[AnnLineage], bool]
) -> tuple[AnnBuffer, Any] | None:
    """The row file at ``path`` as ``(buffer, rowids)``, or None when there is no file.

    ``continues`` tells whether the current DB continues the state in the header. Raises
    ``AnnFileError`` with a fixed reason when the file must not be used, and ``OSError`` when it
    cannot be read. Every check and the mapping use one open file, so a concurrent replacement of
    the name does not mix two files.
    """
    fd = _open(path)
    if fd is None:
        return None
    try:
        file_dim, rows, capacity, lineage, crc = _read_header(fd)
        if file_dim != dim:
            raise AnnFileError("dimension")
        offsets, size = _regions(capacity, dim)
        if not 0 < rows <= capacity or os.fstat(fd).st_size != size:
            raise AnnFileError("size")
        if not continues(lineage):
            raise AnnFileError("lineage")
        for name, width in _widths(dim).items():
            if _region_crc(fd, offsets[name], rows * width) != crc[name]:
                raise AnnFileError("region_crc")
        return _map(fd, dim, rows, capacity)
    finally:
        os.close(fd)
