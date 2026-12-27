"""Text/slug helpers."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

_ASCII_PATTERN = re.compile(r"[^a-z0-9]+")
_HANGUL_PATTERN = re.compile(r"[^a-z0-9가-힣]+")


class TextFileError(ValueError):
    """The file contains invalid UTF-8 or a NUL byte."""


def read_text_file(path: Path) -> tuple[str, str]:
    """Return the text and the SHA-256 digest of the same bytes."""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        offset = exc.start
    else:
        if (offset := raw.find(b"\x00")) >= 0:
            raise TextFileError(f"NUL at byte {offset}")
        # Keep the newline conversion of Path.read_text. Count the BOM in byte offsets.
        text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        return text, hashlib.sha256(raw).hexdigest()
    # The decoder exception holds the entire file. Keep it out of the exception chain.
    raise TextFileError(f"Invalid UTF-8 at byte {offset}")


def slugify(value: str, *, allow_hangul: bool = False, fallback: str = "pack") -> str:
    """Lowercase ``value`` and collapse runs of disallowed chars into ``-``.

    Consolidates the near-identical slug helpers that diverged across the
    codebase. Callers preserve their previous behaviour by choosing the params:

    * ``mcp.tools._slugify``       -> ``slugify(value, fallback="pack")``
    * ``landscape.adapter._slug``  -> ``slugify(value, fallback="item")``
    * ``import_obsidian_vault``    -> ``slugify(value, allow_hangul=True, fallback="node")``

    With ``allow_hangul=False`` (default) Hangul is stripped, matching the
    historical MCP/landscape behaviour; with ``allow_hangul=True`` it is kept.
    """
    pattern = _HANGUL_PATTERN if allow_hangul else _ASCII_PATTERN
    slug = pattern.sub("-", value.lower()).strip("-")
    return slug or fallback
