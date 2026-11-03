"""Canonical owner theory; native qualification uses the shared hidden rig."""
from __future__ import annotations

import ast
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import types

import pytest

from workflowy_mcp import daemon_output as output

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def owner_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKFLOWY_LOG_DIR", str(tmp_path / "legacy"))
    monkeypatch.setenv("WORKFLOWY_FILE_LOGGING", "0")
    owners = []

    def make(**kwargs):
        owner = output.OutputOwner(tmp_path / f"canonical-{len(owners)}.bin", **kwargs)
        owners.append(owner)
        return owner

    yield make
    for owner in owners:
        owner.finalize()
        if owner._late_fd is not None:
            os.close(owner._late_fd)


def logger_owners(relative):
    """Compile the actual three module-level owners, not a copied logger mock."""
    path = ROOT / relative
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = {"log_event", "_log", "_ClientLogger"}
    nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
    namespace = {"datetime": datetime, "sys": sys}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


@pytest.mark.parametrize("relative", ["src/workflowy_mcp/server.py", "src/workflowy_mcp/client/api_client_core.py"])
@pytest.mark.parametrize("method,prefix", [("info", ""), ("warning", "WARNING: "), ("error", "ERROR: "),
                                          ("debug", "DEBUG: "), ("exception", "EXCEPTION: ")])
def test_both_typed_loggers_format_arguments_once(relative, method, prefix, owner_factory, monkeypatch):
    owner = owner_factory()
    monkeypatch.setattr(output, "_owner", owner)
    namespace = logger_owners(relative)
    logger = namespace["_ClientLogger"]("CLIENT")
    call = getattr(logger, method)
    call("percent=%s tuple=%s unicode=%s", "done", (1, 2), "雪")
    call("mapping=%(value)s", {"value": "mapped"})
    call("literal=100%")
    call("broken=%d", "not-an-int")
    owner.drain()
    text = Path(owner.path).read_text()
    assert text.count(prefix + "percent=done tuple=(1, 2) unicode=雪") == 1
    assert text.count(prefix + "mapping=mapped") == 1
    assert text.count(prefix + "literal=100%") == 1
    assert text.count("[log format error: TypeError;") == 1


def test_bad_message_string_and_repr_are_diagnostic_not_tool_errors():
    class Bad:
        def __str__(self):
            raise ValueError("str failed")
        def __repr__(self):
            raise ValueError("repr failed")
    assert output.format_message(Bad()) == "<unprintable log message>"
    assert "log format error" in output.format_message("%d", (Bad(),))


def test_both_events_submit_component_and_severity_once(monkeypatch):
    records = []
    class Ingress:
        def submit(self, data, channel, **metadata):
            records.append((data, channel, metadata))
    monkeypatch.setattr(output, "_owner", Ingress())
    for relative, component in (("src/workflowy_mcp/server.py", "SERVER"),
                                ("src/workflowy_mcp/client/api_client_core.py", "CLIENT")):
        logger_owners(relative)["log_event"]("metadata-record", component, severity="WARNING")
    assert len(records) == 2
    assert [item[2]["component"] for item in records] == ["SERVER", "CLIENT"]
    assert all(item[1] == 2 and item[2]["severity"] == "WARNING" and item[0].count(b"metadata-record") == 1 for item in records)
    assert [item[2]["mirror"] for item in records] == [True, False]


def test_file_ingress_never_waits_for_permanently_blocked_full_mirror(owner_factory):
    entered, release = threading.Event(), threading.Event()
    def block(*args):
        entered.set()
        release.wait()
    owner = owner_factory(mirror_capacity=1, mirror_write=block)
    try:
        owner.submit(b"first-mirror\n")
        owner.drain()
        assert entered.wait(2)
        for index in range(1000):
            owner.submit(f"blocked-{index}\n".encode())
        owner.drain()
        data = Path(owner.path).read_bytes()
        assert all(data.count(f"blocked-{index}\n".encode()) == 1 for index in range(1000))
        assert owner._mirror.dropped > 0
        owner.finalize()  # Returns while the one mirror thread is still blocked.
        assert owner._mirror.thread.is_alive()
        assert not owner.file_thread.is_alive() or owner._finalized
        owner.finalize()
    finally:
        release.set()


def test_partial_binary_unicode_multiline_and_long_records_are_exact(owner_factory):
    owner = owner_factory()
    native = b"raw-invalid:\xff\xfe\x00\n"
    text = "partial-雪\nsecond\n" + "x" * 200000 + "-tail"
    owner.stdout_stream.write(text[:5])
    owner.stdout_stream.write(text[5:])
    owner.stdout_stream.buffer.write(native)
    owner.drain()
    assert Path(owner.path).read_bytes() == text.encode() + native
    for stream in (owner.stdout_stream, owner.stderr_stream):
        assert stream.encoding == "utf-8" and stream.errors == "backslashreplace"
        assert not stream.isatty() and stream.writable() and not stream.seekable()
        assert stream.fileno() in (1, 2) and stream.buffer.fileno() == stream.fileno()


