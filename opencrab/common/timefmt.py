"""Timestamp formatting helpers."""

from __future__ import annotations

from datetime import UTC, datetime


def now_iso() -> str:
    """Current UTC time as an ISO 8601 string with offset (``...+00:00``).

    Consolidates the identical ``_now_iso`` definitions previously duplicated in
    execution/, ontology/, and billing/ modules.
    """
    return datetime.now(UTC).isoformat()


def utc_seconds(value: str | None) -> str | None:
    """Return a stored timestamp as ``YYYY-MM-DDTHH:MM:SSZ``, or None if it is unknown.

    A value without an offset is UTC, because SQLite ``datetime('now')`` writes it.
    """
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
