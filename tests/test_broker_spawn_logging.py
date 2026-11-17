"""Portable broker ownership/diagnostic cells; never native window qualification."""
from __future__ import annotations

import ast
import asyncio
import atexit
from collections import Counter
import ctypes
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import socket
import subprocess
import sys
import threading
import time
import types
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
                     {"action": "endpoint_register", "endpoint_id": "ep-a", "tab_marker": "first"},
                     {"action": "endpoint_update", "endpoint_id": "ep-a", "tab_marker": "first"},
                     {"action": "endpoint_register", "endpoint_id": "ep-a", "tab_marker": "cloned"},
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
    assert text.count("Endpoint id collision") == 1
    assert sum(message.get("type") == "endpoint_collision" for message in peer.sent) == 1
    snap = policy.output_snapshot()
    assert snap["sources"]["workflowy_mcp.broker._handle_connection"][
        "broker.endpoint.registered"] == {"seen": 2, "emitted": 0, "cut": 2, "debug_muted": 0}
    # asyncio.run also creates a loop after capture starts: its genuine DEBUG
    # selector record is one distinct muted policy event, not a broker call.
    assert snap["sources"]["asyncio.__init__"]["unattributed"] == {
        "seen": 1, "emitted": 0, "cut": 0, "debug_muted": 1}
    assert snap["totals"] == {"seen": 10, "emitted": 7, "cut": 2, "debug_muted": 1}
    assert owner.snapshot()["records"] == 7
    assert owner.snapshot()["appended_lfs"] == text.count("\n") == 7


@pytest.mark.parametrize("module_name", ["__main__", "workflowy_mcp.broker"])
@pytest.mark.parametrize("copy_kind", ["same code", "compiled copy", "foreign file"])
def test_copied_handler_and_origin_metadata_are_not_authored_ownership(
        capture, tmp_path, module_name, copy_kind):
    """Copied code / globals / spec / filename cannot borrow a known site's cut."""
    owner = capture.start(log_level="INFO")
    code = broker._handle_connection.__code__
    if copy_kind != "same code":
        source = Path(broker.__file__).read_text(encoding="utf-8")
        filename = broker.__file__
        if copy_kind == "foreign file":
            path = tmp_path / "copied_broker.py"
            path.write_text(source, encoding="utf-8")
            filename = str(path)
        code = next(item for item in compile(source, filename, "exec", dont_inherit=True).co_consts
                    if isinstance(item, types.CodeType) and item.co_qualname == "_handle_connection")
    copied_globals = dict(vars(broker), __name__=module_name)
    copied = types.FunctionType(code, copied_globals)
    copied_globals["_handle_connection"] = copied
    peer = Messages([{"action": "hello", "role": "browser", "token": "private-token",
                      "connection_id": "copied-browser"},
                     {"action": "endpoint_register", "endpoint_id": "copied-ep"},
                     {"action": "endpoint_update", "endpoint_id": "copied-ep"}])
    output._routine_offsets.cache_clear()
    try:
        assert output._routine_offsets(broker._handle_connection.__code__), (
            "Warm real source geometry must not become authority for a copied producer")
        asyncio.run(copied(broker.Broker(required_token="private-token"), peer))
    finally:
        output._routine_offsets.cache_clear()
    owner.activate(winner=True)
    assert capture.canonical.read_text().count("Endpoint registered:") == 2
    snap = policy.output_snapshot()
    assert snap["sources"]["asyncio.__init__"]["unattributed"] == {
        "seen": 1, "emitted": 0, "cut": 0, "debug_muted": 1}
    assert snap["totals"] == {"seen": 5, "emitted": 4, "cut": 0, "debug_muted": 1}
    assert snap["sources"][f"{module_name}._handle_connection"]["unattributed"]["seen"] == 3
    assert all("broker.endpoint.registered" not in templates
               for templates in snap["sources"].values())


@pytest.mark.parametrize("fault", ["unavailable", "mismatched", "wrong qualified owner",
                                   "missing spec", "foreign origin", "foreign module binding"])
