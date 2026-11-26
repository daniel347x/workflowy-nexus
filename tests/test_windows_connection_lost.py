"""GC-order-sensitive socket cleanup, on stock transports through the factory.

The fake IOCP selector never performs network I/O. Transport construction is
CPython's real constructor on both the WSL 3.12 and native Windows 3.13.7 lanes.
The frozen cleanup and WeakSet server below are CPython 3.13.7 (PSF license);
3.12's count-based Server is not a model of the installed WeakSet behavior.
"""
from __future__ import annotations

import asyncio
from asyncio import base_events, proactor_events
import gc
import inspect
import logging
import socket
from types import SimpleNamespace
import warnings
import weakref

import pytest

from workflowy_mcp import windows_accept

HAS_WEAKSET_SERVER = "_clients" in inspect.getsource(base_events.Server.__init__)


class Frozen313Server:
    """The installed Server's close/detach/wakeup/wait ordering, no listener."""

    def __init__(self, loop):
        self._loop = loop
        self._sockets = []
        self._clients = weakref.WeakSet()
        self._waiters = []
        self.detaches = 0
        self.detach_error = None
        self.legacy_attaches = 0

    def _attach(self, transport=None):
        assert self._sockets is not None
        if transport is None:
            self.legacy_attaches += 1
        else:
            self._clients.add(transport)

    def _detach(self, transport):
        self.detaches += 1
        self._clients.discard(transport)
        if len(self._clients) == 0 and self._sockets is None:
            self._wakeup()
        if self.detach_error:
            raise self.detach_error

    def _wakeup(self):
        waiters = self._waiters
        self._waiters = None
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    def close(self):
        if self._sockets is None:
            return
        self._sockets = None
        if len(self._clients) == 0:
            self._wakeup()

    async def wait_closed(self):
        if self._waiters is None:
            return
        waiter = self._loop.create_future()
        self._waiters.append(waiter)
        await waiter


@pytest.fixture(autouse=True)
def server_seam_model(monkeypatch):
    if not HAS_WEAKSET_SERVER:
        # Qualify the installed 3.13 contract, not 3.12's different count-based
        # detach API. Its real transport constructor is still used below; that
        # constructor's no-argument attach is bound explicitly after it returns.
        monkeypatch.setattr(base_events, "Server", Frozen313Server)


class Frozen313SocketTransport(proactor_events._ProactorSocketTransport):
    # Frozen BEFORE witness: CPython v3.13.7 proactor_events.py:154-172.
    # Do not substitute the current runtime's callback: newer Python can fix it.
    def _call_connection_lost(self, exc):
        if self._called_connection_lost:
            return
        try:
            self._protocol.connection_lost(exc)
        finally:
            if hasattr(self._sock, 'shutdown') and self._sock.fileno() != -1:
                self._sock.shutdown(socket.SHUT_RDWR)
            self._sock.close()
            self._sock = None
            server = self._server
            if server is not None:
                server._detach(self)
                self._server = None
            self._called_connection_lost = True


class HarnessLoop(proactor_events.BaseProactorEventLoop):
    """Real base-loop scheduling and proactor factory, no OS IOCP ownership."""

    def __init__(self):
        base_events.BaseEventLoop.__init__(self)
        self._selector = SimpleNamespace(select=lambda timeout: [])
        self._proactor = SimpleNamespace(recv_into=lambda *args: self.create_future())

    def _process_events(self, events):
        assert not events

    def _write_to_self(self):
        pass

    def close(self):
        base_events.BaseEventLoop.close(self)


class ProbeSocket:
    def __init__(self, shutdown_error=None, close_error=None):
        self.raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.family, self.type, self.proto = self.raw.family, self.raw.type, self.raw.proto
        self.shutdown_error, self.close_error = shutdown_error, close_error
        self.shutdowns = self.closes = 0

    def fileno(self):
        return self.raw.fileno()

    def getsockname(self):
        return self.raw.getsockname()

    def getpeername(self):
        return ("127.0.0.1", 1234)

    def setsockopt(self, *args):
        self.raw.setsockopt(*args)

    def shutdown(self, how):
        assert how == socket.SHUT_RDWR
        self.shutdowns += 1
        if self.shutdown_error:
            raise self.shutdown_error

    def close(self):
        self.closes += 1
        self.raw.close()
        if self.close_error:
            raise self.close_error


