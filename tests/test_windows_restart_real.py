"""Shared hidden native orchestration; no production Start reaches the desktop."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from windows_fixture import run_controller, windows_path, scratch_root


# @beacon[
#   id=restart-safe@windows-detached-proof,
#   role=test_windows_detached_restart_update_real_daemon: hidden owned native restart proof,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Runs the real restart coordinator with a shared hidden start seam and pre-import interpreter ownership; verifies accepted work and both interpreter and launcher exit before same-version and synthetic-revision successors; sweeps exact owned handles on every path.,
# ]
def test_windows_detached_restart_update_real_daemon():
    native = os.environ.get("NEXUS_RESTART_NATIVE_PYTHON")
    source = os.environ.get("NEXUS_RESTART_SOURCE_ROOT")
    base = os.environ.get("NEXUS_RESTART_TEST_SCRATCH")
    if not (native and source and base):
        pytest.skip("native Windows fixture paths not supplied")
    if not shutil.which("pwsh.exe"):
        pytest.skip("PowerShell 7 Windows executable unavailable")
    scratch = scratch_root("NEXUS_RESTART_TEST_SCRATCH") / ("native-detached-" + uuid4().hex)

    def release_after_drain(path):
        # The admitted child observes its controller, not uvicorn stdout. This
        # remains valid when U02 routes access records to the canonical file.
        if (path / "drain-observed").exists():
            (path / "release-job").write_text("release")

    run_controller(Path(__file__).with_name("windows_restart_real.ps1"), scratch,
                   ["-SourceRoot", source, "-NativePython", native, "-Scratch", windows_path(scratch)],
                   budget=180, on_tick=release_after_drain)
    stdout = (scratch / "controller.stdout.log").read_text(encoding="utf-8-sig", errors="replace")
    stderr = (scratch / "controller.stderr.log").read_text(encoding="utf-8-sig", errors="replace")
    assert (scratch / "exit-code.txt").read_text().strip() == "0", stdout + stderr + f"\nEvidence: {scratch}"
    result = json.loads((scratch / "result.json").read_text(encoding="utf-8-sig"))
    assert result["old_exited"] and result["restart_exit"] == 0
    assert result["same_version_exited"] and result["revision_exit"] == 0
    assert result["old_launchers_exited"] and result["accepted_work_completed"]
    assert result["same_version"]["daemon"]["commit"] == "a" * 40
    assert result["successor"]["daemon"]["commit"] == "b" * 40
    assert result["old"]["instance_id"] != result["successor"]["instance_id"]
    windows = [json.loads(line) for line in (scratch / "window-witnesses.jsonl").read_text().splitlines()]
    assert windows and all(not row["visible_owned_pids"] for row in windows)
    print(f"D2 native hidden restart evidence: {scratch}")
