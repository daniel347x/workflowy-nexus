"""Exercise the real PowerShell deployment module without installs/live configs.

The ordinary runner executes this on ext4; Windows PowerShell reads the harness
through its UNC path. Native Windows also works. A missing PowerShell is an
explicit skip, not a simulated pass.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from windows_fixture import run_contract, scratch_root


def _run_native_contract(harness_name, marker):
    powershell = shutil.which("pwsh.exe") or shutil.which("pwsh")
    if not powershell:
        pytest.skip("Windows PowerShell 7 is unavailable")
    if os.name != "nt" and not powershell.endswith(".exe"):
        pytest.skip("This deployment contract is Windows-specific")
    harness = Path(__file__).with_name(harness_name)
    base = scratch_root("NEXUS_DEPLOYMENT_TEST_SCRATCH")
    scratch = base / (harness.stem + "-" + uuid4().hex)
    result = run_contract(harness, scratch, budget=180)
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    assert marker in result.stdout
    return scratch


# @beacon[
#   id=deployment@test-windows-contract,
#   role=test_windows_deployment_contract: isolated Windows deployment regression entrypoint,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Runs the deployment contract behind the shared hidden controller with exact-owned cleanup; retains real stderr separation and mocked install/start coverage against isolated configs.,
# ]
def test_windows_deployment_contract():
    _run_native_contract("windows_deployment_contract.ps1", "deployment contract: PASS")


# @beacon[
#   id=deployment@test-firewall-notice,
#   role=test_windows_firewall_notice_contract: report-only WSL shut-out notice regressions,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Checks blocked allowed and unknown evidence through real Start and Restart with faked data and real hidden CIM wrappers; verifies explicit-environment first-statement wrapper/reader ownership and final exact-identity cleanup.,
# ]
def test_windows_firewall_notice_contract():
    _run_native_contract("windows_firewall_notice_contract.ps1", "firewall notice contract: PASS")