def test_unverified_handler_source_or_owner_keeps(capture, monkeypatch, fault):
    owner = capture.start(log_level="INFO")
    handler = broker._handle_connection
    peer = Messages([{"action": "hello", "role": "browser", "token": "private-token"},
                     {"action": "endpoint_register", "endpoint_id": "unverified-ep"},
                     {"action": "endpoint_update", "endpoint_id": "unverified-ep"}])
    read_text = Path.read_text

    def source(path, *args, **kwargs):
        if path.resolve() == Path(broker.__file__).resolve():
            if fault == "unavailable":
                raise OSError("Test-only source unavailability")
            return read_text(path, *args, **kwargs).replace(
                '"Dropping non-JSON frame."', '"Changed source diagnostic."')
        return read_text(path, *args, **kwargs)

    output._routine_offsets.cache_clear()
    try:
        with monkeypatch.context() as patch:
            if fault in {"unavailable", "mismatched"}:
                patch.setattr(Path, "read_text", source)
            elif fault == "wrong qualified owner":
                handler = types.FunctionType(handler.__code__.replace(
                    co_qualname="Unknown._handle_connection"), vars(broker))
            elif fault == "missing spec":
                patch.setattr(broker, "__spec__", None)
            elif fault == "foreign origin":
                patch.setattr(broker, "__spec__", SimpleNamespace(
                    name="workflowy_mcp.broker", origin=__file__))
            else:
                patch.setitem(sys.modules, "workflowy_mcp.broker", types.ModuleType("foreign"))
            asyncio.run(handler(broker.Broker(required_token="private-token"), peer))
    finally:
        output._routine_offsets.cache_clear()
    owner.activate(winner=True)
    assert capture.canonical.read_text().count("Endpoint registered:") == 2
    snap = policy.output_snapshot()
    assert snap["sources"]["asyncio.__init__"]["unattributed"] == {
        "seen": 1, "emitted": 0, "cut": 0, "debug_muted": 1}
    assert snap["totals"] == {"seen": 5, "emitted": 4, "cut": 0, "debug_muted": 1}


_MODULE_ENTRY_BOOT = '''
import json, os, sys, time
from pathlib import Path
root = Path(os.environ["U03_ENTRY_ROOT"])
root.mkdir(parents=True, exist_ok=True)
(root / "custody.json").write_text(json.dumps({
    "pid": os.getpid(), "parent_pid": os.getppid(), "executable": sys.executable,
    "birth_ticks": Path("/proc/self/stat").read_text().split()[21],
    "recorded_at": time.time(), "project_loaded": "workflowy_mcp.broker" in sys.modules,
    "kind": "Portable Linux actual-entry process with in-memory protocol peers"}))
import asyncio, hashlib, platform
from types import SimpleNamespace
real_run = asyncio.run

class Peer:
    def __init__(self):
        self.messages = iter([
            {"action": "hello", "role": "browser", "token": "private-u03-entry-token",
             "connection_id": "entry-browser", "protocol": "unknown-test-protocol"},
            {"action": "endpoint_register", "endpoint_id": "entry-ep", "tab_marker": "first"},
            {"action": "endpoint_update", "endpoint_id": "entry-ep", "tab_marker": "first"},
            {"action": "endpoint_register", "endpoint_id": "entry-ep", "tab_marker": "cloned"},
            "not json", {"action": "set_default_endpoint", "endpoint_id": "missing"},
            {"action": "unserved-work"}])
        self.state = SimpleNamespace(name="OPEN")
        self.remote_address = ("in-memory private peer", 0)
        self.sent = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            message = next(self.messages)
        except StopIteration:
            raise StopAsyncIteration
        return message if isinstance(message, str) else json.dumps(message)

    async def send(self, message):
        self.sent.append(json.loads(message))

    async def close(self):
        self.state.name = "CLOSED"

class Stop:
    async def wait(self):
        return  # Ordinary fixture completion, not cancellation or a signal.

def run(coroutine, *args, **kwargs):
    namespace = coroutine.cr_frame.f_globals
    expected = os.environ["U03_ENTRY_NAME"]
    assert namespace["__name__"] == expected
    assert namespace["__spec__"].name == "workflowy_mcp.broker"
    assert sys.modules[expected].__dict__ is namespace
    authored = namespace["_handle_connection"]
    peer = Peer()

    class Listener:
        async def __aenter__(self):
            await self.handler(peer)

        async def __aexit__(self, *args):
            pass

    def serve(handler, host, port, **kwargs):
        assert host == "127.0.0.1" and port == 23457
        listener = Listener()
        listener.handler = handler
        return listener

    namespace["websockets"] = SimpleNamespace(serve=serve)
    namespace["asyncio"] = SimpleNamespace(**dict(vars(asyncio), Event=Stop))
    try:
        return real_run(coroutine, *args, **kwargs)
    finally:
        from workflowy_mcp import broker_output, diagnostic_policy
        assert namespace["_handle_connection"] is authored
        result = {"entry_name": namespace["__name__"], "spec_name": namespace["__spec__"].name,
                  "spec_origin": namespace["__spec__"].origin,
                  "handler_filename": authored.__code__.co_filename,
                  "handler_qualname": authored.__qualname__, "python": platform.python_version(),
                  "broker_sha256": hashlib.sha256(Path(namespace["__file__"]).read_bytes()).hexdigest(),
                  "output_sha256": hashlib.sha256(Path(broker_output.__file__).read_bytes()).hexdigest(),
                  "policy": diagnostic_policy.output_snapshot(), "owner": broker_output._owner.snapshot(),
                  "sent": peer.sent, "fixture_completion": "ordinary wait return",
                  "network": "none; in-memory peers and test-only listener"}
        (root / "result.json").write_text(json.dumps(result, indent=2) + "\\n")

asyncio.run = run
'''


