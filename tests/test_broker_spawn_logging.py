"""Portable broker ownership/diagnostic cells; never native window qualification."""
from __future__ import annotations

import ast
import asyncio
import atexit
from collections import Counter
import ctypes
import inspect
import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from workflowy_mcp import broker, broker_output as output, broker_protocol
from workflowy_mcp import diagnostic_policy as policy


@pytest.fixture
def capture(monkeypatch, tmp_path):
    """Restore every stream/logger/policy field after isolated in-process capture."""
    streams = {name: getattr(sys, name) for name in
               ("stdout", "stderr", "__stdout__", "__stderr__")}
    loggers = [logging.getLogger(), *(item for item in
               logging.Logger.manager.loggerDict.values() if isinstance(item, logging.Logger))]
    states = [(item, item.handlers[:], item.level, item.propagate) for item in loggers]
    monkeypatch.setattr(output, "_owner", None)
    monkeypatch.setattr(policy, "_sink", None)
    monkeypatch.setattr(policy, "_counts", {})
    monkeypatch.setattr(policy, "_sequence", 0)
    monkeypatch.setattr(policy, "_debug_enabled", False)
    monkeypatch.setenv("WORKFLOWY_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("WORKFLOWY_FILE_LOGGING", "1")
    yield SimpleNamespace(start=output.install_broker_output,
                          canonical=Path(broker_protocol.broker_log_file()),
                          failure=Path(broker_protocol.server_log_file()))
    if output._owner is not None:
        output._owner.retire()
        atexit.unregister(output._owner.retire)
    for name, stream in streams.items():
        setattr(sys, name, stream)
    for logger, handlers, level, propagate in states:
        logger.handlers[:] = handlers
        logger.setLevel(level)
        logger.propagate = propagate
    for logger in list(logging.Logger.manager.loggerDict.values()):
        if isinstance(logger, logging.Logger) and logger not in loggers:
            logger.handlers[:] = []
            logger.setLevel(logging.NOTSET)
            logger.propagate = True


def test_spawn_reuses_probe_or_has_no_parent_log_handle(monkeypatch):
    from workflowy_mcp import server

    calls = []
    messages = []
    monkeypatch.setenv("WORKFLOWY_BROKER_PORT", "23451")
    monkeypatch.setattr(broker_protocol, "BROKER_DIAL_HOST", "192.0.2.25")
    monkeypatch.setattr(server, "sys", SimpleNamespace(platform="win32", executable="venv-python"))
    monkeypatch.setattr(server, "log_event", lambda *args: messages.append(args))
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: calls.append((args, kwargs)))

    def probe(address, timeout):
        assert address == ("192.0.2.25", 23451) and timeout == 0.5
        raise OSError("The private peer is absent")

    monkeypatch.setattr(socket, "create_connection", probe)
    monkeypatch.setattr(server, "open", lambda *args, **kwargs: pytest.fail("Parent opened a log"), raising=False)
    asyncio.run(server._ensure_broker_running())
    args, kwargs = calls.pop()
    assert args == (["venv-python", "-m", "workflowy_mcp.broker"],)
    assert kwargs == {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                      "stderr": subprocess.DEVNULL, "creationflags": 0x08000200,
                      "close_fds": True}
    assert "Launched" in messages[-1][0]

    class Listening:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: Listening())
    asyncio.run(server._ensure_broker_running())
    assert calls == []


