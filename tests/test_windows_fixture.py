"""Observer failures always enter the shared owner sweep; no native starts."""
import json
from pathlib import Path
import subprocess

import pytest

import windows_fixture as fixture


@pytest.mark.parametrize("fault", ["none", "launch", "observer", "callback", "cleanup"])
def test_controller_sweeps_on_success_and_every_observer_exit(monkeypatch, tmp_path, fault):
    phases = []

    def bootstrap(scratch, command, *, phase):
        phases.append(phase)
        records = scratch / "process-records"
        records.mkdir(exist_ok=True)
        (records / "1.json").write_text(json.dumps({"pid": 1, "console_visible": False}))
        (scratch / "console-witnesses.jsonl").write_text('{"pid":1,"visible":false}\n')
        if phase == "launch-bootstrap":
            if fault in ("none", "cleanup"):
                (scratch / "exit-code.txt").write_text("0")
            return subprocess.CompletedProcess([], int(fault == "launch"), '{"pid":1}', "synthetic")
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
    assert phases == ["launch-bootstrap", "cleanup-bootstrap"]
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


def test_ownership_write_failure_cannot_continue_into_server_import(monkeypatch):
    import windows_fixture_runtime as runtime

    def fail():
        raise OSError("synthetic ownership write failure")

    monkeypatch.setattr(runtime, "_install", fail)
    with pytest.raises(SystemExit, match="ownership/bootstrap failed"):
        runtime.install()
