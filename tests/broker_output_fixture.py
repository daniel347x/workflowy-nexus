"""Owned portable broker processes; no production ports, Windows or live token."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time


_BOOT = '''
import json, os, sys, time
from pathlib import Path
root = Path(sys.argv[1])
root.mkdir(parents=True, exist_ok=True)
Path(root / "custody.json").write_text(json.dumps({
    "pid": os.getpid(), "parent_pid": os.getppid(), "executable": sys.executable,
    "birth_ticks": Path("/proc/self/stat").read_text().split()[21],
    "recorded_at": time.time(), "kind": "Portable Linux broker fixture"}))
from workflowy_mcp import broker
mode = sys.argv[2]
if mode == "crash":
    def token():
        print("Raw token prefix marker")
        raise RuntimeError("Uncaught token failure marker")
    broker.get_or_create_token = token
else:
    import asyncio
    from types import SimpleNamespace
    class Stop:
        async def wait(self):
            (root / "ready").write_text("The real listener bind has won")
            while not (root / "stop").exists():
                await asyncio.sleep(0.01)
    broker.asyncio = SimpleNamespace(Event=Stop, run=asyncio.run)
broker.main()
'''


def _start(root, mode, port, logs):
    env = os.environ.copy()
    for key in ("WORKFLOWY_API_KEY", "WORKFLOWY_NEXUS_CONFIG", "WORKFLOWY_BROKER_TOKEN_FILE",
                "WORKFLOWY_MCP_BEARER", "WORKFLOWY_MCP_HTTP_DIAL_HOST"):
        env.pop(key, None)
    env.update(WORKFLOWY_MCP_TEST_ALLOW_WSL_SERVER="1", WORKFLOWY_BROKER_TOKEN="private-u03-token",
               WORKFLOWY_BROKER_HOST="127.0.0.1", WORKFLOWY_BROKER_PORT=str(port),
               WORKFLOWY_LOG_DIR=str(logs), WORKFLOWY_FILE_LOGGING="1",
               HOME=str(root / "home"), LOCALAPPDATA=str(root / "app"),
               APPDATA=str(root / "app"), XDG_CONFIG_HOME=str(root / "config"),
               XDG_STATE_HOME=str(root / "state"))
    return subprocess.Popen([sys.executable, "-c", _BOOT, str(root), mode], env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, close_fds=True)


def _await_file(path, process):
    deadline = time.monotonic() + 15
    while not path.exists():
        assert process.poll() is None, f"Owned fixture exited before {path.name}: {process.returncode}"
        assert time.monotonic() < deadline, "Portable observer budget expired"
        time.sleep(0.01)


def _collect(process, root, *, failed=False):
    if process.poll() is None and failed:
        # Only this exact still-owned Popen child. This is failed-test cleanup,
        # never a successful natural-exit or daemon-drain witness.
        process.terminate()
    code = process.wait(timeout=15)
    custody = json.loads((root / "custody.json").read_text())
    assert custody["pid"] == process.pid
    custody.update(exit_code=code, failed_test_cleanup=failed)
    destination = os.getenv("U03_TEST_EVIDENCE")
    if destination:
        path = Path(destination) / "portable-processes"
        path.mkdir(parents=True, exist_ok=True)
        (path / f"{root.name}-{process.pid}.json").write_text(json.dumps(custody, indent=2) + "\n")
    return code


def contenders_and_crash(root):
    with socket.socket() as available:
        available.bind(("127.0.0.1", 0))
        port = available.getsockname()[1]
    assert port not in (8765, 8766)
    logs = root / "logs"
    first_root, second_root, crash_root = (root / name for name in ("winner", "loser", "crash"))
    first = _start(first_root, "serve", port, logs)
    second = crash = None
    success = False
    try:
        _await_file(first_root / "ready", first)
        second = _start(second_root, "serve", port, logs)
        assert _collect(second, second_root) == 3
        canonical = logs / "glimpse-broker.log"
        loser = logs / f"workflowy-mcp-server-{second.pid}.log"
        canonical_text = canonical.read_text()
        assert canonical_text.count("Using broker shared-secret token") == 1
        assert "Could not bind" not in canonical_text
        assert loser.read_text().count("Using broker shared-secret token") == 1
        assert loser.read_text().count("Could not bind") == 1
        assert first.poll() is None
        (first_root / "stop").write_text("Let the fixture's normal wait return")
        assert _collect(first, first_root) == 0
        canonical_text = canonical.read_text()  # Include meaningful listener shutdown records.
        crash = _start(crash_root, "crash", port, logs)
        assert _collect(crash, crash_root) == 1
        text = (logs / f"workflowy-mcp-server-{crash.pid}.log").read_text()
        assert text.count("Raw token prefix marker") == 1
        assert text.count("Traceback (most recent call last)") == 1
        assert text.count("RuntimeError: Uncaught token failure marker") == 1
        assert canonical.read_text() == canonical_text
        success = True
    finally:
        for process, child_root in ((first, first_root), (second, second_root), (crash, crash_root)):
            if process is not None and process.poll() is None:
                _collect(process, child_root, failed=not success)