@pytest.mark.skipif(sys.platform != "linux", reason="Portable Linux process proof, not native qualification")
@pytest.mark.parametrize("entry", ["imported", "module"])
def test_actual_broker_entry_attribution_and_counter_parity(tmp_path, entry):
    """Run real -m separately from import; only listener / completion are fixtures."""
    root = tmp_path / entry
    boot = root / "boot"
    boot.mkdir(parents=True)
    (boot / "sitecustomize.py").write_text(_MODULE_ENTRY_BOOT, encoding="utf-8")
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("WORKFLOWY_", "NEXUS_", "U03_"))}
    for key, directory in {"HOME": "home", "USERPROFILE": "home", "APPDATA": "app",
                           "LOCALAPPDATA": "local", "XDG_CONFIG_HOME": "config",
                           "XDG_DATA_HOME": "data", "XDG_STATE_HOME": "state",
                           "XDG_CACHE_HOME": "cache", "TMPDIR": "tmp"}.items():
        path = root / directory
        path.mkdir(exist_ok=True)
        env[key] = str(path)
    env.update(PYTHONPATH=os.pathsep.join((str(boot), str(Path(broker.__file__).parents[1]))),
               PYTHONDONTWRITEBYTECODE="1", WORKFLOWY_MCP_TEST_ALLOW_WSL_SERVER="1",
               WORKFLOWY_MCP_TEST_RUNTIME_DIR=str(root / "runtime"),
               WORKFLOWY_BROKER_TOKEN="private-u03-entry-token", WORKFLOWY_BROKER_HOST="127.0.0.1",
               WORKFLOWY_BROKER_PORT="23457", WORKFLOWY_LOG_DIR=str(root / "logs"),
               WORKFLOWY_FILE_LOGGING="1", LOG_LEVEL="INFO", U03_ENTRY_ROOT=str(root),
               U03_ENTRY_NAME="__main__" if entry == "module" else "workflowy_mcp.broker")
    command = ([sys.executable, "-m", "workflowy_mcp.broker"] if entry == "module" else
               [sys.executable, "-c", "from workflowy_mcp.broker import main; main()"])
    process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True)
    failed_cleanup = False
    try:
        stdout, stderr = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            failed_cleanup = True
            process.terminate()  # Exact owned child, failed-test cleanup only.
            process.communicate(timeout=10)
    custody = json.loads((root / "custody.json").read_text())
    assert custody["pid"] == process.pid and not custody["project_loaded"]
    assert process.returncode == 0, (stdout, stderr)
    result = json.loads((root / "result.json").read_text())
    text = (root / "logs/glimpse-broker.log").read_text(encoding="utf-8")
    evidence = {"command": command, "custody": custody, "exit_code": process.returncode,
                "failed_test_cleanup": failed_cleanup, "result": result,
                "stdout": stdout.decode("utf-8", "replace"), "stderr": stderr.decode("utf-8", "replace"),
                "canonical": text, "boot_sha256": hashlib.sha256(_MODULE_ENTRY_BOOT.encode()).hexdigest()}
    destination = os.getenv("U03_TEST_EVIDENCE")
    if destination:
        path = Path(destination) / f"actual-entry-{entry}-{process.pid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    assert result["entry_name"] == env["U03_ENTRY_NAME"]
    assert result["spec_name"] == "workflowy_mcp.broker"
    assert Path(result["spec_origin"]).resolve() == Path(broker.__file__).resolve()
    assert result["broker_sha256"] == hashlib.sha256(Path(broker.__file__).read_bytes()).hexdigest()
    assert result["output_sha256"] == hashlib.sha256(Path(output.__file__).read_bytes()).hexdigest()
    assert result["handler_qualname"] == "_handle_connection"
    assert "Endpoint registered:" not in text
    for marker in ("WARNING: peer protocol", "Browser connection registered", "Dropping non-JSON frame",
                   "Rejected set_default_endpoint", "Dropping browser-initiated work frame",
                   "Browser connection disconnected", "Endpoint id collision"):
        assert text.count(marker) == 1
    snap = result["policy"]
    assert snap["sources"]["workflowy_mcp.broker._handle_connection"][
        "broker.endpoint.registered"] == {"seen": 2, "emitted": 0, "cut": 2, "debug_muted": 0}
    assert snap["totals"] == {"seen": 13, "emitted": 11, "cut": 2, "debug_muted": 0}
    assert result["owner"]["records"] == 11
    assert result["owner"]["appended_lfs"] == text.count("\n") == 11
    assert result["owner"]["appended_bytes"] == len(text.encode("utf-8"))
    assert result["owner"]["retired"] and result["owner"]["write_failures"] == 0
    assert result["sent"][0]["accepted"] is True
    assert len([message for message in result["sent"]
                if message.get("type") == "default_endpoint_changed"]) == 3
    assert sum(message.get("type") == "endpoint_collision" for message in result["sent"]) == 1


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


