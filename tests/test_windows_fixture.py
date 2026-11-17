"""Shared owner model cells plus a hidden native failure-before-ledger probe."""
import json
from pathlib import Path
import subprocess
import shutil
from uuid import uuid4

import pytest

import windows_fixture as fixture

RUNTIME_SOURCE = Path(fixture.__file__).with_name('windows_fixture_runtime.py')


@pytest.mark.parametrize("fault", ["none", "launch", "observer", "callback", "cleanup"])
def test_controller_sweeps_on_success_and_every_observer_exit(monkeypatch, tmp_path, fault):
    phases = []

    class Custodian:
        def poll(self):
            return None

        def wait(self, timeout):
            assert (tmp_path / "run/release-custody").exists()

    def bootstrap(scratch, command, *, phase, persistent=False):
        phases.append(phase)
        records = scratch / "process-records"
        records.mkdir(exist_ok=True)
        (records / "1.json").write_text(json.dumps({"pid": 1, "console_visible": False}))
        (scratch / "console-witnesses.jsonl").write_text('{"pid":1,"visible":false}\n')
        if phase == "custody-bootstrap":
            assert persistent and "HoldJob" in command and "release-custody" in command
            assert "Open-NexusFixtureContainedDesktop" in command and "-Create" in command
            assert "finally {Close-NexusFixtureContainedDesktop}" in command
            (scratch / "custody-ready.json").write_text("{}")
            return Custodian()
        if phase == "launch-bootstrap":
            if fault == "launch":
                raise AssertionError("synthetic launch failure")
            if fault in ("none", "cleanup"):
                (scratch / "exit-code.txt").write_text("0")
            return subprocess.CompletedProcess([], 0, "", "")
        if phase == "audit-bootstrap":
            assert "Test-NexusFixtureFinalAudit" in command
            return subprocess.CompletedProcess([], 0, "", "")
        assert "Complete-NexusFixtureOwnedProcesses" in command and "-Exclude @($PID)" in command
        return subprocess.CompletedProcess([], int(fault == "cleanup"), "", "synthetic")

    def callback(path):
        raise RuntimeError("synthetic client failure")

    monkeypatch.setattr(fixture, "bootstrap", bootstrap)
    monkeypatch.setattr(fixture, "windows_path", lambda path: str(path))
    arguments = (Path("synthetic.ps1"), tmp_path / "run", [])
    if fault == "none":
        fixture.run_controller(*arguments)
    else:
        with pytest.raises((AssertionError, RuntimeError)):
            fixture.run_controller(*arguments, budget=0,
                                   on_tick=callback if fault == "callback" else None)
    assert phases == ["custody-bootstrap", "launch-bootstrap", "cleanup-bootstrap", "audit-bootstrap"]
    assert (tmp_path / "run/release-job").read_text() == "release"


def test_hidden_creation_and_handle_identity_precede_resume_and_signal():
    source = Path(fixture.__file__).with_name("windows_hidden_fixture.ps1").read_text()
    start = source[source.index("function Start-NexusHiddenFixtureProcess"):source.index("function Write-NexusFixtureDaemonIdentity")]
    assert "flags=0x101, show=0" in source and "0x4|0x10|0x200" in source
    assert start.index("Write-NexusFixtureRecord") < start.index("ResumeThread")
    opened = source[source.index("function Open-NexusFixtureOwnedHandle"):source.index("function Invoke-NexusHiddenFixturePython")]
    assert "Created($handle)" in opened and "Image($handle)" in opened
    assert "creation_filetime" in opened and "return [IntPtr]::Zero" in opened
    assert "Stop-Process" not in source and "TerminateProcess($handle" in source
    assert "unverified-open-error" in opened and "observed-exited-same-creation" in opened
    assert '$failures.Add("forced cleanup' in source
    assert "new IntPtr(0x2000D)" in source and "Get-NexusFixtureJobRecords" in source
    assert "AssignJob(info.process,jobName)" not in source
    assert "observed-exited-job-membership-ended" not in source
    assert "if(error==2) return Array.Empty<int>()" not in source