def test_spawn_failure_remains_best_effort_and_posix_flags_unchanged(monkeypatch):
    from workflowy_mcp import server

    messages = []
    monkeypatch.setattr(server, "sys", SimpleNamespace(platform="linux", executable=sys.executable))
    monkeypatch.setenv("WORKFLOWY_BROKER_PORT", "23452")
    monkeypatch.setattr(server, "log_event", lambda *args: messages.append(args))

    def absent(*args, **kwargs):
        raise OSError("The private peer is absent")

    def failed(*args, **kwargs):
        assert kwargs["creationflags"] == 0
        assert all(kwargs[key] == subprocess.DEVNULL for key in ("stdin", "stdout", "stderr"))
        raise OSError("Spawn failure marker")

    monkeypatch.setattr(socket, "create_connection", absent)
    monkeypatch.setattr(subprocess, "Popen", failed)
    asyncio.run(server._ensure_broker_running())
    assert messages == [("Could not auto-launch GLIMPSE broker: Spawn failure marker", "WS_INIT")]


def test_startup_buffer_winner_retirement_and_raw_python_once(capture):
    owner = capture.start(log_level="INFO")
    broker._log("Operational marker")
    print("Raw stdout marker")
    sys.__stderr__.write("Raw dunder marker\n")
    sys.stdout.buffer.write(b"Raw binary marker\n")
    logging.getLogger("unknown.producer").warning("Unknown warning %s", "marker")
    try:
        raise ValueError("Traceback marker")
    except ValueError:
        logging.getLogger("websockets.server").exception("Library exception marker")
    assert not capture.canonical.exists() and not capture.failure.exists()
    owner.activate(winner=True)
    owner.activate(winner=False)
    owner.retire()
    sys.stderr.write("Late Python marker\n")
    text = capture.canonical.read_text()
    for marker in ("Operational marker", "Raw stdout marker", "Raw dunder marker",
                   "Raw binary marker", "Unknown warning marker", "Library exception marker",
                   "ValueError: Traceback marker", "Late Python marker"):
        assert text.count(marker) == 1
    assert text.count("Traceback (most recent call last)") == 1
    assert not capture.failure.exists()
    snap = owner.snapshot()
    assert snap["route"] == "canonical" and snap["retired"]
    assert snap["appended_bytes"] == len(capture.canonical.read_bytes())
    assert snap["appended_lfs"] == text.count("\n") and snap["write_failures"] == 0
    assert snap["file_observation"] == "unavailable"
    assert policy.output_snapshot()["file_observation"]["status"] == "unavailable"
    assert policy.output_snapshot()["totals"]["seen"] == 3


def test_repeat_install_reconfigure_debug_and_format_failure(capture):
    owner = capture.start(log_level="INFO")
    streams = (sys.stdout, sys.stderr)
    assert capture.start(log_level="INFO") is owner
    assert (sys.stdout, sys.stderr) == streams
    assert len(logging.getLogger().handlers) == 1
    logger = logging.getLogger("unrecognized.library")
    logger.debug("Routine debug marker")
    logger.info("Unknown ordinary marker")
    logger.debug("Malformed %s %s", "argument")
    capture.start(log_level="DEBUG")
    logger.debug("Enabled debug marker")
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace", write_through=True)
    sys.stdout.writelines(["Unicode marker: ", "\u262f\n"])
    sys.stdout.close()
    sys.stdout.write("Still routed after library close\n")
    owner.activate(winner=True)
    text = capture.canonical.read_text()
    assert "Routine debug marker" not in text
    assert "Unknown ordinary marker" in text and "Enabled debug marker" in text
    assert "Malformed" in text and "Unicode marker: \u262f" in text
    assert "Still routed after library close" in text
    snap = policy.output_snapshot()
    assert snap["totals"] == {"seen": 4, "emitted": 3, "debug_muted": 1, "cut": 0}


def test_resolved_config_debug_and_configuration_output_is_captured(capture, monkeypatch):
    from workflowy_mcp import config
    monkeypatch.delenv("LOG_LEVEL", raising=False)

    def resolved():
        print("Configuration diagnostic marker")
        return {"LOG_LEVEL": "DEBUG"}, {}

    monkeypatch.setattr(config, "_CONFIG_CACHE", None)
    monkeypatch.setattr(config, "_discover_raw_config", resolved)
    owner = capture.start()
    logging.debug("Resolved DEBUG marker")
    owner.activate(winner=True)
    assert "Configuration diagnostic marker" in capture.canonical.read_text()
    assert "Resolved DEBUG marker" in capture.canonical.read_text()


