# @beacon[
#   id=daemon@module,
#   role=single-daemon HTTP transport: URL/token resolution, liveness probe, ensure-running spawn, and the HTTP run entrypoint,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=span,
#   show_span=true,
#   comment=One HTTP execution domain for direct clients and stdio shims; the uvicorn runner shares its asyncio loop with MCP negotiation and daemon work. Native loopback shims may launch their own installed interpreter; output stays on inherited append files.,
# ]
"""Single-daemon HTTP transport for the Workflowy MCP server.

Architecture (Manager-Session-012 ruling, see Workflowy [ap:ORT2S5]/[ap:EL6I7T]):

  * Exactly ONE Workflowy MCP *execution domain* per machine/account: the
    **daemon** -- this same FastMCP server, run with ``transport="http"``
    (Streamable HTTP) instead of stdio. It owns the nodes cache, the write
    governor, Cartographer jobs and the broker membership.
  * Hosts that speak Streamable HTTP (OpenCode, Claude Code, Codex, ...) dial
    the daemon's URL directly.
  * Hosts that only speak stdio (TypingMind's connector, Claude Desktop, ...)
    launch the **shim** (default package entry, or explicit ``workflowy-mcp-shim``): a thin stdio MCP proxy that finds-or-boots the local daemon and forwards every request to it.

This module deliberately mirrors the broker pattern already proven in
``server._ensure_broker_running``: probe the port; if nothing answers, spawn a
detached singleton; everyone else connects as a client. It imports NOTHING
from ``server`` at module level so the shim can stay light (importing
``server`` builds the whole FastMCP app).

Shared secret: the daemon requires a bearer token and reuses the broker's
shared secret (``broker_protocol.get_or_create_token``) -- one local-mesh
secret (env ``WORKFLOWY_BROKER_TOKEN`` or the per-user ``broker_token`` file),
no second file to pair.

Host/Origin protection: FastMCP 4 validates the HTTP ``Host`` header only when
the server binds a loopback address or an explicit ``allowed_hosts`` list is
supplied. The daemon binds ``0.0.0.0`` by default (so WSL can reach it at the
Windows gateway IP, exactly like the broker) and relies on the bearer token
for access control; set ``WORKFLOWY_MCP_HTTP_ALLOWED_HOSTS`` to opt into an
explicit allow-list.

The HTTP entry owns its uvicorn.Server rather than using FastMCP's timed
shutdown runner. It preserves FastMCP's app and reference-counted lifespan;
an active full-server lifecycle can request exit only after quiescence, with
no graceful-shutdown task cut. A disappearing listener is not lock-release
proof: cold-start retries observe only an own child's guard-busy exit.
On Windows, a loop-local AcceptEx workaround discards WinError 64 reset peers
instead of closing the listener; unfamiliar asyncio internals warn and run
unpatched. Other accept errors and cancellation retain their normal behavior.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from typing import Any

# ---------------------------------------------------------------------------
# Configuration surface (env names are the single source of truth here).
# ---------------------------------------------------------------------------
TRANSPORT_ENV_VAR = "WORKFLOWY_MCP_TRANSPORT"          # "shim" (default) | "stdio" | "http"
HTTP_HOST_ENV_VAR = "WORKFLOWY_MCP_HTTP_HOST"          # bind address, default 0.0.0.0
HTTP_PORT_ENV_VAR = "WORKFLOWY_MCP_HTTP_PORT"          # default 8766 (broker is 8765)
HTTP_PATH_ENV_VAR = "WORKFLOWY_MCP_HTTP_PATH"          # default /mcp
HTTP_DIAL_HOST_ENV_VAR = "WORKFLOWY_MCP_HTTP_DIAL_HOST"  # where CLIENTS connect (never a wildcard)
HTTP_ALLOWED_HOSTS_ENV_VAR = "WORKFLOWY_MCP_HTTP_ALLOWED_HOSTS"  # optional, comma-separated
HTTP_STATELESS_ENV_VAR = "WORKFLOWY_MCP_HTTP_STATELESS"  # optional, truthy => stateless_http=True
DAEMON_SPAWN_TIMEOUT_ENV_VAR = "WORKFLOWY_MCP_DAEMON_SPAWN_TIMEOUT_S"  # default 90

DEFAULT_HTTP_HOST = "0.0.0.0"
DEFAULT_HTTP_PORT = 8766
DEFAULT_HTTP_PATH = "/mcp"
DEFAULT_SPAWN_TIMEOUT_S = 90.0


def _truthy(raw: str | None) -> bool:
    return bool(raw) and raw.strip().lower() in ("1", "true", "yes", "on")


# @beacon[
#   id=daemon@resolve-transport,
#   role=resolve_transport(): shim|stdio|http from CLI arg or env,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=One transport selector; defaults to the shim and warns rather than exits on unknown values; explicit full transports retain their meanings.,
# ]
def resolve_transport(explicit: str | None = None) -> str:
    """Return shim, stdio or http; explicit CLI wins over env, blank defaults to shim, unknown warns and uses shim."""
    selected = explicit if explicit is not None else os.getenv(TRANSPORT_ENV_VAR)
    raw = (selected or "").strip().lower()
    if raw in ("", "shim"):
        return "shim"
    if raw in ("http", "streamable-http", "streamable_http"):
        return "http"
    if raw == "stdio":
        return "stdio"
    print(
        "WARNING: unrecognized Workflowy MCP transport; using the stdio shim. "
        "Use --transport stdio for a guarded full stdio server or --transport http for the daemon.",
        file=sys.stderr,
    )
    return "shim"


def http_bind_host() -> str:
    return (os.getenv(HTTP_HOST_ENV_VAR) or DEFAULT_HTTP_HOST).strip()


def http_port() -> int:
    return int(os.getenv(HTTP_PORT_ENV_VAR) or DEFAULT_HTTP_PORT)


def http_path() -> str:
    path = (os.getenv(HTTP_PATH_ENV_VAR) or DEFAULT_HTTP_PATH).strip() or DEFAULT_HTTP_PATH
    return path if path.startswith("/") else "/" + path


# @beacon[
#   id=daemon@dial-host,
#   role=http_dial_host(): concrete address clients dial (never the wildcard bind address),
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Resolves the explicit client dial host or maps a wildcard bind to loopback; WSL clients must select the Windows host address.,
# ]
def http_dial_host() -> str:
    """Address CLIENTS connect to.

    Same rule as ``broker_protocol.BROKER_DIAL_HOST``: a wildcard bind address
    cannot be dialed, so on the daemon's own machine clients use 127.0.0.1;
    from across a network boundary (WSL -> Windows) they set
    ``WORKFLOWY_MCP_HTTP_DIAL_HOST`` to the host's concrete IP.
    """
    explicit = os.getenv(HTTP_DIAL_HOST_ENV_VAR)
    if explicit and explicit.strip():
        return explicit.strip()
    bind = http_bind_host()
    return "127.0.0.1" if bind in ("0.0.0.0", "::", "") else bind


def daemon_url() -> str:
    """Full Streamable-HTTP URL clients (shim / OpenCode) should use."""
    return f"http://{http_dial_host()}:{http_port()}{http_path()}"


# @beacon[
#   id=daemon@shared-token,
#   role=shared_token(): the ONE local-mesh secret, reused from the broker,
#   slice_labels=nexus-loading-flow,nexus--daemon,nexus--broker,
#   kind=ast,
#   comment=Reuses the broker token for daemon bearer authentication and shim attachment; there is no second local-mesh secret.,
# ]
def shared_token() -> str:
    """Return the bearer token the daemon requires and the shim presents.

    Reuses the broker's shared secret so a single-machine install has exactly
    one secret to manage (env ``WORKFLOWY_BROKER_TOKEN`` or the per-user
    ``broker_token`` file, generated on first use).
    """
    from workflowy_mcp.broker_protocol import get_or_create_token

    token, _source = get_or_create_token()
    return token


# @beacon[
#   id=daemon@is-listening,
#   role=is_daemon_listening(): TCP liveness probe of the daemon port,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Checks TCP acceptance at the configured dial address only; it neither negotiates MCP nor proves that the daemon loop is responsive.,
# ]
def is_daemon_listening(timeout: float = 0.5) -> bool:
    """True if something accepts TCP connections on the daemon's dial address.

    Uvicorn binds its socket only after the ASGI lifespan startup completes,
    so an accepted connection implies the FastMCP app (and the server's own
    ``lifespan``: config, client, broker link) has finished starting.
    """
    try:
        with socket.create_connection((http_dial_host(), http_port()), timeout=timeout):
            return True
    except OSError:
        return False


def _log(msg: str) -> None:
    # stderr only: the shim shares its stdout with the MCP stdio protocol.
    print(f"[workflowy-mcp daemon] {msg}", file=sys.stderr, flush=True)


# @beacon[
#   id=daemon@ensure-running,
#   role=ensure_daemon_running(): probe-or-spawn the detached singleton daemon (the broker pattern applied to the server),
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Windows spawn creates the actual base interpreter detached with direct append-file handles bound to its PID before resume while retaining this shim installation argv env and existing budget; observes only its own process and retries exit 75 with the unchanged 0.5-to-5-second backoff.,
# ]
def ensure_daemon_running(*, wait: bool = True, timeout_s: float | None = None) -> bool:
    """Make sure the single HTTP daemon is up; spawn it detached if not.

    Returns True once the daemon accepts connections (or immediately if it
    already did). Returns False on spawn/other child-start failure, or if no
    listener answered within ``timeout_s`` (default 90 s -- a cold start loads
    the nodes cache and dials the broker).

    Windows uses the in-process no-host binding: the real base interpreter
    starts detached in this shim's venv context, with direct append handles
    and actual-PID log naming before resume. No caller output is inherited.

    Racing starts are decided by the lifetime writer guard before bootstrap.
    A closed old port does not prove that guard has been released: observe
    only our own child's exit 75, then retry with bounded backoff while still
    probing for a winner. Readiness here is only TCP; the shim subsequently
    negotiates and verifies the actual daemon identity before forwarding.
    """
    if is_daemon_listening():
        return True

    timeout = timeout_s if timeout_s is not None else float(
        os.getenv(DAEMON_SPAWN_TIMEOUT_ENV_VAR) or DEFAULT_SPAWN_TIMEOUT_S
    )

    cmd = [sys.executable, "-m", "workflowy_mcp", "--transport", "http"]
    env = dict(os.environ)
    env[TRANSPORT_ENV_VAR] = "http"

    def spawn() -> Any:
        # Reopen the same POSIX log destination for each own-child retry.
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "env": env,
            "close_fds": True,
        }
        if sys.platform != "win32":
            popen_kwargs["start_new_session"] = True
            out: Any = subprocess.DEVNULL
            try:
                from workflowy_mcp.broker_protocol import ensure_log_dir, log_dir

                if ensure_log_dir() is not None:
                    out = open(os.path.join(log_dir(), "workflowy-mcp-daemon.log"), "a", encoding="utf-8")
            except Exception:  # noqa: BLE001
                out = subprocess.DEVNULL
            popen_kwargs["stdout"] = out
            popen_kwargs["stderr"] = subprocess.STDOUT if out is not subprocess.DEVNULL else subprocess.DEVNULL

        _log(f"no daemon on {http_dial_host()}:{http_port()} -- spawning: {' '.join(cmd)}")
        try:
            if sys.platform == "win32":
                from .daemon_launch import launch_daemon
                child = launch_daemon(getattr(sys, "_base_executable", sys.executable),
                                      sys.executable, cmd, env=env)
                _log(f"started interpreter pid {child.pid}; log: {child.log_path or 'NUL'}")
                if child.logging_error:
                    _log(f"WARNING: best-effort daemon logging: {child.logging_error}")
                return child
            return subprocess.Popen(cmd, **popen_kwargs)
        except Exception as exc:  # noqa: BLE001
            _log(f"could not spawn daemon ({type(exc).__name__})")
            return None
        finally:
            out_handle = popen_kwargs.get("stdout")
            if hasattr(out_handle, "close"):
                try:
                    out_handle.close()
                except Exception:  # noqa: BLE001
                    pass

    deadline = time.monotonic() + timeout
    child = spawn()
    if child is None:
        return False
    if not wait:
        return True

    delay, retry_at = 0.5, None
    while time.monotonic() < deadline:
        if is_daemon_listening():
            _log(f"daemon is up at {daemon_url()}")
            return True
        if child is not None:
            code = child.poll()
            if code == 75:
                child = None
                retry_at = time.monotonic() + delay
                delay = min(delay * 2, 5.0)
            elif code is not None:
                _log(f"daemon child exited {code} before readiness; not relaunching")
                return False
        elif retry_at is not None and time.monotonic() >= retry_at:
            child = spawn()
            if child is None:
                return False
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.5, remaining))
    _log(f"daemon did not start listening within {timeout:.0f}s")
    return False


# @beacon[
#   id=daemon@run-http,
#   role=run_http_daemon(): attach bearer auth and run the FastMCP app as the Streamable-HTTP daemon,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Attaches the shared bearer verifier and starts one asyncio HTTP runner; a truthy WORKFLOWY_MCP_HTTP_STATELESS forces stateless HTTP while an unset argument defers to FastMCP settings. The adopted output owner drains on exit.,
# ]
def run_http_daemon(mcp: Any) -> None:
    """Run ``mcp`` (the server's FastMCP instance) as the HTTP daemon.

    Reuse output adopted by __main__ before the app import. Token acquisition
    stays pre-lifespan; whole-work exit and managed draining have no capture
    reader or mirror. Direct-runner fixtures adopt explicit inherited files.
    """
    from .daemon_output import current_output_owner
    output_owner = current_output_owner()
    try:
        from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

        token = shared_token()
        mcp.auth = StaticTokenVerifier(
            tokens={token: {"client_id": "workflowy-mcp-local-mesh", "scopes": []}},
        )

        run_kwargs: dict[str, Any] = {
            "host": http_bind_host(),
            "port": http_port(),
            "path": http_path(),
        }
        allowed_raw = os.getenv(HTTP_ALLOWED_HOSTS_ENV_VAR)
        if allowed_raw and allowed_raw.strip():
            run_kwargs["allowed_hosts"] = [h.strip() for h in allowed_raw.split(",") if h.strip()]
        if _truthy(os.getenv(HTTP_STATELESS_ENV_VAR)):
            run_kwargs["stateless_http"] = True

        _log(
            f"starting Streamable-HTTP daemon on {run_kwargs['host']}:{run_kwargs['port']}"
            f"{run_kwargs['path']} (clients dial {daemon_url()}; bearer token required)"
        )
        asyncio.run(run_http_daemon_async(mcp, token=token, **run_kwargs))
    finally:
        if output_owner is not None:
            output_owner.drain()


# @beacon[
#   id=daemon@run-http-async,
#   role=run_http_daemon_async: sole owned HTTP runner and safe-exit callback,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Runs uvicorn and the FastMCP session manager on the daemon work loop with existing Host/Origin policy and lifespan. Planned quiescent exit closes legacy GET and modern listen streams before the unbounded response/task wait; accepted POST replies are not cut.,
# ]
async def run_http_daemon_async(
    mcp: Any, *, token: str, host: str, port: int, path: str,
    allowed_hosts: list[str] | None = None, stateless_http: bool | None = None,
) -> None:
    """After a planned whole-work drain, close notifications, not accepted replies.

    Ordinary signal shutdown keeps the library's automatic SSE drain. Planned
    restart gracefully ends legacy GETs and modern subscriptions/listen streams
    only after quiescence, then retains uvicorn's unbounded response/task wait
    and the existing lifespan teardown.
    """
    import fastmcp
    import uvicorn
    from fastmcp.server.mixins.transport import _resolve_allowed_hosts_for_run
    from fastmcp.utilities.logging import temporary_log_level
    from sse_starlette.sse import AppStatus

    from .daemon_lifecycle import active_lifecycle, install_daemon_control_routes
    from .daemon_output import current_output_owner, uvicorn_log_config
    output_owner = current_output_owner()

    if sys.platform == "win32":
        from .windows_accept import install_accept_retry
        install_accept_retry(asyncio.get_running_loop())

    try:
        protection = fastmcp.settings.http_host_origin_protection
        resolved_hosts = _resolve_allowed_hosts_for_run(
            host=host, host_origin_protection=protection, allowed_hosts=allowed_hosts,
            configured_allowed_hosts=fastmcp.settings.http_allowed_hosts,
        )
        install_daemon_control_routes(mcp, token, path.rstrip("/") + "/_nexus/restart")
        app = mcp.http_app(
            path=path, transport="http", stateless_http=stateless_http,
            host_origin_protection=protection, allowed_hosts=resolved_hosts,
        )
        with temporary_log_level(None):
            async with mcp._lifespan_manager():
                config = uvicorn.Config(
                    app, host=host, port=port, log_level="debug", log_config=uvicorn_log_config(),
                    lifespan="on", timeout_graceful_shutdown=None, ws="websockets-sansio",
                )
                controller = active_lifecycle()

                # @beacon[
                #   id=daemon@drained-http-server,
                #   slice_labels=nexus-loading-flow,nexus--daemon,
                #   kind=ast,
                #   comment=Owns the post-drain pre-wait seam for this HTTP app only; closes legacy GET streams and the registered SDK ListenHandler gracefully while accepted POST delivery and final session teardown retain the inherited unbounded wait and lifespan.,
                # ]
                class DrainedServer(uvicorn.Server):
                    """Gracefully end both notification channels without cutting replies."""

                    async def _wait_tasks_to_complete(self) -> None:
                        if controller is not None and controller.phase == "exiting":
                            # Private dependencies: uvicorn's pre-lifespan
                            # _wait_tasks_to_complete seam, FastMCP's route
                            # endpoint/auth .app wrapper and .session_manager,
                            # and the MCP SDK's _server_instances transport map.
                            # Modern listens bypass that map: manager.app is the
                            # low-level server; get_request_handler returns its
                            # registered HandlerEntry.handler (ListenHandler).
                            for route in app.routes:
                                if getattr(route, "path", None) != path:
                                    continue
                                endpoint = route.endpoint
                                while not hasattr(endpoint, "session_manager"):
                                    endpoint = endpoint.app
                                manager = endpoint.session_manager
                                for transport in list(manager._server_instances.values()):
                                    transport.close_standalone_sse_stream()
                                listen_entry = manager.app.get_request_handler("subscriptions/listen")
                                if listen_entry is not None:
                                    # The SDK closes only notification buffers;
                                    # each listener sends its own graceful final
                                    # result before the inherited wait returns.
                                    listen_entry.handler.close()
                        await super()._wait_tasks_to_complete()

                server = DrainedServer(config)
                if controller is not None:
                    def request_exit() -> None:
                        # The coordinator invokes this only after whole-work
                        # quiescence. Automatic SSE drain could otherwise cancel
                        # an accepted POST whose wire tail is still being sent.
                        AppStatus.disable_automatic_graceful_drain()
                        server.should_exit = True
                    controller.set_exit_callback(request_exit)
                await server.serve()
    finally:
        if output_owner is not None:
            await asyncio.to_thread(output_owner.drain)
# @beacon-close[
#   id=daemon@module,
# ]
