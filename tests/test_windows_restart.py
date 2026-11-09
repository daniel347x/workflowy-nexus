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
from uuid import uuid4

import pytest

from windows_fixture import run_contract, scratch_root


# @beacon[
#   id=deployment@test-windows-restart,
#   role=test_windows_restart_contract: isolated operator drain-and-restart regression entrypoint,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Runs the real restart contract with local-Git disambiguation and fake private HTTP behind the shared hidden controller/job custodian and exact-owned sweep; its observation budget includes over a thousand individually owned Git starts.,
# ]
def test_windows_restart_contract():
    powershell = shutil.which("pwsh.exe") or shutil.which("pwsh")
    if not powershell:
        pytest.skip("Windows PowerShell 7 is unavailable")
    if os.name != "nt" and not powershell.endswith(".exe"):
        pytest.skip("This restart contract is Windows-specific")
    harness = Path(__file__).with_name("windows_restart_contract.ps1")
    base = scratch_root("NEXUS_RESTART_TEST_SCRATCH")
    result = run_contract(harness, base / ("restart-" + uuid4().hex), budget=360)
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    assert "restart contract: PASS" in result.stdout
