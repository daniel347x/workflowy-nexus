"""Targeted native observation infrastructure; not capture acceptance."""
import json
import os
import pytest
from pathlib import Path
from uuid import uuid4

from windows_fixture import run_controller, scratch_root, windows_path


def test_native_output_inventory_reports_owned_images_streams_and_handles():
    source = os.environ["NEXUS_RESTART_SOURCE_ROOT"]
    native = os.environ["NEXUS_RESTART_NATIVE_PYTHON"]
    scratch = scratch_root("NEXUS_RESTART_TEST_SCRATCH") / ("census-smoke-" + uuid4().hex)
    run_controller(Path(__file__).with_name("windows_output_census_probe.ps1"), scratch,
                   ["-SourceRoot", source, "-NativePython", native, "-Scratch", windows_path(scratch)], budget=90)
    assert (scratch / "exit-code.txt").read_text().strip() == "0", str(scratch)
    snapshots = list(scratch.glob("output-census-*-smoke.json"))
    assert len(snapshots) == 1
    row = json.loads(snapshots[0].read_text())
    assert "3.13.7" in row["python"]
    assert row["stage"] == "smoke" and row["observer_only_no_capture"]
    assert len(row["modules"]) > 10 and all(len(item["sha256"]) == 64 for item in row["modules"])
    assert any(item["path"].lower().endswith("python313.dll") for item in row["modules"])
    assert row["streams"]["stdout"]["object_id"] == row["streams"]["__stdout__"]["object_id"]
    fds = {item["fd"]: item for item in row["ucrt_descriptors"]}
    assert fds[1]["value"] == row["std_handles"]["stdout"]["value"]
    assert fds[2]["value"] == row["std_handles"]["stderr"]["value"]
    assert len(row["process_handles"]) == row["native_handle_snapshot_count"] > 3
    owners = [json.loads(path.read_text(encoding="utf-8-sig")) for path in (scratch / "process-records").glob("*.json")]
    assert any(item["pid"] == row["pid"] and item["before_server_import"] for item in owners if "before_server_import" in item)


def test_native_console_readback_uses_returned_count_not_null_termination():
    source = os.environ["NEXUS_RESTART_SOURCE_ROOT"]
    native = os.environ["NEXUS_RESTART_NATIVE_PYTHON"]
    scratch = scratch_root("NEXUS_RESTART_TEST_SCRATCH") / ("readback-count-" + uuid4().hex)
    run_controller(Path(__file__).with_name("windows_output_readback_probe.ps1"), scratch,
                   ["-SourceRoot", source, "-NativePython", native, "-Scratch", windows_path(scratch)], budget=90)
    assert (scratch / "exit-code.txt").read_text().strip() == "0", str(scratch)
    row = json.loads((scratch / "result.json").read_text(encoding="utf-8-sig"))
    assert row["counted_characters"] == row["native_requested_cells"] == row["width"] * row["height"]
    assert row["canary"] == "READXY", "Win32 does not append NUL; the two canary characters must remain untouched"
    assert row["retained_before_first_byte_through_child_launcher_exit"]
    assert not row["visible"] and row["cursor_y"] < row["height"] - 1 and row["exit_code"] == 0
    content = (scratch / "console-after.txt").read_text()
    assert content.count("READBACK_SENTINEL") == 1
    assert "".join(content.split()) == "READBACK_SENTINEL"


# The old two accepting-console/mirror-owner cells are retired, not weakened
# into hidden-HWND passes. Actual launch/adoption/late file evidence now belongs
# to test_windows_restart_real::test_windows_production_start_restart_real_daemon;
# emitted producer/WSL evidence belongs to the separately selected realistic lane.