class ProbeProtocol(asyncio.Protocol):
    def __init__(self, error=None, reenter=False):
        self.error, self.reenter = error, reenter
        self.calls = []
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def connection_lost(self, exc):
        self.calls.append(exc)
        if self.reenter:
            self.transport._call_connection_lost(exc)
            self.transport._force_close(exc)
        if self.error:
            raise self.error


def reset_error():
    error = ConnectionResetError("[WinError 10054] peer reset")
    error.winerror = 10054
    return error


def turn(loop):
    loop.run_until_complete(asyncio.sleep(0))


def attach(loop, sock, protocol, *, baseline=False, real_server=False):
    if real_server:
        # This cell is native-only; it explicitly exercises the installed
        # Server, not the compatibility model used by the 3.12 orchestration.
        server = base_events.Server(loop, [], lambda: protocol, None, 100, None)
        server.detaches = 0
        original = server._detach

        def detach(transport):
            server.detaches += 1
            original(transport)

        server._detach = detach
    else:
        server = Frozen313Server(loop)
    if baseline:
        transport = Frozen313SocketTransport(loop, sock, protocol, server=server)
    else:
        transport = loop._make_socket_transport(sock, protocol, server=server)
    if not HAS_WEAKSET_SERVER:
        assert server.legacy_attaches == 1
        server._clients.add(transport)
    # Deliver connection_made, then cancel the inert pending read exactly as
    # normal close does. No forced GC or transport abort enters production.
    turn(loop)
    transport._closing = True
    if transport._read_fut is not None:
        transport._read_fut.cancel()
        transport._read_fut = None
    turn(loop)
    server.close()
    waiter = loop.create_task(server.wait_closed())
    turn(loop)
    assert not waiter.done()
    return transport, server, waiter


@pytest.mark.parametrize("protocol_fails", [False, True])
@pytest.mark.parametrize("shutdown_kind", ["ok", "reset", "other-oserror", "unexpected"])
@pytest.mark.parametrize("close_fails", [False, True])
@pytest.mark.parametrize("detach_fails", [False, True])
def test_factory_cleanup_always_closes_detaches_and_notifies_once(
    protocol_fails, shutdown_kind, close_fails, detach_fails,
):
    loop = HarnessLoop()
    protocol_error = RuntimeError("protocol failure") if protocol_fails else None
    shutdown_error = {"ok": None, "reset": reset_error(),
                      "other-oserror": OSError("unrelated shutdown"),
                      "unexpected": ValueError("unexpected shutdown")}[shutdown_kind]
    close_error = RuntimeError("close failure") if close_fails else None
    detach_error = RuntimeError("detach failure") if detach_fails else None
    sock = ProbeSocket(shutdown_error, close_error)
    protocol = ProbeProtocol(protocol_error, reenter=True)
    try:
        windows_accept.install_connection_lost_cleanup(loop)
        transport, server, waiter = attach(loop, sock, protocol)
        server.detach_error = detach_error
        expected = detach_error or close_error or (
            shutdown_error if shutdown_kind not in ("ok", "reset") else protocol_error
        )
        if expected:
            with pytest.raises(type(expected)) as caught:
                transport._call_connection_lost(reset_error())
            assert caught.value is expected
        else:
            transport._call_connection_lost(reset_error())
        # Queued and direct retries, including _force_close, cannot redeliver.
        transport._force_close(reset_error())
        transport._call_connection_lost(reset_error())
        turn(loop)
        assert len(protocol.calls) == 1
        assert sock.shutdowns == sock.closes == server.detaches == 1
        assert transport._called_connection_lost is True
        assert transport._sock is None and transport._server is None
        assert not server._clients and waiter.done() and waiter.result() is None
    finally:
        sock.raw.close()
        loop.close()


