"""U01 §6.1's byte/physical-line primitive and §9's installation guard.

These are primitive witnesses, not a claim that outline/parser consumers have
already migrated. Before the primitive exists they fail with the missing
beacon_source API; packaging also fails independently on the absent module.
"""
from __future__ import annotations

import ast
import builtins
import dataclasses
import hashlib
import importlib
import os
from pathlib import Path
import tomllib

import pytest


ROOT = Path(__file__).resolve().parents[1]
BOM = b"\xef\xbb\xbf"


@pytest.fixture
def source():
    return importlib.import_module("beacon_source")


@pytest.mark.parametrize("text,lines,endings,offsets", [
    ("", (), (), (0,)),
    ("abc", ("abc",), ("",), (0, 3)),
    ("abc\n", ("abc",), ("\n",), (0, 4)),
    ("abc\r", ("abc",), ("\r",), (0, 4)),
    ("abc\r\n", ("abc",), ("\r\n",), (0, 5)),
    ("\n", ("",), ("\n",), (0, 1)),
    ("\r", ("",), ("\r",), (0, 1)),
    ("\r\n", ("",), ("\r\n",), (0, 2)),
    ("\n\n", ("", ""), ("\n", "\n"), (0, 1, 2)),
    ("a\r\nb\rc\nd", ("a", "b", "c", "d"), ("\r\n", "\r", "\n", ""), (0, 3, 5, 7, 8)),
    ("x\f\v\x85\x1c\x1d\x1e\u2028\u2029y", ("x\f\v\x85\x1c\x1d\x1e\u2028\u2029y",), ("",), (0, 15)),
])
def test_physical_lines_only_split_crlf_cr_and_lf(source, text, lines, endings, offsets):
    snapshot = source.source_snapshot_from_bytes(text.encode("utf-8"))
    assert snapshot.physical_lines == lines
    assert snapshot.line_endings == endings
    assert snapshot.byte_offsets == offsets
    assert snapshot.parse_text == text
    assert snapshot.normalized_text == text.replace("\r\n", "\n").replace("\r", "\n")
    assert "".join(line + end for line, end in zip(lines, endings)) == text


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("final_newline", [False, True])
def test_bom_twins_share_parse_lines_but_retain_distinct_bytes(source, ending, final_newline):
    text = ending.join(["# metadata", "def f():", "    return 'é🙂'"])
    if final_newline:
        text += ending
    raw = text.encode("utf-8")
    plain = source.source_snapshot_from_bytes(raw)
    marked = source.source_snapshot_from_bytes(BOM + raw)
    assert plain.had_bom is False and marked.had_bom is True
    assert marked.raw_bytes == BOM + plain.raw_bytes
    assert marked.parse_text == plain.parse_text == text
    assert marked.normalized_text == plain.normalized_text
    assert marked.physical_lines == plain.physical_lines
    assert marked.line_endings == plain.line_endings
    assert marked.byte_offsets == tuple(offset + 3 for offset in plain.byte_offsets)
    assert plain.sha256 == hashlib.sha256(raw).hexdigest()
    assert marked.sha256 == hashlib.sha256(BOM + raw).hexdigest()
    assert marked.sha256 != plain.sha256


def test_only_the_first_bom_is_parse_metadata(source):
    raw = BOM + BOM + b"alpha\n" + BOM + b"omega"
    snapshot = source.source_snapshot_from_bytes(raw)
    assert snapshot.raw_bytes == raw
    assert snapshot.parse_text == "\ufeffalpha\n\ufeffomega"
    assert snapshot.physical_lines == ("\ufeffalpha", "\ufeffomega")
    assert snapshot.byte_offsets[0] == 3
    empty = source.source_snapshot_from_bytes(BOM)
    assert empty.had_bom is True
    assert empty.parse_text == "" and empty.physical_lines == ()
    assert empty.byte_offsets == (3,)


