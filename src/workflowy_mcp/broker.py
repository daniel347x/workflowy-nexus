# @beacon[
#   id=broker@module-overview,
#   role=singleton localhost websocket broker between browser extension(s) and many MCP servers,
#   slice_labels=ra-websocket,nexus--glimpse-extension,nexus--broker,
#   kind=span,
#   show_span=false,
#   comment=Endpoint-based broker: owns ws://127.0.0.1:8765; routes by request_id + originating MCP socket, and (browser side) by logical tab ENDPOINT multiplexed over one physical per-extension connection. Supports many tabs, many browsers/profiles, many MCP clients.,
# ]
"""WorkFlowy GLIMPSE broker.

A small singleton localhost WebSocket server that decouples the Workflowy
browser extension(s) from the (many) MCP server instances.

Why this exists
---------------
Historically each MCP server *was* the WebSocket server, binding
``ws://localhost:8765`` directly. That works for exactly one MCP server.
The moment a second MCP server exists (several Claude Code sessions, each
spawning its own MCP server, plus TypingMind's connector), they fight over
the single hardcoded port: one wins the bind, the rest become peerless
ghosts that answer ``WebSocket unavailable`` — and stale frames in the
shared FIFO queue produced a latched GLIMPSE "off-by-one".

The broker inverts the topology so the *broker* is the only thing that
binds the port; the browser(s) and every MCP server are all *clients*.

Topology (endpoint-based)
-------------------------
A Chrome MV3 extension's service worker is **extension/profile-global**, not
tab-local. It owns ONE physical WebSocket and proxies all Workflowy tabs
through it. So the right abstraction is NOT "one browser socket == one tab"
but two levels:

    * browser CONNECTION  — one physical socket per extension/background
      instance (one per Chrome profile, one per Firefox profile, ...).
    * browser ENDPOINT    — one logical Workflowy tab/page context,
      multiplexed over its owning connection and identified by a per-tab
      ``endpoint_id`` (and an optional human ``alias``).

        Chrome profile SW socket ──┬── endpoint: tab "spine"
                                   ├── endpoint: tab "debug"
                                   └── endpoint: tab "jim"
        Firefox background socket ──── endpoint: tab "legal"
        MCP socket (Claude Code A)
        MCP socket (TypingMind)            ... all clients of the broker

Correlation + routing (the payoff)
----------------------------------
Generic, transport-level, not per-tool and not FIFO:

  * MCP -> browser: an MCP request carries ``request_id``. The broker records
    ``request_id -> originating MCP socket``, resolves a TARGET ENDPOINT
    (see routing rules), and forwards the frame (tagged with
    ``target_endpoint_id``) to that endpoint's owning browser connection.
  * browser -> MCP: the browser echoes ``request_id``. The broker delivers
    the response to ONLY the originating MCP socket. Stale/foreign frames
    match no waiter and are dropped.
  * browser-initiated frames WITHOUT a ``request_id`` (F8/F9/F10/F12 result
    broadcasts, hover/uuid-path pushes) are fanned out to all MCP clients,
    preserving historical Pattern-A behavior.

Target endpoint resolution (MCP -> browser):
  1. explicit ``target_endpoint_id`` -> that endpoint (error if absent).
  2. else explicit ``target_alias``   -> the unique live endpoint with that
     alias (error if none / if ambiguous).
  3. else if exactly ONE endpoint is connected -> use it.
  4. else (zero, or 2+ endpoints) -> actionable error listing endpoints.

This is deterministic: with multiple tabs open and no target specified, the
broker returns a clear error rather than silently picking the wrong tab.

Dependency-light (only ``websockets``, already required). No GLIMPSE-specific
logic lives here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from typing import Any

try:
    import websockets
except ImportError:  # pragma: no cover - surfaced at runtime
    websockets = None  # type: ignore[assignment]


BROKER_HOST = os.getenv("WORKFLOWY_BROKER_HOST", "127.0.0.1")
BROKER_PORT = int(os.getenv("WORKFLOWY_BROKER_PORT", "8765"))

# Mirror the server's max frame size so large as_markdown GLIMPSEs (whole-repo
# Cartographer maps, ~1+ MB JSON) pass through the broker without a 1009
# PayloadTooBig close. Same env var as start_websocket_server() in server.py.
_MAX_SIZE_BYTES = int(os.getenv("WORKFLOWY_WS_MAX_SIZE_BYTES", str(16 * 1024 * 1024)))


def _log(msg: str) -> None:
    """Lightweight stderr logger (kept off stdout by convention)."""
    print(f"[glimpse-broker] {msg}", file=sys.stderr, flush=True)


# @beacon[
#   id=broker@endpoint-dataclass,
#   role=BrowserEndpoint: one logical Workflowy tab behind a browser connection,
#   slice_labels=ra-websocket,nexus--broker,
#   kind=ast,
# ]
class BrowserEndpoint:
    """One logical Workflowy tab/page context behind a browser connection."""

    __slots__ = ("endpoint_id", "connection", "alias", "title", "url", "registered_at")

    def __init__(
        self,
        endpoint_id: str,
        connection: "BrowserConnection",
        alias: str | None = None,
        title: str | None = None,
        url: str | None = None,
    ) -> None:
        self.endpoint_id = endpoint_id
        self.connection = connection
        self.alias = alias
        self.title = title
        self.url = url
        self.registered_at = time.monotonic()

    def describe(self) -> dict[str, Any]:
        """Compact public description for error listings."""
        return {
            "endpoint_id": self.endpoint_id,
            "alias": self.alias,
            "title": self.title,
            "url": self.url,
            "connection_id": self.connection.connection_id,
        }


# @beacon[
#   id=broker@connection-dataclass,
#   role=BrowserConnection: one physical per-extension socket owning many endpoints,
#   slice_labels=ra-websocket,nexus--broker,
#   kind=ast,
# ]
class BrowserConnection:
    """One physical browser-extension socket (one per Chrome/Firefox profile)."""

    __slots__ = ("connection_id", "ws", "endpoints", "is_legacy")

    def __init__(self, connection_id: str, ws: Any, is_legacy: bool = False) -> None:
        self.connection_id = connection_id
        self.ws = ws
        # endpoint_id -> BrowserEndpoint
        self.endpoints: dict[str, BrowserEndpoint] = {}
        # Legacy = an older extension that connected without endpoint registration.
        # We synthesize a single implicit endpoint for it so routing still works.
        self.is_legacy = is_legacy


# @beacon[
#   id=broker@class-state,
#   role=Broker registry: browser connections, endpoints, MCP clients, request routing,
#   slice_labels=ra-websocket,nexus--broker,
#   kind=ast,
# ]
class Broker:
    """Holds the live registries and the request->origin routing map."""

    def __init__(self) -> None:
        # connection_id -> BrowserConnection
        self.browser_connections: dict[str, BrowserConnection] = {}
        # ws identity -> BrowserConnection (fast reverse lookup on disconnect)
        self._conn_by_ws: dict[int, BrowserConnection] = {}

        # MCP clients: client_id -> websocket
        self.mcp_clients: dict[str, Any] = {}

        # request_id -> originating MCP websocket
        self.pending: dict[str, Any] = {}
        # ws identity -> set of pending request_ids (for purge on disconnect)
        self._origin_requests: dict[int, set[str]] = {}

    # ---- endpoint enumeration ------------------------------------------------

    def all_endpoints(self) -> list[BrowserEndpoint]:
        out: list[BrowserEndpoint] = []
        for conn in self.browser_connections.values():
            out.extend(conn.endpoints.values())
        return out

    def endpoint_by_id(self, endpoint_id: str) -> BrowserEndpoint | None:
        for conn in self.browser_connections.values():
            ep = conn.endpoints.get(endpoint_id)
            if ep is not None:
                return ep
        return None

    def endpoints_by_alias(self, alias: str) -> list[BrowserEndpoint]:
        return [ep for ep in self.all_endpoints() if ep.alias == alias]

    # ---- browser connection registration ------------------------------------

    def register_browser_connection(
        self, ws: Any, connection_id: str, is_legacy: bool = False
    ) -> BrowserConnection:
        existing = self._conn_by_ws.get(id(ws))
        if existing is not None:
            return existing
        # Avoid connection_id collisions across distinct sockets.
        effective = connection_id
        suffix = 1
        while (
            effective in self.browser_connections
            and self.browser_connections[effective].ws is not ws
        ):
            suffix += 1
            effective = f"{connection_id}#{suffix}"
        conn = BrowserConnection(effective, ws, is_legacy=is_legacy)
        self.browser_connections[effective] = conn
        self._conn_by_ws[id(ws)] = conn
        return conn

    def register_endpoint(
        self,
        ws: Any,
        endpoint_id: str,
        alias: str | None,
        title: str | None,
        url: str | None,
    ) -> BrowserEndpoint | None:
        conn = self._conn_by_ws.get(id(ws))
        if conn is None:
            return None
        ep = conn.endpoints.get(endpoint_id)
        if ep is None:
            ep = BrowserEndpoint(endpoint_id, conn, alias, title, url)
            conn.endpoints[endpoint_id] = ep
        else:
            # Update mutable fields (alias edits, navigation, etc.).
            ep.alias = alias
            ep.title = title
            ep.url = url
        return ep

    def unregister_endpoint(self, ws: Any, endpoint_id: str) -> None:
        conn = self._conn_by_ws.get(id(ws))
        if conn is not None:
            conn.endpoints.pop(endpoint_id, None)

    # ---- MCP registration ----------------------------------------------------

    def register_mcp(self, ws: Any, client_id: str) -> str:
        effective = client_id
        suffix = 1
        while effective in self.mcp_clients and self.mcp_clients[effective] is not ws:
            suffix += 1
            effective = f"{client_id}#{suffix}"
        self.mcp_clients[effective] = ws
        self._origin_requests.setdefault(id(ws), set())
        return effective

    # ---- teardown ------------------------------------------------------------

    def unregister(self, ws: Any) -> None:
        # Browser connection (drops all its endpoints).
        conn = self._conn_by_ws.pop(id(ws), None)
        if conn is not None:
            self.browser_connections.pop(conn.connection_id, None)
            n = len(conn.endpoints)
            _log(
                f"Browser connection disconnected: {conn.connection_id} "
                f"(dropped {n} endpoint(s))."
            )
        # MCP client.
        for cid, c in list(self.mcp_clients.items()):
            if c is ws:
                del self.mcp_clients[cid]
                _log(f"MCP client disconnected: {cid}")
        # Purge pending request_ids that originated from this socket.
        for rid in self._origin_requests.pop(id(ws), set()):
            self.pending.pop(rid, None)

    # ---- request tracking ----------------------------------------------------

    def track_request(self, request_id: str, origin_ws: Any) -> None:
        self.pending[request_id] = origin_ws
        self._origin_requests.setdefault(id(origin_ws), set()).add(request_id)

    def resolve_request(self, request_id: str) -> Any | None:
        origin = self.pending.pop(request_id, None)
        if origin is not None:
            self._origin_requests.get(id(origin), set()).discard(request_id)
        return origin

    # ---- target endpoint resolution -----------------------------------------

    def resolve_target_endpoint(
        self, target_endpoint_id: str | None, target_alias: str | None
    ) -> tuple[BrowserEndpoint | None, dict[str, Any] | None]:
        """Return (endpoint, error_dict). Exactly one is non-None.

        Rules (deterministic):
          1. explicit target_endpoint_id -> that endpoint, or error if absent.
          2. else explicit target_alias  -> unique live endpoint, or error if
             none / ambiguous.
          3. else if exactly one endpoint connected -> use it.
          4. else error listing available endpoints.
        """
        endpoints = self.all_endpoints()

        if target_endpoint_id is not None:
            ep = self.endpoint_by_id(str(target_endpoint_id))
            if ep is not None:
                return ep, None
            return None, {
                "code": "unknown_browser_endpoint",
                "error": (
                    f"No connected Workflowy tab with endpoint_id "
                    f"{target_endpoint_id!r}."
                ),
                "available_endpoints": [e.describe() for e in endpoints],
            }

        if target_alias is not None:
            matches = self.endpoints_by_alias(str(target_alias))
            if len(matches) == 1:
                return matches[0], None
            if len(matches) == 0:
                return None, {
                    "code": "unknown_browser_alias",
                    "error": (
                        f"No connected Workflowy tab has alias {target_alias!r}."
                    ),
                    "available_endpoints": [e.describe() for e in endpoints],
                }
            return None, {
                "code": "ambiguous_browser_alias",
                "error": (
                    f"Multiple Workflowy tabs use alias {target_alias!r}. "
                    f"Rename one or target by endpoint_id."
                ),
                "available_endpoints": [e.describe() for e in matches],
            }

        if len(endpoints) == 1:
            return endpoints[0], None

        if len(endpoints) == 0:
            return None, {
                "code": "no_browser_connected",
                "error": (
                    "No Workflowy browser tab is connected to the GLIMPSE broker. "
                    "Open Workflowy in your browser."
                ),
                "available_endpoints": [],
            }

        return None, {
            "code": "ambiguous_browser_target",
            "error": (
                "Multiple Workflowy tabs are connected. Specify target_alias or "
                "target_endpoint_id to choose one."
            ),
            "available_endpoints": [e.describe() for e in endpoints],
        }


# @beacon[
#   id=broker@safe-send,
#   role=⚡ _safe_send(ws, obj): error-swallowing JSON send used by all broker routing,
#   slice_labels=ra-websocket,nexus--broker,
#   kind=ast,
# ]
async def _safe_send(ws: Any, obj: dict[str, Any]) -> None:
    """Send JSON to a socket, swallowing errors so one dead peer can't crash routing."""
    try:
        await ws.send(json.dumps(obj))
    except Exception as e:  # noqa: BLE001
        _log(f"send failed: {type(e).__name__}: {e}")


