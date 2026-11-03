"""Shared native/WSL lane: real adapter traffic, reset witnesses and OS exit.

The timing/native cell runs alone with --serial and explicitly supplied native
source, interpreter and saved snapshot. A skip is never native acceptance.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import shutil
import select
import signal
import subprocess
import sys
import time
import types
from uuid import uuid4

import pytest

import windows_wsl_clients as clients
import windows_fixture_cache as cache_fixture
from windows_fixture import run_controller, scratch_root, windows_path


def test_wsl_environment_cannot_fall_through_to_live_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKFLOWY_BROKER_TOKEN_FILE", "/real/token")
    monkeypatch.setenv("WORKFLOWY_NEXUS_CONFIG", "/real/config")
    monkeypatch.setenv("HTTPS_PROXY", "http://real-proxy")
    monkeypatch.setenv("OPENCODE_BASE", "http://127.0.0.1:4096")
    env = clients.private_environment("http://192.0.2.1:19876/mcp", tmp_path / "private")
    assert "WORKFLOWY_BROKER_TOKEN_FILE" not in env and "WORKFLOWY_NEXUS_CONFIG" not in env
    assert "HTTPS_PROXY" not in env
    assert env["WORKFLOWY_MCP_URL"] == "http://192.0.2.1:19876/mcp"
    assert env["WORKFLOWY_BROKER_TOKEN"] == clients.TOKEN
    assert env["HOME"] == str(tmp_path / "private")
    assert env["OPENCODE_BASE"] == "http://127.0.0.1:9"
    settings = json.loads(Path(env["OC_SESSION_HISTORY_CONFIG"]).read_text())
    assert settings["library_dir"].startswith(str(tmp_path))
    with pytest.raises(ValueError):
        clients.private_environment("http://192.0.2.1:8766/mcp", tmp_path / "wrong")


def test_saved_fixture_preserves_source_nodes_and_has_live_parented_archives(tmp_path):
    original = {"snapshot_timestamp": "2026-11-03T00:00:00Z", "nodes_export": {"nodes": [
        {"id": "fixture-original", "name": "[ap:U01000] original fixture", "note": "unchanged"}]}}
    path = tmp_path / "saved.json"
    path.write_text(json.dumps(original))
    before = path.read_bytes()
    payload, live, archives, descriptor, timestamp = cache_fixture.fixture_payload(path, with_metadata=True)
    assert payload["nodes"][0] == original["nodes_export"]["nodes"][0]
    assert path.read_bytes() == before and timestamp == original["snapshot_timestamp"]
    assert len(live) == 222 and len(archives) == 20 and len(descriptor["programs"]) == 240
    assert "U01000" not in {row["core"] for row in descriptor["programs"]}
    assert all(len(row["core"]) == 6 for row in descriptor["programs"])
    assert all(records[0]["parent_id"] == descriptor["container"] for records in archives)


def test_restart_receipt_gap_uses_native_monotonic_not_cross_os_wall_clocks():
    assert clients.receipt_gap_bounds(1000, 1040.25, 0.125) == [40.25, 40.375]
    with pytest.raises(AssertionError, match="QPC"):
        clients.receipt_gap_bounds(1040, 1000, 0.1)


def test_isolated_opencode_constructor_cannot_target_the_live_service(monkeypatch, tmp_path):
    seen = {}
    binary = tmp_path / "opencode-fixture"
    binary.write_bytes(b"fixture, never executed")
    monkeypatch.setenv("OPENCODE_BASE", "http://127.0.0.1:4096")
    monkeypatch.setenv("OPENCODE_PASSWORD", "never-inherit-this")
    monkeypatch.setitem(sys.modules, "oc_client", types.SimpleNamespace())

    def spawn(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        return types.SimpleNamespace(pid=123)

    monkeypatch.setattr(clients.subprocess, "Popen", spawn)
    monkeypatch.setattr(clients, "pid_identity", lambda pid: {"pid": pid, "start_ticks": 1, "pgid": 1, "executable": str(binary)})
    peer = clients.IsolatedOpenCode(str(binary), tmp_path, "http://192.0.2.1:19876/mcp", tmp_path)
    peer.log.close()  # The fake PID is never sent to real cleanup.
    assert seen["env"]["OPENCODE_BASE"] != "http://127.0.0.1:4096"
    assert seen["env"]["OPENCODE_PASSWORD"] == "u01-isolated-never-live"
    config = json.loads((Path(seen["env"]["XDG_CONFIG_HOME"]) / "opencode/opencode.json").read_text())
    assert config["plugins"] == []
    assert config["mcp"]["servers"]["workflowy"]["url"] == "http://192.0.2.1:19876/mcp"


def test_wsl_cleanup_does_not_signal_a_reused_pid(monkeypatch):
    calls = []

    class Process:
        pid = 123
        def poll(self):
            return None
        def send_signal(self, value):
            calls.append(value)

    child = object.__new__(clients.OwnedClient)
    child.process = Process()
    child.identity = {"pid": 123, "start_ticks": 1, "executable": "/old/python"}
    child.stdout, child.stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr(clients, "pid_identity", lambda pid: {"pid": pid, "start_ticks": 2, "executable": "/other/python"})
    with pytest.raises(AssertionError, match="creation identity changed"):
        child.close()
    assert calls == []


@pytest.mark.skipif(os.name == "nt", reason="Linux pidfd/process-group closure")
def test_wsl_failed_observer_cleans_before_ledger_child(tmp_path):
    code = (
        "import os,time; p=os.fork(); "
        "open('child-pid','w').write(str(p)) if p else None; time.sleep(300)"
    )
    with (tmp_path / "stdout.log").open("w") as out:
        owner = subprocess.Popen([sys.executable, "-c", code], cwd=tmp_path, start_new_session=True,
                                 stdout=out, stderr=out)
    identity = clients.pid_identity(owner.pid)
    fd = os.pidfd_open(owner.pid)
    child_identity = None
    try:
        deadline = time.monotonic() + 5
        while not (tmp_path / "child-pid").exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        child = int((tmp_path / "child-pid").read_text())
        child_identity = clients.pid_identity(child)
        clients.signal_owned(identity, signal.SIGTERM)
        assert select.select([fd], [], [], 5)[0]
        rows = clients.cleanup_client_group(identity, tmp_path)
        assert any(row["pid"] == child and row["forced_test_cleanup"] for row in rows)
    finally:
        if not clients.process_exited(fd):
            clients.signal_owned(identity, signal.SIGKILL)
            select.select([fd], [], [], 5)
        try:
            clients.cleanup_client_group(identity, tmp_path)
        finally:
            # Independent rescue of the fault-injection apparatus, even if the
            # owner algorithm under test itself raises. Never hides a red cell.
            if child_identity:
                clients.signal_owned(child_identity, signal.SIGKILL)
            owner.wait(timeout=5)
            os.close(fd)


# @beacon[
#   id=daemon-fixes@test-real-wsl,
#   role=test_windows_daemon_fixes_real_wsl: shared realistic Windows/WSL foundation,
#   slice_labels=nexus-loading-flow,nexus--daemon,mci-harness,
#   kind=ast,
#   comment=Reuses hidden ownership with real WSL adapters catalogs seal and saved data; optionally retains the actual HTTP console for full native mirror replay attribution alongside exact file markers daily-scale output and identity-scoped WSL counters through restart.,
# ]
@pytest.mark.timing
def test_windows_daemon_fixes_real_wsl():
    """Exercise real WSL traffic and optional independent console attribution."""
    native = os.environ.get("NEXUS_RESTART_NATIVE_PYTHON")
    source = os.environ.get("NEXUS_RESTART_SOURCE_ROOT")
    snapshot = os.environ.get("NEXUS_DAEMON_FIXES_SNAPSHOT")
    if not (native and source and snapshot and os.name != "nt" and shutil.which("pwsh.exe")):
        pytest.skip("real WSL lane requires explicit native/source/saved-cache inputs")
    companion = Path(os.environ.get("NEXUS_WSL_COMPANION_ROOT", "/mnt/e/__daniel347x/__Dan_Root/__repos/opencode-companion"))
    python = os.environ.get("NEXUS_WSL_CLIENT_PYTHON", "/mnt/e/__daniel347x/__Dan_Root/__repos/workflowy-nexus-mcp-tools/.venv-wsl/bin/python")
    opencode_binary = os.environ.get("NEXUS_WSL_OPENCODE_BINARY", str(Path.home() / ".opencode/bin/opencode"))
    gateway = subprocess.check_output(["ip", "route", "show", "default"], text=True, timeout=10).split()[2]
    scratch = scratch_root("NEXUS_RESTART_TEST_SCRATCH") / ("wsl-" + uuid4().hex)
    observer = None
    observer_identity = None
    observer_fd = None
    streams = []

    def tick(path):
        nonlocal observer, observer_identity, observer_fd
        ready = path / "wsl-old.json"
        if observer is None and ready.exists():
            # File publication is a small native IPC witness, not readiness by
            # dark port; the real client verifies identity immediately itself.
            try:
                row = json.loads(ready.read_text(encoding="utf-8-sig"))
            except (ValueError, OSError):
                return
            streams.extend(((path / "wsl-observer.stdout.log").open("w"), (path / "wsl-observer.stderr.log").open("w")))
            observer = subprocess.Popen(
                [python, str(Path(clients.__file__).resolve()), "--scenario", "--python", python,
                 "--opencode-binary", opencode_binary,
                 "--companion", str(companion), "--url", row["url"], "--scratch", str(path),
                 "--output", str(path / "wsl-result.json")],
                env=clients.private_environment(row["url"], path / "observer-home"),
                stdin=subprocess.DEVNULL, stdout=streams[0], stderr=streams[1], start_new_session=True,
            )
            observer_fd = os.pidfd_open(observer.pid)
            observer_identity = clients.pid_identity(observer.pid)
            clients.write_json(path / "wsl-observer-owner.json", observer_identity)
        if observer is not None and clients.process_exited(observer_fd) and not (path / "wsl-result.json").exists():
            if os.environ.get("D2_OUTPUT_QUALIFICATION"):
                # Preserve the independent console readback even on a failed
                # injected producer. Let the existing coordinator drain owned
                # work/exit before reporting the observer's red; never kill the
                # console owner first and lose the evidence.
                for name in ("wsl-start-restart", "release-job", "wsl-same-checked", "wsl-complete"):
                    (path / name).write_text("failed observer: ordinary owned cleanup")
            else:
                raise AssertionError(f"real WSL observer failed: {path}")

    try:
        arguments = ["-SourceRoot", source, "-NativePython", native, "-Scratch", windows_path(scratch),
                     "-WslAddress", gateway, "-CacheSnapshot", windows_path(Path(snapshot))]
        if os.environ.get("D2_OUTPUT_CENSUS"):
            arguments.append("-OutputCensus")
        if os.environ.get("D2_OUTPUT_QUALIFICATION"):
            arguments.append("-OutputQualification")
        run_controller(Path(__file__).with_name("windows_restart_real.ps1"), scratch,
                       arguments,
                       budget=600, on_tick=tick)
        assert observer is not None, f"native fixture never exposed its WSL peer: {scratch}"
        assert select.select([observer_fd], [], [], 30)[0], f"WSL observer did not finish: {scratch}"
        assert (scratch / "exit-code.txt").read_text().strip() == "0", f"native restart failed: {scratch}"
        assert (scratch / "wsl-result.json").exists(), f"real WSL observer failed; native console preserved: {scratch}"
        result = json.loads((scratch / "wsl-result.json").read_text())
        native_result = json.loads((scratch / "result.json").read_text(encoding="utf-8-sig"))
        assert native_result["old_exited"] and native_result["old_launchers_exited"]
        assert native_result["accepted_work_completed"] and native_result["same_version_exited"]
        assert len(result["batches"]) == 3 and all(batch["fresh_processes"] == 32 for batch in result["batches"])
        assert all(sample["pending_dead_transports"] == 0 for sample in result["samples"])
        assert "natural_reset_reproduced" in result  # A natural-reset gap is reported, never invented.
        assert result["deliberate_reset_witness"]["counts"]["long_sse_actual_detach"] == 1
        assert len(result["opencode_catalogs"]) == 3 and len(result["seal_commands"]) == 3
        if os.environ.get("D2_OUTPUT_QUALIFICATION"):
            oracle = json.loads((scratch / "output-oracle.json").read_text(encoding="utf-8-sig"))
            assert oracle["attributed"] and oracle["pre_capture_nonblank"] == 0
            assert oracle["accepted_utf16_units"] > 0 and oracle["no_scrollback_overflow"]
            assert oracle["counted_characters"] == oracle["width"] * oracle["height"]
            boundary = json.loads((scratch / f"output-boundary-{oracle['pid']}.json").read_text())
            assert not boundary["server_imported_at_capture"] and not boundary["capture_errors"]
            assert set(boundary["retained_streams"].values()) == {"_WindowsConsoleIO"}
            data = (scratch / "logs" / f"workflowy-mcp-server-{oracle['pid']}.log").read_bytes()
            import re
            indexes = [int(value) for value in re.findall(rb"U02-STRESS-(\d{6})", data)]
            assert indexes == list(range(130000)), "canonical stress records lost duplicated or reordered"
            for marker in ("U02-SERVER-EVENT", "U02-CLIENT-EVENT", "U02-SERVER-WRAPPER", "U02-CLIENT-WRAPPER",
                           "U02-ROOT", "U02-RETAINED-HANDLER", "U02-LAST-RESORT", "U02-UVICORN-ERROR", "/U02-ACCESS",
                           "U02-ASYNCIO", "U02-WARNING", "U02-PYTHON-OUT", "U02-PYTHON-ERR", "U02-DUNDER-OUT", "U02-DUNDER-ERR",
                           "U02-CRT-OUT", "U02-CRT-ERR", "U02-SLOT-OUT", "U02-SLOT-ERR",
                           "U02-THREAD-EXCEPTION", "U02-UNRAISABLE", "U02-FAULT-DUMP-BEGIN", "U02-FAULT-DUMP-END", "U02-AFTER-FILE-WORKER-FAULT"):
                assert data.count(marker.encode()) == 1, marker
            assert data.count(b"U02-INVALID:\xff\x00\xfe\n") == 1
            assert data.count(b"daemon output file worker failure:") == 1
            obsolete = result["output_qualification"][0]["obsolete_initial_stream_attempts"]
            assert len(obsolete) == 4 and all(row["result"] == "native-write-rejected" and row["winerror"] == 1 for row in obsolete)
            assert b"U02-OBSOLETE-" not in data, "obsolete ConsoleIO attempts are NOT captured markers"
            for label in ("SERVER", "CLIENT"):
                for method in ("info", "warning", "error", "debug", "exception"):
                    assert data.count(f"U02-{label}-TYPED-{method}=雪".encode()) == 1
            assert len(result["counter_samples"]) == 6
            assert len({row["value"]["instance_id"] for row in result["counter_samples"]}) == 3
        # Same checkpoints after equal loads; no magic total handle count.
        stable = [sample["handles"] for sample in result["samples"][1:]]
        assert max(stable) - min(stable) <= 4, "quiescent handle growth exceeds the two control-connection pairs"
        print(f"Real WSL/native evidence: {scratch}")
    finally:
        if observer is not None:
            forced = False
            if not clients.process_exited(observer_fd):
                clients.signal_owned(observer_identity, signal.SIGTERM)
                forced = True
                if not select.select([observer_fd], [], [], 10)[0]:
                    clients.signal_owned(observer_identity, signal.SIGKILL)
                    assert select.select([observer_fd], [], [], 5)[0], "owned observer exit unobserved"
            children = clients.cleanup_client_group(observer_identity, scratch)
            observer.wait(timeout=5)
            os.close(observer_fd)
            clients.write_json(scratch / "wsl-observer-cleanup.json", {**observer_identity,
                "exit": observer.returncode, "forced_test_cleanup": forced, "child_cleanup": children, "observed": time.time()})
        for stream in streams:
            stream.close()