def test_offsets_address_original_utf8_not_normalized_characters(source):
    raw = BOM + "é🙂\r\nΩ\rx\nlast".encode("utf-8")
    snapshot = source.source_snapshot_from_bytes(raw)
    assert snapshot.byte_offsets == (3, 11, 14, 16, 20)
    assert snapshot.byte_offset(1, 0) == 3
    assert snapshot.byte_offset(1, 1) == 5
    assert snapshot.byte_offset(1, 2) == 9
    assert snapshot.byte_offset(2, 1) == 13
    assert snapshot.byte_offset(4, 4) == len(raw)
    for i, (line, ending) in enumerate(zip(snapshot.physical_lines, snapshot.line_endings)):
        start, stop = snapshot.byte_offsets[i:i + 2]
        assert raw[start:stop] == (line + ending).encode("utf-8")


def test_snapshot_is_immutable_and_retains_supplied_path_without_io(source, monkeypatch):
    def no_io(*args, **kwargs):
        raise AssertionError("the in-memory constructor performed IO")

    monkeypatch.setattr(builtins, "open", no_io)
    snapshot = source.source_snapshot_from_bytes(b"x\r\ny", canonical_path="/quoted/source.py")
    assert snapshot.canonical_path == "/quoted/source.py"
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.parse_text = "changed"
    with pytest.raises(TypeError):
        snapshot.physical_lines[0] = "changed"


def test_read_uses_one_binary_observation_and_changes_no_bytes_or_mtime(source, tmp_path, monkeypatch):
    path = tmp_path / "observed.py"
    raw = BOM + "é\r\nx\ry\n".encode("utf-8")
    path.write_bytes(raw)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    real_open = builtins.open
    calls = []

    def observed_open(filename, mode="r", *args, **kwargs):
        calls.append((os.fspath(filename), mode))
        assert mode == "rb", "a snapshot must not use text newline conversion"
        return real_open(filename, mode, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(builtins, "open", observed_open)
        snapshot = source.read_source_snapshot(path)
    assert calls == [(str(path.resolve()), "rb")]
    assert snapshot.canonical_path == str(path.resolve())
    assert snapshot.raw_bytes == raw and snapshot.sha256 == hashlib.sha256(raw).hexdigest()
    assert snapshot.line_endings == ("\r\n", "\r", "\n")
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_decode_and_io_errors_remain_typed_not_empty_snapshots(source, tmp_path):
    bad = tmp_path / "bad.sql"
    bad.write_bytes(b"select '\xff';")
    before = (bad.read_bytes(), bad.stat().st_mtime_ns)
    with pytest.raises(UnicodeDecodeError):
        source.read_source_snapshot(bad)
    assert (bad.read_bytes(), bad.stat().st_mtime_ns) == before
    with pytest.raises(FileNotFoundError):
        source.read_source_snapshot(tmp_path / "missing.py")
    with pytest.raises(UnicodeDecodeError):
        source.source_snapshot_from_bytes(b"\xff")
    # A legitimate empty file remains a useful, distinguishable observation.
    empty = tmp_path / "empty.py"
    empty.write_bytes(b"")
    assert source.read_source_snapshot(empty).raw_bytes == b""


def _root_imports(source_paths, root_modules):
    imported = set()
    for path in source_paths:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            else:
                continue
            imported.update(name.split(".", 1)[0] for name in names
                            if name.split(".", 1)[0] in root_modules)
    return imported


def test_every_imported_root_module_is_in_all_three_distribution_tables():
    """BR-04: include package consumers, not just the wheel's root modules.

    This is static: pytest's root-first import path cannot mask an omitted
    installed root module. No wheel build, pip invocation or git is needed.
    """
    build = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"]["build"]
    wheel = build["targets"]["wheel"]["force-include"]
    root_modules = {path.stem: path for path in ROOT.glob("*.py")}
    wheel_roots = [ROOT / rel for rel in wheel if rel.endswith(".py") and "/" not in rel]
    package_sources = [p for package in build["targets"]["wheel"]["packages"]
                       for p in (ROOT / package).rglob("*.py")]
    imported = _root_imports(wheel_roots + package_sources, root_modules)
    required = {"beacon_source", *(path.stem for path in wheel_roots), *imported}
    for name in sorted(required):
        rel = name + ".py"
        assert (ROOT / rel).is_file(), rel
        assert rel in build["include"], (rel, "tool.hatch.build.include")
        assert wheel.get(rel) == rel, (rel, "wheel.force-include")
        assert rel in build["targets"]["sdist"]["include"], (rel, "sdist.include")
