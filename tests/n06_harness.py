"""N06a isolated real-process entries; only external Workflowy/broker work is fake.

Faults are fixture arguments, never production environment settings. The
optional N06_TEST_MUTATION variable is consumed only by these tests to obtain
explicit red sensitivity receipts; it has no production reader.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from coherence_harness import launch_subprocess, run_subprocess, touch, wait_for_file

WAIT = 120
SETUP_WAIT = 300
FAKE_KEY = "n06-fake-account-a"
FAKE_URL = "https://n06.invalid/api/v1"
BUSY = "FATAL: another Workflowy full server already holds '{path}'. This process will not serve. Use workflowy-mcp-shim or connect to the existing daemon."
UNAVAILABLE = "FATAL: cannot acquire the Workflowy writer guard at '{path}' ({kind}). This process will not serve. Check access to this configured jobs directory; do not delete writer.lock."
WSL = "FATAL: the Workflowy {component} must not run inside WSL. Run the daemon and broker on Windows; use workflowy-mcp-shim or an HTTP client from WSL."
OVERRIDE = "WARNING: WORKFLOWY_MCP_TEST_ALLOW_WSL_SERVER=1 skips only the WSL refusal for tests; the writer guard remains mandatory."
PROBE_WARNING = "WARNING: WSL kernel identity is unavailable; allowing startup rather than refusing an ordinary Linux host."


def ephemeral_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert port not in (8765, 8766)
    return port


@dataclass
class Scenario:
    root: Path
    env: dict[str, str]
    processes: dict[str, subprocess.Popen[str]] = field(default_factory=dict)

    @classmethod
    def create(cls) -> Scenario:
        root = Path(os.environ["WORKFLOWY_MCP_TEST_RUNTIME_DIR"]) / "n06" / uuid.uuid4().hex
        root.mkdir(parents=True)
        config = root / "fake.config.json"
        config.write_text(json.dumps({"schemaVersion": 1, "paths": {"cartographerJobsDir": str(root / "configured-jobs")}}), encoding="utf-8")
        env = {
            "WORKFLOWY_MCP_TEST_RUNTIME_DIR": str(root / "runtime"),
            "WORKFLOWY_NEXUS_CONFIG": str(config),
            "WORKFLOWY_API_KEY": FAKE_KEY,
            "WORKFLOWY_API_URL": FAKE_URL,
            "WORKFLOWY_BROKER_TOKEN": "n06-fake-broker-token",
            "WORKFLOWY_BROKER_TOKEN_FILE": str(root / "never-read-token"),
            "WORKFLOWY_BROKER_HOST": "127.0.0.1",
            "WORKFLOWY_BROKER_PORT": str(ephemeral_port()),
            "WORKFLOWY_MCP_HTTP_HOST": "127.0.0.1",
            "WORKFLOWY_MCP_HTTP_PORT": str(ephemeral_port()),
            "WORKFLOWY_MCP_HTTP_PATH": "/mcp",
            "WORKFLOWY_MCP_HTTP_STATELESS": "1",
            "WORKFLOWY_MCP_HTTP_DIAL_HOST": "127.0.0.1",
            "WORKFLOWY_MCP_PROFILE": "consolidated",
            "WORKFLOWY_MCP_TEST_ALLOW_WSL_SERVER": "1",
            "WORKFLOWY_FILE_LOGGING": "0",
            "WORKFLOWY_LOG_DIR": str(root / "logs"),
            "HOME": str(root / "home"),
            "USERPROFILE": str(root / "home"),
            "LOCALAPPDATA": str(root / "local"),
            "APPDATA": str(root / "appdata"),
            "XDG_STATE_HOME": str(root / "state"),
        }
        # Replace any inherited config/path overrides, without reading them.
        env["CARTOGRAPHER_JOBS_DIR"] = str(root / "configured-jobs")
        return cls(root, env)

    def lane(self, name: str) -> Path:
        path = self.root / name
        path.mkdir(exist_ok=True)
        return path

    def environment(self, **updates: str) -> dict[str, str]:
        return {**self.env, **updates}

    def start(self, name: str, entry: str = "http", *, fault: str = "", **updates: str) -> subprocess.Popen[str]:
        fault = fault or os.environ.get("N06_TEST_MUTATION", "")
        process = launch_subprocess(CHILD, str(self.lane(name)), entry, fault, env=self.environment(**updates))
        drain_output(process)
        self.processes[name] = process
        return process

    def run(self, name: str, entry: str = "http", *, fault: str = "", **updates: str) -> subprocess.CompletedProcess[str]:
        fault = fault or os.environ.get("N06_TEST_MUTATION", "")
        return run_subprocess(CHILD, str(self.lane(name)), entry, fault, env=self.environment(**updates), timeout=SETUP_WAIT)

    def ready(self, name: str) -> None:
        deadline = time.monotonic() + SETUP_WAIT
        marker = self.lane(name) / "ready"
        while not marker.exists():
            process = self.processes.get(name)
            if process is not None and process.poll() is not None:
                result = collect(process)
                raise AssertionError(f"entry exited {result.returncode} before ready: {result.stderr}")
            assert time.monotonic() < deadline, self.events(name)
            time.sleep(0.02)

    def events(self, name: str) -> list[str]:
        path = self.lane(name) / "events"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def release(self, name: str) -> None:
        touch(self.lane(name) / "release")

    def outcome(self, name: str, process: subprocess.Popen[str]) -> subprocess.CompletedProcess[str]:
        """Observe exit OR forbidden readiness, without waiting for a live loser."""
        deadline = time.monotonic() + SETUP_WAIT
        while process.poll() is None:
            if (self.lane(name) / "ready").exists():
                raise AssertionError(f"contender served: {self.events(name)}")
            if time.monotonic() >= deadline:
                raise AssertionError(f"entry did not exit or serve: {self.events(name)}")
            time.sleep(0.02)
        return collect(process)


def drain_output(process: subprocess.Popen[str]) -> None:
    """Drain both pipes while alive: Windows pipes can fill before an exit marker."""
    captured = [[], []]
    threads = []
    for stream, chunks in zip((process.stdout, process.stderr), captured):
        def read(stream=stream, chunks=chunks):
            try:
                chunks.append(stream.read())
            finally:
                stream.close()
        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        threads.append(thread)
    process._n06_output = captured, threads


def collect(process: subprocess.Popen[str], *, timeout: int = SETUP_WAIT) -> subprocess.CompletedProcess[str]:
    if hasattr(process, "_n06_output"):
        process.wait(timeout=timeout)
        captured, threads = process._n06_output
        for thread in threads:
            thread.join(timeout=timeout)
            assert not thread.is_alive(), "test-child output pipe did not close"
        stdout, stderr = ("".join(chunks) for chunks in captured)
    else:
        stdout, stderr = process.communicate(timeout=timeout)
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def cleanup(process: subprocess.Popen[str]) -> None:
    """Harness-only cleanup of our own test child, never a production restart."""
    if process.poll() is None:
        process.terminate()
    try:
        collect(process, timeout=WAIT)
    except subprocess.TimeoutExpired:
        process.kill()
        collect(process, timeout=WAIT)


# Executed only by the suite, with fake credentials and private runtime/home.
CHILD = r'''
import asyncio, ast, io, json, os, runpy, subprocess, sys, time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
lane, entry, fault = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
def record(event):
    with (lane / "events").open("a", encoding="utf-8") as stream:
        stream.write(event + "\n")
def ready():
    (lane / "ready").write_text("ready", encoding="utf-8")
async def released():
    deadline = time.monotonic() + 300
    while not (lane / "release").exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("test release barrier timed out")
        await asyncio.sleep(0.02)
from workflowy_mcp import server_bootstrap as bootstrap
original_refusal = bootstrap.refuse_wsl_server
def checked_refusal(component):
    record("wsl-check")
    return original_refusal(component)
bootstrap.refuse_wsl_server = checked_refusal
if fault == "predicate_false":
    bootstrap.is_wsl = lambda **kw: False
elif fault == "predicate_not_windows":
    bootstrap.is_wsl = lambda **kw: sys.platform != "win32"
elif entry.startswith("wsl-") or fault == "model_wsl":
    # Kernel injection models WSL even in the native-Windows test run.
    bootstrap.is_wsl = lambda **kw: True

if entry in ("wsl-cli-http", "wsl-cli-stdio", "wsl-package"):
    # No server import: a broken early refusal is caught by the import oracle.
    import importlib.abc
    class ForbidServer(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path, target=None):
            if fullname == "workflowy_mcp.server":
                record("forbidden-server-import")
                raise RuntimeError("WSL reached heavy server import")
    sys.meta_path.insert(0, ForbidServer())
    if entry == "wsl-package":
        sys.argv = ["workflowy_mcp", "--transport", "http"]
        runpy.run_module("workflowy_mcp", run_name="__main__")
    else:
        from workflowy_mcp.__main__ import main
        main(["--transport", entry.rsplit("-", 1)[1]])
    raise RuntimeError("WSL full entry returned")

if entry in ("wsl-broker", "wsl-broker-main", "wsl-broker-module"):
    from workflowy_mcp import broker
    def forbidden(*args, **kwargs):
        record("forbidden-broker-startup")
        raise RuntimeError("WSL reached broker side effect")
    broker.get_or_create_token = forbidden
    broker.ensure_log_dir = forbidden
    broker._log = forbidden
    if broker.websockets is not None:
        broker.websockets.serve = forbidden
    if entry == "wsl-broker":
        asyncio.run(broker.run_broker())
    elif entry == "wsl-broker-main":
        broker.main()
    else:
        # Exercise the actual module entry block in its real namespace.
        source = ast.parse(Path(broker.__file__).read_text(encoding="utf-8"))
        code = ast.Module(body=[source.body[-1]], type_ignores=[])
        namespace = dict(vars(broker), __name__="__main__")
        exec(compile(code, broker.__file__, "exec"), namespace)
    raise RuntimeError("WSL broker returned")

held_acquire = bootstrap.acquire_single_writer_guard
def acquiring(config):
    if fault in ("no_lock", "override_around_guard") and (
        fault == "no_lock" or os.environ.get(bootstrap.TEST_ALLOW_WSL_ENV) == "1"
    ):
        record("fault-no-lock")
        return SimpleNamespace(path="no-lock")
    held = held_acquire(config)
    record("guard")
    (lane / "lock-path").write_text(str(held.path), encoding="utf-8")
    if fault == "early_release":
        held.release()
        record("fault-release")
    return held
bootstrap.acquire_single_writer_guard = acquiring

http_server = None
stdin_writer = None
import fastmcp
fastmcp.settings.show_server_banner = False
from fastmcp.server.mixins import transport as framework_transport
real_stdio = framework_transport.stdio_server
@asynccontextmanager
async def stdio(*args, **kwargs):
    # Observe the real SDK stream entry, not merely the earlier lifespan yield.
    # No stream adapter or transport authority is replaced.
    async with real_stdio(*args, **kwargs) as streams:
        record("service")
        ready()
        yield streams
framework_transport.stdio_server = stdio
import uvicorn
real_startup = uvicorn.Server.startup
async def startup(self, *args, **kwargs):
    global http_server
    http_server = self
    record("bind")
    await real_startup(self, *args, **kwargs)
    if self.started:
        record("service")
        ready()
uvicorn.Server.startup = startup

def install(namespace):
    from workflowy_mcp import broker_protocol
    broker_protocol.gc_logs = lambda: None
    original_config = namespace["get_server_config"]
    def config(**kw):
        record("config")
        return original_config(**kw)
    namespace["get_server_config"] = config
    namespace["setup_logging"] = lambda config: record("log")
    class FakeClient:
        def __init__(self, config, **kw):
            record("client")
            self.config = config
        async def close(self):
            record("client-close")
    namespace["WorkFlowyClient"] = FakeClient
    async def sweep(*args, **kwargs):
        record("recovery")
    namespace["_sweep_carto_governance"] = sweep
    async def broker():
        record("broker")
        await asyncio.Event().wait()
    namespace["connect_to_broker"] = broker
    async def watcher():
        await released()
        if (lane / "crash").exists():
            os._exit(73)
        if http_server is not None:
            http_server.should_exit = True
        elif stdin_writer is not None:
            os.close(stdin_writer)
    namespace["_carto_jobs_watcher_loop"] = watcher
    original = namespace["lifespan"]
    @asynccontextmanager
    async def recorded(app):
        async with original(app):
            record("lifespan-ready")
            if entry in ("imported", "post-teardown"):
                record("service")
                ready()
            yield
        record("lifespan-exit")
    namespace["mcp"]._lifespan = recorded

if entry in ("direct", "wsl-direct"):
    # Run the real direct-module entry. Hook only after definitions/registration
    # have executed, before its module guard; external seams alone are replaced.
    import importlib.util
    target = importlib.util.find_spec("workflowy_mcp.server").origin
    source = ast.parse(Path(target).read_text(encoding="utf-8"))
    guard_line = source.body[-1].lineno
    def trace(frame, event, arg):
        if event == "line" and frame.f_code.co_filename == target and frame.f_lineno == guard_line:
            install(frame.f_globals)
            sys.settrace(None)
            return None
        return trace
    sys.settrace(trace)
else:
    from workflowy_mcp import server
    install(vars(server))

if entry in ("stdio", "package-stdio", "direct"):
    reader, stdin_writer = os.pipe()
    sys.stdin = io.TextIOWrapper(os.fdopen(reader, "rb", buffering=0), encoding="utf-8")
if entry in ("direct", "wsl-direct"):
    runpy.run_module("workflowy_mcp.server", run_name="__main__")
elif entry == "wsl-imported":
    async def run():
        async with server.mcp._lifespan_manager():
            raise RuntimeError("WSL imported app served")
    asyncio.run(run())
elif entry in ("imported", "post-teardown"):
    async def run():
        async with server.mcp._lifespan_manager():
            await released()
        if entry == "post-teardown":
            (lane / "after-teardown").write_text("still alive", encoding="utf-8")
            deadline = time.monotonic() + 300
            while not (lane / "exit").exists():
                if time.monotonic() >= deadline:
                    raise RuntimeError("test exit barrier timed out")
                await asyncio.sleep(0.02)
    asyncio.run(run())
elif entry == "daemon":
    from workflowy_mcp.daemon import run_http_daemon
    run_http_daemon(server.mcp)
elif entry.startswith("package-"):
    sys.argv = ["workflowy_mcp", "--transport", entry.split("-", 1)[1]]
    runpy.run_module("workflowy_mcp", run_name="__main__")
else:
    from workflowy_mcp.__main__ import main
    main(["--transport", entry])
record("returned")
'''