def test_library_reconfigure_keeps_canonical_utf8_without_io(owner_factory):
    owner = owner_factory()
    for stream in (owner.stdout_stream, owner.stderr_stream):
        assert stream.reconfigure(encoding="utf-8", errors="replace", newline=None,
                                  line_buffering=True, write_through=True) is None
        stream.write("library-reconfigured-雪-\udcff\n")
        assert stream.encoding == "utf-8" and stream.errors == "backslashreplace"
    owner.drain()
    assert Path(owner.path).read_bytes() == "library-reconfigured-雪-\\udcff\n".encode() * 2


def test_partial_file_writes_retain_the_tail(owner_factory, monkeypatch):
    original = os.write
    calls = []
    def partial(fd, data):
        calls.append(len(data))
        return original(fd, data[:3])
    owner = owner_factory()
    owner._write = lambda fd, data: output._write_all(fd, data, partial)
    owner.submit(b"complete-canonical-tail\n", 1)
    owner.drain()
    assert Path(owner.path).read_bytes() == b"complete-canonical-tail\n"
    assert len(calls) > 1


def test_file_worker_fault_records_traceback_and_resumes_same_thread(owner_factory):
    owner = owner_factory()
    owner.submit(b"before-worker-fault\n", 1)
    owner.drain()
    thread = owner.file_thread
    fd = owner._file_fd
    owner.ingress.put(object())  # Deliberate internal worker failure, not a producer record.
    owner.submit(b"after-worker-fault\n", 1)
    owner.drain()
    assert owner.file_thread is thread and owner._file_fd == fd
    data = Path(owner.path).read_text()
    assert data.count("daemon output file worker failure:") == 1
    assert "TypeError" in data and data.count("after-worker-fault\n") == 1


def test_client_and_stdout_are_file_only_without_filtering_server_payloads(owner_factory, monkeypatch):
    mirrored = []
    owner = owner_factory(mirror_write=lambda channel, data: mirrored.append(data))
    monkeypatch.setattr(output, "_owner", owner)
    output.emit_event("client-error", "CLIENT", severity="ERROR")
    output.emit_event("client-debug-warning", "CLIENT_DEBUG", severity="WARNING")
    owner.stdout_stream.write("stdout-access\n")
    output.emit_event("server payload mentions [CLIENT] and [ap:ABCDEF]", "SERVER")
    owner.stderr_stream.write("[2026-11-03 12:00:00] 🗡️ [CLIENT] partial-client")
    owner.drain()
    deadline = time.monotonic() + 2
    while not mirrored and time.monotonic() < deadline:
        time.sleep(.01)
    data = Path(owner.path).read_text()
    assert all(data.count(marker) == 1 for marker in ("client-error", "client-debug-warning", "stdout-access", "partial-client"))
    display = b"".join(mirrored).decode()
    assert "server payload mentions [CLIENT] and [ap:ABCDEF]" in display
    assert not any(marker in display for marker in ("client-error", "client-debug-warning", "stdout-access", "partial-client"))


def test_file_error_and_unavailable_console_never_refuse_or_wait(owner_factory, tmp_path):
    path = tmp_path / "not-a-directory"
    path.write_text("file blocks parent")
    bad = output.OutputOwner(path / "log.bin", destinations={1: None, 2: None})
    bad.submit(b"file-unavailable\n")
    bad.drain()
    assert bad.file_error is not None
    bad.finalize()
    bad.finalize()


def test_repeated_logging_setup_uses_one_owner_and_no_log_file(owner_factory, monkeypatch, tmp_path):
    from workflowy_mcp.config import setup_logging
    root = logging.getLogger()
    old_handlers, old_level = root.handlers[:], root.level
    owner = owner_factory()
    monkeypatch.setattr(output, "_owner", owner)
    duplicate = tmp_path / "must-not-exist.log"
    monkeypatch.setenv("LOG_FILE", str(duplicate))
    try:
        config = types.SimpleNamespace(log_level="INFO")
        setup_logging(config)
        setup_logging(config)
        assert len(root.handlers) == 1 and root.handlers[0].stream is owner.stderr_stream
        logging.warning("root-warning-once")
        owner.drain()
        text = Path(owner.path).read_text()
        assert text.count("root-warning-once") == 1
        assert text.count("Logging configured at level") == 2
        assert not duplicate.exists()
    finally:
        root.handlers[:], root.level = old_handlers, old_level


@pytest.mark.parametrize("transport,expected", [
    ("http", ["refuse", "capture", "server", "http"]),
    ("stdio", ["refuse", "server", "stdio"]), ("shim", ["shim"])])
