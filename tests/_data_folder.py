"""Prepare a data folder with separate SQLite files for a test that opens it in an unusual order."""

from __future__ import annotations

from pathlib import Path

from opencrab.auth import bootstrap_local_user
from opencrab.stores.sql_store import SQLStore


def add_first_user(data_dir: Path) -> None:
    """Make the local user. A server does not start in a folder without a user (#1006)."""
    sql = SQLStore(f"sqlite:///{data_dir}/opencrab.db")
    try:
        bootstrap_local_user(sql, issue_token=False)
    finally:
        sql.close()


def add_empty_content_files(data_dir: Path) -> None:
    """Make empty registry, graph and document files.

    A test that registers a pack before it opens these stores needs them. Without them the folder looks like one
    that lost its content, and the stores do not open (#973).
    """
    for name in ("opencrab.db", "graph.db", "doc_store.db"):
        (Path(data_dir) / name).touch()