# @beacon[
#   id=broker@handle-connection,
#   role=⚡ per-connection handler: hello handshake then role-based routing,
#   slice_labels=ra-websocket,nexus--broker,
#   kind=ast,
# ]
async def _handle_connection(broker: Broker, ws: Any) -> None:
    """Handle a single client connection (browser or MCP) for its lifetime."""
    role: str | None = None

    try:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                _log("Dropping non-JSON frame.")
                continue
            if not isinstance(msg, dict):
                continue

            action = msg.get("action")
            mtype = msg.get("type")

            # ---- handshake -------------------------------------------------
            if action == "hello" or mtype == "hello":
                declared = str(msg.get("role") or "").lower()
                if declared in ("browser", "browser_connection"):
                    conn_id = str(
                        msg.get("connection_id")
                        or msg.get("browser_connection_id")
                        or f"browser-{id(ws):x}"
                    )
                    conn = broker.register_browser_connection(ws, conn_id)
                    role = "browser"
                    _log(f"Browser connection registered: {conn.connection_id}")
                    # A hello MAY also carry an initial endpoints[] list.
                    for ep in msg.get("endpoints") or []:
                        if isinstance(ep, dict) and ep.get("endpoint_id"):
                            broker.register_endpoint(
                                ws,
                                str(ep["endpoint_id"]),
                                ep.get("alias"),
                                ep.get("title"),
                                ep.get("url"),
                            )
                    await _safe_send(
                        ws,
                        {
                            "type": "hello_ack",
                            "role": "browser",
                            "connection_id": conn.connection_id,
                        },
                    )
                else:
                    client_id = str(msg.get("client_id") or f"mcp-{id(ws):x}")
                    client_id = broker.register_mcp(ws, client_id)
                    role = "mcp"
                    _log(f"MCP client registered: {client_id}")
                    await _safe_send(
                        ws, {"type": "hello_ack", "role": "mcp", "client_id": client_id}
                    )
                continue

            # ---- browser endpoint lifecycle (register / update / unregister)
            if role == "browser" and action in (
                "endpoint_register",
                "endpoint_update",
                "browser_endpoint_register",
            ):
                if msg.get("endpoint_id"):
                    ep = broker.register_endpoint(
                        ws,
                        str(msg["endpoint_id"]),
                        msg.get("alias"),
                        msg.get("title"),
                        msg.get("url"),
                    )
                    if ep is not None:
                        _log(
                            f"Endpoint registered: {ep.endpoint_id} "
                            f"(alias={ep.alias!r}) on {ep.connection.connection_id}"
                        )
                continue
            if role == "browser" and action in (
                "endpoint_unregister",
                "browser_endpoint_unregister",
            ):
                if msg.get("endpoint_id"):
                    broker.unregister_endpoint(ws, str(msg["endpoint_id"]))
                    _log(f"Endpoint unregistered: {msg['endpoint_id']}")
                continue

            # ---- legacy inference (un-updated extension, no hello) ----------
            if role is None:
                # An older extension connected straight to 8765 and started
                # sending real frames (e.g. ping / extract_dom responses) with
                # no hello. Treat it as a legacy browser connection carrying a
                # single implicit endpoint so routing still works.
                conn = broker.register_browser_connection(
                    ws, f"legacy-{id(ws):x}", is_legacy=True
                )
                broker.register_endpoint(
                    ws, f"{conn.connection_id}:default", alias=None, title=None, url=None
                )
                role = "browser"
                _log(
                    f"Legacy browser connection inferred: {conn.connection_id} "
                    f"(implicit single endpoint)."
                )

            # ---- routing ---------------------------------------------------
            request_id = msg.get("request_id")

            if role == "mcp":
                # MCP -> browser: resolve a target ENDPOINT, then forward.
                target_endpoint_id = msg.get("target_endpoint_id")
                target_alias = msg.get("target_alias")
                ep, err = broker.resolve_target_endpoint(target_endpoint_id, target_alias)
                if err is not None:
                    # Answer the originator directly so it fails fast/cleanly.
                    await _safe_send(
                        ws,
                        {
                            "success": False,
                            "request_id": request_id,
                            **err,
                        },
                    )
                    continue
                # Track origin for the eventual correlated reply.
                if request_id is not None:
                    broker.track_request(str(request_id), ws)
                # Tag the frame with the resolved endpoint so the service worker
                # can route it to the correct tab/page context.
                forwarded = dict(msg)
                forwarded["target_endpoint_id"] = ep.endpoint_id
                await _safe_send(ep.connection.ws, forwarded)

            elif role == "browser":
                # browser -> MCP: correlated reply or broadcast.
                if request_id is not None:
                    origin = broker.resolve_request(str(request_id))
                    if origin is not None:
                        await _safe_send(origin, msg)
                        continue
                    _log(
                        f"Dropping browser frame with unknown request_id="
                        f"{request_id!r}."
                    )
                    continue
                # No request_id: browser-initiated broadcast -> all MCP clients.
                for conn in list(broker.mcp_clients.values()):
                    await _safe_send(conn, msg)

    except Exception as e:  # noqa: BLE001 - keep broker alive across client errors
        _log(f"Connection error ({role}): {type(e).__name__}: {e}")
    finally:
        broker.unregister(ws)