def test_factory_is_loop_local_idempotent_and_preserves_constructor_contract():
    loop, untouched = HarnessLoop(), HarnessLoop()
    sock = ProbeSocket(reset_error())
    protocol = ProbeProtocol()
    try:
        original_class_callback = proactor_events._ProactorBasePipeTransport._call_connection_lost
        windows_accept.install_connection_lost_cleanup(loop)
        first = loop._make_socket_transport
        windows_accept.install_connection_lost_cleanup(loop)
        assert loop._make_socket_transport is first
        assert "_make_socket_transport" not in vars(untouched)
        assert proactor_events._ProactorBasePipeTransport._call_connection_lost is original_class_callback
        waiter = loop.create_future()
        server = Frozen313Server(loop)
        transport = loop._make_socket_transport(sock, protocol, waiter, {"peername": "kept"}, server)
        if not HAS_WEAKSET_SERVER:
            assert server.legacy_attaches == 1
            server._clients.add(transport)
        assert isinstance(transport, proactor_events._ProactorSocketTransport)
        assert transport.get_extra_info("peername") == "kept"
        turn(loop)
        assert waiter.done() and protocol.transport is transport and transport in server._clients
        transport.close()
        turn(loop)
        assert server.detaches == 1
    finally:
        sock.raw.close()
        loop.close()
        untouched.close()


@pytest.mark.parametrize("patched", [False, True], ids=["frozen-before", "repaired-after"])
def test_strong_reference_gc_inhibited_waiter_order(patched):
    loop = HarnessLoop()
    sock, protocol = ProbeSocket(reset_error()), ProbeProtocol()
    enabled = gc.isenabled()
    gc.disable()
    try:
        if patched:
            windows_accept.install_connection_lost_cleanup(loop)
        transport, server, waiter = attach(loop, sock, protocol, baseline=not patched)
        if patched:
            transport._call_connection_lost(reset_error())
            turn(loop)
            assert server.detaches == 1 and waiter.done() and not server._clients
            assert transport._called_connection_lost and transport._sock is None
        else:
            with pytest.raises(ConnectionResetError):
                transport._call_connection_lost(reset_error())
            for _ in range(4):
                turn(loop)
            assert not transport._called_connection_lost and transport._sock is sock
            assert server.detaches == sock.closes == 0 and transport in server._clients
            assert not waiter.done()
            # This is a controlled BEFORE failure, not a leaked test task.
            waiter.cancel()
            sock.shutdown_error = None
            transport._call_connection_lost(None)
            turn(loop)
            assert len(protocol.calls) == 2  # baseline permits double delivery
    finally:
        sock.raw.close()
        if enabled:
            gc.enable()
        loop.close()


def test_baseline_weakset_collection_is_not_detach_or_waiter_wakeup():
    loop = HarnessLoop()
    sock, protocol = ProbeSocket(reset_error()), ProbeProtocol()
    enabled = gc.isenabled()
    gc.disable()
    try:
        transport, server, waiter = attach(loop, sock, protocol, baseline=True)
        try:
            transport._call_connection_lost(None)
        except ConnectionResetError:
            pass
        reference = weakref.ref(transport)
        # A fake socket stores its raised exception; that exception's traceback
        # itself retains the callback frame/transport. A real socket doesn't.
        sock.shutdown_error = None
        protocol.transport = None
        del transport, protocol
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            gc.collect()  # TEST ONLY: demonstrate WeakSet-only disappearance.
        turn(loop)
        assert reference() is None and not server._clients
        assert sock.closes == 1 and server.detaches == 0
        assert not waiter.done()  # __del__ closed, but never called _detach.
        waiter.cancel()
        turn(loop)
    finally:
        sock.raw.close()
        if enabled:
            gc.enable()
        loop.close()


def test_installed_weakset_server_waiter_is_woken_by_factory_cleanup():
    if not HAS_WEAKSET_SERVER:
        pytest.skip("native 3.13 WeakSet Server qualification; 3.12 uses frozen model")
    loop = HarnessLoop()
    sock, protocol = ProbeSocket(reset_error()), ProbeProtocol()
    try:
        windows_accept.install_connection_lost_cleanup(loop)
        transport, server, waiter = attach(loop, sock, protocol, real_server=True)
        transport._call_connection_lost(reset_error())
        turn(loop)
        assert server.detaches == 1 and waiter.done() and not server._clients
    finally:
        sock.raw.close()
        loop.close()


