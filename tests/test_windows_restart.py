"""Exercise the real operator restart command without touching a live daemon.

The ordinary runner executes this on ext4; the harness itself is native Windows
PowerShell 7 reached through the WSL UNC path. A missing PowerShell is an
explicit skip, not a simulated pass. The harness mocks the process handle and
the P1 update/selection/start/read steps, resolves short hashes against a
scratch local Git repository, and its only real listener is a fake daemon on a
scratch loopback port; it never contacts the live daemon, broker or configs.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest


# @beacon[
#   id=deployment@test-windows-restart,
#   role=test_windows_restart_contract: isolated operator drain-and-restart regression entrypoint,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Runs the actual PowerShell restart command in its default-main, -Revision and -SameVersion forms, with real local-Git hash disambiguation, real HTTP and P1 entrypoint paths, against scratch ports and a fake daemon; never touches the live daemon or configs.,
# ]
def test_windows_restart_contract():
    powershell = shutil.which("pwsh.exe") or shutil.which("pwsh")
    if not powershell:
        pytest.skip("Windows PowerShell 7 is unavailable")
    harness = Path(__file__).with_name("windows_restart_contract.ps1")
    if os.name != "nt":
        if not powershell.endswith(".exe"):
            pytest.skip("This restart contract is Windows-specific")
        harness_path = subprocess.check_output(
            ["wslpath", "-w", str(harness)], text=True, timeout=10
        ).strip()
    else:
        harness_path = str(harness)
    environment = os.environ.copy()
    scratch = environment.get("NEXUS_RESTART_TEST_SCRATCH", "")
    if os.name != "nt" and scratch.startswith("/"):
        environment["NEXUS_RESTART_TEST_SCRATCH"] = subprocess.check_output(
            ["wslpath", "-w", scratch], text=True, timeout=10,
        ).strip()
    if environment.get("NEXUS_RESTART_TEST_SCRATCH"):
        environment["TEMP"] = environment["NEXUS_RESTART_TEST_SCRATCH"]
        environment["TMP"] = environment["NEXUS_RESTART_TEST_SCRATCH"]
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", harness_path],
        capture_output=True, text=True, timeout=240, env=environment,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    assert "restart contract: PASS" in result.stdout