# @beacon[
#   id=broker@serve,
#   role=⚡ run_broker(): bind the singleton port and serve forever,
#   slice_labels=ra-websocket,nexus--broker,
#   kind=ast,
# ]
async def run_broker() -> None:
    """Bind 127.0.0.1:8765 and route between browser endpoints and MCP clients."""
    if websockets is None:
        _log("FATAL: 'websockets' library not installed. pip install websockets")
        raise SystemExit(2)

    broker = Broker()

    # Quiet the websockets server logger: raw TCP port-probes (used by the MCP
    # server's _ensure_broker_running to detect whether a broker is already up)
    # connect-and-close without an HTTP/WS handshake, which otherwise spams a
    # noisy "did not receive a valid HTTP request" traceback at ERROR level.
    # These are expected and harmless, so suppress sub-CRITICAL noise here.
    logging.getLogger("websockets.server").setLevel(logging.CRITICAL)

    async def handler(ws: Any) -> None:
        await _handle_connection(broker, ws)

    _log(
        f"Starting GLIMPSE broker on ws://{BROKER_HOST}:{BROKER_PORT} "
        f"(max_size={_MAX_SIZE_BYTES} bytes)"
    )
    try:
        async with websockets.serve(
            handler,
            BROKER_HOST,
            BROKER_PORT,
            max_size=_MAX_SIZE_BYTES,
        ):
            _log(f"✅ GLIMPSE broker listening on {BROKER_HOST}:{BROKER_PORT}")
            await asyncio.Event().wait()
    except OSError as e:
        # Almost always: port already in use (another broker already running).
        # EXPECTED race when multiple MCP servers try to auto-launch the broker:
        # the loser should simply connect to the winner instead.
        _log(
            f"Could not bind {BROKER_HOST}:{BROKER_PORT}: {e}. "
            f"A broker is likely already running; clients should just connect to it."
        )
        raise SystemExit(3) from e


# @beacon[
#   id=broker@main,
#   role=main(): console-script entry point for workflowy-glimpse-broker,
#   slice_labels=ra-websocket,nexus--broker,nexus-loading-flow,
#   kind=ast,
# ]
def main() -> None:
    """Console-script entry point: ``workflowy-glimpse-broker``."""
    try:
        asyncio.run(run_broker())
    except KeyboardInterrupt:
        _log("Broker stopped (KeyboardInterrupt).")


if __name__ == "__main__":
    main()
