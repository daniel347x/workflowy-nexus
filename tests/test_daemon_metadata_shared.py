"""The sole metadata reader, with real Windows mapping/process witnesses."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from uuid import uuid4

import pytest

from workflowy_mcp.daemon_identity import InstalledIdentity
from workflowy_mcp.daemon_lifecycle import DaemonLifecycle, SharedDaemonMetadata


def identity():
    return InstalledIdentity("1.0.1", "a" * 40, 10, "git", sys.platform, "fixture", "b" * 32)


def test_metadata_shape_and_controller_transitions():
    async def run():
        exited = []
        controller = DaemonLifecycle(identity=identity(), exit_callback=lambda: exited.append(True))
        initial = controller.metadata()
        assert initial == {
            "protocol": 1, "package_version": "1.0.1", "commit": "a" * 40,
            "commit_time": 10, "identity_kind": "git", "platform": sys.platform,
            "hostname": "fixture", "instance_id": "b" * 32, "phase": "starting",
            "drain_timeout_s": 3600.0, "restart_path": "/mcp/_nexus/restart", "restart_id": None,
        }
        assert controller.metadata() == controller.shared_metadata.metadata()
        assert "phase" not in vars(controller)
        controller.start()
        token = controller.admit_work("fixture")
        status, reply = controller.request_drain({"protocol": 1, "expected_instance_id": "b" * 32})
        assert status == 202
        assert controller.metadata()["phase"] == "draining"
        assert controller.metadata()["restart_id"] == reply["restart_id"]
        controller._fail_attempt(controller._attempt, "drain_timeout")
        assert controller.metadata() == {**initial, "phase": "running"}
        controller._attempt.deadline = 0
        await controller._coordinator
        # The failed attempt's work still exists; completing it is not a timeout effect.
        controller._tokens.remove(token)
        controller._notify()
        status, _ = controller.request_drain({"protocol": 1, "expected_instance_id": "b" * 32})
        assert status == 202
        await controller._coordinator
        assert controller.metadata()["phase"] == "exiting"
        assert exited == [True]
    asyncio.run(run())


def test_scalar_snapshot_is_coherent_and_identity_has_no_length_limit():
    path = "/fixture/" + "long segment/" * 10000
    record = SharedDaemonMetadata({"restart_path": path, "instance_id": "a" * 32}, 3600)
    stop = threading.Event()
    first, second = uuid4().hex, uuid4().hex
    record.set_phase("draining", restart_id=first, drain_timeout_s=3601)
    def write():
        while not stop.is_set():
            record.set_phase("draining", restart_id=first, drain_timeout_s=3601)
            record.set_phase("exiting", restart_id=second, drain_timeout_s=7200)
    worker = threading.Thread(target=write)
    worker.start()
    try:
        for _ in range(2000):
            metadata = record.metadata()
            assert metadata["restart_path"] == path
            assert (metadata["phase"], metadata["restart_id"], metadata["drain_timeout_s"]) in {
                ("draining", first, 3601), ("exiting", second, 7200),
            }
    finally:
        stop.set()
        worker.join()
        record.close()


@pytest.mark.skipif(sys.platform != "win32", reason="real unnamed Win32 mapping and semaphore")
def test_windows_read_capability_and_cross_process_snapshot(tmp_path):
    from workflowy_mcp.daemon_launch import _WindowsAPI
    kernel = _WindowsAPI()
    record = SharedDaemonMetadata({"restart_path": "/mcp/_nexus/restart"}, 3600, shared=True)
    read = kernel.duplicate(record.mapping_handle, inherit=True, access=4)
    lock = kernel.duplicate(record.semaphore_handle, inherit=True)
    result_path = tmp_path / "metadata.json"
    script = """
import json, sys
from workflowy_mcp.daemon_lifecycle import SharedDaemonMetadata
record = SharedDaemonMetadata.from_handles({"restart_path": "/mcp/_nexus/restart"}, int(sys.argv[1]), int(sys.argv[2]))
try:
    record.set_phase("running", restart_id=None, drain_timeout_s=3600)
except TypeError:
    pass
else:
    raise AssertionError("a public reader wrote the record")
from pathlib import Path
Path(sys.argv[3]).write_text(json.dumps(record.metadata()), encoding="utf-8")
record.close()
"""
    startup = subprocess.STARTUPINFO()
    startup.lpAttributeList = {"handle_list": [read, lock]}
    restart = uuid4().hex
    record.set_phase("draining", restart_id=restart, drain_timeout_s=7200)
    try:
        child = subprocess.Popen(
            [sys.executable, "-c", script, str(read), str(lock), str(result_path)],
            startupinfo=startup, close_fds=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        _, error = child.communicate(timeout=60)
        assert child.returncode == 0, error.decode(errors="replace")
        assert json.loads(result_path.read_text(encoding="utf-8")) == record.metadata()
        assert not os.get_handle_inheritable(record.mapping_handle)
        assert not os.get_handle_inheritable(record.semaphore_handle)
    finally:
        kernel.close(read)
        kernel.close(lock)
        record.close()
