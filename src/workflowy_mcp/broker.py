# @beacon[
#   id=broker@module-overview,
#   role=singleton localhost websocket broker between the one browser extension and many MCP servers,
#   slice_labels=ra-websocket,nexus--glimpse-extension,nexus--broker,
#   kind=span,
#   show_span=false,
#   comment=Stage 1 broker: owns ws://127.0.0.1:8765, routes generically by request_id + originating socket so every present/future WebSocket action inherits correlation for free,
# ]
"""WorkFlowy GLIMPSE broker.

A tiny singleton localhost WebSocket server that decouples the (single)
Workflowy browser extension from the (many) MCP server instances.

Why this exists
---------------
Historically each MCP server *was* the WebSocket server, binding
``ws://localhost:8765`` directly. That works for exactly one MCP server.
The moment a second MCP server exists (e.g. several Claude Code sessions,
each spawning its own MCP server, alongside TypingMind's connector), they
fight over the single hardcoded port: one wins the bind, the rest become
peerless ghosts that answer ``WebSocket unavailable`` and — worse — stale
frames in the shared FIFO queue caused a latched "off-by-one" where one
GLIMPSE received a *previous* call's response.

The broker fixes this structurally by inverting the topology:

    Browser extension  ──┐
                         ├──>  BROKER (owns 127.0.0.1:8765)  <── MCP server #1
                         │                                   <── MCP server #2
    (exactly one)      ──┘                                   <── MCP server #N

The browser and every MCP server are all *clients* of the broker. The
broker is the only thing that binds the port, so there is never any
contention. There is exactly one logical singleton (the browser/Workflowy
tab), and the broker is its stable local proxy.

Correlation (the real payoff)
------------------------------
The broker routes **generically** by ``request_id`` + originating socket,
not by action name and not by FIFO order:

  * An MCP client sends a request carrying ``request_id`` (and an assigned
    ``client_id``). The broker records ``request_id -> originating MCP
    socket`` and forwards the frame to the browser.
  * The browser replies with the SAME ``request_id`` echoed back. The
    broker looks up the originating socket and delivers the response to
    **only that MCP client**. A stale/foreign frame matches no MCP waiter
    and is dropped.
  * Browser-initiated frames WITHOUT a ``request_id`` (F8/F9/F10/F12
    keypress results, hover/uuid-path broadcasts, cache-status pings) are
    fanned out to all MCP clients, preserving the historical behavior of
    those Pattern-A actions.

Because correlation lives in the transport (here), every WebSocket action
— GLIMPSE today, F12/bulk-apply/uuid-path/carto-jobs tomorrow — inherits
it for free without per-tool retrofitting.

This module is intentionally dependency-light (only ``websockets``, which
the package already requires) and has no GLIMPSE-specific logic.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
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
    """Lightweight stderr logger (stdout is reserved for nothing here, but we
    keep logs on stderr by convention so the broker can be piped/inspected)."""
    print(f"[glimpse-broker] {msg}", file=sys.stderr, flush=True)


# @beacon[
#   id=broker@class-state,
#   role=Broker connection registry and request_id routing table,
#   slice_labels=ra-websocket,nexus--broker,
#   kind=ast,
# ]
class Broker:
    """Holds the live connection registry and the request->origin routing map."""

    def __init__(self) -> None:
        # The single browser extension connection (or None if no Workflowy tab
        # is connected). If a second browser connects we keep the FIRST and
        # warn loudly — multiple Workflowy tabs is a user error.
        self.browser: Any | None = None

        # All connected MCP server clients, keyed by the client_id they supply
        # (or an auto-assigned one). Value is the websocket connection.
        self.mcp_clients: dict[str, Any] = {}

        # Routing table: request_id -> originating MCP websocket connection.
        # Populated when an MCP client sends a request_id-bearing frame;
        # consumed (and cleared) when the browser replies with that request_id.
        self.pending: dict[str, Any] = {}

        # Reverse index so we can purge a disconnected MCP client's pending
        # request_ids without scanning the whole table.
        self._origin_requests: dict[int, set[str]] = {}

    # ---- registration helpers ------------------------------------------------

    def register_browser(self, ws: Any) -> bool:
        """Register the browser connection. Returns False if one already exists."""
        if self.browser is not None and self.browser is not ws:
            return False
        self.browser = ws
        return True

    def register_mcp(self, ws: Any, client_id: str) -> str:
        """Register an MCP client; returns the effective client_id used."""
        # Guard against client_id collisions by suffixing if needed.
        effective = client_id
        suffix = 1
        while effective in self.mcp_clients and self.mcp_clients[effective] is not ws:
            suffix += 1
            effective = f"{client_id}#{suffix}"
        self.mcp_clients[effective] = ws
        self._origin_requests.setdefault(id(ws), set())
        return effective

    def unregister(self, ws: Any) -> None:
        """Remove any registration for a closed socket and purge its pending ids."""
        if self.browser is ws:
            self.browser = None
            _log("Browser extension disconnected.")
        # Remove from mcp_clients (value-based search; small dict).
        for cid, conn in list(self.mcp_clients.items()):
            if conn is ws:
                del self.mcp_clients[cid]
                _log(f"MCP client disconnected: {cid}")
        # Purge pending request_ids that originated from this socket.
        for rid in self._origin_requests.pop(id(ws), set()):
            self.pending.pop(rid, None)

    # ---- routing -------------------------------------------------------------

    def track_request(self, request_id: str, origin_ws: Any) -> None:
        self.pending[request_id] = origin_ws
        self._origin_requests.setdefault(id(origin_ws), set()).add(request_id)

    def resolve_request(self, request_id: str) -> Any | None:
        origin = self.pending.pop(request_id, None)
        if origin is not None:
            self._origin_requests.get(id(origin), set()).discard(request_id)
        return origin


# @beacon[
#   id=broker@handle-connection,
#   role=⚡ per-connection handler: hello handshake then role-based message routing,
#   slice_labels=ra-websocket,nexus--broker,
#   kind=ast,
# ]
async def _handle_connection(broker: Broker, ws: Any) -> None:
    """Handle a single client connection (browser or MCP) for its lifetime."""
    role: str | None = None
    client_id: str | None = None

    try:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                _log("Dropping non-JSON frame.")
                continue

            if not isinstance(msg, dict):
                continue

            # ---- handshake -------------------------------------------------
            # The very first frame from any client should be a hello declaring
            # its role. We are lenient: if a frame arrives before hello, we
            # infer role = browser (legacy extension that connected directly to
            # 8765 and never sent a hello), preserving backward compatibility.
            if msg.get("action") == "hello" or msg.get("type") == "hello":
                declared = str(msg.get("role") or "").lower()
                if declared == "browser":
                    if broker.register_browser(ws):
                        role = "browser"
                        _log("Browser extension connected (role=browser).")
                        await _safe_send(ws, {"type": "hello_ack", "role": "browser"})
                    else:
                        role = "browser_rejected"
                        _log(
                            "WARNING: a second browser/Workflowy tab tried to connect. "
                            "Keeping the first; close extra Workflowy tabs."
                        )
                        await _safe_send(
                            ws,
                            {
                                "type": "hello_ack",
                                "role": "browser",
                                "accepted": False,
                                "error": (
                                    "Another Workflowy tab is already connected to the "
                                    "GLIMPSE broker. Close extra tabs; only one is supported."
                                ),
                            },
                        )
                else:
                    client_id = str(msg.get("client_id") or f"mcp-{id(ws):x}")
                    client_id = broker.register_mcp(ws, client_id)
                    role = "mcp"
                    _log(f"MCP client connected (role=mcp, client_id={client_id}).")
                    await _safe_send(
                        ws, {"type": "hello_ack", "role": "mcp", "client_id": client_id}
                    )
                continue

            # If no hello has been seen yet, infer legacy-browser role on the
            # first real frame so an un-updated extension still works.
            if role is None:
                if broker.browser is None and broker.register_browser(ws):
                    role = "browser"
                    _log("Browser extension connected (inferred role=browser, no hello).")
                else:
                    # Default unknown pre-hello senders to MCP.
                    client_id = f"mcp-{id(ws):x}"
                    client_id = broker.register_mcp(ws, client_id)
                    role = "mcp"
                    _log(f"MCP client connected (inferred role=mcp, client_id={client_id}).")

            # ---- routing ---------------------------------------------------
            request_id = msg.get("request_id")

            if role == "mcp":
                # MCP -> browser. Track origin if it carries a request_id so the
                # eventual response can be routed back to exactly this client.
                if request_id is not None:
                    broker.track_request(str(request_id), ws)
                if broker.browser is None:
                    # No Workflowy tab connected: answer the originator directly
                    # so it fails fast/cleanly instead of hanging to timeout.
                    await _safe_send(
                        ws,
                        {
                            "success": False,
                            "request_id": request_id,
                            "error": (
                                "No Workflowy browser extension is connected to the "
                                "GLIMPSE broker. Open Workflowy in your browser."
                            ),
                            "code": "no_browser_connected",
                        },
                    )
                    if request_id is not None:
                        broker.resolve_request(str(request_id))
                    continue
                await _safe_send(broker.browser, msg)

            elif role == "browser":
                # Browser -> MCP. If the frame echoes a request_id we routed,
                # deliver to exactly the originating MCP client. Otherwise it's
                # a browser-initiated broadcast (F8/F9/hover/etc): fan out to
                # all MCP clients, preserving historical Pattern-A behavior.
                if request_id is not None:
                    origin = broker.resolve_request(str(request_id))
                    if origin is not None:
                        await _safe_send(origin, msg)
                        continue
                    # request_id present but unknown: stale/foreign — drop.
                    _log(f"Dropping browser frame with unknown request_id={request_id!r}.")
                    continue
                # No request_id: broadcast to all MCP clients.
                for conn in list(broker.mcp_clients.values()):
                    await _safe_send(conn, msg)

            # role == "browser_rejected": ignore everything from extra tabs.

    except Exception as e:  # noqa: BLE001 - keep broker alive across client errors
        _log(f"Connection error ({role}): {type(e).__name__}: {e}")
    finally:
        broker.unregister(ws)


async def _safe_send(ws: Any, obj: dict[str, Any]) -> None:
    """Send JSON to a socket, swallowing errors so one dead peer can't crash routing."""
    try:
        await ws.send(json.dumps(obj))
    except Exception as e:  # noqa: BLE001
        _log(f"send failed: {type(e).__name__}: {e}")


# @beacon[
#   id=broker@serve,
#   role=⚡ run_broker(): bind the singleton port and serve forever,
#   slice_labels=ra-websocket,nexus--broker,
#   kind=ast,
# ]
async def run_broker() -> None:
    """Bind 127.0.0.1:8765 and route between the browser and MCP clients forever."""
    if websockets is None:
        _log("FATAL: 'websockets' library not installed. pip install websockets")
        raise SystemExit(2)

    broker = Broker()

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
        # That is the EXPECTED race when multiple MCP servers try to auto-launch
        # the broker — the loser should simply connect to the winner instead.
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
