"""U02 final-hash, binary publication and ordinary failure/kill witnesses.

Before-fix distinctions: the old writer hashes before temp IO, uses text
translation, and has no shared ownership proof; the executor reopens to parse.
All mutation fixtures are disposable tmp_path files; no daemon or live repo IO.
"""
import builtins
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

import beacon_edits as edits
from beacon_source import read_source_snapshot, source_snapshot_from_bytes
import nexus_map_codebase as nmc


def make_plan(path, *, source_exists=True):
    raw = b"# @beacon[\n# id=target,\n# slice_labels=old,\n# kind=ast,\n# ]\nkeep()\n"
    if source_exists:
        path.write_bytes(raw)
        snapshot = read_source_snapshot(path)
        record = nmc._beacon_edit_records(snapshot, "python")[0]
        owner = record["opener_range"][0]
        start = raw.index(b"old")
        splice = edits.BeaconEdit(start, start + 3, b"new", owner)
        return edits.BeaconEditPlan(snapshot, "python", (splice,), (owner,), (
            {"owner": owner, "operation": "present", "fields": {"slice_labels": "new"}},
        ))
    raw = raw.removesuffix(b"keep()\n")
    snapshot = source_snapshot_from_bytes(b"", str(path))
    return edits.BeaconEditPlan(snapshot, "python", (edits.BeaconEdit(0, 0, raw, "insertion"),),
                                insertion_slots=(0,), source_exists=False)


def assert_safe_neighbour(tmp_path):
    path = tmp_path / "safe.py"
    plan = make_plan(path)
    assert edits.commit_beacon_edit_plan(plan)["success"]
    assert path.read_bytes() == plan.snapshot.raw_bytes.replace(b"old", b"new")


@pytest.mark.parametrize("point", ["after_snapshot", "after_plan", "before_verification", "after_temp_write", "after_fsync", "after_copymode", "before_final_hash"])
def test_external_save_before_final_hash_survives_and_next_file_commits(tmp_path, monkeypatch, point):
    path = tmp_path / "raced.py"
    plan = make_plan(path)
    external = plan.snapshot.raw_bytes + b"editor_save()\r\n"
    state = {}

    def save():
        path.write_bytes(external)
        state["mtime"] = path.stat().st_mtime_ns

    with monkeypatch.context() as patch:
        if point in {"after_snapshot", "after_plan"}:
            save()
        elif point == "before_verification":
            original = edits.verify_beacon_edit_plan
            def verify(*args, **kwargs):
                save()
                return original(*args, **kwargs)
            patch.setattr(edits, "verify_beacon_edit_plan", verify)
        elif point in {"after_temp_write", "after_fsync"}:
            original = edits.os.fsync
            def fsync(fd):
                if point == "after_temp_write":
                    save()
                original(fd)
                if point == "after_fsync":
                    save()
            patch.setattr(edits.os, "fsync", fsync)
        elif point == "after_copymode":
            original = edits.shutil.copymode
            def copymode(*args, **kwargs):
                original(*args, **kwargs)
                save()
            patch.setattr(edits.shutil, "copymode", copymode)
        else:
            original = builtins.open
            def final_open(name, mode="r", *args, **kwargs):
                if os.fspath(name) == str(path) and mode == "rb":
                    save()
                return original(name, mode, *args, **kwargs)
            patch.setattr(builtins, "open", final_open)
        result = edits.commit_beacon_edit_plan(plan)
    assert result["error_kind"] == "source_changed_since_plan", result
    assert result["evidence"]["expected"]["sha256"] == plan.source_sha256
    assert result["evidence"]["actual"]["sha256"] == hashlib.sha256(external).hexdigest()
    assert (path.read_bytes(), path.stat().st_mtime_ns) == (external, state["mtime"])
    assert not list(tmp_path.glob(".beacon_atomic_*"))
    assert_safe_neighbour(tmp_path)


@pytest.mark.parametrize("point", ["mkstemp", "fsync", "copymode", "final_read", "replace"])
def test_io_failure_leaves_original_and_next_file_commits(tmp_path, monkeypatch, point):
    path = tmp_path / "failed.py"
    plan = make_plan(path)
    before = path.read_bytes(), path.stat().st_mtime_ns
    def fail(*_args, **_kwargs):
        raise PermissionError("injected IO failure")
    with monkeypatch.context() as patch:
        if point == "mkstemp":
            patch.setattr(edits.tempfile, "mkstemp", fail)
        elif point == "copymode":
            patch.setattr(edits.shutil, point, fail)
        elif point == "final_read":
            original = builtins.open
            def final_open(name, mode="r", *args, **kwargs):
                if os.fspath(name) == str(path) and mode == "rb":
                    fail()
                return original(name, mode, *args, **kwargs)
            patch.setattr(builtins, "open", final_open)
        else:
            patch.setattr(edits.os, point, fail)
        result = edits.commit_beacon_edit_plan(plan)
    assert result["error_kind"] == "disk_write_failed", result
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert not list(tmp_path.glob(".beacon_atomic_*"))
    assert_safe_neighbour(tmp_path)