def test_unknown_custom_logging_level_reaches_policy_without_a_threshold(capture):
    owner = capture.start(log_level="INFO")
    owner.activate(winner=True)
    logging.getLogger("unknown.custom.producer").log(9, "Unknown custom level marker")
    assert capture.canonical.exists(), "An unknown positive logging level was filtered before policy"
    assert capture.canonical.read_text().count("Unknown custom level marker") == 1
    assert policy.output_snapshot()["totals"] == {
        "seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}


@pytest.mark.parametrize("values,environment,debug", [
    ({}, None, False), ({"log_level": " debug "}, None, True),
    ({"LOG_LEVEL": "DEBUG"}, "INFO", False)])
def test_broker_level_resolution_does_not_require_server_credentials(
        capture, monkeypatch, tmp_path, values, environment, debug):
    from workflowy_mcp import config

    monkeypatch.setattr(config, "_CONFIG_CACHE", None)
    monkeypatch.delenv("WORKFLOWY_API_KEY", raising=False)
    path = tmp_path / "broker-level.json"
    path.write_text(json.dumps(values))
    monkeypatch.setenv("WORKFLOWY_NEXUS_CONFIG", str(path))
    if environment is None:
        monkeypatch.delenv("LOG_LEVEL", raising=False)
    else:
        monkeypatch.setenv("LOG_LEVEL", environment)
    owner = capture.start()
    assert owner.snapshot()["write_failures"] == 0, (
        "Resolving the broker's existing log level must not validate daemon API credentials")
    assert policy.output_snapshot()["debug_enabled"] is debug


def test_broker_reuses_cached_resolved_level_without_reloading(capture, monkeypatch):
    from workflowy_mcp import config

    monkeypatch.setattr(config, "_CONFIG_CACHE", SimpleNamespace(log_level="DEBUG"))
    monkeypatch.setattr(config, "_discover_raw_config",
                        lambda: pytest.fail("An already resolved level was reloaded"))
    owner = capture.start()
    assert owner.snapshot()["write_failures"] == 0
    assert policy.output_snapshot()["debug_enabled"] is True


@pytest.mark.parametrize("fault", ["disabled", "directory", "open", "write", "bind", "config", "handler"])
def test_faults_never_restore_console_or_block_output_owner(capture, monkeypatch, fault):
    from workflowy_mcp import config

    console = []
    class Console:
        def write(self, text):
            console.append(text)

        def flush(self):
            pass

    monkeypatch.setattr(sys, "stderr", Console())
    monkeypatch.setattr(sys, "stdout", Console())

    def failed(*args, **kwargs):
        raise OSError("Injected logging fault")

    if fault == "disabled":
        monkeypatch.setenv("WORKFLOWY_FILE_LOGGING", "0")
    elif fault == "directory":
        monkeypatch.setattr(output, "ensure_log_dir", lambda: None)
    elif fault == "open":
        monkeypatch.setattr(output, "_append", failed)
    elif fault == "write":
        monkeypatch.setattr(output.os, "write", failed)
    elif fault == "bind":
        monkeypatch.setattr(policy, "bind_event_sink", failed)
    elif fault == "handler":
        monkeypatch.setattr(output, "BrokerLogHandler", failed)
    else:
        monkeypatch.setattr(config, "_CONFIG_CACHE", None)
        monkeypatch.setattr(config, "_discover_raw_config", failed)
    owner = capture.start() if fault == "config" else capture.start(log_level="INFO")
    broker._log("Fault-path operational marker")
    print("Fault-path raw marker")
    logging.error("Fault-path logging marker")
    owner.activate(winner=True)
    owner.retire()
    assert console == [] and owner.snapshot()["buffered_chunks"] == 0
    if fault == "disabled":
        assert owner.snapshot()["disabled_chunks"] > 0
        assert not capture.canonical.exists()
    else:
        assert owner.snapshot()["write_failures"] > 0
    if fault in ("bind", "config", "handler"):
        text = capture.canonical.read_text()
        assert text.count("Fault-path operational marker") == 1
        assert text.count("Fault-path logging marker") == 1
        assert "Broker diagnostic initialization failed" in text


def test_run_broker_winner_and_gc_order_use_real_consumer(capture, monkeypatch):
    order = []
    monkeypatch.setattr(broker, "get_or_create_token", lambda: ("private-token", "test"))
    from workflowy_mcp import server_bootstrap
    monkeypatch.setattr(server_bootstrap, "refuse_wsl_server", lambda name: order.append("refusal"))
    real_gc = broker_protocol.gc_logs

    def gc(*, scope):
        assert scope == "broker" and output._owner.route == "startup"
        assert not capture.canonical.exists()
        order.append("gc")
        real_gc(scope=scope)

    class Listener:
        async def __aenter__(self):
            assert not capture.canonical.exists()
            assert output._owner.route == "startup"
            logging.getLogger("websockets.server").error("Pre-bind library error marker")
            order.append("bind")

        async def __aexit__(self, *args):
            order.append("listener closed")

    def serve(handler, host, port, **kwargs):
        assert kwargs == {"max_size": broker._MAX_SIZE_BYTES,
                          "ping_interval": None, "ping_timeout": None}
        return Listener()

    class Stop:
        async def wait(self):
            assert output._owner.route == "canonical"
            order.append("wait")

    monkeypatch.setattr(broker_protocol, "gc_logs", gc)
    monkeypatch.setattr(broker, "websockets", SimpleNamespace(serve=serve))
    monkeypatch.setattr(broker, "asyncio", SimpleNamespace(Event=Stop))
    asyncio.run(broker.run_broker())
    assert order == ["refusal", "gc", "bind", "wait", "listener closed"]
    assert output._owner.retired
    assert "Pre-bind library error marker" in capture.canonical.read_text()
    assert not capture.failure.exists()


@pytest.mark.parametrize("fault,code", [("missing library", 2), ("bind loser", 3),
                                        ("other startup", None)])
def test_failed_starter_prefix_never_activates_canonical(capture, monkeypatch, fault, code):
    monkeypatch.setattr(broker, "get_or_create_token", lambda: ("private-token", "test"))
    if fault == "missing library":
        monkeypatch.setattr(broker, "websockets", None)
    else:
        class Listener:
            async def __aenter__(self):
                print("Raw failure prefix marker")
                logging.error("Startup error marker")
                if fault == "bind loser":
                    raise OSError("Occupied private listener")
                raise RuntimeError("Other startup marker")

            async def __aexit__(self, *args):
                pass

        monkeypatch.setattr(broker, "websockets", SimpleNamespace(serve=lambda *args, **kwargs: Listener()))
    expected = SystemExit if code else RuntimeError
    with pytest.raises(expected) as error:
        asyncio.run(broker.run_broker())
    if code:
        assert error.value.code == code
    assert not capture.canonical.exists()
    assert output._owner.route == "failure" and output._owner.retired
    text = capture.failure.read_text()
    if code == 2:
        assert "FATAL" in text
    else:
        assert text.count("Raw failure prefix marker") == 1
        assert text.count("Startup error marker") == 1
        assert "Using broker shared-secret token" in text


class Messages:
    def __init__(self, messages):
        self.messages = iter(messages)
        self.sent = []
        self.state = SimpleNamespace(name="OPEN")
        self.remote_address = ("private peer", 0)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            value = next(self.messages)
        except StopIteration:
            raise StopAsyncIteration
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, str) else json.dumps(value)

    async def send(self, value):
        self.sent.append(json.loads(value))

    async def close(self):
        self.state.name = "CLOSED"


