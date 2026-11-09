"""Shared WSL controller for hidden, exact-owned native test processes.

The short owned WSL interop bootstrap initializes the existing rig with file/
piped handles and Hidden. Native controllers use the admitted non-visible
station and record-first desktop. WMI isolation candidates retain the real
provider, suspended cmd custody, and actual first-wrapper placement; a requested
desktop or a no-window creation flag is never a placement pass.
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


# @beacon[
#   id=windows-fixture@owned-installer-cache,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Materializes only the explicitly selected owned artifact/index cache into a fresh private installer cache with exact byte hashes and contained link targets; never copies an installed environment credentials or a product overlay.,
# ]
def copy_installer_cache(source: Path, destination: Path, evidence: Path) -> dict:
    """Copy owned artifact/index bytes only; materialize links inside that cache."""
    source = source.resolve()
    assert source != destination.resolve() and not destination.exists()
    allowed = {'archive-v0', 'interpreter-v4', 'sdists-v9', 'simple-v20', 'wheels-v6',
               '.gitignore', '.lock', 'CACHEDIR.TAG'}
    assert {path.name for path in source.iterdir()} <= allowed, 'not the selected owned artifact/index cache'
    rows = {}
    for directory, dirs, files in os.walk(source, followlinks=True):
        directory = Path(directory)
        assert directory.resolve().is_relative_to(source), 'cache link leaves owned artifact bytes'
        for name in dirs + files:
            assert (directory / name).resolve().is_relative_to(source), 'cache link leaves owned artifact bytes'
        for name in files:
            path = directory / name
            data = path.read_bytes()
            relative = path.relative_to(source)
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            digest = hashlib.sha256(data).hexdigest()
            assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, 'source cache changed during copy'
            assert hashlib.sha256(target.read_bytes()).hexdigest() == digest
            rows[relative.as_posix()] = {'bytes': len(data), 'sha256': digest}
    record = {'source': str(source), 'destination': str(destination), 'files': rows,
              'materialized_links': True, 'installed_site_borrowed': False, 'credentials_copied': False,
              'scope': 'C086 owned public artifact/index cache only; no environment or product overlay'}
    evidence.write_text(json.dumps(record, indent=2), encoding='utf-8')
    return record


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
    support = ["windows_hidden_fixture.ps1", "windows_wmi_fixture.cs", "windows_fixture.py", "windows_fixture_runtime.py",
               "windows_fixture_hooks.py", "windows_fixture_cache.py", "windows_wsl_instrumentation.py",
                 "windows_wsl_clients.py", "windows_output_qualification.py", "windows_launch_exit_fixture.py",
                  "windows_launch_file_fixture.py", "windows_launch_file_contract.ps1",
                  "windows_launch_graph_fixture.py", "windows_launch_graph_contract.ps1",
                   "windows_launch_graph_caller.cs", "windows_launch_replacement_fixture.py",
                   "windows_launch_replacement_contract.ps1", "windows_launch_gui_fixture.py",
                    "windows_launch_gui_contract.ps1", "windows_requested_gui_stub.cs",
                     "windows_semantic_qualification.py", "windows_native_finalizer.py",
                       "windows_native_finalizer.c", "windows_diagnostic_qualification.py",
                       "windows_installed_qualification.py", "windows_installed_qualification.ps1",
                         "windows_seal_scan_qualification.py", "windows_whole_work.py",
                         "windows_startup_qualification.py", "windows_broker_qualification.py", script.name]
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
    commit = runner.compute_commit(root)
    commit_time = int(subprocess.check_output(
        ["git", "-C", str(root), "show", "-s", "--format=%ct", commit], text=True, timeout=10).strip())
    return {"schema": 1, "source_root": source, "commit": commit, "commit_time": commit_time,
            "head_tree": runner.head_tree_hash(root), "tree_hash": runner.compute_tree_hash(root),
            "sha256": hashes, "controller_script_sha256": hashlib.sha256(script.read_bytes()).hexdigest()}


def bootstrap(scratch: Path, command: str, *, phase: str, persistent: bool = False, budget: int | None = None):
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
        "wmi_binding_sha256": hashlib.sha256(Path(__file__).with_name("windows_wmi_fixture.cs").read_bytes()).hexdigest(),
    }, indent=2))
    (scratch / f"{phase}-command.ps1.txt").write_text(prefix + command, encoding="utf-8")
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
        timeout=budget if budget is not None else (90 if phase == "cleanup-bootstrap" else 30), **kwargs,
    )


# @beacon[
#   id=windows-fixture@controller,
#   role=run_controller: shared hidden native qualification owner,
#   slice_labels=nexus-loading-flow,nexus--daemon,mci-harness,
#   kind=ast,
#   comment=Pins source/support/commands and optional owned artifact-cache preparation before retaining the admitted station desktop and job custody; observes actual no-host checkpoints and real WMI placement with exact birth/image cleanup without console interception.,
# ]
def run_controller(script: Path, scratch: Path, arguments: list[str], *, budget: float = 180,
                   on_tick=None, prepare=None) -> None:
    scratch.mkdir(parents=True, exist_ok=False)
    manifest = None
    native_source = (arguments[arguments.index("-SourceRoot") + 1] if "-SourceRoot" in arguments
                     else os.environ.get("NEXUS_RESTART_SOURCE_ROOT"))
    if native_source:
        manifest = source_manifest(native_source, script)
        (scratch / "source-manifest.json").write_text(json.dumps(manifest, indent=2))
    if prepare is not None:
        prepare(scratch)
    source = windows_path(script)
    target = windows_path(scratch)
    args = ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", source, *arguments]
    custody_command = (
        f"$job=Get-NexusFixtureJobName {ps_quote(target)}; "
        "$null=[NexusFixtureNative]::HoldJob($job); "
        f"$placement=Open-NexusFixtureContainedDesktop {ps_quote(target)} -Create; "
        "try { "
        f"[IO.File]::WriteAllText({ps_quote(target + '/custody-ready.json')},(@{{pid=$PID;job_name=$job;placement=$placement.record}}|ConvertTo-Json -Depth 8)); "
        f"while(-not (Test-Path -LiteralPath {ps_quote(target + '/release-custody')})) {{ "
        f"if((Test-Path -LiteralPath {ps_quote(target + '/request-wmi-custody')}) -and "
        f"-not (Test-Path -LiteralPath {ps_quote(target + '/wmi-custody.json')}) -and "
        f"-not (Test-Path -LiteralPath {ps_quote(target + '/wmi-custody-failure.txt')})) {{ "
        f"try {{$null=Open-NexusFixtureWmiCustody {ps_quote(target)}}} catch {{"
        f"[IO.File]::WriteAllText({ps_quote(target + '/wmi-custody-failure.txt')},($_|Out-String)) }} }}; "
        "Start-Sleep -Milliseconds 100} "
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
            from windows_output_qualification import service_checkpoints
            service_checkpoints(scratch)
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
#   comment=Uses real local WMI with unchanged caller identity and suspended cmd custody; a fully read-back initial parameter copy changes only desktop placement semantics before execution and actual first-wrapper placement is required before risky descendants; selected DEBUG_PROCESS controllers keep their native event stream in this issuer.,
# ]
def service_cim_requests(scratch: Path) -> None:
    """Initialize lazy USER placement on the real provider's suspended cmd.

    The caller token and product launchers are unchanged. Only the test cmd's
    initial parameter block changes before the first instruction, with exact
    command/environment/standard-handle parity and only desktop semantics changed;
    this is not a running-process move. Actual first-wrapper placement is
    mandatory before descendant work. A selected public-CIM controller additionally
    carries test-only DEBUG_PROCESS so this issuer owns the existing debug stream;
    no product flag or creator is substituted.
    """
    for request in (scratch / "cim-requests").glob("*.json"):
        response = request.with_suffix(".response")
        if response.exists():
            continue
        row = json.loads(request.read_text(encoding="utf-8-sig"))
        (scratch / "request-wmi-custody").write_text("retain existing owned station and desktop for initial descriptor experiment")
        deadline = time.monotonic() + 15
        while not (scratch / "wmi-custody.json").exists():
            failure = scratch / "wmi-custody-failure.txt"
            if failure.exists():
                raise AssertionError(f"test-only WMI containment construction failed: {failure.read_text()}")
            if time.monotonic() >= deadline:
                raise AssertionError(f"WMI custody creation observation budget exceeded: {scratch}")
            time.sleep(0.05)
        creation_flags = '0x08000006' if row.get('debug') else '0x08000004'
        debug_invocation = ''
        if row.get('debug'):
            debug_invocation = (
                "$env:NEXUS_PUBLIC_CIM_ISSUER='1'; "
                f"$env:NEXUS_RESTART_SOURCE_ROOT={ps_quote(row['source_root'])}; "
                ". (Join-Path $env:NEXUS_RESTART_SOURCE_ROOT 'tests\\windows_launch_file_contract.ps1'); "
                f"Add-Type -Path (Join-Path {ps_quote(windows_path(scratch))} 'observed-current-binding.cs'); "
                "$created=$r; "
                "function Assert($condition,[string]$message){if(-not $condition){throw $message}}; "
                f"Invoke-NexusPublicCimCase -Python {ps_quote(row['python'])} -Base {ps_quote(row['base'])} "
                f"-Root {ps_quote(windows_path(scratch))}; "
            )
        command = (
            f"$placement=Open-NexusFixtureContainedDesktop {ps_quote(windows_path(scratch))} -Wmi; "
            "$foreignRejected=$false;try {$null=[NexusFixtureNative]::CheckThreadDesktop([NexusFixtureNative]::GetCurrentThreadId(),$placement.station_handle,$placement.record.desktop)} "
            "catch {if($_.Exception.Message -notlike '*WMI_DESKTOP_OBJECT_MISMATCH:*'){throw};$foreignRejected=$true;$foreignError=$_.Exception.Message}; "
            "if(-not $foreignRejected) {throw 'target-desktop oracle accepted the foreign same-name bootstrap desktop'}; "
            f"Write-NexusFixtureRecord {ps_quote(windows_path(scratch / 'wmi-desktop-sensitivity.jsonl'))} "
            "@{foreign_same_name_desktop_rejected=$foreignRejected;error=$foreignError;target_not_relocated=$true}; "
            f"$null=Write-NexusFixtureStationPrecheck -Scratch {ps_quote(windows_path(scratch))} "
            f"-Phase {ps_quote(row['phase'] + '-pre-CIM')} -BeforeCreation -Wmi; "
            "$before=[DateTime]::UtcNow.ToFileTimeUtc(); "
            f"$r=[NexusFixtureWmiSupport.Owner]::CreateInCallerContext({ps_quote(row['command_line'])},{ps_quote(windows_path(scratch))},[uint32]{creation_flags},"
            f"{ps_quote(windows_path(scratch / (row['phase'] + '-native-wmi.txt')))}); "
            f"Write-NexusFixtureRecord {ps_quote(windows_path(scratch / 'cim-method-results.jsonl'))} "
            "@{creator='real-Win32_Process.Create';pid=$r.ProcessId;return_value=$r.ReturnValue;not_before=$before;"
            f"returned_at=[DateTime]::UtcNow.ToFileTimeUtc();phase={ps_quote(row['phase'])}}}; "
            "if($r.ReturnValue -eq 0) {"
            f"$null=Resume-NexusFixtureSuspendedCim -ProcessId $r.ProcessId -Scratch {ps_quote(windows_path(scratch))} "
            f"-Phase {ps_quote(row['phase'])} -CommandLine {ps_quote(row['command_line'])} -NotBefore $before; " + debug_invocation +
            f"$null=Register-NexusFixtureCimProcess -ProcessId $r.ProcessId -Scratch {ps_quote(windows_path(scratch))} "
            f"-Phase {ps_quote(row['phase'])}" + "}; " +
            "$r|Select-Object ProcessId,ReturnValue|ConvertTo-Json -Compress "
        )
        result = bootstrap(scratch, command, phase=row["phase"] + "-issuer", budget=600 if row.get('debug') else None)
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
