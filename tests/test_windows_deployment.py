"""Exercise the real PowerShell deployment module without installs/live configs.

The ordinary runner executes this on ext4; Windows PowerShell reads the harness
through its UNC path. Native Windows also works. A missing PowerShell is an
explicit skip, not a simulated pass.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest


# @beacon[
#   id=deployment@test-windows-contract,
#   role=test_windows_deployment_contract: isolated Windows deployment regression entrypoint,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Runs the PowerShell deployment contract including atomic shared-Python publication and fixed-version reuse against scratch configs and mocked installs and starts; never touches live hosts.,
# ]
def test_windows_deployment_contract():
    powershell = shutil.which("pwsh.exe") or shutil.which("pwsh")
    if not powershell:
        pytest.skip("Windows PowerShell 7 is unavailable")
    harness = Path(__file__).with_name("windows_deployment_contract.ps1")
    if os.name != "nt":
        if not powershell.endswith(".exe"):
            pytest.skip("This deployment contract is Windows-specific")
        harness_path = subprocess.check_output(
            ["wslpath", "-w", str(harness)], text=True, timeout=10
        ).strip()
    else:
        harness_path = str(harness)
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", harness_path],
        capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    assert "deployment contract: PASS" in result.stdout