def native_broker_model(tmp_path):
    """Detector model only; neither a Windows run nor real process/file evidence."""
    from windows_broker_qualification import (PREFILL, PREFILL_COUNT, RACE, NEXT,
        seed_rollover_aging, evaluate_rollover_aging)
    launches, finals, failures = [], [], {}
    canonical = b'U03-STARTUP-PREFIX-100\nU03-UNIQUE-WARNING-100\n' + PREFILL * PREFILL_COUNT + RACE + NEXT
    roles = ('actual-auto-spawn', 'loser', 'crash', 'debug-loser')
    producer_markers = {102: b'U03-FAILED-TOKEN-102\nU03-UNCAUGHT-TOKEN-102\n',
                        103: b'U03-RESOLVED-DEBUG-103\n'}
    for index, pid in enumerate((100, 101, 102, 103)):
        early = {'pid': pid, 'parent_pid': pid + 100, 'console_oracles': {'no_console': False,
                'get_console_process_list_count': 2, 'fresh_conout_opened': True},
            'station': 'Service-fixture', 'desktop': 'owned-fixture', 'uoi_flags': 0, 'console_visible': False,
            'std_handles': {name: {'file_type': 2} for name in ('stdin', 'stdout', 'stderr')}}
        launches.append({'argv': ['private-python', '-m', 'workflowy_mcp.broker'],
            'creationflags': 0x08000200, 'close_fds': True,
            'stdio': {name: -3 for name in ('stdin', 'stdout', 'stderr')},
            'parent_positive': {'matches': {'append': [1], 'lifetime': [2]}, 'errors': []},
            'launcher_exclusion': {'matches': {'append': [], 'lifetime': []}, 'errors': []},
            'interpreter_exclusion': {'matches': {'append': [], 'lifetime': []}, 'errors': []},
            'console_host_observations': [{'ntstatus': 0, 'console_host_raw': 123} for _ in range(2)],
            'interpreter': early, 'launcher': {'pid': pid + 100}})
        owner = {'route': 'canonical' if index == 0 else 'failure', 'write_failures': 0}
        if not index:
            owner.update(appended_bytes=len(canonical), appended_lfs=canonical.count(b'\n'))
        finals.append({'pid': pid, 'kind': roles[index], 'early': {'parent_pid': pid + 100},
            'owner': owner,
            'gc_calls': [{'scope': 'broker', 'server_imported': False}],
            'console_oracles': dict(early['console_oracles']), 'console_visible': False,
            'policy': {'file_observation': {'status': 'unavailable'}, 'sources': {
                'workflowy_mcp.broker._handle_connection': {'broker.endpoint.registered': {'seen': 2, 'cut': 2, 'emitted': 0}}}}})
        if index:
            failures[str(pid)] = (f'U03-STARTUP-PREFIX-{pid}\nU03-UNIQUE-WARNING-{pid}\n'.encode()
                                  + producer_markers.get(pid, b''))
    # Breadth evidence, built the way the qualification's own model self-tests
    # build it: seeded aging rows swept like the real GC, then evaluated.
    aging_rows = seed_rollover_aging(tmp_path)
    for row in aging_rows:
        if not row['expected_exists']:
            os.unlink(row['path'])
    rollover_aging = evaluate_rollover_aging(tmp_path, aging_rows)
    files = [{'path': '/private/logs/glimpse-broker.log', 'bytes': len(canonical),
              'physical_lfs': canonical.count(b'\n'), 'sha256': hashlib.sha256(canonical).hexdigest()}]
    files += [{'path': row['path'], 'bytes': row['before']['bytes'],
               'physical_lfs': Path(row['path']).read_bytes().count(b'\n'),
               'sha256': row['before']['sha256']}
              for row in aging_rows
              if row['expected_exists'] and PureWindowsPath(row['path']).name.startswith('glimpse-broker.')]
    return {'launches': launches, 'finals': finals, 'canonical_bytes': canonical, 'current_bytes': NEXT,
        'failure_bytes': failures,
        'placement': {'station': 'Service-fixture', 'desktop': 'owned-fixture', 'uoi_flags': 0},
        'console_witnesses': [{'pid': 300 + offset, 'visible': False} for offset in range(3)],
        'window_witnesses': [{'observed_utc': stamp,
            'owned_pids': [100, 101, 102, 103, 200, 201, 202, 203], 'visible_owned_pids': []}
            for stamp in ('window-sample-t1', 'window-sample-t2')],
        'contained_windows': [{'includes_invisible': True,
            'sensitivity': {'enum_api_succeeded': True, 'sentinel_seen': True},
            'windows': [{'pid': 999, 'visible': False, 'fixture_sentinel': True}]}],
        'reuse': [{'actual_probe_reused': True, 'websocket_connected': True} for _ in range(3)],
        'manual_starters': [{'launcher_pid': 201 + offset, 'manual_fixture_starter': mode, 'exit_code': code}
                            for offset, (mode, code) in enumerate((('loser', 3), ('crash', 1), ('debug-loser', 3)))],
        'winner_exit': [{'pid': 100, 'exited': True, 'exit_code': 0}],
        'race': {'opened': {'actual_native_open': True, 'access': 4, 'share': 7},
                 'completed': {'backend_calls': [{'short_native_request_injection': True,
                     'success': True, 'written': 17, 'native_requested': 17} for _ in range(2)]},
                 'caller': [{'function': 'lifespan'}]},
        'rollover_aging': rollover_aging, 'files': files}