def test_ownership_write_failure_cannot_continue_into_server_import(monkeypatch):
    import windows_fixture_runtime as runtime

    def fail():
        raise OSError("synthetic ownership write failure")

    monkeypatch.setattr(runtime, "_install", fail)
    with pytest.raises(SystemExit, match="ownership/bootstrap failed"):
        runtime.install()


def test_runtime_repeated_pth_processing_installs_once_per_actual_process():
    import ast
    import types
    tree = ast.parse(RUNTIME_SOURCE.read_text())
    node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'install')
    calls = []
    current = [123]
    namespace = {'os': types.SimpleNamespace(getpid=lambda: current[0]), '_installed_pid': None,
                 '_install': lambda: calls.append(current[0])}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(RUNTIME_SOURCE), 'exec'), namespace)
    namespace['install']()
    namespace['install']()
    assert calls == [123]
    current[0] = 124
    namespace['install']()
    assert calls == [123, 124]


def test_cim_requests_keep_the_real_hidden_creator_and_exact_owner(monkeypatch, tmp_path):
    requests = tmp_path / "cim-requests"
    requests.mkdir()
    request = requests / "one.json"
    request.write_text(json.dumps({"command_line": "cmd /d /s /c synthetic", "phase": "cim-one"}))
    (requests / "two.json").write_text(
        json.dumps({"command_line": "cmd /d /s /c public", "phase": "public-cim-caller"}))
    (tmp_path / "wmi-custody.json").write_text("{}")
    commands = {}

    def bootstrap(scratch, command, *, phase, budget=None):
        commands[phase] = command
        assert phase in ("cim-one-issuer", "public-cim-caller-issuer")
        assert budget == (None if phase == "cim-one-issuer" else 600), (
            "only the public CIM caller may carry an observation budget")
        assert "[NexusFixtureWmiSupport.Owner]::CreateInCallerContext(" in command
        assert "[uint32]0x08000004" in command
        assert "WinstationDesktop" not in command
        assert "BorrowToken" not in command and "CreateCustody" not in command
        assert command.index("Resume-NexusFixtureSuspendedCim") < command.index("Register-NexusFixtureCimProcess")
        assert command.index("Write-NexusFixtureStationPrecheck") < command.index("::CreateInCallerContext(")
        assert "Register-NexusFixtureCimProcess" in command
        return subprocess.CompletedProcess([], 0, '{"ReturnValue":0,"ProcessId":123}', "")

    monkeypatch.setattr(fixture, "bootstrap", bootstrap)
    monkeypatch.setattr(fixture, "windows_path", str)
    fixture.service_cim_requests(tmp_path)
    fixture.service_cim_requests(tmp_path)
    assert len(commands) == 2
    assert (tmp_path / "request-wmi-custody").exists()
    assert json.loads(request.with_suffix(".response").read_text()) == {"ReturnValue": 0, "ProcessId": 123}
    assert json.loads((requests / "two.json").with_suffix(".response").read_text()) == {
        "ReturnValue": 0, "ProcessId": 123}


def test_wmi_suspended_custody_does_not_bless_requested_or_later_placement():
    source = Path(fixture.__file__).with_name("windows_hidden_fixture.ps1").read_text()
    start = source[source.index("function Resume-NexusFixtureSuspendedCim"):source.index("function Register-NexusFixtureCimProcess")]
    assert "$actual.CommandLine -cne $CommandLine" in start
    assert "Created($handle)" in start and "Image($handle)" in start
    assert start.index("Write-NexusFixtureRecord") < start.index("::AssignJob") < start.index("::NtResumeProcess")
    assert "placement_status='not-yet-proved'" in start
    assert start.index("::CheckThreadDesktop") < start.index("::NtResumeProcess")
    assert "::ProcessAuthenticationId($handle)" in start
    assert start.index("::AssignJob") < start.index("InitialDesktop]::Install") < start.index("::NtResumeProcess")
    assert "already connected USER thread; not relocating it" in start
    assert "CompareObjectHandles(desktop,known)" in source
    register = source[source.index("function Register-NexusFixtureCimProcess"):source.index("function Invoke-NexusFixtureCimCreate")]
    assert "$w.station -ceq $placement.record.station" in register
    assert "$w.desktop -ceq $placement.record.desktop" in register
    assert "-not ($w.uoi_flags -band 1)" in register