def test_exact_broker_traffic_site_is_cut_but_same_function_failures_keep(capture):
    owner = capture.start(log_level="INFO")
    hub = broker.Broker(required_token="private-token")
    peer = Messages([{"action": "hello", "role": "browser", "token": "private-token",
                      "connection_id": "private-browser"},
                     {"action": "endpoint_register", "endpoint_id": "ep-a"},
                     {"action": "endpoint_update", "endpoint_id": "ep-a"},
                     "not json", {"action": "set_default_endpoint", "endpoint_id": "missing"},
                     {"action": "unserved-work"}])
    asyncio.run(broker._handle_connection(hub, peer))
    # An unrelated caller can emit identical text; it must not borrow the cut.
    broker._log("Endpoint registered: ep-a (alias=None) on private-browser")
    owner.activate(winner=True)
    text = capture.canonical.read_text()
    assert text.count("Endpoint registered:") == 1
    assert "Browser connection registered" in text
    assert "Dropping non-JSON frame" in text and "Rejected set_default_endpoint" in text
    assert "Dropping browser-initiated work frame" in text
    snap = policy.output_snapshot()
    assert snap["sources"]["workflowy_mcp.broker._handle_connection"][
        "broker.endpoint.registered"] == {"seen": 2, "emitted": 0, "cut": 2, "debug_muted": 0}