def test_cleanup_failure_is_evidence_not_retry_or_rollback(tmp_path, monkeypatch):
    path = tmp_path / "failed.py"
    plan = make_plan(path)
    before = path.read_bytes(), path.stat().st_mtime_ns
    def fail(*_args, **_kwargs):
        raise PermissionError("injected")
    with monkeypatch.context() as patch:
        patch.setattr(edits.os, "replace", fail)
        patch.setattr(edits.os, "unlink", fail)
        result = edits.commit_beacon_edit_plan(plan)
    assert result["error_kind"] == "disk_write_failed"
    assert result["cleanup_error"]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert len(list(tmp_path.glob(".beacon_atomic_*"))) == 1
    assert_safe_neighbour(tmp_path)


def test_final_hash_to_replace_is_explicit_t2_not_atomic_cas(tmp_path, monkeypatch):
    path = tmp_path / "t2.py"
    plan = make_plan(path)
    original = edits.os.replace
    def replace(source, destination):
        # Outside the guaranteed window: an uncooperative save occurs strictly
        # between the final check and the publication instruction.
        path.write_bytes(b"external after final hash\n")
        return original(source, destination)
    monkeypatch.setattr(edits.os, "replace", replace)
    result = edits.commit_beacon_edit_plan(plan)
    assert result["success"]
    assert path.read_bytes() == plan.snapshot.raw_bytes.replace(b"old", b"new")


@pytest.mark.parametrize("existing", [None, b""])
def test_create_compares_expected_absence_not_empty_hash(tmp_path, existing):
    path = tmp_path / "new.py"
    plan = make_plan(path, source_exists=False)
    if existing is not None:
        path.write_bytes(existing)
        before = path.stat().st_mtime_ns
    result = edits.commit_beacon_edit_plan(plan)
    if existing is None:
        assert result["success"], result
        assert result["before_sha256"] is None
    else:
        assert result["error_kind"] == "source_changed_since_plan"
        assert (path.read_bytes(), path.stat().st_mtime_ns) == (existing, before)
        assert_safe_neighbour(tmp_path)


def test_deleted_source_is_not_recreated(tmp_path):
    path = tmp_path / "deleted.py"
    plan = make_plan(path)
    path.unlink()
    result = edits.commit_beacon_edit_plan(plan)
    assert result["error_kind"] == "source_changed_since_plan"
    assert not path.exists()
    assert_safe_neighbour(tmp_path)


def test_binary_path_bypasses_windows_text_translation(tmp_path, monkeypatch):
    path = tmp_path / "lf.py"
    plan = make_plan(path)
    original = edits.os.fdopen
    seen = []
    def windows_fdopen(fd, mode="r", *args, **kwargs):
        seen.append(mode)
        if "b" not in mode:
            kwargs["newline"] = "\r\n"
        return original(fd, mode, *args, **kwargs)
    monkeypatch.setattr(edits.os, "fdopen", windows_fdopen)
    result = edits.commit_beacon_edit_plan(plan)
    assert result["success"], result
    assert seen == ["wb"]
    assert path.read_bytes() == plan.snapshot.raw_bytes.replace(b"old", b"new")


def test_executor_parses_precheck_snapshot_not_disk_parser(tmp_path, monkeypatch):
    path = tmp_path / "one-read.py"
    plan = make_plan(path)
    def stale_parser(*_args, **_kwargs):
        raise AssertionError("executor reopened its source to parse")
    monkeypatch.setattr(nmc, "_parse_disk_beacons_for_language", stale_parser)
    result = nmc._execute_beacon_write_plan(language="python", file_path=str(path), name="target", note="",
        write_intent=None, write_plan=SimpleNamespace(success=True, planned_operation="update", source_path=str(path),
            source_sha256=plan.source_sha256, intended_slice_labels=("new",), resolved_comment=None, beacon_id="target"))
    assert result.get("success"), result


@pytest.mark.parametrize("point", ["fsync", "replace"])
def test_process_death_leaves_old_or_whole_new_source(tmp_path, point):
    path = tmp_path / "kill.py"
    plan = make_plan(path)
    root = Path(__file__).resolve().parents[1]
    program = "\n".join([
        "import os, sys", "sys.path.insert(0, sys.argv[1])",
        "import beacon_edits as e", "from beacon_source import read_source_snapshot",
        "p=sys.argv[2]; s=read_source_snapshot(p)",
        "a=s.raw_bytes.index(b'old')",
        "plan=e.BeaconEditPlan(s, 'python', (e.BeaconEdit(a,a+3,b'new',2),), (2,))",
        "point=sys.argv[3]", "original=getattr(e.os,point)",
        "def crash(*args, **kwargs):", "    original(*args, **kwargs)", "    os._exit(77)",
        "setattr(e.os,point,crash)", "e.commit_beacon_edit_plan(plan)",
    ])
    completed = subprocess.run([sys.executable, "-c", program, str(root), str(path), point],
                               timeout=20, capture_output=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert completed.returncode == 77, completed.stderr.decode()
    expected = plan.snapshot.raw_bytes if point == "fsync" else plan.snapshot.raw_bytes.replace(b"old", b"new")
    assert path.read_bytes() == expected