def test_wmi_caller_context_and_real_provider_binding_have_no_native_creator_substitute():
    source = Path(fixture.__file__).with_name("windows_wmi_fixture.cs").read_text()
    assert 'public static object CreateInCallerContext(' in source
    assert 'using(var identity=WindowsIdentity.GetCurrent())' in source
    initial = source[source.index('public static class InitialDesktop'):]
    assert 'actual_placement_proved=false' in initial
    assert 'SetProcessWindowStation(' not in initial and 'SetThreadDesktop(' not in initial
    assert 'CoSetProxyBlanket(service,10,0,IntPtr.Zero,6,3,IntPtr.Zero,64)' in source
    assert 'Method<ExecMethod>(service,24)(service,"Win32_Process","Create"' in source
    assert 'Value(startup,"ShowWindow",0,IntPtr.Zero)' in source
    assert 'Value(startup,"CreateFlags",unchecked((int)flags),IntPtr.Zero)' in source
    assert 'Marshal.QueryInterface(unknown,in iid,out owned)' in source and 'VariantClear(variant)' in source
    assert 'CreateProcess(' not in source and 'CreateProcessWithLogon' not in source
    assert 'LOGON_WITH_PROFILE' not in source and 'SetTokenInformation' not in source
    assert 'AcquireCredentialsHandle' not in source and 'CreateCustody' not in source
    assert 'InitialHandles' not in source


def test_wmi_initial_desktop_changes_only_unstarted_fixture_parameters():
    source = Path(fixture.__file__).with_name("windows_wmi_fixture.cs").read_text()
    initial = source[source.index("public static class InitialDesktop"):]
    assert 'initial desktop candidate will not relocate a USER-connected target' in initial
    assert 'Unicode(process,prefix,0x70)!=command' in initial
    assert 'Write(process,IntPtr.Add(peb,0x20),BitConverter.GetBytes(allocation.ToInt64()))' in initial
    assert 'Write(process,allocation,expected)' in initial
    assert 'before[i]!=after[i]' in initial and 'command_and_standard_handles_unchanged=true' in initial
    assert 'complete initial-parameter copy readback mismatch' in initial
    assert 'initial environment pointer changed' in initial
    assert 'actual_placement_proved=false' in initial
    assert 'CreateRemoteThread' not in initial and 'SetThreadContext' not in initial
    fixture_source = Path(fixture.__file__).with_name("windows_hidden_fixture.ps1").read_text()
    assert "primary_wait_reason -cne 'Suspended'" in fixture_source
    assert "primary_user_time_ticks -ne 0" in fixture_source


def test_wmi_first_wrapper_uses_pinned_local_support_before_creation():
    source = Path(fixture.__file__).with_name("windows_hidden_fixture.ps1").read_text()
    registration = source[source.index("function Get-NexusFixtureRegistrationCommand"):source.index("function Wait-NexusHiddenFixtureProcess")]
    assert "'wmi-support'" in registration
    assert "@('windows_hidden_fixture.ps1','windows_wmi_fixture.cs')" in registration
    assert "local WMI support changed within one frozen run" in registration
    assert registration.index("Write-NexusFixtureArtifact $destination") < registration.index("$command += \". '\"")
    assert '$command += ". \'" + $PSCommandPath' not in registration


def test_fixture_artifacts_retain_actual_payload_bytes_before_execution():
    source = Path(fixture.__file__).with_name("windows_hidden_fixture.ps1").read_text()
    artifact = source[source.index("function Write-NexusFixtureArtifact"):source.index("function Get-NexusFixtureJobName")]
    assert artifact.index("ReadAllBytes($Path)") < artifact.index("WriteAllBytes($retained,$bytes)") < artifact.index("Write-NexusFixtureRecord")
    assert "SHA256]::HashData($bytes)" in artifact
    assert "retained_path=$retained;retained_before_execution=$true" in artifact


