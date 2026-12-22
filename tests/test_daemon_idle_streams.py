"""U11 mechanism: a planned exit closes GET streams, keeps POST replies in full.

The owned HTTP runner is driven through controlled App, Server and transport
doubles. Nothing binds a port, no uvicorn task state is simulated, and every
wait is event-driven: the inherited wait is the double's own
_wait_tasks_to_complete, so a missing super() call shows up as a wait that never
starts, and a cut POST tail shows up as an incomplete reply.

sse-starlette's AppStatus is process-global. The autouse fixture starts each
test from the pristine (automatic-drain) state and restores the previous values
through monkeypatch, so no other test inherits a planned-exit handoff.
"""

from __future__ import annotations

import asyncio
import tomllib
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

HANG_GUARD_S = 10.0


async def bounded(awaitable):
    """Hang guard for an event-driven wait, never a speed threshold."""
    return await asyncio.wait_for(awaitable, HANG_GUARD_S)


@pytest.fixture(autouse=True)
def pristine_app_status(monkeypatch):
    from sse_starlette.sse import AppStatus

    monkeypatch.setattr(AppStatus, "enable_automatic_graceful_drain", True)
    monkeypatch.setattr(AppStatus, "should_exit", False)
    monkeypatch.setattr(AppStatus, "original_handler", None)


class StreamableEndpoint:
    """Shape of FastMCP's StreamableHTTPASGIApp route endpoint."""

    def __init__(self, session_manager):
        self.session_manager = session_manager


class AuthWrapper:
    """Shape of the authenticated route endpoint: one .app to the ASGI wrapper."""

    def __init__(self, app):
        self.app = app


class StreamTransport:
    """One live session transport; only the standalone GET close seam is real."""

    def __init__(self, name, events, manager=None, remove_self=False, add=None):
        self.name = name
        self.key = "session-" + name
        self.events = events
        self.manager = manager
        self.remove_self = remove_self
        self.add = add
        self.close_calls = 0

    def close_standalone_sse_stream(self):
        self.close_calls += 1
        self.events.append(("close-get", self.name))
        if self.manager is None:
            return
        if self.remove_self:
            self.manager._server_instances.pop(self.key, None)
        if self.add is not None:
            key, transport = self.add
            self.manager._server_instances[key] = transport

    def close(self):
        self.events.append(("forbidden-close", self.name))

    def terminate(self):
        self.events.append(("forbidden-terminate", self.name))


class LifecycleStub:
    """The runner's whole lifecycle contract here: a phase and one callback slot."""

    def __init__(self, phase="running"):
        self.phase = phase
        self.exit_callback = None

    def set_exit_callback(self, callback):
        self.exit_callback = callback

    def trigger_exit(self):
        """What _coordinate_restart does after quiescence: phase exiting, callback."""
        assert self.exit_callback is not None
        self.phase = "exiting"
        self.exit_callback()


def route_for(access, manager):
    endpoint = StreamableEndpoint(manager)
    if access == "authenticated":
        endpoint = AuthWrapper(endpoint)
    return SimpleNamespace(path="/mcp", endpoint=endpoint)


