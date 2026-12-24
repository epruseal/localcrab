"""Schema pack tools: list/install/uninstall domain schema packs.

These delegate to ``opencrab.schemas.pack_registry``. Only an uninstall that
finds a schema of the pack opens the stores, to count the nodes that use it.
"""

from __future__ import annotations

from typing import Any

from ._registry import AccessTier, tool


@tool(
    "schema_pack_list",
    {
        "description": "List all available schema packs (saas, biomedical, legal) with install status.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    order=10,
    access=AccessTier.READ,
)
def schema_pack_list() -> dict[str, Any]:
    """List all available schema packs with install status."""
    from opencrab.schemas.pack_registry import list_packs

    packs = list_packs()
    return {"total": len(packs), "packs": packs}


@tool(
    "schema_pack_install",
    {
        "description": "Install a domain schema pack. Its node types are then valid in the spaces that the pack declares. A reinstall updates only the files that nobody edited, and reports the others with a diff.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Pack name: saas, biomedical, or legal."},
            },
            "required": ["name"],
        },
    },
    order=11,
    # #150: ADMIN, not WRITE -- this mutates the HOST FILESYSTEM (type YAML in
    # the data directory) for every user of the server, not a graph row.
    # Withheld from remote (non-local) principals -- see
    # opencrab.mcp.tools._registry.allowed_access_tiers.
    access=AccessTier.ADMIN,
    writes=True,
)
def schema_pack_install(name: str) -> dict[str, Any]:
    """Install a schema pack; see ``pack_registry.install_pack`` for the result."""
    from opencrab.schemas.pack_registry import install_pack

    return install_pack(name)


@tool(
    "schema_pack_uninstall",
    {
        "description": "Remove the node types of a schema pack. Stops when stored nodes use them, and keeps edited files, unless force=true. Nodes that stay can be read but not written, and a fork of their pack leaves them out or is refused.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Pack name to uninstall."},
                "force": {"type": "boolean", "description": "Remove edited files, and types that stored nodes use (default false). Files of another pack stay.", "default": False},
            },
            "required": ["name"],
        },
    },
    order=12,
    # #150: ADMIN -- same host-filesystem rationale as schema_pack_install.
    access=AccessTier.ADMIN,
    writes=True,
)
def schema_pack_uninstall(name: str, force: bool = False) -> dict[str, Any]:
    """Remove the type schemas of a pack; see ``pack_registry.uninstall_pack`` for the result."""
    from opencrab.mcp.tools import _get_context
    from opencrab.schemas.pack_registry import uninstall_pack

    return uninstall_pack(name, force, lambda node_type: _get_context()["graph"].count_nodes(node_type))
