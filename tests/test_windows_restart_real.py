"""Run the documented detached CIM launcher against real Windows daemons."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from uuid import uuid4

import pytest


def _windows(path: Path) -> str:
    return subprocess.check_output(["wslpath", "-w", str(path)], text=True, timeout=10).strip()


# @beacon[
#   id=restart-safe@windows-detached-proof,
#   role=test_windows_detached_restart_update_real_daemon: native detached command proof,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Executes the documented short CIM launcher with file-only long output against private native Windows old and successor daemons; verifies update identity actual process exit and an accepted job with idle SSE.,
# ]
def test_windows_detached_restart_update_real_daemon():
    native = os.environ.get("NEXUS_RESTART_NATIVE_PYTHON")
    source = os.environ.get("NEXUS_RESTART_SOURCE_ROOT")
    base = os.environ.get("NEXUS_RESTART_TEST_SCRATCH")
    if not (native and source and base):
        pytest.skip("native Windows fixture paths not supplied")
    pwsh = shutil.which("pwsh.exe")
    if not pwsh:
        pytest.skip("PowerShell 7 Windows executable unavailable")
    scratch = Path(base) / ("native-detached-" + uuid4().hex)
    scratch.mkdir(parents=True)
    shutil.copy2(Path(__file__).with_name("windows_restart_real.ps1"), scratch / "run.ps1")
    script = _windows(scratch / "run.ps1")
    target = _windows(scratch)
    (scratch / "stdin.txt").write_text("")
    quote = lambda value: "'" + value.replace("'", "''") + "'"
    # CIM creates the process outside the WSL launcher's handle tree. cmd owns
    # the three file redirections; no parent PowerShell reader/pump stays alive.
    arguments = ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script,
                 "-SourceRoot", source, "-NativePython", native, "-Scratch", target]
    argument_line = " ".join('"' + arg + '"' for arg in arguments)
    command = ("$exe=Join-Path $PSHOME 'pwsh.exe'; "
               "$line='\"'+$env:ComSpec+'\" /d /s /c \"\"'+$exe+'\" '+"
               f"{quote(argument_line)}+' >\"'+{quote(target + '/stdout.log')}+'\" 2>\"'+"
               f"{quote(target + '/stderr.log')}+'\" <\"'+{quote(target + '/stdin.txt')}+'\"\"'; "
               "$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine=$line}; "
               "if($r.ReturnValue -ne 0){throw \"Process creation failed: $($r.ReturnValue)\"}; "
               f"[IO.File]::WriteAllText({quote(target + '/launcher-pid.txt')},[string]$r.ProcessId); $r.ProcessId")
    try:
        launched = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-Command", command],
                                  stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=20)
    except subprocess.TimeoutExpired:
        (scratch / "release-job").write_text("release")
        raise
    assert launched.returncode == 0 and launched.stdout.strip().isdigit(), launched.stderr
    # Keep the fixture's admitted long job held until the operator drain is
    # actually underway. Its progress is in the daemon's control state, not a
    # process redirected through WSL. A test-local file witness releases it.
    deadline = time.monotonic() + 100
    try:
        while not (scratch / "exit-code.txt").exists():
            old_log = scratch / "old.stdout.log"
            if old_log.exists() and 'POST /mcp/_nexus/drain' in old_log.read_text(errors="replace"):
                (scratch / "release-job").write_text("release")
            assert time.monotonic() < deadline, f"native fixture hung; evidence: {scratch}"
            time.sleep(0.1)
    finally:
        (scratch / "release-job").write_text("release")
        if not (scratch / "exit-code.txt").exists():
            # Test hang cleanup only: exact fixture PIDs and creation witnesses,
            # never a process-name/pattern kill or a product shutdown deadline.
            cleanup = (f"$f={quote(target + '/daemon-pids.jsonl')}; if(Test-Path $f){{foreach($l in Get-Content $f){{"
                       "$r=$l|ConvertFrom-Json; try{$p=Get-Process -Id $r.pid -ErrorAction Stop; "
                       "$t=([DateTimeOffset]$p.StartTime.ToUniversalTime()).ToUnixTimeMilliseconds()/1000.0; "
                       "if($p.Path -in @($r.executable,$r.base_executable) -and [Math]::Abs($t-$r.created_at) -lt 1)"
                       "{Stop-Process -Id $p.Id -Force}}catch{}}}; "
                       f"$c={quote(target + '/controller-pid.txt')}; if(Test-Path $c){{Stop-Process -Id ([int](Get-Content $c)) -Force -ErrorAction SilentlyContinue}}; "
                       f"Stop-Process -Id {int(launched.stdout.strip())} -Force -ErrorAction SilentlyContinue")
            subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-Command", cleanup],
                           text=True, capture_output=True, timeout=20)
    stdout = (scratch / "stdout.log").read_text(encoding="utf-8-sig", errors="replace")
    stderr = (scratch / "stderr.log").read_text(encoding="utf-8-sig", errors="replace")
    assert (scratch / "exit-code.txt").read_text().strip() == "0", stdout + stderr + f"\nEvidence: {scratch}"
    result = json.loads((scratch / "result.json").read_text(encoding="utf-8-sig"))
    assert result["old_exited"] and result["restart_exit"] == 0
    assert result["same_version_exited"] and result["revision_exit"] == 0
    assert result["same_version"]["daemon"]["commit"] == "a" * 40
    assert result["successor"]["daemon"]["commit"] == "b" * 40
    assert result["old"]["instance_id"] != result["successor"]["instance_id"]
    assert "native detached restart: PASS" in stdout
    print(f"D2 native detached evidence: {scratch}")