def run_http_runner(monkeypatch, *, routes, controller, events, during_serve):
    """Run the production async runner against doubles; return (app, server)."""
    import fastmcp
    import uvicorn
    from sse_starlette.sse import AppStatus
    from workflowy_mcp import daemon, daemon_lifecycle, daemon_output

    observed = {}

    class App:
        def __init__(self):
            self.routes = routes
            self.http_app_kwargs = None

        def http_app(self, **kwargs):
            self.http_app_kwargs = kwargs
            return self

        @asynccontextmanager
        async def _lifespan_manager(self):
            yield

    class Server:
        """The inherited uvicorn Server seam: no port, no task state, event waits."""

        def __init__(self, config):
            self.config = config
            self.events = events
            self._should_exit = False
            self.inherited_wait_started = asyncio.Event()
            self.post_tail = None
            observed["server"] = self

        @property
        def should_exit(self):
            return self._should_exit

        @should_exit.setter
        def should_exit(self, value):
            # Record the automatic-drain state at the moment of the handoff.
            self.events.append(
                ("should_exit", value, AppStatus.enable_automatic_graceful_drain)
            )
            self._should_exit = value

        async def _wait_tasks_to_complete(self):
            self.events.append(("inherited-wait",))
            self.inherited_wait_started.set()
            if self.post_tail is not None:
                await asyncio.shield(self.post_tail)

        async def serve(self):
            self.events.append(("serve",))
            await during_serve(self)
            self.events.append(("serve-return",))

    app = App()
    # Never install a Windows accept shim on this test process's real event loop.
    monkeypatch.setattr(daemon, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(uvicorn, "Server", Server)
    monkeypatch.setattr(daemon_lifecycle, "active_lifecycle", lambda: controller)
    monkeypatch.setattr(
        daemon_lifecycle, "install_daemon_control_routes", lambda *args: None
    )
    monkeypatch.setattr(daemon_output, "current_output_owner", lambda: None)
    monkeypatch.setattr(fastmcp.settings, "http_host_origin_protection", "auto")
    monkeypatch.setattr(fastmcp.settings, "http_allowed_hosts", None)

    async def run():
        await daemon.run_http_daemon_async(
            app,
            token="test-only-token",
            host="127.0.0.1",
            port=0,
            path="/mcp",
            stateless_http=True,
        )

    asyncio.run(run())
    return app, observed["server"]


@pytest.mark.parametrize("access", ["authenticated", "unauthenticated"])
def test_planned_exit_closes_snapshot_get_streams_before_the_unbounded_wait(
    monkeypatch, access
):
    from sse_starlette.sse import AppStatus

    events = []
    listen = SimpleNamespace(close=lambda: events.append(("close-listen",)))
    manager = SimpleNamespace(_server_instances={}, app=SimpleNamespace(
        get_request_handler=lambda method: SimpleNamespace(handler=listen) if method == "subscriptions/listen" else None))
    added = StreamTransport("four", events)
    one = StreamTransport("one", events, manager, remove_self=True)
    two = StreamTransport("two", events, manager, add=("session-four", added))
    three = StreamTransport("three", events)
    manager._server_instances.update({one.key: one, two.key: two, three.key: three})
    other_manager = SimpleNamespace(_server_instances={})
    other = StreamTransport("other-app", events)
    other_manager._server_instances[other.key] = other
    routes = [
        object(),  # a route without .path is skipped, not dereferenced
        SimpleNamespace(path="/mcp/_nexus/restart", endpoint=object()),
        route_for(access, manager),
        SimpleNamespace(path="/other", endpoint=StreamableEndpoint(other_manager)),
    ]
    controller = LifecycleStub()
    reply_started, reply_release, delivered = asyncio.Event(), asyncio.Event(), []

    async def accepted_post_reply():
        reply_started.set()
        await reply_release.wait()
        delivered.append("full reply")

    async def during(server):
        server.post_tail = asyncio.create_task(accepted_post_reply())
        await bounded(reply_started.wait())
        # Startup: the callback is registered, but nothing is handed off or closed.
        assert controller.exit_callback is not None
        assert AppStatus.enable_automatic_graceful_drain is True
        assert AppStatus.should_exit is False
        assert events == [("serve",)]
        # The coordinator goes to exiting after quiescence, then invokes the callback.
        controller.trigger_exit()
        assert server.should_exit is True
        assert AppStatus.enable_automatic_graceful_drain is False
        wait = asyncio.create_task(server._wait_tasks_to_complete())
        await bounded(server.inherited_wait_started.wait())
        assert [event for event in events if event[0] == "close-get"] == [
            ("close-get", "one"),
            ("close-get", "two"),
            ("close-get", "three"),
        ]
        assert not wait.done() and delivered == []
        reply_release.set()
        await bounded(wait)
        assert delivered == ["full reply"]

    _, server = run_http_runner(
        monkeypatch,
        routes=routes,
        controller=controller,
        events=events,
        during_serve=during,
    )
    assert server.config.timeout_graceful_shutdown is None
    assert events == [
        ("serve",),
        ("should_exit", True, False),
        ("close-get", "one"),
        ("close-get", "two"),
        ("close-get", "three"),
        ("close-listen",),
        ("inherited-wait",),
        ("serve-return",),
    ]
    assert one.close_calls == two.close_calls == three.close_calls == 1
    assert added.close_calls == other.close_calls == 0
    assert not any(event[0].startswith("forbidden") for event in events)
    assert set(manager._server_instances) == {
        "session-two",
        "session-three",
        "session-four",
    }
    assert AppStatus.should_exit is False


@pytest.mark.parametrize("controller_mode", ["none", "running", "draining"])
def test_ordinary_shutdown_leaves_get_streams_and_app_status_alone(
    monkeypatch, controller_mode
):
    from sse_starlette.sse import AppStatus

    events = []
    manager = SimpleNamespace(_server_instances={})
    live = StreamTransport("live", events, manager)
    manager._server_instances[live.key] = live
    controller = (
        None if controller_mode == "none" else LifecycleStub(phase=controller_mode)
    )

    async def during(server):
        assert AppStatus.enable_automatic_graceful_drain is True
        assert AppStatus.should_exit is False
        if controller is not None:
            assert controller.exit_callback is not None
        # uvicorn's own shutdown path waits, with no planned-exit callback.
        await bounded(server._wait_tasks_to_complete())
        assert AppStatus.enable_automatic_graceful_drain is True

    _, server = run_http_runner(
        monkeypatch,
        routes=[route_for("authenticated", manager)],
        controller=controller,
        events=events,
        during_serve=during,
    )
    assert events == [("serve",), ("inherited-wait",), ("serve-return",)]
    assert live.close_calls == 0
    assert server.should_exit is False
    # The signal handoff the runner must leave alone still owns the automatic drain.
    AppStatus.handle_exit()
    assert AppStatus.should_exit is True


def test_httpx_dependency_is_declared_with_a_cap_below_one():
    """P3: a fresh Update resolution must not cross httpx 1.0 (AsyncClient is gone)."""
    from packaging.requirements import Requirement
    from packaging.version import Version

    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    dependencies = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"][
        "dependencies"
    ]
    requirements = [Requirement(item) for item in dependencies]
    declared = [
        requirement for requirement in requirements
        if requirement.name.lower() == "httpx"
    ]
    assert len(declared) == 1, declared
    specifier = declared[0].specifier
    assert Version("0.24.9") not in specifier
    assert Version("0.25.0") in specifier
    assert Version("0.99.0") in specifier
    assert Version("1.0") not in specifier


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="private Linux wire neighbor; native lane is separate")
@pytest.mark.parametrize("modern_count", [0, 2], ids=["legacy", "legacy-and-modern"])
def test_real_sdk_gets_and_complete_post_tail_survive_planned_exit(tmp_path, modern_count):
    """Preserve actual installed listen support and all legacy / POST drain checks."""
    import hashlib
    import json
    import socket
    import subprocess
    import sys
    import time
    import httpx
    from fastmcp import FastMCP
    import windows_wsl_clients as clients
    from windows_idle_streams import ANSWER
    from windows_modern_listen import ModernListenCohort, PROTOCOL_VERSION, _complete_reply, _request_meta

    # Inspect the installed SDK's real handler registration, using the same
    # ordinary FastMCP construction as the unchanged private wire fixture.
    # A registered modern handler must still pass every retained-cohort check.
    registered_app = FastMCP("Private U11 handler registration").http_app(path="/mcp", stateless_http=False)
    endpoint = next(route.endpoint for route in registered_app.routes if getattr(route, "path", None) == "/mcp")
    while not hasattr(endpoint, "session_manager"):
        endpoint = endpoint.app
    modern_registered = endpoint.session_manager.app.get_request_handler("subscriptions/listen") is not None

    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    assert port not in (8765, 8766)
    url = f"http://127.0.0.1:{port}/mcp"
    fixture = Path(__file__).with_name("windows_idle_streams.py")
    with (tmp_path / "server.log").open("w") as log:
        process = subprocess.Popen([sys.executable, "-B", str(fixture), "--port", str(port),
                                    "--scratch", str(tmp_path)], cwd=tmp_path,
                                   env=clients.private_environment(url, tmp_path / "home"),
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        identity = clients.pid_identity(process.pid)

        async def run():
            cell = clients.IdleStreamCell(url, tmp_path)
            modern = ModernListenCohort(url, clients.TOKEN, size=modern_count) if modern_count and modern_registered else None
            try:
                async with httpx.AsyncClient(headers={"Authorization": "Bearer " + clients.TOKEN},
                                             timeout=2, trust_env=False) as http:
                    deadline = time.monotonic() + 15
                    while True:
                        assert process.poll() is None, (tmp_path / "server.log").read_text()
                        try:
                            ready = await http.get(url + "/_nexus/drain")
                            if ready.status_code == 200 and ready.json()["phase"] == "running":
                                break
                        except httpx.HTTPError:
                            pass
                        assert time.monotonic() < deadline, "private fixture did not start"
                        await asyncio.sleep(0.02)
                    await cell.open()
                    if modern is not None:
                        await modern.open()
                    elif modern_count:
                        # No fabricated floor handler or skipped drain: prove
                        # actual modern discovery and the absent method's 404,
                        # then retain every legacy stream and held POST check.
                        headers = {"Accept": "application/json, text/event-stream",
                                   "MCP-Protocol-Version": PROTOCOL_VERSION}
                        discover = await http.post(
                            url, headers={**headers, "Mcp-Method": "server/discover"},
                            json={"jsonrpc": "2.0", "id": 1001, "method": "server/discover",
                                  "params": {"_meta": _request_meta()}},
                        )
                        assert discover.status_code == 200
                        discovered = _complete_reply(discover)
                        assert discovered["id"] == 1001 and isinstance(discovered.get("result"), dict)
                        absent = await http.post(
                            url, headers={**headers, "Mcp-Method": "subscriptions/listen"},
                            json={"jsonrpc": "2.0", "id": 1002, "method": "subscriptions/listen",
                                  "params": {"_meta": _request_meta(), "notifications": {"toolsListChanged": True}}},
                        )
                        assert absent.status_code == 404
                        (tmp_path / "absent-listen-wire.json").write_text(json.dumps({
                            "handler_registered": modern_registered,
                            "modern_cohort_executed": False,
                            "discover_status": discover.status_code, "discover_reply": discovered,
                            "listen_status": absent.status_code,
                        }, indent=2))
                    assert len(cell.record["session_ids"]) == 33
                    response = await http.post(url + "/_nexus/drain", json={
                        "protocol": 1, "expected_instance_id": ready.json()["instance_id"]})
                    assert response.status_code == 202
                    assert response.json()["active_work"] > 0
                    assert not (tmp_path / "drained.json").exists()
                    (tmp_path / "idle-release-body").write_text("ordinary fixture body release")
                    reply, reply_error = None, None
                    try:
                        reply = await bounded(cell.reply)
                    except Exception as error:
                        reply_error = error
                    # Observe the retained modern channel even when the base's
                    # automatic SSE drain also interrupts the accepted POST.
                    try:
                        assert await asyncio.to_thread(process.wait, 5) == 0
                    except subprocess.TimeoutExpired:
                        evidence = {"runner_returned_before_client_close": False,
                            "drained_record": json.loads((tmp_path / "drained.json").read_text()),
                            "modern": modern.record if modern is not None else None,
                            "reply_error": repr(reply_error) if reply_error is not None else None}
                        (tmp_path / "wire-observation.json").write_text(json.dumps(evidence, indent=2))
                        raise AssertionError("completed drain still waits on the acknowledged notification stream")
                    if reply_error is not None:
                        raise reply_error
                    value = cell.decode(reply)["result"]
                    assert not value.get("isError", False)
                    assert clients.rpc_value(value) == ANSWER
                    # Contexts are intentionally still open when the actual
                    # interpreter exits. Client teardown is not the exit cause.
                    if modern is not None:
                        await modern.wait_finished()
                        assert modern.record["counts"]["natural_ends"] == modern_count
                        assert not modern.record["closed"]
                        (tmp_path / "modern-graceful-results.json").write_text(json.dumps(modern.record, indent=2))
                    assert cell.record["get_eofs"] == 33 and not cell.record["contexts_closed"]
                    await cell.replay_reader
                    events = [json.loads(line) for line in (tmp_path / f"idle-events-{process.pid}.jsonl").read_text().splitlines()]
                    kinds = {row["kind"]: row for row in events}
                    callback = kinds["post-drain callback before"]
                    assert callback["snapshot"]["lifecycle"]["active_work"] == 0
                    assert len([row for row in callback["snapshot"]["sessions"] if row["standalone_get"]]) == 33
                    assert kinds["accepted wire tail held"]["qpc"] < callback["qpc"]
                    assert callback["qpc"] < kinds["accepted wire tail released"]["qpc"]
                    assert kinds["inherited wait returned"]["snapshot"]["connections"] == []
                    assert kinds["interpreter finalization"]["snapshot"]["sessions"] == []
                    assert kinds["interpreter finalization"]["snapshot"]["modern_listens"] == 0
                    assert len(reply.content) > 524288
                    assert hashlib.sha256(reply.content).hexdigest()
            finally:
                if modern is not None:
                    await modern.close()
                await cell.close()
                if process.poll() is None:
                    try:
                        await asyncio.to_thread(process.wait, 10)
                    except subprocess.TimeoutExpired:
                        pass  # The exact owned-process rescue below is failed-test cleanup only.

        try:
            asyncio.run(run())
        finally:
            clients.stop_owned_process(process, identity, tmp_path, "private-wire-daemon")
