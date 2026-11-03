"""Shared WSL controller for hidden, exact-owned native test processes.

The short WSL interop bootstrap has piped standard handles, no new console,
and requests Hidden. Every long native process is created suspended/hidden by
windows_hidden_fixture.ps1 and gets file handles, never WSL output pipes.
"""
from __future__ import annotations

import json
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import time


def windows_path(path: Path) -> str:
    if os.name == "nt":
        return str(path)
    return subprocess.check_output(["wslpath", "-w", str(path)], text=True, timeout=10).strip()


def ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def scratch_root(variable: str) -> Path:
    value = os.environ.get(variable) or (r"C:\tmp\daemon-fixes\U01\contracts" if os.name == "nt"
                                         else "/mnt/c/tmp/daemon-fixes/U01/contracts")
    if os.name == "nt" and value.startswith("/mnt/"):
        value = value[5].upper() + ":\\" + value[7:].replace("/", "\\")
    elif os.name != "nt" and len(value) > 2 and value[1] == ":":
        value = subprocess.check_output(["wslpath", "-u", value], text=True, timeout=10).strip()
    return Path(value)


def source_manifest(source: str, script: Path) -> dict:
    root = Path(source) if os.name == "nt" else Path(subprocess.check_output(["wslpath", "-u", source], text=True, timeout=10).strip())
    support = ["windows_hidden_fixture.ps1", "windows_fixture.py", "windows_fixture_runtime.py",
               "windows_fixture_hooks.py", script.name]
    paths = sorted((root / "src/workflowy_mcp").rglob("*.py"))
    paths += sorted(root.glob("*.py"))
    paths += [root / "tests" / name for name in support]
    hashes = {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
              for path in paths if "__pycache__" not in path.parts}
    # The runner's copied tree and the native overlay must be the same source,
    # not an independently changing primary editable installation.
    candidate = Path(__file__).resolve().parents[1]
    for relative, digest in hashes.items():
        other = candidate / relative
        if other.exists() and hashlib.sha256(other.read_bytes()).hexdigest() != digest:
            raise AssertionError(f"native source differs from runner candidate: {relative}")
    spec = importlib.util.spec_from_file_location("nexus_test_runner_pin", root / "scripts/run_tests.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    return {"schema": 1, "source_root": source, "commit": runner.compute_commit(root),
            "head_tree": runner.head_tree_hash(root), "tree_hash": runner.compute_tree_hash(root),
            "sha256": hashes, "controller_script_sha256": hashlib.sha256(script.read_bytes()).hexdigest()}


def bootstrap(scratch: Path, command: str, *, phase: str) -> subprocess.CompletedProcess:
    pwsh = shutil.which("pwsh.exe")
    if not pwsh:
        raise RuntimeError("native PowerShell 7 unavailable")
    target = windows_path(scratch)
    helper = windows_path(Path(__file__).with_name("windows_hidden_fixture.ps1"))
    # Persist this ephemeral interop process before loading the native helper.
    # All later signals still require exact creation/image identity on a handle.
    prefix = (
        "$ErrorActionPreference='Stop'; "
        "$p=[Diagnostics.Process]::GetCurrentProcess(); "
        "$r=@{schema=1;lane_id=" + ps_quote(scratch.name) + ";phase=" + ps_quote(phase) +
        ";pid=$PID;parent_pid=(Get-CimInstance Win32_Process -Filter \"ProcessId=$PID\").ParentProcessId;creation_filetime=$p.StartTime.ToUniversalTime().ToFileTimeUtc();"
        "executable=$p.MainModule.FileName;base_executable=$null;port=0;spawn_kind='WSL-interop-piped-hidden'}; "
        "$d=" + ps_quote(target + "\\process-records") + "; [IO.Directory]::CreateDirectory($d)|Out-Null; "
        "[IO.File]::WriteAllText((Join-Path $d \"$PID-$($r.creation_filetime).json\"),($r|ConvertTo-Json)); "
        "$env:NEXUS_FIXTURE_SCRATCH=" + ps_quote(target) + "; . " + ps_quote(helper) + "; "
    )
    kwargs = {}
    if os.name == "nt":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        kwargs = {"startupinfo": startup, "creationflags": subprocess.CREATE_NO_WINDOW}
    (scratch / f"{phase}-command-pin.json").write_text(json.dumps({
        "schema": 1, "phase": phase,
        "command_sha256": hashlib.sha256((prefix + command).encode()).hexdigest(),
        "helper_sha256": hashlib.sha256(Path(__file__).with_name("windows_hidden_fixture.ps1").read_bytes()).hexdigest(),
    }, indent=2))
    return subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-Command", prefix + command],
        stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=30, **kwargs,
    )


