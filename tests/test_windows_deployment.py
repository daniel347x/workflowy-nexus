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


def _run_native_contract(harness_name, marker):
    powershell = shutil.which("pwsh.exe") or shutil.which("pwsh")
    if not powershell:
        pytest.skip("Windows PowerShell 7 is unavailable")
    harness = Path(__file__).with_name(harness_name)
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
    assert marker in result.stdout


# @beacon[
#   id=deployment@test-windows-contract,
#   role=test_windows_deployment_contract: isolated Windows deployment regression entrypoint,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Runs the deployment contract including atomic shared-Python publication and fixed-version reuse against scratch configs and mocked installs and starts; firewall evidence is faked and no live host is touched.,
# ]
def test_windows_deployment_contract():
    _run_native_contract("windows_deployment_contract.ps1", "deployment contract: PASS")


# @beacon[
#   id=deployment@test-firewall-notice,
#   role=test_windows_firewall_notice_contract: report-only WSL shut-out notice regressions,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Checks blocked allowed and unknown evidence and both start paths with faked firewall data; proves the report-only line reaches detached CIM logs through Start and Restart without changing their success.,
# ]
def test_windows_firewall_notice_contract():
    _run_native_contract("windows_firewall_notice_contract.ps1", "firewall notice contract: PASS")