def test_auth_primary_promotion_and_real_failures_remain_diagnostic(capture):
    owner = capture.start(log_level="INFO")
    hub = broker.Broker(required_token="private-token")
    rejected = Messages([{"action": "hello", "role": "mcp", "token": "wrong-token"}])
    asyncio.run(broker._handle_connection(hub, rejected))
    assert rejected.sent[0]["accepted"] is False
    assert rejected.state.name == "CLOSED" and not hub.mcp_clients
    first, second = Messages([]), Messages([])
    hub.register_mcp(first, "first")
    hub.register_mcp(second, "second")
    assert hub.primary_mcp_ws() is first
    hub.unregister(first)
    assert hub.primary_mcp_ws() is second
    owner.activate(winner=True)
    text = capture.canonical.read_text()
    assert "Rejecting client" in text and "Primary worker designated" in text
    assert "Primary worker" in text and "second" in text and "disconnected" in text


def test_ws_success_is_counted_without_changing_control_dirty_queue_or_work(capture, monkeypatch):
    from workflowy_mcp import server

    records, kept, effects = [], [], []
    policy.bind_event_sink(records.append)
    monkeypatch.setattr(server, "log_event", lambda *args: kept.append(args))
    monkeypatch.setattr(server, "get_client", lambda: SimpleNamespace(
        _mark_nodes_export_dirty=lambda ids: effects.append(("dirty", ids))))

    class Queue:
        async def put(self, data):
            effects.append(("queue", data))

    async def dispatch(data, ws):
        effects.append(("work", data))

    monkeypatch.setattr(server, "_WsRequestIdDemux", Queue)
    monkeypatch.setattr(server, "_dispatch_ws_work", dispatch)
    dirty = {"action": "notify_node_mutated", "nodes": [{"id": "n-a", "name": "A"}]}
    work = {"action": "carto_list_jobs"}
    reply = {"request_id": "r-a", "result": "Direction A"}
    peer = Messages([{"type": "hello_ack"}, {"action": "ping"}, dirty, work, reply])
    asyncio.run(server.websocket_handler(peer))
    assert peer.sent == [{"action": "pong"}]
    assert effects == [("dirty", ["n-a"]), ("work", work), ("queue", reply)]
    assert records == []
    assert len(kept) == 3  # connection, disconnect, cleanup only
    assert server._ws_connection is None and server._ws_message_queue is None
    snap = policy.output_snapshot()["sources"]["server.websocket_handler"]
    assert {key: row["seen"] for key, row in snap.items()} == {
        "ws.message.received": 2, "ws.pong.sent": 1,
        "ws.dirty.marked": 1, "ws.message.queued": 1}
    assert all(row["cut"] == row["seen"] for row in snap.values())


