"""Small negative cells for the real-data loader, not real-size acceptance."""

import json

import pytest

from archive_u0 import fixtures as f


def _pin(tmp_path, records=None):
    raw = json.dumps({"nodes": records if records is not None else [{"id": "a", "note": "🌱"}]}).encode()
    (tmp_path / "input.json").write_bytes(raw)
    return {"path": "input.json", "bytes": len(raw), "sha256": f.digest(raw), "nodes": 1}


def test_loader_binds_exact_bytes_and_detects_later_changes(tmp_path):
    pin = _pin(tmp_path)
    loaded = f.load_pinned(tmp_path, pin)
    assert loaded.records == [{"id": "a", "note": "🌱"}]
    loaded.recheck()
    (tmp_path / "input.json").write_text("changed")
    with pytest.raises(f.FixtureError, match="changed during"):
        loaded.recheck()


@pytest.mark.parametrize("fault", ["missing", "size", "hash", "count", "duplicates"])
def test_selected_bad_fixture_fails_loudly(tmp_path, fault):
    pin = _pin(tmp_path)
    if fault == "missing":
        (tmp_path / "input.json").unlink()
    elif fault == "size":
        pin["bytes"] += 1
    elif fault == "hash":
        pin["sha256"] = "0" * 64
    elif fault == "count":
        pin["nodes"] += 1
    else:
        pin = _pin(tmp_path, [{"id": "a"}, {"id": "a"}])
    with pytest.raises(f.FixtureError):
        f.load_pinned(tmp_path, pin)


def test_no_environment_is_not_a_green_lane(monkeypatch):
    monkeypatch.delenv(f.ENV_ROOT, raising=False)
    with pytest.raises(f.FixtureError, match="lane not selected"):
        f.fixture_root()


def test_manifest_requires_all_dispositions_and_unavailable_is_error(tmp_path):
    path = tmp_path / "fixture-manifest.json"
    path.write_text(json.dumps({"schema": "archive-u0-fixtures/1", "fixtures": {}}))
    with pytest.raises(f.FixtureError, match="F1–F10"):
        f.load_manifest(tmp_path)
    entries = {f"F{i}": {"availability": "unavailable", "reason": "native rig pending"} for i in range(1, 11)}
    path.write_text(json.dumps({"schema": "archive-u0-fixtures/1", "fixtures": entries}))
    with pytest.raises(f.FixtureError, match="native rig pending"):
        f.load_fixture(tmp_path, "F10")


def test_manifest_cannot_repin_real_input(tmp_path, monkeypatch):
    pin = _pin(tmp_path)
    pins = tmp_path / "pins.json"
    pins.write_text(json.dumps({"files": {"input.json": {"sha256": "0" * 64}}}))
    monkeypatch.setattr(f, "PIN_PATH", pins)
    entries = {f"F{i}": {"availability": "unavailable"} for i in range(1, 11)}
    entries["F1"] = {"availability": "present", "files": [pin]}
    (tmp_path / "fixture-manifest.json").write_text(json.dumps({"schema": "archive-u0-fixtures/1", "fixtures": entries}))
    with pytest.raises(f.FixtureError, match="committed sha256 pin"):
        f.load_fixture(tmp_path, "F1")


def test_paths_stay_in_isolated_copy_root(tmp_path):
    with pytest.raises(f.FixtureError, match="escapes isolated"):
        f.fixture_path(tmp_path, "../elsewhere")
    target = tmp_path / "real"
    target.write_text("copy")
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(f.FixtureError, match="not a symlink"):
        f.fixture_path(tmp_path, "link")


def test_cycle_projection_terminates_without_repairing_records():
    records = [{"id": "a", "parent_id": "b"}, {"id": "b", "parent_id": "a"},
               {"id": "c", "parent_id": "b"}]
    assert f.descendants(["a"], f.children_index(records)) == {"a", "b", "c"}
    assert records[0]["parent_id"] == "b"


def test_mutation_tripwire_kills_bypassed_byte_verification(tmp_path, monkeypatch):
    """Execute the negative hash cell with an intentionally defective loader."""
    monkeypatch.setattr(f, "verified_bytes", lambda root, pin: (root / pin["path"]).read_bytes())
    with pytest.raises(pytest.fail.Exception, match="DID NOT RAISE"):
        test_selected_bad_fixture_fails_loudly(tmp_path, "hash")


def test_mutation_tripwire_kills_lost_descendants(monkeypatch):
    """The cycle/projection cell must fail if a walk silently omits children."""
    monkeypatch.setattr(f, "descendants", lambda roots, children: set(roots))
    with pytest.raises(AssertionError):
        test_cycle_projection_terminates_without_repairing_records()


def test_describe_loaded_does_not_parse_or_change_frozen_input(tmp_path, monkeypatch):
    pin = _pin(tmp_path)
    fixture = f.load_pinned(tmp_path, pin)

    def forbidden_parse(*args, **kwargs):
        raise AssertionError("a loaded fixture must not be parsed again")

    monkeypatch.setattr(f.json, "loads", forbidden_parse)
    description = f.describe_loaded(fixture, provenance="real copy", reason="cell")
    assert {key: description[key] for key in pin} == pin
    assert fixture.records == [{"id": "a", "note": "🌱"}]