def test_station_desktop_intent_and_fresh_flags_precede_every_fixture_resume():
    source = Path(fixture.__file__).with_name("windows_hidden_fixture.ps1").read_text()
    opened = source[source.index("function Open-NexusFixtureContainedDesktop"):source.index("function Close-NexusFixtureContainedDesktop")]
    assert "CreateWindowStation($null,0,0xF037F" in opened
    assert "Service-0x" not in opened and "WinSta0\\" not in opened
    assert opened.index("desktop-intent.jsonl") < opened.index("CreateDesktopWithDacl($name")
    assert "SetProcessWindowStation($original)" in opened
    start = source[source.index("function Start-NexusHiddenFixtureProcess"):source.index("function Write-NexusFixtureDaemonIdentity")]
    assert "$Desktop=$placement.record.qualified" in start
    assert start.index("Write-NexusFixtureStationPrecheck") < start.index("ResumeThread")
    check = source[source.index("function Write-NexusFixtureStationPrecheck"):source.index("function Write-NexusFixtureCurrentPlacement")]
    assert "StationFlags($placement.station_handle)" in check and "$flags -band 1" in check
    assert "station-prechecks.jsonl" in check and "before_resume=(-not $BeforeCreation)" in check
    wait = source[source.index("function Wait-NexusHiddenFixtureProcess"):source.index("function Register-NexusFixtureCimProcess")]
    assert "if(-not [NexusFixtureNative]::GetExitCodeProcess" in wait
    assert "ExitCodeValidated=$true" in wait
    assert "AllDesktopWindows" in source and "includes_invisible=$true" in source


def test_native_runtime_records_two_independent_console_oracles_and_actual_placement():
    source = Path(fixture.__file__).with_name("windows_fixture_runtime.py").read_text()
    assert "def native_console_placement():" in source
    assert 'kernel.GetConsoleProcessList(process_ids' in source
    assert 'kernel.CreateFileW("CONOUT$"' in source
    assert '"fresh_conout_error": fresh_error' in source
    assert '"get_console_process_list_error": list_error' in source
    assert 'record.update(native_console_placement())' in source
    assert 'record["station"] != expected["station"]' in source
    assert "AllocConsole" not in source and "AttachConsole" not in source


def test_native_observer_failure_closes_create_before_ledger_descendant():
    if not shutil.which("pwsh.exe"):
        pytest.skip("native PowerShell unavailable")
    scratch = fixture.scratch_root("NEXUS_RESTART_TEST_SCRATCH") / ("cleanup-race-" + uuid4().hex)

    def fail_after_creation(path):
        if (path / "pending-child-ready.json").exists():
            raise RuntimeError("synthetic observer failure after child creation")

    with pytest.raises((AssertionError, RuntimeError), match="synthetic observer|owned cleanup"):
        fixture.run_controller(Path(__file__).with_name("windows_fixture_cleanup_probe.ps1"), scratch,
                               ["-Scratch", fixture.windows_path(scratch)], budget=60,
                               on_tick=fail_after_creation)
    child = json.loads((scratch / "pending-child-ready.json").read_text(encoding="utf-8-sig"))
    rows = [json.loads(line) for line in (scratch / "cleanup.jsonl").read_text().splitlines()]
    assert any(row["pid"] == child["pid"] and row["creation_filetime"] == child["creation_filetime"]
               and row["outcome"] == "terminated-exact-owned-handle-test-cleanup" for row in rows)
    summary = [json.loads(line) for line in (scratch / "cleanup-summary.jsonl").read_text().splitlines()]
    assert summary and summary[-1]["remaining_owned_pids"] == []
    audit = [json.loads(line) for line in (scratch / "final-owned-identity-audit.jsonl").read_text().splitlines()]
    assert audit and audit[-1]["matched_live_or_unverified"] == [] and audit[-1]["read_only"]
    adoption = [json.loads(line) for line in (scratch / "cim-adoption-checks.jsonl").read_text().splitlines()]
    assert adoption and adoption[-1]["unrelated_pid_rejected"] and adoption[-1]["process_still_running"]
    assert "TerminateJobObject" not in Path(fixture.__file__).with_name("windows_hidden_fixture.ps1").read_text()