def test_ws_malformed_dirty_message_and_payload_errors_remain(capture, monkeypatch):
    from workflowy_mcp import server

    kept = []
    policy.bind_event_sink(lambda record: None)
    monkeypatch.setattr(server, "log_event", lambda *args: kept.append(args[0]))

    def fail(*args):
        raise RuntimeError("Dirty failure marker")

    monkeypatch.setattr(server, "get_client", fail)
    payload_error = type("PayloadTooBig", (Exception,), {})("Payload marker")
    peer = Messages(["invalid json", [], {"action": "notify_node_mutated"}, payload_error])
    asyncio.run(server.websocket_handler(peer))
    text = "\n".join(kept)
    for marker in ("Invalid JSON", "WebSocket message error", "Failed to mark", "PayloadTooBig", "cleaned up"):
        assert marker in text
    assert server._last_ws_close_reason["code"] == "payload_too_big"
    assert server._ws_connection is None


class Kernel:
    """Fake kernel only: no Windows library or native command is loaded."""
    def __init__(self, fault=None):
        self.fault = fault
        self.calls = []
        self.payload = b""

    def CreateFileW(self, *args):
        self.calls.append(("open", args))
        return ctypes.c_void_p(-1).value if self.fault == "open" else 101

    def WriteFile(self, handle, data, size, written, overlapped):
        self.calls.append(("write", handle, size, overlapped))
        if self.fault == "write":
            return False
        size = 0 if self.fault == "zero" else min(size, 3)
        self.payload += ctypes.string_at(data, size)
        written._obj.value = size
        return True

    def CloseHandle(self, handle):
        self.calls.append(("close", handle))
        return self.fault != "close"


@pytest.mark.parametrize("fault", [None, "open", "write", "zero", "close"])
def test_windows_backend_append_access_sharing_partial_writes_and_close(fault):
    kernel = Kernel(fault)
    if fault:
        with pytest.raises(OSError):
            output._append_windows("private.log", b"Complete marker\n", kernel=kernel)
    else:
        output._append_windows("private.log", b"Complete marker\n", kernel=kernel)
        assert kernel.payload == b"Complete marker\n"
    assert kernel.calls[0] == ("open", ("private.log", 4, 7, None, 4, 0x80, None))
    assert sum(call[0] == "close" for call in kernel.calls) == (0 if fault == "open" else 1)


def test_real_u08_rollover_while_actual_append_handle_is_open(capture, monkeypatch):
    owner = capture.start(log_level="INFO")
    capture.canonical.write_bytes(b"Existing error marker\n")
    monkeypatch.setenv("WORKFLOWY_BROKER_LOG_MAX_BYTES", "1")
    owner.activate(winner=True)
    opened, release = threading.Event(), threading.Event()
    actual_open = os.open

    def paused(path, flags, *args, **kwargs):
        descriptor = actual_open(path, flags, *args, **kwargs)
        if str(path) == str(capture.canonical):
            opened.set()
            assert release.wait(10), "The portable observer did not release its own writer"
        return descriptor

    monkeypatch.setattr(output.os, "open", paused)
    writer = threading.Thread(target=owner.write, args=(b"In-flight error marker\n",))
    writer.start()
    try:
        assert opened.wait(10)
        broker_protocol.gc_logs(scope="broker")
        assert not capture.canonical.exists()
    finally:
        release.set()
        writer.join(10)
    assert not writer.is_alive()
    owner.write(b"Next canonical error marker\n")
    generations = list(capture.canonical.parent.glob("glimpse-broker.*.log"))
    assert len(generations) == 1
    assert generations[0].read_bytes() == b"Existing error marker\nIn-flight error marker\n"
    assert capture.canonical.read_bytes() == b"Next canonical error marker\n"
    assert owner.snapshot()["write_failures"] == 0


