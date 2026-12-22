"""Accept ownership and runner installation, without Windows or real servers."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from workflowy_mcp import windows_accept


def winerror(code):
    error = OSError("accept failed")
    error.winerror = code
    return error


@pytest.fixture
def accept_model(monkeypatch):
    """Model the IOCP completion sequence, including a genuinely pending future."""
    # This model qualifies the independent accept seam only. The real socket
    # factory and cleanup installer are exercised in test_windows_connection_lost.
    monkeypatch.setattr(windows_accept, "install_connection_lost_cleanup", lambda loop: None)
    events, peers = [], []

    class Peer:
        closed = False

        def fileno(self):
            return 201

        def setsockopt(self, *args):
            events.append(("context", args))

        def settimeout(self, value):
            events.append(("timeout", value))

        def getpeername(self):
            return ("127.0.0.1", 12345)

        def close(self):
            self.closed = True
            events.append("close-peer")

    class Overlapped:
        def __init__(self, value):
            assert value == 0

        def AcceptEx(self, listener, peer):
            events.append(("AcceptEx", listener, peer))
            if model.phase == "start":
                raise model.errors.pop(0)

        def getresult(self):
            events.append("getresult")
            if model.errors:
                raise model.errors.pop(0)

    class Proactor:
        def accept(self, listener):
            raise AssertionError("stock accept should not run")

        def _register_with_iocp(self, listener):
            assert listener is model.listener

        def _get_accept_socket(self, family):
            assert family == 2
            peer = Peer()
            peers.append(peer)
            if model.phase in ("context", "peername"):
                def fail(*args):
                    raise model.errors.pop(0)
                setattr(peer, "setsockopt" if model.phase == "context" else "getpeername", fail)
            return peer

        def _register(self, ov, listener, callback):
            assert listener is model.listener
            model.pending = asyncio.get_running_loop().create_future()
            if not model.wait:
                try:
                    model.pending.set_result(callback(None, None, ov))
                except BaseException as exc:
                    model.pending.set_exception(exc)
            return model.pending

    model = SimpleNamespace(
        phase="completion", errors=[], wait=False, pending=None,
        listener=SimpleNamespace(family=2, fileno=lambda: 101, gettimeout=lambda: None),
        proactor=Proactor(), events=events, peers=peers, proactor_type=Proactor,
    )
    fake_windows = SimpleNamespace(
        IocpProactor=Proactor, NULL=0,
        socket=SimpleNamespace(SOL_SOCKET=1),
        _overlapped=SimpleNamespace(Overlapped=Overlapped, SO_UPDATE_ACCEPT_CONTEXT=2),
    )
    monkeypatch.setattr(asyncio, "windows_events", fake_windows, raising=False)
    model.windows = fake_windows
    return model


def install_model(monkeypatch, model):
    loop = asyncio.get_running_loop()
    # The installer captures the fake proactor. Restore the actual native IOCP
    # immediately so asyncio.run's self-pipe and final close still use its own
    # proactor (the older Linux-only model accidentally replaced that owner).
    with monkeypatch.context() as patch:
        patch.setattr(loop, "_proactor", model.proactor, raising=False)
        windows_accept.install_accept_retry(loop)
    return loop


@pytest.mark.parametrize("phase", ["start", "completion", "context", "peername"])
def test_reset_closes_only_peer_yields_and_returns_next_peer(monkeypatch, accept_model, phase):
    model = accept_model

    async def run():
        model.errors = [winerror(64)]
        model.phase = phase
        install_model(monkeypatch, model)
        untouched = model.proactor_type()
        assert "accept" not in vars(untouched)
        result = model.proactor.accept(model.listener)
        assert isinstance(result, asyncio.Task)
        await asyncio.sleep(0)
        assert len(model.peers) == 1 and model.peers[0].closed
        assert not result.done()  # reset retry actually yielded
        model.phase = "completion"
        peer, address = await result
        assert peer is model.peers[1] and not peer.closed
        assert address == ("127.0.0.1", 12345)
        assert model.listener.fileno() == 101
        assert model.events.index("getresult") < next(i for i, event in enumerate(model.events) if isinstance(event, tuple) and event[0] == "context")
        assert ("timeout", None) in model.events

    asyncio.run(run())


@pytest.mark.parametrize("error", [winerror(5), OSError("no winerror"), RuntimeError("unexpected")])
def test_other_errors_close_peer_and_propagate_unchanged(monkeypatch, accept_model, error):
    async def run():
        accept_model.errors = [error]
        install_model(monkeypatch, accept_model)
        with pytest.raises(type(error)) as caught:
            await accept_model.proactor.accept(accept_model.listener)
        assert caught.value is error
        assert len(accept_model.peers) == 1 and accept_model.peers[0].closed
        assert accept_model.listener.fileno() == 101

    asyncio.run(run())


def test_cancel_pending_accept_closes_peer_and_cancels_iocp_future(monkeypatch, accept_model):
    async def run():
        accept_model.wait = True
        install_model(monkeypatch, accept_model)
        task = accept_model.proactor.accept(accept_model.listener)
        await asyncio.sleep(0)
        assert accept_model.pending is not None and not accept_model.pending.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert accept_model.pending.cancelled()
        assert accept_model.peers[0].closed and len(accept_model.peers) == 1
        assert accept_model.listener.fileno() == 101

    asyncio.run(run())


@pytest.mark.parametrize("closed", ["listener", "loop"])
def test_reset_does_not_rearm_a_closed_listener_or_loop(monkeypatch, accept_model, closed):
    async def run():
        error = winerror(64)
        accept_model.errors = [error]
        loop = install_model(monkeypatch, accept_model)
        task = accept_model.proactor.accept(accept_model.listener)
        with monkeypatch.context() as patch:
            if closed == "listener":
                patch.setattr(accept_model.listener, "fileno", lambda: -1)
            else:
                patch.setattr(loop, "is_closed", lambda: True)
            with pytest.raises(OSError) as caught:
                await task
            assert caught.value is error
        assert len(accept_model.peers) == 1 and accept_model.peers[0].closed

    asyncio.run(run())


@pytest.mark.parametrize("shape", ["no-proactor", "wrong-proactor", "missing-register", "missing-overlapped", "missing-context", "read-only"])
def test_unknown_private_interface_warns_once_and_leaves_accept_alone(monkeypatch, accept_model, caplog, shape):
    model = accept_model
    loop = SimpleNamespace(_proactor=model.proactor)
    before = model.proactor.accept
    if shape == "no-proactor":
        del loop._proactor
    elif shape == "wrong-proactor":
        loop._proactor = object()
    elif shape == "missing-register":
        monkeypatch.setattr(model.proactor, "_register", None)
    elif shape == "missing-overlapped":
        del model.windows._overlapped.Overlapped
    elif shape == "missing-context":
        del model.windows._overlapped.SO_UPDATE_ACCEPT_CONTEXT
    else:
        class ReadOnly(model.proactor_type):
            def __setattr__(self, name, value):
                raise AttributeError("read-only")
        loop._proactor = ReadOnly()
        before = loop._proactor.accept
    windows_accept.install_accept_retry(loop)
    assert len(caplog.records) == 1 and caplog.records[0].levelname == "WARNING"
    assert "continuing without patch" in caplog.text
    if hasattr(loop, "_proactor") and hasattr(loop._proactor, "accept"):
        assert loop._proactor.accept == before


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_runner_installs_only_on_windows_before_app_and_lifespan(monkeypatch, platform):
    """Keep non-Windows order; Windows delegates to its native logical runner."""
    import uvicorn
    from workflowy_mcp import daemon, daemon_lifecycle, daemon_frontend

    events = []
    monkeypatch.setattr(daemon, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(windows_accept, "install_accept_retry", lambda loop: events.append(("install", loop)))
    monkeypatch.setattr(daemon_lifecycle, "install_daemon_control_routes", lambda *args: events.append("routes"))
    monkeypatch.setattr(daemon_lifecycle, "active_lifecycle", lambda: None)

    class App:
        def http_app(self, **kwargs):
            events.append("app")
            assert kwargs["transport"] == "http" and kwargs["path"] == "/mcp"
            return "same-app"

        @asynccontextmanager
        async def _lifespan_manager(self):
            events.append("lifespan")
            yield
            events.append("shutdown")

    class Server:
        def __init__(self, config):
            assert config.app == "same-app" and config.timeout_graceful_shutdown is None
            assert config.lifespan == "on" and config.ws == "websockets-sansio"

        async def serve(self):
            events.append("serve")

    monkeypatch.setattr(uvicorn, "Server", Server)

    async def windows_runner(app, **kwargs):
        assert kwargs == {
            "token": "test-only", "host": "127.0.0.1", "port": 0, "path": "/mcp",
            "allowed_hosts": None, "stateless_http": None,
        }
        events.append(("windows-runner", asyncio.get_running_loop(), app))
    monkeypatch.setattr(daemon_frontend, "run_windows_execution", windows_runner)

    async def run():
        loop = asyncio.get_running_loop()
        before = getattr(loop, "_proactor", None)
        app = App()
        await daemon.run_http_daemon_async(app, token="test-only", host="127.0.0.1", port=0, path="/mcp")
        assert getattr(loop, "_proactor", None) is before
        expected = ["routes", "app", "lifespan", "serve", "shutdown"]
        if platform == "win32":
            # Native acceptance exercises the actual two serving loops and
            # their repairs. This unit proves no old Windows public path runs.
            assert events == [("windows-runner", loop, app)]
        else:
            assert events == expected

    asyncio.run(run())
