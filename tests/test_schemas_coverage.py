"""Contract tests for opencrab.schemas.loader: the optional load, the listing, and the freshness of a read."""

from __future__ import annotations

import os

import pytest

from opencrab.schemas import loader


def _write(folder, node_type, optional):
    path = folder / f"{node_type}.yaml"
    path.write_text(f"type: {node_type}\noptional: [{optional}]\n", encoding="utf-8")
    return path


def test_a_changed_file_is_read_again(tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "SCHEMAS_DIR", tmp_path)
    _write(tmp_path, "Widget", "a")
    assert loader.load_type_schema("Widget")["optional"] == ["a"]
    assert loader.load_type_schema("Widget") is loader.load_type_schema("Widget")
    _write(tmp_path, "Widget", "a, b")
    assert loader.load_type_schema("Widget")["optional"] == ["a", "b"]


def test_a_replaced_file_with_the_same_size_and_time_is_read_again(tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "SCHEMAS_DIR", tmp_path)
    path = _write(tmp_path, "Widget", "a")
    assert loader.load_type_schema("Widget")["optional"] == ["a"]
    (tmp_path / "new").mkdir()
    other, stat = _write(tmp_path / "new", "Widget", "b"), path.stat()
    os.utime(other, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    os.replace(other, path)
    assert loader.load_type_schema("Widget")["optional"] == ["b"]


def test_a_removed_file_and_a_new_file_are_seen(tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "SCHEMAS_DIR", tmp_path)
    assert loader.load_type_schema("Widget") is None
    path = _write(tmp_path, "Widget", "a")
    assert loader.load_type_schema("Widget") is not None
    path.unlink()
    assert loader.load_type_schema("Widget") is None


@pytest.mark.parametrize("folder", ["one", "two"])
def test_the_same_type_name_in_another_directory_is_another_schema(tmp_path, monkeypatch, folder):
    """The order of two tests with one type name does not matter (#345)."""
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        _write(tmp_path / name, "Widget", name)
    monkeypatch.setattr(loader, "SCHEMAS_DIR", tmp_path / ("two" if folder == "one" else "one"))
    loader.load_type_schema("Widget")
    monkeypatch.setattr(loader, "SCHEMAS_DIR", tmp_path / folder)
    assert loader.load_type_schema("Widget")["optional"] == [folder]


def test_the_listing_returns_sorted_stems(tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "SCHEMAS_DIR", tmp_path)
    assert loader.list_registered_types() == []
    for name in ("Zebra", "Apple"):
        _write(tmp_path, name, "a")
    (tmp_path / "notes.txt").write_text("ignored", encoding="utf-8")
    assert loader.list_registered_types() == ["Apple", "Zebra"]


def test_a_missing_directory_has_no_types(tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "SCHEMAS_DIR", tmp_path / "absent")
    assert loader.list_registered_types() == []
    assert loader.load_type_schema("Widget") is None