def test_concurrent_append_rollover_has_exact_counts_without_retained_handle(capture, monkeypatch):
    owner = capture.start(log_level="INFO")
    owner.activate(winner=True)
    monkeypatch.setenv("WORKFLOWY_BROKER_LOG_MAX_BYTES", "1")
    start = threading.Barrier(5)

    def produce(number):
        start.wait()
        for index in range(100):
            owner.write(f"Error {number}:{index}\n".encode())

    workers = [threading.Thread(target=produce, args=(number,)) for number in range(4)]
    for worker in workers:
        worker.start()
    start.wait()
    while any(worker.is_alive() for worker in workers):
        broker_protocol.gc_logs(scope="broker")
    for worker in workers:
        worker.join()
    owner.write(b"Final marker\n")
    paths = list(capture.canonical.parent.glob("glimpse-broker*.log"))
    actual = Counter(line for path in paths for line in path.read_bytes().splitlines())
    expected = Counter(f"Error {number}:{index}".encode() for number in range(4) for index in range(100))
    expected[b"Final marker"] = 1
    assert actual == expected
    assert owner.snapshot()["write_failures"] == 0


def test_manual_entry_uncaught_traceback_and_two_real_bind_contenders(tmp_path):
    """Real Linux subprocess/bind seam, not Windows/WSL/native lifetime proof."""
    from broker_output_fixture import contenders_and_crash

    contenders_and_crash(tmp_path)


