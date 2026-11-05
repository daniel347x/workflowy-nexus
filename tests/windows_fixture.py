"""Shared WSL controller for hidden, exact-owned native test processes.

The short owned WSL interop bootstrap initializes the existing rig with file/
piped handles and Hidden. Every created controller/tree uses its record-first
desktop on the admitted existing non-visible per-logon station. Native creator
resumes persist fresh station flags; real CIM requests specify that desktop.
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
               "windows_fixture_hooks.py", "windows_fixture_cache.py", "windows_wsl_instrumentation.py",
               "windows_wsl_clients.py", "windows_output_qualification.py", "windows_output_console_fixture.ps1", script.name]
    paths = sorted((root / "src/workflowy_mcp").rglob("*.py"))
    paths += sorted(root.glob("*.py"))
    paths += [root / "tests" / name for name in support]
    paths += [root / "scripts" / name for name in ("Restart-WorkflowyNexusDaemon.ps1",
              "Start-WorkflowyNexusDaemon.ps1", "WorkflowyNexusDeployment.psm1", "Read-WorkflowyNexusFirewall.ps1")]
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


def bootstrap(scratch: Path, command: str, *, phase: str, persistent: bool = False):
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
        "$env:NEXUS_FIXTURE_SCRATCH=" + ps_quote(target) + "; "
        "$env:NEXUS_FIXTURE_PHASE=" + ps_quote(phase) + "; "
        "foreach($entry in @(Get-ChildItem Env:WORKFLOWY_*)){Remove-Item -LiteralPath \"Env:$($entry.Name)\"}; "
        "foreach($name in @('LOCALAPPDATA','APPDATA','USERPROFILE','HOME','XDG_CONFIG_HOME','XDG_STATE_HOME','XDG_DATA_HOME','XDG_CACHE_HOME')){"
        "[Environment]::SetEnvironmentVariable($name,(Join-Path $env:NEXUS_FIXTURE_SCRATCH $name),'Process')}; "
        "$env:TEMP=Join-Path $env:NEXUS_FIXTURE_SCRATCH 'temp';$env:TMP=$env:TEMP;"
        "$null=[IO.Directory]::CreateDirectory($env:TEMP); . " + ps_quote(helper) + "; "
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
    argv = [pwsh, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-Command", prefix + command]
    if persistent:
        # Keep the named job's OS handle alive outside its creators. Files,
        # never a long-lived WSL pipe; the normal finally releases custody only
        # AFTER exact-owned cleanup and its final read-only identity audit.
        with (scratch / f"{phase}.stdout.log").open("w") as out, (scratch / f"{phase}.stderr.log").open("w") as err:
            return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, **kwargs)
    return subprocess.run(
        argv,
        stdin=subprocess.DEVNULL, text=True, capture_output=True,
        timeout=90 if phase == "cleanup-bootstrap" else 30, **kwargs,
    )


# @beacon[
#   id=windows-fixture@controller,
#   role=run_controller: shared hidden native qualification owner,
#   slice_labels=nexus-loading-flow,nexus--daemon,mci-harness,
#   kind=ast,
#   comment=Pins source/support bytes and retains a custodian for the admitted per-logon station's fresh record-first desktop plus job custody; all controller/native/CIM trees use that containment and every exit sweeps exact birth/image identities before releasing only owned handles; reusable by later units and C6.,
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
    custody_command = (
        f"$job=Get-NexusFixtureJobName {ps_quote(target)}; "
        "$null=[NexusFixtureNative]::HoldJob($job); "
        f"$placement=Open-NexusFixtureContainedDesktop {ps_quote(target)} -Create; "
        "try { "
        f"[IO.File]::WriteAllText({ps_quote(target + '/custody-ready.json')},(@{{pid=$PID;job_name=$job;placement=$placement.record}}|ConvertTo-Json -Depth 8)); "
        f"while(-not (Test-Path -LiteralPath {ps_quote(target + '/release-custody')})) {{Start-Sleep -Milliseconds 100}} "
        "} finally {Close-NexusFixtureContainedDesktop}"
    )
    command = (
        "$exe=Join-Path $PSHOME 'pwsh.exe'; "
        f"Start-NexusHiddenFixtureProcess -Executable $exe -Arguments @({','.join(map(ps_quote,args))}) "
        f"-WorkingDirectory {ps_quote(target)} -Scratch {ps_quote(target)} -Phase 'controller' | "
        f"ConvertTo-Json -Compress | Set-Content -LiteralPath {ps_quote(target + '/controller-record.json')}"
    )
    custodian = None
    try:
        custodian = bootstrap(scratch, custody_command, phase="custody-bootstrap", persistent=True)
        custody_deadline = time.monotonic() + 30
        while not (scratch / "custody-ready.json").exists():
            if custodian.poll() is not None or time.monotonic() >= custody_deadline:
                raise AssertionError(f"native job custody failed to start: {scratch}")
            time.sleep(0.05)
        launched = bootstrap(scratch, command, phase="launch-bootstrap")
        (scratch / "launch-bootstrap.stdout.log").write_text(launched.stdout)
        (scratch / "launch-bootstrap.stderr.log").write_text(launched.stderr)
        if launched.returncode:
            raise AssertionError(f"hidden controller launch failed: {launched.stderr}; {scratch}")
        deadline = time.monotonic() + budget
        while not (scratch / "exit-code.txt").exists():
            if custodian.poll() is not None:
                raise AssertionError(f"native job custodian exited before release: {scratch}")
            service_cim_requests(scratch)
            if on_tick:
                on_tick(scratch)
            if time.monotonic() >= deadline:
                raise AssertionError(f"native fixture observation budget exceeded: {scratch}")
            time.sleep(0.1)
    finally:
        (scratch / "release-job").write_text("release")
        # The controller's finally first requests ordinary drain. On a failed
        # observer, allow it that opportunity before exact-handle test cleanup.
        try:
            cleanup = bootstrap(
                scratch,
                "Start-Sleep -Milliseconds 250; "
                f"Complete-NexusFixtureOwnedProcesses -Scratch {ps_quote(target)} -Exclude @($PID)",
                phase="cleanup-bootstrap",
            )
        finally:
            (scratch / "release-custody").write_text("release")
            if custodian is not None:
                custodian.wait(timeout=30)
            audit = bootstrap(scratch, f"Test-NexusFixtureFinalAudit -Scratch {ps_quote(target)}",
                              phase="audit-bootstrap")
            (scratch / "audit-bootstrap.stdout.log").write_text(audit.stdout)
            (scratch / "audit-bootstrap.stderr.log").write_text(audit.stderr)
            if audit.returncode:
                raise AssertionError(f"final owned-identity audit failed: {audit.stderr}; {scratch}")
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


# @beacon[
#   id=windows-fixture@cim-issuer,
#   role=service_cim_requests: real detached CIM qualification boundary,
#   slice_labels=nexus-loading-flow,nexus--daemon,mci-harness,
#   kind=ast,
#   comment=Services a real short WSL-to-CIM request on the recorded owned desktop after a persisted non-visible station precheck; exact first-wrapper birth/image plus inherited placement establish cmd custody and the real creation result is not replayed.,
# ]
def service_cim_requests(scratch: Path) -> None:
    """Issue real WMI creation from the short WSL form, outside the native job.

    Exercise the actual documented boundary: a short WSL-side CIM launcher,
    not a native-creator replay, with explicit hidden startup/ownership.
    """
    for request in (scratch / "cim-requests").glob("*.json"):
        response = request.with_suffix(".response")
        if response.exists():
            continue
        row = json.loads(request.read_text(encoding="utf-8-sig"))
        command = (
            f"$placement=Open-NexusFixtureContainedDesktop {ps_quote(windows_path(scratch))}; "
            f"$null=Write-NexusFixtureStationPrecheck -Scratch {ps_quote(windows_path(scratch))} "
            f"-Phase {ps_quote(row['phase'] + '-pre-CIM')} -BeforeCreation; "
            "$startup=New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly "
            "-Property @{ShowWindow=[uint16]0;WinstationDesktop=$placement.record.qualified}; "
            "$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
            f"-Arguments @{{CommandLine={ps_quote(row['command_line'])};CurrentDirectory={ps_quote(windows_path(scratch))};ProcessStartupInformation=$startup}}; "
            "if($r.ReturnValue -eq 0) {"
            f"$null=Register-NexusFixtureCimProcess -ProcessId $r.ProcessId -Scratch {ps_quote(windows_path(scratch))} "
            f"-Phase {ps_quote(row['phase'])}" + "}; "
            "$r|Select-Object ProcessId,ReturnValue|ConvertTo-Json -Compress"
        )
        result = bootstrap(scratch, command, phase=row["phase"] + "-issuer")
        (scratch / (row["phase"] + "-issuer.stdout.log")).write_text(result.stdout)
        (scratch / (row["phase"] + "-issuer.stderr.log")).write_text(result.stderr)
        if result.returncode:
            raise AssertionError(f"real hidden CIM launcher failed: {result.stderr}; {scratch}")
        parsed = json.loads(result.stdout)
        temporary = response.with_suffix(".tmp-response")
        temporary.write_text(json.dumps(parsed))
        temporary.replace(response)


def run_contract(harness: Path, scratch: Path, *, budget: float):
    """Keep the existing contract assertions, replacing only process ownership."""
    run_controller(harness, scratch, [], budget=budget)
    out = (scratch / "controller.stdout.log").read_text(encoding="utf-8-sig", errors="replace")
    err = (scratch / "controller.stderr.log").read_text(encoding="utf-8-sig", errors="replace")
    return subprocess.CompletedProcess([str(harness)], int((scratch / "exit-code.txt").read_text()), out, err)