def test_main_installs_only_http_before_server_import(transport, expected, monkeypatch):
    from workflowy_mcp import __main__ as entry
    from workflowy_mcp import daemon
    events = []
    app = types.SimpleNamespace(run=lambda **kw: events.append("stdio"))
    class Server(types.ModuleType):
        def __getattr__(self, name):
            if name == "mcp":
                if "server" not in events:
                    events.append("server")
                return app
            raise AttributeError(name)
    monkeypatch.setitem(sys.modules, "workflowy_mcp.server", Server("workflowy_mcp.server"))
    monkeypatch.setitem(sys.modules, "workflowy_mcp.server_bootstrap", types.SimpleNamespace(refuse_wsl_server=lambda *args: events.append("refuse")))
    monkeypatch.setitem(sys.modules, "workflowy_mcp.shim", types.SimpleNamespace(main=lambda: events.append("shim")))
    monkeypatch.setattr(output, "install_daemon_output", lambda: events.append("capture"))
    monkeypatch.setattr(daemon, "run_http_daemon", lambda app: events.append("http"))
    old_stdout = sys.stdout
    entry.main(["--transport", transport])
    assert events == expected and sys.stdout is old_stdout


def test_logger_owners_have_no_independent_print_or_file_open():
    for relative in ("src/workflowy_mcp/server.py", "src/workflowy_mcp/client/api_client_core.py"):
        tree = ast.parse((ROOT / relative).read_text())
        owner = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "log_event")
        assert not any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"open", "print"}
                       for node in ast.walk(owner))


def run_child(tmp_path, code):
    env = os.environ.copy()
    env.update(WORKFLOWY_LOG_DIR=str(tmp_path), WORKFLOWY_FILE_LOGGING="0", PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, "-c", code], capture_output=True, env=env, timeout=20)


@pytest.mark.skipif(os.name == "nt", reason="native subprocesses run only through shared hidden owned fixture")
def test_raw_fds_dunder_binary_warnings_logging_asyncio_and_late_finalization(tmp_path):
    code = '''
import asyncio,logging,os,sys,warnings,threading
from workflowy_mcp.daemon_output import install_daemon_output
owner=install_daemon_output()
assert install_daemon_output() is owner
print("python-out")
print("python-err",file=sys.stderr)
sys.__stdout__.buffer.write(b"dunder-out\\n")
sys.__stderr__.write("dunder-err\\n")
os.write(1,b"native-out\\n")
os.write(2,b"native-err\\n")
logging.basicConfig(stream=sys.stderr,level=logging.INFO)
logging.error("stdlib-record")
orphan=logging.getLogger("capture-orphan");orphan.propagate=False
orphan.warning("last-resort-record")
retained=logging.StreamHandler(sys.stderr)
retained.handle(logging.LogRecord("retained",logging.WARNING,"",1,"retained-record",(),None))
tag="warning-record"
warnings.warn(tag)
async def main():
    asyncio.get_running_loop().call_exception_handler({"message":"asyncio-record"})
asyncio.run(main())
import uvicorn
config=uvicorn.Config("unused:app",log_level="info")
logging.getLogger("uvicorn.error").error("uvicorn-error-record")
logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d',"127.0.0.1","GET","/access-record","1.1",200)
def broken(): raise RuntimeError("thread-record")
t=threading.Thread(target=broken);t.start();t.join()
owner.drain()
owner.finalize()
class Late:
    def __del__(self,write=os.write,stream=sys.stderr):
        stream.write("late-python\\n")
        write(2,b"late-native-row\\n"*10000)
late=Late()
'''
    child = run_child(tmp_path, code)
    assert child.returncode == 0, child.stderr
    paths = list(tmp_path.glob("workflowy-mcp-server-*.log"))
    assert len(paths) == 1
    text = paths[0].read_text()
    for marker in ("python-out", "python-err", "dunder-out", "dunder-err", "native-out", "native-err",
                   "stdlib-record", "last-resort-record", "retained-record", "warning-record", "asyncio-record",
                   "uvicorn-error-record", "/access-record", "thread-record", "late-python"):
        assert text.count(marker) == 1, (marker, text[:2000])
    assert text.count("late-native-row\n") == 10000


@pytest.mark.skipif(os.name == "nt", reason="native subprocesses run only through shared hidden owned fixture")
def test_uncaught_exception_before_run_hooks_is_canonical_and_preserves_exit(tmp_path):
    child = run_child(tmp_path, 'from workflowy_mcp.daemon_output import install_daemon_output; install_daemon_output(); raise RuntimeError("uncaught-record")')
    assert child.returncode == 1
    text = next(tmp_path.glob("workflowy-mcp-server-*.log")).read_text()
    assert text.count("RuntimeError: uncaught-record") == 1