# @beacon[
#   id=windows-fixture@controller,
#   role=run_controller: shared hidden native qualification owner,
#   slice_labels=nexus-loading-flow,nexus--daemon,mci-harness,
#   kind=ast,
#   comment=Pins source and support bytes then starts a suspended hidden Windows controller with file output; every exit sweeps exact creation/image-owned handles and verifies native console witnesses; reusable by later daemon units and C6.,
# ]
def run_controller(script: Path, scratch: Path, arguments: list[str], *, budget: float = 180,
                   on_tick=None) -> None:
    scratch.mkdir(parents=True, exist_ok=False)
    manifest = None
    if "-SourceRoot" in arguments:
        manifest = source_manifest(arguments[arguments.index("-SourceRoot") + 1], script)
        (scratch / "source-manifest.json").write_text(json.dumps(manifest, indent=2))
    source = windows_path(script)
    target = windows_path(scratch)
    args = ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", source, *arguments]
    command = (
        "$exe=Join-Path $PSHOME 'pwsh.exe'; "
        f"Start-NexusHiddenFixtureProcess -Executable $exe -Arguments @({','.join(map(ps_quote,args))}) "
        f"-WorkingDirectory {ps_quote(target)} -Scratch {ps_quote(target)} -Phase 'controller' | ConvertTo-Json -Compress"
    )
    try:
        launched = bootstrap(scratch, command, phase="launch-bootstrap")
        (scratch / "launch-bootstrap.stdout.log").write_text(launched.stdout)
        (scratch / "launch-bootstrap.stderr.log").write_text(launched.stderr)
        if launched.returncode:
            raise AssertionError(f"hidden controller launch failed: {launched.stderr}; {scratch}")
        record = json.loads(launched.stdout)
        (scratch / "controller-record.json").write_text(json.dumps(record, indent=2))
        deadline = time.monotonic() + budget
        while not (scratch / "exit-code.txt").exists():
            if on_tick:
                on_tick(scratch)
            if time.monotonic() >= deadline:
                raise AssertionError(f"native fixture observation budget exceeded: {scratch}")
            time.sleep(0.1)
    finally:
        (scratch / "release-job").write_text("release")
        # The controller's finally first requests ordinary drain. On a failed
        # observer, allow it that opportunity before exact-handle test cleanup.
        cleanup = bootstrap(
            scratch,
            "Start-Sleep -Milliseconds 250; "
            f"Complete-NexusFixtureOwnedProcesses -Scratch {ps_quote(target)} -Exclude @($PID)",
            phase="cleanup-bootstrap",
        )
        (scratch / "cleanup-bootstrap.stdout.log").write_text(cleanup.stdout)
        (scratch / "cleanup-bootstrap.stderr.log").write_text(cleanup.stderr)
        if cleanup.returncode:
            raise AssertionError(f"owned cleanup/window witness failed: {cleanup.stderr}; {scratch}")
        records = [json.loads(path.read_text(encoding="utf-8-sig"))
                   for path in (scratch / "process-records").glob("*.json")]
        assert all(not record.get("console_visible") for record in records), f"visible interpreter console: {scratch}"
        consoles = scratch / "console-witnesses.jsonl"
        assert consoles.exists(), f"native console witness missing: {scratch}"
        assert all(not json.loads(line)["visible"] for line in consoles.read_text().splitlines()), f"visible controller console: {scratch}"
        if manifest:
            after = source_manifest(manifest["source_root"], script)
            if after != manifest:
                (scratch / "source-manifest-after.json").write_text(json.dumps(after, indent=2))
                raise AssertionError(f"native source changed during qualification: {scratch}")


def run_contract(harness: Path, scratch: Path, *, budget: float):
    """Keep the existing contract assertions, replacing only process ownership."""
    run_controller(harness, scratch, [], budget=budget)
    out = (scratch / "controller.stdout.log").read_text(encoding="utf-8-sig", errors="replace")
    err = (scratch / "controller.stderr.log").read_text(encoding="utf-8-sig", errors="replace")
    return subprocess.CompletedProcess([str(harness)], int((scratch / "exit-code.txt").read_text()), out, err)
