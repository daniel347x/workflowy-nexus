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


@pytest.mark.parametrize("console_output", [False, True], ids=["file-std-handles", "private-console-std-handles"])
def test_native_capture_owner_smoke_and_late_exit_with_blocked_mirror(console_output):
    source = os.environ["NEXUS_RESTART_SOURCE_ROOT"]
    native = os.environ["NEXUS_RESTART_NATIVE_PYTHON"]
    scratch = scratch_root("NEXUS_RESTART_TEST_SCRATCH") / ("owner-smoke-" + uuid4().hex)
    arguments = ["-SourceRoot", source, "-NativePython", native, "-Scratch", windows_path(scratch)]
    if console_output:
        arguments.append("-ConsoleOutput")
    run_controller(Path(__file__).with_name("windows_output_owner_probe.ps1"), scratch, arguments, budget=120)
    assert (scratch / "exit-code.txt").read_text().strip() == "0", str(scratch)
    row = json.loads((scratch / "owner-state.json").read_text())
    assert "3.13.7" in row["python"] and row["capture_errors"] == [] and row["dont_write_bytecode"]
    assert row["mirror_alive"] and row["file_finalized"] and row["worker_stderr_routed"]
    expected_stream = "_WindowsConsoleIO" if console_output else "FileIO"
    assert row["initial_streams"] == {"stdout": expected_stream, "stderr": expected_stream}
    assert all(item["slot"] == item["crt"] and item["type"] == 3 for item in row["before"].values())
    assert all(item["slot"] == item["crt"] and item["type"] == 1 for item in row["after"].values())
    paths = list((scratch / "canonical").glob("workflowy-mcp-server-*.log"))
    assert len(paths) == 1 and paths[0].name == f"workflowy-mcp-server-{row['pid']}.log"
    data = paths[0].read_bytes()
    text = data.decode("utf-8", "backslashreplace")
    assert row["module"].lower().startswith(source.lower() + "\\src\\")
    assert not row["production_entrypoint"]
    assert (scratch / "late-entered").read_bytes() == b"entered\n"
    for marker in ("native-python-out", "native-python-err", "native-dunder-out", "native-dunder-err",
                   "native-fd-out", "native-fd-err", "native-slot-out", "native-slot-err",
                   "native-stdlib-record", "native-warning-record", "native-unicode-雪", "native-late-python"):
        assert text.count(marker) == 1, marker
    assert data.count(b"NATIVE_BINARY:\xff\x00\xfe\n") == 1
    assert data.count(b"native-late-row\n") == 10000