def test_expected_reset_shutdown_is_silent_in_the_daemon_log(monkeypatch):
    """CHANGE-DETECTING: pre-fix the normal WSL reset logged a DEBUG record
    with exc_info, and the P0 policy keeps every exception-carrying record,
    so the daemon log got a line plus a nine-line traceback per reset (557 in
    the first 80 minutes of the installed log). At the default INFO
    configuration the daemon log must get nothing: no line, no traceback."""
    from workflowy_mcp import diagnostic_policy as policy
    from workflowy_mcp.daemon_output import PolicyLogHandler

    emitted = []
    for name, value in (("_sink", emitted.append), ("_counts", {}),
                        ("_debug_enabled", False), ("_sequence", 0),
                        ("_output_state", None), ("_http_traffic", {}),
                        ("_tool_traffic", {})):
        monkeypatch.setattr(policy, name, value)
    # Daemon mode runs the root logger and its one handler at DEBUG and lets
    # the P0 decision filter; mirror that route for this logger so the record
    # meets the same policy the daemon log meets. setLevel (not a plain
    # attribute write) so the logger's effective-level cache is invalidated.
    handler = PolicyLogHandler()
    logger = logging.getLogger(windows_accept.__name__)
    original_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        loop = HarnessLoop()
        sock, protocol = ProbeSocket(reset_error()), ProbeProtocol()
        try:
            windows_accept.install_connection_lost_cleanup(loop)
            transport, server, waiter = attach(loop, sock, protocol)
            transport._call_connection_lost(reset_error())
            turn(loop)
            # The quieting changes no cleanup behavior.
            assert len(protocol.calls) == 1
            assert sock.shutdowns == sock.closes == server.detaches == 1
            assert transport._called_connection_lost is True
            assert transport._sock is None and transport._server is None
            assert not server._clients and waiter.done() and waiter.result() is None
        finally:
            sock.raw.close()
            loop.close()
    finally:
        logger.removeHandler(handler)
        logger.setLevel(original_level)
    assert emitted == [], "the normal reset reached the daemon log"


def test_accept_preflight_failure_cannot_suppress_cleanup(monkeypatch, caplog):
    loop = HarnessLoop()  # deliberately not an IocpProactor accept model
    try:
        monkeypatch.setattr(asyncio, "windows_events", SimpleNamespace(IocpProactor=type(None)), raising=False)
        windows_accept.install_accept_retry(loop)
        assert getattr(loop._make_socket_transport, "_nexus_connection_lost_cleanup", False)
        assert "Windows accept retry unavailable" in caplog.text
        assert "connection-lost cleanup unavailable" not in caplog.text
    finally:
        loop.close()


@pytest.mark.parametrize("shape", ["not-proactor", "factory", "constructor", "constructor-keyword-only", "read-only"])
def test_unfamiliar_cleanup_seam_warns_without_changing_factory(monkeypatch, caplog, shape):
    loop = HarnessLoop() if shape != "not-proactor" else SimpleNamespace()
    try:
        if shape == "factory":
            loop._make_socket_transport = lambda sock: None
        elif shape == "constructor":
            monkeypatch.setattr(proactor_events, "_ProactorSocketTransport", lambda sock: None)
        elif shape == "constructor-keyword-only":
            monkeypatch.setattr(proactor_events, "_ProactorSocketTransport",
                                lambda loop, sock, protocol, *, waiter=None, extra=None, server=None: None)
        elif shape == "read-only":
            class ReadOnlyLoop(HarnessLoop):
                def __setattr__(self, name, value):
                    if name == "_make_socket_transport":
                        raise AttributeError("read-only factory")
                    super().__setattr__(name, value)
            loop.close()
            loop = ReadOnlyLoop()
        original = getattr(loop, "_make_socket_transport", None)
        windows_accept.install_connection_lost_cleanup(loop)
        assert getattr(loop, "_make_socket_transport", None) == original
        assert len(caplog.records) == 1 and "continuing without patch" in caplog.text
    finally:
        if isinstance(loop, HarnessLoop):
            loop.close()