def test_selected_native_hook_keeps_the_real_broker_connection(monkeypatch, tmp_path):
    import types
    from windows_fixture_hooks import configure
    original = object()
    called = []
    for name in ('D2_NATIVE_WSL', 'D2_OUTPUT_QUALIFICATION', 'D2_SEMANTIC_QUALIFICATION', 'D2_WHOLE_WORK_QUALIFICATION'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('D2_BROKER_QUALIFICATION', '1')
    monkeypatch.setitem(sys.modules, 'windows_broker_qualification', types.SimpleNamespace(
        configure=lambda server, lane: called.append((server, lane))))
    server = types.SimpleNamespace(connect_to_broker=original,
        WorkFlowyClient=type('PrivateClient', (), {}), mcp=types.SimpleNamespace(tool=lambda **kw: lambda fn: fn))
    configure(server, tmp_path)
    assert server.connect_to_broker is original and called == [(server, tmp_path)]


@pytest.mark.parametrize('enabled,argv,expected', [
    (False, ['-m'], False), (True, ['-c'], False),
    (True, ['-m', '--transport', 'http'], False), (True, ['-m'], True)])
def test_native_broker_bootstrap_skips_pristine_setup_imports(monkeypatch, enabled, argv, expected):
    import windows_fixture_runtime as runtime
    monkeypatch.setattr(runtime.sys, 'argv', argv)
    if enabled:
        monkeypatch.setenv('D2_BROKER_QUALIFICATION', '1')
    else:
        monkeypatch.delenv('D2_BROKER_QUALIFICATION', raising=False)
    assert runtime._broker_candidate_command() is expected


def native_broker_model():
    """Detector model only; neither a Windows run nor real process/file evidence."""
    from windows_broker_qualification import PREFILL, PREFILL_COUNT, RACE, NEXT
    launches, finals, failures = [], [], {}
    canonical = b'U03-STARTUP-PREFIX-100\nU03-UNIQUE-WARNING-100\n' + PREFILL * PREFILL_COUNT + RACE + NEXT
    for index, pid in enumerate((100, 101, 102, 103)):
        early = {'pid': pid, 'parent_pid': pid + 100, 'console_oracles': {'no_console': True},
            'std_handles': {name: {'file_type': 2} for name in ('stdin', 'stdout', 'stderr')}}
        launches.append({'argv': ['private-python', '-m', 'workflowy_mcp.broker'],
            'creationflags': 0x08000200, 'close_fds': True,
            'stdio': {name: -3 for name in ('stdin', 'stdout', 'stderr')},
            'parent_positive': {'matches': {'append': [1], 'lifetime': [2]}, 'errors': []},
            'launcher_exclusion': {'matches': {'append': [], 'lifetime': []}, 'errors': []},
            'interpreter_exclusion': {'matches': {'append': [], 'lifetime': []}, 'errors': []},
            'console_host_observations': [{'ntstatus': 0, 'console_host_raw': 0} for _ in range(2)],
            'interpreter': early, 'launcher': {'pid': pid + 100}})
        finals.append({'pid': pid, 'owner': {'route': 'canonical' if index == 0 else 'failure', 'write_failures': 0},
            'gc_calls': [{'scope': 'broker', 'server_imported': False}],
            'console_oracles': {'no_console': True}, 'policy': {'sources': {
                'workflowy_mcp.broker._handle_connection': {'broker.endpoint.registered': {'seen': 2, 'cut': 2, 'emitted': 0}}}}})
        if index:
            failures[str(pid)] = f'U03-STARTUP-PREFIX-{pid}\nU03-UNIQUE-WARNING-{pid}\n'.encode()
    return {'launches': launches, 'finals': finals, 'canonical_bytes': canonical, 'current_bytes': NEXT,
        'failure_bytes': failures,
        'reuse': [{'actual_probe_reused': True, 'websocket_connected': True} for _ in range(3)],
        'manual_starters': [{'manual_fixture_starter': mode, 'exit_code': code}
                            for mode, code in (('loser', 3), ('crash', 1), ('debug-loser', 3))],
        'winner_exit': [{'pid': 100, 'exited': True, 'exit_code': 0}],
        'race': {'opened': {'actual_native_open': True, 'access': 4, 'share': 7},
                 'completed': {'backend_calls': [{'short_native_request_injection': True,
                     'success': True, 'written': 17, 'native_requested': 17} for _ in range(2)]},
                 'caller': [{'function': 'lifespan'}]}}


def test_native_broker_detector_construction():
    from windows_broker_qualification import verify
    assert verify(native_broker_model())['winner_pid'] == 100


@pytest.mark.parametrize('fault', ['console', 'launcher console', 'daemon handle', 'bind ownership', 'module policy',
    'lost byte', 'stale next append', 'reuse', 'forced exit', 'short write', 'helper GC'])
def test_native_broker_detector_rejects_missing_real_facts(fault):
    from windows_broker_qualification import verify, NEXT
    record = native_broker_model()
    if fault == 'console':
        record['launches'][0]['interpreter']['console_oracles']['no_console'] = False
    elif fault == 'launcher console':
        record['launches'][0]['console_host_observations'][0]['console_host_raw'] = 123
    elif fault == 'daemon handle':
        record['launches'][0]['interpreter_exclusion']['matches']['lifetime'] = [99]
    elif fault == 'bind ownership':
        record['finals'][1]['owner']['route'] = 'canonical'
    elif fault == 'module policy':
        record['finals'][0]['policy']['sources']['workflowy_mcp.broker._handle_connection']['broker.endpoint.registered']['emitted'] = 1
    elif fault == 'lost byte':
        record['canonical_bytes'] = record['canonical_bytes'].replace(NEXT, b'')
    elif fault == 'stale next append':
        record['current_bytes'] = b''
    elif fault == 'reuse':
        record['reuse'][1]['actual_probe_reused'] = False
    elif fault == 'forced exit':
        record['winner_exit'][0]['exit_code'] = 1
    elif fault == 'short write':
        record['race']['completed']['backend_calls'][0]['written'] = 0
    elif fault == 'helper GC':
        record['race']['caller'][0]['function'] = 'test_helper'
    with pytest.raises((AssertionError, KeyError)):
        verify(record)