def test_native_broker_detector_construction(tmp_path):
    from windows_broker_qualification import verify
    result = verify(native_broker_model(tmp_path))
    assert result['winner_pid'] == 100 and result['association_is_not_visibility']
    for row in result['console_association_observations']:
        assert not row['oracles']['no_console'] and row['oracles']['fresh_conout_opened']
        assert row['oracles']['get_console_process_list_count'] == 2
        assert all(host['console_host_raw'] == 123 for host in row['hosts'])


@pytest.mark.parametrize('fault', ['visible console', 'visible window', 'daemon handle', 'bind ownership', 'module policy',
    'lost byte', 'stale next append', 'reuse', 'forced exit', 'short write', 'helper GC',
    'missing visibility', 'visible station', 'foreign desktop', 'missing invisible sensitivity'])
def test_native_broker_detector_rejects_missing_real_facts(fault, tmp_path):
    from windows_broker_qualification import verify, NEXT
    record = native_broker_model(tmp_path)
    if fault == 'visible console':
        record['launches'][0]['interpreter']['console_visible'] = True
    elif fault == 'visible window':
        record['contained_windows'][0]['windows'][0]['visible'] = True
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
    elif fault == 'missing visibility':
        record['window_witnesses'] = []
    elif fault == 'visible station':
        record['launches'][0]['interpreter']['uoi_flags'] = 1
    elif fault == 'foreign desktop':
        record['launches'][0]['interpreter']['desktop'] = 'foreign'
    elif fault == 'missing invisible sensitivity':
        record['contained_windows'][0]['sensitivity']['sentinel_seen'] = False
    with pytest.raises((AssertionError, KeyError)):
        verify(record)
