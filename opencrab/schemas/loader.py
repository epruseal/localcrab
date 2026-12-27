"""
Type Schema Registry loader.

A schema comes from one of two directories:

- ``opencrab/schemas/types/`` ships with the package. It holds property rules
  for some types of the grammar.
- ``<LOCAL_DATA_DIR>/schemas/types/`` holds the types that a schema pack
  installs (#1088). Only a file there adds a node type to the grammar.

If a node type has no schema file, load_type_schema() returns None and the
property checks are skipped (schema-optional pattern).
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import yaml

from opencrab.common.graph_identity import is_valid_node_type_label
from opencrab.config import get_settings
from opencrab.grammar.manifest import NODE_TYPE_SPACE, SPACES

logger = logging.getLogger(__name__)

SCHEMAS_DIR = Path(__file__).parent / "types"
TYPE_NAME_LIMIT = 64  # the registry column of the PostgreSQL store


def installed_dir() -> Path:
    """Return the directory of the types that schema packs install."""
    return Path(get_settings().local_data_dir) / "schemas" / "types"


# Mirrors CPython's ntpath._reserved_chars / _reserved_names / _isreservedname
# (see the "Naming Files, Paths, and Namespaces" rules they cite). Vendored
# rather than called: ntpath.isreserved is 3.13+ and this project supports
# 3.11, and isreserved() takes a whole path (it runs splitroot and splits on
# separators) while what is needed here is the single-component predicate.
# tests/test_schema_pack_path_escape.py pins both sets by exact equality and
# compares against ntpath._isreservedname where that exists, so a drift from
# the original shows up as a failure rather than as silent divergence.
_RESERVED_CHARS = frozenset(
    {chr(i) for i in range(32)} | {'"', "*", ":", "<", ">", "?", "|", "/", "\\"}
)
_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{c}" for c in "123456789\xb9\xb2\xb3"}
    | {f"LPT{c}" for c in "123456789\xb9\xb2\xb3"}
)


def _is_reserved_filename(name: str) -> bool:
    """Return True if *name* is reserved as a filename by Windows.

    Note this says nothing about ``.`` and ``..`` -- CPython's original
    excludes them here, and ``safe_schema_name`` rejects them separately.
    """
    if name[-1:] in (".", " "):
        # Trailing dots and spaces are reserved on Windows. Note this is a
        # property of the FILENAME: callers here append a ".yaml" suffix, so
        # "Foo." becomes "Foo..yaml", which does NOT end in a dot. See
        # safe_schema_name for why it is still refused as a logical name.
        return name not in (".", "..")
    if _RESERVED_CHARS.intersection(name):
        return True
    # A DOS device name is reserved with any extension and with trailing
    # spaces before it ("nul", "NUL.yaml", "nul .txt" all address the device).
    return name.partition(".")[0].rstrip(" ").upper() in _RESERVED_NAMES


def safe_schema_name(name: Any) -> bool:
    """Return True if *name* is safe to use as a single path component (#109).

    ``pathlib``'s ``/`` neither resolves ``..`` nor rejects an absolute
    right-hand operand -- it just concatenates, and the filesystem does the
    normalising at ``write_text``/``unlink``/``exists`` time. So every place
    that joins a caller-supplied name onto a directory has to check the name
    first, or the resulting path can address a file outside that directory.

    This is a deny-list, not a character allow-list: a pack name may be
    unicode. Only what stops the name from denoting an ordinary file inside
    the directory is rejected. ``usable_type_name`` is stricter for types.

    ``.`` and ``..`` are named explicitly rather than left to the
    ``PurePath.name`` comparison below: ``PurePosixPath(".").name`` is ``""``
    (so ``.`` would be caught) but ``PurePosixPath("..").name`` is ``".."``
    (so ``..`` would NOT be). With today's callers -- all of which append a
    ``.yaml`` suffix -- ``..`` merely produces a harmless ``...yaml`` inside
    the directory, but relying on that is relying on the suffix, not on the
    check. A future suffix-less caller would escape.

    Both path flavours are consulted so that ``a\\b`` -- a perfectly legal
    single filename on POSIX -- is rejected too, and ``_is_reserved_filename``
    adds the rest of the Windows rules. This is deliberate rather than
    incidental: a data directory can be copied to another platform,
    where a backslash or a drive prefix separates components and ``CON.yaml``
    addresses a device rather than a file. So the name must be a path
    component that denotes a file on either platform, and ``a\\b``, ``a:b``
    and ``CON`` are rejected even on Linux. No shipped pack uses such a name;
    a pack that did would now get a clear refusal.

    The rules are applied to the LOGICAL name, not to ``name + ".yaml"``.
    That distinction only matters for the trailing dot/space rule, and it
    makes this check STRICTER than the filename strictly requires: ``Foo.``
    becomes ``Foo..yaml``, which is a perfectly good filename. Refusing it
    anyway is a conservative choice: the mirrored Windows rule treats every
    trailing dot/space name as reserved. (``.`` and ``..`` are excluded from
    that rule and are refused by the separate check above.)

    What this does NOT promise: that two accepted names are distinct files.
    A case-insensitive filesystem still collapses ``Foo`` and ``foo``, which
    is a separate concern and not checked here.

    Not promised either: that an accepted name always reaches the filesystem
    successfully. A very long name still raises ``OSError`` from the write --
    a crash, not an escape, and the same before this check existed.
    """
    if not isinstance(name, str) or not name:
        return False
    if name in (".", ".."):
        return False
    if _is_reserved_filename(name):
        return False
    return PurePosixPath(name).name == name and PureWindowsPath(name).name == name


def resolves_inside(path: Path, directory: Path) -> bool:
    """Return True if *path* is still a direct child of *directory* once resolved.

    The companion to ``safe_schema_name`` for callers that WRITE or DELETE.
    A safe name can still address a file outside the directory when the
    entry is a symlink: a *dangling* link pointing outward reads as
    ``exists() == False``, so an installer treats it as a new file and
    ``write_text`` follows the link and creates the file outside.

    Both sides are resolved, so a package installed behind a symlinked
    directory does not produce a false rejection. ``parent ==`` rather than
    ``is_relative_to``: every caller here addresses a direct child file, and
    a subdirectory layout is not supported (joining ``sub/nested`` raises
    ``FileNotFoundError`` rather than creating anything), so the stricter
    comparison states the actual invariant.

    Deliberately NOT applied on read paths. There, the only way UNTRUSTED
    INPUT gets in is name injection, which ``safe_schema_name`` already stops.
    A symlink planted in the directory is a different thing: planting it needs
    write access to that directory, which is outside this check's threat
    model, and refusing it would diverge from ``pack_registry.list_packs``,
    which globs the directory and follows links -- a symlinked pack would be
    listed and then report "not found" on install. Following such a link on a
    read is therefore a supported, deliberate behaviour, pinned by a test.

    What "refuses" means here, precisely: this returns False when ``resolve()``
    raises, and when the resolved parent differs from the resolved directory.
    It does NOT catch every resolution failure -- ``resolve()`` runs with
    ``strict=False``, and on Python 3.13 a symlink loop resolves to itself
    rather than raising, so a loop inside the directory compares equal and
    passes. That is not an escape; the write simply fails later with
    ``OSError``. The exception branch stays because Python versions differ in
    whether a loop raises at all.
    """
    try:
        return path.resolve().parent == directory.resolve()
    except (OSError, RuntimeError, ValueError):
        return False


def load_yaml_schema(directory: Path, name: str) -> dict[str, Any] | None:
    """Load ``directory/<name>.yaml``, or return None if it doesn't exist.

    A *name* that is not a safe path component (#109) is treated as "no such
    schema" rather than raising: the schema-optional contract already returns
    None for any unregistered name, and an unsafe name cannot name a schema
    inside *directory*, so None is the truthful answer. Raising here would
    instead change the failure shape of every node write that reaches
    ``grammar.validator.validate_node_properties``.
    """
    if not safe_schema_name(name):
        logger.warning(
            "Refusing to load schema for %r: not a safe path component "
            "(no separators, not '.'/'..', not absolute, not reserved as a "
            "filename by Windows).",
            name,
        )
        return None
    path = directory / f"{name}.yaml"
    try:
        stat = path.stat()
        return _parse(path, stat.st_ino, stat.st_mtime_ns, stat.st_size)
    except (FileNotFoundError, NotADirectoryError):
        return None


@lru_cache(maxsize=256)
def _parse(path: Path, _ino: int, _mtime_ns: int, _size: int) -> dict[str, Any] | None:
    """Parse one file. The file identity is the key, so an install in another process is seen (#1088)."""
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def usable_type_name(name: Any) -> bool:
    """Return True if a schema pack can declare *name*: the stores can hold it and the grammar does not have it.

    A name from an input row meets this rule before any file is looked up, so a
    malformed or a very long name is an unknown type and not a file error.
    """
    return (
        safe_schema_name(name)
        and is_valid_node_type_label(name)
        and len(name) <= TYPE_NAME_LIMIT
        and name not in NODE_TYPE_SPACE
    )


def installed_schema(node_type: Any) -> dict[str, Any] | None:
    """Return the schema that adds *node_type* to the grammar, or None.

    A type of the grammar never comes from an installed file. A file that does
    not declare its own name, a known space and a property mapping adds nothing.
    """
    if not usable_type_name(node_type):
        return None
    try:
        schema = load_yaml_schema(installed_dir(), node_type)
    except (yaml.YAMLError, ValueError, OSError):  # a YAML date that does not exist is a ValueError
        schema = {}
    if schema is None:
        return None
    if (
        isinstance(schema, dict)
        and schema.get("type") == node_type
        and schema.get("space") in tuple(SPACES)
        and isinstance(schema.get("properties"), dict)
        and all(isinstance(key, str) and isinstance(spec, dict) for key, spec in schema["properties"].items())
    ):
        return schema
    logger.warning("Installed schema for %r is not usable; the type is not accepted.", node_type)
    return None


def required_properties(schema: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return the fields that a write must supply."""
    return {key: spec for key, spec in schema.get("properties", {}).items()
            if spec.get("required") and "default" not in spec}


def installed_schemas() -> dict[str, dict[str, Any]]:
    """Return the usable schemas from installed packs."""
    return {path.stem: schema for path in sorted(installed_dir().glob("*.yaml"))
            if (schema := installed_schema(path.stem)) is not None}


def installed_types(space: str | None = None) -> dict[str, dict[str, Any]]:
    """Return the installed types by name, with the space, the pack and the required properties."""
    return {
        name: {
            "space": schema["space"],
            "pack": schema.get("pack"),
            "required": list(required_properties(schema)),
        }
        for name, schema in installed_schemas().items()
        if space in (None, schema["space"])
    }


def load_type_schema(node_type: str) -> dict[str, Any] | None:
    """Return the property rules of *node_type*, or None if no file declares them."""
    return installed_schema(node_type) or load_yaml_schema(SCHEMAS_DIR, node_type)


def list_registered_types() -> list[str]:
    """Return the node types whose schema ships with the package."""
    # #109: do not name a stem that the load refuses.
    return sorted(p.stem for p in SCHEMAS_DIR.glob("*.yaml") if safe_schema_name(p.stem))
